from types import SimpleNamespace
from datetime import datetime, timezone

import pytest

from scrapers.scraper_yapo import publisher_profile
from scrapers.scraper_yapo.classifier_rules import (
    _diverse_profile_property_evidence,
    classify_yapo_listing,
)


def _ad():
    listings = [
        {"listing_id": "12345678", "title": "Casa con patio", "comuna": "Maipú"},
        {"listing_id": "12345679", "title": "Departamento céntrico", "comuna": "Santiago"},
        {"listing_id": "12345680", "title": "Casa de dos pisos", "comuna": "Pudahuel"},
    ]
    return {
        "listing_id": "12345678",
        "seller_profile_id": "12345",
        "publisher_profile_context": {
            "seller_profile_id": "12345", "status": "OBSERVED",
            "enumeration_scope": "exact_seller_profile_page",
            "profile_observed_at": datetime.now(timezone.utc).isoformat(),
            "observed_listings": listings,
        },
    }


def test_diverse_exact_profile_is_operational_broker_for_canje():
    result = classify_yapo_listing(_ad())
    assert result["state"] == "CORREDOR_PROBABLE"
    assert result["commercial_route"] == "CANJE_POTENCIAL"
    assert result["requires_review"] is True
    assert "PROFILE_DIVERSE_PROPERTY_ADS" in result["classification_rule_ids"]


def test_owner_claim_with_multiple_ads_keeps_conflict_for_review():
    ad = _ad()
    ad["listing_advertiser_type"] = "Propietario"
    result = classify_yapo_listing(ad)
    assert result["state"] == "INCIERTO"
    assert result["owner_evidence"]
    assert result["requires_review"] is True


def test_stale_profile_snapshot_does_not_drive_broker_probability():
    ad = _ad()
    ad["publisher_profile_context"]["profile_observed_at"] = "2020-01-01T00:00:00+00:00"
    assert _diverse_profile_property_evidence(ad) == []


def test_exact_duplicate_property_cards_are_collapsed_before_counting():
    ad = _ad()
    rows = ad["publisher_profile_context"]["observed_listings"]
    rows[1].update({"title": rows[0]["title"], "comuna": rows[0]["comuna"]})
    rows[2].update({"title": rows[0]["title"], "comuna": rows[0]["comuna"]})
    assert _diverse_profile_property_evidence(ad) == []


def test_diverse_profile_evidence_reports_exact_duplicate_cards():
    ad = _ad()
    listings = ad["publisher_profile_context"]["observed_listings"]
    duplicate = {**listings[0], "listing_id": "12345681"}
    listings.append(duplicate)
    evidence = _diverse_profile_property_evidence(ad)
    assert evidence
    assert evidence[0]["distinct_property_candidate_count"] == 3
    assert evidence[0]["potential_exact_duplicate_groups"] == [["12345678", "12345681"]]


def test_repeated_brokerage_cues_retained_under_operational_rule():
    ad = _ad()
    ads = ad["publisher_profile_context"]["observed_listings"]
    ads[0]["commercial_text_cues"] = ["corretaje"]
    ads[1]["commercial_text_cues"] = ["corredor"]
    result = classify_yapo_listing(ad)
    assert result["state"] == "CORREDOR_PROBABLE"
    assert result["evidence_strength"] == "MEDIA"
    assert "PROFILE_REPEATED_BROKERAGE_CUES" in result["classification_rule_ids"]


@pytest.mark.parametrize("case", ["different_profile", "duplicate_cards", "same_location", "missing_current", "unverified"])
def test_profile_evidence_requires_exact_attribution_and_diversity(case):
    ad = _ad()
    context = ad["publisher_profile_context"]
    rows = context["observed_listings"]
    if case == "different_profile":
        context["seller_profile_id"] = "98765"
    elif case == "duplicate_cards":
        context["observed_listings"] = [rows[0]] * 3
    elif case == "same_location":
        for row in rows:
            row["comuna"] = "Maipú"
    elif case == "missing_current":
        rows[0]["listing_id"] = "99999999"
    else:
        context["status"] = "NO_VERIFICADO"
    assert _diverse_profile_property_evidence(ad) == []


