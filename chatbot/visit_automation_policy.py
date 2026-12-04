"""Deterministic policy for visit automation, with no provider side effects.

Inputs must come from verified CRM records, not free text or a model alone.
A separate dispatcher must revalidate the current owner/cycle and execute
each action idempotently through the existing CRM transports.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import re
from zoneinfo import ZoneInfo

CHILE = ZoneInfo("America/Santiago")
AVAILABILITY_DAYS = {"Venta": 30, "Arriendo": 15}
OWNER_WAIT_BUSINESS_HOURS = 10
OPEN_OWNER_STATES = {"reserved", "sent", "delivery_unknown"}
CLOSED_VISIT_STATES = {"cancelled", "completed", "declined"}
REQUIRED_CLIENT_FIELDS = ("nombre", "rut", "email", "phone")


def utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    # PyMongo stores naive datetimes as UTC.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def availability_key(code, operation, owner_identity):
    """Owner identity is a verified stable identity/fingerprint, never a guess."""
    code = str(code or "")
    if not re.fullmatch(r"[0-9]{1,15}", code) or operation not in AVAILABILITY_DAYS or not owner_identity:
        raise ValueError("invalid_property_operation_or_owner")
    return sha256(f"{code}:{operation}:{owner_identity}".encode()).hexdigest()


def owner_deadline(sent_at):
    """One working day (10 Mon-Fri hours, 09:00–19:00 Chile time)."""
    return owner_business_deadline(sent_at, minutes=OWNER_WAIT_BUSINESS_HOURS * 60)


def owner_business_deadline(sent_at, *, minutes):
    start = utc(sent_at)
    if start is None:
        raise ValueError("invalid_sent_at")
    cursor = start.astimezone(CHILE)
    remaining = timedelta(minutes=minutes)
    while remaining > timedelta(0):
        opening = cursor.replace(hour=9, minute=0, second=0, microsecond=0)
        closing = opening.replace(hour=19)
        if cursor.weekday() >= 5 or cursor >= closing:
            cursor = opening + timedelta(days=1)
            continue
        cursor = max(cursor, opening)
        use = min(remaining, closing - cursor)
        cursor += use
        remaining -= use
    return cursor.astimezone(timezone.utc)


def availability_state(record, *, key, operation, now):
    """Return a status; stale availability never authorizes an order."""
    if operation not in AVAILABILITY_DAYS or not key:
        return "review"
    record = record or {}
    if record.get("_id") != key:
        return "needs_confirmation"
    status = record.get("status")
    if status in {"unavailable", "suspended", "reserved_property", "price_changed"}:
        # A negative commercial signal persists until a new verified update.
        return status
    now = utc(now)
    confirmed = utc(record.get("confirmed_at"))
    if status == "available":
        if (now and confirmed and confirmed <= now
                and now < confirmed + timedelta(days=AVAILABILITY_DAYS[operation])
                and record.get("evidence_provider_id") and record.get("verified") is True):
            return "available"
        return "needs_confirmation"
    if status in OPEN_OWNER_STATES:
        deadline = utc(record.get("deadline_at"))
        if not deadline or not now:
            return "review"
        if now >= deadline:
            return "no_response"
        return "awaiting_owner"
    if status in {"no_response", "failed"}:
        return status
    return "needs_confirmation"


def valid_rut(value):
    raw = re.sub(r"[.\-\s]", "", str(value or "")).upper()
    if not re.fullmatch(r"[0-9]{7,8}[0-9K]", raw):
        return False
    if int(raw[:-1]) == 0:
        return False
    total = sum(int(n) * (2 + i % 6) for i, n in enumerate(reversed(raw[:-1])))
    dv = 11 - total % 11
    return raw[-1] == ("0" if dv == 11 else "K" if dv == 10 else str(dv))


def valid_client_field(name, value):
    value = str(value or "").strip()
    if name == "nombre":
        return (len(value.split()) >= 2 and len(value) <= 160
                and all(c.isalpha() or c in " -'." for c in value)
                and value.casefold() not in {"sin nombre", "no informado", "cliente desconocido", "cliente whatsapp"})
    if name == "rut":
        return valid_rut(value)
    if name == "email":
        return len(value) <= 254 and bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value))
    if name == "phone":
        return bool(re.fullmatch(r"\+569[0-9]{8}", value))
    return False


def client_fields(verified_values):
    """Only values already attributed to this client by trusted callers."""
    return {k: str(verified_values[k]).strip() for k in REQUIRED_CLIENT_FIELDS
            if valid_client_field(k, verified_values.get(k))}


def preference_known(preference, *, search_id, now):
    """Reuse explicit general preferences across properties in the same search.

    Exact dates must not be reused after their expiration. A newer correction
    supersedes the old preference upstream; unknown/ambiguous is not flexible.
    """
    if not preference or not search_id or preference.get("search_id") != search_id:
        return False
    if preference.get("verified") is not True or not preference.get("evidence_id"):
        return False
    if preference.get("kind") == "flexible":
        return True
    if preference.get("kind") == "recurring":
        return bool(preference.get("days") and preference.get("time_ranges"))
    if preference.get("kind") == "specific":
        until = utc(preference.get("valid_until"))
        now = utc(now)
        return bool(until and now and until > now and preference.get("slots"))
    return False


def next_actions(case, availability, *, verified_values, preference, now):
    """Plan independently: availability, client data and time preferences.

    No confirmation of an appointment or automatic document signature.
    Do not re-request a field while a request for that field is outstanding.
    """
    if case.get("status") in CLOSED_VISIT_STATES or case.get("intent_active") is not True:
        return []
    if not case.get("property_code") or not case.get("owner_key") or not case.get("assignment_cycle_id"):
        return ["WAIT_FOR_CANONICAL_PROPERTY_OR_ASSIGNMENT"]
    if case.get("contact_allowed") is not True or case.get("human_takeover") is True:
        return ["MANUAL_REVIEW"]
    availability_status = availability_state(availability, key=case["owner_key"],
                                             operation=case.get("operation"), now=now)
    if availability_status in {"unavailable", "suspended", "reserved_property", "no_response"}:
        return [] if case.get("alternative_alert_recorded") else ["ALERT_ADMIN_ALTERNATIVES"]
    if availability_status in {"price_changed", "failed", "review"}:
        return ["MANUAL_REVIEW"]
    if case.get("data_collection_declined") is True:
        return ["MANUAL_REVIEW_CLIENT_PRIVACY"]
    if case.get("order_id"):
        return ["CONTINUE_COORDINATION"] if availability_status == "available" else ["MANUAL_REVIEW"]
    if availability_status == "available" and case.get("signature_mode") in {"physical", "declined"}:
        return ["CONTINUE_WITH_PHYSICAL_ORDER" if case["signature_mode"] == "physical" else "OFFER_PHYSICAL_ORDER"]
    actions = []
    if availability_status == "needs_confirmation":
        actions.append("REQUEST_OWNER_AVAILABILITY")
    if availability_status == "awaiting_owner":
        actions.append("WAIT_OWNER")
        actions.extend(owner_wait_alerts(case, availability, now=now))
    values = client_fields(verified_values or {})
    outstanding = set(case.get("outstanding_fields") or [])
    missing = [f for f in REQUIRED_CLIENT_FIELDS if f not in values]
    ask = [f for f in missing if f not in outstanding]
    # The customer's authenticated WhatsApp phone is not collected by asking
    # for another person's number; identity conflicts require human review.
    if "phone" in missing:
        return actions + ["MANUAL_REVIEW_CLIENT_IDENTITY"]
    schedule_known = preference_known(preference, search_id=case.get("search_id"), now=now)
    if availability_status == "available":
        if ask:
            actions.append({"REQUEST_CLIENT_FIELDS": ask})
        if not schedule_known and not case.get("schedule_question_pending"):
            actions.append("REQUEST_CLIENT_DAYS_AND_TIMES")
        if not missing and schedule_known:
            actions.append("ISSUE_ORDER_VIA_EXISTING_SERVICE")
    return actions


def admin_reason(availability_status):
    return {
        "unavailable": "Propiedad no disponible",
        "suspended": "Propietario suspendió las visitas",
        "reserved_property": "Propiedad reservada",
        "no_response": "Propietario sin respuesta",
    }.get(availability_status)


def owner_wait_alerts(case, record, *, now):
    """No owner reminder; only internal escalation while a verified inquiry waits.

    Alert flags are per visit case and must be reserved atomically by the
    dispatcher; the shared availability record remains unchanged.
    """
    sent = utc((record or {}).get("sent_at"))
    current = utc(now)
    if not sent or not current or record.get("status") != "sent":
        return []
    if current < sent or current >= owner_deadline(sent):
        return []
    actions = []
    if current >= owner_business_deadline(sent, minutes=30) and not case.get("owner_wait_exec_alert_recorded"):
        actions.append("ALERT_EXECUTIVE_OWNER_PENDING")
    if current >= owner_business_deadline(sent, minutes=120) and not case.get("owner_wait_admin_alert_recorded"):
        actions.append("ALERT_ADMIN_OWNER_PENDING")
    return actions
