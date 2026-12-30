"""Explicit, isolated commercial WhatsApp threads for assigned captaciones.

Never infer ownership from text, scan private chats, or mutate CRM lead/SLA
or captacion management counters. Capture starts on explicit commercial send,
not on saving a contact phone.
"""
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import os
import re
import logging

logger = logging.getLogger(__name__)

from bson import ObjectId
from pymongo.errors import DuplicateKeyError
import requests

from config import Config
from captacion_kpis import VISIBLE_CLASSIFICATION_STATES, is_terminal_captacion_state
from captacion_visibility import apply_captacion_visibility
from .phone_utils import has_real_phone, normalize_phone_strict, phone_identity_variants
from .whatsapp_client import normalize_whatsapp_recipient, _provider_message_id

THREADS = "captacion_whatsapp_threads"
MESSAGES = "captacion_whatsapp_messages"
DISPATCHES = "captacion_whatsapp_dispatches"
ORIGIN_EXECUTIVE = "EXECUTIVE"
ORIGIN_CENTRAL = "CENTRAL_AUTOMATED"
SUPPRESSIONS = "captacion_marketing_suppressions"
PENDING_TIME = "captacion_whatsapp_pending_events"


class Blocked(ValueError):
    pass


def enabled():
    return os.getenv("PROCASA_CAPTACION_WA_ENABLED", "0") == "1"


def send_enabled():
    return enabled() and os.getenv("PROCASA_CAPTACION_WA_SEND_ENABLED", "0") == "1"


def _now():
    return datetime.now(timezone.utc)


def _hash(*parts):
    return sha256("\x1f".join(str(p) for p in parts).encode()).hexdigest()


def _phone(doc):
    details = doc.get("details") or {}
    # Use the contact saved through the existing form, never raw portal data.
    saved = details.get("whatsapp_phone")
    if not saved or not has_real_phone(str(saved)):
        raise Blocked("guardar_telefono_primero")
    values = [saved] + [doc.get(k) for k in ("telefono_normalizado", "phone_normalized")]
    values = [v for v in values if v not in (None, "")]
    phones = {normalize_phone_strict(str(v)) for v in values if has_real_phone(str(v))}
    if len(phones) != 1 or any(not has_real_phone(str(v)) for v in values):
        raise Blocked("contacto_no_verificado")
    return phones.pop()


def _lookup_property(db, property_id):
    ids = [str(property_id)]
    if ObjectId.is_valid(str(property_id)):
        ids.append(ObjectId(str(property_id)))
    collection = Config.get_captacion_collection(db)
    rows = list(collection.find({"_id": {"$in": ids}}).limit(2))
    if len(rows) != 1:
        raise Blocked("captacion_no_disponible")
    return rows[0]


def _assignment_cycle(doc):
    return str((doc.get("gestion") or {}).get("assignment_cycle_id") or "")


def _property(db, property_id, owner_id, *, active=True):
    if not ObjectId.is_valid(str(owner_id)):
        raise Blocked("ejecutivo_no_autorizado")
    doc = _lookup_property(db, property_id)
    collection = Config.get_captacion_collection(db)
    gestion = doc.get("gestion") or {}
    if str(gestion.get("ejecutivo_id") or "") != str(owner_id):
        raise Blocked("captacion_no_asignada")
    if not _assignment_cycle(doc):
        raise Blocked("ciclo_asignacion_no_verificado")
    if active:
        state = (doc.get("classification") or {}).get("final_state") or (doc.get("classification") or {}).get("state") or doc.get("classification_state") or (doc.get("details") or {}).get("classification_state")
        if (state not in VISIBLE_CLASSIFICATION_STATES or gestion.get("known_broker_auto_match")
                or any(is_terminal_captacion_state(gestion.get(k)) for k in ("estado", "estado_captacion"))
                or not collection.find_one(apply_captacion_visibility({"_id": doc["_id"]}), {"_id": 1})):
            raise Blocked("captacion_no_elegible")
    return doc, _phone(doc)


def _property_for_inbound(db, property_id, owner_id):
    try:
        return _property(db, property_id, owner_id)
    except Blocked as exc:
        if str(exc)!="captacion_no_elegible":raise
        doc,phone=_property(db,property_id,owner_id,active=False)
        g=doc.get("gestion") or {}; marker=g.get("respuesta_centralizada") or {}
        if (marker.get("source")==ORIGIN_CENTRAL and marker.get("assignment_cycle_id")==_assignment_cycle(doc)
            and marker.get("applied_state")==g.get("estado")==g.get("estado_captacion")
            and is_terminal_captacion_state(g.get("estado"))):
            return doc,phone
        raise


def _sync_central_reply(db,row):
    try:
        from .captacion_reply_status import central_reply_projection
        central_reply_projection(db,row,apply=True)
    except Exception:
        logger.exception("CAPTACION_CENTRAL_REPLY_STATE_FAILED")


def _session_for_user(db, owner_id):
    from .executive_whatsapp_audit import _session
    if not enabled() or not ObjectId.is_valid(str(owner_id)):
        raise Blocked("integracion_no_disponible")
    user = db["usuarios"].find_one({"_id": ObjectId(str(owner_id)), "rol": "agente", "is_active": True})
    if not user:
        raise Blocked("ejecutivo_no_autorizado")
    sid = str((user.get("wasender") or {}).get("session_id") or "")
    session = _session(db, sid)
    if (not session or session.get("user_id") != str(owner_id) or not session.get("capture_enabled")
            or os.getenv("PROCASA_EXEC_AUDIT_ENABLED") != "1"
            or os.getenv("PROCASA_EXEC_AUDIT_WRITE_ENABLED") != "1"):
        raise Blocked("sesion_no_disponible")
    return user, session


def _conflict(db, session, phone):
    # A phone shared with any known lead is intentionally not routed to this
    # pilot. Also leave pending visit inquiries to their existing handler.
    if db["leads"].find_one({"phone": {"$in": phone_identity_variants(phone)}}, {"_id": 1}):
        return True
    from .commercial_visit_orchestration import enabled as visit_enabled, owner_request_for_peer
    return bool(visit_enabled() and owner_request_for_peer(db, session, phone, _now()))


def _thread_key(session, phone):
    return _hash(session["session_id"], phone)


def _same_thread(row, doc, session, phone):
    return bool(row and row.get("property_id") == doc["_id"] and
                row.get("executive_id") == session["user_id"] and row.get("phone") == phone
                and row.get("session_id") == str(session["session_id"])
                and bool(_assignment_cycle(doc))
                and row.get("assignment_cycle_id") == _assignment_cycle(doc))



def contact_opted_out(db, phone, doc=None):
    """Global within Captaciones: a verified STOP survives property/session changes."""
    restriction = (doc or {}).get("contact_restrictions") or {}
    gestion = (doc or {}).get("gestion") or {}
    if restriction.get("marketing_opt_out") is True or (doc or {}).get("opt_out") is True or gestion.get("opt_out") is True:
        return True
    collection = db.get(SUPPRESSIONS) if isinstance(db, dict) else db[SUPPRESSIONS]
    if collection is not None:
        row = collection.find_one({"_id": _hash("captacion-marketing-opt-out", phone)}, {"blocked": 1})
        if row and row.get("blocked") is True:
            return True
    legacy = db[THREADS].find_one({"phone": phone, "opt_out": True}, {"phone": 1, "opt_out": 1})
    return bool(legacy and legacy.get("phone") == phone and legacy.get("opt_out") is True)


