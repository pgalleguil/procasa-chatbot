from types import SimpleNamespace

import pytest

from scrapers.scraper_yapo import run_operational_search as operational
from scrapers.scraper_yapo.publication_date import normalize_publication_date
from scrapers.scraper_yapo.search_config import SearchConfig


def test_portal_block_reason_reports_only_status_code():
    from scrapers.scraper_yapo.pilot import _portal_block_reason

    assert _portal_block_reason("YAPO_BLOCKED: HTTP 403 listing 12345678") == "HTTP_403"
    assert _portal_block_reason("YAPO_BLOCKED HTTP_STATUS=429") == "HTTP_429"
    assert _portal_block_reason("YAPO_BLOCKED: transport refused") == "YAPO_BLOCKED_STATUS_UNKNOWN"


def test_listing_identity_uses_terminal_numeric_segment_when_profile_id_is_in_url():
    from scrapers.scraper_yapo.downloader import _listing_id_from_url
    from scrapers.scraper_yapo.mongo_store import MongoStore
    from scrapers.scraper_yapo.pilot import _listing_id

    url = "https://www.yapo.cl/bienes-raices-venta-de-propiedades-apartamentos/173327/32634146"
    assert _listing_id(url) == "32634146"
    assert _listing_id_from_url(url) == "32634146"
    assert MongoStore._listing_id_from_url(url) == "32634146"


def test_publication_dates_validate_and_never_invent():
    result = normalize_publication_date([{"raw": "30/11/2024", "source": "listing_attribute"}])
    assert result["fecha_publicacion"] == "2024-11-30"
    assert result["fecha_publicacion_status"] == "EXACTA"
    for value in ("31/02/2024", "hace 3 días"):
        assert not normalize_publication_date([{"raw": value, "source": "listing_attribute"}])["fecha_publicacion"]
    assert normalize_publication_date([])["fecha_publicacion_status"] == "NO_DISPONIBLE"
    assert normalize_publication_date([
        {"raw": "2024-11-30T12:00:00Z", "source": "metadata"},
        {"raw": "29/11/2024", "source": "label"},
    ])["fecha_publicacion_status"] == "CONFLICTO"
    from scrapers.scraper_yapo.publication_date import normalize_update_date, update_candidates
    from bs4 import BeautifulSoup
    soup = BeautifulSoup('<dl><dt>Publicado</dt><dd>28/11/2024</dd><dt>Actualizado</dt><dd>30/11/2024</dd></dl>', 'html.parser')
    assert normalize_publication_date([
        {"raw": value, "source": source} for value, source in (
            ("28/11/2024", "published"),
        )
    ])["fecha_publicacion"] == "2024-11-28"
    updates = normalize_update_date(update_candidates(soup, {"dateModified": "2024-11-30"}))
    assert updates["fecha_actualizacion"] == "2024-11-30"
    assert updates["fecha_actualizacion_status"] == "EXACTA"


def _search(tmp_path, **kwargs):
    return SearchConfig(region="Región Metropolitana", communes=("Maipú",),
                        operation="venta", property_type="casa",
                        price_min=3000, price_max=6000, price_currency="UF",
                        live=True, output_dir=str(tmp_path), batch_id="test_full", **kwargs)


class _FakeMongoLifecycle:
    """Mongo lifecycle test double for the persistent outbox."""
    def collection(self):
        return SimpleNamespace(database=SimpleNamespace(command=lambda name: {"ok": 1}))

    def register_pending_discovery(self, record):
        return {"inserted": True, "matched_count": 0, "modified_count": 0}

    def update_processing_checkpoint(self, record, *, phase):
        return {"matched_count": 1, "modified_count": 1}

    def mark_processing_pending(self, record, *, batch_id, error_code=""):
        return {"matched_count": 1, "modified_count": 1}

    def mark_persisted(self, record, *, batch_id):
        return {"matched_count": 1, "modified_count": 1, "acknowledged": True}

    def mark_batch_complete(self, listing_ids, *, batch_id):
        return {"matched_count": len(listing_ids), "modified_count": len(listing_ids),
                "acknowledged": True}


def test_run_search_passes_discovery_progress_callback_once(monkeypatch, tmp_path):
    from scrapers.scraper_yapo import pilot, proxy_manager
    from scrapers.scraper_yapo.config import AppConfig

    config = AppConfig()
    config.data_dir = tmp_path / "data"
    config.html_dumps_dir = tmp_path / "html"
    config.llm_cache_dir = tmp_path / "llm"
    config.reports_dir = tmp_path / "reports"
    config.uf_auto_refresh_on_live = False
    monkeypatch.setattr(proxy_manager.ProxyManager, "from_config", lambda _config: SimpleNamespace(
        provider="flashproxy", has_proxies=lambda: True))
    events = []
    discovery_callbacks = []

    def fake_discovery(_urls, **kwargs):
        callback = kwargs["progress_callback"]
        discovery_callbacks.append(callback)
        assert kwargs.get("force_refresh") is not True
        kwargs["report"].update({
            "pages": [{"page_number": 1, "status": "empty", "listing_count": 0,
                       "filter_validation": {"verified": True}}],
            "pagination_complete": True,
            "pagination_cause": "end_of_results",
            "proxy_requests": 0,
            "request_attempts": 0,
            "successful_downloads": 0,
            "cache_responses": 0,
        })
        callback({"phase": "discovery", "pages_visited": 1})
        return []

    monkeypatch.setattr(pilot, "discover_listing_urls", fake_discovery)
    result = pilot.run_search(_search(tmp_path), config, progress_callback=events.append,
                              fresh_detail_only=True)

    assert discovery_callbacks == [events.append]
    assert events[0] == {"phase": "discovery", "pages_visited": 1}
    assert any(event.get("phase") == "discovery_complete" for event in events)
    assert result["pagination_complete"] is True
    assert result["ads_discovered_unique"] == 0


