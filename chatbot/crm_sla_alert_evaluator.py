"""CRM SLA Alert Evaluator — Phase 1, read-only dry-run.

Evaluates active assignment cycles against SLA thresholds.  Determines
which leads would receive a warning or breached alert, builds the exact
WhatsApp message text, and returns a structured report.

Guarantees:
- Zero MongoDB writes (no insert, update, find_one_and_update, create_index).
- Zero provider calls (no NotificationService, no whatsapp_client).
- Zero side effects on leads, cycles, events, or any other collection.
- Zero imports from webhook.py.
- Fully async MongoDB via Motor (no PyMongo sync calls on event loop).

Policy:
- The assignment cycle's canonical first_valid_management_at marker or
  completed first-management status stops first-contact SLA.
- Otherwise, valid registered results/events tied to this exact cycle stop it.
- Opening an app or clicking an outreach action never counts as management.
"""
from __future__ import annotations

import logging
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from bson import ObjectId

from .constants import CHILE_TZ
from .business_calendar import add_business_minutes, is_business_day
from .crm_metrics import (
    INSTRUMENTATION_CUTOVER, VALID_MANAGEMENT_RESULTS,
    calculate_cycle_sla,
    coerce_utc_datetime, event_evidence, is_first_sla_management_completed,
    normalize_result, resolve_cycle_sla_temperature, resolve_cycle_sla_start, resolve_cycle_hot_start,
    utc_now,
)
from .crm_sla_alert_templates import (
    MESSAGE_DOMAIN, build_sla_message, build_deadline_display,
    outreach_channel_label, SLA_BREACH_WARNING,
)
from .crm_sla_cycle_links import build_sla_cycle_url
from .storage import get_async_db
from .utils import calculate_business_minutes

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------

THRESHOLD_WARNING_NORMAL = 150
THRESHOLD_BREACHED_NORMAL = 180
THRESHOLD_WARNING_HOT = 30
THRESHOLD_NEAR_CRITICAL_HOT = 45
THRESHOLD_BREACHED_HOT = 60

ALERT_LEVEL_WARNING = "warning"
ALERT_LEVEL_NEAR_CRITICAL = "near_critical"
ALERT_LEVEL_BREACHED = "breached"

# Two monitor intervals at most for a newly breached SLA. Never catch up
# historical breaches after an outage or a previously truncated scan.
SLA_ALERT_BREACH_GRACE_MINUTES = 10


def is_current_alert_deadline(deadline, now) -> bool:
    deadline = coerce_utc_datetime(deadline)
    now = coerce_utc_datetime(now)
    return bool(deadline is not None and now is not None
                and deadline >= now - timedelta(minutes=SLA_ALERT_BREACH_GRACE_MINUTES))


def _conservative_expired_cycle_filter(now) -> list[dict]:
    """Mongo clauses proving an SLA is older than the live alert window.

    Use the opening of the business day strictly before now minus breach
    grace. An SLA starting before that opening must finish within that
    prior business day (the maximum SLA is 180 of its 600 minutes).
    Only persisted, scalar BSON dates and explicit cycle temperatures are
    eligible for this optimization. Unknown/legacy evidence stays on the
    canonical path, notably HOT starts resolved from lead history.
    """
    reference = (coerce_utc_datetime(now) - timedelta(
        minutes=SLA_ALERT_BREACH_GRACE_MINUTES)).astimezone(CHILE_TZ)
    previous_day = reference.date() - timedelta(days=1)
    while not is_business_day(previous_day):
        previous_day -= timedelta(days=1)
    cutoff = CHILE_TZ.localize(datetime(
        previous_day.year, previous_day.month, previous_day.day, 9)).astimezone(
            reference.tzinfo)
    # Match scalar date only, not arrays containing a date. Non-BSON legacy
    # strings and missing timestamps are deliberately not inferred here.
    old_date = {"$type": "date", "$lt": cutoff, "$not": {"$type": "array"}}
    return [
        {
            "temperature_at_assignment": {
                "$in": ["COLD", "NORMAL", "WARM"], "$not": {"$type": "array"}},
            "sla_started_at": old_date,
        },
        {
            "temperature_at_assignment": {
                "$in": ["HOT"], "$not": {"$type": "array"}},
            "sla_started_at": old_date,
            "hot_started_at": old_date,
        },
    ]


