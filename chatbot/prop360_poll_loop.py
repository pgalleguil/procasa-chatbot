"""Prop360 poll loop — periodic ingestion of recent Convecta leads.

Runs every PROP360_POLL_INTERVAL_SECONDS. Each cycle:
  1. Logs into Prop360 (fresh session per cycle).
  2. Fetches leads from the last 72 hours (calendar-date API).
  3. Skips internal contacts and confirms prior processing against the ingest ledger.
  4. Delegates identity/dedup to ingest_lead_event (phone/email lookup on the
     `leads` collection), so WhatsApp/manual/Prop360 converge on one document.
  5. Enqueues HOT or non-HOT digest notifications via the canonical flow.

It is fully isolated from the chatbot, SLA and digest loops: an exception in
one cycle never stops the other workers.
"""
from __future__ import annotations

import asyncio
import logging
import os
import traceback
from datetime import datetime, timedelta, timezone

logger = logging.getLogger("prop360.poll")


def _feature_enabled() -> bool:
    return os.getenv("PROP360_POLL_ENABLED", "false").lower() == "true"


def _runtime_diag(enabled: bool | None = None) -> dict:
    """Snapshot for /health (background_tasks_status) + DB heartbeat."""
    if enabled is None:
        enabled = _feature_enabled()
    return {
        "enabled": enabled,
        "interval_seconds": _interval_seconds(),
        "window_hours": _window_hours(),
        "has_email": bool(os.getenv("PROP360_EMAIL")),
        "has_password": bool(os.getenv("PROP360_PASSWORD")),
    }


def _update_health_heartbeat(**extra) -> None:
    try:
        import webhook as _wh
        from chatbot.constants import CHILE_TZ
        st = getattr(_wh, "background_tasks_status", None)
        if st is None:
            return
        st.setdefault("prop360_poll", {"status": "starting", "last_heartbeat": None})
        st["prop360_poll"]["last_heartbeat"] = datetime.now(CHILE_TZ).isoformat()
        st["prop360_poll"].update(extra)
    except Exception:
        pass


def _interval_seconds() -> int:
    return int(os.getenv("PROP360_POLL_INTERVAL_SECONDS", "3600"))


def _window_hours() -> int:
    # Normal hourly polling is deliberately limited to three days.
    # Historical recovery is a separate operation, not an hourly workload.
    return 72


def _credentials() -> tuple:
    email = os.getenv("PROP360_EMAIL")
    password = os.getenv("PROP360_PASSWORD")
    return email, password


def _internal_domains() -> list:
    return ["procasa.cl"]


def _active_cartera_codes() -> set:
    from .storage import get_db
    db = get_db()
    codes = set()
    for d in db["universo_cartera_prop360"].find(
        {"disponible_prop360": True}, {"codigo": 1}
    ):
        code = str(d.get("codigo") or "").strip()
        if code:
            codes.add(code)
    return codes


def _from_date_iso(window_hours: int) -> str:
    from .constants import CHILE_TZ
    start = datetime.now(CHILE_TZ) - timedelta(hours=window_hours)
    return start.strftime("%Y-%m-%dT00:00:00")


def _is_internal(norm: dict) -> bool:
    email = str(norm.get("contMail") or "").strip().lower()
    return any(email.endswith(f"@{d}") for d in _internal_domains())


def _norm_has_contact(norm: dict) -> bool:
    f = str(norm.get("contFono") or "").strip()
    em = str(norm.get("contMail") or "").strip().lower()
    return bool(f or em)


def _persist_cycle_status(status: str, extra: dict | None = None) -> None:
    """Persist a heartbeat/doc for observability in all exit paths."""
    try:
        from .storage import get_db
        db = get_db()
        doc = {
            "updated_at": datetime.now().isoformat(),
            "status": status,
            **_runtime_diag(),
        }
        if extra:
            doc.update(extra)
        db["prop360_poll_status"].update_one(
            {"_id": "last"}, {"$set": doc}, upsert=True
        )
    except Exception:
        logger.error("[PROP360_POLL] status persist failed:\n%s", traceback.format_exc())


async def _persist_cycle_status_off_loop(status: str, extra: dict | None = None) -> None:
    """Persist the heartbeat without executing PyMongo on the event loop."""
    await asyncio.to_thread(_persist_cycle_status, status, extra)


