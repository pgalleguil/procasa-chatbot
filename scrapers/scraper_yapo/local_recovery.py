"""Local-only checkpoint recovery. No network access or Mongo writes here."""
from __future__ import annotations

import json
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Any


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
            row = event.get("record")
            if isinstance(row, dict) and str(row.get("listing_id") or "").isdigit():
                rows[str(row["listing_id"])] = row
    return list(rows.values())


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
