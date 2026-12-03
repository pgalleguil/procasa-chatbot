from __future__ import annotations

import pytest

from scrapers.scraper_yapo import config as config_module
from scrapers.scraper_yapo import publisher_profile


def test_remote_profile_lookup_defaults_off_and_keeps_local_profile_grouping(monkeypatch):
    monkeypatch.delenv("YAPO_PROFILE_LOOKUP_ENABLED", raising=False)
    config = config_module.AppConfig()
    assert config.yapo_profile_lookup_enabled is False

    def forbid_remote(*args, **kwargs):
        pytest.fail("El enriquecimiento local no debe consultar perfiles remotos por defecto")

    monkeypatch.setattr(publisher_profile, "fetch_publisher_profile_history", forbid_remote)
    rows = [
        {"listing_id": "30000001", "seller_profile_id": "12345678"},
        {"listing_id": "30000002", "seller_profile_id": "12345678"},
    ]

    result = publisher_profile.enrich_batch_publisher_profiles(rows, config, batch_id="pilot")

    assert result["mode"] == "disabled_by_default"
    assert result["profile_lookup_enabled"] is False
    assert result["distinct_seller_profile_ids"] == 1
    assert result["profile_requests_attempted"] == 0
    context = rows[0]["publisher_profile_context"]
    assert context["profile_status"] == "NO_VERIFICADO"
    assert context["profile_reason"] == "profile_lookup_disabled"
    assert context["local_batch_distinct_listing_count"] == 2
    assert context["local_batch_listing_ids"] == ["30000001", "30000002"]


def test_remote_profile_lookup_requires_explicit_true_opt_in(monkeypatch):
    monkeypatch.setenv("YAPO_PROFILE_LOOKUP_ENABLED", "1")
    assert config_module.AppConfig().yapo_profile_lookup_enabled is True
