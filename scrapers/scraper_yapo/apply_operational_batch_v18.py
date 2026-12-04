"""Safely persist a cached V18 Yapo reclassification to URLS.propiedades_captacion.

This command never contacts Yapo or an AI service. It only updates an exact,
pre-existing batch, backs up every matched document first, uses ``$set`` only,
and leaves removed listings untouched.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scrapers.scraper_yapo.operational_classifier import VERSION

DATABASE = "URLS"
COLLECTION = "propiedades_captacion"
PORTAL = "yapo"
REMOVED_STATES = {"DESACTIVADO", "AD_REMOVED", "REMOVED", "ELIMINADO"}
CANONICAL_STATES = {
    "DUEÑO_SEGURO": "OWNER_CONFIRMED",
    "DUEÑO_PROBABLE": "OWNER_PROBABLE",
    "CORREDOR_SEGURO": "BROKER_CONFIRMED",
    "CORREDOR_PROBABLE": "BROKER_PROBABLE",
    "INCIERTO": "UNCERTAIN",
}
PRESERVED_OPERATIONAL_FIELDS = (
    "gestion", "asignacion", "asignaciones", "assigned_to", "assigned_executive",
    "executive_assignments", "historial_gestion", "management_history",
    "captacion_management_events", "captacion_management_date", "fecha_ultima_gestion",
)
PRESERVED_MANUAL_FIELDS = (
    "manual_review", "manual_review_required", "manual_review_batches",
    "manual_audit_observations", "manual_decision", "manual_classification",
)


def _manual_evidence(document: dict[str, Any]) -> bool:
    from scrapers.scraper_yapo.mongo_store import MongoStore

    classification = document.get("classification") if isinstance(document.get("classification"), dict) else {}
    return (
        MongoStore._human_confirmed_classification(classification, document)
        or MongoStore._has_manual_audit_evidence(document)
    )


def _classification(row: dict[str, Any]) -> dict[str, Any]:
    value = row.get("classification")
    if not isinstance(value, dict):
        raise ValueError("La fila local no contiene clasificación V18.")
    if value.get("classifier_version") != VERSION:
        raise ValueError("La fila local no pertenece al clasificador V18 esperado.")
    if value.get("deepseek_call_executed") is True or row.get("deepseek_call_executed") is True:
        raise ValueError("La fila reporta una llamada de IA; se cancela la persistencia.")
    state = str(value.get("state") or "").upper()
    if state not in CANONICAL_STATES:
        raise ValueError(f"Estado automático V18 no válido: {state!r}.")
    return value


def _snapshot_fields(row: dict[str, Any], classification: dict[str, Any]) -> dict[str, Any]:
    evidence = classification.get("evidence") or []
    if isinstance(evidence, str):
        evidence = [evidence]
    audit = classification.get("property_activity_audit")
    return {
        "state": classification["state"],
        "classification_filter": classification.get("classification_filter") or "",
        "reason": classification.get("reason") or classification.get("classification_reason") or "",
        "evidence": evidence[:8] if isinstance(evidence, list) else [],
        "source": classification.get("source") or "offline_reclassification",
        "classifier_version": VERSION,
        "confidence": classification.get("confidence"),
        "batch_id": row.get("batch_id") or row.get("run_id") or "",
        "classified_at": classification.get("classified_at") or row.get("processed_at") or datetime.now(timezone.utc).isoformat(),
        "property_activity_audit": audit if isinstance(audit, dict) else {},
        "decisive_listing_ids": classification.get("decisive_listing_ids") or [],
        "decisive_ads_source": classification.get("decisive_ads_source") or "",
        "classification_rule_ids": classification.get("classification_rule_ids") or [],
        "distinct_property_metadata_incomplete": bool(classification.get("distinct_property_metadata_incomplete")),
    }


def _state_from_existing(document: dict[str, Any]) -> str:
    classification = document.get("classification") if isinstance(document.get("classification"), dict) else {}
    raw = str(
        classification.get("state") or classification.get("yapo_classifier_state")
        or (document.get("yapo_batch_classification") or {}).get("state") or ""
    ).upper()
    if raw in CANONICAL_STATES:
        return raw
    return {value: key for key, value in CANONICAL_STATES.items()}.get(raw, raw)


def _photo_url(value: Any) -> str:
    if isinstance(value, dict):
        value = next((value.get(key) for key in ("url", "src", "image_url") if value.get(key)), "")
    value = str(value or "").strip()
    return value if value.startswith("https://") else ""


def build_set_payload(existing: dict[str, Any], row: dict[str, Any]) -> tuple[dict[str, Any], bool, str]:
    """Return dotted ``$set`` values, manual-preservation flag, and visible state."""
    classification = _classification(row)
    state = classification["state"]
    manual = _manual_evidence(existing)
    visible_state = _state_from_existing(existing) if manual else state
    values: dict[str, Any] = {
        f"yapo_batch_classification.{key}": value
        for key, value in _snapshot_fields(row, classification).items()
    }

    if not manual:
        canonical = CANONICAL_STATES[state]
        classifier_fields = (
            "classification_filter", "classifier_version", "classification_reason", "commercial_route",
            "confidence", "confidence_type", "evidence_strength", "reason", "source", "evidence",
            "broker_evidence", "owner_evidence", "contradictions", "requires_review", "review_reason",
            "deepseek_call_executed", "deepseek_required", "deepseek_status", "classification_rule_ids",
            "property_activity_audit", "decisive_listing_ids", "decisive_ads_source",
            "observed_publisher_listing_ids", "distinct_property_metadata_incomplete",
            "profile_identity_signal", "family_or_representative_signals", "owner_support_signals",
            "owner_corroboration", "text_brand_mentions", "text_analysis_mode", "text_weak_evidence",
            "assignment_ready", "exclude_from_assignment", "assignment_block_reasons",
        )
        for key in classifier_fields:
            if key in classification:
                values[f"classification.{key}"] = classification[key]
        values.update({
            "classification.state": state,
            "classification.classification_state": state,
            "classification.final_state": state,
            "classification.effective_state": state,
            "classification.operational_state": state,
            "classification.yapo_classifier_state": state,
            "classification.final": canonical,
            "classification.identity_classification": canonical,
            "classification.state_source": "yapo_operational_v18",
            "classification_filter": classification.get("classification_filter") or "",
            "commercial_route": classification.get("commercial_route") or "",
            "assignment_ready": bool(classification.get("assignment_ready")),
            "exclude_from_assignment": bool(classification.get("exclude_from_assignment")),
            "classification_evidence": classification.get("evidence") or [],
            "classification_reason": classification.get("reason") or classification.get("classification_reason") or "",
            "classification_state": state,
        })

    # Store at most one image for an uncertain visible CRM state. Clearing with
    # empty values uses $set and retains the history of other document fields.
    photo = ""
    if visible_state == "INCIERTO":
        candidates = row.get("images") or row.get("image_urls") or row.get("enlaces_fotos") or []
        if isinstance(candidates, (str, dict)):
            candidates = [candidates]
        photo = next((_photo_url(item) for item in candidates if _photo_url(item)), "")
        if not photo:
            old = existing.get("images") or existing.get("image_urls") or existing.get("main_image_url") or []
            if isinstance(old, (str, dict)):
                old = [old]
            photo = next((_photo_url(item) for item in old if _photo_url(item)), "")
    values["images"] = [photo] if photo else []
    values["image_urls"] = [photo] if photo else []
    values["main_image_url"] = photo
    return values, manual, visible_state


def _load_rows(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    rows = data if isinstance(data, list) else data.get("records", data.get("items", []))
    if not isinstance(rows, list):
        raise ValueError("El archivo local no contiene una lista de fichas.")
    ids = [str(row.get("listing_id") or "").strip() for row in rows]
    if any(not value for value in ids) or len(set(ids)) != len(ids):
        raise ValueError("La extracción local tiene IDs vacíos o duplicados.")
    for row in rows:
        _classification(row)
    return rows


def _write_backup(documents: list[dict[str, Any]], backup_path: Path) -> str:
    from bson import json_util

    backup_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = backup_path.with_suffix(backup_path.suffix + ".tmp")
    if backup_path.exists() or temporary.exists():
        raise FileExistsError(f"El archivo de respaldo ya existe: {backup_path}")
    digest = hashlib.sha256()
    count = 0
    with temporary.open("x", encoding="utf-8", newline="\n") as handle:
        for document in documents:
            line = json_util.dumps(document, ensure_ascii=False, separators=(",", ":")) + "\n"
            handle.write(line)
            digest.update(line.encode("utf-8"))
            count += 1
        handle.flush()
        os.fsync(handle.fileno())
    if count != len(documents):
        temporary.unlink(missing_ok=True)
        raise IOError("El respaldo quedó incompleto.")
    temporary.replace(backup_path)
    return digest.hexdigest()


def _read_backup(backup_path: Path) -> tuple[list[dict[str, Any]], str]:
    from bson import json_util

    digest = hashlib.sha256()
    documents: list[dict[str, Any]] = []
    with backup_path.open("rb") as handle:
        for raw in handle:
            digest.update(raw)
            if raw.strip():
                documents.append(json_util.loads(raw.decode("utf-8")))
    return documents, digest.hexdigest()


def _is_removed(document: dict[str, Any]) -> bool:
    value = str(document.get("availability_status") or document.get("listing_status") or "").upper()
    return value in REMOVED_STATES


def apply_active_rows(collection: Any, batch_id: str, by_id: dict[str, dict[str, Any]],
                      active_ids: set[str], row_by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Update each existing active record by exact ``_id``; never upsert."""
    stats: dict[str, Any] = {"matched": 0, "modified": 0, "manual_preserved": 0,
                             "visible_states": Counter(), "photos": Counter()}
    if active_ids != set(row_by_id):
        raise ValueError("Las fichas V18 locales no coinciden exactamente con los IDs activos.")
    for identifier in sorted(active_ids):
        existing = by_id[identifier]
        if str(existing.get("availability_status") or "").upper() != "ACTIVO":
            raise ValueError("El selector de actualización solo admite fichas ACTIVO.")
        values, manual, visible_state = build_set_payload(existing, row_by_id[identifier])
        selector = {"_id": existing["_id"], "batch_id": batch_id,
                    "source_portal": PORTAL, "availability_status": "ACTIVO"}
        result = collection.update_one(selector, {"$set": values}, upsert=False)
        if result.matched_count != 1 or result.upserted_id is not None:
            raise RuntimeError(f"Actualización detenida: no hubo coincidencia única para ficha {identifier}.")
        stats["matched"] += result.matched_count
        stats["modified"] += result.modified_count
        stats["manual_preserved"] += int(manual)
        stats["visible_states"][visible_state] += 1
        stats["photos"]["one"] += int(visible_state == "INCIERTO" and bool(values["images"]))
        stats["photos"]["none"] += int(not values["images"])
    return stats


