"""Prospective commercial visit orchestration. Disabled unless explicitly cut over.

Only an authenticated new visit request opens a case. Owner chats are never
copied into leads; only correlated availability evidence is persisted.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
import re
from uuid import uuid4

from pymongo.errors import DuplicateKeyError

from .visit_automation_policy import CHILE, utc, availability_key, availability_state, owner_wait_alerts, owner_deadline
from .visit_automation_store import (AVAILABILITY, reserve_owner_check, mark_owner_sent,
    mark_owner_uncertain, record_owner_response, reserve_owner_clarification,
    reserve_action, finish_action)
from .visit_automation_messages import owner_availability_message, owner_clarification_message, signature_invitation
from .visit_automation_evidence import owner_reply_action
from .visit_handoff_context import visit_context, matching_visit, lead_operation
from .phone_utils import has_real_phone, normalize_phone_strict, phone_identity_variants
from .property_lookup import PROPERTY_COLLECTION_NAME
from .crm_executive_outbound import eligible_manual_session, OutboundBlocked
from .crm_executive_outbound_api import _session_status
from .document_executive_delivery import dispatch_document, office_session, send_document_invitation, resolve_document_owner_session
from .broker_contact_role import broker_evidence
from .whatsapp_client import throttle_outgoing_message_sync

CASES = "crm_visit_commercial_cases"
OWNER_GUARD = "crm_visit_owner_contact_guard"
SESSION_GUARD = "crm_exec_silence_session_guard"
logger = logging.getLogger(__name__)


def cutover():
    if os.getenv("PROCASA_COMMERCIAL_VISITS_ENABLED", "0") != "1":
        return None
    return utc(os.getenv("PROCASA_COMMERCIAL_VISITS_CUTOVER_UTC"))


def enabled():
    return cutover() is not None


def _fingerprint(*parts):
    return sha256("\x1f".join(str(v) for v in parts).encode()).hexdigest()


def recent_listing_evidence(prop, operation, now):
    """Only actual Prop360 registration/operation activation, not sync or price edits."""
    current = utc(now)
    if not current:
        return None
    candidates = []
    for event in prop.get("bitacora") or []:
        if not isinstance(event, dict):
            continue
        label = str(event.get("valor") or "").strip().casefold()
        if not (re.match(r"^propiedad nueva en " + operation.casefold() + r"(?:\s*:|\s*$)", label)
                or label == "se agregó la propiedad"):
            continue
        raw = event.get("fecha")
        try:
            stamp = datetime.strptime(str(raw), "%d/%m/%Y %H:%M:%S").replace(tzinfo=CHILE).astimezone(timezone.utc)
        except ValueError:
            stamp = utc(raw)
        if stamp and timedelta(0) <= current-stamp < timedelta(days=30):
            candidates.append(stamp)
    return max(candidates) if candidates else None


def _commercial_availability(record, prop, now):
    state = availability_state(record, key=prop["key"], operation=prop["operation"], now=now)
    # Explicit negative, pending, uncertain or conflicting evidence always wins.
    if state == "needs_confirmation" and (not record or record.get("status") in ("available", "superseded_recent_listing")):
        if recent_listing_evidence(prop["property"], prop["operation"], now):
            return "recent_listing"
    return state


def resolve_property(db, lead):
    """One active property, one operation, one unambiguous owner mobile."""
    code = str(lead.get("codigo_propiedad") or lead.get("codigo") or "")
    if not re.fullmatch(r"[0-9]{1,15}", code):
        return None
    rows = list(db[PROPERTY_COLLECTION_NAME].find({"codigo": {"$in": [code, int(code)]}},
        {"codigo": 1, "tipo_operacion": 1, "estado": 1, "disponible_prop360": 1,
         "datos_propietario": 1, "ubicacion": 1, "resumen": 1, "bitacora": 1}).limit(2))
    if len(rows) != 1:
        return None
    prop = rows[0]
    state = prop.get("estado") or {}
    if state.get("disponible_prop360") is not True or str(state.get("estado_prop360") or "").casefold() != "activa" or prop.get("disponible_prop360") is False:
        return None
    operation = lead_operation(lead)
    types = prop.get("tipo_operacion") or {}
    if not operation or types.get(operation.lower()) is not True:
        return None
    # Availability and document terms are keyed by the requested operation.
    owner = prop.get("datos_propietario") or {}
    if owner.get("opt_out") is True or owner.get("contact_allowed") is False:
        return None
    raw = [owner.get(k) for k in ("fono_1", "fono_2", "fono_3", "telefono")]
    if isinstance(owner.get("telefonos"), list):
        raw += owner["telefonos"]
    phones = {normalize_phone_strict(str(v)) for v in raw if v and has_real_phone(str(v))}
    phones = {p for p in phones if p and re.fullmatch(r"\+569\d{8}", p)}
    if len(phones) != 1:
        return None
    phone = phones.pop()
    # Do not intercept a dual-role owner/client chat, or contact the customer
    # as if they were the owner of the listing.
    if phone == normalize_phone_strict(lead.get("phone") or "") or db["leads"].find_one(
            {"phone": {"$in": phone_identity_variants(phone)}}, {"_id": 1}):
        return None
    identity = _fingerprint(phone, str(owner.get("rut") or "").strip().upper())
    if db[OWNER_GUARD].find_one({"_id": _fingerprint(phone), "opted_out": True}):
        return None
    terms = types.get("precio_" + operation.lower()) or {}
    price = terms.get("precio_publicado") or terms.get("precio_clp") or terms.get("precio_uf")
    if not price:
        return None
    terms_key = _fingerprint(operation, terms.get("moneda_publicada"), price)
    return {"code": code, "operation": operation, "phone": phone, "identity": identity,
            "name": owner.get("nombre"), "key": availability_key(code, operation, identity),
            "terms_key": terms_key, "property": prop}


def open_case(db, *, lead_id, cycle_id, owner_id, session_id, source, pending_message_id=None, now=None):
    now = now or datetime.now(timezone.utc)
    start = cutover()
    if not start or now < start:
        return None
    lead = db["leads"].find_one({"_id": lead_id, "lifecycle.current_assignment_cycle_id": cycle_id,
        "lifecycle.assigned_to_user_id": owner_id})
    if not lead or broker_evidence(lead):
        return None
    if source != "executive" and lead.get("conversation_owner") != "human":
        return None
    ctx = visit_context(lead, session_id=session_id, now=now)
    stamp = utc(ctx.get("evidence_at"))
    if (not ctx["active"] or ctx["blocked"] or ctx["review"] or ctx["source"] != source
            or not stamp or stamp < start or not timedelta(0) <= now-stamp <= timedelta(minutes=60 if source=="office" else 10)):
        return None
    if source == "executive":
        if ctx.get("last_customer_ref") != ctx.get("evidence_id") or not any(
            m.get("message_id") == pending_message_id and m.get("provider_message_id") == ctx["evidence_id"]
            and m.get("actor_type") == "customer" for m in lead.get("messages", []) if isinstance(m, dict)):
            return None
    if matching_visit(db, lead, ctx):
        return None
    # One case per assigned lead/property. Closed cases are never silently
    # reopened by old or reclassified messages.
    operation = lead_operation(lead)
    if not operation:
        return None
    legacy_id = _fingerprint(lead_id, cycle_id, ctx["property_code"])
    if db[CASES].find_one({"_id": legacy_id}, {"_id": 1}):
        return None  # Existing legacy case requires reconciliation, never duplicate it.
    case_id = _fingerprint(lead_id, cycle_id, ctx["property_code"], operation)
    row = {"_id": case_id, "lead_id": lead_id, "cycle_id": cycle_id, "operation": operation,
           "owner_id": owner_id, "session_id": str(session_id), "property_code": ctx["property_code"],
           "intent_ref": ctx["evidence_id"], "opened_at": now, "state": "pending", "due_at": now}
    try:
        db[CASES].insert_one(row)
    except DuplicateKeyError:
        return None
    return case_id


def current_case(db, case, now):
    lead = db["leads"].find_one({"_id": case["lead_id"],
        "lifecycle.current_assignment_cycle_id": case["cycle_id"],
        "lifecycle.assigned_to_user_id": case["owner_id"]})
    if not lead or broker_evidence(lead):
        return None
    ctx = visit_context(lead, session_id=case["session_id"], now=now)
    if ctx.get("source") != "executive" and lead.get("conversation_owner") != "human":
        return None
    if not ctx["active"] or ctx["blocked"] or ctx["review"] or ctx["property_code"] != case["property_code"]:
        return None
    # A human response after the case opened pauses automatic intervention.
    # Existing orders are separately reconciled before any document issuance.
    human = utc(ctx.get("last_human_at"))
    opened = utc(case["opened_at"])
    if human and human >= opened:
        return None
    try:
        info = eligible_manual_session(db, lead=lead, actor_user_id=case["owner_id"])
    except OutboundBlocked:
        return None
    if str(info["session"]["session_id"]) != case["session_id"]:
        return None
    prop = resolve_property(db, lead)
    if not prop or (case.get("operation") and case["operation"] != prop["operation"]):
        return None
    return lead, ctx, info, prop


def _owner_key(phone):
    return _fingerprint(phone)


def owner_send_due(now):
    """Earliest allowed send: daily 09:00 inclusive to 20:00 exclusive, Chile."""
    local = utc(now).astimezone(CHILE)
    opening = local.replace(hour=9, minute=0, second=0, microsecond=0)
    if local < opening:
        return opening.astimezone(timezone.utc)
    if local >= opening.replace(hour=20):
        return (opening + timedelta(days=1)).astimezone(timezone.utc)
    return utc(now)


def _request_owner(db, case, prop, info, *, now, post=None):
    """One outstanding inquiry globally per owner phone; no blind repeat."""
    if owner_send_due(now) > utc(now):
        return "owner_contact_hours"
    key = prop["key"]
    record = db[AVAILABILITY].find_one({"_id": key})
    if _commercial_availability(record, prop, now) == "recent_listing":
        return "recent_listing"
    if _session_status(info["session"]) != "connected":
        return "session_unavailable"
    guard = _owner_key(prop["phone"])
    token = uuid4().hex
    # Never recycle a lock for an unknown delivery. Release only after a
    # definitive answer or a recorded review by the responsible executive.
    previous = db[OWNER_GUARD].find_one({"_id": guard})
    if previous:
        changed = db[OWNER_GUARD].update_one({"_id": guard, "state": "idle", "opted_out": {"$ne": True}},
            {"$set": {"token": token, "key": key, "state": "open", "at": now}})
        if changed.modified_count != 1:
            return "owner_busy"
    else:
        try:
            db[OWNER_GUARD].insert_one({"_id": guard, "token": token, "key": key, "state": "open", "at": now})
        except DuplicateKeyError:
            return "owner_busy"
    if not reserve_owner_check(db, key=key, code=prop["code"], operation=prop["operation"],
            owner_identity=prop["identity"], session_id=case["session_id"], now=now, single_question=True):
        db[OWNER_GUARD].update_one({"_id": guard, "token": token, "state": "open"}, {"$set": {"state": "idle"}})
        return "already_requested"
    record = db[AVAILABILITY].find_one({"_id": key})
    revision = record["revision"]
    db[AVAILABILITY].update_one({"_id": key, "revision": revision, "status": "reserved"},
        {"$set": {"owner_guard": guard, "guard_token": token, "case_id": case["_id"],
                   "terms_key": prop["terms_key"], "requires_exact_reply": bool(previous)}})
    message = owner_availability_message(property_code=prop["code"], operation=prop["operation"],
        name=prop["name"], recheck=record.get("recheck") is True)
    db[AVAILABILITY].update_one({"_id": key, "revision": revision, "status": "reserved"},
        {"$set": {"request_content_sha256": sha256(message.encode()).hexdigest()}})
    throttle_outgoing_message_sync()
    latest = current_case(db, case, datetime.now(timezone.utc))
    if not latest or latest[3]["key"] != key or latest[3]["terms_key"] != prop["terms_key"] or matching_visit(db, latest[0], latest[1]):
        db[AVAILABILITY].update_one({"_id": key, "revision": revision, "status": "reserved"},
            {"$set": {"status": "failed", "reason": "superseded"}})
        db[OWNER_GUARD].update_one({"_id": guard, "token": token, "state": "open"}, {"$set": {"state": "idle"}})
        return "superseded"
    if recent_listing_evidence(latest[3]["property"], latest[3]["operation"], datetime.now(timezone.utc)):
        db[AVAILABILITY].update_one({"_id": key, "revision": revision, "status": "reserved"},
            {"$set": {"status": "superseded_recent_listing"}})
        db[OWNER_GUARD].update_one({"_id": guard, "token": token, "state": "open"}, {"$set": {"state": "idle"}})
        return "recent_listing"
    attempt_at = datetime.now(timezone.utc).replace(microsecond=0)
    if owner_send_due(attempt_at) > attempt_at:
        db[AVAILABILITY].update_one({"_id": key, "revision": revision, "status": "reserved"},
            {"$set": {"status": "deferred", "reason": "owner_contact_hours"}})
        db[OWNER_GUARD].update_one({"_id": guard, "token": token, "state": "open"},
            {"$set": {"state": "idle"}})
        return "owner_contact_hours"
    state, pid, reason = dispatch_document(latest[2]["session"], prop["phone"], message, post=post)
    if state == "accepted":
        if not mark_owner_sent(db, key=key, revision=revision, session_id=case["session_id"],
                provider_id=pid, now=attempt_at):
            return "delivery_unknown"
    elif state == "delivery_unknown":
        mark_owner_uncertain(db, key=key, revision=revision, session_id=case["session_id"])
    else:
        db[AVAILABILITY].update_one({"_id": key, "revision": revision, "status": "reserved"},
            {"$set": {"status": "failed", "reason": reason}})
        db[OWNER_GUARD].update_one({"_id": guard, "token": token, "state": "open"}, {"$set": {"state": "idle"}})
    return state


def owner_request_for_peer(db, session, phone, now):
    """A signed webhook may inspect text ONLY for an outstanding exact peer."""
    guard = db[OWNER_GUARD].find_one({"_id": _owner_key(phone), "state": "open"})
    if not guard:
        return None
    row = db[AVAILABILITY].find_one({"_id": guard["key"], "guard_token": guard["token"],
        "session_id": str(session["session_id"]), "status": "sent", "deadline_at": {"$gt": now}})
    if not row:
        return None
    case = db[CASES].find_one({"_id": row["case_id"], "owner_id": str(session["user_id"]),
        "state": "pending"})
    if not case:
        return None
    lead = db["leads"].find_one({"_id": case["lead_id"]})
    prop = resolve_property(db, lead or {})
    if not prop or prop["phone"] != phone or prop["key"] != row["_id"] or prop["terms_key"] != row.get("terms_key"):
        return None
    return row


def capture_owner_reply(db, session, phone, parsed, *, now=None):
    """Persist only classified evidence, not the owner's private conversation."""
    now = now or datetime.now(timezone.utc)
    row = owner_request_for_peer(db, session, phone, now)
    if not row or parsed.get("timestamp_source") != "provider":
        return False
    stamp = utc(parsed.get("timestamp"))
    if not stamp or not utc(row["sent_at"]) <= stamp <= now or not parsed.get("provider_message_id"):
        return False
    if parsed.get("from_me"):
        # An executive may have asked a different question in this chat.
        # Require an explicit reply reference before accepting a short answer.
        digest = sha256(parsed["content"].encode()).hexdigest()
        field = ("request_echo_id" if digest == row.get("request_content_sha256") else
                 "clarification_echo_id" if digest == row.get("clarification_content_sha256") else None)
        values = {field: parsed["provider_message_id"]} if field else {"requires_exact_reply": True}
        db[AVAILABILITY].update_one({"_id": row["_id"], "revision": row["revision"], "status": "sent"},
            {"$set": values})
        return True
    # A repeat inquiry may be answered in reference to an older message;
    # require explicit property link or provider reply identity on rechecks.
    text = parsed["content"]
    link = f"https://www.procasa.cl/{row['code']}"
    links = re.findall(r"https?://[^\s]+", text)
    explicit_link = len(links) == 1 and links[0].rstrip(".,") == link
    quoted = str(parsed.get("quoted_provider_message_id") or "")
    exact = bool(quoted and quoted in {str(row["request_provider_id"]), str(row.get("clarification_provider_id") or ""), str(row.get("request_echo_id") or ""), str(row.get("clarification_echo_id") or "")}) or explicit_link
    action = owner_reply_action(text.replace(link, "").strip() if explicit_link else text, correlated=True,
        unique_open_request=True, operation=row["operation"],
        single_question=row.get("single_question") is True,
        clarification_sent=row.get("clarification_reserved") is True)
    if (row.get("recheck") or row.get("requires_exact_reply")) and not exact and (action["action"] == "RECORD_VERIFIED_RESPONSE" or action["status"] == "price_changed"):
        action = {"status": "review", "action": "MANUAL_REVIEW"}
    scope = dict(key=row["_id"], revision=row["revision"], owner_identity=row["owner_identity"],
        session_id=row["session_id"], request_provider_id=row["request_provider_id"])
    if action["action"] == "RECORD_VERIFIED_RESPONSE" or action["status"] == "price_changed":
        if record_owner_response(db, **scope, evidence_provider_id=parsed["provider_message_id"],
                status=action["status"], now=now):
            db[OWNER_GUARD].update_one({"_id": row["owner_guard"], "token": row["guard_token"], "state": "open"}, {"$set": {"state": "idle"}})
    elif action["action"] == "SUPPRESS_OWNER_CONTACT":
        db[OWNER_GUARD].update_one({"_id": row["owner_guard"], "token": row["guard_token"]},
            {"$set": {"opted_out": True, "state": "suppressed"}})
        db[AVAILABILITY].update_one({"_id": row["_id"], "revision": row["revision"], "status": "sent"},
            {"$set": {"status": "failed", "reason": "owner_opted_out"}})
    else:
        db[AVAILABILITY].update_one({"_id": row["_id"], "revision": row["revision"], "status": "sent"},
            {"$set": {"reply_action": action["action"], "reply_evidence_id": parsed["provider_message_id"],
                      "reply_observed_at": now}})
    return True


