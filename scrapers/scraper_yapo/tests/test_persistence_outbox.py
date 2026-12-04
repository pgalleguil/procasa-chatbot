from types import SimpleNamespace

import pytest

from scrapers.scraper_yapo.config import AppConfig
from scrapers.scraper_yapo.persistence_outbox import PersistentMongoOutbox


class FakeDatabase:
    def __init__(self, backend):
        self.backend = backend

    def command(self, name):
        assert name == "ping"
        if not self.backend.available:
            raise self.backend.failure
        return {"ok": 1}


class FakeBackend:
    def __init__(self):
        self.available = True
        self.failure = ConnectionError("offline")
        self.records = {}
        self.calls = []


class FakeStore:
    def __init__(self, config, backend):
        self.config = config
        self.backend = backend
        self.client = None

    def collection(self):
        return SimpleNamespace(database=FakeDatabase(self.backend))

    def register_pending_discovery(self, record):
        listing_id = record["listing_id"]
        old = self.backend.records.setdefault(listing_id, {
            "listing_id": listing_id, "url": record["url"],
            "origen": "yapo", "processing_state": "DISCOVERED_PENDING",
        })
        old["last_discovery_batch_id"] = record["batch_id"]
        self.backend.calls.append(("discovered", listing_id))
        return {"inserted": len([c for c in self.backend.calls if c == ("discovered", listing_id)]) == 1,
                "matched_count": 0, "modified_count": 0}

    def update_processing_checkpoint(self, record, *, phase):
        self.backend.records[record["listing_id"]]["description"] = record.get("description")
        self.backend.calls.append((phase, record["listing_id"]))
        return {"matched_count": 1, "modified_count": 1}

    def mark_processing_pending(self, record, *, batch_id, error_code=""):
        old = self.backend.records[record["listing_id"]]
        old["processing_state"] = "PENDING_RETRY"
        old["last_processing_error_code"] = error_code
        return {"matched_count": 1, "modified_count": 1}

    def upsert_listing(self, record):
        listing_id = record["listing_id"]
        old = self.backend.records.setdefault(listing_id, {"listing_id": listing_id})
        protected = {"gestion", "asignacion", "manual_review"}
        manual = (old.get("classification") or {}).get("decision_source") == "manual_scope_audit"
        for key, value in record.items():
            if key not in protected and not (key == "classification" and manual):
                old[key] = value
        self.backend.calls.append(("upsert", listing_id))
        return {"matched_count": 1, "modified_count": 1, "upserted_id": None}

    def mark_persisted(self, record, *, batch_id):
        old = self.backend.records[record["listing_id"]]
        old["mongo_write_executed"] = True
        old["mongo_persistence_state"] = "ACKNOWLEDGED"
        return {"matched_count": 1, "modified_count": 1, "acknowledged": True}


def _config():
    return AppConfig(mongo_uri="fake", mongo_db="URLS", mongo_collection="propiedades_captacion")


def _record(**overrides):
    row = {
        "listing_id": "12345678", "url": "https://www.yapo.cl/casas/12345678",
        "batch_id": "batch-test", "discovered_at": "2026-12-03T12:00:00Z",
    }
    row.update(overrides)
    return row


@pytest.mark.parametrize("failure", [ConnectionError("internet down"), TimeoutError("Mongo timeout")])
def test_outbox_keeps_operations_pending_until_mongo_ack_and_retries(tmp_path, failure):
    backend = FakeBackend()
    backend.available = False
    backend.failure = failure
    existing = backend.records.setdefault("12345678", {
        "listing_id": "12345678", "classification": {
            "state": "DUEÑO_PROBABLE", "decision_source": "manual_scope_audit",
        },
        "gestion": {"notas": ["seguimiento existente"]},
        "asignacion": {"ejecutivo": "agente-1"},
        "manual_review": {"approved": True},
    })
    path = tmp_path / "batch.jsonl"
    factory = lambda config: FakeStore(config, backend)
    queue = PersistentMongoOutbox(path, _config(), start_worker=False, store_factory=factory)
    assert queue.enqueue("discovered", _record()) is True
    assert queue.enqueue("discovered", _record()) is False
    assert queue.enqueue("progress", _record(description="Ficha extraída"), phase="extracted")
    assert queue.enqueue("upsert", _record(
        processing_state="CLASSIFIED", operational_collection_hold=True,
        classification={"state": "CORREDOR_SEGURO", "source": "batch-rule"},
    ))

    assert queue.sync_once() == 0
    state = queue.snapshot()
    assert state["mongo_connected"] is False
    assert state["sync_pending"] == 1
    assert state["mongo_saved"] == 0
    assert len(path.read_text(encoding="utf-8").splitlines()) == 3

    backend.available = True
    assert queue.sync_once() == 3
    state = queue.snapshot()
    assert state["sync_pending"] == 0
    assert state["mongo_saved"] == 1
    assert state["mongo_classified_saved"] == 1
    assert state["mongo_connected"] is True
    assert existing["classification"]["state"] == "DUEÑO_PROBABLE"
    assert existing["gestion"] == {"notas": ["seguimiento existente"]}
    assert existing["asignacion"] == {"ejecutivo": "agente-1"}
    assert existing["manual_review"]["approved"] is True
    assert existing["mongo_write_executed"] is True

    restarted = PersistentMongoOutbox(path, _config(), start_worker=False, store_factory=factory)
    assert restarted.snapshot()["sync_pending_operations"] == 0
    assert restarted.sync_once() == 0
    assert len([call for call in backend.calls if call == ("upsert", "12345678")]) == 1


def test_outbox_recovers_queue_after_unexpected_process_exit(tmp_path):
    backend = FakeBackend()
    factory = lambda config: FakeStore(config, backend)
    path = tmp_path / "crashed.jsonl"
    before_crash = PersistentMongoOutbox(path, _config(), start_worker=False, store_factory=factory)
    before_crash.enqueue("discovered", _record())
    # Simulate a power cut: do not call close() or append a local ack.
    recovered = PersistentMongoOutbox(path, _config(), start_worker=False, store_factory=factory)
    assert recovered.snapshot()["sync_pending"] == 1
    assert recovered.sync_once() == 1
    assert recovered.snapshot()["sync_pending"] == 0
    assert backend.records["12345678"]["mongo_write_executed"] is True


def test_outbox_replays_missing_ack_idempotently(tmp_path):
    backend = FakeBackend()
    backend.records["12345678"] = {"listing_id": "12345678", "processing_state": "DISCOVERED_PENDING"}
    factory = lambda config: FakeStore(config, backend)
    path = tmp_path / "unacked.jsonl"
    queue = PersistentMongoOutbox(path, _config(), start_worker=False, store_factory=factory)
    queue.enqueue("upsert", _record(classification={"state": "INCIERTO"}))
    # Mongo accepted the operation, then the client was cut before the local ack.
    backend.records["12345678"]["classification"] = {"state": "INCIERTO"}
    restarted = PersistentMongoOutbox(path, _config(), start_worker=False, store_factory=factory)
    assert restarted.sync_once() == 1
    assert len([call for call in backend.calls if call == ("upsert", "12345678")]) == 1
    assert restarted.snapshot()["mongo_classified_saved"] == 1