def _record_opt_out(db, row, doc, session, phone, parsed, stamp):
    # Only called for a verified inbound response on an authorized linked
    # conversation, never for internal admin tests or unlinked private chats.
    db[SUPPRESSIONS].update_one({"_id": _hash("captacion-marketing-opt-out", phone)},
        {"$setOnInsert": {"blocked": True, "reason": "EXPLICIT_STOP",
            "property_id": doc["_id"], "session_id": session["session_id"],
            "provider_message_id": parsed["provider_message_id"], "requested_at": stamp}}, upsert=True)
    Config.get_captacion_collection(db).update_one({"_id": doc["_id"],
        "gestion.assignment_cycle_id": _assignment_cycle(doc),
        "gestion.ejecutivo_id": (doc.get("gestion") or {}).get("ejecutivo_id")},
        {"$set": {"contact_restrictions.marketing_opt_out": True,
                  "contact_restrictions.marketing_opt_out_source": "captacion_whatsapp",
                  "contact_restrictions.marketing_opt_out_at": stamp}})
    db[THREADS].update_one({"_id": row["_id"], "linked_at": row["linked_at"]},
        {"$set": {"opt_out": True, "active": False}})


def link(db, owner_id, property_id):
    user, session = _session_for_user(db, owner_id)
    doc, phone = _property(db, property_id, owner_id)
    if contact_opted_out(db, phone, doc):
        raise Blocked("contacto_no_autoriza")
    if _conflict(db, session, phone):
        raise Blocked("contacto_con_otro_flujo")
    key = _thread_key(session, phone)
    row = {"_id": key, "property_id": doc["_id"], "executive_id": str(owner_id),
           "session_id": str(session["session_id"]), "phone": phone, "active": True,
           "assignment_cycle_id": _assignment_cycle(doc),
           "linked_at": _now()}
    try:
        db[THREADS].insert_one(row)
    except DuplicateKeyError:
        existing = db[THREADS].find_one({"_id": key})
        if not _same_thread(existing, doc, session, phone):
            raise Blocked("contacto_vinculado_a_otra_captacion") from None
        if existing.get("opt_out"):
            raise Blocked("contacto_no_autoriza") from None
        db[THREADS].update_one({"_id": key, "active": False, "opt_out": {"$ne": True}},
                               {"$set": {"active": True, "linked_at": _now()}, "$unset": {"verified_lid": "", "verified_lid_at": ""}})
    return {"status": "linked"}


def unlink(db, owner_id, property_id):
    _, session = _session_for_user(db, owner_id)
    doc, phone = _property(db, property_id, owner_id, active=False)
    db[THREADS].update_one({"_id": _thread_key(session, phone), "property_id": doc["_id"],
                            "executive_id": str(owner_id), "assignment_cycle_id": _assignment_cycle(doc)},
                           {"$set": {"active": False}})
    return {"status": "unlinked"}


# Short-lived, isolated internal test. No real listing, lead, dispatch,
# management event or commercial counters may be modified by this route.
QA_SESSION = "133286"
QA_PROPERTIES = "captacion_wa_qa_properties"
QA_THREADS = "captacion_wa_qa_threads"
QA_MESSAGES = "captacion_wa_qa_messages"
QA_DISPATCHES = "captacion_wa_qa_dispatches"
QA_SUPPRESSIONS = "captacion_wa_qa_suppressions"
QA_PENDING_TIME = "captacion_wa_qa_pending_events"
QA_TEXT = "Prueba t\u00e9cnica PROCASA. Por favor responde OK"


class _QACaptureDB:
    """Reuse the actual capture implementation with an isolated write namespace."""
    def __init__(self, db):
        self.db = db

    def __getitem__(self, name):
        return self.db[{
            Config.CAPTACION_COLLECTION_NAME: QA_PROPERTIES,
            THREADS: QA_THREADS, MESSAGES: QA_MESSAGES, DISPATCHES: QA_DISPATCHES, SUPPRESSIONS: QA_SUPPRESSIONS, PENDING_TIME: QA_PENDING_TIME,
        }.get(name, name)]


def _qa_collection(db):
    # Dict-backed unit fixtures can omit the optional test collection.
    return db.get(QA_THREADS) if isinstance(db, dict) else db[QA_THREADS]


def _qa_valid(row, phone, now):
    if not row or row.get("qa_internal") is not True or row.get("active") is not True:
        return False
    opened, expires = row.get("linked_at"), row.get("expires_at")
    if not isinstance(opened, datetime) or not isinstance(expires, datetime):
        return False
    if opened.tzinfo is None:
        opened = opened.replace(tzinfo=timezone.utc)
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return (row.get("session_id") == QA_SESSION and row.get("phone") == phone
            and row.get("_id") == _hash(QA_SESSION, phone)
            and isinstance(row.get("assignment_cycle_id"), str)
            and row["assignment_cycle_id"].startswith("qa-")
            and opened <= now < expires <= opened + timedelta(minutes=15))


def qa_scope(db, phone):
    if not enabled():
        return None
    coll = _qa_collection(db)
    if coll is None:
        return None
    row = coll.find_one({"_id": _hash(QA_SESSION, phone), "active": True,
                         "qa_internal": True})
    return row if _qa_valid(row, phone, _now()) else None


def qa_office_message(db, phone, text, from_me):
    """The duplicate office delivery must not create a lead for the test peer.

    Only exact test text or OK, within a live explicit scope, are suppressed.
    No private message or commercial contact is put in this test collection.
    """
    if (from_me and text != QA_TEXT) or (not from_me and text.strip().casefold() != "ok"):
        return False
    row = qa_scope(db, phone)
    if not row:
        return False
    # Never suppress ordinary inbound processing if a real lead has appeared.
    return not bool(db["leads"].find_one({"phone": {"$in": phone_identity_variants(phone)}}, {"_id": 1}))


def qa_resolve_lid(db, session, lid):
    if str(session.get("session_id")) != QA_SESSION or not enabled():
        return None
    coll = _qa_collection(db)
    if coll is None:
        return None
    rows = list(coll.find({"session_id": QA_SESSION, "executive_id": session["user_id"],
                           "active": True, "qa_internal": True,
                           "expires_at": {"$gt": _now()}}).limit(2))
    if len(rows) != 1 or not _qa_valid(rows[0], rows[0].get("phone"), _now()):
        return None
    phone = rows[0]["phone"]
    # Existing exact-session reverse resolver, with the same active assignment
    # and conflict checks, but only against the isolated test collection.
    return resolve_linked_lid(_QACaptureDB(db), session, lid)


def qa_capture_signed(db, session, phone, payload, lid=None):
    if str(session.get("session_id")) != QA_SESSION:
        return None
    row = qa_scope(db, phone)
    if not row or row.get("executive_id") != session["user_id"]:
        return None
    from .executive_pilot_webhook import _parse_message
    normalized = ({**payload, "event": "messages.upsert"}
                  if payload.get("event") == "message.sent" else payload)
    parsed = _parse_message(normalized, phone, lid)
    if not parsed:
        return "captacion_qa_ignored"
    content = parsed["content"]
    if ((parsed["from_me"] and content != QA_TEXT)
            or (not parsed["from_me"] and content.strip().casefold() != "ok")):
        return "captacion_qa_ignored"
    # Never accept a delivery if a real lead/visit workflow conflicts.
    if _conflict(db, session, phone):
        return "captacion_qa_conflict"
    result = capture_signed(_QACaptureDB(db), session, phone, normalized, lid)
    return "captacion_qa_" + (result or "not_captured")


def _capture_diagnostic(session, reason):
    # Only fixed enums; no contact, property, payload or chat identifiers.
    from .executive_whatsapp_audit import _audit_diagnostic
    _audit_diagnostic(session, reason)