def test_profile_budget_prioritizes_uncertain_over_repeated_broker(monkeypatch):
    called = []

    def fetch(profile_id, *_args, **_kwargs):
        called.append(profile_id)
        return {"status": "OBSERVED", "seller_profile_id": profile_id}

    monkeypatch.setattr(publisher_profile, "fetch_publisher_profile_history", fetch)
    records = [
        {"seller_profile_id": "11111", "listing_id": "11111111", "classification": {"state": "CORREDOR_SEGURO"}},
        {"seller_profile_id": "11111", "listing_id": "11111112", "classification": {"state": "CORREDOR_SEGURO"}},
        {"seller_profile_id": "22222", "listing_id": "22222222", "classification": {"state": "INCIERTO"}},
    ]
    publisher_profile.enrich_batch_publisher_profiles(
        records, SimpleNamespace(yapo_profile_lookup_enabled=True, yapo_profile_max_profiles=1), batch_id="test",
    )
    assert called == ["22222"]


def test_profile_parser_retains_title_from_second_anchor_and_rejects_foreign_next():
    html = """
    <main>
      <article>
        <a href="/bienes-raices-venta-de-propiedades-casas/12345678"><img src="photo"></a>
        <a href="/bienes-raices-venta-de-propiedades-casas/12345678">Casa con patio</a>
        <span class="location">Maipú</span>
      </article>
      <section class="related"><a href="/bienes-raices-venta-de-propiedades-casas/99999999">Otro</a></section>
      <a rel="next" href="/user/profile/id/99999?page=2">Siguiente</a>
    </main>
    """
    result = publisher_profile.parse_publisher_profile_page(
        html, seller_profile_id="12345", profile_url="/user/profile/id/12345",
    )
    assert result["observed_listing_ids"] == ["12345678"]
    assert result["listings"][0]["title"] == "Casa con patio"
    assert result["listings"][0]["comuna"] == "Maipú"
    assert result["profile_enumeration_complete"] is False


def test_profile_redirect_to_another_seller_is_not_evidence(monkeypatch):
    monkeypatch.setattr(publisher_profile, "download_html", lambda *_a, **_k: SimpleNamespace(
        fetch_source="requests_proxy", validation_status="OK",
        resolved_url="https://www.yapo.cl/user/profile/id/99999",
        html="<main></main>",
    ))
    result = publisher_profile.fetch_publisher_profile_history(
        "12345", "/user/profile/id/12345",
        SimpleNamespace(flashproxy_proxy_url="flashproxy.test:9000"), batch_id="test",
    )
    assert result["status"] == "NO_VERIFICADO"
    assert result["reason"] == "profile_redirect_identity_mismatch"


def test_blocked_profile_page_stops_following_profile_requests(monkeypatch):
    called = []

    def fetch(profile_id, *_a, **_k):
        called.append(profile_id)
        return {"status": "NO_VERIFICADO", "reason": "profile_page_blocked"}

    monkeypatch.setattr(publisher_profile, "fetch_publisher_profile_history", fetch)
    records = [
        {"seller_profile_id": "11111", "listing_id": "11111111"},
        {"seller_profile_id": "22222", "listing_id": "22222222"},
    ]
    result = publisher_profile.enrich_batch_publisher_profiles(
        records, SimpleNamespace(yapo_profile_lookup_enabled=True, yapo_profile_max_profiles=2), batch_id="test",
    )
    assert called == ["11111"]
    assert result["profile_requests_skipped_after_block"] == 1


