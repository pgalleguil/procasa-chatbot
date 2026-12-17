import asyncio

import httpx

from chatbot.office_session_health import probe, record


def test_probe():
    async def run():
        for code, payload, expected in (
            (200, {"status": "connected"}, "connected"),
            (200, {"data": {"status": "disconnected"}}, "disconnected"),
            (503, {}, "unavailable"),
        ):
            def handler(req):
                assert req.headers["authorization"] == "Bearer test"
                return httpx.Response(code, json=payload)
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                assert await probe(client, "https://example.org/status", "test") == expected
    asyncio.run(run())


def test_state_and_sensitive_values(caplog):
    state = {}
    record(state, "CONNECTED", "poll")
    record(state, "need_scan", "webhook")
    assert state["last_connected_at"] and state["status"] == "need_scan"
    record(state, "private-value", "webhook")
    assert state["status"] == "unknown"
    assert "private-value" not in caplog.text + str(state)
