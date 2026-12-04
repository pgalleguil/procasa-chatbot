from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

try:
    from .config import AppConfig
except ImportError:  # direct script execution
    from config import AppConfig
try:
    from owner_probability import apply_owner_probability_to_document
except ImportError:  # direct execution from scraper/
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from owner_probability import apply_owner_probability_to_document

try:
    from comuna_utils import normalize_commune_slug
except ImportError:  # direct execution from scraper/
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from comuna_utils import normalize_commune_slug

try:
    from pymongo import MongoClient  # type: ignore
except Exception:  # pragma: no cover
    MongoClient = None  # type: ignore


_YAPO_COMPACT_DROP_FIELDS = {
    "html", "raw_html", "details", "body_text", "body_text_excerpt", "raw_attributes",
    "attributes", "publisher_history", "classification_previous", "classification_evidence",
    "classification_debug", "publisher_identity_candidates", "description_sources",
    "description_summary", "source_url", "source_page_url", "source_search_url", "discovery_title",
    "discovery_seller", "discovery_commune_evidence", "filter_validation", "html_path",
    "html_source_path", "image_urls", "enlaces_fotos", "main_image_url",
}


def _publisher_history_summary(history: Any) -> dict[str, Any]:
    rows = history if isinstance(history, list) else []

    def unique_values(primary: str, alternate: str | None = None, *, limit: int | None = None) -> list[str]:
        values = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            value = row.get(primary) or (row.get(alternate) if alternate else None)
            normalized = str(value or "").strip()
            if normalized:
                values.add(normalized)
        ordered = sorted(values)
        return ordered[:limit] if limit is not None else ordered

    return {
        "observed_records": len(rows),
        "distinct_listing_ids": len(unique_values("listing_id")),
        "communes": unique_values("comuna", limit=30),
        "operations": unique_values("operation", "operacion"),
        "property_types": unique_values("property_type", "tipo_propiedad"),
    }


def compact_yapo_payload(record: dict[str, Any]) -> dict[str, Any]:
    """Keep CRM-facing fields and evidence; remove parser duplicates and cache artifacts."""
    payload = dict(record)
    if str(payload.get("source_portal") or payload.get("origen") or "yapo").casefold() != "yapo":
        return payload
    details = payload.get("details") if isinstance(payload.get("details"), dict) else {}
    context = payload.get("publisher_profile_context") or details.get("publisher_profile_context")
    if isinstance(context, dict):
        payload["publisher_profile_context"] = {
            key: context[key] for key in (
                "seller_profile_id", "status", "reason", "observed_listing_count", "distinct_listing_count",
                "profile_enumeration_complete", "profile_observed_at", "local_batch_distinct_listing_count",
                "observed_communes", "observed_operations", "observed_property_types",
                "enumeration_scope",
            ) if key in context
        }
    history = payload.get("publisher_history") or details.get("publisher_history")
    if isinstance(history, list) and history:
        payload["publisher_history_summary"] = _publisher_history_summary(history)
    more_ads = payload.get("publisher_more_ads") or details.get("publisher_more_ads")
    nested_ads = details.get("publisher_more_ads")
    if isinstance(nested_ads, dict) and (not isinstance(more_ads, dict) or not more_ads.get("real_estate_listing_ids")):
        if str(nested_ads.get("publisher_profile_id") or "") and str(nested_ads.get("publisher_profile_id")) == str(payload.get("seller_profile_id") or details.get("seller_profile_id") or ""):
            more_ads = nested_ads
    if isinstance(more_ads, dict):
        ids = more_ads.get("real_estate_listing_ids") or more_ads.get("listing_ids") or []
        payload["publisher_more_ads"] = {
            key: more_ads[key] for key in ("status", "publisher_name", "observed_listing_count", "profile_url") if key in more_ads
        }
        # Preserve compact, auditable attribution, not just the count.
        # Otherwise a Mongo-only replay cannot distinguish the seller rail
        # from unrelated suggestions and may silently revert to INCIERTO.
        payload["publisher_more_ads"].update({
            key: more_ads[key] for key in ("publisher_profile_id", "heading_text", "source")
            if key in more_ads
        })
        verified_ids = sorted({str(value) for value in more_ads.get("real_estate_listing_ids", [])
                               if str(value).isdigit()})
        attributed_ids = {str(value) for value in more_ads.get("listing_ids", [])
                          if str(value).isdigit()}
        verified_ids = [value for value in verified_ids if value in attributed_ids]
        if verified_ids:
            payload["publisher_more_ads"]["listing_ids"] = verified_ids
            payload["publisher_more_ads"]["real_estate_listing_ids"] = verified_ids
        cards = [card for card in more_ads.get("real_estate_listing_cards", [])
                 if isinstance(card, dict) and str(card.get("listing_id") or "") in verified_ids]
        if cards:
            payload["publisher_more_ads"]["real_estate_listing_cards"] = [
                {key: card[key] for key in ("listing_id", "title", "comuna", "comuna_slug", "direccion_exacta", "url", "card_text", "operation", "property_type", "precio_uf", "precio_clp", "dormitorios", "banos", "m2_construidos", "m2_totales") if key in card}
                for card in cards
            ]
        # A legacy count is useful for audit only; it is not a list of verified IDs.
        old_count = more_ads.get("real_estate_listing_count")
        payload["publisher_more_ads"]["real_estate_listing_count"] = (
            len(set(str(value) for value in ids if value)) if ids
            else old_count if isinstance(old_count, int) and old_count >= 0 else 0
        )
    provenance = payload.get("publisher_field_provenance") or details.get("publisher_field_provenance")
    if isinstance(provenance, dict):
        keep = {key: provenance[key] for key in ("publicador_visible", "seller_name", "seller_jsonld_name", "contact_name", "contact_logo_alt", "listing_advertiser") if key in provenance}
        if keep:
            payload["publisher_field_provenance"] = keep
    # Retain the full verified description when compacting nested parser details.
    # Never replace it with a summary or silently choose a shorter copy.
    candidates = [str(source.get(key) or "") for source in (payload, details)
                  for key in ("description", "descripcion") if source.get(key)]
    if candidates:
        full = max(candidates, key=len)
        mismatch = any(value != full for value in candidates)
        payload["description"] = payload["descripcion"] = full
        payload["descripcion_len"] = len(full)
        payload["body_text_len"] = len(full)
        payload["descripcion_is_truncated"] = bool(payload.get("descripcion_is_truncated") or details.get("descripcion_is_truncated") or mismatch)
        if mismatch:
            payload["description_truncation_reason"] = "description_copy_mismatch"
    for key in _YAPO_COMPACT_DROP_FIELDS:
        payload.pop(key, None)
    classification = payload.get("classification") if isinstance(payload.get("classification"), dict) else {}
    images = payload.get("images") or []
    if isinstance(images, str):
        images = [images]
    if classification.get("state") == "INCIERTO" and isinstance(images, list) and images:
        first = images[0]
        photo = first if isinstance(first, str) else next((first.get(k) for k in ("url", "src", "image_url") if first.get(k)), "") if isinstance(first, dict) else ""
        payload["images"] = [photo] if isinstance(photo, str) and photo.startswith("https://") else []
    else:
        payload["images"] = []
    return payload


