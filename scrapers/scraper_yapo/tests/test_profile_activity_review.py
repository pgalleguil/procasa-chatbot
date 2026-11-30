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