def request_owner(db, case, prop, info, *, now, post=None):
    """Serialize owner sends against the existing automatic executive sender."""
    if owner_send_due(now) > utc(now):
        return "owner_contact_hours"
    token = uuid4().hex
    sid = case["session_id"]
    try:
        db[SESSION_GUARD].insert_one({"_id": sid, "token": token, "state": "sending",
            "at": now, "mode": "commercial_visit_owner"})
    except DuplicateKeyError:
        return "session_busy"
    uncertain = True
    try:
        result = _request_owner(db, case, prop, info, now=now, post=post)
        uncertain = result == "delivery_unknown"
        return result
    finally:
        if uncertain:
            db[SESSION_GUARD].update_one({"_id": sid, "token": token},
                {"$set": {"state": "paused", "reason": "owner_delivery_unknown"}})
        else:
            db[SESSION_GUARD].delete_one({"_id": sid, "token": token})


def clarify_owner(db, case, prop, info, record, *, now, post=None):
    """One clarification only for the original inquiry's authenticated sender."""
    if owner_send_due(now) > utc(now):
        return "owner_contact_hours"
    if record.get("case_id") != case["_id"] or record.get("session_id") != case["session_id"]:
        return
    if record.get("reply_action") != "CLARIFY_PROPERTY_ONCE" or record.get("clarification_reserved"):
        return
    token = uuid4().hex
    sid = case["session_id"]
    try:
        db[SESSION_GUARD].insert_one({"_id": sid, "token": token, "state": "sending",
            "at": now, "mode": "commercial_visit_clarification"})
    except DuplicateKeyError:
        return
    uncertain = False
    try:
        throttle_outgoing_message_sync()
        fresh_now = datetime.now(timezone.utc)
        if owner_send_due(fresh_now) > fresh_now:
            return "owner_contact_hours"
        latest = current_case(db, case, fresh_now)
        if not latest or latest[3]["key"] != prop["key"] or latest[3]["terms_key"] != prop["terms_key"]:
            return
        if not reserve_owner_clarification(db, key=record["_id"], revision=record["revision"],
            owner_identity=prop["identity"], session_id=sid,
            request_provider_id=record["request_provider_id"], now=fresh_now):
            return
        message = owner_clarification_message(property_code=prop["code"], operation=prop["operation"])
        match = {"_id": record["_id"], "revision": record["revision"], "status": "sent"}
        db[AVAILABILITY].update_one(match, {"$set": {
            "clarification_content_sha256": sha256(message.encode()).hexdigest()}})
        send_now = datetime.now(timezone.utc)
        if owner_send_due(send_now) > send_now:
            db[AVAILABILITY].update_one(match, {"$set": {"clarification_reserved": False},
                "$unset": {"clarification_reserved_at": "", "clarification_content_sha256": ""}})
            return "owner_contact_hours"
        uncertain = True
        state, pid, reason = dispatch_document(latest[2]["session"], prop["phone"], message, post=post)
        db[AVAILABILITY].update_one(match, {"$set": {"clarification_state": state,
            "clarification_provider_id": pid, "clarification_reason": reason}})
        uncertain = state == "delivery_unknown"
    finally:
        if uncertain:
            db[SESSION_GUARD].update_one({"_id": sid, "token": token},
                {"$set": {"state": "paused", "reason": "owner_clarification_unknown"}})
        else:
            db[SESSION_GUARD].delete_one({"_id": sid, "token": token})


