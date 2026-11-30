from types import SimpleNamespace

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
            "observed_listings": listings,
        },
    }


def test_diverse_exact_profile_is_probable_not_confirmed():
    result = classify_yapo_listing(_ad())
    assert result["state"] == "CORREDOR_PROBABLE"
    assert result["requires_review"] is True
    assert "PROFILE_DIVERSE_PROPERTY_ADS" in result["classification_rule_ids"]


def test_owner_claim_conflicting_with_profile_activity_remains_uncertain():
    ad = _ad()
    ad["listing_advertiser_type"] = "Propietario"
    result = classify_yapo_listing(ad)
    assert result["state"] == "INCIERTO"
    assert result["requires_review"] is True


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
        records, SimpleNamespace(yapo_profile_max_profiles=1), batch_id="test",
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
        records, SimpleNamespace(yapo_profile_max_profiles=2), batch_id="test",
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
        records, SimpleNamespace(yapo_profile_max_profiles=1), batch_id="test",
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