def _within_live_alert_window(cycle, lead, now) -> bool:
    """Cheap prefilter: canonical deadline and maximum warning horizon.

    Does not infer human management. The full evaluator still checks all
    management evidence, authorization, exclusions and the canonical SLA.
    The final deadline uses the same normal/HOT starts and business calendar.
    """
    temperature = resolve_cycle_sla_temperature(cycle=cycle, lead=lead)
    hot = temperature == "HOT"
    start = (resolve_cycle_hot_start(cycle=cycle, lead=lead) if hot
             else resolve_cycle_sla_start(cycle=cycle))
    if start is None:
        return False
    deadline = add_business_minutes(
        start, THRESHOLD_BREACHED_HOT if hot else THRESHOLD_BREACHED_NORMAL)
    # Thirty business minutes may cross a closing time/weekend. Use the
    # canonical warning start rather than subtracting wall-clock minutes.
    warning_start = add_business_minutes(
        start, THRESHOLD_WARNING_HOT if hot else THRESHOLD_WARNING_NORMAL)
    return bool(warning_start <= now and is_current_alert_deadline(deadline, now))


SLA_PROFILE_STANDARD = "standard"
SLA_PROFILE_HOT = "hot"


def alert_level_for_sla_status(status: str, *, temperature: str) -> str | None:
    """Map canonical SLA state to delivery level without recalculating time."""
    if temperature == "HOT":
        return {
            "warning": ALERT_LEVEL_WARNING,
            "near_critical": ALERT_LEVEL_NEAR_CRITICAL,
            "critical": ALERT_LEVEL_BREACHED,
        }.get(status)
    return {
        "near_critical": ALERT_LEVEL_WARNING,
        "critical": ALERT_LEVEL_BREACHED,
    }.get(status)

# ---------------------------------------------------------------------------
# Management results that DO stop the SLA
# ---------------------------------------------------------------------------

SLA_STOP_RESULTS = VALID_MANAGEMENT_RESULTS

# Management results that also describe the outreach channel. The canonical
# management result still stops the initial SLA.
OUTREACH_RESULTS = frozenset({
    "MESSAGE_SENT_WAITING_RESPONSE",
    "EMAIL_SENT",
})

# ---------------------------------------------------------------------------
# Excluded stages / origins / synthetic phones
# ---------------------------------------------------------------------------

CLOSED_STAGES = frozenset({"ARCHIVED", "CLOSED_WON", "CLOSED_LOST"})
EXCLUDED_ORIGINS = frozenset({"test", "backfill", "reconciliation", "automated_historical"})
SYNTHETIC_PHONES = frozenset({"56900000000", "+56900000000", "0000000000"})

# ---------------------------------------------------------------------------
# Outreach classification (no DB writes, pure function)
# ---------------------------------------------------------------------------

_OUTREACH_PRIORITY = {
    "none": 0,
    "email_opened": 1, "phone_opened": 1,
    "whatsapp_opened": 2,
    "email_sent": 3,
    "whatsapp_sent": 4,
    "call_without_result": 5,
}


