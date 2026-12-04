"""Persist an already completed local Yapo export into the existing CRM collection.

This command never accesses Yapo, never invokes AI, never creates a MongoDB
collection, and never triggers distribution. It defaults to preflight; writes
require --apply and are guarded by a capacity check, a local backup, majority
write acknowledgements, and a readback reconciliation.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import gzip
import json
import math
import os
from pathlib import Path
import time
from typing import Any

from bson import BSON
from pymongo import UpdateOne
from pymongo.read_concern import ReadConcern

from .config import AppConfig
from .mongo_store import MongoStore


DATABASE = "URLS"
COLLECTION = "propiedades_captacion"
FREE_CLUSTER_LIMIT_BYTES = 512 * 1024 * 1024
SAFETY_MARGIN_BYTES = 32 * 1024 * 1024
READBACK_CHUNK_SIZE = 100
PROTECTED_FIELDS = (
    "gestion", "asignacion", "asignaciones", "executive_assignments",
    "assigned_to", "assigned_executive", "historial_gestion", "management_history",
    "captacion_management_events", "captacion_management_date", "manual_review",
    "manual_review_batches", "manual_audit_observations",
)
READBACK_FIELDS = {
    "_id": 1, "listing_id": 1, "batch_id": 1,
    "mongo_write_executed": 1, "mongo_last_acknowledged_batch_id": 1,
    "operational_batch_incomplete": 1,
}
COMPARE_FIELDS = {"_id": 1, "listing_id": 1, "classification": 1,
                  "manual_review_batches": 1, "manual_audit_observations": 1,
                  "manual_review_required": 1}
COMPARE_FIELDS.update({field: 1 for field in PROTECTED_FIELDS})
SUMMARY_READBACK_FIELDS = {
    "_id": 1, "listing_id": 1, "batch_id": 1,
    "mongo_write_executed": 1, "mongo_last_acknowledged_batch_id": 1,
    "operational_batch_incomplete": 1, "availability_status": 1,
    "images": 1, "classification.state": 1,
}
REDUNDANT_FIELDS = (
    "html", "raw_html", "details", "body_text", "body_text_excerpt",
    "raw_attributes", "attributes", "image_urls", "enlaces_fotos", "main_image_url",
)


def _read_records(path: Path) -> list[dict[str, Any]]:
    value = json.loads(path.read_text(encoding="utf-8"))
    rows = value if isinstance(value, list) else value.get("records") if isinstance(value, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("El archivo local no contiene una lista de fichas.")
    return rows


def _query_for_ids(ids: list[str]) -> dict[str, Any]:
    alternatives: list[Any] = list(ids)
    alternatives.extend(int(value) for value in ids if value.isdigit())
    return {"$and": [
        {"listing_id": {"$in": list(dict.fromkeys(alternatives))}},
        MongoStore._yapo_portal_query(),
    ]}


def _find_by_ids(collection: Any, ids: list[str], *, projection: dict[str, int] | None = None) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for start in range(0, len(ids), READBACK_CHUNK_SIZE):
        rows.extend(collection.find(_query_for_ids(ids[start:start + READBACK_CHUNK_SIZE]), projection))
    return rows


def _find_by_mongo_ids(collection: Any, documents: list[dict[str, Any]], *,
                       projection: dict[str, int] | None, chunk_size: int = 25) -> list[dict[str, Any]]:
    mongo_ids = [row["_id"] for row in documents if row.get("_id") is not None]
    rows: list[dict[str, Any]] = []
    for start in range(0, len(mongo_ids), chunk_size):
        rows.extend(collection.find({"_id": {"$in": mongo_ids[start:start + chunk_size]}}, projection))
    return rows


def _update_many_by_ids(collection: Any, ids: list[str], update: dict[str, Any]) -> int:
    matched = 0
    for start in range(0, len(ids), READBACK_CHUNK_SIZE):
        result = collection.update_many(_query_for_ids(ids[start:start + READBACK_CHUNK_SIZE]), update)
        matched += int(result.matched_count)
    return matched


def _count_redundant_documents(collection: Any, batch_id: str) -> int:
    pipeline = [
        {"$match": {"batch_id": batch_id}},
        {"$project": {"_id": 0, "redundant": {"$or": [
            {"$ne": [{"$type": f"${field}"}, "missing"]}
            for field in REDUNDANT_FIELDS
        ]}}},
        {"$match": {"redundant": True}},
        {"$count": "count"},
    ]
    rows = list(collection.aggregate(pipeline, maxTimeMS=20000))
    return int(rows[0]["count"]) if rows else 0


def _manual_classification(document: dict[str, Any]) -> bool:
    classification = document.get("classification") if isinstance(document.get("classification"), dict) else {}
    return MongoStore._human_confirmed_classification(classification, document) or MongoStore._has_manual_audit_evidence(document)


def _batch_payload(record: dict[str, Any], batch_id: str) -> dict[str, Any]:
    payload = dict(record)
    payload.update({
        "batch_id": batch_id,
        "operational_collection_hold": True,
        "manual_review_required": True,
        "assignment_ready": False,
        "exclude_from_assignment": True,
        # Keep the batch visibly incomplete until every majority write and the
        # final readback have succeeded.
        "operational_batch_incomplete": True,
    })
    payload.pop("mongo_write_executed", None)
    payload.pop("mongo_persisted_at", None)
    payload.pop("mongo_persistence_state", None)
    return payload


def _insert_only_update(store: MongoStore, record: dict[str, Any], batch_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build an idempotent insert that cannot overwrite a concurrent CRM edit."""
    payload = _batch_payload(record, batch_id)
    clean = store._sanitize_payload(payload)
    identity = store._yapo_identity_query({**payload, "url": payload.get("url") or payload.get("canonical_url")})
    acknowledged_at = datetime.now(timezone.utc).isoformat()
    clean.update({
        "mongo_write_executed": True,
        "mongo_persistence_state": "ACKNOWLEDGED",
        "mongo_persisted_at": acknowledged_at,
        "mongo_last_acknowledged_batch_id": batch_id,
        "updated_at": acknowledged_at,
    })
    return identity, {"$setOnInsert": clean}