def test_failed_profile_refresh_does_not_retain_old_commercial_identity(monkeypatch):
    monkeypatch.setattr(publisher_profile, "fetch_publisher_profile_history", lambda *_a, **_k: {
        "seller_profile_id": "12345", "status": "NO_VERIFICADO", "reason": "profile_page_invalid",
    })
    records = [{
        "seller_profile_id": "12345", "listing_id": "12345678",
        "publisher_profile_context": {
            "seller_profile_id": "12345", "status": "OBSERVED",
            "commercial_identity_confirmed": True, "confirmed_broker_count": 4,
        },
    }]
    publisher_profile.enrich_batch_publisher_profiles(
        records, SimpleNamespace(yapo_profile_lookup_enabled=True, yapo_profile_max_profiles=1), batch_id="test",
    )
    assert "commercial_identity_confirmed" not in records[0]["publisher_profile_context"]
    assert "confirmed_broker_count" not in records[0]["publisher_profile_context"]


def test_more_ads_counts_only_yapo_real_estate_in_property_metric():
    from scrapers.scraper_yapo.extractor import extract_yapo_publisher_more_ads
    html = """
    <main><section><h3>Más anuncios de Paula Particular</h3>
      <a href="/bienes-raices-venta-de-propiedades-casas/aviso/12345679">Casa</a>
      <a href="/bienes-raices-alquiler-apartamentos/12345680">Depto</a>
      <a href="/autos/12345681">Auto</a>
      <a href="https://example.com/bienes-raices-venta-de-propiedades-casas/12345682">Ajeno</a>
    </section><section><h3>Anuncios similares</h3>
      <a href="/bienes-raices-venta-de-propiedades-casas/99999999">Recomendado</a>
    </section></main>
    """
    result = extract_yapo_publisher_more_ads(html, "Paula Particular", "12345678", "12345")
    assert set(result["real_estate_listing_ids"]) == {"12345679", "12345680"}
    assert "12345682" not in result["listing_ids"]
    assert "99999999" not in result["listing_ids"]


def test_targeted_audit_uses_existing_batch_without_network_or_mutation(monkeypatch):
    from scrapers.scraper_yapo import audit_uncertain_profiles
    from copy import deepcopy
    ad = _ad()
    records = [{**ad, "html_validation_status": "OK", "classification": {"state": "INCIERTO"},
                "details": deepcopy(ad)}]
    old = deepcopy(records)
    monkeypatch.setattr(audit_uncertain_profiles, "enrich_batch_publisher_profiles",
                        lambda *_a, **_k: pytest.fail("offline audit must not fetch profiles"))
    summary, rows = audit_uncertain_profiles.audit_profiles(records)
    assert records == old
    assert summary["uncertain_records"] == 1
    assert summary["transitions"] == [{"before": "INCIERTO", "after": "CORREDOR_PROBABLE", "count": 1}]
    assert rows[0]["human_label"] == ""
    assert summary["mongo_writes"] == 0


def test_profile_audit_compares_all_states_and_merges_only_verified_live_rows():
    from copy import deepcopy
    from scrapers.scraper_yapo.audit_uncertain_profiles import audit_profiles
    ad = _ad()
    record = {**ad, "html_validation_status": "OK", "classification": {"state": "INCIERTO"},
              "details": deepcopy(ad)}
    prior_live = [{
        "listing_id": "12345678", "before": "INCIERTO", "after": "CORREDOR_PROBABLE",
        "profile_status": "OBSERVED", "profile_observed_listing_count": 20,
        "profile_enumeration_complete": False, "rule_ids": ["PROFILE_DIVERSE_PROPERTY_ADS"],
        "classification_reason": "Actividad diversa del perfil; requiere revisión.",
        "evidence": ["PROFILE_DIVERSE_PROPERTY_ADS"], "human_label": "",
    }]
    summary, rows = audit_profiles(
        [record], merged_live_rows=prior_live,
        merged_live_summary={"profile_metrics": {"profile_requests_attempted": 2, "profile_requests_skipped_after_block": 48}},
    )
    assert summary["classification_counts_before"]["INCIERTO"] == 1
    assert summary["classification_counts_after"]["CORREDOR_PROBABLE"] == 1
    assert summary["changed_record_count"] == 1
    assert summary["merge_live_evidence_rows"] == 1
    assert summary["profile_metrics"]["profile_requests_skipped_after_block"] == 48
    assert rows[0]["profile_status"] == "OBSERVED"


