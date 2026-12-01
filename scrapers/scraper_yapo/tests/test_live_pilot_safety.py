from types import SimpleNamespace
import json

from scrapers.scraper_yapo import pilot
from scrapers.scraper_yapo.config import AppConfig
from scrapers.scraper_yapo.search_config import SearchConfig
from scrapers.scraper_yapo.stratified_pilot import _effective_candidate_pool_size, _load_completed_stratum


def _search(tmp_path, *, max_listings=2, max_pages=2):
    return SearchConfig(
        region="Región Metropolitana", communes=("Maipú",), operation="venta",
        property_type="casa", max_pages=max_pages, max_listings=max_listings,
        candidate_pool_size=10, output_dir=str(tmp_path), batch_id="blocked-pilot-test", live=True,
    )


def _config(tmp_path, *, mongo_uri=""):
    config = AppConfig()
    config.html_dumps_dir = tmp_path / "html"
    config.reports_dir = tmp_path / "reports"
    config.mongo_uri = mongo_uri
    config.uf_auto_refresh_on_live = False
    config.yapo_profile_max_profiles = 10
    return config


def _proxy(monkeypatch):
    class FakeProxyManager:
        provider = "flashproxy"

        @staticmethod
        def from_config(_config):
            return FakeProxyManager()

        @staticmethod
        def has_proxies():
            return True

    monkeypatch.setattr(pilot, "ProxyManager", FakeProxyManager)


def test_search_block_stops_before_mongo_or_detail_requests(monkeypatch, tmp_path):
    _proxy(monkeypatch)
    url = "https://www.yapo.cl/casas/12345678"
    def blocked_search(*_args, **kwargs):
        kwargs["report"].update({
            "pages": [
                {"page_number": 1, "status": "complete", "listing_count": 1, "filter_validation": {"verified": True}},
                {"page_number": 2, "status": "blocked", "listing_count": None},
            ],
            "pagination_complete": False, "pagination_cause": "blocked_or_download_error",
            "errors": [], "proxy_requests": 2, "request_attempts": 2,
        })
        return [{"url": url, "listing_id": "12345678"}]

    monkeypatch.setattr(pilot, "discover_listing_urls", blocked_search)
    monkeypatch.setattr(pilot, "_save_search_outputs", lambda *args, **kwargs: {})

    class NoMongoAccess:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError("MongoDB no debe consultarse después de un bloqueo de búsqueda")

    monkeypatch.setattr(pilot, "MongoStore", NoMongoAccess)
    monkeypatch.setattr(pilot, "download_html", lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("no se debe solicitar la página del anuncio después del bloqueo")
    ))

    summary = pilot.run_search(_search(tmp_path), _config(tmp_path, mongo_uri="mongodb://not-used"))

    assert summary["stopped_on_portal_block"] is True
    assert summary["portal_blocked_count"] == 1
    assert summary["mongo_dedup_verified"] is False
    assert summary["records_selected_for_processing"] == 0


def test_detail_block_stops_later_requests_and_profile_lookups(monkeypatch, tmp_path):
    _proxy(monkeypatch)
    urls = [f"https://www.yapo.cl/casas/{listing_id}" for listing_id in ("12345678", "12345679")]
    discovered = [{"url": url, "listing_id": url.rsplit("/", 1)[-1], "page_number": 1} for url in urls]
    def completed_search(*_args, **kwargs):
        kwargs["report"].update({
            "pages": [{"page_number": 1, "status": "complete", "listing_count": 2,
                       "filter_validation": {"verified": True}}],
            "pagination_complete": True, "pagination_cause": "explicit_disabled_next_control",
            "errors": [], "proxy_requests": 1, "request_attempts": 1,
        })
        return discovered

    monkeypatch.setattr(pilot, "discover_listing_urls", completed_search)

    class ReadOnlyMongoStub:
        def __init__(self, *_args, **_kwargs):
            pass

        @staticmethod
        def existing_listing_ids(_ids):
            return set()

        @staticmethod
        def existing_listing_urls(_urls):
            return set()

    monkeypatch.setattr(pilot, "MongoStore", ReadOnlyMongoStub)
    download_calls = []

    def blocked_download(url, *_args, **_kwargs):
        download_calls.append(url)
        return SimpleNamespace(
            html="blocked", fetch_source="requests_proxy", blocked=True,
            status_code=403, proxy_provider="flashproxy", resolved_url=url,
        )

    monkeypatch.setattr(pilot, "download_html", blocked_download)
    monkeypatch.setattr(pilot, "validate_html", lambda _html: {"status": "BLOCKED"})
    monkeypatch.setattr(pilot, "assess_yapo_availability", lambda *_args, **_kwargs: {"availability_status": "NO_VERIFICADO"})
    monkeypatch.setattr(pilot, "_save_search_outputs", lambda *args, **kwargs: {})
    monkeypatch.setattr(pilot, "enrich_batch_publisher_profiles", lambda *_args, **_kwargs: {
        "profile_requests_attempted": 0, "mode": "skipped_after_portal_block",
    })

    summary = pilot.run_search(
        _search(tmp_path), _config(tmp_path, mongo_uri="mongodb://read-only-test"),
        verify_current_availability=True,
    )

    assert download_calls == [urls[0]]
    assert summary["portal_blocked_count"] == 1
    assert summary["stopped_on_portal_block"] is True
    assert summary["skipped_after_portal_block"] == 1
    assert summary["publisher_profile_metrics"]["profile_requests_attempted"] == 0
    assert summary["mongo_writes"] == 0


def test_pool_reserves_deep_page_candidates_and_rejects_shallow_resume(tmp_path):
    assert _effective_candidate_pool_size(100, 8) == 160
    assert _effective_candidate_pool_size(100, 4) == 100
    records_path = tmp_path / "records.json"
    records_path.write_text(json.dumps([{} for _ in range(15)]), encoding="utf-8")
    summary_path = tmp_path / "summary.json"
    summary_path.write_text(json.dumps({
        "controlled_sample_complete": True,
        "controlled_sample_processed": 15,
        "candidate_pool_size": 100,
        "page_depth_balanced": True,
        "records_json": str(records_path),
    }), encoding="utf-8")
    assert _load_completed_stratum(summary_path, 15, minimum_candidate_pool_size=160) is None
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    summary["candidate_pool_size"] = 160
    summary_path.write_text(json.dumps(summary), encoding="utf-8")
    assert _load_completed_stratum(summary_path, 15, minimum_candidate_pool_size=160) is not None