def test_run_search_reuses_saved_discovery_without_calling_portal(monkeypatch, tmp_path):
    from scrapers.scraper_yapo import pilot, proxy_manager
    from scrapers.scraper_yapo.config import AppConfig
    from scrapers.scraper_yapo.local_recovery import scope_key

    config = AppConfig()
    config.data_dir = tmp_path / "data"
    config.html_dumps_dir = tmp_path / "html"
    config.llm_cache_dir = tmp_path / "llm"
    config.reports_dir = tmp_path / "reports"
    config.uf_auto_refresh_on_live = False
    monkeypatch.setattr(proxy_manager.ProxyManager, "from_config", lambda _config: SimpleNamespace(
        provider="flashproxy", has_proxies=lambda: True))
    monkeypatch.setattr(
        pilot, "discover_listing_urls",
        lambda *_args, **_kwargs: pytest.fail("discovery must be skipped during checkpoint recovery"),
    )
    search = _search(tmp_path)
    rows = [{
        "listing_id": "12345678", "url": "https://www.yapo.cl/ad/12345678",
        "page_number": 1, "discovery_comuna": "Maipú",
    }]
    snapshot = {
        "scope": scope_key(search), "pagination_complete": True,
        "page_log": [{"page_number": 1, "status": "complete", "listing_count": 1,
                       "filter_validation": {"verified": True}}],
        "records": rows,
    }

    result = pilot.run_search(search, config, discovery_snapshot=snapshot)

    assert result["discovery_reused_from_checkpoint"] is True
    assert result["pages_visited"] == 0
    assert result["pages_restored_from_checkpoint"] == 1
    assert result["pages_complete"] == 1
    assert result["ads_discovered_unique"] == 1
    assert result["proxy_requests"] == result["request_attempts"] == 0


def test_cf_mitigated_response_sidecar_is_allowlisted(tmp_path):
    import json
    from datetime import timedelta
    from scrapers.scraper_yapo.downloader import (
        _response_diagnostics, _response_is_challenge, _write_response_diagnostic,
    )

    response = SimpleNamespace(
        status_code=200,
        headers={
            "CF-Ray": "cf-ray-test", "cf-mitigated": "challenge",
            "Server": "cloudflare", "Retry-After": "60",
            "Content-Type": "text/html", "Set-Cookie": "private-cookie",
            "Authorization": "private-token",
        },
        elapsed=timedelta(milliseconds=240),
    )
    assert _response_is_challenge(response)
    diagnostic = _write_response_diagnostic(
        tmp_path / "listing.html", 200, "Just a moment...", response=response,
    )
    data = json.loads(diagnostic.with_suffix(".json").read_text(encoding="utf-8"))
    assert data["status_code"] == 200
    assert data["elapsed_seconds"] == 0.24
    assert data["response_headers"]["cf-mitigated"] == "challenge"
    serialized = json.dumps(_response_diagnostics(response))
    assert "private-cookie" not in serialized and "private-token" not in serialized


def test_live_availability_check_stops_on_cf_mitigated_http_200(monkeypatch):
    from scrapers.scraper_yapo import downloader
    from scrapers.scraper_yapo.config import AppConfig
    from scrapers.scraper_yapo.proxy_manager import ProxyManager
    from scrapers.scraper_yapo.request_control import ProxyRequestController

    response = SimpleNamespace(
        status_code=200,
        text="<!doctype html><html><body>Just a moment...</body></html>",
        content=b"<!doctype html><html><body>Just a moment...</body></html>",
        headers={"cf-mitigated": "challenge", "content-type": "text/html"},
        url="https://www.yapo.cl/ad/12345678",
    )

    class Session:
        trust_env = True
        closed = False

        def get(self, *_args, **_kwargs):
            return response

        def close(self):
            self.closed = True

    created = []

    def make_session():
        session = Session()
        created.append(session)
        return session

    monkeypatch.setattr(downloader.requests, "Session", make_session)
    controller = ProxyRequestController(min_interval_seconds=0)
    result = downloader.check_yapo_availability_live(
        response.url, AppConfig(), ProxyManager(["proxy.test:9000"], provider="flashproxy"), controller,
    )

    assert result["availability_http_status"] == 200
    assert result["availability_check_blocked"] is True
    assert result["availability_http_diagnostics"]["response_headers"]["cf-mitigated"] == "challenge"
    assert controller.stopped is True
    assert controller.stop_reason == "CF_MITIGATED_CHALLENGE"
    assert created[0].closed is False  # shared per-worker session remains reusable
    controller.close_http_sessions()
    assert created[0].closed is True


def test_operational_refuses_caps_and_wrong_collection(tmp_path):
    config = SimpleNamespace(mongo_uri="configured", mongo_db="yapo", mongo_collection="propiedades_captacion")
    with pytest.raises(ValueError):
        operational.run_operational_search(_search(tmp_path, max_pages=1), config)
    with pytest.raises(RuntimeError, match="Destino incorrecto"):
        operational.run_operational_search(_search(tmp_path), config)


def test_operational_forces_remote_profile_lookup_off_and_passes_worker_limit(monkeypatch, tmp_path):
    from scrapers.scraper_yapo import proxy_manager

    config = SimpleNamespace(
        mongo_uri="configured", mongo_db="URLS", mongo_collection="propiedades_captacion",
        yapo_profile_lookup_enabled=True, yapo_profile_max_profiles=12,
    )
    monkeypatch.setattr(proxy_manager.ProxyManager, "from_config", lambda _config: SimpleNamespace(
        provider="flashproxy", has_proxies=lambda: True))
    observed = {}

    class Store:
        def __init__(self, _config):
            pass

    monkeypatch.setattr(operational, "MongoStore", Store)

    def fake_run_search(search, passed_config, **kwargs):
        observed.update(kwargs)
        assert passed_config.yapo_profile_lookup_enabled is False
        assert passed_config.yapo_profile_max_profiles == 0
        return {
            "pagination_complete": True, "listing_selection_complete": True,
            "search_filters_verified": True, "mongo_dedup_verified": True,
            "detail_processing_complete": True, "ads_discovered_unique": 0,
            "records_selected_for_processing": 0, "errors_or_blocks": [],
        }

    monkeypatch.setattr(operational, "run_search", fake_run_search)
    operational.run_operational_search(_search(tmp_path), config, dry_run=True, workers=1)
    assert observed["download_workers"] == 1
    assert observed["request_controller"].max_in_flight == 1
    assert config.yapo_proxy_max_in_flight == 1
    assert config.yapo_local_parse_workers == 4
    assert config.yapo_profile_lookup_enabled is False
    assert config.yapo_profile_max_profiles == 0