def _finish_case(db, case, state, reason=None, **fields):
    db[CASES].update_one({"_id": case["_id"], "lease": case["lease"], "state": "pending"},
        {"$set": {"state": state, "reason": reason, "updated_at": datetime.now(timezone.utc),
                  **fields}, "$unset": {"lease": "", "lease_until": ""}})


def _defer(db, case, reason, **fields):
    db[CASES].update_one({"_id": case["_id"], "lease": case["lease"], "state": "pending"},
        {"$set": {"reason": reason, "due_at": datetime.now(timezone.utc)+timedelta(seconds=45),
                  **fields}, "$unset": {"lease": "", "lease_until": ""}})


async def _notify(db, case, *, action, reason, admin=False):
    """One internal alert per case/action. Never remind an unresponsive owner."""
    from .executive_session_admin_alerts import _pablo_recipient
    from bson import ObjectId
    if admin:
        recipient = await asyncio.to_thread(_pablo_recipient, db)
    else:
        user = await asyncio.to_thread(db["usuarios"].find_one,
            {"_id": ObjectId(case["owner_id"]), "is_active": True, "rol": "agente"})
        raw = (user or {}).get("telefono") or (user or {}).get("phone")
        recipient = normalize_phone_strict(str(raw)) if raw and has_real_phone(str(raw)) else None
    if not recipient:
        return
    key = await asyncio.to_thread(reserve_action, db, case_id=case["_id"], action=action, scope="internal")
    if not key:
        return
    state = "failed"
    try:
        session = await asyncio.to_thread(office_session, db)
        if session:
            await asyncio.to_thread(throttle_outgoing_message_sync)
            message = ("PROCASA | VISITA PENDIENTE\n"
                       f"{reason}\nPropiedad: https://www.procasa.cl/{case['property_code']}\n"
                       f"CRM: https://procasa-chatbot-yr8d.onrender.com/crm/lead-id/{case['lead_id']}")
            state, pid, _ = await asyncio.to_thread(dispatch_document, session, recipient, message)
            await asyncio.to_thread(finish_action, db, key=key,
                status=state if state in ("accepted","delivery_unknown") else "failed", reference=pid)
            return
    finally:
        if state == "failed":
            await asyncio.to_thread(finish_action, db, key=key, status="failed")


