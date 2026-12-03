"""Local-only checkpoint recovery. No network access or Mongo writes here."""
from __future__ import annotations

import json
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Any
from urllib.parse import urlparse


def load_verified_records(path: Path, *, max_age_hours: int = 24) -> dict[str, dict[str, Any]]:
    """Reuse only verified snapshots with a matching saved HTML and recent timestamp."""
    rows = {}
    now = datetime.now(timezone.utc)
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                event = json.loads(line)
            except ValueError:
                # A process interruption may leave a truncated last line.
                continue
            if event.get("phase") not in {"preliminary", "final"}:
                continue
            supersedes_id = str(event.get("supersedes_listing_id") or "").strip()
            if supersedes_id:
                rows.pop(supersedes_id, None)
            row = event.get("record")
            if not isinstance(row, dict):
                continue
            listing_id = str(row.get("listing_id") or "")
            if not listing_id.isdigit():
                continue
            if row.get("html_validation_status") == "LISTING_REMOVED" or row.get("availability_status") == "DESACTIVADO":
                rows.pop(listing_id, None)
                continue
            if row.get("html_validation_status") != "OK" or row.get("needs_rescrape"):
                continue
            if row.get("availability_status") != "ACTIVO" or row.get("filter_status") not in {"PASA", "FUERA_DE_FILTRO"}:
                continue
            if not row.get("html_path") or not Path(row["html_path"]).is_file():
                continue
            try:
                checked = datetime.fromisoformat(str(row.get("availability_checked_at") or "").replace("Z", "+00:00"))
                if not now - timedelta(hours=max_age_hours) <= checked <= now:
                    continue
            except (TypeError, ValueError):
                continue
            rows[listing_id] = row
    return rows