def test_operational_refuses_download_worker_increase_before_initializing_services(tmp_path):
    config = SimpleNamespace()
    with pytest.raises(ValueError, match="un trabajador de descarga"):
        operational.run_operational_search(_search(tmp_path), config, workers=4)


def test_live_search_engine_rejects_download_worker_increase(tmp_path):
    from scrapers.scraper_yapo import pilot
    from scrapers.scraper_yapo.config import AppConfig

    with pytest.raises(ValueError, match="búsqueda live está fijada"):
        pilot.run_search(_search(tmp_path), AppConfig(), download_workers=2)


@pytest.mark.parametrize("dry_run", [False, True])
def test_operational_persists_final_records_including_brokers(monkeypatch, tmp_path, dry_run):
    from scrapers.scraper_yapo import proxy_manager
    config = SimpleNamespace(mongo_uri="configured", mongo_db="URLS", mongo_collection="propiedades_captacion")
    monkeypatch.setattr(proxy_manager.ProxyManager, "from_config", lambda config: SimpleNamespace(
        provider="flashproxy", has_proxies=lambda: True))
    writes = []
    validated = []
    search_finished = []
    class Store(_FakeMongoLifecycle):
        def __init__(self, config):
            pass
        def upsert_listing(self, payload):
            writes.append(payload)
            return {"upserted_id": "new", "matched_count": 0, "modified_count": 0}
        def _sanitize_payload(self, payload):
            validated.append(payload)
            return payload
        def _yapo_identity_query(self, payload):
            return {}
        def verify_operational_readback(self, rows):
            return {"status": "confirmed", "requested": len(rows), "confirmed": len(rows), "mismatches": [], "manual_preserved": []}
        def existing_listing_ids(self, ids):
            written_ids = {str(row["listing_id"]) for row in writes}
            return written_ids & {str(value) for value in ids}
    monkeypatch.setattr(operational, "MongoStore", Store)
    def fake_search(search, config, **kwargs):
        assert search.max_pages is None and search.max_listings is None
        assert kwargs["include_existing"] and kwargs["fresh_detail_only"]
        for state in ("CORREDOR_SEGURO", "INCIERTO", "DUEÑO_PROBABLE"):
            listing_id = {"CORREDOR_SEGURO": "10000001", "INCIERTO": "10000002", "DUEÑO_PROBABLE": "10000003"}[state]
            row = {"listing_id": listing_id, "url": f"https://www.yapo.cl/casas/{listing_id}",
                   "html_validation_status": "OK",
                   "availability_status": "ACTIVO", "availability_checked_at": "2026-12-03T12:00:00Z",
                   "classification": {"state": state}, "filter_status": "PASA"}
            kwargs["record_callback"](row, "preliminary")
            kwargs["record_callback"](row, "final")
        search_finished.append(True)
        return {"pagination_complete": True, "listing_selection_complete": True,
                "search_filters_verified": True, "mongo_dedup_verified": True,
                "detail_processing_complete": True, "records_selected_for_processing": 3,
                "ads_discovered_unique": 3, "qa_verdict": "PASSED_QA",
                "publisher_history_metrics": {"status": "read_only", "profiles": 3},
                "uf_conversion_fresh": True, "uf_refresh_status": "SII_OFFICIAL"}
    monkeypatch.setattr(operational, "run_search", fake_search)
    result = operational.run_operational_search(_search(tmp_path), config, dry_run=dry_run)
    assert result["operational_complete"]
    assert result["mongo_writes"] == (0 if dry_run else 3)
    assert len(writes) == (0 if dry_run else 3)
    assert len(validated) == 3
    assert all(row["manual_review_required"] for row in writes + validated)
    assert result["write_reconciliation"]["status"] == ("not_applicable_dry_run" if dry_run else "confirmed")
    assert result["write_reconciliation"]["confirmed"] == (0 if dry_run else 3)


def test_operational_incomplete_search_never_writes(monkeypatch, tmp_path):
    from scrapers.scraper_yapo import proxy_manager
    config = SimpleNamespace(mongo_uri="configured", mongo_db="URLS", mongo_collection="propiedades_captacion")
    monkeypatch.setattr(proxy_manager.ProxyManager, "from_config", lambda config: SimpleNamespace(
        provider="flashproxy", has_proxies=lambda: True))
    writes = []
    class Store(_FakeMongoLifecycle):
        def __init__(self, config):
            pass
        def upsert_listing(self, payload):
            writes.append(payload)
            return {"upserted_id": "new", "matched_count": 0, "modified_count": 0}
        def _sanitize_payload(self, payload):
            return payload
        def _yapo_identity_query(self, payload):
            return {}
        def verify_operational_readback(self, rows):
            return {"status": "confirmed", "requested": len(rows), "confirmed": len(rows), "mismatches": [], "manual_preserved": []}
        def existing_listing_ids(self, ids):
            written_ids = {str(row["listing_id"]) for row in writes}
            return written_ids & {str(value) for value in ids}
    monkeypatch.setattr(operational, "MongoStore", Store)
    def incomplete_search(search, config, **kwargs):
        row = {"listing_id": "12345678", "url": "https://www.yapo.cl/casas/12345678",
               "html_validation_status": "OK", "classification": {"state": "CORREDOR_SEGURO"},
               "filter_status": "PASA"}
        kwargs["record_callback"](row, "final")
        return {"pagination_complete": False, "listing_selection_complete": True,
                "search_filters_verified": True, "mongo_dedup_verified": True,
                "detail_processing_complete": True, "records_selected_for_processing": 1,
                "ads_discovered_unique": 1, "stopped_on_portal_block": True,
                "publisher_history_metrics": {"status": "read_only", "profiles": 1}}
    monkeypatch.setattr(operational, "run_search", incomplete_search)
    result = operational.run_operational_search(_search(tmp_path), config, dry_run=False)
    assert writes == []
    assert result["mongo_writes"] == 1  # pending processing state was acknowledged
    assert result["operational_complete"] is False
    assert result["persistence_gate"]["reason"] == "incomplete_or_unverified_batch_no_writes"


