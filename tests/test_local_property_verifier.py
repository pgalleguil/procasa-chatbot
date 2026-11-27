from email.message import Message
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

from chatbot import local_property_verifier as verifier_module
from chatbot.local_property_verifier import LocalAnnouncementVerifier, _PageData, _price_observation


class FakeResponse:
    status = 200

    def __init__(self, url, body):
        self.url = url
        self.body = body.encode("utf-8")
        self.headers = Message()
        self.headers["Content-Type"] = "text/html; charset=utf-8"

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def geturl(self):
        return self.url

    def read(self, _size=-1):
        return self.body


class FakeOpener:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    def open(self, _request, timeout=None):
        self.calls += 1
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


def listing(url="https://www.yapo.cl/venta/123456"):
    return {"listing_key": "yapo:123456", "source_portal": "yapo", "source_type": "EXTERNAL",
            "canonical_url": url, "price_clp": 3_500_000, "price_currency": "CLP"}


def make_verifier(monkeypatch, tmp_path: Path, response):
    opener = FakeOpener(response)
    monkeypatch.setattr(verifier_module, "_safe_url", lambda *_args: True)
    monkeypatch.setattr(verifier_module, "_stable_ad_id",
                        lambda url, _portal: urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1])
    monkeypatch.setattr(verifier_module, "build_opener", lambda *_args: opener)
    checker = LocalAnnouncementVerifier(tmp_path / "checks.sqlite")
    monkeypatch.setattr(checker, "_policy_allows", lambda *_args: (True, "ROBOTS_ALLOWED", 1.0))
    monkeypatch.setattr(checker, "_sleep_for_host", lambda *_args: None)
    return checker, opener


def test_json_ld_decimal_price_is_not_multiplied_by_ten():
    page = _PageData()
    page.feed('<script type="application/ld+json">{"@type":"Product","offers":{"price":3500000.0,"priceCurrency":"CLP"}}</script>')
    assert _price_observation(page) == (3_500_000.0, "CLP")
    localized = _PageData()
    localized.feed("<p>Precio UF 3.500</p>")
    assert _price_observation(localized) == (3500.0, "UF")


def test_live_listing_checks_identity_price_photos_and_reuses_sqlite_cache(monkeypatch, tmp_path):
    page_url = "https://www.yapo.cl/venta/123456"
    body = ('<html><head><link rel="canonical" href="' + page_url + '"></head>'
            '<body><script type="application/ld+json">'
            '{"@type":"Product","offers":{"price":3500000.0,"priceCurrency":"CLP"}}'
            '</script><img src="https://images.example/house.jpg"></body></html>')
    checker, opener = make_verifier(monkeypatch, tmp_path, FakeResponse(page_url, body))
    first = checker.verify(listing())
    second = checker.verify(listing())
    assert first["status"] == "CURRENT"
    assert first["identity_verified"] is True
    assert first["price_status"] == "PRICE_MATCH"
    assert first["photos"] == ["https://images.example/house.jpg"]
    assert second["checked_at"] == first["checked_at"]
    assert opener.calls == 1


def test_deleted_redirected_blocked_and_connection_error_are_distinct(monkeypatch, tmp_path):
    removed, _ = make_verifier(monkeypatch, tmp_path / "removed",
        HTTPError("https://www.yapo.cl/venta/123456", 410, "gone", Message(), None))
    assert removed.verify(listing())["status"] == "REMOVED"

    redirected, _ = make_verifier(monkeypatch, tmp_path / "redirected",
        FakeResponse("https://www.yapo.cl/venta/987654", "<html><title>Publicación</title></html>"))
    assert redirected.verify(listing())["status"] == "LINK_MODIFIED"

    blocked, _ = make_verifier(monkeypatch, tmp_path / "blocked",
        HTTPError("https://www.yapo.cl/venta/123456", 403, "blocked", Message(), None))
    assert blocked.verify(listing())["status"] == "BLOCKED"

    failed, _ = make_verifier(monkeypatch, tmp_path / "failed", URLError("timed out"))
    result = failed.verify(listing())
    assert result["status"] == "CONNECTION_ERROR"
    assert result["detail"] == "CONNECTION_TIMEOUT"
