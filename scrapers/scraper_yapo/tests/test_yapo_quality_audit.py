from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scrapers.scraper_yapo import pilot
from scrapers.scraper_yapo import publisher_profile
from scrapers.scraper_yapo.config import AppConfig
from scrapers.scraper_yapo.downloader import download_html, html_path_for_url
from scrapers.scraper_yapo.tests.test_general_search_engine import _install_live_mocks, _search


def test_valid_detail_html_is_reused_across_batches_without_proxy(tmp_path):
    config = SimpleNamespace(html_dumps_dir=tmp_path)
    url = "https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/casa/12345678"
    previous = html_path_for_url(url, config, batch_id="previous-batch")
    previous.parent.mkdir(parents=True)
    previous.write_text("<!doctype html><html><body>" + ("listing " * 60) + "</body></html>", encoding="utf-8")

    downloaded = download_html(url, config, proxy_manager=None, batch_id="quality-audit")

    assert downloaded.fetch_source == "cache"
    assert downloaded.html_path == previous
    assert not html_path_for_url(url, config, batch_id="quality-audit").exists()


def test_audit_mode_processes_existing_listing_read_only_and_completes_sample(monkeypatch, tmp_path):
    search = _search(tmp_path, batch="audit-existing", max_listings=1)
    listing = {
        "url": "https://www.yapo.cl/bienes-raices-venta-de-propiedades-apartamentos/depto/12345678",
        "listing_id": "12345678", "discovery_comuna": "Pudahuel",
        "source_search_url": search.start_urls()[0][0], "page_number": 1,
    }
    calls = _install_live_mocks(monkeypatch, tmp_path, rows=[listing])

    class Store:
        def __init__(self, _config):
            pass

        def existing_listing_ids(self, _ids):
            return {"12345678"}

        def existing_listing_urls(self, _urls):
            return {listing["url"]}

    monkeypatch.setattr(pilot, "MongoStore", Store)
    monkeypatch.setattr(pilot, "enrich_batch_publisher_profiles", lambda *_args, **_kwargs: {})
    config = AppConfig(
        mongo_uri="mongodb://read-only-test-double",
        reports_dir=tmp_path,
        html_dumps_dir=tmp_path / "html",
        data_dir=tmp_path / "data",
    )

    result = pilot.run_search(search, config, include_existing=True)

    assert calls["detail"] == 1
    assert result["mongo_existing"] == 1
    assert result["mongo_existing_processed_for_audit"] == 1
    assert result["new_ads"] == 0
    assert result["records_selected_for_processing"] == 1
    assert result["controlled_sample_processed"] == 1
    assert result["controlled_sample_complete"] is True
    assert result["mongo_writes"] == 0
    records = json.loads(Path(result["records_json"]).read_text(encoding="utf-8"))
    assert records[0]["region"] == "Región Metropolitana"
    assert records[0]["region_source"] == "verified_search_scope"
    assert records[0]["region_evidence"]["status"] == "confirmed_by_search_scope"
    assert result["data_quality_coverage"]["fields"]["region"]["coverage_percent"] == 100


def test_profile_403_is_audited_and_stops_further_profile_requests(monkeypatch):
    calls = []

    def blocked(profile_id, *_args, **_kwargs):
        calls.append(profile_id)
        raise RuntimeError("YAPO_BLOCKED: HTTP 403")

    monkeypatch.setattr(publisher_profile, "fetch_publisher_profile_history", blocked)
    records = [
        {"listing_id": str(index), "seller_profile_id": str(10000 + index)}
        for index in range(1, 4)
    ]
    config = SimpleNamespace(yapo_profile_lookup_enabled=True, yapo_profile_max_profiles=12, flashproxy_proxy_url="configured")

    metrics = publisher_profile.enrich_batch_publisher_profiles(records, config, batch_id="profile-block-test")

    assert len(calls) == 1
    assert metrics["profile_requests_attempted"] == 1
    assert metrics["profile_requests_failed"] == 1
    assert metrics["profile_requests_skipped_after_block"] == 2
    assert all(record["publisher_profile_context"]["status"] == "NO_VERIFICADO" for record in records)


def test_classifier_report_separates_evidence_coverage_from_precision():
    metrics = pilot._classification_audit_metrics([
        {"classification": {"state": "CORREDOR_SEGURO", "broker_evidence": [{"rule_id": "BRAND"}]}},
        {"classification": {"state": "DUEÑO_PROBABLE", "owner_evidence": [{"rule_id": "OWNER"}], "requires_review": True}},
    ])
    assert metrics["broker_predictions_with_evidence"] == 1
    assert metrics["broker_evidence_coverage_percent"] == 100
    assert metrics["owner_predictions"] == 1
    assert metrics["human_adjudicated_records"] == 0
    assert metrics["human_adjudicated_precision_percent"] is None