def test_operational_only_persists_filter_matches(monkeypatch, tmp_path):
    from scrapers.scraper_yapo import proxy_manager
    config = SimpleNamespace(mongo_uri="configured", mongo_db="URLS", mongo_collection="propiedades_captacion")
    monkeypatch.setattr(proxy_manager.ProxyManager, "from_config", lambda config: SimpleNamespace(
        provider="flashproxy", has_proxies=lambda: True))
    writes = []
    class Store(_FakeMongoLifecycle):
        def __init__(self, config):
            pass
        def upsert_listing(self, payload):
            writes.append(payload)
            return {"upserted_id": "new", "matched_count": 0, "modified_count": 0}
        def _sanitize_payload(self, payload):
            return payload
        def _yapo_identity_query(self, payload):
            return {}
        def verify_operational_readback(self, rows):
            return {"status": "confirmed", "requested": len(rows), "confirmed": len(rows), "mismatches": [], "manual_preserved": []}
        def existing_listing_ids(self, ids):
            written_ids = {str(row["listing_id"]) for row in writes}
            return written_ids & {str(value) for value in ids}
    monkeypatch.setattr(operational, "MongoStore", Store)
    def complete_search(search, config, **kwargs):
        for listing_id, filter_status in (("12345678", "PASA"), ("22345678", "FUERA_DE_FILTRO")):
            kwargs["record_callback"]({
                "listing_id": listing_id, "url": f"https://www.yapo.cl/casas/{listing_id}",
                "html_validation_status": "OK", "classification": {"state": "CORREDOR_SEGURO"},
                "availability_status": "ACTIVO", "availability_checked_at": "2026-12-03T12:00:00Z",
                "filter_status": filter_status,
            }, "final")
        return {"pagination_complete": True, "listing_selection_complete": True,
                "search_filters_verified": True, "mongo_dedup_verified": True,
                "detail_processing_complete": True, "records_selected_for_processing": 2,
                "ads_discovered_unique": 2, "qa_verdict": "PASSED_QA",
                "publisher_history_metrics": {"status": "read_only", "profiles": 2},
                "uf_conversion_fresh": True, "uf_refresh_status": "SII_OFFICIAL"}
    monkeypatch.setattr(operational, "run_search", complete_search)
    result = operational.run_operational_search(_search(tmp_path), config, dry_run=False)
    assert [item["listing_id"] for item in writes] == ["12345678", "22345678"]
    assert result["persistence"]["outside_filter"] == 1
    assert result["persistence"]["writes"] == 2
    assert result["operational_complete"]
    assert result["write_reconciliation"]["confirmed"] == 2


def test_write_readback_mismatch_prevents_operational_completion(monkeypatch, tmp_path):
    from scrapers.scraper_yapo import proxy_manager
    config = SimpleNamespace(mongo_uri="configured", mongo_db="URLS", mongo_collection="propiedades_captacion")
    monkeypatch.setattr(proxy_manager.ProxyManager, "from_config", lambda config: SimpleNamespace(
        provider="flashproxy", has_proxies=lambda: True))
    writes = []

    class Store(_FakeMongoLifecycle):
        def __init__(self, config):
            pass
        def _sanitize_payload(self, payload):
            return payload
        def _yapo_identity_query(self, payload):
            return {}
        def upsert_listing(self, payload):
            writes.append(payload)
            return {"upserted_id": "new", "matched_count": 0, "modified_count": 0}
        def verify_operational_readback(self, rows):
            return {"status": "confirmed", "requested": len(rows), "confirmed": len(rows), "mismatches": [], "manual_preserved": []}
        def existing_listing_ids(self, ids):
            return set()

    monkeypatch.setattr(operational, "MongoStore", Store)

    def complete_search(search, config, **kwargs):
        kwargs["record_callback"]({
            "listing_id": "12345678", "url": "https://www.yapo.cl/casas/12345678",
            "html_validation_status": "OK", "classification": {"state": "INCIERTO"},
            "availability_status": "ACTIVO", "availability_checked_at": "2026-12-03T12:00:00Z",
            "filter_status": "PASA", "title": "Casa", "description": "Casa luminosa",
            "comuna": "Maipú", "html_path": "cached.html",
        }, "final")
        return {
            "pagination_complete": True, "listing_selection_complete": True,
            "search_filters_verified": True, "mongo_dedup_verified": True,
            "detail_processing_complete": True, "records_selected_for_processing": 1,
            "ads_discovered_unique": 1, "qa_verdict": "PASSED_QA",
            "publisher_history_metrics": {"status": "read_only", "profiles": 1},
            "uf_conversion_fresh": True, "uf_refresh_status": "SII_OFFICIAL",
        }

    monkeypatch.setattr(operational, "run_search", complete_search)
    result = operational.run_operational_search(_search(tmp_path), config, dry_run=False)
    assert len(writes) == 1
    assert result["write_reconciliation"]["status"] == "mismatch"
    assert result["write_reconciliation"]["missing"] == 1
    assert result["operational_complete"] is False


def test_mongo_existing_ids_are_yapo_scoped_and_match_integer_ids():
    from scrapers.scraper_yapo.mongo_store import MongoStore
    config = SimpleNamespace(mongo_db="URLS", mongo_collection="propiedades_captacion")
    class Collection:
        query = None
        def find(self, query, projection):
            self.query = query
            return [{"listing_id": 12345678}]
    collection = Collection()
    class Database:
        def __getitem__(self, name):
            assert name == "propiedades_captacion"
            return collection
    class Client:
        def __getitem__(self, name):
            assert name == "URLS"
            return Database()
    store = MongoStore(config, client=Client())
    assert store.existing_listing_ids(["12345678"]) == {"12345678"}
    query_text = str(collection.query)
    assert "12345678" in query_text
    assert "source_portal" in query_text
    assert "yapo" in query_text


def test_mongo_identity_query_matches_id_or_legacy_url():
    from scrapers.scraper_yapo.mongo_store import MongoStore
    query = MongoStore._yapo_identity_query({
        "listing_id": "12345678",
        "url": "https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/region-metropolitana-maipu/12345678",
    })
    query_text = str(query)
    assert "listing_id" in query_text
    assert "canonical_url" in query_text
    assert "source_url" in query_text
    assert "yapo" in query_text
    identity_or = query["$and"][0]["$or"]
    assert len(identity_or) > 1
    assert all(isinstance(clause, dict) for clause in identity_or)
    portal_or = query["$and"][1]["$or"]
    assert all(isinstance(clause, dict) for clause in portal_or)


