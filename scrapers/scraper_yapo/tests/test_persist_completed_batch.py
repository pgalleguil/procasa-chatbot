import gzip
import json

from scrapers.scraper_yapo.persist_completed_batch import (
    _batch_payload,
    _load_baseline_checkpoint,
    _insert_only_update,
    _write_baseline_checkpoint,
)
from scrapers.scraper_yapo.config import AppConfig
from scrapers.scraper_yapo import mongo_store as mongo_store_module
from scrapers.scraper_yapo.mongo_store import MongoStore


class _SanitizingStore:
    @staticmethod
    def _sanitize_payload(record):
        return {key: value for key, value in record.items() if key not in {"html", "raw_html", "details"}}

    @staticmethod
    def _yapo_identity_query(record):
        return {"origen": "yapo", "listing_id": str(record["listing_id"])}


def test_batch_payload_holds_records_until_whole_batch_reconciles():
    payload = _batch_payload(
        {"listing_id": "26123456", "url": "https://www.yapo.cl/26123456", "html": "private html"},
        "batch-1",
    )

    assert payload["batch_id"] == "batch-1"
    assert payload["operational_batch_incomplete"] is True
    assert payload["operational_collection_hold"] is True
    assert payload["assignment_ready"] is False
    assert payload["exclude_from_assignment"] is True
    assert "mongo_write_executed" not in payload


def test_new_record_bulk_operation_is_insert_only_and_drops_html():
    record = {
        "listing_id": "26123456",
        "url": "https://www.yapo.cl/26123456",
        "html": "private html",
        "classification": {"state": "CORREDOR_SEGURO"},
    }

    identity, update = _insert_only_update(_SanitizingStore(), record, "batch-1")

    assert identity == {"origen": "yapo", "listing_id": "26123456"}
    assert set(update) == {"$setOnInsert"}
    inserted = update["$setOnInsert"]
    assert inserted["operational_collection_hold"] is True
    assert inserted["operational_batch_incomplete"] is True
    assert inserted["classification"]["state"] == "CORREDOR_SEGURO"
    assert "html" not in inserted and "raw_html" not in inserted and "details" not in inserted


def test_recovery_manifest_keeps_the_original_existing_id_set(tmp_path):
    backup = tmp_path / "propiedades_captacion_batch-1_20261203T120000Z.jsonl.gz"
    with gzip.open(backup, "wt", encoding="utf-8") as handle:
        handle.write(json.dumps({"backup_type": "pre_yapo_batch_write"}) + "\n")
        handle.write(json.dumps({"listing_id": "1001"}) + "\n")
        handle.write(json.dumps({"listing_id": "1002"}) + "\n")

    baseline, baseline_backup, checkpoint = _load_baseline_checkpoint(tmp_path, "batch-1")

    assert baseline == {"1001", "1002"}
    assert baseline_backup == backup
    _write_baseline_checkpoint(tmp_path, "batch-1", baseline, baseline_backup)
    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert saved["baseline_existing_ids"] == ["1001", "1002"]
    assert not checkpoint.with_suffix(".json.tmp").exists()


def test_mongo_client_requires_majority_ack_and_allows_batch_timeout_override(monkeypatch):
    captured = {}

    class Client:
        def __init__(self, uri, **kwargs):
            captured["uri"] = uri
            captured.update(kwargs)

    monkeypatch.setattr(mongo_store_module, "MongoClient", Client)
    store = MongoStore(AppConfig(mongo_uri="mongodb://unit-test"))

    store.connect(write_timeout_ms=60000, socket_timeout_ms=90000)

    assert captured["w"] == "majority"
    assert captured["retryWrites"] is True
    assert captured["wtimeoutMS"] == 60000
    assert captured["socketTimeoutMS"] == 90000