def run_prop360_poll_cycle(db=None) -> dict:
    """One full poll cycle. Returns metrics dict; never raises."""
    if not _feature_enabled():
        _persist_cycle_status("disabled", {"reason": "flag_off"})
        return {"status": "disabled", "fetched": 0, "created": 0, "updated": 0}

    email, password = _credentials()
    if not email or not password:
        logger.error("[PROP360_POLL] missing PROP360_EMAIL/PROP360_PASSWORD env")
        _persist_cycle_status("error", {"reason": "missing_credentials"})
        return {"status": "error", "reason": "missing_credentials"}

    from scraping_convecta.extractor_prop360 import Prop360Extractor

    if db is None:
        from .storage import get_db
        db = get_db()

    window_hours = _window_hours()
    extractor = Prop360Extractor(email=email, password=password, dry_run=False)

    metrics = {
        "status": "ok",
        "started_at": datetime.now().isoformat(),
        "fetched": 0,
        "leads_created": 0,
        "leads_updated": 0,
        "duplicates_skipped": 0,
        "events_duplicate": 0,
        "notifications_enqueued": 0,
        "errors": 0,
        "skipped_internal": 0,
        "skipped_no_contact": 0,
        "skipped_property_inactive": 0,
        "skipped_stale_id": 0,
        "skipped_confirmed_event": 0,
        "recovery_candidates_below_watermark": 0,
        "inactive_property_events_processed": 0,
        "unprocessed_events": 0,
    }

    try:
        extractor.login()
    except Exception:
        logger.error("[PROP360_POLL] login failed:\n%s", traceback.format_exc())
        metrics["status"] = "error"
        metrics["reason"] = "login_failed"
        _persist_cycle_status("error", {"reason": "login_failed"})
        return metrics

    try:
        from_date = _from_date_iso(window_hours)
        leads = extractor.fetch_leads(from_date=from_date, to_date=None)
    except Exception:
        logger.error("[PROP360_POLL] fetch failed:\n%s", traceback.format_exc())
        metrics["status"] = "error"
        metrics["reason"] = "fetch_failed"
        _persist_cycle_status("error", {"reason": "fetch_failed"})
        return metrics

    metrics["fetched"] = len(leads)
    cartera = _active_cartera_codes()
    last_id = _last_contacto_id(db)
    max_confirmed_id = last_id or 0
    normalized_events = []
    normalization_failed = False
    for raw in leads:
        try:
            norm = extractor.normalize_lead(raw)
        except Exception:
            metrics["errors"] += 1
            metrics["unprocessed_events"] += 1
            normalization_failed = True
            continue
        normalized_events.append((_norm_id(norm), raw, norm))

    # idContacto is a monotonic checkpoint. Process in ascending order so a
    # failed event blocks the cursor before any newer event can pass it.
    normalized_events.sort(key=lambda item: (item[0] is None, item[0] or 0))
    checkpoint_blocked = normalization_failed

    # Read ledger statuses in a single indexed query for the whole window.
    # Canonical ingestion still atomically reserves each unconfirmed event.
    event_ids = list({str(cid) for cid, _, _ in normalized_events if cid is not None})
    ledger_by_id = {
        str(row["source_event_id"]): row
        for row in db["lead_ingest_events"].find(
            {"source_system": "prop360", "source_event_id": {"$in": event_ids}},
            {"source_event_id": 1, "status": 1},
        )
    } if event_ids else {}
    seen_ids = set()

    for cid, raw, norm in normalized_events:

        if cid is None:
            metrics["errors"] += 1
            metrics["unprocessed_events"] += 1
            checkpoint_blocked = True
            continue

        if cid in seen_ids:
            continue
        seen_ids.add(cid)

        # The watermark is telemetry, not evidence that an event was ingested.
        # Late arrivals and gaps below it must still be processed.
        ledger = ledger_by_id.get(str(cid), {})
        status = ledger.get("status")
        resumable = status in {
            "processing", "lead_persisted", "commercial_cycle_created", "notification_enqueued",
        }
        if status in {
            "completed", "created", "updated", "opportunity_review_required",
            "assignment_review_required",
        }:
            metrics["skipped_confirmed_event"] += 1
            if last_id is not None and cid <= last_id:
                metrics["skipped_stale_id"] += 1
            if not checkpoint_blocked and cid > max_confirmed_id:
                max_confirmed_id = cid
            continue

        if _is_internal(norm):
            metrics["skipped_internal"] += 1
            if not checkpoint_blocked and cid > max_confirmed_id:
                max_confirmed_id = cid
            continue

        if not _norm_has_contact(norm):
            metrics["skipped_no_contact"] += 1
            if not checkpoint_blocked and cid > max_confirmed_id:
                max_confirmed_id = cid
            continue

        prop = str(norm.get("codigo") or "").strip()
        if prop and prop not in cartera:
            # A stale availability flag must not discard a legitimate lead.
            # Keep the property status as CRM context and ingest the event.
            metrics["inactive_property_events_processed"] += 1

        if not ledger and last_id is not None and cid <= last_id:
            metrics["recovery_candidates_below_watermark"] += 1

        try:
            outcome = extractor.process_lead(raw, resume_incomplete_event=resumable)
        except Exception:
            logger.error(
                "[PROP360_POLL] process_lead failed idContacto=%s:\n%s",
                norm.get("idContacto"), traceback.format_exc(),
            )
            metrics["errors"] += 1
            metrics["unprocessed_events"] += 1
            checkpoint_blocked = True
            continue

        if outcome not in {"created", "updated", "resumed", "duplicate", "duplicate_event", "conflict", "dry_run"}:
            metrics["errors"] += 1
            metrics["unprocessed_events"] += 1
            checkpoint_blocked = True
            logger.error("[PROP360_POLL] Evento sin confirmar idContacto=%s outcome=%s; checkpoint protegido",
                         cid, outcome)
            continue

        m = extractor.metrics
        metrics["leads_created"] = m["leads_created"]
        metrics["leads_updated"] = m["leads_updated"]
        metrics["events_duplicate"] = m["events_duplicate"]
        metrics["notifications_enqueued"] = m["notifications_enqueued"]
        metrics["duplicates_skipped"] = m["duplicates_skipped"]
        if not checkpoint_blocked and cid > max_confirmed_id:
            max_confirmed_id = cid

    # Recover original WhatsApp events now that the canonical portal ledger
    # has been persisted, even when the polling watermark skipped an event
    # that was already in assignment_review_required.
    try:
        from chatbot.inventory_reconciliation import reconcile_correlated_prop360_events
        metrics["correlated_recovery"] = reconcile_correlated_prop360_events(db)
    except Exception:
        logger.exception("[PROP360_POLL] bounded property recovery failed")
        metrics["correlated_recovery"] = {"failed": 1}

    metrics["finished_at"] = datetime.now().isoformat()
    metrics["status"] = "partial_error" if metrics["errors"] or metrics["unprocessed_events"] else "ok"
    _save_checkpoint(extractor, metrics, db, max_confirmed_id=max_confirmed_id)
    _persist_cycle_status(metrics["status"], {
        "reason": None, "traceback": None,
        "fetched": metrics["fetched"],
        "skipped_confirmed_event": metrics["skipped_confirmed_event"],
        "recovery_candidates_below_watermark": metrics["recovery_candidates_below_watermark"],
        "unprocessed_events": metrics["unprocessed_events"],
        "created": metrics["leads_created"],
        "updated": metrics["leads_updated"],
        "errors": metrics["errors"],
    })
    logger.info(
        "[PROP360_POLL] cycle done: fetched=%s created=%s updated=%s "
        "dupes=%s stale_id=%s notif=%s errors=%s recovered_candidates=%s unprocessed=%s",
        metrics["fetched"], metrics["leads_created"], metrics["leads_updated"],
        metrics["duplicates_skipped"], metrics["skipped_stale_id"],
        metrics["notifications_enqueued"], metrics["errors"],
        metrics["recovery_candidates_below_watermark"], metrics["unprocessed_events"],
    )
    return metrics


