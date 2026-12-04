"""Offline tests: no portal, MongoDB, proxy or IA calls."""
import json
import re
import threading
from urllib.parse import parse_qs, urlsplit

import pytest

from scrapers.scraper_yapo import web_local as web
from scrapers.scraper_yapo.downloader import validate_search_html, _response_denial_reason
from scrapers.scraper_yapo.discovery import _challenge_reason_from_response
from scrapers.scraper_yapo.local_recovery import scope_key
from scrapers.scraper_yapo.pilot import _portal_block_reason


def body(**updates):
    return {
        "region": "region-maule", "communes": ["Talca"], "operation": "venta",
        "property_type": "casa", "currency": "CLP", "price_min": "70000000",
        "price_max": "400000000", "detail_filters": {}, "workers": 1,
        "dry_run": True, "authorized": True, "use_ai": False,
        **updates,
    }


def test_all_static_show_destinations_exist():
    html = (web.UI / "index.html").read_text(encoding="utf-8")
    js = (web.UI / "app.js").read_text(encoding="utf-8")
    ids = set(re.findall(r'\bid="([^"]+)"', html))
    destinations = set(re.findall(r'\bshow\("([^"]+)"', js))
    loop = re.search(r'for\(const key of \[(.*?)\]\)show\(key', js)
    assert loop
    destinations.update(re.findall(r'"([^"]+)"', loop.group(1)))
    assert "done" in destinations
    assert destinations <= ids
    assert "Error de comunicación con la API local:" in js
    assert "Error de interfaz:" in js
    assert "Servidor local no disponible:" not in js


def test_exact_talca_clp_preview_and_cli(tmp_path):
    preview = web.preview_request(body())
    search, batch, resume, dry, *_ = web.parse_request(body())
    url = preview["urls"][0]
    assert urlsplit(url).path.endswith("/region-maule-talca")
    assert parse_qs(urlsplit(url).query)["q"] == ["f_currency.CLP|f_price.70000000-400000000"]
    assert preview["scope"]["price_currency"] == "CLP"
    command = web.build_command(search, batch, resume, dry, tmp_path / "stop")
    for flag, expected in [("--moneda", "CLP"), ("--precio-min", "70000000"),
                           ("--precio-max", "400000000"), ("--workers", "1")]:
        assert command[command.index(flag) + 1] == expected
    assert "--use-ai" not in command


def test_incomplete_discovery_is_never_resumable(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "REPORTS", tmp_path)
    monkeypatch.setattr(web, "HISTORY", tmp_path / "history.json")
    batch = "test_incomplete"
    request = body(resume=True, batch_id=batch)
    search, *_ = web.parse_request(request)
    prefix = tmp_path / ("yapo_operational_" + batch)
    prefix.with_name(prefix.name + "_manifest.json").write_text(
        json.dumps({"batch_id": batch, "scope": scope_key(search)}), encoding="utf-8")
    prefix.with_name(prefix.name + "_summary.json").write_text(
        json.dumps({"batch_id": batch, "pagination_complete": False}), encoding="utf-8")
    prefix.with_name(prefix.name + "_checkpoint.jsonl").touch()
    (tmp_path / ("yapo_search_" + batch + "_records.json")).write_text("[]")
    jobs = web.Jobs()
    jobs.history = [{"batch_id": batch, "status": "incomplete", "dry_run": True,
                     "filters": body()}]
    monkeypatch.setattr(web.subprocess, "Popen",
                        lambda *a, **k: pytest.fail("subprocess must not start"))
    assert jobs.history_with_resume()[0]["resume_allowed"] is False
    with pytest.raises(ValueError, match="no se puede reanudar"):
        jobs.start(request)
    assert jobs.process is None
    assert not list(tmp_path.glob("*.stop"))