def classify_outreach_state(events, *, assigned_at=None, mgmt_results=None,
                            notifications=None) -> str:
    """Select strongest post-assignment outreach evidence.

    Events: CLICK_WHATSAPP_LEAD→whatsapp_opened, SEND_WA_LEAD(confirmed)→whatsapp_sent,
    CLICK_PHONE_LEAD→phone_opened, CALL_COMPLETED_LEAD(no result)→call_without_result.

    CALL_RESULT has never been observed in production and is excluded (fail-closed).
    call_without_result will only occur when phone integration is verified.

    mgmt_results: list of crm_management_results dicts.  If any have result_type
    MESSAGE_SENT_WAITING_RESPONSE (post-assignment), force whatsapp_sent.
    notifications: canonical sent CRM notifications for this assignment cycle.
    """
    start = coerce_utc_datetime(assigned_at) if assigned_at else None
    best, best_rank = "none", 0

    for event in events or ():
        occurred = coerce_utc_datetime(event.get("timestamp") or event.get("occurred_at"))
        if start and (not occurred or occurred < start):
            continue
        raw = str(event.get("type") or "").upper()
        meta = event.get("meta") or {}
        if raw == "CLICK_WHATSAPP_LEAD":
            state = "whatsapp_opened"
        elif raw == "SEND_WA_LEAD" and (
            event.get("confirmed") or meta.get("provider_message_id") or meta.get("sent") is True
        ):
            state = "whatsapp_sent"
        elif raw == "CLICK_PHONE_LEAD":
            state = "phone_opened"
        elif raw == "CLICK_EMAIL_LEAD":
            state = "email_opened"
        elif raw == "SEND_EMAIL_LEAD" and (
            event.get("confirmed") or meta.get("provider_message_id") or meta.get("sent") is True
        ):
            state = "email_sent"
        elif raw == "CALL_COMPLETED_LEAD" and not (
            event.get("result") or meta.get("result") or meta.get("contact_result")
        ):
            state = "call_without_result"
        else:
            continue
        rank = _OUTREACH_PRIORITY[state]
        if rank > best_rank:
            best, best_rank = state, rank

    # MESSAGE_SENT_WAITING_RESPONSE in management_results → whatsapp_sent
    for mr in mgmt_results or ():
        rt = str(mr.get("result_type") or "").upper()
        if rt in OUTREACH_RESULTS:
            occurred = coerce_utc_datetime(mr.get("occurred_at"))
            if start and occurred and occurred >= start:
                if _OUTREACH_PRIORITY["whatsapp_sent"] > best_rank:
                    best, best_rank = "whatsapp_sent", _OUTREACH_PRIORITY["whatsapp_sent"]

    # A legacy SEND_WA_LEAD event may be recorded without confirmation even
    # though the canonical assignment notification was accepted by WhatsApp.
    # The durable notification is authoritative for outreach classification.
    if any(
        str(n.get("state") or "").lower() == "sent"
        and n.get("provider_message_id")
        for n in notifications or ()
    ) and _OUTREACH_PRIORITY["whatsapp_sent"] > best_rank:
        best, best_rank = "whatsapp_sent", _OUTREACH_PRIORITY["whatsapp_sent"]

    return best


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _lead_first_name(lead: dict) -> str:
    prospecto = lead.get("prospecto") or {}
    name = str(prospecto.get("nombre") or "Cliente").strip()
    return name.split()[0] if name and name != "Cliente" else name


def _lead_property_code(lead: dict) -> str:
    prospecto = lead.get("prospecto") or {}
    return str(prospecto.get("codigo") or lead.get("property_code") or "S/N")


def _is_test_lead(lead: dict) -> bool:
    phone = str(lead.get("phone") or "")
    if phone in SYNTHETIC_PHONES:
        return True
    origin = str(lead.get("lead_origin") or lead.get("origin", "")).lower()
    if origin in EXCLUDED_ORIGINS:
        return True
    prospecto = lead.get("prospecto") or {}
    source = str(prospecto.get("origen", "")).lower()
    if source in EXCLUDED_ORIGINS:
        return True
    return False


# ---------------------------------------------------------------------------
# Async executive phone lookup (Motor, no PyMongo sync on event loop)
# ---------------------------------------------------------------------------

async def _get_executive_phone_async(db, executive_name: str) -> str | None:
    if not executive_name:
        return None
    user = await db["usuarios"].find_one(
        {"nombre": executive_name, "is_active": True, "rol": "agente"},
        {"telefono": 1, "tel": 1, "movil": 1},
    )
    if not user:
        return None
    phone = user.get("telefono") or user.get("tel") or user.get("movil")
    return str(phone).strip() if phone else None