def _norm_id(norm: dict):
    cid = norm.get("idContacto")
    try:
        return int(cid) if cid is not None and str(cid).strip() else None
    except (TypeError, ValueError):
        return None


def _last_contacto_id(db) -> int | None:
    """Highest idContacto seen so far (persisted checkpoint, else None)."""
    try:
        from scraping_convecta.extractor_prop360 import get_last_extraction_state
        state = get_last_extraction_state()
        cid = state.get("last_id_contacto")
        return int(cid) if cid is not None else None
    except Exception:
        return None


def _save_checkpoint(extractor, metrics: dict, db, max_confirmed_id: int | None = None) -> None:
    """Persist run metrics + monotonic id watermark (heartbeat for monitoring)."""
    try:
        from scraping_convecta.extractor_prop360 import save_extraction_state
        if max_confirmed_id is not None:
            extractor.metrics["last_id_contacto"] = max_confirmed_id
        extractor.metrics.update(metrics)
        save_extraction_state(extractor.metrics)
    except Exception:
        logger.error("[PROP360_POLL] checkpoint save failed:\n%s", traceback.format_exc())


async def prop360_poll_loop(sleep_seconds: int | None = None) -> None:
    """Main loop for Prop360 ingestion. Feature-flagged and self-contained.

    The interval stays as configured (default 60 min), but cycles only run
    inside business hours (Mon-Fri 09:00-19:00 Chile). Outside business hours
    the loop idles until the next opening so no lead sits unread for too long
    and no bandwidth is wasted polling when nobody can answer anyway.
    """
    interval = sleep_seconds or _interval_seconds()
    if not _feature_enabled():
        _update_health_heartbeat(status="disabled")
        logger.info("[PROP360_POLL] Disabled (PROP360_POLL_ENABLED != true). Loop exit.")
        return

    _update_health_heartbeat(status="running", **{})
    logger.info("[PROP360_POLL] Loop started. interval=%ss window_hours=%s",
                interval, _window_hours())

    first = True
    while True:
        # First cycle runs immediately (validates the deploy); subsequent
        # cycles wait until the next aligned slot (top of the hour).
        if not first:
            await _sleep_until_next_slot(interval)
        first = False
        if not _in_business_hours():
            _update_health_heartbeat(status="idle", reason="outside_business_hours")
            await _persist_cycle_status_off_loop(
                "idle", {"mode": None, "reason": "outside_business_hours"}
            )
            logger.info("[PROP360_POLL] Fuera de horario laboral; siguiente ciclo en apertura.")
            continue
        try:
            result = await asyncio.to_thread(run_prop360_poll_cycle)
            _update_health_heartbeat(status="running", last_cycle=result.get("status"))
        except Exception:
            _update_health_heartbeat(status="error")
            tb = traceback.format_exc()
            await _persist_cycle_status_off_loop("error", {"traceback": tb[-2000:]})
            logger.error("[PROP360_POLL] Loop cycle error:\n%s", tb)