def test_duplicate_url_audit_ignores_missing_canonicals_and_counts_real_duplicates():
    base = "https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/casa"
    assert pilot._duplicate_resolved_url_count([
        {"url": f"{base}/12345678"},
        {"url": f"{base}/12345679"},
        {"url": f"{base}/12345680"},
    ]) == 0
    assert pilot._duplicate_resolved_url_count([
        {"url": f"{base}/12345678", "canonical_url": f"{base}/12345678"},
        {"url": f"{base}/12345679", "canonical_url": f"{base}/12345678"},
    ]) == 1


@pytest.mark.parametrize(
    "validation_status,expected_stage,expected_rescrape",
    # A removal marker alone is not current proof unless the response is
    # confirmed as a fresh FlashProxy availability check.
    [("LISTING_REMOVED", "needs_rescrape", True), ("INVALID", "needs_rescrape", True)],
)
def test_html_validation_maps_removed_and_invalid_to_distinct_stages(
    monkeypatch, tmp_path, validation_status, expected_stage, expected_rescrape,
):
    from scrapers.scraper_yapo.tests.test_general_search_engine import _install_live_mocks

    search = _search(tmp_path, batch="removed-audit", max_listings=1)
    url = "https://www.yapo.cl/bienes-raices-venta-de-propiedades-apartamentos/depto/12345678"
    listing = {
        "url": url, "listing_id": "12345678", "discovery_comuna": "Pudahuel",
        "source_search_url": search.start_urls()[0][0], "page_number": 1,
    }
    _install_live_mocks(monkeypatch, tmp_path, rows=[listing])
    monkeypatch.setattr(pilot, "validate_html", lambda _html: {
        "status": validation_status, "reason": "anuncio borrado" if validation_status == "LISTING_REMOVED" else "too_short",
    })

    class ReadOnlyStore:
        def __init__(self, _config): pass
        def existing_listing_ids(self, _ids): return {"12345678"}
        def existing_listing_urls(self, _urls): return {url}

    monkeypatch.setattr(pilot, "MongoStore", ReadOnlyStore)
    monkeypatch.setattr(pilot, "enrich_batch_publisher_profiles", lambda *_a, **_k: {})
    config = AppConfig(
        mongo_uri="mongodb://read-only-test-double", reports_dir=tmp_path,
        html_dumps_dir=tmp_path / "html", data_dir=tmp_path / "data",
    )

    result = pilot.run_search(search, config, include_existing=True)
    row = json.loads(Path(result["records_json"]).read_text(encoding="utf-8"))[0]

    assert row["scrape_stage"] == expected_stage
    assert row["needs_rescrape"] is expected_rescrape
    assert row["html_validation_status"] == validation_status
    assert row["search_operation"] == search.operation
    assert row["search_property_type"] == search.property_type
    assert row["search_region"] == search.region
    assert row["assignment_ready"] is False
    if expected_stage == "ad_removed":
        assert row["classification"]["state"] == "AD_REMOVED"
        assert row["classification"]["reason"]
        assert row["classification_evidence"][0]["rule_id"] == "HTML_VALIDATION_LISTING_REMOVED"
        assert row["pipeline_complete"] is True
        assert row["classification"]["manual_review_required"] is False
        assert result["classification_audit_metrics"]["classified_records"] == 0
        assert result["classification_audit_metrics"]["classification_state_counts"] == {"AD_REMOVED": 1}
    else:
        assert "state" not in row["classification"]
        assert row["pipeline_complete"] is False


def test_uncertain_classification_documents_missing_information_without_claiming_owner_or_broker():
    classification = {
        "state": "INCIERTO", "evidence": [], "broker_evidence": [], "owner_evidence": [],
        "missing_information": ["tipo_de_anunciante_y_perfil"],
    }
    evidence = pilot._add_uncertain_information_gap_evidence(classification)

    assert evidence == ["Sin señal concluyente de propietario o corredor; falta información: tipo_de_anunciante_y_perfil."]
    assert classification["broker_evidence"] == []
    assert classification["owner_evidence"] == []


def test_stage5_quality_gate_requires_a_measured_quality_score():
    record = {
        "region": "Región Metropolitana", "property_type": "casa", "description": "Descripción completa",
        "classification": {"state": "INCIERTO", "reason": "Falta evidencia de identidad.", "evidence": ["sin señales concluyentes"]},
        "classification_evidence": ["sin señales concluyentes"], "quality_score": 80,
    }

    passed = pilot._quality_gate_summary([record], ["listing_invalid_or_removed:12345678:LISTING_REMOVED"])
    assert passed["qa_verdict"] == "PASSED_QA"
    assert passed["critical_errors_count"] == 0

    unscored = pilot._quality_gate_summary([{key: value for key, value in record.items() if key != "quality_score"}], [])
    assert unscored["qa_verdict"] == "FAILED_QA"
    assert unscored["qa_checks"]["quality_score_average_at_least_75"]["status"] == "NOT_MEASURED"