def resolve_linked_lid(db, session, lid):
    """Resolve an otherwise unmapped LID only against explicit active commercial links.

    This does not authorize capture by itself. The existing capture_signed path
    repeats the exact property/cycle/session/phone/conflict checks before parsing.
    Never query reverse identity for a raw listing phone or a private chat peer.
    """
    from .executive_whatsapp_audit import _cached_lid_from_pn, _LID
    if (not enabled() or not _LID.fullmatch(str(lid or ""))
            or os.getenv("PROCASA_EXEC_AUDIT_REVERSE_LID_ENABLED", "1") != "1"):
        return None
    try:
        _, current = _session_for_user(db, session["user_id"])
    except Blocked:
        return None
    if (current["session_id"] != session["session_id"]
            or current.get("token") != session.get("token")):
        return None
    # Like leads.whatsapp_verified_lid, a successful signed capture records
    # the independently verified LID. Revalidate the entire business scope
    # before trusting this durable alias after a process restart.
    alias_rows = list(db[THREADS].find({
        "session_id": str(session["session_id"]), "executive_id": session["user_id"],
        "active": True, "verified_lid": lid, "opt_out": {"$ne": True},
    }).limit(3))
    alias_rows = [row for row in alias_rows if row.get("verified_lid") == lid]
    if len(alias_rows) > 1:
        _capture_diagnostic(session, "captacion_link_conflict")
        return None
    if len(alias_rows) == 1:
        row = alias_rows[0]
        try:
            doc, phone = _property_for_inbound(db, row["property_id"], session["user_id"])
            if (row["_id"] == _thread_key(session, phone)
                    and _same_thread(row, doc, session, phone)
                    and not _conflict(db, session, phone)):
                _capture_diagnostic(session, "captacion_lid_reverse_verified")
                return phone
        except (Blocked, KeyError):
            pass
        return None
    # Current user/session, explicit commercial links only. Fail closed on
    # an oversized cohort rather than silently selecting a subset.
    rows = list(db[THREADS].find({
        "session_id": str(session["session_id"]), "executive_id": session["user_id"],
        "active": True, "opt_out": {"$ne": True},
    }, {"property_id": 1, "executive_id": 1, "session_id": 1,
        "phone": 1, "assignment_cycle_id": 1}).limit(13))
    if len(rows) > 12:
        _capture_diagnostic(session, "captacion_lid_cohort_exceeded")
        return None
    candidates = []
    for row in rows:
        try:
            doc, phone = _property_for_inbound(db, row["property_id"], session["user_id"])
        except (Blocked, KeyError):
            continue
        if (row.get("_id") == _thread_key(session, phone)
                and _same_thread(row, doc, session, phone)
                and not _conflict(db, session, phone)):
            candidates.append(phone)
    if len(candidates) != len(set(candidates)):
        return None
    # Bounded provider queries; reuse the existing per-session token cache.
    # Match the lead resolver's maximum four concurrent read-only lookups.
    from concurrent.futures import ThreadPoolExecutor
    if not candidates:
        return None
    with ThreadPoolExecutor(max_workers=min(4, len(candidates))) as pool:
        observed = list(pool.map(lambda phone: _cached_lid_from_pn(phone, session), candidates))
    matches = [phone for phone, resolved in zip(candidates, observed) if resolved == lid]
    if len(matches) == 1:
        _capture_diagnostic(session, "captacion_lid_reverse_verified")
        return matches[0]
    _capture_diagnostic(session, "captacion_lid_reverse_miss")
    return None


def _parse_authorized_media(payload, phone, lid):
    """Represent an authorized inbound attachment by a fixed marker only.

    Never fetch or retain attachment content, captions, URLs, filenames or keys.
    A receipt outside the verified timestamp/identity boundary is still rejected.
    """
    from .executive_whatsapp_audit import _event_metadata
    from .executive_pilot_webhook import _remote_contact, _remote_lid, _message_timestamp
    meta = _event_metadata(payload)
    if not meta or meta[2]:
        return None
    key, msg, _ = meta
    peer = _remote_contact(key, msg, from_me=False)
    if peer != phone and not (peer is None and lid and _remote_lid(key, msg) == lid):
        return None
    pid = str(key.get("id") or msg.get("id") or "").strip()
    if not pid or len(pid) > 256:
        return None
    body = msg.get("message")
    if not isinstance(body, dict):
        return None
    kinds = {"audioMessage": "audio", "imageMessage": "imagen",
             "videoMessage": "video", "documentMessage": "documento",
             "stickerMessage": "sticker"}
    present = [name for name in kinds if isinstance(body.get(name), dict)]
    if len(present) != 1:
        return None
    stamp, source = _message_timestamp(msg, payload)
    kind = kinds[present[0]]
    return {"provider_message_id": pid, "from_me": False,
            "content": "[Respuesta con " + kind + " recibida; adjunto no importado]",
            "timestamp": stamp, "timestamp_source": source, "media_marker": kind}



def _dispatch_attribution(db, row, doc, parsed, stamp):
    """Only exact unique send attempts can identify a signed outgoing echo."""
    if not parsed["from_me"]:
        return {}
    matches = list(db[DISPATCHES].find({
        "thread_id": row["_id"], "assignment_cycle_id": _assignment_cycle(doc),
        "content_sha256": _hash(parsed["content"]),
        "state": {"$in": ["provider_attempt", "accepted", "accepted_without_provider_id", "delivery_unknown", "manual_opened"]},
        "created_at": {"$gte": stamp - timedelta(minutes=2), "$lte": stamp + timedelta(seconds=1)},
    }, {"management_origin": 1, "approved_batch_id": 1, "provider_message_id": 1}).limit(3))
    exact = [d for d in matches if d.get("provider_message_id") == parsed.get("provider_message_id")]
    candidates = exact if exact else matches
    if len(candidates) != 1:
        return {}
    d = candidates[0]
    origin = d.get("management_origin", ORIGIN_EXECUTIVE)
    if origin not in (ORIGIN_CENTRAL, ORIGIN_EXECUTIVE):
        return {}
    result = {"management_origin": origin, "dispatch_id": d["_id"]}
    if origin == ORIGIN_CENTRAL and d.get("approved_batch_id"):
        result["approved_batch_id"] = d["approved_batch_id"]
    return result



def _quoted_id(payload):
    """Read only the authenticated explicit WhatsApp reply reference, not its text."""
    from .executive_whatsapp_audit import _event_metadata
    meta = _event_metadata(payload)
    if not meta:
        return None
    body = meta[1].get("message")
    if not isinstance(body, dict):
        return None
    extended = body.get("extendedTextMessage")
    context = extended.get("contextInfo") if isinstance(extended, dict) else None
    quoted = context.get("stanzaId") if isinstance(context, dict) else None
    return quoted if isinstance(quoted, str) and 1 <= len(quoted) <= 256 else None


def _same_second_dispatch(db, row, doc, stamp):
    """An exact provider attempt must already have started in the link second."""
    linked = row["linked_at"]
    if linked.tzinfo is None:
        linked = linked.replace(tzinfo=timezone.utc)
    if stamp != linked.replace(microsecond=0):
        return None
    collection = db.get(DISPATCHES) if isinstance(db, dict) else db[DISPATCHES]
    if collection is None:
        return None
    attempts = list(collection.find({
        "thread_id": row["_id"], "assignment_cycle_id": _assignment_cycle(doc),
        "state": {"$in": ["provider_attempt", "accepted", "accepted_without_provider_id", "delivery_unknown"]},
        "provider_started_at": {"$gte": linked, "$lt": stamp + timedelta(seconds=1)}
    }, {"_id": 1, "provider_message_id": 1, "state": 1}).limit(2))
    return attempts[0] if len(attempts) == 1 else None


