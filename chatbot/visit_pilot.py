"""Fail-closed real-transport visit pilot. Never enables commercial automation.

A single authorized executive, recipient and property. Owner availability is
synthetic and stays in the pilot collection; never modifies inventory or leads.
All network effects must use the checked pilot scope.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import re
from uuid import uuid4

from pymongo.errors import DuplicateKeyError

from .visit_automation_policy import valid_client_field, utc
from .visit_automation_evidence import client_reply, normalized

FLAG = "PROCASA_VISIT_PILOT_ENABLED"
COLLECTION = "crm_visit_pilot_cases"
ADMIN_ID = "69796bc4bbebf240378eb739"
ADMIN_PHONE = "+56983219804"
TEST_RUT = "99999999-9"
TERMINAL = {"cancelled", "manual_review", "order_sent", "alternatives_required", "closed"}


def scope():
    if os.getenv(FLAG, "0") != "1":
        return None
    phone = os.getenv("PROCASA_VISIT_PILOT_CLIENT_PHONE", "").strip()
    email = os.getenv("PROCASA_VISIT_PILOT_CLIENT_EMAIL", "").strip().lower()
    code = os.getenv("PROCASA_VISIT_PILOT_PROPERTY_CODE", "").strip()
    drive_parent = os.getenv("PROCASA_VISIT_PILOT_DRIVE_FOLDER", "").strip()
    channel = os.getenv("PROCASA_VISIT_PILOT_CHANNEL", "executive").strip()
    if channel not in {"office", "executive"}:
        return None
    if ((channel == "office") != (phone == ADMIN_PHONE) or not valid_client_field("phone", phone)
            or not valid_client_field("email", email)
            or not re.fullmatch(r"[0-9]{1,15}", code)
            or not re.fullmatch(r"[A-Za-z0-9_-]{10,128}", drive_parent)):
        return None
    return {"phone": phone, "email": email, "property_code": code, "actor_id": ADMIN_ID, "drive_parent": drive_parent, "channel": channel}


def authorized_actor(db, config):
    from bson import ObjectId
    user = db["usuarios"].find_one({"_id": ObjectId(config["actor_id"]),
        "is_active": True, "rol": "agente", "telefono": ADMIN_PHONE})
    if not user or not user.get("username") or (config["channel"] == "executive" and not (user.get("wasender") or {}).get("session_id")):
        return None
    return user


def open_case(db, *, username, owner_outcome="available", now=None):
    config = scope()
    if not config or owner_outcome not in {"available", "unavailable", "no_response"}:
        raise ValueError("pilot_disabled_or_invalid")
    actor = authorized_actor(db, config)
    if not actor or actor["username"] != username:
        raise PermissionError("pilot_actor_not_authorized")
    # Do not reuse a phone with an existing commercial record or owner identity.
    # A separate test lead is intentionally not created in the canonical CRM.
    variants = [config["phone"], config["phone"][1:], config["phone"][3:]]
    lead_query = {"$or": [
        {"phone": {"$in": variants}}, {"telefono": {"$in": variants}},
        {"prospecto.telefono": {"$in": variants}}, {"prospecto.phone": {"$in": variants}},
        {"phone_normalized": {"$in": variants}},
    ]}
    if config["channel"] == "office":
        lead_query["lifecycle.current_assignment_cycle_id"] = {"$exists": True, "$nin": [None, ""]}
    if db["leads"].find_one(lead_query, {"_id": 1}):
        raise ValueError("pilot_phone_has_commercial_record")
    staff_query = {"$or": [{"telefono": {"$in": variants}}, {"phone": {"$in": variants}}]}
    if config["channel"] == "office":
        staff_query["_id"] = {"$ne": actor["_id"]}
    if db["usuarios"].find_one(staff_query, {"_id": 1}):
        raise ValueError("pilot_phone_is_staff")
    if db["universo_cartera_prop360"].find_one({"$or": [
        {"datos_propietario.telefono": {"$in": variants}}, {"datos_propietario.fono_1": {"$in": variants}},
        {"datos_propietario.fono_2": {"$in": variants}}, {"datos_propietario.fono_3": {"$in": variants}},
        {"datos_propietario.telefonos": {"$in": variants}},
    ]}, {"_id": 1}):
        raise ValueError("pilot_phone_is_owner")
    now = now or datetime.now(timezone.utc)
    doc = {"_id": config["phone"], "case_id": uuid4().hex, **config,
        "username": username, "session_id": "office" if config["channel"] == "office" else str(actor["wasender"]["session_id"]),
        "state": "waiting_intent", "owner_outcome": owner_outcome,
        "opened_at": now, "expires_at": now + timedelta(hours=2), "revision": 0,
        "values": {"phone": config["phone"]}, "outstanding_fields": [],
        "schedule_question_pending": False, "inbox": [], "history": []}
    previous = db[COLLECTION].find_one({"_id": config["phone"]})
    if previous:
        if previous.get("state") not in TERMINAL:
            raise ValueError("pilot_case_already_exists")
        archive = {**previous, "_id": previous["case_id"]}
        try:
            db["crm_visit_pilot_history"].insert_one(archive)
        except DuplicateKeyError:
            pass
        if db[COLLECTION].replace_one({"_id": previous["_id"], "case_id": previous["case_id"],
                "state": previous["state"]}, doc).modified_count != 1:
            raise ValueError("pilot_case_changed")
    else:
        try:
            db[COLLECTION].insert_one(doc)
        except DuplicateKeyError:
            raise ValueError("pilot_case_already_exists")
    return {"case_id": doc["case_id"], "state": doc["state"]}


def scope_matches(doc, config):
    return bool(config and doc and all(doc.get(k) == v for k, v in config.items()))


def capture_inbound(db, *, session, phone, parsed, now=None):
    """Called only after signature, provider phone and active session verification."""
    config = scope()
    if not config or phone != config["phone"] or str(session.get("user_id")) != ADMIN_ID:
        return False
    if config["channel"] == "office" and str(session.get("session_id")) != "office":
        return False
    if config["channel"] == "executive" and str(session.get("session_id")) == "office":
        return False
    now = now or datetime.now(timezone.utc)
    row = db[COLLECTION].find_one({"_id": phone, "session_id": str(session.get("session_id")),
        "state": {"$in": ["waiting_intent", "collecting", "processing", "dispatching"]},
        "expires_at": {"$gt": now}})
    if not scope_matches(row, config):
        return False
    # Consume the pilot's own outbound echo without capturing it as customer input.
    if parsed.get("from_me"):
        return True
    occurred = utc(parsed.get("timestamp"))
    pid = parsed.get("provider_message_id")
    text = parsed.get("content")
    if (parsed.get("timestamp_source") != "provider" or not pid or not occurred
            or occurred < utc(row["opened_at"]) or occurred > now + timedelta(minutes=2)
            or not isinstance(text, str) or not text.strip() or len(text) > 4000):
        return True
    db[COLLECTION].update_one({"_id": phone, "case_id": row["case_id"],
        "inbox.provider_id": {"$ne": pid}, "history.provider_id": {"$ne": pid},
        "expires_at": {"$gt": now}, "state": {"$in": ["waiting_intent", "collecting", "processing", "dispatching"]}},
        {"$push": {"inbox": {"provider_id": pid, "text": text, "occurred_at": occurred}}})
    return True


def reduce_turn(row, event, *, now):
    """Pure transition; effects are explicit, never performed by this function."""
    from .visit_automation_policy import client_fields, preference_known
    from .visit_automation_messages import client_request_message
    previous = row.get("state")
    text = event["text"]
    parsed = client_reply(text, evidence_id=event["provider_id"], search_id=row["case_id"],
        now=now, authenticated=True, requested_fields=row.get("outstanding_fields", []),
        schedule_requested=row.get("schedule_question_pending", False))
    flags = parsed["flags"]
    if flags.get("status") == "cancelled" or flags.get("contact_allowed") is False:
        return {"state": "cancelled"}, None
    if flags:
        return {"state": "manual_review"}, None
    if previous == "waiting_intent":
        t = normalized(text)
        from .executive_conversation_intelligence import rule_intent
        if re.search(r"\b(?:no|nunca|quizas|tal vez|otra|otro)\b", t) or rule_intent(text) != "ASK_VISIT":
            return {"state": "waiting_intent"}, None
        if row["owner_outcome"] != "available":
            return {"state": "alternatives_required"}, {"kind": "admin_alert", "reason": row["owner_outcome"]}
    elif previous != "collecting" or parsed["review"]:
        return {"state": "manual_review"}, None
    values = dict(row.get("values") or {})
    new = parsed["values"]
    if new.get("rut") and re.sub(r"[.\-\s]", "", new["rut"]).upper() != TEST_RUT.replace("-", ""):
        return {"state": "manual_review"}, None
    if new.get("nombre") and "prueba" not in normalized(new["nombre"]).split():
        return {"state": "manual_review"}, None
    if new.get("email") and new["email"].lower() != row["email"]:
        return {"state": "manual_review"}, None
    # Never accept an unexpected correction to a previously verified identity.
    if any(k in values and values[k] != v for k, v in new.items()):
        return {"state": "manual_review"}, None
    values.update(new)
    preference = parsed["preference"] or row.get("preference")
    if parsed.get("preference_invalidated"):
        preference = None
    outstanding = [k for k in row.get("outstanding_fields", []) if k not in client_fields(values)]
    known = preference_known(preference, search_id=row["case_id"], now=now)
    pending = bool(row.get("schedule_question_pending")) and not known
    fields = client_fields(values)
    patch = {"state": "collecting", "values": values, "preference": preference,
        "outstanding_fields": outstanding, "schedule_question_pending": pending}
    if len(fields) == 4 and known:
        patch["state"] = "order_reserved"
        return patch, {"kind": "issue_order"}
    msg = client_request_message(verified_values=values, outstanding_fields=outstanding,
        schedule_known=known, schedule_pending=pending, confirmed_available=True)
    if msg:
        patch["outstanding_fields"] = list(dict.fromkeys(outstanding + [
            k for k in ("nombre", "rut", "email") if k not in fields]))
        patch["schedule_question_pending"] = not known
        return patch, {"kind": "client_message", "message": "[PILOTO PROCASA — prueba] " + msg}
    return patch, None