def test_profile_audit_targets_only_corridor_records_with_owner_conflicts():
    from scrapers.scraper_yapo.audit_uncertain_profiles import _profile_priority
    record = {"seller_profile_id": "12345", "listing_advertiser_type": "Propietario"}
    result = {"state": "CORREDOR_PROBABLE", "owner_evidence": [{"rule_id": "OWNER"}]}
    assert _profile_priority(record, result) == 2
    assert _profile_priority({"seller_profile_id": "12345"}, {"state": "CORREDOR_SEGURO"}) == 0


def test_yapo_seller_rail_recognizes_current_property_routes():
    from scrapers.scraper_yapo.extractor import _is_yapo_real_estate_listing_path
    assert _is_yapo_real_estate_listing_path("/casas/33192896")
    assert _is_yapo_real_estate_listing_path("/departamentos/33192896")
    assert _is_yapo_real_estate_listing_path("/bienes-raices-venta-de-propiedades-casas/33192896")
    assert not _is_yapo_real_estate_listing_path("/empleos/33192896")


def test_page_depth_selection_uses_first_middle_and_deep_pages_deterministically():
    from scrapers.scraper_yapo.pilot import _select_page_depth_balanced, _selected_page_depth_counts
    rows = [
        {"listing_id": str(100000 + page * 10 + index), "page_number": page}
        for page in range(1, 9) for index in range(6)
    ]
    selected = _select_page_depth_balanced(rows, 15, seed="test-depth")
    assert _selected_page_depth_counts(selected) == {
        "first_pages": 5, "intermediate_pages": 5, "deep_pages": 5,
    }
    assert [row["listing_id"] for row in selected] == [
        row["listing_id"] for row in _select_page_depth_balanced(rows, 15, seed="test-depth")
    ]


def test_page_depth_selection_fills_from_available_depths_without_inventing_deep_pages():
    from scrapers.scraper_yapo.pilot import _select_page_depth_balanced, _selected_page_depth_counts
    rows = [{"listing_id": str(200000 + i), "page_number": 1 + i % 4} for i in range(14)]
    selected = _select_page_depth_balanced(rows, 9, seed="fallback-depth")
    counts = _selected_page_depth_counts(selected)
    assert len(selected) == 9
    assert counts["first_pages"] and counts["intermediate_pages"]
    assert "deep_pages" not in counts


def test_saved_pilot_audit_uses_only_supplied_mongo_history_and_reports_filter_counts():
    from copy import deepcopy
    from scrapers.scraper_yapo.audit_uncertain_profiles import audit_profiles
    detail = {
        **_ad(), "title": "Casa con patio", "comuna": "Maipú", "operation": "venta",
        "property_type": "casa", "publicador_visible": "Vendedor Particular",
        "description": "Casa luminosa y amplia.",
    }
    record = {
        "listing_id": "12345678", "seller_profile_id": "12345", "html_validation_status": "OK",
        "classification": {"state": "INCIERTO", "classification_filter": "3_TITLE_DESCRIPTION_AND_CONTEXT"},
        "details": deepcopy(detail),
    }
    history = [{
        "listing_id": "12345679", "seller_profile_id": "12345", "title": "Departamento céntrico",
        "comuna": "Santiago", "operation": "arriendo", "property_type": "departamento",
        "observed_at": datetime.now(timezone.utc).isoformat(),
    }]
    summary, rows = audit_profiles(
        [record], publisher_history_by_profile={"12345": history},
        publisher_history_metrics={"status": "completed_read_only_find", "profiles": 1, "writes": 0},
    )
    assert rows[0]["after"] == "CORREDOR_PROBABLE"
    assert rows[0]["classification_filter"] == "1_MULTIPLE_PUBLISHER_ADS"
    assert summary["classification_counts_by_filter_before"]["3_TITLE_DESCRIPTION_AND_CONTEXT"]["INCIERTO"] == 1
    assert summary["classification_counts_by_filter_after"]["1_MULTIPLE_PUBLISHER_ADS"]["CORREDOR_PROBABLE"] == 1
    assert summary["publisher_history_metrics"]["writes"] == 0