def _stage_same_second(db, row, doc, session, phone, parsed, stamp, attempt, quoted):
    # Never expose or classify an ambiguous response as if it followed a send.
    # Retain only verified text and metadata, in a separate review namespace.
    key = _hash(session["session_id"], parsed["provider_message_id"])
    pending = {"_id": key, "state": "PENDING_TIME_REVIEW", "thread_id": row["_id"],
        "linked_at": row["linked_at"], "property_id": doc["_id"], "executive_id": session["user_id"],
        "session_id": str(session["session_id"]), "assignment_cycle_id": _assignment_cycle(doc),
        "dispatch_id": attempt["_id"], "timestamp": stamp, "received_at": _now(),
        "provider_message_id": parsed["provider_message_id"], "quoted_provider_id": quoted,
        "content": parsed["content"]}
    if parsed.get("media_marker"):
        pending["media_marker"] = parsed["media_marker"]
    try:
        db[PENDING_TIME].insert_one(pending)
    except DuplicateKeyError:
        pass
    # If the exact API receipt arrived concurrently, attempt reconciliation.
    latest = db[DISPATCHES].find_one({"_id": attempt["_id"], "state": "accepted"}, {"provider_message_id": 1})
    if latest and latest.get("provider_message_id"):
        _reconcile_same_second(db, row, doc, session, phone, attempt["_id"], latest["provider_message_id"])
    return "captacion_pending_temporal"


def _reconcile_same_second(db, row, doc, session, phone, dispatch_id, outgoing_provider_id):
    """Promote only a pending event that explicitly quotes the proven outgoing ID."""
    if not outgoing_provider_id:
        return
    pending_collection = db.get(PENDING_TIME) if isinstance(db, dict) else db[PENDING_TIME]
    if pending_collection is None:
        return
    scope = {"thread_id": row["_id"], "linked_at": row["linked_at"], "property_id": doc["_id"],
        "executive_id": session["user_id"], "session_id": str(session["session_id"]),
        "assignment_cycle_id": _assignment_cycle(doc), "dispatch_id": dispatch_id,
        "state": "PENDING_TIME_REVIEW", "quoted_provider_id": str(outgoing_provider_id)}
    candidates = list(pending_collection.find(scope).limit(20))
    if not candidates:
        return
    try:
        fresh, current_phone = _property_for_inbound(db, doc["_id"], session["user_id"])
        if current_phone != phone or not _same_thread(row, fresh, session, phone) or _conflict(db, session, phone):
            return
    except Blocked:
        return
    from .captacion_reply_classification import reply_details
    for event in candidates:
        if not db[THREADS].find_one({"_id": row["_id"], "linked_at": row["linked_at"], "active": True}):
            break
        detail = reply_details(event["content"], operation=fresh.get("operacion"))
        message = {k: event[k] for k in ("_id","thread_id","property_id","executive_id","assignment_cycle_id","timestamp","content","provider_message_id")}
        message.update(from_me=False, source="signed_webhook", time_verification="quoted_outgoing",
            reply_classification=detail["category"], reply_detail=detail["detail"], reply_label=detail["label"],
            reply_commercial_level=detail["commercial_level"], reply_opportunity_qualified=detail["opportunity_qualified"],
            reply_followup_requested=detail["followup_requested"], reply_review_required=detail["requires_review"])
        if event.get("media_marker"):
            message["media_marker"] = event["media_marker"]
        try:
            db[MESSAGES].insert_one(message)
        except DuplicateKeyError:
            if not db[MESSAGES].find_one({"_id": event["_id"], "thread_id": row["_id"], "property_id": doc["_id"], "from_me": False}):
                continue
        if detail["category"] == "OPT_OUT":
            _record_opt_out(db, row, fresh, session, phone, event, event["timestamp"])
        _refresh_reply_summary(db, row, fresh)
        pending_collection.update_one({"_id": event["_id"], "state": "PENDING_TIME_REVIEW"},
            {"$set": {"state": "RESOLVED", "resolved_at": _now(), "proof": "quoted_outgoing"}})