def _confirmed(db, prop, now):
    record = db[AVAILABILITY].find_one({"_id": prop["key"]})
    if record and record.get("terms_key") != prop["terms_key"]:
        return None
    state = _commercial_availability(record, prop, now)
    if state == "recent_listing":
        return {"source": "prop360_recent_listing", "activated_at": recent_listing_evidence(prop["property"], prop["operation"], now)}
    return record if state == "available" else None


async def issue_order(db, case, current):
    """Reuse the real document service, without fabricating request identity."""
    from bson import ObjectId
    from chatbot.storage import get_async_db
    import api_visitas
    lead, ctx, info, prop = current
    if ctx["missing"] or matching_visit(db, lead, ctx) or not _confirmed(db, prop, datetime.now(timezone.utc)):
        return "blocked", None
    actor = await asyncio.to_thread(db["usuarios"].find_one,
        {"_id": ObjectId(case["owner_id"]), "is_active": True, "rol": "agente"})
    if not actor or not actor.get("username"):
        return "blocked", None
    key = await asyncio.to_thread(reserve_action, db, case_id=case["_id"], action="ISSUE_ORDER", scope="document")
    if not key:
        return "existing_attempt", None
    values = ctx["values"]
    data = await api_visitas._enrich_with_property_data({
        "property_code": prop["code"], "cliente_nombre": values["nombre"],
        "cliente_rut": values["rut"], "email": values["email"], "phone": values["phone"],
        "origen": "CRM - Visita automática"}, operation_override=prop["operation"])
    if (data.get("_property_found") is not True or data.get("operacion") != prop["operation"]
            or not all(data.get(k) for k in ("property_comuna", "property_tipo", "precio"))):
        await asyncio.to_thread(finish_action, db, key=key, status="failed")
        return "property_terms_review", None

    async def recheck():
        fresh_now = datetime.now(timezone.utc)
        latest = await asyncio.to_thread(current_case, db, case, fresh_now)
        return bool(latest and latest[1]["values"] == values and not latest[1]["missing"]
                    and latest[3]["key"] == prop["key"] and latest[3]["terms_key"] == prop["terms_key"]
                    and await asyncio.to_thread(_confirmed, db, latest[3], fresh_now)
                    and not await asyncio.to_thread(matching_visit, db, latest[0], latest[1]))

    doc = None
    try:
        adb = get_async_db()
        doc = await api_visitas._create_visit_record(data, adb=adb, created_by=actor["username"],
            user_doc=actor, audit={"source": "visit_automation", "automation_case_id": case["_id"]},
            automation_id=case["_id"], before_insert=recheck)
        # Re-read current assignment and confirmed terms immediately before
        # handing off to the existing signature service.
        latest = await asyncio.to_thread(current_case, db, case, datetime.now(timezone.utc))
        if (not latest or latest[1]["values"] != values or latest[3]["key"] != prop["key"]
                or latest[3]["terms_key"] != prop["terms_key"]
                or not await asyncio.to_thread(_confirmed, db, latest[3], datetime.now(timezone.utc))):
            await asyncio.to_thread(finish_action, db, key=key, status="completed", reference=doc["visita_code"])
            return "created_review", doc["visita_code"]
        # This is the real existing invitation path; it records creator, token,
        # provider result and the configured document-specific contingency.
        token = uuid4().hex
        message = signature_invitation(name=values["nombre"], property_code=prop["code"],
            token=token, executive_name=actor["nombre"])
        await send_document_invitation(adb, collection="visitas", document=doc,
            username=actor["username"], phone=values["phone"], message=message,
            token=token, expiry=datetime.now(timezone.utc)+timedelta(hours=api_visitas.DOCUMENT_LINK_VALIDITY_HOURS),
            action="visita_sent", server_timestamp=api_visitas.SecurityContracts.generate_server_timestamp(),
            ip=None, ua=None)
        await asyncio.to_thread(finish_action, db, key=key, status="completed", reference=doc["visita_code"])
        return "order_sent", doc["visita_code"]
    except Exception as exc:
        logger.warning("COMMERCIAL_VISIT issuance_error=%s", type(exc).__name__)
        await asyncio.to_thread(finish_action, db, key=key, status="delivery_unknown" if doc else "failed",
                               reference=doc.get("visita_code") if doc else None)
        return "issuance_review", doc.get("visita_code") if doc else None