def test_mongo_upsert_preserves_human_decisions_and_managed_fields(monkeypatch):
    from scrapers.scraper_yapo.mongo_store import MongoStore
    config = SimpleNamespace(mongo_db="URLS", mongo_collection="propiedades_captacion")
    existing = {
        "_id": "existing", "created_at": "2024-01-02", "gestion": {"notas": ["contactado"]},
        "asignacion": {"ejecutivo": "saved"}, "fecha_publicacion": "2024-01-01",
        "classification": {
            "state": "DUEÑO_PROBABLE", "decision_source": "manual_scope_audit",
            "owner_evidence": [{"rule_id": "human-reviewed"}], "assignment_ready": True,
        },
    }
    class Collection:
        update = None
        def find_one(self, query, projection):
            self.query = query
            return dict(existing)
        def update_one(self, query, update):
            self.update = update
            return SimpleNamespace(matched_count=1, modified_count=1, upserted_id=None)
    collection = Collection()
    class Database:
        def __getitem__(self, name):
            return collection
    class Client:
        def __getitem__(self, name):
            return Database()
    monkeypatch.setattr(MongoStore, "_sanitize_payload", lambda self, record: dict(record))
    store = MongoStore(config, client=Client())
    result = store.upsert_listing({
        "listing_id": "12345678", "url": "https://www.yapo.cl/casas/12345678",
        "schema_version": "yapo_propiedades_v1", "fecha_publicacion": "",
        "classification": {"state": "CORREDOR_SEGURO", "source": "new_rules"},
        "operational_collection_hold": True, "manual_review_required": True,
        "assignment_ready": False, "exclude_from_assignment": True,
    })
    assert result["matched_count"] == 1
    update = collection.update["$set"]
    assert "$unset" not in collection.update
    assert "gestion" not in update and "asignacion" not in update
    assert "created_at" not in update
    assert "fecha_publicacion" not in update
    assert update["classification"]["state"] == "DUEÑO_PROBABLE"
    assert update["classification"]["owner_evidence"] == [{"rule_id": "human-reviewed"}]
    assert update["classification"]["assignment_ready"] is False
    assert update["classification"]["exclude_from_assignment"] is True
    assert update["operational_collection_hold"] is True
    assert update["assignment_ready"] is False
    assert update["exclude_from_assignment"] is True


def test_pending_discovery_updates_only_processing_metadata_for_existing_listing():
    from scrapers.scraper_yapo.mongo_store import MongoStore
    existing = {
        "_id": "existing", "listing_id": "12345678", "origen": "yapo",
        "classification": {"state": "DUEÑO_PROBABLE", "decision_source": "manual_scope_audit"},
        "gestion": {"notas": ["seguimiento"]},
        "asignacion": {"ejecutivo": "agente-1"},
    }
    class Collection:
        update = None
        def find_one(self, query, projection):
            return dict(existing)
        def update_one(self, query, update):
            self.update = update
            return SimpleNamespace(matched_count=1, modified_count=1)
    collection = Collection()
    class Database:
        def __getitem__(self, name):
            return collection
    class Client:
        def __getitem__(self, name):
            return Database()
    store = MongoStore(SimpleNamespace(mongo_db="URLS", mongo_collection="propiedades_captacion"), client=Client())
    result = store.register_pending_discovery({
        "listing_id": "12345678", "url": "https://www.yapo.cl/casas/12345678",
        "batch_id": "batch-restart", "discovered_at": "2026-12-03T12:00:00Z",
    })
    assert result["acknowledged"] is True
    assert set(collection.update) == {"$set"}
    assert set(collection.update["$set"]) == {
        "last_discovered_at", "last_discovery_batch_id", "processing_state", "updated_at",
    }
    assert "classification" not in collection.update["$set"]
    assert "gestion" not in collection.update["$set"]
    assert "asignacion" not in collection.update["$set"]


def test_mongo_compaction_uses_set_only_and_preserves_audit_data(monkeypatch):
    from scrapers.scraper_yapo.mongo_store import MongoStore
    config = SimpleNamespace(mongo_db="URLS", mongo_collection="propiedades_captacion")
    existing = {
        "_id": "existing", "created_at": "2024-01-02",
        "details": {"raw": "cached parser data", "publicador": "CRM seller",
                     "contact_phone": "+56911112222", "contact_email": "owner@example.test"},
        "contact_email": "root@example.test",
        "body_text": "duplicate body",
        "image_urls": ["https://images.example/one.jpg", "https://images.example/two.jpg"],
        "publisher_history": [
            {"listing_id": "111", "comuna": "Maipú", "operation": "venta", "property_type": "casa"},
            {"listing_id": "222", "comuna": "Pudahuel", "operacion": "arriendo", "tipo_propiedad": "departamento"},
        ],
        "manual_review": {"decision": "corredor"},
        "manual_review_required": True,
        "manual_review_batches": [{"batch": "local-audit"}],
        "manual_audit_observations": [{"decision": "corredor"}],
        "gestion": {"notas": ["contactado"]}, "asignacion": {"ejecutivo": "saved"},
        "phone_original_value": "+56900000000",
        "classification": {"state": "INCIERTO", "evidence": ["human-reviewed"]},
    }
    class Collection:
        update = None
        def find_one(self, query, projection):
            return dict(existing)
        def update_one(self, query, update):
            self.update = update
            return SimpleNamespace(matched_count=1, modified_count=1, upserted_id=None)
    collection = Collection()
    class Database:
        def __getitem__(self, name):
            return collection
    class Client:
        def __getitem__(self, name):
            return Database()
    monkeypatch.setattr(MongoStore, "_sanitize_payload", lambda self, record: dict(record))
    store = MongoStore(config, client=Client())

    result = store.upsert_listing({
        "listing_id": "12345678", "url": "https://www.yapo.cl/casas/12345678",
        "source_portal": "yapo", "classification": {"state": "CORREDOR_SEGURO"},
        "yapo_batch_classification": {"state": "CORREDOR_SEGURO", "batch_id": "batch-test"},
        "publicador": "stale scrape name", "contact_phone": "+56900000000",
        "images": [], "quality_score": 90, "manual_review_required": False,
    }, compact_legacy_yapo=True)

    assert result["matched_count"] == 1
    assert "$unset" not in collection.update
    assert not ({"details", "body_text", "image_urls", "main_image_url", "enlaces_fotos"} & set(collection.update["$set"]))
    update = collection.update["$set"]
    assert "classification" not in update
    assert update["yapo_batch_classification"]["state"] == "CORREDOR_SEGURO"
    assert update["publicador"] == "CRM seller"
    assert update["contact_phone"] == "+56911112222"
    assert "contact_email" not in update
    assert "contact_email" not in collection.update["$set"]
    assert "manual_review_required" not in update
    assert update["images"] == ["https://images.example/one.jpg"]
    assert update["publisher_history_summary"] == {
        "observed_records": 2, "distinct_listing_ids": 2,
        "communes": ["Maipú", "Pudahuel"], "operations": ["arriendo", "venta"],
        "property_types": ["casa", "departamento"],
    }
    assert "gestion" not in update and "asignacion" not in update