def run(args: argparse.Namespace) -> dict[str, Any]:
    from bson import BSON
    from pymongo import MongoClient, ReadPreference
    from pymongo.read_concern import ReadConcern
    from scrapers.scraper_yapo.config import AppConfig

    started = time.perf_counter()
    rows = _load_rows(Path(args.input))
    row_by_id = {str(row["listing_id"]): row for row in rows}
    config = AppConfig()
    if not config.mongo_uri:
        raise RuntimeError("MONGO_URI no configurado; no se conectó a MongoDB.")
    if args.apply and args.confirm_target != f"{DATABASE}.{COLLECTION}":
        raise RuntimeError(f"--confirm-target debe ser exactamente {DATABASE}.{COLLECTION}.")

    client = MongoClient(
        config.mongo_uri, read_preference=ReadPreference.PRIMARY,
        serverSelectionTimeoutMS=20000, connectTimeoutMS=15000,
        appname="procasa-yapo-v18-batch-reconciliation",
    )
    try:
        collection = client.get_database(DATABASE, read_concern=ReadConcern("majority"))[COLLECTION]
        batch_query = {"batch_id": args.batch_id, "source_portal": PORTAL}
        before = list(collection.find(batch_query))
        identifiers = [str(document.get("listing_id") or "").strip() for document in before]
        if len(before) != args.expected_total or len(set(identifiers)) != len(before) or any(not value for value in identifiers):
            raise RuntimeError(f"El lote objetivo no coincide: documentos={len(before)}, IDs únicos={len(set(identifiers))}.")
        by_id = dict(zip(identifiers, before))
        active = {identifier for identifier, document in by_id.items() if str(document.get("availability_status") or "").upper() == "ACTIVO"}
        removed = {identifier for identifier, document in by_id.items() if _is_removed(document)}
        if len(active) != args.expected_active or len(removed) != args.expected_total - args.expected_active:
            raise RuntimeError(f"Estados del lote inesperados: activos={len(active)}, retirados={len(removed)}.")
        if active != set(row_by_id):
            raise RuntimeError(f"El conjunto de HTML local no coincide: faltan={len(active-set(row_by_id))}, sobran={len(set(row_by_id)-active)}.")

        if args.verify_only:
            if not args.backup_path:
                raise RuntimeError("--verify-only requiere el respaldo preescritura en --backup-path.")
            backup_path = Path(args.backup_path)
            baseline, backup_sha256 = _read_backup(backup_path)
            baseline_ids = [str(document.get("listing_id") or "").strip() for document in baseline]
            if len(baseline) != args.expected_total or set(baseline_ids) != set(identifiers) or len(set(baseline_ids)) != len(baseline):
                raise RuntimeError("El respaldo preescritura no coincide con el lote actual.")
        else:
            baseline = before
            now = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = Path(args.backup_path) if args.backup_path else Path(args.backup_dir) / f"yapo_batch669_pre_v18_{now}.ndjson"
            backup_sha256 = _write_backup(baseline, backup_path)
        baseline_by_id = {str(document.get("listing_id") or ""): document for document in baseline}

        baseline_state_counts = Counter(str((document.get("yapo_batch_classification") or {}).get("state") or "SIN_SNAPSHOT") for document in baseline)
        manual_ids = {identifier for identifier, document in baseline_by_id.items() if identifier in active and _manual_evidence(document)}
        managed_ids = {identifier for identifier, document in baseline_by_id.items() if identifier in active and any(document.get(field) not in (None, "", [], {}) for field in PRESERVED_OPERATIONAL_FIELDS)}
        old_size = sum(len(BSON.encode(document)) for document in baseline)

        target_state_counts = Counter(str(row["classification"]["state"]) for row in rows)
        old_auto_by_id = {identifier: str((baseline_by_id[identifier].get("yapo_batch_classification") or {}).get("state") or "") for identifier in active}
        changed = sum(old_auto_by_id[identifier] != str(row_by_id[identifier]["classification"]["state"]) for identifier in active)
        counts: dict[str, Any] = {"matched": 0, "modified": 0, "manual_preserved": 0, "visible_states": Counter(), "photos": Counter()}
        if args.apply:
            counts = apply_active_rows(collection, args.batch_id, by_id, active, row_by_id)

        after = list(collection.find(batch_query)) if args.apply or args.verify_only else before
        after_by_id = {str(document.get("listing_id") or ""): document for document in after}
        errors: list[str] = []
        if len(after) != len(baseline) or set(after_by_id) != set(baseline_by_id):
            errors.append("El conjunto de documentos del lote cambió durante la conciliación.")
        if args.apply or args.verify_only:
            for identifier in active:
                old = baseline_by_id[identifier]
                new = after_by_id.get(identifier)
                if not new:
                    errors.append("ficha activa ausente en lectura posterior")
                    continue
                expected = row_by_id[identifier]["classification"]
                snapshot = new.get("yapo_batch_classification") or {}
                if snapshot.get("state") != expected.get("state") or snapshot.get("classifier_version") != VERSION:
                    errors.append("snapshot V18 no coincide")
                if snapshot.get("classification_filter") != expected.get("classification_filter"):
                    errors.append("filtro V18 no coincide")
                for field in ("property_activity_audit", "decisive_listing_ids", "decisive_ads_source", "classification_rule_ids", "distinct_property_metadata_incomplete"):
                    expected_value = _snapshot_fields(row_by_id[identifier], expected).get(field)
                    if snapshot.get(field) != expected_value:
                        errors.append(f"evidencia V18 {field} no coincide")
                        break
                if _manual_evidence(old) and new.get("classification") != old.get("classification"):
                    errors.append("clasificación manual modificada")
                if _manual_evidence(old):
                    for field in PRESERVED_MANUAL_FIELDS:
                        if new.get(field) != old.get(field):
                            errors.append("evidencia manual modificada")
                            break
                else:
                    actual_classification = new.get("classification") or {}
                    for field, expected_value in (
                        ("state", expected.get("state")),
                        ("classification_state", expected.get("state")),
                        ("effective_state", expected.get("state")),
                        ("classifier_version", VERSION),
                        ("classification_filter", expected.get("classification_filter")),
                        ("final", CANONICAL_STATES[expected.get("state")]),
                        ("exclude_from_assignment", bool(expected.get("exclude_from_assignment"))),
                    ):
                        if actual_classification.get(field) != expected_value:
                            errors.append(f"clasificación visible CRM no coincide: {field}")
                    if new.get("classification_state") != expected.get("state"):
                        errors.append("classification_state visible CRM no coincide")
                    if new.get("classification_filter") != expected.get("classification_filter"):
                        errors.append("filtro raíz visible CRM no coincide")
                    if new.get("commercial_route") != expected.get("commercial_route"):
                        errors.append("ruta comercial visible CRM no coincide")
                    if new.get("assignment_ready") is not bool(expected.get("assignment_ready")):
                        errors.append("barrera de asignación visible CRM no coincide")
                    if new.get("exclude_from_assignment") is not bool(expected.get("exclude_from_assignment")):
                        errors.append("exclusión de asignación visible CRM no coincide")
                for field in PRESERVED_OPERATIONAL_FIELDS:
                    if new.get(field) != old.get(field):
                        errors.append("gestión/asignación modificada")
                        break
                visible = _state_from_existing(new)
                images = new.get("images") or []
                if visible == "INCIERTO":
                    if len(images) != 1 or new.get("image_urls") != images or new.get("main_image_url") != images[0]:
                        errors.append("ficha incierta no conserva exactamente la primera imagen")
                elif images or new.get("image_urls") or new.get("main_image_url"):
                    errors.append("fotos persistidas en ficha no incierta")
            for identifier in removed:
                if BSON.encode(baseline_by_id[identifier]) != BSON.encode(after_by_id[identifier]):
                    errors.append("publicación retirada modificada")

        new_size = sum(len(BSON.encode(document)) for document in after)
        final_visible_counts = Counter(_state_from_existing(document) or "SIN_CLASIFICAR" for document in after if str(document.get("availability_status") or "").upper() == "ACTIVO")
        final_snapshot_counts = Counter(str((document.get("yapo_batch_classification") or {}).get("state") or "SIN_SNAPSHOT") for document in after if str(document.get("availability_status") or "").upper() == "ACTIVO")
        report = {
            "status": "verified" if (args.apply or args.verify_only) and not errors else "dry_run" if not (args.apply or args.verify_only) else "readback_mismatch",
            "database": DATABASE, "collection": COLLECTION, "batch_id": args.batch_id,
            "source_file": str(Path(args.input)), "backup_file": str(backup_path), "backup_sha256": backup_sha256,
            "documents_before": len(baseline), "documents_after": len(after), "active_expected": len(active),
            "active_reprocessed": len(rows), "removed_untouched": len(removed), "manual_evidence_preserved": len(manual_ids),
            "managed_or_assigned_preserved": len(managed_ids), "inserts": 0, "upserts": 0,
            "matched_updates": counts["matched"], "modified_updates": counts["modified"],
            "automatic_snapshot_transitions": changed, "snapshot_counts_before": dict(baseline_state_counts),
            "snapshot_counts_after": dict(final_snapshot_counts), "visible_crm_counts_after": dict(final_visible_counts),
            "offline_v18_counts": dict(target_state_counts), "photos_after": dict(counts["photos"]),
            "bson_bytes_before": old_size, "bson_bytes_after": new_size,
            "mean_bson_bytes_before": round(old_size / len(before), 2) if before else 0,
            "mean_bson_bytes_after": round(new_size / len(after), 2) if after else 0,
            "elapsed_seconds": round(time.perf_counter() - started, 3), "errors": errors,
            "mongo_writes": counts["modified"] if args.apply else 0, "yapo_requests": 0, "flashproxy_requests": 0, "ai_calls": 0,
        }
        report_path = Path(args.report_path) if args.report_path else backup_path.with_name(backup_path.stem.replace("pre_v18", "v18_reconcile") + ".json")
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        if errors:
            raise RuntimeError("La lectura posterior detectó discrepancias; revisar el reporte y el respaldo local.")
        return report
    finally:
        client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="JSON local de las 651 clasificaciones V18")
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--backup-dir", required=True, help="Directorio local fuera del repositorio")
    parser.add_argument("--backup-path", default="", help="Ruta NDJSON única opcional para el respaldo")
    parser.add_argument("--report-path", default="", help="Ruta local para el resumen agregado")
    parser.add_argument("--expected-total", type=int, default=669)
    parser.add_argument("--expected-active", type=int, default=651)
    parser.add_argument("--apply", action="store_true", help="Aplicar $set solo a fichas ACTIVO ya existentes")
    parser.add_argument("--verify-only", action="store_true", help="Solo lectura posterior, comparada con --backup-path")
    parser.add_argument("--confirm-target", default="", help="Debe ser URLS.propiedades_captacion al aplicar")
    args = parser.parse_args()
    if args.apply and args.verify_only:
        parser.error("--apply y --verify-only son excluyentes.")
    result = run(args)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
