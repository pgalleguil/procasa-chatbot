from argparse import Namespace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from email.message import Message

import pytest
from fastapi.testclient import TestClient

from chatbot.demand_sourcing_local import (DemandStore, YapoScraperAdapter, YapoSearchContract,
    evaluate_requirements, normalize_yapo_record)
from chatbot.local_property_search import filter_property, price_in_profile_range, property_source_group
from chatbot.local_property_search_web import (build_profile, catalog_facets, create_app,
    parse_natural_query)
from chatbot.local_property_verifier import LocalAnnouncementVerifier
from scripts.verify_local_property_archive_backup import verify_backup
from scripts.reconcile_local_commercial_references import reconcile as reconcile_commercial_references


def listing_record(**overrides):
    record = {
        "listing_id": "9876543", "url": "https://www.yapo.cl/9876543",
        "canonical_url": "https://www.yapo.cl/9876543?utm_source=fixture",
        "title": "Casa de prueba", "description": "Casa con patio y tres dormitorios",
        "comuna": "Maipú", "region": "Región Metropolitana", "operacion": "venta",
        "tipo_propiedad": "casa", "precio_raw": "$ 150.000.000", "precio_original_num": 150_000_000,
        "precio_moneda_original": "CLP", "dormitorios": 3, "banos": 2,
        "estacionamientos": 1, "image_urls": ["https://media.yapo.cl/9876543.jpg"],
        "processed_at": "2026-11-27T12:00:00+00:00", "html_validation_status": "OK",
        "html_validation_evidence": "detail identity confirmed", "scrape_stage": "parsed",
    }
    record.update(overrides)
    return record


def create_request(store, request_id="request-1", profile=None):
    store.create_request(request_id, "casa en venta", {"operation": "venta"}, 5)
    if profile:
        store.update_request_profile(request_id, profile)


def profile(**overrides):
    value = {"operation": "venta", "region": "", "comunas": ["Maipú"],
        "property_types": ["CASA"], "max_price_clp": 200_000_000,
        "minimum_attributes": {"bedrooms": 3}, "maximum_attributes": {},
        "required_features": [], "excluded_features": [], "preferred_features": [],
        "source_groups": ["procasa_sucre", "procasa_other", "procasa_unknown_office", "private_owner", "other_broker", "unclassified"],
        "source_order": ["procasa_sucre", "procasa_other", "procasa_unknown_office", "private_owner", "other_broker", "unclassified"]}
    value.update(overrides)
    return value


def test_01_interpreter_requires_explicit_operation_and_preserves_uf_currency():
    facets = {"communes": [{"name": "Maipú"}], "property_types": [{"name": "CASA"}], "sources": [], "uf_to_clp_reference": 999_999}
    parsed = parse_natural_query("casa en Maipú hasta 4.500 UF", facets)
    assert parsed["operation"] is None
    assert parsed["max_price_uf"] == 4500
    assert "max_price_clp" not in parsed
    with pytest.raises(ValueError, match="venta o arriendo"):
        build_profile("casa en Maipú", {}, facets)


def test_02_explicitly_reviewed_request_builds_hard_filters_and_soft_preferences():
    facets = {"communes": [{"name": "Las Condes"}], "property_types": [{"name": "CASA"}], "sources": [], "source_groups": []}
    parsed_query = "casa en arriendo en Las Condes, 3 dormitorios, patio e idealmente con piscina"
    parsed = parse_natural_query(parsed_query, facets)
    assert parsed["operation"] == "arriendo"
    assert parsed["minimum_attributes"]["bedrooms"] == 3
    assert "piscina" in parsed["preferred_features"]
    assert "piscina" not in parsed.get("required_features", [])


def test_explicit_parking_without_a_count_means_one_minimum_space():
    facets = {"communes": [{"name": "Las Condes"}], "property_types": [{"name": "CASA"}], "sources": [], "source_groups": []}
    parsed = parse_natural_query(
        "casa en arriendo en Las Condes, mínimo tres dormitorios, dos baños y estacionamiento, presupuesto máximo $1.200.000",
        facets,
    )
    assert parsed["minimum_attributes"] == {"bedrooms": 3, "bathrooms": 2, "parking": 1}