async def process_due(db, *, limit=3):
    """Bounded durable commercial queue; no historical scan and no blind retries."""
    from pymongo import ReturnDocument
    if not enabled():
        return []
    outcomes = []
    for _ in range(limit):
        now = datetime.now(timezone.utc)
        lease = uuid4().hex
        case = await asyncio.to_thread(db[CASES].find_one_and_update,
            {"state": "pending", "due_at": {"$lte": now}, "$or": [
                {"lease": {"$exists": False}}, {"lease_until": {"$lte": now}}]},
            {"$set": {"lease": lease, "lease_until": now+timedelta(minutes=10)}},
            sort=[("due_at", 1)], return_document=ReturnDocument.AFTER)
        if not case:
            break
        try:
            current = await asyncio.to_thread(current_case, db, case, now)
            if not current:
                await asyncio.to_thread(_finish_case, db, case, "manual_review", "assignment_property_or_contact_review")
                continue
            lead, ctx, info, prop = current
            if await asyncio.to_thread(matching_visit, db, lead, ctx):
                await asyncio.to_thread(_finish_case, db, case, "completed", "existing_order")
                continue
            record = await asyncio.to_thread(db[AVAILABILITY].find_one, {"_id": prop["key"]})
            if record and record.get("terms_key") != prop["terms_key"]:
                await _notify(db, case, action="TERMS_REVIEW", reason="Cambió la propiedad o sus condiciones. Revisar disponibilidad.", admin=True)
                await asyncio.to_thread(_finish_case, db, case, "manual_review", "terms_changed")
                continue
            state = _commercial_availability(record, prop, now)
            if state == "needs_confirmation" and now >= owner_deadline(case["opened_at"]):
                await _notify(db, case, action="OWNER_QUEUE_TIMEOUT", reason="Consulta de disponibilidad pendiente de revisión.", admin=True)
                await asyncio.to_thread(_finish_case, db, case, "manual_review", "owner_queue_timeout")
            elif state == "needs_confirmation":
                due = owner_send_due(now)
                if due > now:
                    await asyncio.to_thread(_defer, db, case, "owner_contact_hours", due_at=due)
                else:
                    result = await asyncio.to_thread(request_owner, db, case, prop, info, now=now)
                    if result == "owner_contact_hours":
                        await asyncio.to_thread(_defer, db, case, result,
                            due_at=owner_send_due(datetime.now(timezone.utc)))
                    else:
                        await asyncio.to_thread(_defer, db, case, result)
            elif state == "awaiting_owner":
                if record.get("reply_action") == "CLARIFY_PROPERTY_ONCE" and not record.get("clarification_reserved"):
                    if owner_send_due(now) <= now:
                        await asyncio.to_thread(clarify_owner, db, case, prop, info, record, now=now)
                if record.get("reply_action") in ("ALERT_EXECUTIVE", "MANUAL_REVIEW"):
                    await _notify(db, case, action="OWNER_REPLY_REVIEW", reason="Respuesta del propietario requiere su gestión.")
                for action in owner_wait_alerts(case, record, now=now):
                    await _notify(db, case, action=action, reason="Propietario aún no confirma disponibilidad.",
                                  admin=action == "ALERT_ADMIN_OWNER_PENDING")
                await asyncio.to_thread(_defer, db, case, "awaiting_owner")
            elif state in ("available", "recent_listing"):
                if state == "recent_listing":
                    await asyncio.to_thread(db[CASES].update_one, {"_id": case["_id"], "lease": lease},
                        {"$set": {"availability_basis": "prop360_recent_listing",
                                  "operation_activated_at": recent_listing_evidence(prop["property"], prop["operation"], now)}})
                if ctx["missing"]:
                    if now >= owner_deadline(case["opened_at"]):
                        await _notify(db, case, action="MISSING_CLIENT_DATA", reason="Cliente no completó antecedentes para la orden.")
                        await asyncio.to_thread(_finish_case, db, case, "manual_review", "missing_client_data")
                    else:
                        await asyncio.to_thread(_defer, db, case, "waiting_client_data")
                else:
                    result, code = await issue_order(db, case, current)
                    await asyncio.to_thread(_finish_case, db, case,
                        "completed" if result == "order_sent" else "manual_review", result, order_code=code)
            else:
                await _notify(db, case, action="AVAILABILITY_REVIEW",
                    reason="Disponibilidad sin confirmar o propiedad no disponible. Revisar alternativas.", admin=True)
                await asyncio.to_thread(_finish_case, db, case, "manual_review", state)
            outcomes.append(state)
        except Exception as exc:
            logger.warning("COMMERCIAL_VISIT worker_error=%s", type(exc).__name__)
            await asyncio.to_thread(_finish_case, db, case, "manual_review", "worker_error")
    return outcomes
