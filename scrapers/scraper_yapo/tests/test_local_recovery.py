from datetime import datetime, timedelta, timezone
import json
import pytest

from scrapers.scraper_yapo.local_recovery import (
    load_discovery_snapshot, load_verified_records, read_checkpoint, scope_key,
)


def test_checkpoint_ignores_unverified_removed_and_corrupt_rows(tmp_path):
    html = tmp_path / "saved.html"
    html.write_text("<html>fixture</html>", encoding="utf-8")
    now = datetime.now(timezone.utc)
    base = {"listing_id": "12345678", "html_validation_status": "OK",
            "availability_status": "ACTIVO", "filter_status": "PASA",
            "availability_checked_at": now.isoformat(), "html_path": str(html)}
    entries = [
        base, {**base, "listing_id": "12345679", "availability_status": "NO_VERIFICADO"},
        {**base, "listing_id": "12345680", "availability_checked_at": (now - timedelta(days=2)).isoformat()},
        {**base, "listing_id": "12345681"},
        {**base, "listing_id": "12345681", "html_validation_status": "LISTING_REMOVED", "availability_status": "DESACTIVADO"},
    ]
    journal = tmp_path / "checkpoint.jsonl"
    journal.write_text("\n".join(json.dumps({"phase": "final", "record": row}) for row in entries) + "\n{", encoding="utf-8")
    assert set(load_verified_records(journal)) == {"12345678"}
    assert len(read_checkpoint(journal)) == 4


def test_scope_key_distinguishes_regions_and_currencies():
    from scrapers.scraper_yapo.search_config import SearchConfig
    one = SearchConfig(region="Región Metropolitana", communes=("Maipú",),
                       operation="venta", property_type="casa", price_min=3000,
                       price_max=6000, price_currency="UF")
    other = SearchConfig(region="Región Metropolitana", communes=("Maipú",),
                         operation="venta", property_type="casa", price_min=3000,
                         price_max=6000, price_currency="CLP")
    assert scope_key(one) != scope_key(other)
    assert scope_key(one)["region_slug"]


def test_offline_reprocess_skips_missing_and_unverified_html():
    from scrapers.scraper_yapo.reprocess_local import reprocess_records
    summary, rows = reprocess_records([
        {"listing_id": "12345678", "html_validation_status": "OK"},
        {"listing_id": "12345679", "html_validation_status": "BLOCKED"},
    ])
    assert rows == []
    assert summary["skipped"] == {"missing_html": 1, "not_verified": 1}
    assert summary["portal_requests"] == summary["mongo_writes"] == 0


def test_discovery_snapshot_restores_universe_without_network_or_checkpoint_writes(tmp_path):
    html = tmp_path / "saved.html"
    html.write_text("<html>saved listing</html>", encoding="utf-8")
    now = datetime.now(timezone.utc).isoformat()
    scope = {
        "region_slug": "region-metropolitana", "communes": ["santiago"],
        "operation": "venta", "property_type": "departamento",
        "price_min": "2000", "price_max": "4000", "price_currency": "UF",
        "bedrooms_min": "", "bedrooms_max": "", "bathrooms_min": "", "bathrooms_max": "",
        "surface_min_m2": "", "surface_max_m2": "",
    }
    rows = [
        {"listing_id": "12345678", "url": "https://www.yapo.cl/ad/12345678",
         "page_number": 1, "html_validation_status": "OK", "availability_status": "ACTIVO",
         "availability_checked_at": now, "filter_status": "PASA", "html_path": str(html),
         "needs_rescrape": False},
        {"listing_id": "12345679", "url": "https://www.yapo.cl/ad/12345679",
         "page_number": 1, "html_validation_status": None, "availability_status": "NO_VERIFICADO",
         "filter_status": "PENDIENTE_VALIDACION", "html_path": None,
         "needs_rescrape": True},
        {"listing_id": "173327",
         "url": "https://www.yapo.cl/bienes-raices-venta-de-propiedades-apartamentos/173327/32634146",
         "page_number": 1, "html_validation_status": None, "availability_status": "NO_VERIFICADO",
         "filter_status": "PENDIENTE_VALIDACION", "html_path": None,
         "needs_rescrape": True},
    ]
    records_path = tmp_path / "records.json"
    summary_path = tmp_path / "summary.json"
    checkpoint_path = tmp_path / "checkpoint.jsonl"
    records_path.write_text(json.dumps(rows), encoding="utf-8")
    page = {"page_number": 1, "status": "complete", "listing_count": 2,
            "filter_validation": {"verified": True}, "pagination_request_urls": [{"method": "POST"}]}
    summary_path.write_text(json.dumps({
        "batch_id": "saved_batch", "scope": scope, "pagination_complete": True,
            "pages_visited": 1, "page_log": [page], "ads_discovered_unique": 3,
    }), encoding="utf-8")
    checkpoint_path.write_text("\n".join(
        json.dumps({"phase": "final", "record": row}) for row in rows
    ) + "\n", encoding="utf-8")
    before = {path: path.stat().st_mtime_ns for path in (records_path, summary_path, checkpoint_path)}

    snapshot = load_discovery_snapshot(
        records_path, summary_path, checkpoint_path, expected_scope=scope,
    )

    assert snapshot["batch_id"] == "saved_batch"
    assert snapshot["pages_reused_from_checkpoint"] == 1
    assert snapshot["discovered_unique"] == 3
    assert snapshot["valid_saved_html_records"] == 1
    assert snapshot["pending_records"] == 2
    assert snapshot["recent_verified_records"] == 1
    assert snapshot["id_correction_count"] == 1
    corrected = next(row for row in snapshot["records"] if row.get("listing_id_corrected_from_url"))
    assert corrected["listing_id"] == "32634146"
    assert corrected["listing_id_original"] == "173327"
    assert {path: path.stat().st_mtime_ns for path in before} == before


def test_discovery_snapshot_rejects_wrong_scope_and_incomplete_pages(tmp_path):
    record = {"listing_id": "12345678", "url": "https://www.yapo.cl/ad/12345678", "page_number": 1}
    records_path = tmp_path / "records.json"
    summary_path = tmp_path / "summary.json"
    checkpoint_path = tmp_path / "checkpoint.jsonl"
    scope = {"operation": "venta"}
    records_path.write_text(json.dumps([record]), encoding="utf-8")
    checkpoint_path.write_text(json.dumps({"phase": "final", "record": record}) + "\n", encoding="utf-8")
    summary = {"batch_id": "batch", "scope": scope, "pagination_complete": True,
               "pages_visited": 1, "page_log": [{"page_number": 1, "status": "complete",
               "filter_validation": {"verified": True}}], "ads_discovered_unique": 1}
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    with pytest.raises(ValueError, match="scope_mismatch"):
        load_discovery_snapshot(records_path, summary_path, checkpoint_path,
                                expected_scope={"operation": "arriendo"})
    summary["pages_visited"] = 2
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    with pytest.raises(ValueError, match="page_log_incomplete"):
        load_discovery_snapshot(records_path, summary_path, checkpoint_path, expected_scope=scope)