def test_procasa_without_office_is_not_mislabeled_as_an_unclassified_advertiser():
    assert property_source_group({"source_type": "PROCASA", "source_portal": "procasa"}) == "procasa_unknown_office"
    assert property_source_group({"source_type": "EXTERNAL", "source_portal": "yapo"}) == "unclassified"


def test_03_yapo_snapshot_normalizes_only_observed_public_fields():
    row, identity, evidence = normalize_yapo_record(listing_record())
    assert identity == "9876543"
    assert row["canonical_url"] == "https://www.yapo.cl/9876543"
    assert row["price_currency"] == "CLP" and row["price_valid"] is False
    assert row["operational_state"] == "PENDING_VERIFICATION" and row["published"] is None
    assert row["classification_state"] == "INCIERTO"
    assert row["photos"] == ["https://media.yapo.cl/9876543.jpg"]
    assert evidence["scraper_status"] == "OK"


def test_04_bad_identity_or_unvalidated_detail_is_rejected():
    with pytest.raises(ValueError, match="Identidad"):
        normalize_yapo_record(listing_record(canonical_url="https://www.yapo.cl/9876544"))
    with pytest.raises(ValueError, match="no validó"):
        normalize_yapo_record(listing_record(html_validation_status="BLOCKED"))


def test_05_ingestion_is_idempotent_and_keeps_external_ads_separate(tmp_path):
    store = DemandStore(tmp_path / "demand.sqlite")
    create_request(store)
    snapshot = {"schema_version": "yapo_local_snapshot_v1", "mode": "local_only", "source_portal": "yapo",
                "results": [listing_record()]}
    first = store.ingest_snapshot("request-1", "job-1", snapshot)
    second = store.ingest_snapshot("request-1", "job-1", snapshot)
    assert first["new"] == 1 and first["pending_verification"] == 1
    assert second["duplicates"] == 1
    assert store.external_rows(approved_only=True) == []
    assert len(store.pending_rows_for_job("job-1")) == 1


def test_06_modified_price_is_appended_to_price_history_and_url_aliases(tmp_path):
    store = DemandStore(tmp_path / "demand.sqlite")
    create_request(store)
    first = {"schema_version": "yapo_local_snapshot_v1", "mode": "local_only", "source_portal": "yapo", "results": [listing_record()]}
    store.ingest_snapshot("request-1", "job-1", first)
    modified = listing_record(canonical_url="https://www.yapo.cl/9876543?ref=updated", precio_original_num=160_000_000,
                              precio_raw="$ 160.000.000", processed_at="2026-11-27T13:00:00+00:00")
    store.ingest_snapshot("request-1", "job-2", {**first, "results": [modified]})
    with store.connect() as db:
        aliases = json.loads(db.execute("SELECT aliases_json FROM external_properties WHERE listing_key='external:yapo:9876543'").fetchone()[0])
        history = db.execute("SELECT amount FROM external_price_history WHERE listing_key='external:yapo:9876543'").fetchall()
    assert "https://www.yapo.cl/9876543" in aliases
    assert [row[0] for row in history] == [150_000_000, 160_000_000]


def test_07_known_over_budget_is_excluded_before_ranking():
    candidate = {"source_type": "PROCASA", "source_portal": "procasa", "operation": "VENTA",
        "commune": "Maipú", "property_type": "CASA", "price_clp": 201_000_000,
        "price_currency": "CLP", "published": True, "operational_state": "ACTIVE"}
    result, reasons = filter_property(profile(max_price_clp=200_000_000), candidate, datetime.now(timezone.utc))
    assert (result, reasons) == ("excluded", ["OVER_BUDGET"])


