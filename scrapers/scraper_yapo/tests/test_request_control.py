from __future__ import annotations

import json
import queue
import threading
import time
import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from scrapers.scraper_yapo.request_control import (
    ProxyRequestController,
    ProxyRequestsStopped,
)
from scrapers.scraper_yapo.diagnose_proxy import _safe_proxy_record


def test_active_config_keeps_one_network_request_and_four_local_parsers(monkeypatch):
    from scrapers.scraper_yapo.config import AppConfig

    monkeypatch.setenv("YAPO_PROXY_MAX_IN_FLIGHT", "4")
    monkeypatch.setenv("YAPO_LOCAL_PARSE_WORKERS", "1")
    config = AppConfig()
    assert config.yapo_proxy_max_in_flight == 1
    assert config.yapo_local_parse_workers == 4


def test_shared_rate_gate_keeps_four_workers_under_one_inflight_request():
    controller = ProxyRequestController(min_interval_seconds=0.02, max_in_flight=1)
    started: list[float] = []
    started_lock = threading.Lock()

    def request(index: int) -> None:
        lease = controller.acquire("requests_detail", f"https://www.yapo.cl/ad/{index}")
        with started_lock:
            started.append(lease.started_monotonic)
        time.sleep(0.005)
        controller.complete(lease, status_code=200, response_bytes=100)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(request, range(4)))

    assert len(started) == 4
    assert all((right - left) >= 0.015 for left, right in zip(sorted(started), sorted(started)[1:]))
    snapshot = controller.snapshot()
    assert snapshot["metrics"]["peak_in_flight"] == 1
    assert snapshot["metrics"]["responses_received"] == 4


@pytest.mark.parametrize(("status_code", "stop_reason"), [(403, "HTTP_403"), (429, "HTTP_429")])
def test_http_block_stops_all_waiting_workers_before_they_are_dispatched(status_code, stop_reason):
    controller = ProxyRequestController(min_interval_seconds=0, max_in_flight=1)
    first_started = threading.Event()
    finish_first = threading.Event()
    first_lease_queue: queue.Queue = queue.Queue()
    admitted: list[int] = []
    rejected: list[int] = []
    lock = threading.Lock()

    def request(index: int) -> None:
        try:
            lease = controller.acquire("requests_detail", f"https://www.yapo.cl/ad/{index}")
        except ProxyRequestsStopped:
            with lock:
                rejected.append(index)
            return
        with lock:
            admitted.append(index)
        first_lease_queue.put(lease)
        first_started.set()
        finish_first.wait(timeout=2)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(request, index) for index in range(4)]
        assert first_started.wait(timeout=1)
        time.sleep(0.03)
        first_lease = first_lease_queue.get(timeout=1)
        controller.complete(first_lease, status_code=status_code, response_headers={"CF-Ray": "ray-test"})
        finish_first.set()
        for future in futures:
            future.result(timeout=2)

    snapshot = controller.snapshot()
    assert len(admitted) == 1
    assert len(rejected) == 3
    assert snapshot["stopped"] is True
    assert snapshot["stop_reason"] == stop_reason
    assert snapshot["metrics"]["request_attempts"] == 1
    assert snapshot["metrics"]["blocked_responses"] == 1
    assert snapshot["metrics"]["requests_rejected_after_stop"] == 3


def test_event_log_keeps_safe_headers_and_redacts_credentials_and_query(tmp_path):
    event_path = tmp_path / "proxy-events.jsonl"
    controller = ProxyRequestController(event_log_path=event_path)
    url = "https://secret-user:secret-pass@yapo.cl/ad/12345678?private=query"
    lease = controller.acquire("requests_detail", url)
    controller.complete(
        lease,
        status_code=429,
        response_headers={
            "Server": "cloudflare",
            "CF-Ray": "abc123",
            "Via": "proxy-gateway",
            "Retry-After": "30",
            "Set-Cookie": "must-not-be-logged",
        },
        response_bytes=321,
    )
    lines = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    serialized = json.dumps(lines)
    assert "secret-user" not in serialized
    assert "secret-pass" not in serialized
    assert "private=query" not in serialized
    assert "must-not-be-logged" not in serialized
    response_event = next(event for event in lines if event["event"] == "response_blocked")
    assert response_event["response_headers"] == {
        "server": "cloudflare",
        "cf-ray": "abc123",
        "via": "proxy-gateway",
        "retry-after": "30",
    }
    assert response_event["duration_ms"] >= 0
    assert response_event["response_bytes_reported"] == 321


