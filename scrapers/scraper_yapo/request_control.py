"""Central, fail-closed pacing and telemetry for Yapo proxy requests.

The controller is shared by Playwright discovery and Requests detail downloads.
It controls request start rate and in-flight proxy traffic independently of the
number of local worker threads. Its event log deliberately excludes credentials,
query strings, cookies, and arbitrary response headers.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit


BLOCKING_HTTP_STATUSES = frozenset({401, 403, 407, 429, 451})
SAFE_RESPONSE_HEADERS = frozenset({
    "server", "cf-ray", "cf-mitigated", "via", "retry-after", "content-type",
})


class ProxyRequestsStopped(RuntimeError):
    """Raised when a global stop prevents an unsent proxy request."""

    def __init__(self, reason: str = "GLOBAL_STOP") -> None:
        self.reason = reason
        super().__init__(f"YAPO_PROXY_STOPPED: {reason}")


class _RequestAcquireCancelled(RuntimeError):
    """Internal cancellation signal for an async waiter in the thread pool."""


@dataclass(frozen=True, slots=True)
class RequestLease:
    request_id: int
    source: str
    url: str
    method: str
    resource_type: str
    worker: str
    request_bytes: int
    started_at_utc: str
    started_monotonic: float


def _safe_target(url: str) -> tuple[str, str, str]:
    try:
        parsed = urlsplit(str(url or ""))
        host = (parsed.hostname or "").lower()
        path = parsed.path or "/"
        fingerprint = hashlib.sha256(f"{host}{path}".encode("utf-8")).hexdigest()[:16]
        return host, path[:300], fingerprint
    except Exception:
        fingerprint = hashlib.sha256(str(url or "").encode("utf-8")).hexdigest()[:16]
        return "", "", fingerprint


def _safe_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, value in (headers or {}).items():
        normalized = str(key or "").strip().lower()
        if normalized not in SAFE_RESPONSE_HEADERS:
            continue
        safe_value = " ".join(str(value or "").split())[:200]
        if safe_value:
            result[normalized] = safe_value
    return result


class ProxyRequestController:
    """Rate-limit all outbound proxy traffic and stop it globally on denial.

    Local parsing workers remain separate: callers may keep four local parsers
    while this controller currently pins portal traffic to a
    single in-flight request and the configured start interval. Raise the
    in-flight limit only after provider and portal limits are verified.
    """

    def __init__(
        self,
        *,
        min_interval_seconds: float = 5.0,
        max_in_flight: int = 1,
        event_log_path: Path | None = None,
        clock: Any = time.monotonic,
    ) -> None:
        if isinstance(min_interval_seconds, bool) or float(min_interval_seconds) < 0:
            raise ValueError("YAPO_PROXY_MIN_INTERVAL_SECONDS debe ser >= 0.")
        if isinstance(max_in_flight, bool) or not isinstance(max_in_flight, int) or max_in_flight < 1:
            raise ValueError("YAPO_PROXY_MAX_IN_FLIGHT debe ser un entero >= 1.")
        if max_in_flight != 1:
            raise ValueError("YAPO_PROXY_MAX_IN_FLIGHT está fijado en 1 hasta verificar límites autorizados.")
        self.min_interval_seconds = float(min_interval_seconds)
        self.max_in_flight = max_in_flight
        self.event_log_path = Path(event_log_path) if event_log_path else None
        self._clock = clock
        self._condition = threading.Condition(threading.Lock())
        self._stopped_reason = ""
        self._next_id = 1
        self._last_started: float | None = None
        self._active: dict[int, RequestLease] = {}
        self._completed_ids: set[int] = set()
        self._events: list[dict[str, Any]] = []
        self._session_lock = threading.Lock()
        self._http_sessions: dict[int, Any] = {}
        self._metrics: dict[str, int] = {
            "request_attempts": 0,
            "transport_handoffs": 0,
            "responses_received": 0,
            "transport_failures": 0,
            "blocked_responses": 0,
            "requests_rejected_after_stop": 0,
            "requests_cancelled_before_send": 0,
            "locally_blocked_resources": 0,
            "locally_fulfilled_resources": 0,
            "playwright_internal_events": 0,
            "response_bytes_reported": 0,
            "request_bytes_reported": 0,
            "peak_in_flight": 0,
        }
        if self.event_log_path:
            self.event_log_path.parent.mkdir(parents=True, exist_ok=True)
            self.event_log_path.write_text("", encoding="utf-8")

    @property
    def stopped(self) -> bool:
        with self._condition:
            return bool(self._stopped_reason)

    @property
    def stop_reason(self) -> str:
        with self._condition:
            return self._stopped_reason

    def _emit_locked(self, event: dict[str, Any]) -> None:
        self._events.append(event)
        if self.event_log_path:
            with self.event_log_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")

    def _base_event(self, event: str, source: str, url: str, **extra: Any) -> dict[str, Any]:
        host, path, fingerprint = _safe_target(url)
        return {
            "event": event,
            "source": source,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "host": host,
            "path": path,
            "url_fingerprint": fingerprint,
            **extra,
        }

    def acquire(
        self,
        source: str,
        url: str,
        *,
        method: str = "GET",
        resource_type: str = "document",
        worker: str = "",
        request_bytes: int = 0,
        _cancel_event: threading.Event | None = None,
    ) -> RequestLease:
        """Wait for a shared start-rate slot and in-flight permit."""
        with self._condition:
            while True:
                if _cancel_event is not None and _cancel_event.is_set():
                    self._metrics["requests_cancelled_before_send"] += 1
                    self._emit_locked(self._base_event(
                        "request_cancelled_before_send", source, url,
                        method=method, resource_type=resource_type, worker=worker,
                        active_workers=len(self._active),
                    ))
                    raise _RequestAcquireCancelled()
                if self._stopped_reason:
                    self._metrics["requests_rejected_after_stop"] += 1
                    self._emit_locked(self._base_event(
                        "request_rejected", source, url, method=method,
                        resource_type=resource_type, worker=worker,
                        reason=self._stopped_reason,
                        active_workers=len(self._active),
                    ))
                    raise ProxyRequestsStopped(self._stopped_reason)
                now = self._clock()
                interval_remaining = 0.0
                if self._last_started is not None:
                    interval_remaining = max(
                        0.0,
                        self.min_interval_seconds - (now - self._last_started),
                    )
                capacity_available = len(self._active) < self.max_in_flight
                if capacity_available and interval_remaining <= 0:
                    request_id = self._next_id
                    self._next_id += 1
                    lease = RequestLease(
                        request_id=request_id,
                        source=source,
                        url=url,
                        method=method.upper(),
                        resource_type=resource_type,
                        worker=worker or threading.current_thread().name,
                        request_bytes=max(0, int(request_bytes or 0)),
                        started_at_utc=datetime.now(timezone.utc).isoformat(),
                        started_monotonic=now,
                    )
                    self._active[request_id] = lease
                    self._last_started = now
                    self._metrics["request_attempts"] += 1
                    self._metrics["request_bytes_reported"] += lease.request_bytes
                    self._metrics["peak_in_flight"] = max(
                        self._metrics["peak_in_flight"], len(self._active)
                    )
                    self._emit_locked(self._base_event(
                        "request_permit_granted", source, url,
                        request_id=request_id, method=lease.method,
                        resource_type=resource_type, worker=lease.worker,
                        request_bytes_reported=lease.request_bytes,
                        active_workers=len(self._active),
                    ))
                    return lease
                # Periodic wakeups let an asynchronously cancelled waiter
                # release its thread-pool worker even when capacity is busy.
                wait_seconds = min(interval_remaining, 0.25) if interval_remaining > 0 else 0.25
                self._condition.wait(wait_seconds)

    async def acquire_async(self, source: str, url: str, **kwargs: Any) -> RequestLease:
        """Async bridge for Playwright so its event loop is never sleep-blocked."""
        cancel_event = threading.Event()
        worker = asyncio.create_task(asyncio.to_thread(
            self.acquire, source, url, _cancel_event=cancel_event, **kwargs,
        ))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancel_event.set()
            with self._condition:
                self._condition.notify_all()
            try:
                lease = await asyncio.shield(worker)
            except _RequestAcquireCancelled:
                lease = None
            if lease is not None:
                # Cancellation raced with permit grant. No route was handed
                # to Playwright, so return the permit as a local failure.
                self.complete(lease, error_type="async_wait_cancelled_before_send")
            raise

    def http_session(self, factory: Any) -> Any:
        """Reuse one Requests session per worker and disable ambient proxies."""
        thread_id = threading.get_ident()
        with self._session_lock:
            session = self._http_sessions.get(thread_id)
            if session is None:
                session = factory()
                session.trust_env = False
                self._http_sessions[thread_id] = session
            return session

    def close_http_sessions(self) -> None:
        """Close pooled sessions after all request workers have joined."""
        with self._session_lock:
            sessions = list(self._http_sessions.values())
            self._http_sessions.clear()
        for session in sessions:
            try:
                session.close()
            except Exception:
                pass

    def complete(
        self,
        lease: RequestLease,
        *,
        status_code: int | None = None,
        response_headers: Mapping[str, Any] | None = None,
        response_bytes: int | None = None,
        error_type: str = "",
        denial_reason: str = "",
    ) -> None:
        with self._condition:
            if lease.request_id in self._completed_ids:
                return
            self._completed_ids.add(lease.request_id)
            self._active.pop(lease.request_id, None)
            duration_ms = max(0, round((self._clock() - lease.started_monotonic) * 1000))
            if status_code is not None:
                self._metrics["responses_received"] += 1
                if response_bytes is not None and response_bytes >= 0:
                    self._metrics["response_bytes_reported"] += int(response_bytes)
            else:
                self._metrics["transport_failures"] += 1
            normalized_headers = {
                str(key or "").strip().lower(): str(value or "").strip().lower()
                for key, value in (response_headers or {}).items()
            }
            challenge_header = normalized_headers.get("cf-mitigated") == "challenge"
            is_blocked = status_code in BLOCKING_HTTP_STATUSES or challenge_header or bool(denial_reason)
            had_global_stop = bool(self._stopped_reason)
            if is_blocked:
                self._metrics["blocked_responses"] += 1
                if not self._stopped_reason:
                    self._stopped_reason = str(denial_reason or (
                        "CF_MITIGATED_CHALLENGE" if challenge_header and status_code not in BLOCKING_HTTP_STATUSES
                        else f"HTTP_{status_code}"
                    ))[:80]
            event = self._base_event(
                "response_blocked" if is_blocked else ("response_received" if status_code is not None else "transport_error"),
                lease.source, lease.url,
                request_id=lease.request_id, method=lease.method,
                resource_type=lease.resource_type, worker=lease.worker,
                status_code=status_code, duration_ms=duration_ms,
                response_headers=_safe_headers(response_headers),
                response_bytes_reported=response_bytes,
                denial_reason=(str(denial_reason or self._stopped_reason) if is_blocked else None),
                error_type=error_type or None,
                active_workers=len(self._active),
            )
            self._emit_locked(event)
            if is_blocked and not had_global_stop:
                self._emit_locked(self._base_event(
                    "global_stop", lease.source, lease.url,
                    reason=self._stopped_reason, request_id=lease.request_id,
                    active_workers=len(self._active),
                ))
            self._condition.notify_all()

    def mark_transport_handoff(self, lease: RequestLease, *, transport: str) -> None:
        """Record that a permitted request was handed to the network client.

        A transport handoff is not proof that bytes reached the proxy; a later
        response or transport error is the observable outcome.
        """
        with self._condition:
            if lease.request_id not in self._active or lease.request_id in self._completed_ids:
                return
            self._metrics["transport_handoffs"] += 1
            self._emit_locked(self._base_event(
                "request_transport_handoff", lease.source, lease.url,
                request_id=lease.request_id, transport=str(transport)[:40],
                method=lease.method, resource_type=lease.resource_type,
                worker=lease.worker, active_workers=len(self._active),
            ))

    def stop(self, reason: str, *, source: str = "controller", url: str = "") -> None:
        with self._condition:
            if not self._stopped_reason:
                self._stopped_reason = str(reason or "GLOBAL_STOP")[:80]
                self._emit_locked(self._base_event(
                    "global_stop", source, url, reason=self._stopped_reason,
                    active_workers=len(self._active),
                ))
            self._condition.notify_all()

    def record_local_block(
        self,
        source: str,
        url: str,
        *,
        reason: str,
        resource_type: str = "",
        worker: str = "",
    ) -> None:
        with self._condition:
            self._metrics["locally_blocked_resources"] += 1
            self._emit_locked(self._base_event(
                "resource_blocked_locally", source, url,
                reason=str(reason)[:80], resource_type=resource_type,
                worker=worker or threading.current_thread().name,
                active_workers=len(self._active),
            ))

    def record_local_fulfillment(
        self,
        source: str,
        url: str,
        *,
        reason: str,
        resource_type: str = "document",
        worker: str = "",
    ) -> None:
        with self._condition:
            self._metrics["locally_fulfilled_resources"] += 1
            self._emit_locked(self._base_event(
                "resource_fulfilled_locally", source, url,
                reason=str(reason)[:80], resource_type=resource_type,
                worker=worker or threading.current_thread().name,
                active_workers=len(self._active),
            ))

    def record_playwright_internal(self, url: str, *, method: str, resource_type: str) -> None:
        with self._condition:
            self._metrics["playwright_internal_events"] += 1
            self._emit_locked(self._base_event(
                "playwright_internal_event", "playwright", url,
                method=method, resource_type=resource_type,
                active_workers=len(self._active),
            ))

    def snapshot(self) -> dict[str, Any]:
        with self._condition:
            permits_by_source: dict[str, int] = {}
            responses_by_source: dict[str, int] = {}
            local_blocks_by_reason: dict[str, int] = {}
            for event in self._events:
                source = str(event.get("source") or "unknown")
                event_type = event.get("event")
                if event_type == "request_permit_granted":
                    permits_by_source[source] = permits_by_source.get(source, 0) + 1
                elif event_type in {"response_received", "response_blocked"}:
                    responses_by_source[source] = responses_by_source.get(source, 0) + 1
                elif event_type == "resource_blocked_locally":
                    reason = str(event.get("reason") or "unknown")
                    local_blocks_by_reason[reason] = local_blocks_by_reason.get(reason, 0) + 1
            return {
                "min_interval_seconds": self.min_interval_seconds,
                "max_in_flight": self.max_in_flight,
                "stopped": bool(self._stopped_reason),
                "stop_reason": self._stopped_reason,
                "active_requests": len(self._active),
                "metrics": dict(self._metrics),
                "requests_permitted_by_source": permits_by_source,
                "responses_received_by_source": responses_by_source,
                "locally_blocked_by_reason": local_blocks_by_reason,
                "event_count": len(self._events),
                "event_log_path": str(self.event_log_path) if self.event_log_path else "",
            }
