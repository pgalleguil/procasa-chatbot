"""Monitor the office session independently of incoming traffic."""
import asyncio
import logging
from datetime import datetime, timezone

import httpx

log = logging.getLogger(__name__)


def record(state, status, source):
    value = str(status).strip().lower()
    if value not in {"connected", "connecting", "disconnected", "need_scan",
                     "need_passkey", "logged_out", "unavailable", "restricted"}:
        value = "unknown"
    now = datetime.now(timezone.utc).isoformat()
    changed = value != state.get("status")
    state.update(status=value, last_heartbeat=now, source=source)
    if value == "connected":
        state["last_connected_at"] = now
    if changed:
        state["since"] = now
        emit = log.info if value == "connected" else log.warning
        emit("[OFFICE_WA] status=%s source=%s", value, source)


async def probe(client, url, token):
    try:
        response = await client.get(url, headers={"Authorization": "Bearer " + token})
        response.raise_for_status()
        body = response.json()
        return body.get("status") or (body.get("data") or {}).get("status")
    except (httpx.HTTPError, ValueError, AttributeError):
        return "unavailable"


async def monitor(state, base, token):
    url = base.rstrip("/") + "/status"
    async with httpx.AsyncClient(timeout=8) as client:
        while True:
            previous = state.get("last_heartbeat")
            try:
                status = await probe(client, url, token)
                if previous == state.get("last_heartbeat"):
                    record(state, status, "poll")
            except Exception:
                log.exception("[OFFICE_WA] monitor failed")
            await asyncio.sleep(120)