def read_checkpoint(path: Path) -> list[dict[str, Any]]:
    rows = {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("phase") not in {"preliminary", "final"}:
                continue
            supersedes_id = str(event.get("supersedes_listing_id") or "").strip()
            if supersedes_id:
                rows.pop(supersedes_id, None)
            row = event.get("record")
            if isinstance(row, dict) and str(row.get("listing_id") or "").isdigit():
                rows[str(row["listing_id"])] = row
    return list(rows.values())


def load_discovery_snapshot(
    records_path: str | Path,
    summary_path: str | Path,
    checkpoint_path: str | Path,
    *,
    expected_scope: dict[str, Any],
) -> dict[str, Any]:
    """Restore a complete discovery universe from local artifacts only.

    This deliberately does not contact Yapo, MongoDB, FlashProxy, or write a
    checkpoint. It validates agreement between the saved records, final
    checkpoint rows, page log, batch id, and search scope before returning a
    replayable candidate list.
    """
    records_file = Path(records_path)
    summary_file = Path(summary_path)
    checkpoint_file = Path(checkpoint_path)
    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    records = json.loads(records_file.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        raise ValueError("recovery_records_not_a_list")
    if summary.get("pagination_complete") is not True:
        raise ValueError("recovery_discovery_was_not_complete")
    saved_scope = summary.get("scope")
    if not isinstance(saved_scope, dict):
        raise ValueError("recovery_scope_missing")
    saved_scope_projection = {key: saved_scope.get(key) for key in expected_scope}
    if saved_scope_projection != expected_scope:
        raise ValueError("recovery_scope_mismatch")
    pages = summary.get("page_log")
    if not isinstance(pages, list) or len(pages) != int(summary.get("pages_visited") or -1):
        raise ValueError("recovery_page_log_incomplete")
    if not pages or any(
        str(page.get("status") or "").lower() not in {"complete", "empty"}
        or not bool((page.get("filter_validation") or {}).get("verified"))
        for page in pages if isinstance(page, dict)
    ):
        raise ValueError("recovery_page_log_unverified")
    if any(not isinstance(page, dict) for page in pages):
        raise ValueError("recovery_page_log_invalid")

    expected_batch = str(summary.get("batch_id") or "")
    if not expected_batch:
        raise ValueError("recovery_batch_id_missing")
    if len({str(row.get("listing_id") or "") for row in records if isinstance(row, dict)}) != len(records):
        raise ValueError("recovery_records_duplicate_ids")
    records_by_url: dict[str, dict[str, Any]] = {}
    for row in records:
        if not isinstance(row, dict):
            raise ValueError("recovery_record_invalid")
        listing_id = str(row.get("listing_id") or "").strip()
        if not listing_id.isdigit():
            raise ValueError("recovery_record_id_invalid")
        url_key = _recovery_url_key(str(row.get("url") or ""))
        if not url_key or url_key in records_by_url:
            raise ValueError("recovery_records_duplicate_urls")
        records_by_url[url_key] = row

    checkpoint_rows = read_checkpoint(checkpoint_file)
    checkpoint_by_url = {
        _recovery_url_key(str(row.get("url") or "")): row
        for row in checkpoint_rows
        if str(row.get("listing_id") or "").strip().isdigit()
        and _recovery_url_key(str(row.get("url") or ""))
    }
    if set(records_by_url) != set(checkpoint_by_url):
        raise ValueError("recovery_checkpoint_universe_mismatch")
    expected_total = int(summary.get("ads_discovered_unique") or summary.get("ads_discovered") or 0)
    if expected_total and expected_total != len(records_by_url):
        raise ValueError("recovery_universe_count_mismatch")

    candidates: list[dict[str, Any]] = []
    id_corrections: list[dict[str, str]] = []
    valid_saved_html = 0
    for url_key, record in records_by_url.items():
        checkpoint_row = checkpoint_by_url[url_key]
        saved_url = str(record.get("url") or "").strip()
        checkpoint_url = str(checkpoint_row.get("url") or "").strip()
        if saved_url and checkpoint_url and saved_url != checkpoint_url:
            raise ValueError("recovery_record_url_mismatch")
        url = checkpoint_url or saved_url
        parsed = urlparse(url)
        if parsed.hostname not in {"www.yapo.cl", "yapo.cl"}:
            raise ValueError("recovery_record_host_invalid")
        path_id = next((part for part in reversed(parsed.path.rstrip("/").split("/")) if part.isdigit()), "")
        candidate = {**record, **checkpoint_row}
        prior_id = str(checkpoint_row.get("listing_id") or record.get("listing_id") or "").strip()
        if not path_id:
            raise ValueError("recovery_record_url_id_missing")
        candidate["listing_id"] = path_id
        if path_id != prior_id:
            candidate["listing_id_original"] = prior_id
            candidate["listing_id_corrected_from_url"] = True
            candidate["listing_id_source"] = "terminal_url_segment"
            id_corrections.append({
                "prior_listing_id": prior_id, "listing_id": path_id,
                "url": url,
            })
        elif str(record.get("listing_id") or "") != str(checkpoint_row.get("listing_id") or ""):
            candidate["listing_id_original"] = str(record.get("listing_id") or "")
            candidate["listing_id_corrected_from_url"] = True
            candidate["listing_id_source"] = "terminal_url_segment"
            id_corrections.append({
                "prior_listing_id": str(record.get("listing_id") or ""),
                "listing_id": path_id, "url": url,
            })
        candidate["url"] = url
        candidate["page_number"] = checkpoint_row.get("page_number") or record.get("page_number")
        if not candidate.get("page_number"):
            raise ValueError("recovery_page_number_missing")
        candidates.append(candidate)
        html_path = Path(str(candidate.get("html_path") or ""))
        if (
            candidate.get("html_validation_status") == "OK"
            and candidate.get("availability_status") == "ACTIVO"
            and not candidate.get("needs_rescrape")
            and html_path.is_file()
        ):
            valid_saved_html += 1

    if len({str(row.get("listing_id") or "") for row in candidates}) != len(candidates):
        raise ValueError("recovery_url_listing_id_collision")

    reusable_recent = load_verified_records(checkpoint_file)
    return {
        "batch_id": expected_batch,
        "scope": expected_scope,
        "pagination_complete": True,
        "page_log": pages,
        "pages_reused_from_checkpoint": len(pages),
        "records": candidates,
        "discovered_unique": len(candidates),
        "id_corrections": id_corrections,
        "id_correction_count": len(id_corrections),
        "valid_saved_html_records": valid_saved_html,
        "pending_records": len(candidates) - valid_saved_html,
        "recent_verified_records": len(reusable_recent),
        "verified_records": reusable_recent,
        "source_paths": {
            "records": str(records_file),
            "summary": str(summary_file),
            "checkpoint": str(checkpoint_file),
        },
    }


def _recovery_url_key(url: str) -> str:
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    if host not in {"www.yapo.cl", "yapo.cl"}:
        return ""
    return f"{host}{parsed.path.rstrip('/')}"


def scope_key(search) -> dict[str, Any]:
    scope = search.to_dict()
    result = {k: scope.get(k) for k in ("region_slug", "communes", "operation", "property_type",
                                     "price_min", "price_max", "price_currency",
                                     "bedrooms_min", "bedrooms_max", "bathrooms_min", "bathrooms_max",
                                     "surface_min_m2", "surface_max_m2")}
    if scope.get("detail_filters"):
        result["detail_filters"] = scope["detail_filters"]
    return result


def reuse_verified_record(row: dict[str, Any], saved: dict[str, Any], search, config):
    """Revalidate the saved HTML and filters using the current official UF."""
    from .downloader import validate_html
    from .discovery import normalize_yapo_url
    from .extractor import extract_listing_fields
    from .enrich import _enrich_property_fields
    from .pilot import validate_listing_filters, _apply_schema_price_fields
    if normalize_yapo_url(str(row.get("url") or "")) != normalize_yapo_url(str(saved.get("url") or "")):
        return None
    try:
        html = Path(saved["html_path"]).read_text(encoding="utf-8")
        if validate_html(html).get("status") != "OK":
            return None
        extracted = extract_listing_fields(html, source_url=row["url"])
        original_commune = extracted.get("comuna")
        provenance = extracted.get("comuna_source")
        evidence = extracted.get("comuna_evidence")
        extracted["discovery_comuna"] = row.get("discovery_comuna", "")
        extracted = _enrich_property_fields(extracted, row["url"], config.uf_valor_clp, config.uf_fecha)
        extracted.update(comuna=original_commune, comuna_source=provenance, comuna_evidence=evidence)
        _apply_schema_price_fields(extracted, config)
        validation = validate_listing_filters(search, row, extracted,
                                              uf_value_clp=config.uf_valor_clp, uf_date=config.uf_fecha)
        # Do not reuse a snapshot with changed filter result or stale currency.
        if validation["status"] != saved.get("filter_status"):
            return None
        if search.price_currency and str(saved.get("uf_date") or saved.get("uf_fecha") or "") != str(config.uf_fecha):
            return None
        return {**saved, "resume_reused_snapshot": True, "filter_validation": validation,
                "mongo_write_executed": False}
    except (OSError, ValueError, TypeError, KeyError):
        return None