def test_config_validation_rejects_invalid_inflight_limit():
    with pytest.raises(ValueError):
        ProxyRequestController(max_in_flight=0)
    with pytest.raises(ValueError, match="fijado en 1"):
        ProxyRequestController(max_in_flight=2)


def test_cf_mitigated_challenge_header_stops_even_with_http_200():
    controller = ProxyRequestController(min_interval_seconds=0)
    lease = controller.acquire("requests_detail", "https://www.yapo.cl/ad/12345678")
    controller.mark_transport_handoff(lease, transport="requests.get")
    controller.complete(
        lease, status_code=200,
        response_headers={"Cf-Mitigated": "challenge", "Content-Type": "text/html"},
        response_bytes=400,
    )
    assert controller.stopped is True
    assert controller.stop_reason == "CF_MITIGATED_CHALLENGE"
    assert controller.snapshot()["metrics"]["transport_handoffs"] == 1
    assert controller.snapshot()["metrics"]["blocked_responses"] == 1
    with pytest.raises(ProxyRequestsStopped):
        controller.acquire("playwright_proxy", "https://www.yapo.cl/page/2")


def test_playwright_html_challenge_body_stops_and_is_recorded_as_denial():
    from scrapers.scraper_yapo.discovery import _challenge_reason_from_response

    body = (
        b"<!doctype html><html><head><title>Just a moment...</title></head>"
        b"<body><main>Verify you are human</main>"
        b"<script src='/cdn-cgi/challenge-platform/challenge.js'></script></body></html>"
        + b" " * 300
    )
    reason = _challenge_reason_from_response(200, {"Content-Type": "text/html"}, body)
    assert reason == "HTTP_200_CHALLENGE"
    controller = ProxyRequestController(min_interval_seconds=0)
    lease = controller.acquire("playwright_proxy", "https://www.yapo.cl/search")
    controller.complete(lease, status_code=200, response_bytes=len(body), denial_reason=reason)
    snapshot = controller.snapshot()
    assert snapshot["stopped"] is True
    assert snapshot["stop_reason"] == reason
    assert snapshot["metrics"]["blocked_responses"] == 1


def test_playwright_header_denial_stops_synchronously_before_completion_task():
    from collections import defaultdict, deque
    from scrapers.scraper_yapo.discovery import _CentralizedYapoClientPagination

    class Request:
        url = "https://www.yapo.cl/ad/12345678"
        method = "GET"
        resource_type = "document"

    class Response:
        status = 403
        headers = {"server": "cloudflare", "cf-ray": "ray-test"}
        url = Request.url
        request = Request()

        async def finished(self):
            return None

        async def body(self):
            return b"challenge"

    async def scenario():
        controller = ProxyRequestController(min_interval_seconds=0)
        navigator = object.__new__(_CentralizedYapoClientPagination)
        navigator._request_controller = controller
        navigator._pending_leases = defaultdict(deque)
        navigator._lease_lock = threading.Lock()
        lease = controller.acquire("playwright_proxy", Request.url)
        navigator._pending_leases[navigator._request_key(Request())].append(lease)

        navigator._schedule_response_completion(Response())
        assert controller.stopped is True
        assert controller.stop_reason == "HTTP_403"
        with pytest.raises(ProxyRequestsStopped):
            controller.acquire("playwright_proxy", "https://www.yapo.cl/searchresult/page/2")
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert controller.snapshot()["active_requests"] == 0

    asyncio.run(scenario())