def capture_signed(db, session, phone, payload, lid=None):
    """Only called after the existing signed webhook and higher-priority routing."""
    if not enabled():
        return None
    row = db[THREADS].find_one({"_id": _thread_key(session, phone), "active": True})
    if not row or row.get("executive_id") != session["user_id"] or row.get("phone") != phone:
        return None
    try:
        _, current_session = _session_for_user(db, session["user_id"])
        doc, current_phone = _property_for_inbound(db, row["property_id"], session["user_id"])
        if (current_session["session_id"] != session["session_id"] or current_phone != phone
                or not _same_thread(row, doc, session, phone) or _conflict(db, session, phone)):
            _capture_diagnostic(session, "captacion_link_conflict")
            return None
    except Blocked:
        _capture_diagnostic(session, "captacion_link_not_current")
        return None
    from .executive_pilot_webhook import _parse_message, _phone_number_from_jid
    from .executive_whatsapp_audit import _event_metadata
    meta = _event_metadata(payload)
    if meta:
        key, msg, from_me = meta
        # Contradictory remote PN fields are not a unique recipient.
        addresses = [key.get("remoteJidAlt"), key.get("remoteJid"), msg.get("chatId")]
        if not from_me:
            addresses.extend([key.get("senderPn"), key.get("cleanedSenderPn")])
        peers = {p for value in addresses if (p := _phone_number_from_jid(value))}
        if len(peers) > 1 or (peers and phone not in peers):
            _capture_diagnostic(session, "captacion_link_conflict")
            return None
    if payload.get("event") == "message.sent":
        payload = {**payload, "event": "messages.upsert"}
    parsed = _parse_message(payload, phone, lid)
    if parsed is None:
        parsed = _parse_authorized_media(payload, phone, lid)
    if parsed and parsed.get("timestamp_source") != "provider":
        # The shared lead parser intentionally has a five-day freshness gate.
        # An exactly linked captacion can receive a delayed provider event.
        # Use only its explicit numeric timestamp, never received_at as a
        # substitute. The link and future-time checks below still apply.
        from .executive_whatsapp_audit import _event_metadata
        meta = _event_metadata(payload)
        if meta:
            raw = meta[1].get("messageTimestamp") or payload.get("timestamp")
            if isinstance(raw, dict):
                raw = raw.get("seconds") or raw.get("low")
            try:
                if isinstance(raw, bool):
                    raise ValueError("invalid timestamp")
                value = float(raw)
                stamp = datetime.fromtimestamp(value / 1000 if value > 10**12 else value, timezone.utc)
                parsed = {**parsed, "timestamp": stamp.isoformat(), "timestamp_source": "provider"}
            except (ValueError, TypeError, OverflowError, OSError):
                pass
    if not parsed or parsed.get("timestamp_source") != "provider":
        _capture_diagnostic(session, "captacion_payload_or_time_unverified")
        return None
    same_second_attempt = None
    quoted = None
    same_second_proven = False
    try:
        stamp = datetime.fromisoformat(parsed["timestamp"].replace("Z", "+00:00"))
        linked = row["linked_at"]
        if linked.tzinfo is None:
            linked = linked.replace(tzinfo=timezone.utc)
        if stamp.tzinfo is None or stamp > _now():
            return None
        # Whole-second provider timestamps cannot prove ordering by
        # themselves. Outgoing echoes require an exact attempt. Inbound
        # candidates require that the actual provider attempt already started
        # in that same second; promote only on explicit quote evidence.
        if stamp < linked:
            if stamp < linked.replace(microsecond=0):
                return None
            if parsed["from_me"]:
                if not db[DISPATCHES].find_one({
                    "thread_id": row["_id"], "assignment_cycle_id": _assignment_cycle(doc),
                    "content_sha256": _hash(parsed["content"]),
                    "state": {"$in": ["provider_attempt", "accepted", "accepted_without_provider_id",
                                      "delivery_unknown", "manual_opened"]},
                    "created_at": {"$gte": linked.replace(microsecond=0)},
                }, {"_id": 1}):
                    return None
            else:
                same_second_attempt = _same_second_dispatch(db, row, doc, stamp)
                if not same_second_attempt:
                    return None
                quoted = _quoted_id(payload)
                same_second_proven = bool(quoted and same_second_attempt.get("state") == "accepted"
                    and str(same_second_attempt.get("provider_message_id") or "") == quoted)
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    # Recheck the active link immediately before storing. Deterministic unique
    # _id deduplicates provider retries without growing the property document.
    try:
        latest, latest_phone = _property_for_inbound(db, row["property_id"], session["user_id"])
        if latest_phone != phone or not _same_thread(row, latest, session, phone):
            return None
    except Blocked:
        return None
    if not db[THREADS].find_one({"_id": row["_id"], "active": True, "linked_at": row["linked_at"]}):
        return None
    if same_second_attempt and not same_second_proven:
        return _stage_same_second(db, row, doc, session, phone, parsed, stamp, same_second_attempt, quoted)
    message = {"_id": _hash(session["session_id"], parsed["provider_message_id"]),
               "thread_id": row["_id"], "property_id": doc["_id"], "executive_id": session["user_id"],
               "assignment_cycle_id": _assignment_cycle(doc),
               "timestamp": stamp, "from_me": parsed["from_me"], "content": parsed["content"],
               "source": "signed_webhook", "provider_message_id": parsed["provider_message_id"]}
    if same_second_proven:
        message["time_verification"] = "quoted_outgoing"
    if parsed.get("media_marker"):
        message["media_marker"] = parsed["media_marker"]
    if parsed["from_me"]:
        message.update(_dispatch_attribution(db, row, doc, parsed, stamp))
    else:
        from .captacion_reply_classification import reply_details
        detail = reply_details(parsed["content"], operation=doc.get("operacion"))
        message.update(reply_classification=detail["category"], reply_detail=detail["detail"],
                       reply_label=detail["label"], reply_commercial_level=detail["commercial_level"],
                       reply_opportunity_qualified=detail["opportunity_qualified"], reply_followup_requested=detail["followup_requested"],
                       reply_review_required=detail["requires_review"])
    duplicate = False
    try:
        db[MESSAGES].insert_one(message)
    except DuplicateKeyError:
        duplicate = True
    # A PN-addressed echo can also carry the remote LID. Verify the
    # association via the same independent reverse API used by leads before
    # saving it; this seeds the alias on ordinary CRM sends as well.
    if not lid:
        from .executive_whatsapp_audit import _event_metadata, _strict_remote_lid, _cached_lid_from_pn
        meta = _event_metadata(payload)
        candidate = _strict_remote_lid(meta[0], meta[1]) if meta else None
        if candidate and (row.get("verified_lid") == candidate
                          or _cached_lid_from_pn(phone, session) == candidate):
            lid = candidate
    if lid:
        from .executive_whatsapp_audit import _LID
        if _LID.fullmatch(lid):
            db[THREADS].update_one({
                "_id": row["_id"], "active": True, "linked_at": row["linked_at"],
                "$or": [{"verified_lid_at": {"$exists": False}}, {"verified_lid_at": {"$lte": stamp}}],
            }, {"$set": {"verified_lid": lid, "verified_lid_at": stamp}})
    if parsed["from_me"]:
        if message.get("dispatch_id"):
            _reconcile_same_second(db, row, doc, session, phone, message["dispatch_id"], parsed["provider_message_id"])
        # A signed outgoing echo may confirm a manual Web send or repair an
        # accepted API dispatch whose management projection failed.
        candidates = list(db[DISPATCHES].find({
            "thread_id": row["_id"], "assignment_cycle_id": _assignment_cycle(doc),
            "content_sha256": _hash(parsed["content"]),
            "state": {"$in": ["accepted", "manual_opened", "accepted_without_provider_id", "delivery_unknown"]},
            "created_at": {"$gte": stamp - timedelta(minutes=30), "$lte": stamp + timedelta(seconds=1)},
        }).limit(2))
        if len(candidates) == 1:
            attempt = candidates[0]
            if attempt.get("state") != "accepted" or not attempt.get("management_registered"):
                _register_management(db, session["user_id"], doc["_id"], attempt["_id"],
                                     _assignment_cycle(doc), attempt.get("result_at") or stamp)
    if not parsed["from_me"] and message.get("reply_classification") == "OPT_OUT":
        _record_opt_out(db, row, doc, session, phone, parsed, stamp)
    # A signed outgoing echo may arrive after the owner reply. Refresh only
    # the contextual projection if we now have prior text for an existing reply.
    if not parsed["from_me"] or (not duplicate and db[MESSAGES].find_one({
            "thread_id":row["_id"],"property_id":doc["_id"],
            "executive_id":str(row["executive_id"]),"assignment_cycle_id":_assignment_cycle(doc),
            "from_me":False,"source":"signed_webhook"},{"_id":1})):
        _refresh_reply_summary(db, row, doc)
    if duplicate:
        _capture_diagnostic(session, "captacion_duplicate")
        return "captacion_duplicate"
    _capture_diagnostic(session, "captacion_outbound_stored" if parsed["from_me"]
                        else "captacion_inbound_media" if parsed.get("media_marker")
                        else "captacion_inbound_stored")
    return "captacion_stored"


def _superseded_receipts(db, scope, session_id, rows):
    """Collapse only a proven API receipt plus one matching signed echo.

    Older rows lacked source metadata: the API receipt is still identifiable
    by its exact dispatch provider ID and result timestamp. Keep both records
    for audit; never collapse two inbound messages or ambiguous repeated sends.
    """
    outgoing = [m for m in rows if m.get("from_me") and m.get("source") != "signed_webhook"]
    if not outgoing:
        return set()
    delta = timedelta(seconds=5)
    dispatch_scope = {"thread_id": scope["thread_id"],
                      "assignment_cycle_id": scope["assignment_cycle_id"], "state": "accepted"}
    attempts = list(db[DISPATCHES].find({
        **dispatch_scope,
        "result_at": {"$gte": min(m["timestamp"] for m in outgoing) - 2 * delta,
                      "$lte": max(m["timestamp"] for m in outgoing) + 2 * delta},
    }))
    by_receipt = {_hash(session_id, d["provider_message_id"]): d for d in attempts
                  if d.get("provider_message_id")}
    superseded = set()
    for message in outgoing:
        attempt = by_receipt.get(message["_id"])
        if not attempt or message["timestamp"] != attempt.get("result_at"):
            continue
        content = message["content"]
        if attempt.get("content_sha256") != _hash(content):
            continue
        stamp = message["timestamp"]
        # A second nearby attempt with the same text makes the match ambiguous.
        if sum(d.get("content_sha256") == _hash(content)
               and abs(d["result_at"] - stamp) <= 2 * delta for d in attempts) != 1:
            continue
        peers = list(db[MESSAGES].find({
            **scope, "from_me": True, "content": content,
            "timestamp": {"$gte": stamp - delta, "$lte": stamp + delta},
        }, {"source": 1, "timestamp": 1}).limit(3))
        if len(peers) != 2:
            continue
        echo = next((p for p in peers if p["_id"] != message["_id"]), None)
        if (echo and echo["_id"] not in by_receipt
                and echo.get("source") != "api_receipt"
                and (echo.get("source") == "signed_webhook"
                     or echo["timestamp"].microsecond == 0)):
            superseded.add(message["_id"])
    return superseded