async def _get_assigned_agent_async(db, user_id: str) -> dict | None:
    """Resolve the current recipient strictly from an active agent record."""
    if not user_id:
        return None
    query = {"_id": user_id, "is_active": True, "rol": "agente"}
    user = await db["usuarios"].find_one(
        query,
        {"_id": 1, "nombre": 1, "telefono": 1, "tel": 1, "movil": 1},
    )
    if not user:
        try:
            query["_id"] = ObjectId(user_id)
            user = await db["usuarios"].find_one(
                query,
                {"_id": 1, "nombre": 1, "telefono": 1, "tel": 1, "movil": 1},
            )
        except Exception:
            user = None
    if user:
        return user
    return None


async def _get_active_agents_batched(db, cycles) -> dict[str, dict]:
    """Resolve recipients in one Mongo read, keeping the legacy ID precedence.

    The old lookup tries the string _id first, then BSON ObjectId. Preserve
    exactly that preference, and verify agent status/role in the Mongo query.
    Do not cache across evaluations: revoked/inactive users must be rechecked.
    A query error intentionally aborts the evaluation (fail closed).
    """
    user_ids = {
        str(cycle.get("assigned_to_user_id") or "")
        for cycle in cycles
        if cycle.get("assigned_to_user_id")
    }
    user_ids.discard("")
    if not user_ids:
        return {}

    ids_for_query = []
    for user_id in sorted(user_ids):
        ids_for_query.append(user_id)
        if ObjectId.is_valid(user_id):
            ids_for_query.append(ObjectId(user_id))

    cursor = db["usuarios"].find(
        {"_id": {"$in": ids_for_query}, "is_active": True, "rol": "agente"},
        {"_id": 1, "nombre": 1, "telefono": 1, "tel": 1, "movil": 1},
    )
    users = await cursor.to_list(length=len(ids_for_query))
    by_raw_id = {(type(user.get("_id")), str(user.get("_id"))): user for user in users}

    resolved = {}
    for user_id in user_ids:
        user = by_raw_id.get((str, user_id))
        if user is None and ObjectId.is_valid(user_id):
            user = by_raw_id.get((ObjectId, str(ObjectId(user_id))))
        if user is not None:
            resolved[user_id] = user
    return resolved


# ---------------------------------------------------------------------------
# Bounded batch fetch of CRM events (avoids one MongoDB read per active cycle).
# ---------------------------------------------------------------------------

async def _load_sla_events_batched(db, cycles, *, limit_events: int, batch_size: int = 64):
    """Fetch events with the (lead_id, timestamp) index, retaining exact-cycle semantics.

    The old evaluator performed one remote find() per active cycle (roughly 450
    round trips on the production Atlas M0 cluster). Group by exact BSON lead_id
    values and fetch at most 64 leads at a time. If a cycle could exceed the
    historical per-cycle limit, use its original query to preserve truncation
    and ordering semantics rather than silently discard management evidence.
    """
    qualified = []
    for cycle in cycles:
        lead_id = cycle.get("lead_id")
        cycle_id = str(cycle.get("assignment_cycle_id") or "")
        assigned = coerce_utc_datetime(cycle.get("assigned_at"))
        if lead_id is not None and cycle_id and assigned:
            qualified.append((cycle, lead_id, cycle_id, assigned))

    lead_ids = list(dict.fromkeys(item[1] for item in qualified))
    events_by_cycle = {}
    bulk_queries = 0
    fallback_queries = 0
    cap = 10000

    for offset in range(0, len(lead_ids), batch_size):
        batch_ids = lead_ids[offset:offset + batch_size]
        batch_set = set(batch_ids)
        batch_cycles = [item for item in qualified if item[1] in batch_set]
        earliest = min(item[3] for item in batch_cycles)
        rows = await db["crm_events"].find({
            "lead_id": {"$in": batch_ids},
            "timestamp": {"$gte": earliest},
        }).to_list(length=cap + 1)
        bulk_queries += 1

        # Never silently truncate a large batch: use the original indexed
        # per-cycle query for that batch, including its safety limit.
        over_cap = len(rows) > cap
        by_lead = defaultdict(list)
        if not over_cap:
            for event in rows:
                by_lead[event.get("lead_id")].append(event)

        for cycle, lead_id, cycle_id, assigned in batch_cycles:
            matched = []
            if not over_cap:
                for event in by_lead.get(lead_id, ()):
                    timestamp = event.get("timestamp")
                    # MongoDB Date comparisons do not match ISO strings or
                    # other BSON types. Keep that original query behavior.
                    if not isinstance(timestamp, datetime):
                        continue
                    instant = coerce_utc_datetime(timestamp)
                    if instant is None or instant < assigned:
                        continue
                    if event.get("assignment_cycle_id") not in (None, cycle_id):
                        continue
                    matched.append(event)

            if over_cap or len(matched) >= limit_events:
                cursor = db["crm_events"].find({
                    "lead_id": lead_id,
                    "timestamp": {"$gte": assigned},
                    "$or": [
                        {"assignment_cycle_id": cycle_id},
                        {"assignment_cycle_id": {"$exists": False}},
                        {"assignment_cycle_id": None},
                    ],
                })
                matched = await cursor.to_list(length=limit_events)
                fallback_queries += 1
            events_by_cycle[id(cycle)] = matched

    logger.info(
        "[SLA_ALERT_EVAL] cycles=%s event_bulk_queries=%s event_fallback_queries=%s",
        len(qualified), bulk_queries, fallback_queries,
    )
    return events_by_cycle