def test_playwright_route_hands_off_through_controller_and_aborts_after_429():
    from collections import defaultdict, deque
    from scrapers.scraper_yapo.discovery import _CentralizedYapoClientPagination

    class Request:
        method = "GET"
        resource_type = "document"
        post_data_buffer = b""

        def __init__(self, url):
            self.url = url

        def is_navigation_request(self):
            return True

    class Route:
        def __init__(self, request):
            self.request = request
            self.continued = 0
            self.aborted = 0

        async def continue_(self):
            self.continued += 1

        async def abort(self):
            self.aborted += 1

    class Response:
        status = 429
        headers = {"retry-after": "60", "server": "cloudflare"}

        def __init__(self, request):
            self.request = request
            self.url = request.url

        async def finished(self):
            return None

        async def body(self):
            return b"too many requests"

    async def scenario():
        controller = ProxyRequestController(min_interval_seconds=0)
        navigator = object.__new__(_CentralizedYapoClientPagination)
        navigator._request_controller = controller
        navigator._pending_leases = defaultdict(deque)
        navigator._lease_lock = threading.Lock()
        navigator._initial_html_served = True
        navigator._start_url = "https://www.yapo.cl/searchresult/start"

        first = Route(Request("https://www.yapo.cl/searchresult/page/2"))
        await navigator._route_request(first)
        assert first.continued == 1
        assert first.aborted == 0
        metrics = controller.snapshot()["metrics"]
        assert metrics["request_attempts"] == 1
        assert metrics["transport_handoffs"] == 1

        navigator._schedule_response_completion(Response(first.request))
        assert controller.stopped is True
        assert controller.stop_reason == "HTTP_429"
        second = Route(Request("https://www.yapo.cl/searchresult/page/3"))
        await navigator._route_request(second)
        assert second.continued == 0
        assert second.aborted == 1
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert controller.snapshot()["active_requests"] == 0
        assert controller.snapshot()["metrics"]["requests_rejected_after_stop"] == 1

    asyncio.run(scenario())


def test_playwright_shutdown_releases_any_pending_request_leases():
    from collections import defaultdict, deque
    from scrapers.scraper_yapo.discovery import _CentralizedYapoClientPagination

    controller = ProxyRequestController(min_interval_seconds=0)
    navigator = object.__new__(_CentralizedYapoClientPagination)
    navigator._request_controller = controller
    navigator._pending_leases = defaultdict(deque)
    navigator._lease_lock = threading.Lock()
    lease = controller.acquire("playwright_proxy", "https://www.yapo.cl/ad/12345678")
    navigator._pending_leases[(lease.url, lease.method, lease.resource_type)].append(lease)

    navigator._release_pending_leases()
    assert controller.snapshot()["active_requests"] == 0
    assert controller.snapshot()["metrics"]["transport_failures"] == 1


def test_cancelled_async_waiter_releases_without_orphaning_a_permit():
    async def scenario():
        controller = ProxyRequestController(min_interval_seconds=0, max_in_flight=1)
        held = controller.acquire("requests_detail", "https://www.yapo.cl/ad/11111111")
        waiter = asyncio.create_task(
            controller.acquire_async("playwright_proxy", "https://www.yapo.cl/page/2")
        )
        await asyncio.sleep(0.03)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        controller.complete(held, status_code=200, response_bytes=10)
        assert controller.snapshot()["active_requests"] == 0
        assert controller.snapshot()["metrics"]["requests_cancelled_before_send"] == 1

    asyncio.run(scenario())


def test_proxy_diagnostic_reports_safe_endpoint_and_credential_source_only():
    record = _safe_proxy_record(
        "http://inline-user:inline-pass@lite.flashproxy.io:6969",
        1,
        "separate-user",
        "separate-pass",
    )
    serialized = json.dumps(record)
    assert record["endpoint_host"] == "lite.flashproxy.io"
    assert record["endpoint_port"] == 6969
    assert record["auth_source"] == "inline_uri"
    assert record["duplicate_credentials_match"] is False
    assert "inline-user" not in serialized
    assert "inline-pass" not in serialized
    assert "separate-user" not in serialized
    assert "separate-pass" not in serialized


def test_http_session_is_reused_per_worker_and_closed_at_batch_end():
    controller = ProxyRequestController()

    class Session:
        def __init__(self):
            self.trust_env = True
            self.closed = False

        def close(self):
            self.closed = True

    created: list[Session] = []

    def factory():
        session = Session()
        created.append(session)
        return session

    first = controller.http_session(factory)
    second = controller.http_session(factory)
    assert first is second
    assert first.trust_env is False
    controller.close_http_sessions()
    assert first.closed is True