def test_two_ads_in_same_commune_are_sufficient_for_operational_rule():
    ad = _ad()
    rows = ad["publisher_profile_context"]["observed_listings"][:2]
    rows[1]["comuna"] = rows[0]["comuna"]
    ad["publisher_profile_context"]["observed_listings"] = rows
    result = classify_yapo_listing(ad)
    assert result["state"] == "CORREDOR_PROBABLE"
    assert result["classification_filter"] == "1_MULTIPLE_PUBLISHER_ADS"
    assert result["commercial_route"] == "CANJE_POTENCIAL"
    assert result["confidence"] is None


def test_one_profile_ad_does_not_prove_owner():
    ad = _ad()
    ad["publisher_profile_context"]["observed_listings"] = ad["publisher_profile_context"]["observed_listings"][:1]
    result = classify_yapo_listing(ad)
    assert result["state"] == "INCIERTO"


def test_verified_seller_rail_is_sufficient_without_profile_page():
    ad = {
        "listing_id": "12345678", "publicador_visible": "Persona Particular",
        "title": "Casa con patio", "comuna": "Maipú",
        "publisher_field_provenance": {"publicador_visible": {"status": "confirmed", "relationship": "publisher", "source": "listing"}},
        "publisher_more_ads": {
            "status": "extracted", "publisher_name": "Persona Particular",
            "listing_ids": ["12345679"], "real_estate_listing_ids": ["12345679"],
            "real_estate_listing_cards": [{"listing_id": "12345679", "title": "Departamento céntrico", "comuna": "Santiago"}],
        },
    }
    result = classify_yapo_listing(ad)
    assert result["state"] == "CORREDOR_PROBABLE"
    assert result["classification_filter"] == "1_MULTIPLE_PUBLISHER_ADS"
    ad["publisher_more_ads"]["publisher_name"] = "Otra Persona"
    assert classify_yapo_listing(ad)["state"] == "INCIERTO"


def test_title_description_owner_fallback_without_multiple_ads():
    result = classify_yapo_listing({"listing_id": "12345678", "description": "Soy el propietario de esta casa."})
    assert result["state"] == "DUEÑO_PROBABLE"
    assert result["classification_filter"] == "3_TITLE_DESCRIPTION_AND_CONTEXT"
    assert result["commercial_route"] == "CAPTACION_POTENCIAL"

def test_history_identifies_multiple_distinct_properties_without_live_profile():
    ad = {
        "listing_id": "12345678", "seller_profile_id": "12345",
        "title": "Casa con patio", "comuna": "Maipú",
        "publisher_history": [{
            "listing_id": "12345679", "seller_profile_id": "12345",
            "title": "Departamento céntrico", "comuna": "Santiago",
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }],
    }
    result = classify_yapo_listing(ad)
    assert result["state"] == "CORREDOR_PROBABLE"
    assert result["classification_filter"] == "1_MULTIPLE_PUBLISHER_ADS"
    assert result["commercial_route"] == "CANJE_POTENCIAL"


@pytest.mark.parametrize("case", ["same_property", "other_profile", "expired", "missing_timestamp"])
def test_history_does_not_promote_unreliable_evidence(case):
    ad = {
        "listing_id": "12345678", "seller_profile_id": "12345",
        "title": "Casa con patio", "comuna": "Maipú",
        "publisher_history": [{
            "listing_id": "12345679", "seller_profile_id": "12345",
            "title": "Departamento céntrico", "comuna": "Santiago",
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }],
    }
    row = ad["publisher_history"][0]
    if case == "same_property":
        row.update(title=ad["title"], comuna=ad["comuna"])
    elif case == "other_profile":
        row["seller_profile_id"] = "99999"
    elif case == "expired":
        row["observed_at"] = "2020-01-01T00:00:00+00:00"
    else:
        row.pop("observed_at")
    assert classify_yapo_listing(ad)["state"] == "INCIERTO"


