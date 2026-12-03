from __future__ import annotations

import asyncio

import pytest

from scrapers.scraper_yapo import scraping_yapo_proxys_yapo as legacy
from scrapers.scraper_yapo import extract_yapo_contact_phone as contacts
from scrapers.scraper_yapo.visual_watermark_detector import _download_image


def test_legacy_scraper_live_http_and_playwright_are_fail_closed():
    with pytest.raises(RuntimeError, match="YAPO_SHARED_REQUEST_CONTROLLER_REQUIRED"):
        legacy._fetch_http("https://www.yapo.cl/searchresult/test", legacy.ScraperConfig())
    with pytest.raises(RuntimeError, match="YAPO_SHARED_REQUEST_CONTROLLER_REQUIRED"):
        asyncio.run(legacy._fetch_playwright("https://www.yapo.cl/searchresult/test"))


def test_contact_utility_direct_http_and_playwright_paths_are_fail_closed():
    result = contacts._fetch_data_contact("https://www.yapo.cl/test-contact")
    assert result["success"] is False
    assert result["error"] == "YAPO_SHARED_REQUEST_CONTROLLER_REQUIRED"

    result = contacts._extract_via_playwright("https://www.yapo.cl/ad/12345678")
    assert result["success"] is False
    assert result["error"] == "YAPO_SHARED_REQUEST_CONTROLLER_REQUIRED"

    with pytest.raises(RuntimeError, match="YAPO_SHARED_REQUEST_CONTROLLER_REQUIRED"):
        contacts.YapoShowPhoneRevealer("http://proxy.invalid:9000")


def test_contact_form_submission_is_disabled_without_network_activity():
    result = contacts._extract_via_form_submission("https://www.yapo.cl/ad/12345678")
    assert result == {
        "success": False,
        "error": "CONTACT_FORM_SUBMISSION_DISABLED",
        "phone": "",
    }


def test_legacy_watermark_detector_does_not_fetch_portal_images_directly():
    image, error = _download_image("https://img.yapo.cl/property.jpg", timeout=1)
    assert image == b""
    assert error == "YAPO_SHARED_REQUEST_CONTROLLER_REQUIRED"