# ---------------------------------------------------------------------------
# Main evaluation (async, read-only, fully async MongoDB)
# ---------------------------------------------------------------------------

async def evaluate_sla_alerts(
    db=None,
    *,
    limit_cycles: int = 2000,
    limit_leads: int = 2000,
    limit_events: int = 500,
    limit_mgmt_results: int = 500,
    alert_cutover=None,
    now=None,
    live_current_only: bool = False,
) -> dict:
    if db is None:
        db = get_async_db()

    now_utc = now or utc_now()
    mongo_cutover = coerce_utc_datetime(INSTRUMENTATION_CUTOVER)

    if alert_cutover is None:
        import chatbot.crm_sla_alert_settings as _s
        alert_cutover = _s.CUTOVER_AT
    if alert_cutover is None:
        return {
            "as_of": now_utc.isoformat(), "total_cycles_evaluated": 0,
            "included": 0, "excluded_by_reason": {"missing_alert_cutover": 0},
            "alerts": [], "provider_calls": 0, "writes": 0,
            "dry_run": True, "alert_cutover_used": None,
        }

    # 1. Fetch active cycles. In live mode exclude durable first-management
    # evidence at the database, before transferring cycles or their leads.
    # Missing markers must remain eligible for the legacy result/event check.
    cycle_query = {
        "unassigned_at": None, "cycle_status": "active",
        "assigned_at": {"$gte": mongo_cutover},
        "assignment_cycle_id": {"$exists": True},
    }
    if live_current_only:
        cycle_query.update({
            "first_valid_management_at": {"$in": [None, ""]},
            "sla_first_management_status": {"$not": {"$regex": "^completed$", "$options": "i"}},
            "sla_performance_excluded": {"$ne": True},
            # Exclude only provably expired windows. A fresh HOT transition,
            # new SLA start or unresolved legacy timestamp remains eligible.
            "$nor": _conservative_expired_cycle_filter(now_utc),
        })
    cycles_cursor = db["crm_assignment_cycles"].find(
        cycle_query, {"candidate_scores_snapshot": 0})
    # No global live cap: every unresolved cycle remains eligible, including
    # new assignments of leads managed in a different, historical cycle.
    # Keep the canonical Python guard as defense in depth.
    cycles = [
        cycle for cycle in await cycles_cursor.to_list(length=None if live_current_only else limit_cycles)
        if cycle.get("sla_performance_excluded") is not True
        and not (live_current_only and is_first_sla_management_completed(cycle))
    ]
    total_scanned = len(cycles)
    if not cycles:
        return {
            "as_of": now_utc.isoformat(), "total_cycles_evaluated": 0,
            "included": 0, "excluded_by_reason": {},
            "alerts": [], "provider_calls": 0, "writes": 0,
            "dry_run": True, "alert_cutover_used": alert_cutover.isoformat(),
        }

    # 2. Fetch leads
    lead_ids = [c["lead_id"] for c in cycles]
    leads = []
    if live_current_only:
        # Bounded indexed reads; no global lead cap that can hide a cycle.
        for offset in range(0, len(lead_ids), max(1, min(limit_cycles, 500))):
            batch = lead_ids[offset:offset + max(1, min(limit_cycles, 500))]
            leads.extend(await db["leads"].find(
                {"_id": {"$in": batch}},
                {"messages": 0, "stage_history": 0},
            ).to_list(length=None))
    else:
        leads = await db["leads"].find(
            {"_id": {"$in": lead_ids}},
            {"messages": 0, "stage_history": 0},
        ).to_list(length=limit_leads)
    lead_map = {str(ld["_id"]): ld for ld in leads if ld.get("_id") is not None}
    excluded_outside_window = 0
    if live_current_only:
        current = [
            cycle for cycle in cycles
            if str(cycle.get("lead_id")) in lead_map
            and _within_live_alert_window(cycle, lead_map[str(cycle["lead_id"])], now_utc)
        ]
        excluded_outside_window = len(cycles) - len(current)
        cycles = current
        if not cycles:
            # No candidate can generate an alert. Avoid remote empty-$in
            # queries while retaining the same report and exclusion counts.
            return {
                "as_of": now_utc.isoformat(),
                "alert_cutover_used": alert_cutover.isoformat(),
                "total_cycles_evaluated": total_scanned,
                "current_window_cycles": 0,
                "included": 0,
                "excluded_by_reason": {"outside_current_alert_window": excluded_outside_window},
                "alerts": [],
                "provider_calls": 0,
                "writes": 0,
                "dry_run": True,
            }

    # 3. Pre-fetch management_results for all active cycles
    cycle_ids = [str(c.get("assignment_cycle_id", "")) for c in cycles if c.get("assignment_cycle_id")]
    mgmt_cursor = db["crm_management_results"].find(
        {"assignment_cycle_id": {"$in": cycle_ids}},
    )
    all_mgmt = await mgmt_cursor.to_list(length=None if live_current_only else limit_mgmt_results)
    mgmt_by_cycle: dict[str, list[dict]] = {}
    for m in all_mgmt:
        cid = str(m.get("assignment_cycle_id", ""))
        mgmt_by_cycle.setdefault(cid, []).append(m)

    notification_cursor = db["crm_notifications_v1"].find(
        {"metadata.assignment_cycle_id": {"$in": cycle_ids}, "state": "sent",
         "provider_message_id": {"$exists": True}},
        {"metadata.assignment_cycle_id": 1, "state": 1,
         "provider_message_id": 1},
    )
    sent_notifications = await notification_cursor.to_list(length=None if live_current_only else limit_mgmt_results)
    notifications_by_cycle: dict[str, list[dict]] = {}
    for n in sent_notifications:
        metadata = n.get("metadata") or {}
        cid = str(metadata.get("assignment_cycle_id") or "")
        if cid:
            notifications_by_cycle.setdefault(cid, []).append(n)

    # Prefetch indexed event evidence in bounded batches. This is read-only;
    # failures propagate, so missing evidence can never be treated as no management.
    events_by_cycle = await _load_sla_events_batched(
        db, cycles, limit_events=limit_events,
    )

    # Resolve at most one fresh, indexed user batch per evaluation rather
    # than issuing a network lookup for every alert candidate.
    active_agents_by_id = await _get_active_agents_batched(db, cycles)

    # 4. Evaluate each cycle
    excluded = Counter()
    if live_current_only:
        excluded["outside_current_alert_window"] = excluded_outside_window
    alerts: list[dict] = []
    seen_dedup: set[str] = set()

    for cycle in cycles:
        lid = cycle.get("lead_id")
        if lid is None:
            excluded["missing_lead_id"] += 1; continue

        lead = lead_map.get(str(lid))
        if lead is None:
            excluded["lead_not_found"] += 1; continue

        cycle_id = str(cycle.get("assignment_cycle_id", ""))
        if not cycle_id:
            excluded["missing_assignment_cycle_id"] += 1; continue

        # A reassignment destination is not in an SLA window until its
        # SLA_REASSIGNED_TO notification is actually delivered.  Do not let
        # this alert path fall back to assigned_at and emit a false breach.
        reassignment_state = str(cycle.get("reassignment_state") or "").upper()
        awaiting_notification = str(cycle.get("sla_start_status") or "").lower() == "pending_notification" or reassignment_state == "AWAITING_OWNER_NOTIFICATION" or (
            str(cycle.get("assigned_by") or "").lower() == "sla_reassignment"
            and not coerce_utc_datetime(cycle.get("owner_notified_at"))
            and not coerce_utc_datetime(cycle.get("sla_started_at"))
        )
        if awaiting_notification:
            excluded["awaiting_owner_notification"] += 1
            continue

        assigned_at = coerce_utc_datetime(cycle.get("assigned_at"))
        if not assigned_at:
            excluded["missing_assigned_at"] += 1; continue
        sla_started_at = coerce_utc_datetime(cycle.get("sla_started_at")) or assigned_at

        recipient_user_id = str(cycle.get("assigned_to_user_id") or "")
        if not recipient_user_id:
            excluded["missing_assigned_to_user_id"] += 1; continue

        # ---- Cutover ----
        if sla_started_at < alert_cutover:
            excluded["before_alert_cutover"] += 1; continue
        if sla_started_at < mongo_cutover:
            excluded["pre_operational_cutover"] += 1; continue

        # ---- Test / synthetic ----
        if _is_test_lead(lead):
            excluded["test_or_synthetic"] += 1; continue

        # ---- Closed ----
        stage = str(lead.get("pipeline_stage") or lead.get("stage", "")).upper()
        if stage in CLOSED_STAGES:
            excluded["lead_closed"] += 1; continue

        # ---- Excluded origins ----
        reason = str(cycle.get("reason") or "").lower()
        if reason in EXCLUDED_ORIGINS:
            excluded[f"excluded_origin:{reason}"] += 1; continue
        cycle_origin = str(cycle.get("cycle_origin") or "").lower()
        if cycle_origin in EXCLUDED_ORIGINS:
            excluded[f"excluded_cycle_origin:{cycle_origin}"] += 1; continue

        # A confirmed executive HOT API greeting exempts this active cycle
        # from first-contact SLA alerts, without claiming human management.
        from .crm_hot_linked_auto import sla_exemption
        if sla_exemption(cycle):
            excluded["hot_exec_auto_exempt"] += 1
            continue

        # ---- Query crm_management_results for this cycle ----
        cycle_mgmts = mgmt_by_cycle.get(cycle_id, [])

        # ---- Event evidence (GESTION_LOG / HUMAN_NOTE / MANUAL_ENTRY) ----
        events = events_by_cycle.get(id(cycle), [])
        if is_first_sla_management_completed(cycle, cycle_mgmts, events):
            excluded["has_valid_management"] += 1; continue

        # ---- Temperature and hot_since ----
        temp = resolve_cycle_sla_temperature(cycle=cycle, lead=lead)
        is_hot = temp == "HOT"

        # ---- Classify outreach (uses events + management_results) ----
        outreach_state = classify_outreach_state(
            events, assigned_at=assigned_at, mgmt_results=cycle_mgmts,
            notifications=notifications_by_cycle.get(cycle_id, []),
        )

        # ---- Calculate SLA ----
        sla = calculate_cycle_sla(
            cycle=cycle, lead=lead, now=now_utc,
            management_results=cycle_mgmts, events=events,
        )
        hot_start = sla.get("hot_start") if is_hot else None
        sla_status = sla.get("status", "good")
        alert_level = alert_level_for_sla_status(sla_status, temperature=temp)
        if not alert_level:
            excluded["below_threshold"] += 1; continue

        # ---- Alert level and profile ----
        sla_profile = SLA_PROFILE_HOT if is_hot else SLA_PROFILE_STANDARD

        # ---- Elapsed ----
        elapsed = int(max(0, sla.get("hot_minutes" if is_hot else "minutes", 0) or 0))

        # ---- Deadline ----
        deadline_threshold = sla.get("threshold_minutes")
        deadline_dt = sla.get("deadline_at")
        if deadline_threshold is None or deadline_dt is None:
            excluded["insufficient_deadline_data"] += 1; continue
        if live_current_only and not is_current_alert_deadline(deadline_dt, now_utc):
            excluded["historical_deadline"] += 1; continue
        deadline_display = build_deadline_display(deadline_dt, CHILE_TZ)
        remaining_minutes = max(0, deadline_threshold - elapsed)

        # ---- Reassignment fields (always disabled in this phase) ----
        sla_breached_at = deadline_dt.isoformat() if alert_level == ALERT_LEVEL_BREACHED else None
        reassignment_grace_expires_at = None

        # ---- Dedup ----
        dedup_key = f"{cycle_id}|{alert_level}|{recipient_user_id}"
        if dedup_key in seen_dedup:
            excluded["duplicate_candidate"] += 1; continue
        seen_dedup.add(dedup_key)

        # ---- Executive phone (async Motor) ----
        executive_fallback = str(lead.get("ejecutivo_asignado") or "")
        recipient_user = active_agents_by_id.get(recipient_user_id)
        if not recipient_user:
            excluded["recipient_not_active_agent"] += 1
            continue
        executive = str(recipient_user.get("nombre") or executive_fallback)
        executive_phone = (
            recipient_user.get("telefono")
            or recipient_user.get("tel")
            or recipient_user.get("movil")
        )
        executive_phone = str(executive_phone).strip() if executive_phone else None

        # ---- Build message ----
        client_name = _lead_first_name(lead)
        property_code = _lead_property_code(lead)
        lead_url = build_sla_cycle_url(
            lead_id=lid,
            recipient_user_id=recipient_user_id,
            assignment_cycle_id=cycle_id,
        )
        message = build_sla_message(
            hot=is_hot, breached=(alert_level == ALERT_LEVEL_BREACHED),
            client_first_name=client_name, property_code=property_code,
            elapsed_minutes=elapsed, deadline_display=deadline_display,
            lead_url=lead_url, outreach_state=outreach_state,
            remaining_minutes=remaining_minutes,
        )

        alerts.append({
            "message_domain": MESSAGE_DOMAIN,
            "notification_type": SLA_BREACH_WARNING,
            "assignment_cycle_id": cycle_id,
            "lead_id": str(lid),
            "sla_started_at": sla_started_at,
            "sla_status": sla.get("status"),
            "canonical_state": sla.get("canonical_state"),
            "hot_started_at": hot_start,
            "elapsed_hot_minutes": sla.get("elapsed_hot_minutes"),
            "threshold_minutes": deadline_threshold,
            "recipient_user_id": recipient_user_id,
            "alert_level": alert_level,
            "sla_profile": sla_profile,
            "elapsed_business_minutes": elapsed,
            "deadline_at": deadline_dt.isoformat() if deadline_dt else None,
            "deadline_dt": deadline_dt,  # timezone-aware UTC datetime for repository
            "deadline_display": deadline_display,
            "outreach_state": outreach_state,
            "outreach_channel": outreach_channel_label(outreach_state),
            "executive_name": executive,
            "executive_phone": executive_phone,
            "client_first_name": client_name,
            "property_code": property_code,
            "lead_url": lead_url,
            "message": message,
            "idempotency_dedup_key": dedup_key,
            "sla_breached_at": sla_breached_at,
            "reassignment_grace_expires_at": reassignment_grace_expires_at,
            "reassignment_policy_version": "crm_sla_reassignment_v1",
            "reassignment_state": "disabled",
            "has_valid_management": False,
            "cycle_active": True,
            "lead_closed": False,
            "executive_current": executive,
        })

    return {
        "as_of": now_utc.isoformat(),
        "alert_cutover_used": alert_cutover.isoformat(),
        "total_cycles_evaluated": total_scanned,
        "current_window_cycles": len(cycles),
        "included": len(alerts),
        "excluded_by_reason": dict(excluded),
        "alerts": alerts,
        "provider_calls": 0,
        "writes": 0,
        "dry_run": True,
    }
