"""Authenticated-host service for dynamic batch-scoped commercial distribution.

This is an adapter around the existing PROCASA distributor. It owns no
assignment algorithm; final writes always call ``distribute_sourced_leads``.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from pymongo import ReturnDocument

from .catalogo_lotes import MARKERS
from .captacion_yapo_bridge import DistributionBridge, STATES
from .modulo_distribucion import DistributionModule


PLAN_COLLECTION = "captacion_distribution_dynamic_plans"
AVAILABILITY_COLLECTION = "yapo_availability_refresh_requests"
HISTORY_COLLECTION = "captacion_distribution_dynamic_runs"


def manifest_resolver_from_environment(portal: str, batch_id: str) -> list[str] | None:
    """Read trusted local YAPO discovery IDs when the CRM host has the project root.

    The path is configured by ``YAPO_PROJECT_ROOT``. No path supplied by the
    browser is followed, and malformed checkpoints fail closed rather than
    widening the Mongo-derived scope.
    """
    if portal != "yapo":
        return None
    root_value = os.getenv("YAPO_PROJECT_ROOT", "").strip()
    if not root_value:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", str(batch_id or "")):
        raise ValueError("Identificador de lote inválido")
    root = (Path(root_value).expanduser().resolve() / "reports" / "operational_search").resolve()
    checkpoint = (root / f"yapo_operational_{batch_id}_checkpoint.jsonl").resolve()
    try:
        checkpoint.relative_to(root)
    except ValueError:
        raise ValueError("Ruta de checkpoint fuera del proyecto YAPO") from None
    if not checkpoint.is_file():
        return None
    ids: set[str] = set()
    with checkpoint.open("r", encoding="utf-8") as handle:
        for line_number, raw in enumerate(handle, start=1):
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
            except (ValueError, json.JSONDecodeError) as exc:
                raise ValueError(f"Checkpoint inválido en línea {line_number}") from exc
            if not isinstance(row, dict) or row.get("phase") != "discovered":
                continue
            record = row.get("record")
            if not isinstance(record, dict):
                raise ValueError(f"Registro descubierto inválido en línea {line_number}")
            record_batch = record.get("batch_id")
            if record_batch not in (None, "", batch_id):
                raise ValueError(f"Lote inconsistente en línea {line_number}")
            listing_id = record.get("listing_id") or record.get("property_id") or record.get("id")
            if listing_id is None or not str(listing_id).strip():
                raise ValueError(f"Falta ID en registro descubierto línea {line_number}")
            ids.add(str(listing_id).strip())
            if len(ids) > 10000:
                raise ValueError("Checkpoint supera el máximo de conciliación")
    return sorted(ids)


def _nested(document: dict[str, Any], path: str) -> Any:
    value: Any = document
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _commune(value: Any) -> str:
    from comuna_utils import normalize_commune_canonical
    return normalize_commune_canonical(str(value or ""))


def _snapshot(document: dict[str, Any]) -> dict[str, Any]:
    classification = dict(document.get("classification") or {})
    encoded = json.dumps(classification, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))
    return {
        "classification_state": classification.get("state"),
        "classification_sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
        "yapo_batch_classification_state": _nested(document, "yapo_batch_classification.state"),
        "has_batch_classification_state": (
            isinstance(document.get("yapo_batch_classification"), dict)
            and "state" in document.get("yapo_batch_classification", {})
        ),
        "availability_status": document.get("availability_status"),
        "availability_checked_at": document.get("availability_checked_at"),
        "commune_slug": _commune(document.get("comuna_slug") or document.get("comuna")),
        "pipeline_complete": document.get("pipeline_complete"),
        "processing_state": document.get("processing_state"),
        "html_validation_status": document.get("html_validation_status"),
        "filter_status": document.get("filter_status"),
        "operational_collection_hold": document.get("operational_collection_hold"),
        "operational_batch_incomplete": document.get("operational_batch_incomplete"),
        "yapo_operational_item_verified": document.get("yapo_operational_item_verified"),
        "semantic_review_hold": _nested(document, "gestion.semantic_review_hold"),
    }


def _bounded_positive(value: Any, maximum: int, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} debe ser un entero positivo")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} debe ser un entero positivo") from None
    if parsed < 1 or parsed > int(maximum):
        raise ValueError(f"{name} debe estar entre 1 y {int(maximum)}")
    return parsed


def _session_digest(user_id: str, session_fingerprint: str) -> str:
    return hashlib.sha256(f"{user_id}:{session_fingerprint}".encode("utf-8")).hexdigest()


class DynamicDistributionService:
    """Discover recent lots and prepare one-time, durable preview plans."""

    def __init__(
        self,
        db: Any,
        distributor,
        canonical_is_executive,
        *,
        enabled_portals=("yapo",),
        manifest_resolver=None,
        max_per_agent=None,
        max_total=None,
        availability_hours=None,
        preview_seconds=None,
    ) -> None:
        from config import Config

        self.db = db
        self.distributor = distributor
        self.canonical_is_executive = canonical_is_executive
        self.max_per_agent = int(max_per_agent if max_per_agent is not None else Config.CAPTACION_DISTRIBUTION_MAX_PER_EXECUTIVE)
        self.max_total = int(max_total if max_total is not None else Config.CAPTACION_DISTRIBUTION_DYNAMIC_MAX_TOTAL)
        self.availability_hours = int(
            availability_hours if availability_hours is not None
            else Config.CAPTACION_DISTRIBUTION_AVAILABILITY_MAX_AGE_HOURS
        )
        self.preview_seconds = int(
            preview_seconds if preview_seconds is not None
            else Config.CAPTACION_DISTRIBUTION_PREVIEW_TTL_SECONDS
        )
        self.bridge = DistributionBridge(
            db, distributor, portal="yapo", canonical_cap_supported=True,
            max_per_agent_limit=self.max_per_agent, max_total_limit=self.max_total,
            availability_hours=self.availability_hours, preview_seconds=self.preview_seconds,
        )
        self.module = DistributionModule(
            db, {"yapo": self.bridge}, canonical_is_executive, manifest_resolver=manifest_resolver,
        )

    def catalog_data(self, *, portal="yapo", days=14) -> dict[str, Any]:
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 90:
            raise ValueError("La ventana debe estar entre 1 y 90 días")
        lots = self.module.recent_batches(portal, days=days)
        roster = self.module.executives()
        communes = sorted({
            normalized for row in lots for value in (row.get("communes") or [])
            if (normalized := _commune(value))
        })
        coverage = {
            commune: {
                "executive_ids": roster["coverage"].get(commune, []),
                "executive_names": [
                    row["nombre"] for row in roster["executives"]
                    if row["id"] in set(roster["coverage"].get(commune, []))
                ],
            }
            for commune in communes
        }
        return {
            "portal": portal,
            "days": days,
            "lots": [{
                "batch_id": str(row.get("_id") or ""),
                "latest_observed_at": row.get("latest_observed_at"),
                "ids": int(row.get("recent_ids") or 0),
                "potential": int(row.get("potential") or 0),
                "communes": sorted({c for raw in row.get("communes") or [] if (c := _commune(raw))}),
                "scope": row.get("scope"),
            } for row in lots],
            "executives": roster["executives"],
            "commune_coverage": coverage,
            "limits": {
                "max_per_executive": self.max_per_agent,
                "max_total": self.max_total,
                "availability_hours": self.availability_hours,
                "preview_seconds": self.preview_seconds,
            },
            "automation_enabled": False,
        }

    def preview(
        self,
        *,
        portal: str,
        batches: list[str],
        days: int,
        states: list[str],
        communes: list[str] | None,
        total: int,
        per_agent: int,
        target_executive_id: str | None,
        actor_id: str,
        session_fingerprint: str,
    ) -> dict[str, Any]:
        if portal != "yapo":
            raise ValueError("Solo YAPO está habilitado; otros portales requieren su adaptador validado")
        total = _bounded_positive(total, self.max_total, "Cantidad total")
        per_agent = _bounded_positive(per_agent, self.max_per_agent, "Límite por ejecutivo")
        states = sorted(set(str(value).strip() for value in states if str(value).strip()))
        if not states or not set(states) <= set(STATES):
            raise ValueError("Selecciona clasificaciones permitidas")
        selected_communes = sorted({_commune(value) for value in communes or [] if _commune(value)})
        if target_executive_id:
            executive_ids = {row["id"] for row in self.module.executives()["executives"]}
            if str(target_executive_id) not in executive_ids:
                raise ValueError("El ejecutivo no está activo o no puede recibir captaciones")
        result = self.module.preview(
            portal, batches, days=days, states=states, target_executive_id=target_executive_id,
            per_agent=per_agent, total=total, communes=selected_communes,
        )
        scope = result.get("scope") or {
            "portal": portal, "batches": [], "ids": [], "unique_count": 0,
            "batch_memberships": 0,
        }
        plan = result.get("plan") or []
        if not plan:
            return {
                "scope": {key: value for key, value in scope.items() if key != "ids"},
                "eligible_count": int(result.get("prechecked") or 0),
                "plan": [], "excluded": result.get("excluded") or {},
                "canonical_metrics": result.get("canonical_metrics") or {},
                "token": None, "reason": "SIN_CANDIDATOS_ELEGIBLES",
            }

        ids = sorted({str(row["listing_id"]) for row in plan})
        docs = list(self.db["propiedades_captacion"].find(
            {"origen": portal, "listing_id": {"$in": ids}},
            {"listing_id": 1, "classification": 1, "yapo_batch_classification.state": 1,
             "availability_status": 1, "availability_checked_at": 1,
             "comuna_slug": 1, "comuna": 1,
             "pipeline_complete": 1, "processing_state": 1,
             "html_validation_status": 1, "filter_status": 1,
             "operational_collection_hold": 1, "operational_batch_incomplete": 1,
             "yapo_operational_item_verified": 1,
             "gestion.semantic_review_hold": 1},
        ))
        snapshots = {str(doc["listing_id"]): _snapshot(doc) for doc in docs if doc.get("listing_id") is not None}
        if set(ids) != set(snapshots):
            return {
                "scope": {key: value for key, value in scope.items() if key != "ids"},
                "eligible_count": len(result.get("plan") or []), "plan": [],
                "excluded": {"cambio_durante_simulacion": len(set(ids) - set(snapshots))},
                "token": None, "reason": "CAMBIO_DURANTE_SIMULACION",
            }
        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        record = {
            "_id": hashlib.sha256(token.encode("ascii")).hexdigest(),
            "actor_id": str(actor_id),
            "session_digest": _session_digest(str(actor_id), session_fingerprint),
            "status": "PREPARED",
            "portal": portal,
            "batches": sorted(set(str(value) for value in batches)),
            "days": days,
            "listing_ids": ids,
            "states": states,
            "communes": selected_communes,
            "total_limit": total,
            "per_agent_limit": per_agent,
            "target_executive_id": str(target_executive_id) if target_executive_id else None,
            "plan": plan,
            "snapshots": snapshots,
            "canonical_metrics": result.get("canonical_metrics") or {},
            "created_at": now,
            "expires_at": now + timedelta(seconds=self.preview_seconds),
            "automation_enabled": False,
        }
        self.db[PLAN_COLLECTION].insert_one(record)
        self.db[HISTORY_COLLECTION].insert_one({
            "_id": f"preview:{record['_id']}", "kind": "preview", "status": "PREPARED",
            "portal": portal, "batches": record["batches"], "ids": ids,
            "plan": plan, "created_at": now, "actor_id": str(actor_id),
        })
        public_scope = {key: value for key, value in scope.items() if key != "ids"}
        return {
            "scope": public_scope, "eligible_count": int(result.get("prechecked") or 0),
            "plan": plan, "excluded": result.get("excluded") or {},
            "canonical_metrics": result.get("canonical_metrics") or {}, "token": token,
            "expires_at": record["expires_at"], "automation_enabled": False,
        }

    def confirm(self, *, token: str, actor_id: str, session_fingerprint: str) -> dict[str, Any]:
        if not isinstance(token, str) or len(token) > 200:
            raise ValueError("Simulación inválida o expirada; vuelve a simular")
        digest = hashlib.sha256(token.encode("ascii", errors="ignore")).hexdigest()
        session_digest = _session_digest(str(actor_id), session_fingerprint)
        now = datetime.now(timezone.utc)
        plan_doc = self.db[PLAN_COLLECTION].find_one_and_update(
            {"_id": digest, "actor_id": str(actor_id), "session_digest": session_digest,
             "status": "PREPARED", "expires_at": {"$gt": now}},
            {"$set": {"status": "CONFIRMING", "confirmation_started_at": now}},
            return_document=ReturnDocument.AFTER,
        )
        if not plan_doc:
            raise ValueError("Simulación inexistente, usada, de otra sesión o expirada")
        ids = [str(value) for value in plan_doc.get("listing_ids") or []]
        current = {str(row.get("listing_id")): row for row in self.db["propiedades_captacion"].find(
            {"origen": plan_doc["portal"], "listing_id": {"$in": ids}},
            {"listing_id": 1, "classification": 1, "yapo_batch_classification.state": 1,
             "availability_status": 1, "availability_checked_at": 1,
             "operational_collection_hold": 1, "operational_batch_incomplete": 1,
             "yapo_operational_item_verified": 1,
             "pipeline_complete": 1, "processing_state": 1, "html_validation_status": 1,
             "filter_status": 1, "comuna_slug": 1, "comuna": 1,
             "batch_id": 1, "last_discovery_batch_id": 1, "last_processing_batch_id": 1,
             "mongo_last_acknowledged_batch_id": 1, "gestion.semantic_review_hold": 1},
        ) if row.get("listing_id") is not None}
        stale = []
        for listing_id in ids:
            doc = current.get(listing_id)
            if not doc or _snapshot(doc) != plan_doc.get("snapshots", {}).get(listing_id):
                stale.append(listing_id)
        eligible, _ = self.bridge._check(
            ids, set(plan_doc.get("states") or []), batches=plan_doc.get("batches"),
            communes=plan_doc.get("communes"),
        )
        stale.extend(sorted(set(ids) - eligible))
        stale = sorted(set(stale))
        if stale:
            self.db[PLAN_COLLECTION].update_one(
                {"_id": digest, "status": "CONFIRMING"},
                {"$set": {"status": "STALE", "reconciled_at": now,
                           "stale_listing_ids": stale}},
            )
            raise ValueError("Cambió la elegibilidad desde la simulación; no se asignó nada")

        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in plan_doc.get("plan") or []:
            if str(row.get("listing_id") or "") not in set(ids):
                self.db[PLAN_COLLECTION].update_one({"_id": digest}, {"$set": {"status": "RECONCILIATION_REQUIRED"}})
                raise ValueError("El plan persistido excede el alcance confirmado")
            groups[str(row["executive_id"])].append(row)
        outcomes = []
        uncertain = False
        for executive_id, rows in groups.items():
            group_ids = [str(row["listing_id"]) for row in rows]
            try:
                returned = self.distributor(
                    trigger_source="dynamic_yapo_distribution_ui_confirmed",
                    dry_run=False, candidate_portal=plan_doc["portal"],
                    candidate_listing_ids=group_ids, candidate_batch_ids=plan_doc["batches"],
                    candidate_classifications=plan_doc["states"],
                    candidate_communes=plan_doc["communes"],
                    candidate_guards={listing_id: {
                        **plan_doc["snapshots"][listing_id],
                        "classification_document": current[listing_id].get("classification") or {},
                        "has_comuna_slug": "comuna_slug" in current[listing_id],
                        "comuna_slug_value": current[listing_id].get("comuna_slug"),
                        "has_comuna": "comuna" in current[listing_id],
                        "comuna_value": current[listing_id].get("comuna"),
                        "has_batch_classification_state": (
                            isinstance(current[listing_id].get("yapo_batch_classification"), dict)
                            and "state" in current[listing_id].get("yapo_batch_classification", {})
                        ),
                        "yapo_batch_classification_state": _nested(
                            current[listing_id], "yapo_batch_classification.state"
                        ),
                    } for listing_id in group_ids},
                    target_executive_id=executive_id, batch_size=len(group_ids),
                    max_per_agent=plan_doc["per_agent_limit"],
                )
                if isinstance(returned, bool) or not isinstance(returned, int):
                    raise RuntimeError("Resultado canónico no conciliable")
            except Exception as exc:
                uncertain = True
                outcomes.append({"executive_id": executive_id, "requested": len(group_ids),
                                 "assigned": None, "error_type": type(exc).__name__})
                break
            readback = list(self.db["propiedades_captacion"].find(
                {"origen": plan_doc["portal"], "listing_id": {"$in": group_ids}},
                {"listing_id": 1, "gestion.ejecutivo_id": 1},
            ))
            confirmed = {
                str(row.get("listing_id")) for row in readback
                if str((row.get("gestion") or {}).get("ejecutivo_id") or "") == executive_id
            }
            outcomes.append({"executive_id": executive_id, "requested": len(group_ids),
                             "returned_count": returned, "assigned": len(confirmed),
                             "confirmed_listing_ids": sorted(confirmed),
                             "reconciliation_required": len(confirmed) != returned})
            if len(confirmed) != returned:
                uncertain = True
                break
        assigned_ids = sorted({
            listing_id for outcome in outcomes for listing_id in outcome.get("confirmed_listing_ids", [])
        })
        complete = not uncertain and len(assigned_ids) == len(plan_doc.get("plan") or [])
        final_status = "CONFIRMED" if complete else "PARTIAL_RECONCILIATION_REQUIRED" if assigned_ids else "RECONCILIATION_REQUIRED"
        result = {
            "requested": len(plan_doc.get("plan") or []), "confirmed_count": len(assigned_ids),
            "confirmed_listing_ids": assigned_ids, "results": outcomes,
            "complete": complete, "status": final_status,
        }
        self.db[PLAN_COLLECTION].update_one(
            {"_id": digest, "status": "CONFIRMING"},
            {"$set": {"status": final_status, "result": result, "finished_at": datetime.now(timezone.utc)}},
        )
        self.db[HISTORY_COLLECTION].insert_one({
            "_id": f"confirm:{digest}", "kind": "confirmation", "status": final_status,
            "portal": plan_doc["portal"], "batches": plan_doc["batches"],
            "ids": plan_doc["listing_ids"], "result": result,
            "created_at": datetime.now(timezone.utc), "actor_id": str(actor_id),
        })
        return result

    def enqueue_availability_refresh(
        self, *, portal: str, batches: list[str], days: int, actor_id: str,
    ) -> dict[str, Any]:
        if portal != "yapo":
            raise ValueError("Solo YAPO tiene verificador de disponibilidad habilitado")
        scope = self.module.catalog.resolve(portal, batches, days=days)
        if not scope["ids"]:
            return {"status": "EMPTY", "queued": 0}
        now = datetime.now(timezone.utc)
        request_key = hashlib.sha256(
            (portal + "\0" + "\0".join(sorted(set(batches))) + "\0" + "\0".join(scope["ids"])).encode("utf-8")
        ).hexdigest()
        collection = self.db[AVAILABILITY_COLLECTION]
        existing = collection.find_one({"request_key": request_key, "status": {"$in": ["QUEUED", "RUNNING"]}})
        if existing:
            return {"status": str(existing.get("status")), "request_id": str(existing.get("_id")),
                    "queued": len(existing.get("listing_ids") or []), "reused": True}
        from uuid import uuid4
        request_id = str(uuid4())
        collection.insert_one({
            "_id": request_id, "request_key": request_key, "portal": portal,
            "batch_ids": sorted(set(batches)), "listing_ids": scope["ids"],
            "status": "QUEUED", "source": "CRM_dynamic_distribution_ui",
            "requested_by": str(actor_id), "created_at": now,
            "automation_enabled": False, "force_refresh": True,
        })
        return {"status": "QUEUED", "request_id": request_id, "queued": len(scope["ids"]), "reused": False}

    def history(self, *, limit=50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        rows = self.db[HISTORY_COLLECTION].find(
            {}, {"kind": 1, "status": 1, "portal": 1, "batches": 1, "ids": 1,
                 "plan": 1, "result": 1, "created_at": 1, "actor_id": 1},
        ).sort("created_at", -1).limit(limit)
        return list(rows)