@pytest.mark.parametrize("version", ["yapo-operational-v18-distinct-property-activity",
                                     "yapo-operational-v18.1-distinct-property-identity"])
def test_v18_refreshes_batch_snapshot_and_keeps_f2_audit(version):
    from scrapers.scraper_yapo.mongo_store import MongoStore
    config = SimpleNamespace(mongo_db="URLS", mongo_collection="propiedades_captacion")
    activity = {"distinct": [], "duplicates": [{"listing_id": "222", "reason": "same_explicit_unit", "sources": ["attributed_seller_rail"]}],
                "unknown": [], "attributed_count": 1, "unresolved": False,
                "rail_identity_verified": True, "policy": "distinct_properties_not_listing_ids"}
    source = {
        "listing_id": "12345678", "url": "https://www.yapo.cl/casas/12345678",
        "source_portal": "yapo", "batch_id": "batch-v18", "comuna": "Maipú",
        "classification": {"state": "DUEÑO_PROBABLE", "classification_filter": "3_TITLE_DESCRIPTION_RULES",
                            "classifier_version": version,
                            "property_activity_audit": activity, "evidence": ["owner declaration"],
                            "assignment_ready": False, "exclude_from_assignment": True},
        "yapo_batch_classification": {"state": "CORREDOR_SEGURO", "classifier_version": "v17-old-snapshot"},
    }
    payload = MongoStore(config, client={})._sanitize_payload(source)
    assert payload["yapo_batch_classification"]["state"] == "DUEÑO_PROBABLE"
    assert payload["yapo_batch_classification"]["classifier_version"] == version
    assert payload["yapo_batch_classification"]["property_activity_audit"] == activity
    assert payload["yapo_batch_classification"]["distinct_property_metadata_incomplete"] is False


def test_manual_non_uncertain_classification_is_preserved_without_photo(monkeypatch):
    from scrapers.scraper_yapo.mongo_store import MongoStore
    config = SimpleNamespace(mongo_db="URLS", mongo_collection="propiedades_captacion")
    existing = {
        "_id": "existing", "classification": {"state": "DUEÑO_PROBABLE", "evidence": ["human"]},
        "manual_review": {"approved": True}, "images": [],
    }
    class Collection:
        update = None
        def find_one(self, query, projection):
            return dict(existing)
        def update_one(self, query, update):
            self.update = update
            return SimpleNamespace(matched_count=1, modified_count=1, upserted_id=None)
    collection = Collection()
    class Database:
        def __getitem__(self, name):
            return collection
    class Client:
        def __getitem__(self, name):
            return Database()
    monkeypatch.setattr(MongoStore, "_sanitize_payload", lambda self, record: dict(record))
    store = MongoStore(config, client=Client())
    store.upsert_listing({
        "listing_id": "12345678", "url": "https://www.yapo.cl/casas/12345678",
        "source_portal": "yapo", "classification": {"state": "INCIERTO"},
        "yapo_batch_classification": {"state": "INCIERTO", "batch_id": "batch-test"},
        "images": ["https://photos.example/first.jpg", "https://photos.example/second.jpg"],
    }, compact_legacy_yapo=True)
    update = collection.update["$set"]
    assert "classification" not in update
    assert update["yapo_batch_classification"]["state"] == "INCIERTO"
    assert update["images"] == []


def test_manual_uncertain_state_keeps_first_photo_even_when_machine_state_changes(monkeypatch):
    from scrapers.scraper_yapo.mongo_store import MongoStore
    config = SimpleNamespace(mongo_db="URLS", mongo_collection="propiedades_captacion")
    existing = {
        "_id": "existing", "classification": {"state": "INCIERTO"},
        "manual_review": {"approved": True},
        "images": ["https://photos.example/old.jpg"],
    }
    class Collection:
        update = None
        def find_one(self, query, projection):
            return dict(existing)
        def update_one(self, query, update):
            self.update = update
            return SimpleNamespace(matched_count=1, modified_count=1, upserted_id=None)
    collection = Collection()
    class Database:
        def __getitem__(self, name):
            return collection
    class Client:
        def __getitem__(self, name):
            return Database()
    monkeypatch.setattr(MongoStore, "_sanitize_payload", lambda self, record: dict(record))
    MongoStore(config, client=Client()).upsert_listing({
        "listing_id": "12345678", "url": "https://www.yapo.cl/casas/12345678",
        "source_portal": "yapo", "classification": {"state": "CORREDOR_SEGURO"},
        "yapo_batch_classification": {"state": "CORREDOR_SEGURO", "batch_id": "batch-test"},
        "images": ["https://photos.example/current.jpg"],
    }, compact_legacy_yapo=True)
    update = collection.update["$set"]
    assert "classification" not in update
    assert update["yapo_batch_classification"]["state"] == "CORREDOR_SEGURO"
    assert update["images"] == ["https://photos.example/current.jpg"]


