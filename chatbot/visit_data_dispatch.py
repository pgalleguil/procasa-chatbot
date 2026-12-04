"""Prospective data request after an explicit visit intent in executive chat.

No document creation, owner availability assertion, or human SLA credit.
Use existing sender/assignment/permission guards and a single durable attempt.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
import logging
from uuid import uuid4

from pymongo.errors import DuplicateKeyError

from .visit_handoff_context import visit_context, data_question, matching_visit
from .visit_automation_policy import utc
from .crm_executive_outbound import OUTBOX, OutboundBlocked, eligible_manual_session
from .broker_contact_role import broker_evidence
from .document_executive_delivery import dispatch_document
from .crm_executive_outbound_api import _session_status
from .whatsapp_client import throttle_outgoing_message_sync

MODE = "crm_visit_data_api"
SESSION_GUARD = "crm_exec_silence_session_guard"
logger = logging.getLogger(__name__)


def enabled():
    return os.getenv("PROCASA_VISIT_DATA_REQUESTS_ENABLED", "0") == "1"


def candidate(lead, *, session_id, pending_message_id, now):
    """Only a new explicit request, not old history, a question or a replay."""
    context = visit_context(lead, session_id=session_id, now=now)
    if (not context["active"] or context["blocked"] or context["review"]
            or context["source"] != "executive"
            or context.get("last_customer_ref") != context.get("evidence_id")
            or context.get("last_auto_question_at")
            or not pending_message_id):
        return None
    stamp = utc(context.get("evidence_at"))
    human = utc(context.get("last_human_at"))
    if not stamp or not (timedelta(0) <= now - stamp <= timedelta(minutes=10)):
        return None
    if human and human >= stamp:
        return None
    ref = context["evidence_id"]
    if not any(m.get("message_id") == pending_message_id and m.get("provider_message_id") == ref
               and m.get("actor_type") == "customer" and m.get("channel") == "executive_whatsapp"
               for m in lead.get("messages", []) if isinstance(m, dict)):
        return None
    message = data_question(context)
    if not message:
        return None
    return context, "Perfecto. " + message + " Antes de emitirla, necesitamos confirmar que la propiedad sigue disponible."


def maybe_send(db, *, lead_id, cycle_id, owner_id, session_id, pending_message_id, now=None, post=None):
    if not enabled():
        return "disabled"
    now = now or datetime.now(timezone.utc)
    scope = {"_id": lead_id, "lifecycle.current_assignment_cycle_id": cycle_id,
             "lifecycle.assigned_to_user_id": owner_id}
    lead = db["leads"].find_one(scope)
    if not lead or broker_evidence(lead):
        return "blocked"
    planned = candidate(lead, session_id=session_id, pending_message_id=pending_message_id, now=now)
    if not planned:
        return "not_candidate"
    context, message = planned
    if matching_visit(db, lead, context):
        return "order_exists"
    try:
        info = eligible_manual_session(db, lead=lead, actor_user_id=owner_id)
    except OutboundBlocked:
        return "sender_blocked"
    session = info["session"]
    if str(session["session_id"]) != str(session_id) or _session_status(session) != "connected":
        return "session_unavailable"
    # Serialize against the existing executive followup worker, and preserve
    # its paused state if it has an unresolved delivery.
    lock = str(uuid4())
    try:
        db[SESSION_GUARD].insert_one({"_id": str(session_id), "token": lock, "state": "sending",
                                     "at": now, "mode": MODE})
    except DuplicateKeyError:
        return "session_busy"
    uncertain = False
    try:
        throttle_outgoing_message_sync()
        fresh = db["leads"].find_one(scope)
        fresh_now = max(now, datetime.now(timezone.utc))
        if not fresh or broker_evidence(fresh):
            return "superseded"
        checked = candidate(fresh, session_id=session_id, pending_message_id=pending_message_id, now=fresh_now)
        if not checked or checked[1] != message or matching_visit(db, fresh, checked[0]):
            return "superseded"
        try:
            current = eligible_manual_session(db, lead=fresh, actor_user_id=owner_id)
        except OutboundBlocked:
            return "sender_blocked"
        if str(current["session"]["session_id"]) != str(session_id):
            return "session_changed"
        key = sha256(f"{MODE}:{lead_id}:{cycle_id}:{context['property_code']}".encode()).hexdigest()
        try:
            db[OUTBOX].insert_one({"_id": key, "mode": MODE, "lead_id": lead_id,
                "executive_id": owner_id, "assignment_cycle_id": cycle_id,
                "session_id": str(session_id), "state": "provider_attempt",
                "attempted_at": fresh_now, "content_sha256": sha256(message.encode()).hexdigest()})
        except DuplicateKeyError:
            return "duplicate"
        # Reservation exists before the POST, including for an early webhook echo.
        uncertain = True
        state, pid, reason = dispatch_document(current["session"], info["recipient"], message, post=post)
        db[OUTBOX].update_one({"_id": key}, {"$set": {"state": state,
            "provider_message_id": pid, "reason": reason, "provider_result_at": datetime.now(timezone.utc)}})
        if state != "accepted":
            uncertain = state == "delivery_unknown"
            return state
        entry = {"message_id": str(uuid4()), "lead_id": str(lead_id),
            "conversation_id": fresh.get("conversation_id"), "role": "assistant",
            "actor_type": "automation", "actor_id": owner_id, "automatic": True,
            "assigned_executive_id": owner_id, "assignment_cycle_id": cycle_id,
            "channel": "executive_whatsapp", "source": MODE, "visit_dispatch_id": key,
            "wasender_session_id": str(session_id), "provider_message_id": pid,
            "content": message, "timestamp": datetime.now(timezone.utc).isoformat(),
            "timestamp_source": "crm_api_accepted", "delivery_status": "accepted"}
        db["leads"].update_one({**scope, "phone": fresh["phone"],
            "messages.visit_dispatch_id": {"$ne": key}}, {"$push": {"messages": entry}})
        uncertain = False
        return "accepted"
    finally:
        if uncertain:
            db[SESSION_GUARD].update_one({"_id": str(session_id), "token": lock},
                {"$set": {"state": "paused", "reason": "visit_delivery_unknown"}})
        else:
            db[SESSION_GUARD].delete_one({"_id": str(session_id), "token": lock})