def _in_business_hours(now: datetime | None = None) -> bool:
    """True when ``now`` falls inside business hours (Mon-Fri 09:00-19:00 Chile)."""
    from .business_calendar import is_business_time
    return is_business_time(now or datetime.utcnow().replace(tzinfo=timezone.utc))


def _next_slot_at(interval_seconds: int) -> datetime:
    """Next aligned slot (UTC) at a round hour boundary.

    The cycle runs at the top of the hour so monitoring is predictable
    (15:00, 16:00, ...).  ``interval_seconds`` is treated as a target period;
    the slot is always the next whole hour for 60-minute intervals.  Outside
    business hours the next slot is the next business opening instead.
    """
    from .business_calendar import is_business_time, next_business_slot_utc
    now = datetime.utcnow().replace(tzinfo=timezone.utc)
    if not is_business_time(now):
        return next_business_slot_utc(now)
    if interval_seconds <= 3600:
        next_slot = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    else:
        next_slot = now + timedelta(seconds=interval_seconds)
    if not is_business_time(next_slot):
        return next_business_slot_utc(next_slot)
    return next_slot


async def _sleep_until_next_slot(interval_seconds: int) -> None:
    """Sleep until the next aligned slot, guarding against clock issues."""
    next_slot = _next_slot_at(interval_seconds)
    now = datetime.utcnow().replace(tzinfo=timezone.utc)
    wait = max((next_slot - now).total_seconds(), 5)
    logger.info("[PROP360_POLL] next cycle at %s (%s)",
                next_slot.isoformat(), f"in {int(wait)}s")
    await asyncio.sleep(wait)