def test_mongo_payload_compaction_keeps_crm_fields_and_applies_photo_policy():
    from scrapers.scraper_yapo.mongo_store import compact_yapo_payload
    source = {
        "source_portal": "yapo", "listing_id": "12345678",
        "url": "https://www.yapo.cl/casas/12345678", "title": "Casa en Maipú",
        "description": "Descripción completa", "descripcion": "Descripción completa",
        "contact_phone": "+56911112222", "gestion": {"notas": ["control local"]},
        "quality_score": 90, "quality_score_components": {"description": 2},
        "classification": {"state": "INCIERTO", "evidence": ["cita"]},
        "images": ["https://photos.encuentra24.com/first.jpg", "https://photos.encuentra24.com/second.jpg"],
        "image_urls": ["duplicated"], "body_text": "x" * 10000,
        "details": {"description": "duplicada", "raw_attributes": {"noise": "y" * 10000}},
        "classification_previous": {"state": "CORREDOR_PROBABLE"},
    }
    compact = compact_yapo_payload(source)
    assert compact["description"] == "Descripción completa"
    assert compact["contact_phone"] == source["contact_phone"]
    assert compact["gestion"] == source["gestion"]
    assert compact["quality_score_components"] == source["quality_score_components"]
    assert compact["classification"]["evidence"] == ["cita"]
    assert compact["images"] == ["https://photos.encuentra24.com/first.jpg"]
    assert "details" not in compact and "body_text" not in compact and "image_urls" not in compact
    source["classification"] = {"state": "CORREDOR_SEGURO"}
    assert compact_yapo_payload(source)["images"] == []


def test_yapo_operational_hold_cannot_be_bypassed_by_incierto_state():
    from captacion_assignment_eligibility import calculate_assignment_eligibility, apply_assignment_eligibility_fields
    doc = {"source_portal": "yapo", "listing_id": "12345678", "title": "Casa",
           "comuna": "Maipú", "classification": {"state": "INCIERTO"},
           "operational_collection_hold": True, "pipeline_complete": True}
    decision = calculate_assignment_eligibility(doc)
    assert not decision["assignment_ready"]
    assert "yapo_operational_collection_hold" in decision["assignment_block_reasons"]
    apply_assignment_eligibility_fields(doc)
    assert doc["classification"]["exclude_from_assignment"] is True


def test_confirmed_removed_yapo_never_assignable():
    from captacion_assignment_eligibility import calculate_assignment_eligibility
    doc = {"source_portal": "yapo", "listing_id": "12345678", "title": "Casa",
           "comuna": "Maipú", "classification": {"state": "INCIERTO"},
           "availability_status": "DESACTIVADO", "pipeline_complete": True}
    assert "yapo_listing_deactivated" in calculate_assignment_eligibility(doc)["assignment_block_reasons"]


@pytest.mark.parametrize(("listing_id", "other_id"), [
    ("25939035", "25877314"),
    ("26100706", "27206361"),
])
def test_manual_yapo_owner_with_v18_distinct_publisher_activity_is_blocked(listing_id, other_id):
    from captacion_assignment_eligibility import calculate_assignment_eligibility

    document = {
        "source_portal": "yapo", "listing_id": listing_id,
        "url": f"https://www.yapo.cl/bienes-raices/{listing_id}",
        "title": "Casa en Maipú", "comuna": "Maipú", "manual_review": {"approved": True},
        "classification": {
            "state": "DUEÑO_PROBABLE", "decision_source": "manual_scope_audit",
            "assignment_ready": True, "owner_probability": 0.75, "manual_review_approved": True,
        },
        "yapo_batch_classification": {
            "state": "CORREDOR_SEGURO", "classification_filter": "2_MULTIPLE_PUBLISHER_ADS",
            "classification_rule_ids": ["OPERATIONAL_BROKER_MULTIPLE_ADS"],
            "decisive_listing_ids": [listing_id, other_id],
            "decisive_ads_source": "attributed_seller_rail",
            "property_activity_audit": {
                "distinct": [{"listing_id": other_id}],
                "rail_identity_verified": True, "attributed_count": 1,
            },
        },
    }

    decision = calculate_assignment_eligibility(document)
    assert document["classification"]["state"] == "DUEÑO_PROBABLE"
    assert decision["assignment_ready"] is False
    assert "yapo_manual_owner_activity_contradiction" in decision["assignment_block_reasons"]


def test_manual_yapo_owner_is_not_blocked_by_unverified_activity_only():
    from captacion_assignment_eligibility import calculate_assignment_eligibility

    document = {
        "source_portal": "yapo", "listing_id": "25939035", "title": "Casa", "comuna": "Maipú",
        "manual_review": {"approved": True},
        "classification": {
            "state": "DUEÑO_PROBABLE", "decision_source": "manual_scope_audit",
            "assignment_ready": True, "owner_probability": 0.75, "manual_review_approved": True,
        },
        "yapo_batch_classification": {
            "state": "CORREDOR_SEGURO", "classification_filter": "2_MULTIPLE_PUBLISHER_ADS",
            "classification_rule_ids": ["OPERATIONAL_BROKER_MULTIPLE_ADS"],
            "decisive_listing_ids": ["25939035", "25877314"],
        },
    }
    assert "yapo_manual_owner_activity_contradiction" not in calculate_assignment_eligibility(document)["assignment_block_reasons"]


def test_publication_date_explicit_label_and_not_updated():
    from bs4 import BeautifulSoup
    from scrapers.scraper_yapo.publication_date import publication_candidates
    soup = BeautifulSoup('<dl><dt>Publicado</dt><dd>28/11/2024</dd><dt>Actualizado</dt><dd>30/11/2024</dd></dl>', 'html.parser')
    result = normalize_publication_date(publication_candidates(soup, {"dateModified": "2024-11-30"}))
    assert result["fecha_publicacion"] == "2024-11-28"