def _write_baseline_checkpoint(directory: Path, batch_id: str, baseline_ids: set[str], backup_path: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"yapo_persist_{batch_id}_checkpoint.json"
    payload = {
        "batch_id": batch_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "baseline_existing_ids": sorted(baseline_ids),
        "baseline_backup_path": str(backup_path),
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(path)
    return path


def _load_baseline_checkpoint(directory: Path, batch_id: str) -> tuple[set[str] | None, Path | None, Path]:
    """Recover the original existing IDs from the fsync manifest or first backup."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"yapo_persist_{batch_id}_checkpoint.json"
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        return (
            {str(value) for value in data.get("baseline_existing_ids", [])},
            Path(data["baseline_backup_path"]) if data.get("baseline_backup_path") else None,
            path,
        )
    candidates = sorted(directory.glob(f"propiedades_captacion_{batch_id}_*.jsonl.gz"), key=lambda item: item.stat().st_mtime)
    if candidates:
        try:
            with gzip.open(candidates[0], "rt", encoding="utf-8") as handle:
                next(handle, None)  # backup metadata header
                baseline_ids = {
                    str((row := json.loads(line)).get("listing_id") or "")
                    for line in handle if line.strip()
                }
                baseline_ids.discard("")
        except (OSError, json.JSONDecodeError):
            return None, None, path
        return baseline_ids, candidates[0], path
    return None, None, path


def _find_batch_scope(
    collection: Any,
    ids: list[str],
    batch_id: str,
    baseline_ids: set[str] | None,
    *,
    projection: dict[str, int] | None,
) -> list[dict[str, Any]]:
    expected = set(ids)
    if baseline_ids is None:
        rows = _find_by_ids(collection, ids, projection=projection)
    else:
        rows = list(collection.find({"batch_id": batch_id}, projection))
        rows.extend(_find_by_ids(collection, sorted(baseline_ids), projection=projection))
    unique_docs: list[dict[str, Any]] = []
    seen_mongo_ids: set[Any] = set()
    for row in rows:
        listing_id = str(row.get("listing_id") or "")
        mongo_id = row.get("_id")
        if listing_id not in expected or mongo_id in seen_mongo_ids:
            continue
        seen_mongo_ids.add(mongo_id)
        unique_docs.append(row)
    return unique_docs


def _backup_existing(documents: list[dict[str, Any]], directory: Path, batch_id: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = directory / f"propiedades_captacion_{batch_id}_{stamp}.jsonl.gz"
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps({"backup_type": "pre_yapo_batch_write", "documents": len(documents),
                                 "created_at": datetime.now(timezone.utc).isoformat()}, ensure_ascii=False) + "\n")
        for document in documents:
            handle.write(json.dumps(document, ensure_ascii=False, default=str, separators=(",", ":")) + "\n")
    tmp.replace(path)
    return path


def _visible_manual_classification_equal(before: dict[str, Any], after: dict[str, Any]) -> bool:
    old = before.get("classification") if isinstance(before.get("classification"), dict) else {}
    new = after.get("classification") if isinstance(after.get("classification"), dict) else {}
    keys = {"state", "decision_source", "source", "confirmed_by", "evidence", "owner_evidence",
            "manual_confirmation", "human_confirmed", "confirmed_by_human"}
    return all(old.get(key) == new.get(key) for key in keys if key in old)


def persist_batch(
    source_path: str | Path,
    config: AppConfig,
    *,
    apply: bool = False,
    expected_count: int = 3505,
    expected_active: int = 3350,
    expected_removed: int = 155,
    backup_directory: str | Path | None = None,
) -> dict[str, Any]:
    path = Path(source_path)
    records = _read_records(path)
    ids = [str(row.get("listing_id") or "").strip() for row in records]
    urls = [str(row.get("url") or row.get("canonical_url") or "").strip() for row in records]
    if len(records) != expected_count:
        raise ValueError(f"Se esperaban {expected_count} fichas; se encontraron {len(records)}.")
    if any(not value.isdigit() for value in ids):
        raise ValueError("Hay IDs de publicación ausentes o no verificables.")
    if len(set(ids)) != len(ids) or len(set(urls)) != len(urls):
        raise ValueError("El lote tiene IDs o enlaces duplicados; no se escribió nada.")
    if any("yapo.cl" not in url.casefold() for url in urls):
        raise ValueError("El lote contiene enlaces ajenos a Yapo.cl.")
    active = sum(row.get("availability_status") == "ACTIVO" for row in records)
    removed = sum(
        row.get("availability_status") == "DESACTIVADO"
        or (row.get("classification") or {}).get("state") == "AD_REMOVED"
        for row in records
    )
    if (active, removed) != (expected_active, expected_removed):
        raise ValueError(f"Estado del lote inesperado: activos={active}, retirados={removed}.")
    if (config.mongo_db, config.mongo_collection) != (DATABASE, COLLECTION):
        raise RuntimeError("Destino MongoDB diferente a URLS.propiedades_captacion.")
    if not config.mongo_uri:
        raise RuntimeError("MONGO_URI no está disponible en el entorno local.")

    batch_id = str(records[0].get("batch_id") or records[0].get("run_id") or path.stem)
    if any(str(row.get("batch_id") or row.get("run_id") or batch_id) != batch_id for row in records):
        raise ValueError("El archivo mezcla identificadores de lote; no se aplicó nada.")
    local_backup_root = Path(backup_directory) if backup_directory else (
        Path(os.getenv("LOCALAPPDATA") or Path.home()) / "PROCASA" / "Yapo" / "backups"
    )
    baseline_existing_ids, baseline_backup_path, checkpoint_path = _load_baseline_checkpoint(
        local_backup_root, batch_id,
    )

    store = MongoStore(config)
    client = store.connect(write_timeout_ms=60000, socket_timeout_ms=90000)
    database = client[DATABASE]
    collection = store.collection().with_options(read_concern=ReadConcern("majority"))
    database.command("ping")
    indexes = list(collection.list_indexes())
    unique_identity_index = any(
        index.get("unique") is True
        and list(index.get("key", {}).items())[:2] == [("origen", 1), ("listing_id", 1)]
        for index in indexes
    )
    if not unique_identity_index:
        raise RuntimeError("No se encontró el índice único (origen, listing_id); no se aplicó el lote.")

    if baseline_existing_ids is None:
        matching = _find_by_ids(collection, ids, projection=READBACK_FIELDS)
    else:
        matching = _find_batch_scope(
            collection, ids, batch_id, baseline_existing_ids, projection=READBACK_FIELDS,
        )
    existing_counts = Counter(str(row.get("listing_id") or "") for row in matching)
    duplicates = {key: count for key, count in existing_counts.items() if count > 1}
    if duplicates:
        raise RuntimeError(f"MongoDB ya contiene {len(duplicates)} IDs Yapo duplicados del lote.")
    existing_by_id = {str(row.get("listing_id") or ""): row for row in matching}
    baseline_for_compare = baseline_existing_ids or set(existing_by_id)
    baseline_matching_docs = [row for listing_id, row in existing_by_id.items()
                              if listing_id in baseline_for_compare]
    baseline_before_docs = _find_by_mongo_ids(
        collection, baseline_matching_docs, projection=COMPARE_FIELDS, chunk_size=25,
    )
    baseline_before_by_id = {str(row.get("listing_id") or ""): row for row in baseline_before_docs}
    incoming_sizes: dict[str, int] = {}
    for record in records:
        payload = _batch_payload(record, batch_id)
        clean = store._sanitize_payload(payload)
        if REDUNDANT_FIELDS and any(key in clean for key in REDUNDANT_FIELDS):
            raise RuntimeError("El esquema compacto conserva campos HTML o redundantes.")
        incoming_sizes[str(record["listing_id"])] = len(BSON.encode(clean))

    db_stats = database.command("dbStats")
    collection_stats = database.command("collStats", COLLECTION)
    used_bytes = int(db_stats.get("dataSize") or 0) + int(db_stats.get("indexSize") or 0)
    index_bytes_per_record = max(
        int(db_stats.get("indexSize") or 0) / max(1, int(db_stats.get("objects") or 1)),
        int(collection_stats.get("totalIndexSize") or 0) / max(1, int(collection_stats.get("count") or 1)),
    )
    new_count = sum(listing_id not in existing_by_id for listing_id in ids)
    estimated_payload_bytes = sum(incoming_sizes.values())
    estimated_index_growth = math.ceil(index_bytes_per_record * new_count * 1.2)
    projected_bytes = used_bytes + estimated_payload_bytes + estimated_index_growth
    headroom_bytes = FREE_CLUSTER_LIMIT_BYTES - used_bytes
    if projected_bytes + SAFETY_MARGIN_BYTES > FREE_CLUSTER_LIMIT_BYTES:
        raise RuntimeError(
            "Capacidad insuficiente con margen: lote no aplicado. "
            f"headroom={headroom_bytes}, projected={projected_bytes}, reserve={SAFETY_MARGIN_BYTES}."
        )

    current_batch_acks = {
        listing_id for listing_id, document in existing_by_id.items()
        if document.get("mongo_write_executed") is True
        and document.get("mongo_last_acknowledged_batch_id") == batch_id
    }
    original_existing_ids = baseline_existing_ids if baseline_existing_ids is not None else set(existing_by_id)
    result: dict[str, Any] = {
        "status": "preflight_passed" if not apply else "writing",
        "source_file": str(path), "batch_id": batch_id,
        "database": DATABASE, "collection": COLLECTION,
        "source_records": len(records), "unique_listing_ids": len(set(ids)),
        "unique_urls": len(set(urls)), "active": active, "removed": removed,
        "existing_matched": len(matching), "existing_unique_ids": len(existing_by_id),
        "new_to_insert": new_count, "to_update": len(existing_by_id),
        "unique_compound_index_verified": unique_identity_index,
        "db_documents_before": int(collection_stats.get("count") or 0),
        "db_uncompressed_data_bytes_before": int(db_stats.get("dataSize") or 0),
        "db_index_bytes_before": int(db_stats.get("indexSize") or 0),
        "free_cluster_limit_bytes": FREE_CLUSTER_LIMIT_BYTES,
        "headroom_before_bytes": headroom_bytes,
        "incoming_sanitized_bson_bytes_all_records": estimated_payload_bytes,
        "estimated_index_growth_bytes": estimated_index_growth,
        "estimated_headroom_after_bytes": FREE_CLUSTER_LIMIT_BYTES - projected_bytes,
        "minimum_reserved_margin_bytes": SAFETY_MARGIN_BYTES,
        "manual_records_to_preserve": sum(_manual_classification(row) for row in baseline_before_docs),
        "already_majority_acknowledged_from_this_batch": len(current_batch_acks),
        "recovered_partial_inserts": 0,
        "original_existing_ids": len(original_existing_ids),
        "expected_new_insertions_for_batch": len(ids) - len(original_existing_ids),
        "bulk_write_chunks": 0,
        "writes_inserted": 0, "writes_updated": 0, "write_errors": 0,
        "readback_confirmed": 0, "readback_missing": len(records),
        "duplicates_after": 0, "manual_fields_mismatches": 0,
    }
    if not apply:
        client.close()
        return result

    if baseline_existing_ids is None:
        full_existing = _find_by_ids(
            collection, list(existing_by_id), projection=None,
        ) if existing_by_id else []
        baseline_backup_path = _backup_existing(full_existing, local_backup_root, batch_id)
        baseline_existing_ids = set(existing_by_id)
        checkpoint_path = _write_baseline_checkpoint(
            local_backup_root, batch_id, baseline_existing_ids, baseline_backup_path,
        )
    elif baseline_backup_path is None:
        full_existing = _find_by_ids(collection, sorted(baseline_existing_ids), projection=None)
        baseline_backup_path = _backup_existing(full_existing, local_backup_root, batch_id)
        checkpoint_path = _write_baseline_checkpoint(
            local_backup_root, batch_id, baseline_existing_ids, baseline_backup_path,
        )
    elif not checkpoint_path.exists():
        checkpoint_path = _write_baseline_checkpoint(
            local_backup_root, batch_id, baseline_existing_ids, baseline_backup_path,
        )
    backup_path = baseline_backup_path
    result["backup_path"] = str(backup_path)
    result["recovery_checkpoint_path"] = str(checkpoint_path)
    result["baseline_existing_ids"] = len(baseline_existing_ids)
    partial_insert_ids = {
        str(document.get("listing_id") or "") for listing_id, document in existing_by_id.items()
        if listing_id not in baseline_existing_ids
        and listing_id not in current_batch_acks
        and document.get("batch_id") == batch_id
        and document.get("operational_batch_incomplete") is True
    }
    result["status"] = "writing"
    print(json.dumps({"event": "batch_write_started", "already_acknowledged": len(current_batch_acks),
                      "existing_to_reconcile": len(existing_by_id) - len(current_batch_acks),
                      "new_records": new_count, "backup_path": str(backup_path)}, ensure_ascii=False), flush=True)
    try:
        if existing_by_id:
            collection.update_many(_query_for_ids(list(existing_by_id)), {"$set": {
                "operational_batch_incomplete": True,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }})

        partial_inserts = [existing_by_id[listing_id] for listing_id in partial_insert_ids]
        for start in range(0, len(partial_inserts), READBACK_CHUNK_SIZE):
            chunk = partial_inserts[start:start + READBACK_CHUNK_SIZE]
            now = datetime.now(timezone.utc).isoformat()
            acknowledged = collection.update_many({"_id": {"$in": [row["_id"] for row in chunk]},
                                                   "batch_id": batch_id}, {"$set": {
                "mongo_write_executed": True,
                "mongo_persistence_state": "ACKNOWLEDGED",
                "mongo_persisted_at": now,
                "mongo_last_acknowledged_batch_id": batch_id,
                "updated_at": now,
            }})
            if acknowledged.matched_count != len(chunk):
                raise RuntimeError("La recuperación no confirmó todos los registros parciales.")
            result["recovered_partial_inserts"] = int(result.get("recovered_partial_inserts", 0)) + len(chunk)

        new_records: list[dict[str, Any]] = []
        for record in records:
            listing_id = str(record["listing_id"])
            if listing_id in current_batch_acks or listing_id in partial_insert_ids:
                continue
            payload = _batch_payload(record, batch_id)
            if listing_id not in existing_by_id:
                new_records.append(payload)
                continue
            write = store.upsert_listing(payload)
            store.mark_persisted(payload, batch_id=batch_id)
            if write.get("upserted_id") is not None:
                result["writes_inserted"] += 1
            else:
                result["writes_updated"] += 1
            print(json.dumps({"event": "existing_record_acknowledged",
                              "acknowledged": result["writes_inserted"] + result["writes_updated"] + len(current_batch_acks)},
                             ensure_ascii=False), flush=True)

        chunk_size = 100
        bulk_acknowledged = 0
        for start in range(0, len(new_records), chunk_size):
            chunk = new_records[start:start + chunk_size]
            operations = []
            for payload in chunk:
                identity, update = _insert_only_update(store, payload, batch_id)
                operations.append(UpdateOne(identity, update, upsert=True))
            bulk_result = collection.bulk_write(operations, ordered=True)
            result["bulk_write_chunks"] += 1
            result["writes_inserted"] += int(bulk_result.upserted_count)

            # A matched document can only be a concurrent insert because
            # preflight classified these IDs as new. Never overwrite it through
            # the insert-only bulk operation; reconcile it with the CRM-safe
            # upsert path and its protected-field merge instead.
            upserted_indices = set((bulk_result.upserted_ids or {}).keys())
            raced_records = [payload for index, payload in enumerate(chunk) if index not in upserted_indices]
            if raced_records:
                for payload in raced_records:
                    write = store.upsert_listing(payload)
                    store.mark_persisted(payload, batch_id=batch_id)
                    if write.get("upserted_id") is not None:
                        result["writes_inserted"] += 1
                    else:
                        result["writes_updated"] += 1

            bulk_acknowledged += len(chunk)
            print(json.dumps({"event": "bulk_chunk_acknowledged", "chunk": result["bulk_write_chunks"],
                              "bulk_records_acknowledged": bulk_acknowledged,
                              "records_in_chunk": len(chunk),
                              "records_total_with_prior_ack": len(current_batch_acks)
                              + result["writes_inserted"] + result["writes_updated"]},
                             ensure_ascii=False), flush=True)
    except Exception as exc:
        result["status"] = "write_stopped_on_error"
        result["write_errors"] += 1
        result["write_error_type"] = type(exc).__name__

    try:
        after = list(collection.find({"batch_id": batch_id}, SUMMARY_READBACK_FIELDS))
        after_counts = Counter(str(row.get("listing_id") or "") for row in after)
        by_id = {str(row.get("listing_id") or ""): row for row in after
                 if str(row.get("listing_id") or "") in set(ids)}
        result["readback_confirmed"] = sum(
            listing_id in by_id and after_counts.get(listing_id) == 1
            and by_id[listing_id].get("mongo_write_executed") is True
            for listing_id in ids
        )
        result["readback_missing"] = len(ids) - result["readback_confirmed"]
        confirmed_ids = {
            listing_id for listing_id, row in by_id.items()
            if row.get("mongo_write_executed") is True
            and row.get("mongo_last_acknowledged_batch_id") == batch_id
        }
        result["readback_confirmed_new_insertions"] = len(confirmed_ids - original_existing_ids)
        result["readback_confirmed_existing_updates"] = len(confirmed_ids & original_existing_ids)
        result["duplicates_after"] = sum(count - 1 for count in after_counts.values() if count > 1)
        result["readback_extra_ids"] = len(set(after_counts) - set(ids))
        result["batch_documents_after"] = sum(after_counts.values())
        manual_mismatches = 0
        protected_mismatches = 0
        after_protected = _find_by_mongo_ids(
            collection, baseline_before_docs, projection=COMPARE_FIELDS, chunk_size=25,
        ) if baseline_before_docs else []
        after_protected_by_id = {str(row.get("listing_id") or ""): row for row in after_protected}
        for listing_id, before in baseline_before_by_id.items():
            observed = after_protected_by_id.get(listing_id, {})
            protected_mismatches += sum(before.get(key) != observed.get(key) for key in PROTECTED_FIELDS)
            if _manual_classification(before) and not _visible_manual_classification_equal(before, observed):
                manual_mismatches += 1
        result["manual_fields_mismatches"] = manual_mismatches
        result["protected_management_assignment_field_mismatches"] = protected_mismatches
        result["stored_state_counts"] = dict(Counter(
            str((row.get("classification") or {}).get("state") or "UNCLASSIFIED")
            for row in by_id.values()
        ))
        result["stored_availability_counts"] = dict(Counter(
            str(row.get("availability_status") or "MISSING") for row in by_id.values()
        ))
        result["stored_documents_with_redundant_root_fields"] = _count_redundant_documents(collection, batch_id)
        result["stored_uncertain_with_more_than_one_photo"] = sum(
            (row.get("classification") or {}).get("state") == "INCIERTO"
            and len(row.get("images") or []) > 1 for row in by_id.values()
        )
        if (result["readback_confirmed"] == len(ids) and result["duplicates_after"] == 0
                and not manual_mismatches and not protected_mismatches
                and result["status"] != "write_stopped_on_error"):
            now = datetime.now(timezone.utc).isoformat()
            completion_update = {"$set": {
                "operational_batch_incomplete": False,
                "operational_batch_completed_at": now,
                "updated_at": now,
            }}
            completed = collection.update_many({"batch_id": batch_id}, completion_update)
            result["batch_completion_write_matched"] = int(completed.matched_count)
            after = list(collection.find({"batch_id": batch_id}, SUMMARY_READBACK_FIELDS))
            by_id = {str(row.get("listing_id") or ""): row for row in after
                     if str(row.get("listing_id") or "") in set(ids)}
            result["batch_completion_confirmed"] = sum(
                listing_id in by_id
                and by_id[listing_id].get("operational_batch_incomplete") is False
                and by_id[listing_id].get("mongo_write_executed") is True
                for listing_id in ids
            )
        after_stats = database.command("dbStats")
        after_coll_stats = database.command("collStats", COLLECTION)
        result["db_documents_after"] = int(after_coll_stats.get("count") or 0)
        result["db_uncompressed_data_bytes_after"] = int(after_stats.get("dataSize") or 0)
        result["db_index_bytes_after"] = int(after_stats.get("indexSize") or 0)
        result["db_total_uncompressed_bytes_after"] = (
            result["db_uncompressed_data_bytes_after"] + result["db_index_bytes_after"]
        )
        if (result["readback_missing"] == 0 and result["duplicates_after"] == 0
                and result.get("batch_completion_confirmed") == len(ids)
                and result.get("batch_completion_write_matched") == len(ids)
                and not manual_mismatches and not protected_mismatches
                and result["status"] != "write_stopped_on_error"):
            result["status"] = "reconciled"
        elif result["status"] != "write_stopped_on_error":
            result["status"] = "reconciliation_mismatch"
    except Exception as exc:
        result["status"] = "readback_error"
        result["readback_error_type"] = type(exc).__name__
    finally:
        client.close()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Concilia un lote Yapo local a URLS.propiedades_captacion.")
    parser.add_argument("--records", required=True, help="Export local ya procesado; no accede a Yapo.")
    parser.add_argument("--expected-count", type=int, default=3505)
    parser.add_argument("--expected-active", type=int, default=3350)
    parser.add_argument("--expected-removed", type=int, default=155)
    parser.add_argument("--report", default="")
    parser.add_argument("--apply", action="store_true", help="Confirma las escrituras tras el preflight.")
    args = parser.parse_args(argv)
    config = AppConfig()
    result = persist_batch(args.records, config, apply=args.apply,
                           expected_count=args.expected_count,
                           expected_active=args.expected_active,
                           expected_removed=args.expected_removed)
    output = Path(args.report) if args.report else (
        Path(os.getenv("LOCALAPPDATA") or Path.home()) / "PROCASA" / "Yapo" /
        "reports" / "operational_search" /
        f"yapo_persist_{result.get('batch_id','batch')}_{'write' if args.apply else 'preflight'}.json"
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(json.dumps({**result, "report_path": str(output)}, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("status") in {"preflight_passed", "reconciled"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