def test_08_uf_comparison_uses_same_currency_or_explicit_dated_rate():
    search = profile(max_price_clp=100_000_000_000, max_price_uf=4500)
    uf_row = {"price_currency": "UF", "price_uf": 4501}
    assert price_in_profile_range(uf_row, search) == (False, "OVER_BUDGET")
    clp_row = {"price_currency": "CLP", "price_clp": 100_000_000}
    assert price_in_profile_range(clp_row, search) == (None, "PRICE_CURRENCY_COMPARISON_UNKNOWN")
    clp_row.update(price_conversion_uf_clp=40_000, price_conversion_date="2026-11-27")
    assert price_in_profile_range(clp_row, search) == (True, None)


def test_09_removed_and_blocked_ads_remain_distinct_and_never_enter_operational_index(tmp_path):
    store = DemandStore(tmp_path / "demand.sqlite")
    create_request(store)
    snapshot = {"schema_version": "yapo_local_snapshot_v1", "mode": "local_only", "source_portal": "yapo", "results": [listing_record()]}
    store.ingest_snapshot("request-1", "job-1", snapshot)
    removed = store.record_verification("external:yapo:9876543", {"status": "REMOVED", "identity_verified": False})
    assert removed["publication_state"] == "REMOVED"
    assert store.external_rows() == []
    store.ingest_snapshot("request-1", "job-2", snapshot)
    blocked = store.record_verification("external:yapo:9876543", {"status": "BLOCKED", "identity_verified": False})
    assert blocked["publication_state"] == "BLOCKED"
    assert store.external_rows() == []


def test_10_current_http_identity_and_price_verification_promotes_listing(tmp_path):
    store = DemandStore(tmp_path / "demand.sqlite")
    create_request(store)
    snapshot = {"schema_version": "yapo_local_snapshot_v1", "mode": "local_only", "source_portal": "yapo", "results": [listing_record()]}
    store.ingest_snapshot("request-1", "job-1", snapshot)
    result = store.record_verification("external:yapo:9876543", {"status": "CURRENT", "identity_verified": True,
        "price_status": "PRICE_MATCH", "price_value": 150_000_000, "price_currency": "CLP",
        "checked_at": "2026-11-27T13:01:00+00:00", "final_url": "https://www.yapo.cl/9876543"})
    assert result["quality_state"] == "APPROVED"
    assert len(store.external_rows()) == 1
    assert store.external_rows()[0]["price_valid"] is True
    assert store.external_rows()[0]["last_availability_verified_at"] == "2026-11-27T13:01:00+00:00"


def test_11_uncertain_advertiser_is_retained_but_does_not_create_capture_opportunity(tmp_path):
    store = DemandStore(tmp_path / "demand.sqlite")
    create_request(store, profile=profile())
    snapshot = {"schema_version": "yapo_local_snapshot_v1", "mode": "local_only", "source_portal": "yapo", "results": [listing_record()]}
    store.ingest_snapshot("request-1", "job-1", snapshot)
    store.record_verification("external:yapo:9876543", {"status": "CURRENT", "identity_verified": True,
        "price_status": "PRICE_MATCH", "price_value": 150_000_000, "price_currency": "CLP"})
    assert store.stats()["opportunities"] == 0
    assert store.external_rows()[0]["classification_state"] == "INCIERTO"


def test_12_owner_opportunity_is_idempotent_and_records_prior_reference_state(tmp_path):
    store = DemandStore(tmp_path / "demand.sqlite")
    create_request(store, profile=profile())
    record = listing_record(classification_state="DUEÑO_PROBABLE", classification_evidence=["Perfil del aviso indica publicación de particular"])
    store.ingest_snapshot("request-1", "job-1", {"schema_version": "yapo_local_snapshot_v1", "mode": "local_only", "source_portal": "yapo", "results": [record]})
    store.record_verification("external:yapo:9876543", {"status": "CURRENT", "identity_verified": True,
        "price_status": "PRICE_MATCH", "price_value": 150_000_000, "price_currency": "CLP"}, prior_management_state="LOCAL_MANAGED_REFERENCE")
    store.match_active_requests("external:yapo:9876543", prior_management_state="LOCAL_MANAGED_REFERENCE")
    opportunities = store.opportunities()
    assert len(opportunities) == 1
    assert opportunities[0]["prior_management_state"] == "LOCAL_MANAGED_REFERENCE"