@pytest.mark.parametrize("dry_run", [False, True])
def test_partial_verified_records_are_retained_without_marking_batch_complete(monkeypatch, tmp_path, dry_run):
    from scrapers.scraper_yapo import proxy_manager
    config = SimpleNamespace(mongo_uri="configured", mongo_db="URLS", mongo_collection="propiedades_captacion")
    monkeypatch.setattr(proxy_manager.ProxyManager, "from_config", lambda config: SimpleNamespace(
        provider="flashproxy", has_proxies=lambda: True))
    writes = []
    class Store(_FakeMongoLifecycle):
        def __init__(self, config):
            pass
        def _sanitize_payload(self, payload):
            return payload
        def _yapo_identity_query(self, payload):
            return {}
        def verify_operational_readback(self, rows):
            return {"status": "confirmed", "requested": len(rows), "confirmed": len(rows), "mismatches": [], "manual_preserved": []}
        def existing_listing_ids(self, ids):
            written_ids = {str(row["listing_id"]) for row in writes}
            return written_ids & {str(value) for value in ids}
        def upsert_listing(self, payload):
            writes.append(payload)
            return {"upserted_id": "new"}
    monkeypatch.setattr(operational, "MongoStore", Store)
    def partial_search(search, config, **kwargs):
        row = {"listing_id": "12345678", "url": "https://www.yapo.cl/casas/12345678",
               "html_validation_status": "OK", "classification": {"state": "INCIERTO"},
               "filter_status": "PASA", "availability_status": "ACTIVO",
               "availability_checked_at": "2026-12-01T15:00:00Z", "quality_score": 90,
               "title": "Casa", "description": "Descripción", "comuna": "Maipú",
               "html_path": "saved.html"}
        kwargs["record_callback"](row, "final")
        kwargs["record_callback"]({**row, "listing_id": "12345679",
                                  "availability_status": "NO_VERIFICADO"}, "final")
        return {"pagination_complete": True, "listing_selection_complete": True,
                "search_filters_verified": True, "mongo_dedup_verified": True,
                "detail_processing_complete": False, "records_selected_for_processing": 2,
                "ads_discovered_unique": 2, "stopped_on_portal_block": True,
                "uf_conversion_fresh": True, "uf_refresh_status": "SII_OFFICIAL",
                "qa_verdict": "FAILED_QA"}
    monkeypatch.setattr(operational, "run_search", partial_search)
    result = operational.run_operational_search(_search(tmp_path), config, dry_run=dry_run)
    assert not result["operational_complete"]
    assert not result["persistence_gate"]["ready"]
    assert result["persistence_gate"]["partial_write_allowed"]
    assert len(writes) == (0 if dry_run else 1)
    assert all(row["manual_review_required"] and row["operational_batch_incomplete"] for row in writes)


def test_operational_forwards_progress_and_cooperative_stop(monkeypatch, tmp_path):
    from scrapers.scraper_yapo import proxy_manager
    config = SimpleNamespace(mongo_uri="configured", mongo_db="URLS", mongo_collection="propiedades_captacion")
    monkeypatch.setattr(proxy_manager.ProxyManager, "from_config", lambda config: SimpleNamespace(
        provider="flashproxy", has_proxies=lambda: True))
    stop_file = tmp_path / "stop.flag"
    stop_file.write_text("stop", encoding="utf-8")
    events = []

    def stopped_search(search, config, **kwargs):
        assert kwargs["should_stop"]()
        kwargs["progress_callback"]({"phase": "discovery", "pages_visited": 1})
        return {
            "pagination_complete": False, "pagination_cause": "stopped_by_user",
            "stopped_by_user": True, "listing_selection_complete": True,
            "search_filters_verified": True, "mongo_dedup_verified": True,
            "detail_processing_complete": False, "records_selected_for_processing": 0,
            "ads_discovered_unique": 0,
        }

    monkeypatch.setattr(operational, "run_search", stopped_search)
    result = operational.run_operational_search(
        _search(tmp_path), config, dry_run=True, stop_file=stop_file,
        progress_callback=events.append,
    )
    assert result["stopped_by_user"] is True
    assert events[0] == {"phase": "discovery", "pages_visited": 1}
    assert events[-1]["phase"] == "persistence"
    assert events[-1]["mongo_saved"] == 0


def test_readback_rejects_old_classifier_and_inconsistent_effective_state():
    from scrapers.scraper_yapo.mongo_store import MongoStore
    wanted = {"listing_id": "90000100", "batch_id": "batch",
              "classification": {"state": "CORREDOR_SEGURO", "classification_filter": "2_MULTIPLE_PUBLISHER_ADS",
                                 "classifier_version": "yapo-operational-v11-identity-first", "commercial_route": "CANJE_POTENCIAL"}}
    observed = {"listing_id": "90000100", "batch_id": "batch", "classification_filter": "2_MULTIPLE_PUBLISHER_ADS",
                "commercial_route": "CANJE_POTENCIAL", "operational_collection_hold": True, "assignment_ready": False,
                "exclude_from_assignment": True,
                "classification": {**wanted["classification"], "final": "BROKER_CONFIRMED", "effective_state": "CORREDOR_SEGURO"}}
    class Collection:
        def find(self, query, projection):
            return [observed]
    class Database:
        def __getitem__(self, name):
            return Collection()
    class Client:
        def __getitem__(self, name):
            return Database()
    store = MongoStore(SimpleNamespace(mongo_db="URLS", mongo_collection="propiedades_captacion"), client=Client())
    assert store.verify_operational_readback([wanted])["status"] == "confirmed"
    observed["classification"]["classifier_version"] = "yapo-deterministic-v10"
    observed["classification"]["effective_state"] = "INCIERTO"
    report = store.verify_operational_readback([wanted])
    assert report["status"] == "mismatch"
    assert set(report["mismatches"][0]["fields"]) >= {"classification.classifier_version", "classification.effective_state"}


def test_yapo_denial_diagnostics_do_not_store_sensitive_headers(tmp_path):
    import json
    from datetime import timedelta
    from scrapers.scraper_yapo.downloader import (
        _response_is_challenge, _write_response_diagnostic,
    )

    response = SimpleNamespace(
        status_code=403,
        headers={
            "CF-Ray": "test-ray",
            "cf-mitigated": "challenge",
            "Server": "cloudflare",
            "Retry-After": "60",
            "Set-Cookie": "private-cookie",
            "Authorization": "private-token",
        },
        elapsed=timedelta(milliseconds=250),
    )
    assert _response_is_challenge(response)
    diagnostic = _write_response_diagnostic(
        tmp_path / "listing.html", 403, "Just a moment...", response=response
    )
    assert diagnostic.read_text(encoding="utf-8") == "Just a moment..."
    raw = diagnostic.with_suffix(".json").read_text(encoding="utf-8")
    data = json.loads(raw)
    assert data["status_code"] == 403
    assert data["elapsed_seconds"] == 0.25
    assert data["response_headers"] == {
        "cf-ray": "test-ray", "cf-mitigated": "challenge",
        "server": "cloudflare", "retry-after": "60",
    }
    assert "private-cookie" not in raw and "private-token" not in raw
    assert not _response_is_challenge(SimpleNamespace(headers={}, status_code=200))


def test_yapo_session_closure_is_explicit():
    from scrapers.scraper_yapo.downloader import _close_session

    closed = []
    _close_session(SimpleNamespace(close=lambda: closed.append(True)))
    assert closed == [True]
    _close_session(SimpleNamespace())