def _conversation_summary(db, scope, *, operation=None, opt_out=False):
    """Read canonical signed owner turns in this exact assignment. Independent of
    message pagination, provider retries and CRM management credit."""
    from .captacion_reply_classification import conversation_details
    incoming = list(db[MESSAGES].find({**scope, "from_me": False, "source": "signed_webhook"},
        {"content": 1, "timestamp": 1}).sort([("timestamp", -1), ("_id", -1)]))
    # Only same-cycle, authenticated outgoing context; no outside leads, and
    # no contextual binding across equal/ambiguous provider timestamps.
    outgoing=list(db[MESSAGES].find({**scope,"from_me":True,
        "source":{"$in":["signed_webhook","api_receipt"]}},{"content":1,"timestamp":1})
        .sort([("timestamp",-1),("_id",-1)]))
    summary=conversation_details(incoming, operation=operation, opt_out=opt_out, outbound=outgoing)
    summary["outbound_message_count"]=len(outgoing)
    return summary


def _refresh_reply_summary(db, row, doc):
    """Best-effort durable projection; the read endpoint always recomputes it.
    A concurrent older snapshot cannot replace one with more signed messages.
    Never mutate fichas, approvals, suppression or management counters here.
    """
    try:
        scope={"thread_id":row["_id"],"property_id":doc["_id"],
               "executive_id":str(row["executive_id"]),"assignment_cycle_id":_assignment_cycle(doc)}
        fresh=db[THREADS].find_one({"_id":row["_id"],"linked_at":row["linked_at"],
            "assignment_cycle_id":scope["assignment_cycle_id"],"property_id":doc["_id"],
            "executive_id":scope["executive_id"],"active":True})
        if not fresh:
            return
        summary=_conversation_summary(db,scope,operation=doc.get("operacion"),opt_out=bool(fresh.get("opt_out")))
        summary["assignment_cycle_id"]=scope["assignment_cycle_id"]
        db[THREADS].update_one({"_id":row["_id"],"linked_at":row["linked_at"],
            "assignment_cycle_id":scope["assignment_cycle_id"],"property_id":doc["_id"],
            "executive_id":scope["executive_id"],"active":True,
            "$or":[{"reply_summary_v2.assignment_cycle_id":{"$ne":scope["assignment_cycle_id"]}},
                   {"reply_summary_v2.version":{"$ne":3}},
                   {"$and":[{"reply_summary_v2.message_count":{"$lte":summary["message_count"]}},
                            {"$or":[{"reply_summary_v2.outbound_message_count":{"$lte":summary["outbound_message_count"]}},
                                    {"reply_summary_v2.outbound_message_count":{"$exists":False}}]}]}]},
            {"$set":{"reply_summary_v2":summary}})
    except Exception:
        logger.exception("CAPTACION_CONTEXT_PROJECTION_FAILED")
    finally:
        if (doc.get("gestion") or {}).get("contacto_centralizado_dispatch_id"):
            _sync_central_reply(db,row)


def history(db, owner_id, property_id, before=None):
    _, session = _session_for_user(db, owner_id)
    doc, phone = _property(db, property_id, owner_id, active=False)
    row = db[THREADS].find_one({"_id": _thread_key(session, phone)})
    if not _same_thread(row, doc, session, phone):
        return {"enabled": True, "linked": False, "can_send": False, "messages": []}
    # Per-thread timestamp ordering is installed as a release prerequisite.
    # Never return raw provider payloads or credentials.
    query = {"thread_id": row["_id"], "property_id": doc["_id"],
             "executive_id": str(owner_id), "assignment_cycle_id": _assignment_cycle(doc)}
    scope = dict(query)
    if before:
        marker = db[MESSAGES].find_one({**query, "_id": before}, {"timestamp": 1})
        if not marker:
            raise Blocked("mensaje_no_disponible")
        query["$or"] = [{"timestamp": {"$lt": marker["timestamp"]}},
                        {"timestamp": marker["timestamp"], "_id": {"$lt": before}}]
    rows = list(db[MESSAGES].find(query, {"timestamp": 1, "from_me": 1, "content": 1, "source": 1,
                                       "management_origin": 1, "reply_classification": 1, "reply_detail": 1, "reply_label": 1,
                                       "reply_followup_requested": 1, "reply_review_required": 1, "dispatch_id": 1})
                .sort([("timestamp", -1), ("_id", -1)]).limit(101))
    cursor = rows[99]["_id"] if len(rows) > 100 else None
    rows = rows[:100]
    superseded = _superseded_receipts(db, scope, session["session_id"], rows)
    rows = [m for m in rows if m["_id"] not in superseded]
    from .crm_executive_outbound import _enabled_session_ids
    from .captacion_reply_classification import reply_details
    pending_collection = db.get(PENDING_TIME) if isinstance(db, dict) else db[PENDING_TIME]
    pending_temporal = pending_collection.count_documents({**scope, "state": "PENDING_TIME_REVIEW"}) if pending_collection is not None else 0
    def display_message(m):
        result = {"id": m["_id"], "timestamp": m["timestamp"].isoformat(), "from_me": m["from_me"], "content": m["content"]}
        if m["from_me"]:
            origin = m.get("management_origin")
            if origin not in (ORIGIN_EXECUTIVE, ORIGIN_CENTRAL):
                origin = ORIGIN_EXECUTIVE if m.get("source") == "api_receipt" else "UNKNOWN"
            result["management_origin"] = origin
        else:
            detail = reply_details(m["content"], operation=doc.get("operacion"))
            # Read-through reclassification upgrades historic display without
            # overwriting the signed message's original classification receipt.
            result["reply_classification"] = detail["category"]
            result["reply_detail"] = detail["detail"]
            result["reply_label"] = detail["label"]
            result["reply_commercial_level"] = detail["commercial_level"]
            result["reply_opportunity_qualified"] = detail["opportunity_qualified"]
            result["reply_followup_requested"] = detail["followup_requested"]
            result["reply_review_required"] = detail["requires_review"]
            if str(m["_id"])==conversation_classification.get("last_message_id"):
                # The latest signed turn can be disambiguated by the prior
                # verified outgoing question. Preserve original stored receipt.
                result["reply_classification"]=conversation_classification["last_turn_intent"]
                result["reply_detail"]=conversation_classification["last_turn_detail"]
                result["reply_label"]=conversation_classification["last_turn_label"]
                result["reply_commercial_level"]=conversation_classification["last_turn_commercial_level"]
                result["reply_opportunity_qualified"]=bool(conversation_classification["opportunity_qualified"] and result["reply_commercial_level"]>=4)
                result["reply_review_required"]=conversation_classification["last_turn_requires_review"]
        return result
    blocked_contact=bool(row.get("opt_out") or contact_opted_out(db,phone,doc))
    conversation_classification=_conversation_summary(db,scope,operation=doc.get("operacion"),
        opt_out=blocked_contact)
    return {"enabled": True, "linked": bool(row.get("active")), "opt_out": bool(row.get("opt_out")),
            "conversation_classification": conversation_classification,
            "send_locked": bool(row.get("send_lock")),
            "can_send": bool(send_enabled() and row.get("active") and not blocked_contact
                             and not row.get("send_lock") and session["session_id"] in _enabled_session_ids()),
            "before": cursor, "superseded": sorted(superseded), "pending_temporal": pending_temporal,
            "messages": [display_message(m) for m in reversed(rows)]}


def supervisor_history(db, property_id, before=None):
    doc = _lookup_property(db, property_id)
    owner = str((doc.get("gestion") or {}).get("ejecutivo_id") or "")
    result = history(db, owner, property_id, before)
    return {**result, "can_send": False, "read_only": True}


