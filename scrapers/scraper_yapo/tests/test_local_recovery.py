from datetime import datetime, timedelta, timezone
import json

from scrapers.scraper_yapo.local_recovery import load_verified_records, read_checkpoint, scope_key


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