@dataclass(slots=True)
class MongoStore:
    config: AppConfig
    client: Any | None = None

    def connect(self, *, write_timeout_ms: int = 15000, socket_timeout_ms: int = 20000) -> Any:
        if self.client is not None:
            return self.client
        if not self.config.mongo_uri:
            raise RuntimeError("MONGO_URI no configurado.")
        if MongoClient is None:
            raise RuntimeError("pymongo no está instalado.")
        # Majority acknowledgement means the local outbox does not mark a
        # publication saved after a primary-only write acknowledgement.
        self.client = MongoClient(
            self.config.mongo_uri,
            retryWrites=True,
            w="majority",
            wtimeoutMS=max(1000, int(write_timeout_ms)),
            serverSelectionTimeoutMS=8000,
            connectTimeoutMS=8000,
            socketTimeoutMS=max(1000, int(socket_timeout_ms)),
        )
        return self.client

    def collection(self) -> Any:
        client = self.connect()
        return client[self.config.mongo_db][self.config.mongo_collection]

    def register_pending_discovery(self, record: dict[str, Any]) -> dict[str, Any]:
        """Record discovery without replacing any validated listing fields."""
        url = str(record.get("url") or record.get("canonical_url") or "").strip()
        listing_id = str(record.get("listing_id") or self._listing_id_from_url(url) or "").strip()
        batch_id = str(record.get("batch_id") or record.get("run_id") or "").strip()
        if not listing_id or not url or not batch_id:
            raise ValueError("La publicación descubierta requiere ID, URL y lote.")
        query = self._yapo_identity_query({**record, "listing_id": listing_id, "url": url})
        collection = self.collection()
        now = datetime.now(timezone.utc).isoformat()
        pending_fields = {
            "last_discovered_at": str(record.get("discovered_at") or now),
            "last_discovery_batch_id": batch_id,
            "processing_state": "PENDING_PROCESSING",
            "updated_at": now,
        }
        existing = collection.find_one(query, {"_id": 1})
        if existing:
            result = collection.update_one(query, {"$set": pending_fields})
            return {"inserted": False, "matched_count": result.matched_count,
                    "modified_count": result.modified_count, "acknowledged": True}

        document = {
            "source": "Yapo.cl",
            "source_portal": "yapo",
            "origen": "yapo",
            "schema_version": "yapo_propiedades_v1",
            "listing_id": listing_id,
            "url": url,
            "canonical_url": str(record.get("canonical_url") or url),
            "batch_id": batch_id,
            "run_id": batch_id,
            "discovered_at": str(record.get("discovered_at") or now),
            "last_discovered_at": str(record.get("discovered_at") or now),
            "last_discovery_batch_id": batch_id,
            "processing_state": "DISCOVERED_PENDING",
            "scrape_stage": "discovered_pending",
            "mongo_write_executed": False,
            "mongo_persistence_state": "PENDING_SYNC",
            "operational_collection_hold": True,
            "manual_review_required": True,
            "assignment_ready": False,
            "exclude_from_assignment": True,
            "created_at": now,
            "updated_at": now,
        }
        try:
            result = collection.insert_one(document)
            return {"inserted": True, "inserted_id": result.inserted_id,
                    "matched_count": 0, "modified_count": 0, "acknowledged": True}
        except Exception as exc:
            # The unique (origen, listing_id) index also makes concurrent
            # discovery idempotent. Reconcile the winner; do not retry insert.
            try:
                from pymongo.errors import DuplicateKeyError
            except Exception:  # pragma: no cover - only when pymongo is absent
                DuplicateKeyError = ()  # type: ignore[assignment]
            if DuplicateKeyError and isinstance(exc, DuplicateKeyError):
                existing = collection.find_one(query, {"_id": 1})
                if existing:
                    result = collection.update_one(query, {"$set": pending_fields})
                    return {"inserted": False, "matched_count": result.matched_count,
                            "modified_count": result.modified_count, "acknowledged": True}
            raise

    def update_processing_checkpoint(self, record: dict[str, Any], *, phase: str) -> dict[str, Any]:
        """Save extracted fields incrementally while leaving classification/CRM data alone."""
        if phase not in {"downloaded", "extracted"}:
            raise ValueError("Fase de persistencia incremental no reconocida.")
        url = str(record.get("url") or record.get("canonical_url") or "").strip()
        listing_id = str(record.get("listing_id") or self._listing_id_from_url(url) or "").strip()
        if not listing_id or not url:
            raise ValueError("La ficha requiere ID y URL para persistencia incremental.")
        query = self._yapo_identity_query({**record, "listing_id": listing_id, "url": url})
        fields = {
            "title", "description", "descripcion", "description_available",
            "precio_uf", "precio_clp", "precio_raw", "price_value", "price_currency",
            "price", "precio_moneda_original", "comuna", "comuna_slug", "region",
            "tipo_propiedad", "property_type", "operacion", "operation",
            "direccion_exacta", "m2_construidos", "m2_totales", "superficie_util",
            "superficie_total", "dormitorios", "banos", "estacionamientos",
            "availability_status", "availability_checked_at", "availability_source",
            "availability_evidence", "html_validation_status", "html_validation_reason",
            "fetch_source", "contact_name", "contact_phone", "contact_email",
            "contact_whatsapp_url", "contact_button_available", "contact_data_available",
            "contact_phone_data_available", "contact_email_data_available",
            "contact_whatsapp_data_available", "quality_score", "quality_score_components",
            "image_urls_count", "seller_name", "seller_profile_id", "seller_profile_url",
            "publicador_visible", "company_name", "broker_brand",
        }
        values: dict[str, Any] = {}
        for key in fields:
            value = record.get(key)
            if value is None or value == "" or value == [] or value == {}:
                continue
            values[key] = value
        now = datetime.now(timezone.utc).isoformat()
        values.update({
            "processing_state": "EXTRACTED" if phase == "extracted" else "DOWNLOADED",
            "last_processing_phase": phase,
            "last_processing_at": now,
            "last_processing_batch_id": str(record.get("batch_id") or record.get("run_id") or ""),
            "updated_at": now,
        })
        result = self.collection().update_one(query, {"$set": values})
        return {"matched_count": result.matched_count, "modified_count": result.modified_count,
                "acknowledged": True}

    def mark_persisted(self, record: dict[str, Any], *, batch_id: str) -> dict[str, Any]:
        """Persist the acknowledgement only after the preceding write was acknowledged."""
        url = str(record.get("url") or record.get("canonical_url") or "").strip()
        listing_id = str(record.get("listing_id") or self._listing_id_from_url(url) or "").strip()
        if not listing_id or not url:
            raise ValueError("La ficha requiere ID y URL para confirmar la escritura.")
        query = self._yapo_identity_query({**record, "listing_id": listing_id, "url": url})
        now = datetime.now(timezone.utc).isoformat()
        result = self.collection().update_one(query, {"$set": {
            "mongo_write_executed": True,
            "mongo_persistence_state": "ACKNOWLEDGED",
            "mongo_persisted_at": now,
            "mongo_last_acknowledged_batch_id": batch_id,
            "updated_at": now,
        }})
        if not result.matched_count:
            raise RuntimeError("MongoDB no devolvió el anuncio después de la escritura.")
        return {"matched_count": result.matched_count, "modified_count": result.modified_count,
                "acknowledged": True, "persisted_at": now}

    def mark_processing_pending(self, record: dict[str, Any], *, batch_id: str,
                                error_code: str = "") -> dict[str, Any]:
        """Record a retryable processing state without replacing trusted fields."""
        url = str(record.get("url") or record.get("canonical_url") or "").strip()
        listing_id = str(record.get("listing_id") or self._listing_id_from_url(url) or "").strip()
        if not listing_id or not url:
            raise ValueError("La ficha requiere ID y URL para guardar el estado pendiente.")
        query = self._yapo_identity_query({**record, "listing_id": listing_id, "url": url})
        now = datetime.now(timezone.utc).isoformat()
        values = {
            "processing_state": "PENDING_RETRY",
            "last_processing_batch_id": batch_id,
            "last_processing_at": now,
            "updated_at": now,
        }
        if error_code:
            values["last_processing_error_code"] = str(error_code)[:80]
        result = self.collection().update_one(query, {"$set": values})
        if not result.matched_count:
            raise RuntimeError("El anuncio pendiente no existe en MongoDB.")
        return {"matched_count": result.matched_count, "modified_count": result.modified_count,
                "acknowledged": True}

    def mark_batch_complete(self, listing_ids: list[str], *, batch_id: str) -> dict[str, Any]:
        """Clear the incomplete marker only after the entire verified batch is reconciled."""
        clean = sorted({str(value).strip() for value in listing_ids if str(value).strip()})
        if not clean:
            return {"matched_count": 0, "modified_count": 0, "acknowledged": True}
        alternatives: list[Any] = list(clean)
        alternatives.extend(int(value) for value in clean if value.isdigit())
        query = {
            "origen": "yapo",
            "listing_id": {"$in": list(dict.fromkeys(alternatives))},
            "batch_id": batch_id,
        }
        now = datetime.now(timezone.utc).isoformat()
        result = self.collection().update_many(query, {"$set": {
            "operational_batch_incomplete": False,
            "operational_batch_completed_at": now,
            "updated_at": now,
        }})
        return {"matched_count": result.matched_count, "modified_count": result.modified_count,
                "acknowledged": True, "completed_at": now}

    def publisher_profile_context(self, record: dict[str, Any], window_days: int = 90) -> dict[str, Any]:
        """Correlate a Yapo publisher without treating publication count as guilt."""
        profile_id = str(record.get("seller_profile_id") or "").strip()
        if not profile_id:
            return {"profile_id": "", "window_days": window_days, "linked_publications": 0,
                    "confirmed_broker_count": 0, "commercial_identity_confirmed": False,
                    "evidence": []}
        cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)
        docs = list(self.collection().find(
            {"seller_profile_id": profile_id},
            {"listing_id": 1, "url": 1, "processed_at": 1, "created_at": 1,
             "classification.state": 1, "company_name": 1, "broker_brand": 1,
             "publicador_visible": 1, "listing_advertiser": 1},
        ))
        names: set[str] = set()
        distinct: set[str] = set()
        confirmed = 0
        in_window = 0
        for doc in docs:
            distinct.add(str(doc.get("listing_id") or doc.get("url") or doc.get("_id")))
            state = str((doc.get("classification") or {}).get("state") or "")
            if state == "CORREDOR_SEGURO":
                confirmed += 1
            for key in ("company_name", "broker_brand", "publicador_visible", "listing_advertiser"):
                value = str(doc.get(key) or "").strip()
                if value:
                    names.add(value)
            stamp = doc.get("processed_at") or doc.get("created_at")
            try:
                dt = stamp if isinstance(stamp, datetime) else datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt >= cutoff:
                    in_window += 1
            except (TypeError, ValueError):
                pass
        evidence: list[str] = []
        if confirmed:
            evidence.append(f"same_profile_confirmed_brokers={confirmed}")
        if names:
            evidence.append("commercial_names=" + " | ".join(sorted(names)[:12]))
        if in_window:
            evidence.append(f"publications_in_{window_days}d={in_window}")
        return {
            "profile_id": profile_id, "window_days": window_days,
            "linked_publications": len(docs), "distinct_properties": len(distinct),
            "publications_in_window": in_window, "confirmed_broker_count": confirmed,
            "commercial_names": sorted(names),
            "commercial_identity_confirmed": confirmed > 0 and bool(names),
            "evidence": evidence,
            "rule": "count_alone_never_classifies",
        }

    def publisher_history_batch(self, profile_ids: list[str], window_days: int = 90) -> dict[str, list[dict[str, Any]]]:
        """Read-only, bounded history of exact Yapo IDs; do not reuse predicted labels as proof."""
        ids = sorted({str(value).strip() for value in profile_ids if str(value).strip().isdigit()})
        result: dict[str, list[dict[str, Any]]] = {value: [] for value in ids}
        if not ids:
            return result
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(days=max(1, min(window_days, 90)))
        projection = {
            "_id": 0, "seller_profile_id": 1, "listing_id": 1,
            "title": 1, "comuna": 1, "comuna_slug": 1, "operation": 1,
            "operacion": 1, "property_type": 1, "tipo_propiedad": 1,
            "direccion_exacta": 1, "processed_at": 1, "html_validation_status": 1,
            "availability_status": 1, "availability_checked_at": 1,
            "precio_uf": 1, "precio_clp": 1, "dormitorios": 1, "banos": 1,
            "m2_construidos": 1, "m2_totales": 1,
            "source_portal": 1, "origen": 1,
        }
        for offset in range(0, len(ids), 100):
            chunk = ids[offset:offset + 100]
            cursor = self.collection().find({
                "seller_profile_id": {"$in": chunk},
                "$or": [{"source_portal": "yapo"}, {"origen": "yapo"}],
                "html_validation_status": "OK",
            }, projection).limit(10000)
            for doc in cursor:
                profile_id = str(doc.get("seller_profile_id") or "")
                ad_id = str(doc.get("listing_id") or "")
                if profile_id not in result or not ad_id.isdigit():
                    continue
                stamp = doc.get("processed_at")
                try:
                    observed = stamp if isinstance(stamp, datetime) else datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                    if observed.tzinfo is None:
                        observed = observed.replace(tzinfo=timezone.utc)
                    observed = observed.astimezone(timezone.utc)
                except (ValueError, TypeError):
                    continue
                if not cutoff <= observed <= now + timedelta(minutes=5):
                    continue
                rows = result[profile_id]
                if len(rows) >= 100 or any(row["listing_id"] == ad_id for row in rows):
                    continue
                rows.append({
                    "listing_id": ad_id, "seller_profile_id": profile_id,
                    "title": str(doc.get("title") or ""),
                    "comuna": str(doc.get("comuna_slug") or doc.get("comuna") or ""),
                    "operation": str(doc.get("operation") or doc.get("operacion") or ""),
                    "property_type": str(doc.get("property_type") or doc.get("tipo_propiedad") or ""),
                    "direccion_exacta": str(doc.get("direccion_exacta") or ""),
                    "observed_at": observed.isoformat(),
                    **{key: doc[key] for key in ("availability_status", "availability_checked_at", "precio_uf", "precio_clp", "dormitorios", "banos", "m2_construidos", "m2_totales") if key in doc},
                })
        return result

    def _sanitize_payload(self, record: dict[str, Any]) -> dict[str, Any]:
        payload = dict(record)
        payload.pop("html", None)
        payload.pop("raw_html", None)
        payload["updated_at"] = record.get("updated_at") or datetime.utcnow().isoformat()
        payload["source"] = "owner_hunt"
        payload["origen"] = "yapo"
        payload["source_portal"] = "yapo"
        payload.setdefault("schema_version", "yapo_propiedades_v1")
        batch_id = str(record.get("batch_id") or record.get("run_id") or self.config.generate_batch_id())
        payload.setdefault("batch_id", batch_id)
        payload.setdefault("run_id", str(record.get("run_id") or batch_id))
        comuna = record.get("comuna") or record.get("details", {}).get("comuna") or ""
        payload["comuna_slug"] = normalize_commune_slug(comuna) or payload.get("comuna_slug") or ""
        # The shared probability engine serves other portals and may derive a
        # different public state. For Yapo, preserve the deterministic state
        # and surface any disagreement as a blocking review flag.
        classification = dict(payload.get("classification") or {})
        yapo_state = str(classification.get("state") or classification.get("final_state") or "").upper()
        is_new_activity_snapshot = (classification.get("classifier_version") == "yapo-operational-v18-distinct-property-activity"
                                    and isinstance(classification.get("property_activity_audit"), dict))
        if yapo_state and (is_new_activity_snapshot or not isinstance(payload.get("yapo_batch_classification"), dict)):
            evidence = classification.get("evidence") or []
            if isinstance(evidence, str):
                evidence = [evidence]
            payload["yapo_batch_classification"] = {
                "state": yapo_state,
                "classification_filter": classification.get("classification_filter") or payload.get("classification_filter") or "",
                "reason": classification.get("reason") or classification.get("classification_reason") or "",
                "evidence": evidence[:8] if isinstance(evidence, list) else [],
                "source": classification.get("source") or "",
                "classifier_version": classification.get("classifier_version") or classification.get("version") or "",
                "confidence": classification.get("confidence"),
                "batch_id": payload.get("batch_id") or payload.get("run_id") or "",
                "classified_at": classification.get("classified_at") or payload.get("processed_at") or payload.get("updated_at"),
            }
            if is_new_activity_snapshot:
                payload["yapo_batch_classification"].update({
                    "property_activity_audit": classification["property_activity_audit"],
                    "decisive_listing_ids": classification.get("decisive_listing_ids") or [],
                    "decisive_ads_source": classification.get("decisive_ads_source") or "",
                    "classification_rule_ids": classification.get("classification_rule_ids") or [],
                    "distinct_property_metadata_incomplete": bool(classification.get("distinct_property_metadata_incomplete")),
                })
        try:
            from .classification_pipeline import CLASSIFIER_VERSION
        except ImportError:  # direct script execution
            from classification_pipeline import CLASSIFIER_VERSION
        classification.setdefault("classifier_version", CLASSIFIER_VERSION)
        classification.setdefault("deepseek_status", "disabled")
        classification.setdefault("deepseek_call_executed", False)
        canonical_state = {
            "DUEÑO_SEGURO": "OWNER_CONFIRMED", "DUEÑO_PROBABLE": "OWNER_PROBABLE",
            "CORREDOR_SEGURO": "BROKER_CONFIRMED", "CORREDOR_PROBABLE": "BROKER_PROBABLE",
            "INCIERTO": "UNCERTAIN",
        }.get(yapo_state)
        if canonical_state:
            # Bridge the Yapo enum to the canonical enum consumed by the
            # shared probability engine; do not let it infer a new identity.
            classification.setdefault("final", canonical_state)
            classification.setdefault("identity_classification", canonical_state)
            payload["classification"] = classification
        apply_owner_probability_to_document(payload)
        computed = dict(payload.get("classification") or {})
        computed_state = str(computed.get("state") or computed.get("final_state") or "").upper()
        if yapo_state:
            computed["yapo_classifier_state"] = yapo_state
            computed["probability_derived_state"] = computed_state
            computed["state"] = yapo_state
            computed["final_state"] = yapo_state
            if canonical_state:
                # Older shared probability-engine versions may rewrite the
                # canonical `final` value to UNCERTAIN when owner probability
                # is intentionally absent. Preserve the Yapo state bridge;
                # the missing probability remains a separate assignment gate.
                computed["final"] = canonical_state
                computed["identity_classification"] = canonical_state
            canonical_states = {"OWNER_CONFIRMED", "OWNER_PROBABLE", "BROKER_CONFIRMED", "BROKER_PROBABLE", "UNCERTAIN"}
            derived_state_conflicts = bool(
                computed_state in canonical_states
                and computed_state != canonical_state
                and not (computed_state == "UNCERTAIN" and computed.get("owner_probability") is None)
            )
            if derived_state_conflicts:
                computed["yapo_probability_state_conflict"] = True
                computed["yapo_probability_state_conflict_reason"] = (
                    "El motor global derivó un estado distinto; se conserva la clasificación Yapo para revisión."
                )
                computed["pipeline_complete"] = False
                computed["pipeline_state"] = "CLASSIFICATION_CONFLICT_REVIEW"
            payload["classification"] = computed
        # The owner-probability helper supplies canonical probability fields,
        # but its historical assignment flags predate the global gate where
        # INCIERTO is assignable. Re-derive the persisted readiness fields from
        # the central gate so Yapo cannot overwrite the shared policy with
        # NON_OWNER_STATE_NOT_ASSIGNABLE.
        from captacion_assignment_eligibility import apply_assignment_eligibility_fields
        apply_assignment_eligibility_fields(payload)
        if payload.get("classification", {}).get("yapo_probability_state_conflict"):
            classification = dict(payload["classification"])
            classification["assignment_ready"] = False
            classification["exclude_from_assignment"] = True
            reasons = set(classification.get("assignment_block_reasons") or [])
            reasons.add("yapo_owner_probability_state_conflict")
            classification["assignment_block_reasons"] = sorted(reasons)
            payload["classification"] = classification
        if payload.get("operational_collection_hold") is True:
            payload["assignment_ready"] = False
            payload["exclude_from_assignment"] = True
            reasons = sorted(set([*(payload["classification"].get("assignment_block_reasons") or []),
                                  "yapo_operational_collection_hold"]))
            payload["assignment_block_reasons"] = reasons
            payload["classification"]["assignment_ready"] = False
            payload["classification"]["exclude_from_assignment"] = True
            payload["classification"]["assignment_block_reasons"] = reasons
        return compact_yapo_payload(payload)

    @staticmethod
    def _yapo_portal_query() -> dict[str, Any]:
        return {"$or": [
            {"origen": "yapo"}, {"source_portal": "yapo"},
            {"url": {"$regex": r"^https?://(?:www\.)?yapo\.cl/", "$options": "i"}},
            {"source_url": {"$regex": r"^https?://(?:www\.)?yapo\.cl/", "$options": "i"}},
            {"canonical_url": {"$regex": r"^https?://(?:www\.)?yapo\.cl/", "$options": "i"}},
        ]}

    @staticmethod
    def _yapo_identity_query(record: dict[str, Any]) -> dict[str, Any]:
        """Match a Yapo listing by its portal-scoped ID or any exact URL alias."""
        raw_urls = [record.get(key) for key in ("url", "source_url", "canonical_url", "resolved_url")]
        urls = list(dict.fromkeys(
            normalized for normalized in (MongoStore.normalize_listing_url(str(value or "")) for value in raw_urls)
            if normalized
        ))
        if not urls:
            raise ValueError("La URL del registro no pertenece a yapo.cl.")
        listing_id = str(record.get("listing_id") or next((
            MongoStore._listing_id_from_url(url) for url in urls
            if MongoStore._listing_id_from_url(url)
        ), "")).strip()
        identity: list[dict[str, Any]] = []
        if listing_id:
            alternatives: list[Any] = [listing_id]
            if listing_id.isdigit():
                alternatives.append(int(listing_id))
            identity.append({"listing_id": {"$in": alternatives}})

        exact_candidates: set[str] = set()
        for url in urls:
            exact_candidates.add(url)
            parsed = urlparse(url)
            path = parsed.path.rstrip("/") or "/"
            for scheme in ("https", "http"):
                for host in ("www.yapo.cl", "yapo.cl"):
                    for slash in ("", "/"):
                        exact_candidates.add(urlunparse(parsed._replace(
                            scheme=scheme, netloc=host, path=path + slash,
                        )))
        url_fields = ("url", "source_url", "canonical_url")
        identity.extend([
            {field: {"$in": sorted(exact_candidates)}} for field in url_fields
        ])
        if listing_id:
            path_pattern = rf"^https?://(?:www\.)?yapo\.cl/(?:[^?#]*/)?{re.escape(listing_id)}(?:\.html)?/?(?:\?[^#]*)?$"
            identity.extend([
                {field: {"$regex": path_pattern, "$options": "i"}} for field in url_fields
            ])
        if not identity:
            raise ValueError("No se pudo construir una identidad Yapo verificable.")
        identity_query = identity[0] if len(identity) == 1 else {"$or": identity}
        return {"$and": [identity_query, MongoStore._yapo_portal_query()]}

    @staticmethod
    def _human_confirmed_classification(classification: Any, document: Any = None) -> bool:
        if not isinstance(classification, dict):
            return False
        trace = classification.get("trace") if isinstance(classification.get("trace"), dict) else {}
        review = classification.get("manual_review") if isinstance(classification.get("manual_review"), dict) else {}
        root_review = document.get("manual_review") if isinstance(document, dict) and isinstance(document.get("manual_review"), dict) else {}
        source = str(
            classification.get("source") or classification.get("confirmed_by")
            or classification.get("decision_source") or classification.get("state_source") or ""
        ).strip().lower()
        return bool(
            classification.get("human_confirmed") is True
            or classification.get("confirmed_by_human") is True
            or classification.get("manual_confirmation") is True
            or classification.get("manual_review_approved") is True
            or trace.get("manual_review_approved") is True
            or review.get("approved") is True
            or review.get("confirmed_by_human") is True
            or root_review.get("approved") is True
            or root_review.get("confirmed_by_human") is True
            or source in {"human", "manual", "crm_manual", "human_review", "manual_scope_audit"}
            or source.startswith(("manual_", "crm_manual_", "human_review_"))
        )

    @staticmethod
    def _has_manual_audit_evidence(document: dict[str, Any]) -> bool:
        classification = document.get("classification") if isinstance(document.get("classification"), dict) else {}
        return bool(
            document.get("manual_review")
            or document.get("manual_review_batches")
            or document.get("manual_audit_observations")
            or classification.get("manual_review")
        )

    def upsert_listing(self, record: dict[str, Any], *, compact_legacy_yapo: bool = False) -> dict[str, Any]:
        """Upsert a listing while preserving CRM fields and existing parser data.

        The legacy compaction flag remains accepted for compatibility, but this
        method never issues `$unset`; callers can replace fields with `$set`,
        while existing data remains available for audit and recovery.
        """
        collection = self.collection()
        url = record.get("url") or record.get("source_url")
        if not url:
            raise ValueError("El registro no contiene URL.")
        if compact_legacy_yapo and not self.normalize_listing_url(str(url)):
            raise ValueError("La compactación solo admite anuncios Yapo identificados por URL.")
        payload = self._sanitize_payload(record)
        query = self._yapo_identity_query({**record, "url": url})
        projection = {
            "_id": 1, "created_at": 1, "classification": 1,
            "fecha_publicacion": 1, "fecha_actualizacion": 1,
            "contact_phone": 1, "contact_email": 1, "manual_review": 1,
            "contact_whatsapp_url": 1, "manual_review_required": 1,
            "manual_review_batches": 1, "manual_audit_observations": 1,
            "images": 1, "image_urls": 1, "main_image_url": 1,
            "publicador": 1, "vendedor_nombre": 1, "whatsapp_phone": 1,
            "telefono": 1, "email": 1, "vendedor_email": 1,
        }
        if compact_legacy_yapo:
            projection.update({
                "details.publicador": 1, "details.contact_phone": 1,
                "details.whatsapp_phone": 1, "details.telefono": 1, "details.phone": 1,
                "details.contact_email": 1, "details.email": 1,
                "details.vendedor_email": 1, "details.vendedor_nombre": 1,
                "details.contact_whatsapp_url": 1, "details.whatsapp_url": 1,
                "publisher_history": 1, "details.publisher_history": 1,
                "publisher_history_summary": 1,
                "publisher_profile_context": 1, "details.publisher_profile_context": 1,
                "publisher_more_ads": 1, "details.publisher_more_ads": 1,
                "publisher_field_provenance": 1, "details.publisher_field_provenance": 1,
            })
        existing = collection.find_one(query, projection)
        protected_existing_contact_fields: set[str] = set()
        promoted_nested_fields: set[str] = set()
        protected = {
            "_id", "created_at", "gestion", "asignacion", "asignaciones", "executive_assignments",
            "assigned_to", "assigned_executive", "historial_gestion", "management_history",
            "captacion_management_events", "captacion_management_date", "manual_review",
            "manual_review_required",
            "telefono_normalizado", "phone_identity",
            "phone_identity_decision", "captacion_priority", "captacion_probability_sort",
            "captacion_comuna_sort", "captacion_price_sort", "captacion_sort_date",
        }
        if existing:
            if compact_legacy_yapo:
                old_details = existing.get("details") if isinstance(existing.get("details"), dict) else {}
                if not payload.get("publisher_history_summary"):
                    old_history = existing.get("publisher_history") or old_details.get("publisher_history")
                    old_summary = existing.get("publisher_history_summary")
                    if isinstance(old_summary, dict):
                        payload["publisher_history_summary"] = old_summary
                    elif isinstance(old_history, list):
                        payload["publisher_history_summary"] = _publisher_history_summary(old_history)
                for field in ("publisher_profile_context", "publisher_more_ads", "publisher_field_provenance"):
                    if not payload.get(field):
                        old_value = existing.get(field) or old_details.get(field)
                        if isinstance(old_value, dict):
                            payload[field] = old_value
                nested_manual_fields = {
                    "publicador": ("publicador",),
                    "vendedor_nombre": ("vendedor_nombre",),
                    "contact_phone": ("contact_phone", "telefono", "phone", "whatsapp_phone"),
                    "whatsapp_phone": ("whatsapp_phone",),
                    "telefono": ("telefono", "contact_phone"),
                    "contact_email": ("contact_email", "email", "vendedor_email"),
                    "email": ("email", "contact_email"),
                    "vendedor_email": ("vendedor_email", "email", "contact_email"),
                    "contact_whatsapp_url": ("contact_whatsapp_url", "whatsapp_url"),
                }
                for target, nested_keys in nested_manual_fields.items():
                    root_value = existing.get(target)
                    if root_value not in (None, "", [], {}):
                        payload[target] = root_value
                        protected_existing_contact_fields.add(target)
                        continue
                    old_value = next((old_details.get(key) for key in nested_keys
                                      if old_details.get(key) not in (None, "", [], {})), None)
                    if old_value is not None:
                        payload[target] = old_value
                        promoted_nested_fields.add(target)
                for field in ("publicador", "vendedor_nombre", "contact_phone", "contact_email",
                              "contact_whatsapp_url", "whatsapp_phone", "telefono", "email", "vendedor_email"):
                    if field not in promoted_nested_fields and existing.get(field) not in (None, "", [], {}):
                        payload[field] = existing[field]
                        protected_existing_contact_fields.add(field)
            protected.update(protected_existing_contact_fields)
            protected |= {key for key in payload if key.startswith(("gestion_", "asignacion_", "executive_", "crm_"))}
            if self._human_confirmed_classification(existing.get("classification"), existing):
                preserved_classification = dict(existing.get("classification") or {})
                if record.get("operational_collection_hold"):
                    preserved_classification["assignment_ready"] = False
                    preserved_classification["exclude_from_assignment"] = True
                    preserved_classification["assignment_block_reasons"] = sorted(set([
                        *(preserved_classification.get("assignment_block_reasons") or []),
                        "yapo_operational_collection_hold",
                    ]))
                    payload["classification"] = preserved_classification
                else:
                    protected.add("classification")
                protected.update({
                    "classification_filter", "commercial_route",
                    "review_priority", "classification_evidence", "classification_debug",
                })
            if self._has_manual_audit_evidence(existing):
                protected.update({
                    "classification", "classification_filter", "commercial_route",
                    "review_priority", "classification_evidence", "classification_debug",
                })
            if "classification" in protected and "images" in payload:
                existing_state = str((existing.get("classification") or {}).get("state") or "").upper()
                batch_state = str((payload.get("yapo_batch_classification") or {}).get("state") or "").upper()
                visible_state = existing_state if existing_state else batch_state
                if visible_state == "INCIERTO":
                    photos = (payload.get("images") or record.get("images") or record.get("image_urls")
                              or existing.get("images") or existing.get("image_urls")
                              or existing.get("main_image_url") or [])
                    if isinstance(photos, str):
                        photos = [photos]
                    first = photos[0] if isinstance(photos, list) and photos else ""
                    if isinstance(first, dict):
                        first = next((first.get(key) for key in ("url", "src", "image_url") if first.get(key)), "")
                    payload["images"] = [first] if isinstance(first, str) and first.startswith("https://") else []
                else:
                    payload["images"] = []
            for date_field in ("fecha_publicacion", "fecha_actualizacion"):
                if existing.get(date_field) and not payload.get(date_field):
                    protected.update({
                        date_field, f"{date_field}_raw", f"{date_field}_source",
                        f"{date_field}_status", f"{date_field}_evidence",
                    })
            for key in ("contact_phone", "contact_email", "contact_whatsapp_url"):
                if existing.get(key) and not payload.get(key):
                    protected.add(key)
                    prefix = key.removesuffix("_url")
                    protected.update({prefix + "_available", prefix + "_data_available"})
            update = {key: value for key, value in payload.items() if key not in protected}
            update_doc: dict[str, Any] = {"$set": update}
            result = collection.update_one(query, update_doc)
        else:
            insert_only = {key: value for key, value in payload.items() if key in {
                "schema_version", "run_id", "batch_id", "source", "source_portal", "origen",
                "listing_id", "url", "canonical_url", "created_at",
            }}
            insert_only.setdefault("created_at", payload.get("created_at") or datetime.utcnow().isoformat())
            update = {key: value for key, value in payload.items() if key not in protected and key not in insert_only}
            result = collection.update_one(query, {"$set": update, "$setOnInsert": insert_only}, upsert=True)
        return {
            "matched_count": result.matched_count,
            "modified_count": result.modified_count,
            "upserted_id": result.upserted_id,
        }

    def existing_listing_ids(self, listing_ids: list[str]) -> set[str]:
        clean = list(dict.fromkeys(str(value).strip() for value in listing_ids if str(value).strip()))
        if not clean:
            return set()
        alternatives: list[Any] = list(clean)
        alternatives.extend(int(value) for value in clean if value.isdigit())
        query = {"$and": [
            {"listing_id": {"$in": list(dict.fromkeys(alternatives))}},
            self._yapo_portal_query(),
        ]}
        return {
            str(doc.get("listing_id"))
            for doc in self.collection().find(query, {"listing_id": 1, "_id": 0})
        }

    def verify_operational_readback(self, expected_rows: list[dict[str, Any]]) -> dict[str, Any]:
        """Check the stored decision, not merely existence of a listing ID.

        Manual decisions are deliberately retained and reported separately.
        A preserved override or inconsistent CRM-facing state is not a successful
        automatic classification reconciliation.
        """
        expected = {str(row.get("listing_id") or ""): row for row in expected_rows}
        alternatives = list(expected)
        alternatives.extend(int(value) for value in expected if value.isdigit())
        actual = {}
        duplicates = set()
        if expected:
            query = {"$and": [
                {"listing_id": {"$in": alternatives}}, self._yapo_portal_query()
            ]}
            projection = {"listing_id": 1, "batch_id": 1, "classification": 1,
                          "classification_filter": 1, "commercial_route": 1,
                          "operational_collection_hold": 1, "assignment_ready": 1,
                          "exclude_from_assignment": 1, "manual_review": 1}
            for row in self.collection().find(query, projection):
                ident = str(row.get("listing_id") or "")
                if ident in actual:
                    duplicates.add(ident)
                actual[ident] = row
        mismatches = []
        manual_preserved = []
        confirmed = 0
        canonical = {"CORREDOR_SEGURO": "BROKER_CONFIRMED", "CORREDOR_PROBABLE": "BROKER_PROBABLE",
                     "DUEÑO_PROBABLE": "OWNER_PROBABLE", "DUEÑO_SEGURO": "OWNER_CONFIRMED",
                     "INCIERTO": "UNCERTAIN"}
        for ident, row in expected.items():
            observed = actual.get(ident)
            desired = row.get("classification") or {}
            if not observed or ident in duplicates:
                mismatches.append({"listing_id": ident, "reason": "duplicate" if ident in duplicates else "missing"})
                continue
            cls = observed.get("classification") or {}
            if self._human_confirmed_classification(cls, observed):
                manual_preserved.append(ident)
                continue
            fields = []
            for field in ("state", "classification_filter", "classifier_version"):
                if not desired.get(field) or cls.get(field) != desired.get(field):
                    fields.append("classification." + field)
            if observed.get("classification_filter") != desired.get("classification_filter"):
                fields.append("classification_filter")
            if cls.get("effective_state") != desired.get("state"):
                fields.append("classification.effective_state")
            if cls.get("final") != canonical.get(desired.get("state")):
                fields.append("classification.final")
            if observed.get("commercial_route") != desired.get("commercial_route"):
                fields.append("commercial_route")
            if observed.get("batch_id") != row.get("batch_id"):
                fields.append("batch_id")
            if observed.get("operational_collection_hold") is not True or observed.get("assignment_ready") is not False or observed.get("exclude_from_assignment") is not True:
                fields.append("assignment_hold")
            if fields:
                mismatches.append({"listing_id": ident, "fields": fields})
            else:
                confirmed += 1
        return {"status": "confirmed" if not mismatches and not manual_preserved else "mismatch",
                "requested": len(expected), "confirmed": confirmed,
                "mismatches": mismatches, "manual_preserved": manual_preserved}

    @staticmethod
    def normalize_listing_url(url: str) -> str:
        value = str(url or "").strip()
        if not value:
            return ""
        parsed = urlparse(value)
        if parsed.scheme.lower() not in {"http", "https"} or (parsed.hostname or "").lower() not in {"www.yapo.cl", "yapo.cl"}:
            return ""
        path = parsed.path.rstrip("/") or "/"
        query = sorted(
            (key, val) for key, val in parse_qsl(parsed.query, keep_blank_values=True)
            if not key.lower().startswith("utm_") and key.lower() not in {"clid", "gclid", "fbclid"}
        )
        return urlunparse(parsed._replace(scheme="https", netloc="www.yapo.cl", path=path, query=urlencode(query), fragment=""))

    @staticmethod
    def _listing_id_from_url(url: str) -> str:
        match = re.search(r"/(\d{6,})/?$", urlparse(url).path)
        return match.group(1) if match else ""

    def existing_listing_urls(self, listing_urls: list[str]) -> set[str]:
        """Read-only URL match across historical formatting variants.

        Mongo receives selective exact and anchored-path predicates rather than a
        collection scan. Returned values are normalized again before acceptance.
        """
        clean = list(dict.fromkeys(self.normalize_listing_url(value) for value in listing_urls))
        clean = [value for value in clean if value]
        if not clean:
            return set()
        requested_by_id = {
            self._listing_id_from_url(value): value
            for value in clean if self._listing_id_from_url(value)
        }
        exact_candidates: set[str] = set(clean)
        path_patterns = []
        for value in clean:
            parsed = urlparse(value)
            path = parsed.path.rstrip("/") or "/"
            escaped_path = re.escape(path)
            path_patterns.append({"$regex": rf"^https?://(?:www\.)?yapo\.cl{escaped_path}/?(?:\?[^#]*)?$", "$options": "i"})
            listing_id = MongoStore._listing_id_from_url(value)
            if listing_id:
                path_patterns.append({
                    "$regex": rf"^https?://(?:www\.)?yapo\.cl/(?:[^?#]*/)?{re.escape(listing_id)}/?(?:\?[^#]*)?$",
                    "$options": "i",
                })
            for scheme in ("https", "http"):
                for host in ("www.yapo.cl", "yapo.cl"):
                    for slash in ("", "/"):
                        exact_candidates.add(urlunparse(parsed._replace(scheme=scheme, netloc=host, path=path + slash)))
        fields = ("url", "source_url", "canonical_url")
        clauses = []
        for field in fields:
            clauses.append({field: {"$in": sorted(exact_candidates)}})
            clauses.extend({field: pattern} for pattern in path_patterns)
        query = {"$or": clauses}
        projection = {"url": 1, "source_url": 1, "canonical_url": 1, "_id": 0}
        matches: set[str] = set()
        for doc in self.collection().find(query, projection):
            for field in ("url", "source_url", "canonical_url"):
                stored = str(doc.get(field) or "")
                normalized = self.normalize_listing_url(stored)
                stored_id = self._listing_id_from_url(stored)
                if stored_id and stored_id in requested_by_id:
                    matches.add(requested_by_id[stored_id])
                if normalized in clean:
                    requested_id = self._listing_id_from_url(normalized)
                    if not requested_id or not stored_id or requested_id == stored_id:
                        matches.add(normalized)
        return matches

    def write_many(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        results = []
        for record in records:
            results.append(self.upsert_listing(record))
        return results
