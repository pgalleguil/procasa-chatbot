"""Replay only fully verified records from a local operational checkpoint."""
from __future__ import annotations

from collections import Counter
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo

from .config import AppConfig
from .mongo_store import MongoStore


ALLOWED_STATES = {
    "CORREDOR_SEGURO", "CORREDOR_PROBABLE", "DUEÑO_SEGURO",
    "DUEÑO_PROBABLE", "INCIERTO",
}
AVAILABILITY_TTL = timedelta(hours=24)


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    else:
        try:
            result = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _safe_error_summary(exc: Exception) -> dict[str, Any]:
    message = str(exc)
    lowered = message.lower()
    categories = (
        ("space_quota_exceeded", ("over your space quota", "writes are blocked on your cluster")),
        ("duplicate_key", ("duplicate key", "e11000")),
        ("unauthorized", ("not authorized", "unauthorized")),
        ("validation_failure", ("document failed validation", "validation failed")),
        ("rate_limited", ("rate limit", "too many requests")),
        ("timeout", ("timed out", "timeout")),
        ("update_path_conflict", ("would create a conflict", "conflict at")),
    )
    category = next((name for name, phrases in categories if any(phrase in lowered for phrase in phrases)),
                    "mongo_operation_failure")
    # Keep useful server wording and field names while stripping listing and contact values.
    message = re.sub(r"https?://\S+", "[URL]", message, flags=re.IGNORECASE)
    message = re.sub(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", "[EMAIL]", message)
    message = re.sub(r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)", "[PHONE_OR_ID]", message)
    message = re.sub(r"\b\d{6,}\b", "[NUMBER]", message)
    def redact_quoted(match: re.Match[str]) -> str:
        value = match.group(2)
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.$-]*", value):
            return match.group(0)
        return match.group(1) + "[VALUE]" + match.group(1)
    message = re.sub(r"(['\"])(.*?)\1", redact_quoted, message)
    return {
        "type": type(exc).__name__,
        "code": getattr(exc, "code", None),
        "code_name": getattr(exc, "code_name", None),
        "category": category,
        "message_redacted": message[:800],
    }


def _record_rejection_reason(record: dict[str, Any], now: datetime) -> str | None:
    if record.get("html_validation_status") != "OK" or record.get("needs_rescrape"):
        return "html_no_verificado"
    if record.get("filter_status") != "PASA":
        return "filtro_no_aprobado"
    if record.get("availability_status") != "ACTIVO":
        return "disponibilidad_no_activa"
    checked_at = _parse_datetime(record.get("availability_checked_at"))
    if not checked_at or checked_at > now or now - checked_at > AVAILABILITY_TTL:
        return "disponibilidad_vencida"
    classification = record.get("classification") or {}
    if classification.get("state") not in ALLOWED_STATES:
        return "clasificacion_no_persistible"
    if not str(record.get("listing_id") or "").isdigit():
        return "id_no_verificable"
    if not record.get("title") or not record.get("description") or not record.get("comuna"):
        return "datos_documentales_incompletos"
    if not record.get("html_path") or not Path(str(record["html_path"])).is_file():
        return "html_local_ausente"
    if record.get("deepseek_call_executed") is True:
        return "ia_no_autorizada"
    if not MongoStore.normalize_listing_url(str(record.get("url") or "")):
        return "url_no_verificable"
    try:
        score = float(record.get("quality_score"))
    except (TypeError, ValueError):
        return "quality_score_ausente"
    if score < 75:
        return "quality_score_bajo"
    return None