def test_batch_republication_does_not_trigger_multiple_ads():
    from scrapers.scraper_yapo.classifier_rules import classify_yapo_batch
    first = {"listing_id": "12345678", "seller_profile_id": "12345", "title": "Casa con patio", "comuna": "Maipú"}
    second = {**first, "listing_id": "12345679"}
    results = classify_yapo_batch([first, second])
    assert all(row["state"] == "INCIERTO" for row in results)


def test_rental_owner_declaration_is_supported():
    result = classify_yapo_listing({"listing_id": "12345678", "description": "Arriendo mi departamento."})
    assert result["state"] == "DUEÑO_PROBABLE"


def test_uncertain_owner_signals_prioritize_review_without_confirming_ownership():
    result = classify_yapo_listing({"listing_id": "12345678", "description": "Casa en venta. Corredores abstenerse."})
    assert result["state"] == "INCIERTO"
    assert result["review_priority"] == "TENDENCIA_PROPIETARIO"

def test_mongo_history_uses_read_only_projection_and_filters_stale_records(monkeypatch):
    from scrapers.scraper_yapo.mongo_store import MongoStore
    now = datetime.now(timezone.utc)
    class Cursor(list):
        def limit(self, value):
            assert value == 10000
            return self
    class Collection:
        def find(self, query, projection):
            assert query["seller_profile_id"] == {"$in": ["12345"]}
            assert query["html_validation_status"] == "OK"
            assert "classification" not in projection
            return Cursor([
                {"seller_profile_id": "12345", "listing_id": "12345678",
                 "title": "Casa", "comuna": "Maipú", "processed_at": now},
                {"seller_profile_id": "12345", "listing_id": "12345679",
                 "title": "Depto", "comuna": "Santiago", "processed_at": "2020-01-01T00:00:00+00:00"},
                {"seller_profile_id": "99999", "listing_id": "12345680",
                 "title": "Otro", "comuna": "Santiago", "processed_at": now},
            ])
    monkeypatch.setattr(MongoStore, "collection", lambda self: Collection())
    result = MongoStore(SimpleNamespace()).publisher_history_batch(["12345"])
    assert [row["listing_id"] for row in result["12345"]] == ["12345678"]


def test_rail_republication_with_matching_metadata_is_not_multiple_properties():
    ad = {
        "listing_id": "12345678", "publicador_visible": "Persona Particular",
        "title": "Casa con patio", "comuna": "Maipú",
        "publisher_field_provenance": {"publicador_visible": {"status": "confirmed", "relationship": "publisher", "source": "listing"}},
        "publisher_more_ads": {
            "status": "extracted", "publisher_name": "Persona Particular",
            "listing_ids": ["12345679"], "real_estate_listing_ids": ["12345679"],
            "real_estate_listing_cards": [{"listing_id": "12345679", "title": "Casa con patio", "comuna": "Maipú"}],
        },
    }
    assert classify_yapo_listing(ad)["state"] == "INCIERTO"


def test_missing_card_metadata_is_not_evidence_of_distinct_property():
    from scrapers.scraper_yapo.classifier_rules import _confirmed_distinct_property, classify_yapo_batch
    assert not _confirmed_distinct_property({"title": "Casa", "comuna": "Maipú"}, {})
    a = {"listing_id": "12345678", "seller_profile_id": "12345", "description": "Soy el propietario."}
    b = {"listing_id": "12345679", "seller_profile_id": "12345"}
    results = classify_yapo_batch([a, b])
    assert all(result.get("classification_filter") != "1_MULTIPLE_PUBLISHER_ADS" for result in results)