def test_exclusive_listener_and_reuse_same_installation(monkeypatch):
    jobs = web.Jobs()
    with web.ExclusiveLocalServer(("127.0.0.1", 0), web.handler(jobs, "test", 0)) as first:
        port = first.server_address[1]
        first.RequestHandlerClass = web.handler(jobs, "test", port)
        with pytest.raises(OSError):
            web.ExclusiveLocalServer(("127.0.0.1", port), web.handler(jobs, "other", port))
        worker = threading.Thread(target=first.serve_forever, daemon=True)
        worker.start()
        try:
            assert web.existing_instance_matches("http://127.0.0.1:" + str(port))
            assert web.main(["--port", str(port), "--no-browser"]) == 0
        finally:
            first.shutdown()
            worker.join(timeout=3)


def test_http_200_challenge_even_with_fake_link_inside_script():
    url = web.preview_request(body())["urls"][0]
    html = """<!doctype html><html><head><title>Yapo</title>
    <script src="/cdn-cgi/challenge-platform/orchestrate/chl_page/v1"></script>
    <script>const captcha = '<a href="/bienes-raices-venta-de-propiedades-casas/foo/12345678">x</a>';</script>
    </head><body><div>Please complete the check before continuing.</div></body></html>"""
    assert validate_search_html(html)["status"] == "BLOCKED"
    headers = {"server": "cloudflare", "cf-ray": "test", "content-type": "text/html"}
    assert _challenge_reason_from_response(200, headers, html.encode(), url=url) == "HTTP_200_CHALLENGE"
    response = type("Response", (), {"headers": headers, "url": url})()
    assert _response_denial_reason(200, response, html, url=url) == "HTTP_200_CHALLENGE"
    assert _portal_block_reason("YAPO_BLOCKED: HTTP_200_CHALLENGE") == "HTTP_200_CHALLENGE"


@pytest.mark.parametrize("results", ["No hay resultados", '<a href="/bienes-raices-venta-de-propiedades-casas/foo/12345678">Casa</a>'])
def test_normal_search_cloudflare_script_is_not_challenge(results):
    url = web.preview_request(body())["urls"][0]
    html = ('<!doctype html><html><head><title>Casas en Talca</title>'
            f'<link rel="canonical" href="{url}">'
            '<script src="/cdn-cgi/challenge-platform/scripts/jsd/main.js"></script>'
            '<script>const captcha = false;</script></head><body><main>'
            + results + '</main></body></html>')
    assert validate_search_html(html)["status"] == "OK"


def test_discovery_stops_after_first_http_200_challenge(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scrapers.scraper_yapo import discovery
    from scrapers.scraper_yapo.downloader import DownloadResult
    from scrapers.scraper_yapo.request_control import ProxyRequestController

    url = web.preview_request(body())["urls"][0]
    html = """<!doctype html><html><head><title>Yapo</title>
    <script src="/cdn-cgi/challenge-platform/orchestrate/chl_page/v1"></script>
    <script>const captcha = '<a href="/bienes-raices-venta-de-propiedades-casas/foo/12345678">x</a>';</script>
    </head><body><div>Please complete the check before continuing.</div></body></html>"""
    calls = []

    def fake_download(current, *args, **kwargs):
        calls.append(current)
        # Simulate the old downloader returning OK despite the interstitial.
        return DownloadResult(current, html, 200, "requests_proxy", tmp_path / "response.html",
                              "OK", "valid_html")

    monkeypatch.setattr(discovery, "download_html", fake_download)
    config = SimpleNamespace(ensure_layout=lambda: None)
    controller = ProxyRequestController(min_interval_seconds=5, max_in_flight=1)
    report = {}
    records = discovery.discover_listing_urls(
        [url, url.replace("talca", "curico")], batch_id="challenge_test",
        config=config, proxy_manager=object(), request_controller=controller, report=report,
    )
    assert records == []
    assert len(calls) == 1
    assert controller.stopped
    assert controller.stop_reason == "HTTP_200_CHALLENGE"
    assert report["pagination_complete"] is False
    assert report["pages"][0]["status"] == "blocked"
    assert "YAPO_BLOCKED: HTTP_200_CHALLENGE" in report["errors"]