def load_verified_checkpoint_records(
    checkpoint_path: str | Path, *, now: datetime | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Load final checkpoint rows and apply the same partial-write gates as the runner."""
    observed_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    latest_by_id: dict[str, dict[str, Any]] = {}
    rejections: Counter[str] = Counter()
    with Path(checkpoint_path).open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except (json.JSONDecodeError, TypeError):
                rejections["checkpoint_linea_invalida"] += 1
                continue
            if row.get("phase") != "final":
                continue
            record = row.get("record")
            if not isinstance(record, dict):
                rejections["registro_final_invalido"] += 1
                continue
            listing_id = str(record.get("listing_id") or "").strip()
            if not listing_id:
                rejections["id_no_verificable"] += 1
                continue
            latest_by_id[listing_id] = record

    candidates: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for record in latest_by_id.values():
        reason = _record_rejection_reason(record, observed_now)
        if reason:
            rejections[reason] += 1
            continue
        normalized_url = MongoStore.normalize_listing_url(str(record.get("url") or ""))
        if normalized_url in seen_urls:
            rejections["url_duplicada_en_lote"] += 1
            continue
        seen_urls.add(normalized_url)
        candidates.append(dict(record))
    return candidates, dict(rejections)


def replay_verified_checkpoint(
    checkpoint_path: str | Path,
    summary_path: str | Path,
    store: MongoStore,
    *,
    execute: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Optionally persist verified, fresh records and reconcile by portal-scoped ID.

    The default is a read-free preflight. A write requires an explicit ``execute=True``
    and a batch summary proving the original filter, Mongo deduplication, and (for UF)
    official-value gates passed. Every partial write remains held for manual review.
    """
    generated_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    summary = json.loads(Path(summary_path).read_text(encoding="utf-8"))
    scope = summary.get("scope") or {}
    gate = summary.get("persistence_gate") or {}
    uf_required = str(scope.get("price_currency") or "").upper() == "UF"
    uf_local_date = generated_at.astimezone(ZoneInfo("America/Santiago")).date().isoformat()
    authorization = bool(
        summary.get("search_filters_verified")
        and summary.get("mongo_dedup_verified")
        and gate.get("partial_write_allowed")
        and (not uf_required or (
            summary.get("uf_conversion_fresh")
            and summary.get("uf_refresh_status") == "SII_OFFICIAL"
            and str(summary.get("uf_date") or "") == uf_local_date
        ))
    )
    records, rejected = load_verified_checkpoint_records(checkpoint_path, now=generated_at)
    result: dict[str, Any] = {
        "batch_id": str(summary.get("batch_id") or ""),
        "mode": "write" if execute else "preflight",
        "authorization_gates_passed": authorization,
        "records_eligible": len(records),
        "records_rejected_by_reason": rejected,
        "classification_counts": dict(Counter(
            str((record.get("classification") or {}).get("state") or "")
            for record in records
        )),
        "writes": 0,
        "inserted": 0,
        "matched": 0,
        "modified": 0,
        "readback_confirmed": 0,
        "readback_missing": 0,
        "status": "preflight_only",
        "generated_at": generated_at.isoformat(),
    }
    if not execute:
        return result
    if not authorization:
        result["status"] = "blocked_summary_gates"
        return result
    if (store.config.mongo_db, store.config.mongo_collection) != ("URLS", "propiedades_captacion"):
        result["status"] = "blocked_wrong_mongo_target"
        return result
    if not records:
        result["status"] = "no_eligible_records"
        return result

    batch_id = result["batch_id"]
    try:
        replayed_before = {
            str(doc.get("listing_id"))
            for doc in store.collection().find(
                {"batch_id": batch_id, "checkpoint_replay": True},
                {"_id": 0, "listing_id": 1},
            )
            if doc.get("listing_id") is not None
        }
    except Exception as exc:
        result["status"] = "readback_error"
        result["readback_error"] = _safe_error_summary(exc)
        return result
    result["already_replayed"] = len(replayed_before & {str(r["listing_id"]) for r in records})

    for record in records:
        if str(record["listing_id"]) in replayed_before:
            continue
        payload = dict(record)
        payload["operational_collection_hold"] = True
        payload["manual_review_required"] = True
        payload["operational_batch_incomplete"] = True
        payload["mongo_write_executed"] = True
        payload["checkpoint_replay"] = True
        try:
            store._yapo_identity_query(payload)
            write_result = store.upsert_listing(payload)
        except Exception as exc:
            result["status"] = "write_stopped_on_error"
            result["write_error"] = _safe_error_summary(exc)
            break
        result["writes"] += 1
        result["inserted"] += int(write_result.get("upserted_id") is not None)
        result["matched"] += int(write_result.get("matched_count") or 0)
        result["modified"] += int(write_result.get("modified_count") or 0)
    try:
        candidate_ids = {str(record["listing_id"]) for record in records}
        readback_ids = {
            str(doc.get("listing_id"))
            for doc in store.collection().find(
                {"batch_id": batch_id, "checkpoint_replay": True,
                 "listing_id": {"$in": sorted(candidate_ids)}},
                {"_id": 0, "listing_id": 1},
            )
            if doc.get("listing_id") is not None
        }
        result["readback_confirmed"] = len(candidate_ids & readback_ids)
        result["readback_missing"] = len(candidate_ids - readback_ids)
        if result["readback_missing"] == 0 and result["status"] != "write_stopped_on_error":
            result["status"] = "reconciled"
        elif result["status"] != "write_stopped_on_error":
            result["status"] = "reconciliation_mismatch"
    except Exception as exc:
        result["status"] = "readback_error"
        result["readback_error"] = _safe_error_summary(exc)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reprocesa localmente y concilia solo registros verificados de un checkpoint Yapo."
    )
    parser.add_argument("--checkpoint", required=True)
    parser.add_argument("--summary", required=True)
    parser.add_argument("--report", required=True, help="JSON agregado bajo %LOCALAPPDATA%\\PROCASA\\Yapo")
    parser.add_argument("--write", action="store_true", help="Autoriza replay de fichas elegibles a MongoDB")
    args = parser.parse_args(argv)
    local_root = Path(os.getenv("LOCALAPPDATA") or (Path.home() / ".local" / "share")) / "PROCASA" / "Yapo"
    report_path = Path(args.report).resolve()
    try:
        report_path.relative_to(local_root.resolve())
    except ValueError:
        parser.error("El informe detallado debe permanecer dentro de %LOCALAPPDATA%\\PROCASA\\Yapo.")
    config = AppConfig()
    if args.write and not config.mongo_uri:
        parser.error("MONGO_URI no está configurado; se detiene antes de abrir MongoDB.")
    result = replay_verified_checkpoint(
        args.checkpoint, args.summary, MongoStore(config), execute=args.write,
    )
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] in {"preflight_only", "reconciled"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