def test_13_recent_complete_broad_coverage_is_reused_but_partial_is_not(tmp_path):
    store = DemandStore(tmp_path / "demand.sqlite")
    create_request(store)
    segment = store.create_segment("request-1", {"region": "Metropolitana", "communes": [],
        "operation": "venta", "property_types": ["CASA"], "max_price_clp": 250_000_000}, {}, {})
    store.complete_segment(segment, state="COMPLETED", pages=2, found=8, new=8, updated=0, duplicates=0,
        removed=0, blocked=0, errors=0, complete=True)
    assert store.reusable_coverage(profile(max_price_clp=200_000_000)) is not None
    assert store.reusable_coverage(profile(max_price_clp=300_000_000)) is None
    partial = store.create_segment("request-1", {"region": "Metropolitana", "communes": [], "operation": "arriendo", "property_types": ["CASA"]}, {}, {})
    store.complete_segment(partial, state="PARTIAL", pages=1, found=0, new=0, updated=0, duplicates=0,
        removed=0, blocked=1, errors=0, complete=False)
    assert store.reusable_coverage(profile(operation="arriendo")) is None


def test_14_persistent_jobs_are_idempotent_and_interrupted_runs_recover(tmp_path):
    store = DemandStore(tmp_path / "demand.sqlite")
    create_request(store)
    contract = YapoSearchContract("request-1", "Metropolitana", ["Maipú"], "venta", ["CASA"], None,
        200_000_000, "CLP")
    job_id, created = store.enqueue_job("request-1", contract, idempotency_key="same-scope")
    duplicate_id, duplicate_created = store.enqueue_job("request-1", contract, idempotency_key="same-scope")
    assert created is True and duplicate_created is False and duplicate_id == job_id
    store.update_job(job_id, "RUNNING", "fixture running", checkpoint={"page": 1})
    assert store.recover_interrupted_jobs() == 1
    recovered = store.job(job_id)
    assert recovered["state"] == "PARTIAL" and recovered["checkpoint"]["page"] == 1