def _register_management(db, owner_id, property_id, dispatch_id, cycle_id, occurred_at):
    """Failure to project a KPI never changes a provider acceptance into a failed send."""
    try:
        from captacion_management import record_confirmed_whatsapp_management, record_central_initial_contact
        doc, _ = _property(db, property_id, owner_id)
        if _assignment_cycle(doc) != cycle_id:
            raise Blocked("ciclo_asignacion_modificado")
        user, _ = _session_for_user(db, owner_id)
        attempt = db[DISPATCHES].find_one({"_id": dispatch_id}, {"management_origin": 1, "approved_batch_id": 1, "thread_id": 1})
        if attempt and attempt.get("management_origin") == ORIGIN_CENTRAL:
            result = record_central_initial_contact(
                db, property_doc=doc, sending_user=user, dispatch_id=dispatch_id,
                cycle_id=cycle_id, occurred_at=occurred_at, batch_id=attempt.get("approved_batch_id"),
            )
        else:
            result = record_confirmed_whatsapp_management(
                db, property_doc=doc, actor_user=user, dispatch_id=dispatch_id,
                cycle_id=cycle_id, occurred_at=occurred_at,
            )
        db[DISPATCHES].update_one({"_id": dispatch_id}, {"$set": {
            "management_registered": True, "management_credited": bool(result["credited"]),
        }})
        if attempt and attempt.get("management_origin") == ORIGIN_CENTRAL and attempt.get("thread_id"):
            _sync_central_reply(db, db[THREADS].find_one({"_id": attempt["thread_id"]}))
        return result
    except Exception:
        logger.exception("CAPTACION_WA_MANAGEMENT_REGISTRATION_FAILED dispatch=%s", dispatch_id)
        return {"registered": False, "credited": False}



def _initial_origin(db, owner_id, doc, phone, message, request_id, pre_provider_check):
    # The reserved prefix cannot be supplied by an ordinary CRM client to
    # masquerade as an automation send. Verify the server-only callback and
    # exact durable reservation before attributing anything to the campaign.
    if not request_id.startswith("initial-"):
        return {"management_origin": ORIGIN_EXECUTIVE}
    from . import captacion_initial_campaign as campaign
    key = campaign._hash_phone(phone)
    if not callable(pre_provider_check) or request_id != "initial-" + key:
        raise Blocked("origen_campana_no_autorizado")
    reserved = db[campaign.RESERVATIONS].find_one({
        "_id": key, "executive_id": owner_id, "property_id": str(doc["_id"]),
        "assignment_cycle_id": _assignment_cycle(doc), "text_sha256": sha256(message.encode()).hexdigest(),
        "state": "RESERVED"})
    if not reserved or not reserved.get("approved_batch_id"):
        raise Blocked("origen_campana_no_autorizado")
    origin={"management_origin": ORIGIN_CENTRAL, "approved_batch_id": reserved["approved_batch_id"]}
    if reserved.get("preprovider_recovered") is True:
        origin["preprovider_recovered"]=True
    return origin


def send(db, owner_id, property_id, message, request_id, *, post=None, pre_provider_check=None):
    from .crm_executive_outbound import (_enabled_session_ids, verify_provider_sender_identity,
                                        OutboundBlocked, _provider_rejection_reason)
    from .crm_executive_outbound_api import _session_status, _DISCONNECTED_STATES
    if not send_enabled():
        raise Blocked("envio_no_habilitado")
    if not isinstance(message, str) or not message.strip() or len(message) > 2000:
        raise Blocked("mensaje_invalido")
    if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-zA-Z_-]{8,100}", request_id):
        raise Blocked("solicitud_invalida")
    user, session = _session_for_user(db, owner_id)
    doc, phone = _property(db, property_id, owner_id)
    if contact_opted_out(db, phone, doc):
        raise Blocked("contacto_no_autoriza")
    origin = _initial_origin(db, owner_id, doc, phone, message, request_id, pre_provider_check)
    key = _thread_key(session, phone)
    if session["session_id"] not in _enabled_session_ids():
        raise Blocked("envio_no_autorizado")
    link(db, owner_id, property_id)
    row = db[THREADS].find_one({"_id": key, "active": True, "opt_out": {"$ne": True}})
    if (not _same_thread(row, doc, session, phone) or _conflict(db, session, phone)
            or session["session_id"] not in _enabled_session_ids()):
        raise Blocked("envio_no_autorizado")
    dispatch_id = _hash(key, request_id)
    existing = db[DISPATCHES].find_one({"_id": dispatch_id})
    recovering=False
    if origin.get('preprovider_recovered') is True and not existing:
        raise Blocked('recuperacion_no_verificada')
    if existing and origin.get('preprovider_recovered') is True:
        from . import captacion_initial_campaign as campaign
        res=db[campaign.RESERVATIONS].find_one({'_id':campaign._hash_phone(phone),'state':'RESERVED',
            'preprovider_recovered':True,'recovery_dispatch_id':dispatch_id,'text_sha256':_hash(message)})
        recovering=bool(res and existing.get('state')=='blocked' and 'provider_started_at' not in existing
            and not existing.get('provider_message_id') and not existing.get('prior_attempts')
            and existing.get('content_sha256')==(res.get('prior_attempt') or {}).get('text_sha256')
            and existing.get('approved_batch_id')==origin['approved_batch_id']
            and existing.get('assignment_cycle_id')==_assignment_cycle(doc))
    if existing and not recovering:
        if (existing.get("content_sha256") != _hash(message)
                or existing.get("management_origin", ORIGIN_EXECUTIVE) != origin["management_origin"]):
            raise Blocked("solicitud_invalida")
        if existing.get("state") == "accepted":
            result = ({"registered": True, "credited": bool(existing.get("management_credited"))}
                      if existing.get("management_registered") else
                      _register_management(db, owner_id, doc["_id"], dispatch_id, _assignment_cycle(doc),
                                           existing.get("result_at") or existing["created_at"]))
            return {"status": "accepted", "management_registered": result["registered"],
                    "management_credited": result["credited"]}
        return {"status": existing.get("state", "delivery_unknown")}
    try:
        recipient = normalize_whatsapp_recipient(phone)
    except ValueError:
        raise Blocked("contacto_no_verificado") from None
    # Atomic thread lock prevents two tabs or a timeout retry from making a
    # second irreversible provider call. Uncertain outcomes remain locked.
    locked = db[THREADS].update_one({"_id": key, "active": True, "opt_out": {"$ne": True},
                                    "linked_at": row["linked_at"], "send_lock": {"$exists": False}},
                                   {"$set": {"send_lock": dispatch_id}})
    if locked.modified_count != 1:
        raise Blocked("envio_pendiente_de_verificacion")
    attempt={"state":"provider_attempt","created_at":_now(),"content_sha256":_hash(message),
             "assignment_cycle_id":_assignment_cycle(doc),**origin}
    if recovering:
        archived={k:v for k,v in existing.items() if k!="_id"}
        if db[DISPATCHES].update_one({'_id':dispatch_id,'state':'blocked','provider_started_at':{'$exists':False},
             'provider_message_id':None,'prior_attempts':{'$exists':False},'content_sha256':existing['content_sha256']},
             {'$set':attempt,'$push':{'prior_attempts':archived},'$unset':{'result_at':'','block_reason':''}}).modified_count!=1:
            db[THREADS].update_one({"_id":key,"send_lock":dispatch_id},{"$unset":{"send_lock":""}})
            raise Blocked("recuperacion_no_verificada")
    else:
        db[DISPATCHES].insert_one({"_id":dispatch_id,"thread_id":key,**attempt})
    state = "blocked"
    pid = None
    provider_reason=None
    provider_http_status=None
    block_reason=None
    try:
        current_user, current_session = _session_for_user(db, owner_id)
        fresh_doc, fresh_phone = _property(db, property_id, owner_id)
        if (fresh_phone != phone or fresh_doc["_id"] != doc["_id"]
                or _assignment_cycle(fresh_doc) != _assignment_cycle(doc)
                or current_session["session_id"] != session["session_id"]
                or current_session["token"] != session["token"]
                or current_user.get("telefono") != user.get("telefono")
                or contact_opted_out(db, fresh_phone, fresh_doc)
                or _conflict(db, session, phone)
                or not db[THREADS].find_one({"_id": key, "active": True, "send_lock": dispatch_id,
                                             "opt_out": {"$ne": True}})):
            raise Blocked("asignacion_o_sesion_modificada")
        status = _session_status(session)
        if status in _DISCONNECTED_STATES:
            state = "manual_fallback"
        elif status != "connected":
            state = "retry"
        else:
            verify_provider_sender_identity(session, expected_phone=user.get("telefono"), force=True)
            # Internal campaign fence only, never a client-controlled action.
            # Recheck approval/opt-in/history after the thread lock is acquired.
            if pre_provider_check is not None and not pre_provider_check(
                    fresh_doc, fresh_phone, key, dispatch_id):
                raise Blocked("campana_precondicion_modificada")
            state = "delivery_unknown"
            # Durable time fence immediately before the irreversible provider call.
            db[DISPATCHES].update_one({"_id": dispatch_id}, {"$set": {"provider_started_at": _now()}})
            response = (post or requests.post)(Config.WASENDER_BASE_URL.rstrip("/") + "/send-message",
                json={"to": recipient, "text": message},
                headers={"Authorization": "Bearer " + session["token"], "Content-Type": "application/json"},
                timeout=15)
            body = response.json()
            if isinstance(body, dict) and response.status_code in (200, 201) and body.get("success") is True:
                pid = _provider_message_id(body)
                state = "accepted" if pid else "accepted_without_provider_id"
            elif response.status_code in (400, 401, 403, 404, 422, 429) and isinstance(body, dict) and body.get("success") is False:
                reason = _provider_rejection_reason(response.status_code, body)
                provider_reason=reason
                provider_http_status=int(response.status_code)
                state = ("manual_fallback" if reason == "session_disconnected" else
                         "recipient_not_registered" if reason == "recipient_not_registered" else "rejected")
    except (Blocked, OutboundBlocked) as exc:
        state = "blocked"
        code=str(getattr(exc,'code',None) or exc)
        if re.fullmatch(r'[a-z0-9_]{1,80}',code):block_reason=code
    except Exception:
        state = "delivery_unknown"
    result_at = _now()
    result_fields={"state":state,"provider_message_id":pid,"result_at":result_at}
    if provider_reason:result_fields.update(provider_error_reason=provider_reason,provider_http_status=provider_http_status)
    if block_reason:result_fields['block_reason']=block_reason
    db[DISPATCHES].update_one({"_id": dispatch_id}, {"$set":result_fields})
    if state in ("accepted", "rejected", "blocked", "retry", "manual_fallback", "recipient_not_registered"):
        db[THREADS].update_one({"_id": key, "send_lock": dispatch_id}, {"$unset": {"send_lock": ""}})
    # Acceptance confirms an attempted management, not delivery/read/contact.
    if state == "accepted":
        # Keep the acceptance receipt for audit. History reconciles it with
        # the signed echo even when WaSender supplies different IDs.
        try:
            db[MESSAGES].insert_one({"_id": _hash(session["session_id"], pid), "thread_id": key,
                "property_id": doc["_id"], "executive_id": str(owner_id),
                "assignment_cycle_id": _assignment_cycle(doc), "timestamp": result_at,
                "from_me": True, "content": message, "source": "api_receipt",
                "provider_message_id": pid, "dispatch_id": dispatch_id, **origin})
        except DuplicateKeyError:
            # The signed echo may precede this API receipt. Attach verified
            # origin to precisely the same outgoing message only.
            db[MESSAGES].update_one({"_id": _hash(session["session_id"], pid), "thread_id": key,
                "property_id": doc["_id"], "executive_id": str(owner_id),
                "assignment_cycle_id": _assignment_cycle(doc), "from_me": True, "content": message},
                {"$set": {"dispatch_id": dispatch_id, **origin}})
        except Exception:
            import logging
            logging.getLogger(__name__).exception("No se pudo registrar el mensaje aceptado en captación")
        _reconcile_same_second(db, row, doc, session, phone, dispatch_id, pid)
        result = _register_management(db, owner_id, doc["_id"], dispatch_id, _assignment_cycle(doc), result_at)
        return {"status": state, "management_registered": result["registered"],
                "management_credited": result["credited"]}
    return {"status": state}


