import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from scrapers.scraper_yapo.checkpoint_replay import (
    _safe_error_summary,
    load_verified_checkpoint_records,
    replay_verified_checkpoint,
)


NOW = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)


def _record(html_path: Path, *, listing_id: str = "123456789", checked_at=None):
    return {
        "batch_id": "batch-test",
        "listing_id": listing_id,
        "url": f"https://www.yapo.cl/123456789.html",
        "html_validation_status": "OK",
        "needs_rescrape": False,
        "filter_status": "PASA",
        "availability_status": "ACTIVO",
        "availability_checked_at": (checked_at or NOW - timedelta(minutes=20)).isoformat(),
        "classification": {"state": "CORREDOR_PROBABLE"},
        "title": "Casa de prueba",
        "description": "Descripción sintética para regresión.",
        "comuna": "Maipú",
        "html_path": str(html_path),
        "quality_score": 88,
        "deepseek_call_executed": False,
    }


def _summary(path: Path):
    payload = {
        "batch_id": "batch-test",
        "scope": {"price_currency": "UF"},
        "search_filters_verified": True,
        "mongo_dedup_verified": True,
        "uf_conversion_fresh": True,
        "uf_refresh_status": "SII_OFFICIAL",
        "uf_date": NOW.date().isoformat(),
        "persistence_gate": {"partial_write_allowed": True},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


class _FakeStore:
    config = SimpleNamespace(mongo_db="URLS", mongo_collection="propiedades_captacion")

    def __init__(self):
        self.writes = []

    def _yapo_identity_query(self, payload):
        assert payload["url"].startswith("https://www.yapo.cl/")
        return {"identity_valid": True}

    def upsert_listing(self, payload):
        self.writes.append(payload)
        return {"matched_count": 0, "modified_count": 0, "upserted_id": "synthetic-id"}

    def existing_listing_ids(self, listing_ids):
        return set(listing_ids)

    def collection(self):
        return self

    def find(self, query, projection):
        ids = query.get("listing_id", {}).get("$in")
        return [
            {"listing_id": record["listing_id"]}
            for record in self.writes
            if record.get("batch_id") == query.get("batch_id")
            and record.get("checkpoint_replay") is True
            and (ids is None or record.get("listing_id") in ids)
        ]


def test_checkpoint_replay_only_selects_final_verified_and_fresh_records(tmp_path):
    html = tmp_path / "verified.html"
    html.write_text("<html>synthetic</html>", encoding="utf-8")
    fresh = _record(html)
    stale = _record(html, listing_id="123456790", checked_at=NOW - timedelta(hours=25))
    checkpoint = tmp_path / "batch.jsonl"
    checkpoint.write_text("\n".join([
        json.dumps({"phase": "preliminary", "record": fresh}),
        json.dumps({"phase": "final", "record": fresh}),
        json.dumps({"phase": "final", "record": stale}),
    ]), encoding="utf-8")

    records, rejected = load_verified_checkpoint_records(checkpoint, now=NOW)

    assert [record["listing_id"] for record in records] == ["123456789"]
    assert rejected == {"disponibilidad_vencida": 1}


def test_checkpoint_replay_requires_batch_gates_and_reconciles_writes(tmp_path):
    html = tmp_path / "verified.html"
    html.write_text("<html>synthetic</html>", encoding="utf-8")
    checkpoint = tmp_path / "batch.jsonl"
    checkpoint.write_text(json.dumps({"phase": "final", "record": _record(html)}), encoding="utf-8")
    summary = tmp_path / "summary.json"
    _summary(summary)
    store = _FakeStore()

    result = replay_verified_checkpoint(checkpoint, summary, store, execute=True, now=NOW)

    assert result["status"] == "reconciled"
    assert result["writes"] == result["inserted"] == result["readback_confirmed"] == 1
    assert result["readback_missing"] == 0
    assert store.writes[0]["operational_collection_hold"] is True
    assert store.writes[0]["manual_review_required"] is True
    assert store.writes[0]["operational_batch_incomplete"] is True
    assert store.writes[0]["mongo_write_executed"] is True

    replay_again = replay_verified_checkpoint(checkpoint, summary, store, execute=True, now=NOW)
    assert replay_again["status"] == "reconciled"
    assert replay_again["already_replayed"] == 1
    assert replay_again["writes"] == 0


def test_checkpoint_replay_blocks_when_official_uf_summary_gate_fails(tmp_path):
    html = tmp_path / "verified.html"
    html.write_text("<html>synthetic</html>", encoding="utf-8")
    checkpoint = tmp_path / "batch.jsonl"
    checkpoint.write_text(json.dumps({"phase": "final", "record": _record(html)}), encoding="utf-8")
    summary = tmp_path / "summary.json"
    _summary(summary)
    payload = json.loads(summary.read_text(encoding="utf-8"))
    payload["uf_refresh_status"] = "STALE"
    summary.write_text(json.dumps(payload), encoding="utf-8")
    store = _FakeStore()

    result = replay_verified_checkpoint(checkpoint, summary, store, execute=True, now=NOW)

    assert result["status"] == "blocked_summary_gates"
    assert result["writes"] == 0
    assert store.writes == []


def test_uf_freshness_uses_current_chile_date_around_utc_midnight(tmp_path):
    html = tmp_path / "verified.html"
    html.write_text("<html>synthetic</html>", encoding="utf-8")
    checkpoint = tmp_path / "batch.jsonl"
    checkpoint.write_text(json.dumps({"phase": "final", "record": _record(html)}), encoding="utf-8")
    summary = tmp_path / "summary.json"
    _summary(summary)

    result = replay_verified_checkpoint(
        checkpoint, summary, _FakeStore(), execute=False,
        now=datetime(2026, 12, 3, 1, 0, tzinfo=timezone.utc),
    )

    assert result["authorization_gates_passed"] is True
    assert result["status"] == "preflight_only"


def test_mongo_error_diagnostic_redacts_listing_and_contact_values():
    class _MongoFailure(Exception):
        code = 8000
        code_name = "AtlasError"

    error = _MongoFailure(
        'failed at field "classification.state" for listing 123456789; '
        'contact foo@example.com and https://www.yapo.cl/123456789.html'
    )
    safe = _safe_error_summary(error)

    assert safe["category"] == "mongo_operation_failure"
    assert safe["code"] == 8000
    assert "classification.state" in safe["message_redacted"]
    assert "123456789" not in safe["message_redacted"]
    assert "foo@example.com" not in safe["message_redacted"]
    assert "https://www.yapo.cl" not in safe["message_redacted"]


def test_mongo_error_diagnostic_identifies_full_cluster_quota():
    class _MongoFailure(Exception):
        code = 8000

    safe = _safe_error_summary(_MongoFailure(
        "you are over your space quota; Writes are blocked on your cluster"
    ))

    assert safe["category"] == "space_quota_exceeded"