def test_15_adapter_only_uses_observed_yapo_routes_and_postfilters_the_rest(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    adapter = YapoScraperAdapter(repo / "scraper_yapo" / "scraping_yapo_proxys_yapo.py",
        certification_path=tmp_path / "not-certified.json")
    contract = YapoSearchContract("request-1", "Región Metropolitana", ["Maipú"], "arriendo", ["CASA"], None,
        1_500_000, "CLP")
    plan = adapter.plan(contract)
    assert plan["supported"] is True
    assert plan["direct_filters"]["operation"] is True
    assert plan["direct_filters"]["region"] is True
    assert plan["direct_filters"]["property_type"] is False
    assert plan["post_filters"]["communes"] is True and plan["post_filters"]["price"] is True
    unsupported = adapter.plan(YapoSearchContract("request-2", "Valparaíso", ["Viña del Mar"], "arriendo", ["CASA"], None, 1_500_000, "CLP"))
    assert unsupported["supported"] is False


def test_16_api_requires_review_and_never_searches_ambiguous_operation(tmp_path):
    class Engine:
        def __init__(self):
            self.args = Namespace(device="cpu")
            self.rows = {}
            self.catalog_report = {}
            self.embedder = object()
            self.reranker = object()
            self.model_component_loads = 2
            self.index_build_count = 1
        def reload(self, progress=None):
            self.rows = {"one": {"listing_key": "one", "source_type": "PROCASA", "source_portal": "procasa",
                "operation": "VENTA", "property_type": "CASA", "commune": "Maipú", "operational_state": "ACTIVE"}}
            if progress: progress("ready", 1, 1, 1)
            return 1, "fixture", False
        def search_many(self, profiles, limit):
            raise AssertionError("No se debe buscar antes de confirmar la operación")
    app = create_app(Engine(), tmp_path / "history.sqlite", testing=True)
    with TestClient(app) as client:
        for _ in range(100):
            status = client.get("/api/status").json()
            if status["ready"]: break
        draft = client.post("/api/demand/interpret", json={"query": "casa en Maipú", "limit": 5})
        assert draft.status_code == 201 and draft.json()["review"]["operation_required"] is True
        denied = client.post(f"/api/demand/{draft.json()['request_id']}/search", json={"filters": {}, "limit": 5})
        assert denied.status_code == 422
        assert len(client.get("/api/demand/requests").json()) == 1


def test_17_backup_is_integrity_checked_and_restorable(tmp_path):
    source, backup = tmp_path / "archive.sqlite", tmp_path / "archive.backup.sqlite"
    with __import__("sqlite3").connect(source) as db:
        db.execute("CREATE TABLE sample(id INTEGER PRIMARY KEY, payload TEXT)")
        db.executemany("INSERT INTO sample(payload) VALUES(?)", [("a",), ("b",)])
    result = verify_backup(source, backup)
    assert result["source_integrity"] == result["backup_integrity"] == result["restored_integrity"] == "ok"
    assert result["table_counts_match"] is True


def test_18_confirmed_request_search_history_and_selected_export_use_local_api(tmp_path):
    class Engine:
        def __init__(self):
            self.args = Namespace(device="cpu", minimum_alternatives=5)
            self.embedder = object()
            self.reranker = object()
            self.model_component_loads = 2
            self.index_build_count = 1
            self.rows = {}
            self.catalog_report = {}
        def reload(self, progress=None):
            self.rows = {"sucre-1": {"listing_key": "sucre-1", "property_code": "P-1",
                "source_type": "PROCASA", "source_portal": "procasa", "procasa_office": "PROCASA SUCRE",
                "operation": "ARRIENDO", "property_type": "CASA", "commune": "Las Condes",
                "region": "Región Metropolitana", "title": "Casa familiar con patio", "canonical_url": "https://procasa.cl/p-1",
                "price_clp": 1_100_000, "price_currency": "CLP", "price_valid": True,
                "internal_available": True, "internal_availability_state": "AVAILABLE_PER_PROP360",
                "source_update_fresh": True, "source_updated_at": "2026-11-27T12:00:00+00:00",
                "published": True, "operational_state": "ACTIVE", "attributes": {"bedrooms": 3, "bathrooms": 2, "parking": 1},
                "features": {"patio": True}}}
            return 1, "fixture", False
        def search_many(self, profiles, limit):
            card = {"listing_key": "sucre-1", "url": "https://procasa.cl/p-1", "title": "Casa familiar con patio", "score": 1.0,
                "operation": "ARRIENDO", "property_type": "CASA", "commune": "Las Condes",
                "source_type": "PROCASA", "source_portal": "procasa", "source_group": "procasa_sucre",
                "price_clp": 1_100_000, "price_currency": "CLP", "attributes": {"bedrooms": 3, "bathrooms": 2, "parking": 1},
                "features": {"patio": True}, "review_reasons": [], "grupo": "compatible"}
            return [{"results": [card], "compatible": [card], "review": [], "compatible_count": 1,
                "review_count": 0, "excluded": {}, "mode": "hybrid", "reranked": True,
                "elapsed_ms": 1, "catalog_sha256": "fixture", "as_of": "2026-11-27"}]

    app = create_app(Engine(), tmp_path / "history.sqlite", testing=True)
    app.state.runtime.verifier.cached_status = lambda row: {"status": "BLOCKED", "identity_verified": False,
        "price_status": "PRICE_PENDING", "checked_at": "2026-11-27T14:00:00+00:00",
        "source_portal": "procasa", "detail": "fixture public page blocked"}
    with TestClient(app) as client:
        status = client.get("/api/status").json()
        assert status["ready"] is True and status["models_loaded"] is True
        draft = client.post("/api/demand/interpret", json={"query":
            "Busco casa en arriendo en Las Condes, mínimo tres dormitorios, patio, presupuesto máximo $1.200.000", "limit": 5})
        assert draft.status_code == 201
        assert draft.json()["searched"] is False
        parsed = draft.json()["parsed"]
        assert parsed["operation"] == "arriendo" and parsed["minimum_attributes"]["bedrooms"] == 3
        assert "patio" in parsed["required_features"]
        confirm = client.post(f"/api/demand/{draft.json()['request_id']}/search", json={"filters": {}, "limit": 5})
        assert confirm.status_code == 202
        job_id = confirm.json()["job_id"]
        import time
        for _ in range(500):
            job = client.get(f"/api/jobs/{job_id}").json()
            if job["status"] in {"done", "error"}: break
            time.sleep(.01)
        assert job["status"] == "done", job
        result = job["result"]
        assert result["compatible_count"] == 1
        assert result["results"][0]["source_group"] == "procasa_sucre"
        assert result["results"][0]["public_listing_status"] == "BLOCKED"
        assert result["results"][0]["commercially_verified"] is True
        history = client.get("/api/demand/requests").json()
        assert len(history) == 1 and history[0]["result_summary"]["compatible_count"] == 1
        export = client.post("/api/export", json={"search_id": result["search_id"], "listing_keys": ["sucre-1"]})
        assert export.status_code == 200 and "Casa familiar con patio" in export.text
        blocked_yapo = client.post(f"/api/demand/{draft.json()['request_id']}/force-yapo")
        assert blocked_yapo.status_code == 409
        assert "certificar el scraper" in blocked_yapo.json()["detail"]
        assert client.get("/api/demand/stats").json()["jobs"] == {}
        assert client.get("/api/status").json()["model_component_loads"] == 2


def test_19_expired_listing_is_distinct_cached_and_not_available(tmp_path, monkeypatch):
    class Response:
        status = 200
        headers = Message()
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def geturl(self): return "https://www.yapo.cl/9876543"
        def read(self, size): return b"<html><title>Aviso expirado</title></html>"
    class Opener:
        def open(self, request, timeout): return Response()
    import chatbot.local_property_verifier as verifier_module
    monkeypatch.setattr(verifier_module, "build_opener", lambda *args: Opener())
    verifier = LocalAnnouncementVerifier(tmp_path / "verification.sqlite")
    monkeypatch.setattr(verifier, "_policy_allows", lambda *args: (True, "ROBOTS_ALLOWED", 1.0))
    monkeypatch.setattr(verifier, "_sleep_for_host", lambda *args: None)
    row = {"listing_key": "external:yapo:9876543", "source_portal": "yapo",
        "canonical_url": "https://www.yapo.cl/9876543"}
    first = verifier.verify(row)
    cached = verifier.verify(row)
    assert first["status"] == "EXPIRED" and first["detail"] == "EXPIRATION_MARKER"
    assert cached["status"] == "EXPIRED"
    assert verifier.stats({row["listing_key"]: row})["yapo"]["expired"] == 1


def test_procasa_backoffice_url_stays_pending_without_a_network_request(tmp_path, monkeypatch):
    import chatbot.local_property_verifier as verifier_module
    monkeypatch.setattr(verifier_module, "build_opener", lambda *args: (_ for _ in ()).throw(AssertionError("No debe abrir URLs internas")))
    verifier = LocalAnnouncementVerifier(tmp_path / "verification.sqlite")
    result = verifier.verify({"listing_key": "procasa:internal-1", "source_portal": "procasa",
        "canonical_url": "https://procasa.cl/backoffice/property/123"})
    assert result["status"] == "PENDING"
    assert result["detail"] == "INTERNAL_SOURCE_URL_NOT_PUBLIC"
    assert result["http_status"] is None


def test_unmatched_managed_references_are_accounted_without_fabricating_a_property(tmp_path):
    archive = tmp_path / "archive.sqlite"
    with __import__("sqlite3").connect(archive) as db:
        db.executescript("""
            CREATE TABLE commercial_references(mongo_document_id TEXT, source_portal TEXT, portal_listing_id TEXT, canonical_url TEXT);
            CREATE TABLE property_current(listing_key TEXT, source_portal TEXT, payload_sha256 TEXT);
            CREATE TABLE property_payloads(payload_sha256 TEXT, payload_json TEXT);
            CREATE TABLE property_versions(listing_key TEXT, source_portal TEXT, payload_sha256 TEXT);
            CREATE TABLE scrape_review_queue(source_portal TEXT, canonical_url TEXT, public_record_json TEXT);
            INSERT INTO commercial_references VALUES('mongo-1','yapo','111','https://www.yapo.cl/111');
            INSERT INTO property_payloads VALUES('sha-3','{"listing_id":"333","canonical_url":"https://www.yapo.cl/333"}');
            INSERT INTO property_current VALUES('external:yapo:333','yapo','sha-3');
        """)
    manifest = tmp_path / "managed.json"
    manifest.write_text(json.dumps({"rows": [
        {"_id": "mongo-1", "source_portal": "yapo", "listing_id": "111"},
        {"_id": "mongo-2", "source_portal": "toctoc", "listing_id": "222",
         "canonical_url": "https://www.toctoc.com/222", "has_notes": True},
        {"_id": "mongo-3", "source_portal": "yapo", "listing_id": "333",
         "canonical_url": "https://www.yapo.cl/333", "has_activities": True},
    ]}), encoding="utf-8")
    result = reconcile_commercial_references(archive, manifest)
    assert result["audit_references"] == result["total_accounted"] == 3
    assert result["mapped_to_local_property"] == 1
    assert result["unmatched_or_manual_review"] == {
        "UNMATCHED_LOCAL_PROPERTY": 1, "LOCAL_MATCH_REQUIRES_MANUAL_REVIEW": 1}
    with __import__("sqlite3").connect(archive) as db:
        rows = db.execute("SELECT mongo_document_id,reconciliation_state,audit_flags_json FROM unmatched_commercial_references ORDER BY mongo_document_id").fetchall()
    assert len(rows) == 2
    assert '"has_notes": true' in rows[0][2]


def test_20_historical_archive_is_explicit_read_only_and_never_current(tmp_path):
    archive = tmp_path / "archive.sqlite"
    with __import__("sqlite3").connect(archive) as db:
        db.executescript("""
            CREATE TABLE property_current(listing_key TEXT,source_portal TEXT,operation TEXT,catalog_partition TEXT,payload_sha256 TEXT);
            CREATE TABLE property_payloads(payload_sha256 TEXT,payload_json TEXT);
            CREATE TABLE commercial_references(listing_key TEXT);
        """)
        payload = {"property_code": "1234567", "property_type": "CASA", "commune": "Maipú",
            "title": "Casa histórica con patio", "description": "Casa publicada anteriormente",
            "canonical_url": "https://www.yapo.cl/1234567", "price_clp": 140_000_000,
            "price_currency": "CLP", "price_valid": True, "attributes": {"bedrooms": 3},
            "features": {"patio": True}, "seller_name": "No debe aparecer", "phone": "+56912345678"}
        db.execute("INSERT INTO property_current VALUES(?,?,?,?,?)",
            ("external:yapo:1234567", "yapo", "VENTA", "historical", "sha-yapo"))
        db.execute("INSERT INTO property_payloads VALUES(?,?)", ("sha-yapo", json.dumps(payload)))
        db.execute("INSERT INTO commercial_references VALUES(?)", ("external:yapo:1234567",))
        db.execute("INSERT INTO property_current VALUES(?,?,?,?,?)",
            ("external:toctoc:99999999", "toctoc", "VENTA", "historical", "sha-toctoc"))
        db.execute("INSERT INTO property_payloads VALUES(?,?)", ("sha-toctoc", json.dumps(payload)))

    class Engine:
        def __init__(self):
            self.args = Namespace(device="cpu", archive_path=archive)
            self.rows = {}
            self.embedder = self.reranker = None
        def reload(self, progress=None): return 0, "fixture", False

    app = create_app(Engine(), tmp_path / "history.sqlite", testing=True)
    runtime = app.state.runtime
    runtime.demand.create_request("archive-request", "casa en venta en Maipú", {"operation": "venta"})
    runtime.demand.update_request_profile("archive-request", profile(), result_limit=5)
    with TestClient(app) as client:
        response = client.post("/api/demand/archive-request/archive-search")
    assert response.status_code == 200
    result = response.json()
    assert result["archive_only"] is True and result["compatible_count"] == 0
    assert len(result["results"]) == 1
    card = result["results"][0]
    assert card["source_portal"] == "yapo" and card["ad_status"] == "HISTORICAL"
    assert card["commercially_verified"] is False
    assert card["prior_management_reference"] is True
    assert "referencia comercial local" in " ".join(card["motivos"]).casefold()
    assert "No debe aparecer" not in json.dumps(card)


def test_21_operational_engine_uses_sqlite_and_reuses_loaded_cache(tmp_path, monkeypatch):
    import numpy as np
    import scripts.local_property_search_app as engine_module
    from chatbot.local_property_search import LocalPropertyIndex
    from chatbot.local_embedding_cache import EmbeddingCache
    catalog = tmp_path / "catalog_operativo.db"
    from chatbot.local_procasa_catalog import sync_documents
    doc = {"codigo": "1", "oficina_id": 7, "disponible_prop360": True,
        "ultima_version_at": datetime.now(timezone.utc).isoformat(),
        "estado": {"estado_prop360": "Activa", "disponible_prop360": True},
        "tipo_operacion": {"venta": True,
            "precio_venta": {"moneda_publicada": "CLP", "precio_clp": 150_000_000}},
        "ubicacion": {"region": "Región Metropolitana", "comuna": "Maipú"},
        "metadata": {"tipo_propiedad": "CASA"},
        "caracteristicas": {"dormitorios": 3}, "observaciones": {"titulo": "Casa cartera"}}
    sync_documents(catalog, [doc], expected_count=1)

    demand = DemandStore(tmp_path / "demand.sqlite")
    create_request(demand)
    snapshot = {"schema_version": "yapo_local_snapshot_v1", "mode": "local_only", "source_portal": "yapo",
        "results": [listing_record()]}
    demand.ingest_snapshot("request-1", "job-1", snapshot)
    demand.record_verification("external:yapo:9876543", {"status": "CURRENT", "identity_verified": True,
        "price_status": "PRICE_MATCH", "price_value": 150_000_000, "price_currency": "CLP"})

    class FakeEmbeddings:
        calls = 0
        def __init__(self, *args, **kwargs): pass
        def encode(self, texts):
            self.calls += len(texts)
            return np.tile(np.array([[1.0, 0.0, 0.0]], dtype=np.float32), (len(texts), 1))
    class FakeReranker:
        def __init__(self, *args, **kwargs): pass
        def score(self, query, documents): return [0.0] * len(documents)
    monkeypatch.setattr(engine_module, "LocalEmbeddings", FakeEmbeddings)
    monkeypatch.setattr(engine_module, "LocalReranker", FakeReranker)
    args = Namespace(catalog=catalog, demand_path=tmp_path / "demand.sqlite", operational_search=True,
        cache=tmp_path / "embeddings.sqlite", model="BAAI/bge-m3", revision="a" * 40,
        reranker="BAAI/bge-reranker-v2-m3", reranker_revision="b" * 40,
        device="cpu", allow_model_download=False, batch_size=2, reranker_batch_size=2, rerank_pool=10)
    engine = engine_module.DesktopEngine(args)
    first = engine.reload()
    assert set(engine.rows) == {"procasa:1:venta", "external:yapo:9876543"}
    assert engine.model_component_loads == 2 and engine.index_build_count == 1
    encoder = engine.embedder
    encoded = encoder.calls
    second = engine.reload()
    assert second[2] is True and engine.embedder is encoder
    assert engine.model_component_loads == 2 and engine.index_build_count == 1 and encoder.calls == encoded