def manual_fallback(db, owner_id, property_id, message, request_id):
    """An explicit second click is allowed only after a confirmed non-send."""
    from urllib.parse import urlencode
    from .crm_executive_outbound_api import _session_status, _DISCONNECTED_STATES
    if not send_enabled() or not isinstance(message, str) or not message.strip() or len(message) > 2000:
        raise Blocked("contingencia_no_autorizada")
    if not isinstance(request_id, str) or not re.fullmatch(r"[0-9a-zA-Z_-]{8,100}", request_id):
        raise Blocked("solicitud_invalida")
    _, session = _session_for_user(db, owner_id)
    doc, phone = _property(db, property_id, owner_id)
    key = _thread_key(session, phone)
    row = db[THREADS].find_one({"_id": key, "active": True, "opt_out": {"$ne": True}})
    if (not _same_thread(row, doc, session, phone) or row.get("send_lock")
            or contact_opted_out(db, phone, doc) or _conflict(db, session, phone)):
        raise Blocked("contingencia_no_autorizada")
    attempt = db[DISPATCHES].find_one({"_id": _hash(key, request_id)})
    if (not attempt or attempt.get("management_origin") == ORIGIN_CENTRAL or request_id.startswith("initial-")
            or attempt.get("state") != "manual_fallback"
            or attempt.get("content_sha256") != _hash(message)
            or attempt.get("assignment_cycle_id") != _assignment_cycle(doc)):
        raise Blocked("contingencia_no_autorizada")
    if _session_status(session) not in _DISCONNECTED_STATES:
        return {"status": "retry"}
    # Prevent another API send from overlapping the authorization of this
    # manual composer; a single grant is consumed atomically.
    lock = "manual_" + attempt["_id"]
    reserved = db[THREADS].update_one({
        "_id": key, "active": True, "assignment_cycle_id": _assignment_cycle(doc),
        "opt_out": {"$ne": True}, "send_lock": {"$exists": False},
    }, {"$set": {"send_lock": lock}})
    if reserved.modified_count != 1:
        raise Blocked("contingencia_no_autorizada")
    try:
        current_doc, current_phone = _property(db, property_id, owner_id)
        if (current_phone != phone or not _same_thread(row, current_doc, session, phone)
                or contact_opted_out(db, current_phone, current_doc) or _conflict(db, session, phone)):
            raise Blocked("contingencia_no_autorizada")
        consumed = db[DISPATCHES].update_one({"_id": attempt["_id"], "state": "manual_fallback"},
                                           {"$set": {"state": "manual_opened", "manual_opened_at": _now()}})
        if consumed.modified_count != 1:
            raise Blocked("contingencia_ya_utilizada")
        return {"status": "manual_opened", "url": "https://wa.me/" + phone.lstrip("+") + "?" + urlencode({"text": message})}
    finally:
        db[THREADS].update_one({"_id": key, "send_lock": lock}, {"$unset": {"send_lock": ""}})


def ensure_indexes(db):
    db[MESSAGES].create_index([("thread_id", 1), ("timestamp", -1)], name="captacion_wa_thread_time")
    db[DISPATCHES].create_index([("thread_id", 1), ("content_sha256", 1), ("created_at", -1)], name="captacion_wa_dispatch_match")
    db[THREADS].create_index([("session_id", 1), ("executive_id", 1), ("active", 1)], name="captacion_wa_active_session")
    db[THREADS].create_index([("session_id", 1), ("executive_id", 1), ("verified_lid", 1)], name="captacion_wa_verified_lid")
