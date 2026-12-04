"""Prospective commercial visit orchestration. Disabled unless explicitly cut over.

Only an authenticated new visit request opens a case. Owner chats are never
copied into leads; only correlated availability evidence is persisted.
"""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
import re
from uuid import uuid4

from pymongo.errors import DuplicateKeyError

from .visit_automation_policy import utc, availability_key, availability_state
from .visit_automation_store import (AVAILABILITY, reserve_owner_check, mark_owner_sent,
    mark_owner_uncertain, record_owner_response, reserve_owner_clarification,
    reserve_action, finish_action)
from .visit_automation_messages import owner_availability_message, owner_clarification_message
from .visit_automation_evidence import owner_reply_action
from .visit_handoff_context import visit_context, matching_visit
from .phone_utils import has_real_phone, normalize_phone_strict, phone_identity_variants
from .property_lookup import PROPERTY_COLLECTION_NAME
from .crm_executive_outbound import eligible_manual_session, OutboundBlocked
from .crm_executive_outbound_api import _session_status
from .document_executive_delivery import dispatch_document
from .broker_contact_role import broker_evidence
from .whatsapp_client import throttle_outgoing_message_sync

CASES = "crm_visit_commercial_cases"
OWNER_GUARD = "crm_visit_owner_contact_guard"
SESSION_GUARD = "crm_exec_silence_session_guard"


def cutover():
    if os.getenv("PROCASA_COMMERCIAL_VISITS_ENABLED", "0") != "1":
        return None
    return utc(os.getenv("PROCASA_COMMERCIAL_VISITS_CUTOVER_UTC"))


def enabled():
    return cutover() is not None


def _fingerprint(*parts):
    return sha256("\x1f".join(str(v) for v in parts).encode()).hexdigest()


def resolve_property(db, lead):
    """One active property, one operation, one unambiguous owner mobile."""
    code = str(lead.get("codigo_propiedad") or lead.get("codigo") or "")
    if not re.fullmatch(r"[0-9]{1,15}", code):
        return None
    rows = list(db[PROPERTY_COLLECTION_NAME].find({"codigo": {"$in": [code, int(code)]}},
        {"codigo": 1, "tipo_operacion": 1, "estado": 1, "disponible_prop360": 1,
         "datos_propietario": 1, "ubicacion": 1, "resumen": 1}).limit(2))
    if len(rows) != 1:
        return None
    prop = rows[0]
    state = prop.get("estado") or {}
    if state.get("disponible_prop360") is not True or str(state.get("estado_prop360") or "").casefold() != "activa" or prop.get("disponible_prop360") is False:
        return None
    op = str(lead.get("operacion") or (lead.get("prospecto") or {}).get("operacion") or "").casefold()
    operation = {"a": "Arriendo", "arriendo": "Arriendo", "v": "Venta", "venta": "Venta"}.get(op)
    types = prop.get("tipo_operacion") or {}
    if not operation or types.get(operation.lower()) is not True:
        return None
    # A dual-operation listing has ambiguous document terms in the existing
    # enrichment helper; do not automatically issue against that listing.
    if types.get("venta") is True and types.get("arriendo") is True:
        return None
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
    if not lead or lead.get("conversation_owner") != "human" or broker_evidence(lead):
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
    case_id = _fingerprint(lead_id, cycle_id, ctx["property_code"])
    row = {"_id": case_id, "lead_id": lead_id, "cycle_id": cycle_id,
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
    if not lead or lead.get("conversation_owner") != "human" or broker_evidence(lead):
        return None
    ctx = visit_context(lead, session_id=case["session_id"], now=now)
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
    if not prop:
        return None
    return lead, ctx, info, prop


def _owner_key(phone):
    return _fingerprint(phone)


def request_owner(db, case, prop, info, *, now, post=None):
    """One outstanding inquiry globally per owner phone; no blind repeat."""
    key = prop["key"]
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
    throttle_outgoing_message_sync()
    latest = current_case(db, case, datetime.now(timezone.utc))
    if not latest or latest[3]["key"] != key or latest[3]["terms_key"] != prop["terms_key"]:
        db[AVAILABILITY].update_one({"_id": key, "revision": revision, "status": "reserved"},
            {"$set": {"status": "failed", "reason": "superseded"}})
        db[OWNER_GUARD].update_one({"_id": guard, "token": token, "state": "open"}, {"$set": {"state": "idle"}})
        return "superseded"
    state, pid, reason = dispatch_document(latest[2]["session"], prop["phone"], message, post=post)
    if state == "accepted":
        if not mark_owner_sent(db, key=key, revision=revision, session_id=case["session_id"],
                provider_id=pid, now=datetime.now(timezone.utc)):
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
        if str(parsed["provider_message_id"]) != str(row["request_provider_id"]):
            db[AVAILABILITY].update_one({"_id": row["_id"], "revision": row["revision"], "status": "sent"},
                {"$set": {"requires_exact_reply": True}})
        return True
    # A repeat inquiry may be answered in reference to an older message;
    # require explicit property link or provider reply identity on rechecks.
    text = parsed["content"]
    link = f"https://www.procasa.cl/{row['code']}"
    explicit_link = bool(re.search(re.escape(link) + r"(?![0-9])", text))
    quoted = str(parsed.get("quoted_provider_message_id") or "")
    exact = quoted == str(row["request_provider_id"]) or explicit_link
    action = owner_reply_action(text.replace(link, "").strip(), correlated=True,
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
