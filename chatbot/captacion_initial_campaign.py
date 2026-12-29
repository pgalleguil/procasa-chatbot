"""Read-only central initial-contact preview; durable opt-in/cap primitives.

No provider calls, no automatic activation and no inferred consent.
The existing captacion_whatsapp service remains the single send/history path.
"""
from collections import Counter
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo
import re
import os

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from config import Config
from broker_registry import resolve_broker_identity
from captacion_assignment_eligibility import can_assign_property
from . import captacion_whatsapp as wa
from .phone_utils import phone_identity_variants

CHILE = ZoneInfo("America/Santiago")
LIMIT = 5
SCAN_LIMIT = 250
RESERVATIONS = "captacion_initial_campaign_reservations"
PERMISSIONS = "captacion_initial_contact_authorizations"
APPROVALS = "captacion_initial_campaign_approvals"
SCOPE = "PROCASA_CAPTACION_INITIAL_WHATSAPP"
OWNER_STATES = {"DUEÑO_SEGURO", "DUEÑO_PROBABLE"}


def utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


def current_team(db, day):
    # Explicit active memberships only; never infer a campaign participant
    # from rol=agente or include the office's own testing session.
    date = day.isoformat()
    ids = {str(m["user_id"]) for m in db["captacion_team_memberships"].find(
        {"enabled": True, "start_date": {"$lte": date},
         "$or": [{"end_date": None}, {"end_date": {"$gte": date}}]},
        {"user_id": 1}) if ObjectId.is_valid(str(m.get("user_id") or ""))}
    result = []
    for user in db["usuarios"].find(
        {"_id": {"$in": [ObjectId(i) for i in ids]}, "rol": "agente", "is_active": True},
        {"nombre": 1, "username": 1}):
        result.append((str(user["_id"]), user.get("nombre") or user.get("username") or str(user["_id"])))
    return sorted(result, key=lambda x: (x[1].casefold(), x[0]))


def _hash_phone(phone):
    return sha256((SCOPE + "\x1f" + phone).encode()).hexdigest()


def _exists(db, collection, query):
    return db[collection].find_one(query, {"_id": 1}) is not None


def _management_history(db, doc):
    g = doc.get("gestion") or {}
    if (g.get("estado") != "NUEVO" or g.get("fecha_ultima_gestion") is not None
            or g.get("first_valid_action_at") is not None or g.get("notas")
            or g.get("actividades") or g.get("intent_count") not in (None, 0)
            or doc.get("captacion_management_date") is not None):
        return True
    pid = doc["_id"]
    aliases = [pid, str(pid)]
    selectors = [{"property_id": {"$in": aliases}}]
    for field in ("listing_id", "url", "canonical_url"):
        if doc.get(field):
            selectors.append({field: doc[field]})
    return (_exists(db, "captacion_management_events", {"$or": selectors})
            or _exists(db, "captacion_action_attempts", {"property_id": {"$in": aliases}})
            or _exists(db, "captacion_assignment_cycles", {
                "property_id": {"$in": aliases},
                "first_valid_action_at": {"$exists": True, "$ne": None}}))


def _contact_history(db, doc, phone, *, reserved_key=None, thread_key=None, dispatch_id=None):
    variants = phone_identity_variants(phone)
    aliases = [doc["_id"], str(doc["_id"])]
    # A thread, even inactive or uncertain, prevents another initial contact.
    thread_filter = {"$or": [
        {"phone": {"$in": variants}}, {"property_id": {"$in": aliases}}]}
    if thread_key is not None:
        thread_filter["_id"] = {"$ne": thread_key}
    if (_exists(db, wa.THREADS, thread_filter)
            or _exists(db, wa.MESSAGES, {"property_id": {"$in": aliases}})
            or (thread_key is not None and _exists(db, wa.DISPATCHES, {
                "thread_id": thread_key, "_id": {"$ne": dispatch_id}}))):
        return "whatsapp_previo"
    if _exists(db, "leads", {"$or": [
            {"phone": {"$in": variants}}, {"contact_phone_normalized": {"$in": variants}}]}):
        return "contacto_otro_flujo"
    if _exists(db, "captacion_contact_identity", {"phone_normalized": {"$in": variants},
            "status": {"$in": ["CORREDOR_CONFIRMED", "BROKER_CONFIRMED"]}}):
        return "corredor_confirmado"
    # Do not guess which of multiple listings is the single rightful target.
    if Config.get_captacion_collection(db).find_one({
        "_id": {"$ne": doc["_id"]}, "$or": [
            {field: {"$in": variants}} for field in (
                "telefono_normalizado", "phone_normalized", "details.whatsapp_phone",
                "telefono", "whatsapp_phone", "contact_phone")
        ]}, {"_id": 1}):
        return "telefono_duplicado"
    if doc.get("listing_id") and Config.get_captacion_collection(db).find_one({
        "_id": {"$ne": doc["_id"]}, "origen": "yapo", "listing_id": doc["listing_id"]}, {"_id": 1}):
        return "publicacion_duplicada"
    if reserved_key != _hash_phone(phone) and _exists(db, RESERVATIONS, {"_id": _hash_phone(phone)}):
        return "reserva_previa"
    return None


def _permission(db, doc, phone, now):
    # Only a separately documented owner opt-in is reusable here. A portal
    # listing, a number saved in CRM, or an operator checkbox is not opt-in.
    p = db[PERMISSIONS].find_one({"_id": _hash_phone(phone)})
    if not p or p.get("status") != "ACTIVE" or p.get("scope") != SCOPE:
        return False
    start, expiry = utc(p.get("granted_at")), utc(p.get("expires_at"))
    return bool(p.get("channel") == "WHATSAPP" and p.get("phone") == phone
                and str(p.get("property_id")) == str(doc["_id"])
                and p.get("revoked_at") is None and start and start <= now
                and (p.get("expires_at") is None or (expiry and expiry > now))
                and str(p.get("reviewed_by") or "").strip()
                and len(str(p.get("evidence_reference") or "").strip()) >= 8)


def _quality_reasons(db, doc, now):
    reasons = []
    cls = doc.get("classification") or {}
    g = doc.get("gestion") or {}
    state = cls.get("state")
    allowed = OWNER_STATES | ({"INCIERTO"} if doc.get("pipeline_complete") is True and cls.get("assignment_ready") is True else set())
    if state not in allowed or cls.get("final_state", state) not in allowed:
        reasons.append("clasificacion_no_confirmada")
    identity = resolve_broker_identity(db, doc)
    if (not identity.get("available") or identity.get("matched") or identity.get("conflict")
            or not can_assign_property(doc, {"broker_identity_match": identity})["assignment_ready"]
            or doc.get("exclude_from_assignment") or cls.get("exclude_from_assignment")):
        reasons.append("bloqueo_clasificacion")
    checked = utc(doc.get("availability_checked_at"))
    max_age = timedelta(hours=Config.CAPTACION_DISTRIBUTION_AVAILABILITY_MAX_AGE_HOURS)
    if (doc.get("availability_status") != "ACTIVO" or checked is None
            or checked > now or now - checked > max_age):
        reasons.append("vigencia_no_verificada")
    if not g.get("assignment_cycle_id"):
        reasons.append("ciclo_no_verificado")
    if ((doc.get("contact_restrictions") or {}).get("marketing_opt_out")
            or doc.get("opt_out") or g.get("opt_out")):
        reasons.append("no_contactar")
    return reasons


def candidate(db, doc, owner_id, now, *, reserved_key=None, thread_key=None, dispatch_id=None):
    """Return a reason-coded internal preview; never contact the provider."""
    g = doc.get("gestion") or {}
    try:
        phone = wa._phone(doc)
    except wa.Blocked:
        return None, ["telefono_no_verificado"]
    if not re.fullmatch(r"\+569[0-9]{8}", phone):
        return None, ["telefono_no_verificado"]
    if wa.contact_opted_out(db, phone, doc):
        return None, ["no_contactar"]
    if (str(g.get("ejecutivo_id")) != owner_id or _management_history(db, doc)
            or doc.get("origen") != "yapo" or doc.get("source_portal", "yapo") != "yapo"
            or not str(doc.get("operacion") or "").lower().startswith(("venta", "arriendo"))):
        return None, ["gestion_previa_o_asignacion"]
    prior = _contact_history(db, doc, phone, reserved_key=reserved_key, thread_key=thread_key, dispatch_id=dispatch_id)
    if prior:
        return None, [prior]
    # Preliminary clean contact is not equivalent to authorized outreach.
    reasons = _quality_reasons(db, doc, now)
    if not _permission(db, doc, phone, now):
        reasons.append("autorizacion_whatsapp_pendiente")
    return phone, reasons


def preview(db, now=None):
    now = utc(now or datetime.now(timezone.utc))
    local_day = now.astimezone(CHILE).date()
    rows = []
    for owner_id, name in current_team(db, local_day):
        used = db[RESERVATIONS].count_documents({"executive_id": owner_id, "local_date": local_day.isoformat()})
        remaining = max(0, LIMIT - used)
        docs = Config.get_captacion_collection(db).find({
            "gestion.ejecutivo_id": owner_id, "gestion.estado": "NUEVO",
            "origen": "yapo", "operacion": {"$regex": "^(venta|arriendo)", "$options": "i"},
            "details.whatsapp_phone": {"$type": "string", "$ne": ""},
        }).sort([("captacion_sort_date", -1), ("_id", -1)]).limit(SCAN_LIMIT + 1)
        blocked = Counter()
        ready, preliminary, inspected = [], [], 0
        truncated = False
        for doc in docs:
            if inspected == SCAN_LIMIT:
                truncated = True
                break
            inspected += 1
            phone, reasons = candidate(db, doc, owner_id, now)
            blocked.update(reasons)
            if phone is None:
                continue
            row = {"property_id": str(doc["_id"]), "phone_masked": "+56 9 **** " + phone[-4:],
                   "classification": (doc.get("classification") or {}).get("state"),
                   "reasons": reasons}
            if len(preliminary) < LIMIT:
                preliminary.append(row)
            if not reasons and len(ready) < remaining:
                ready.append(row)
        rows.append({"executive_id": owner_id, "executive": name, "used": used,
                     "remaining": remaining, "inspected": inspected,
                     "truncated": truncated, "preliminary": preliminary,
                     "ready": ready, "blocked_reasons": dict(blocked)})
    return {"mode": "preview_only", "local_date": local_day.isoformat(),
            "limit_per_executive": LIMIT, "data": rows, "ready_total": sum(len(r["ready"]) for r in rows),
            "sending_enabled": False}


def ensure_reservation_indexes(db):
    # Single insert reserves one globally unique phone and one daily slot.
    # No TTL and no automatic release: unknown outcomes must never retry.
    db[RESERVATIONS].create_index(
        [("executive_id", 1), ("local_date", 1), ("slot", 1)],
        unique=True, name="captacion_initial_daily_slot_unique")


def reserve_slot(db, *, phone, executive_id, property_id, assignment_cycle_id,
                 now, approved_batch_id, text_sha256, max_slots=LIMIT):
    """Internal primitive for a future approved dispatcher; not exposed by API.

    Called only by the approved dispatcher after its business gates.
    Quotas count attempted/reserved slots, not only acknowledged deliveries.
    """
    if not (re.fullmatch(r"\+569[0-9]{8}", phone) and approved_batch_id
            and assignment_cycle_id and re.fullmatch(r"[a-f0-9]{64}", text_sha256)):
        raise ValueError("invalid approved reservation")
    now = utc(now)
    day = now.astimezone(CHILE).date().isoformat()
    if type(max_slots) is not int or not 1 <= max_slots <= LIMIT:
        raise ValueError("invalid daily quota")
    ensure_reservation_indexes(db)
    if db[RESERVATIONS].count_documents({"executive_id":executive_id,"local_date":day}) >= max_slots:
        return None
    key = _hash_phone(phone)
    for n in range(1, max_slots + 1):
        row = {"_id": key, "executive_id": executive_id, "local_date": day, "slot": n,
               "property_id": str(property_id), "assignment_cycle_id": str(assignment_cycle_id),
               "approved_batch_id": approved_batch_id, "text_sha256": text_sha256,
               "state": "RESERVED", "created_at": now}
        try:
            db[RESERVATIONS].insert_one(row)
            return row
        except DuplicateKeyError:
            if _exists(db, RESERVATIONS, {"_id": key}):
                return None
    return None


def _business_window(now):
    local = now.astimezone(CHILE)
    return local.weekday() < 5 and 9 <= local.hour < 19


def _approved_item(db, batch_id, owner_id, property_id, now):
    row = db[APPROVALS].find_one({"_id": batch_id, "state": "APPROVED"})
    if not row or row.get("revoked_at") is not None:
        raise wa.Blocked("lote_no_aprobado")
    stamp, expires = utc(row.get("approved_at")), utc(row.get("expires_at"))
    reviewer = str(row.get("approved_by") or "")
    if (not stamp or not expires or not stamp <= now < expires
            or row.get("local_date") != now.astimezone(CHILE).date().isoformat()
            or not ObjectId.is_valid(reviewer)
            or not _exists(db, "usuarios", {"_id": ObjectId(reviewer), "is_active": True,
                "rol": {"$in": ["admin", "supervisor", "jefatura"]}})):
        raise wa.Blocked("lote_no_aprobado")
    items = row.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise wa.Blocked("lote_no_aprobado")
    matches = [i for i in items if isinstance(i, dict)
               and str(i.get("property_id")) == str(property_id)
               and i.get("executive_id") == owner_id]
    if len(matches) != 1:
        raise wa.Blocked("ficha_no_aprobada")
    item = matches[0]
    local = now.astimezone(CHILE).strftime("%H:%M")
    if not row.get("start", "09:00") <= local < row.get("end", "19:00"):
        raise wa.Blocked("fuera_horario")
    quota = item.get("daily_limit", LIMIT)
    if type(quota) is not int or not 1 <= quota <= LIMIT:
        raise wa.Blocked("cupo_invalido")
    text = item.get("text")
    if (not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000
            or sha256(text.encode()).hexdigest() != item.get("text_sha256")
            or not item.get("phone_hash") or not item.get("assignment_cycle_id")):
        raise wa.Blocked("mensaje_no_aprobado")
    return item


def dispatch_approved(db, *, batch_id, owner_id, property_id, clock=None, sender=None):
    """Disabled-by-default internal adapter; no public route or scheduler.

    An independent approved batch and a documented, current owner opt-in are
    mandatory. A reservation is never freed even when a crash leaves delivery
    uncertain. The existing CRM WA service alone owns provider calls/history.
    """
    if os.getenv("PROCASA_CAPTACION_INITIAL_SEND_ENABLED", "0") != "1" or not wa.send_enabled():
        raise wa.Blocked("campana_no_habilitada")
    now_fn = clock or (lambda: datetime.now(timezone.utc))
    now = utc(now_fn())
    if not _business_window(now):
        raise wa.Blocked("fuera_horario")
    approval = _approved_item(db, batch_id, owner_id, property_id, now)
    if owner_id not in dict(current_team(db, now.astimezone(CHILE).date())):
        raise wa.Blocked("ejecutivo_no_autorizado")
    doc = wa._lookup_property(db, property_id)
    phone, reasons = candidate(db, doc, owner_id, now)
    if (not phone or reasons or _hash_phone(phone) != approval["phone_hash"]
            or wa._assignment_cycle(doc) != approval["assignment_cycle_id"]):
        raise wa.Blocked("ficha_no_elegible")
    # Prove current property and sender identity/cycle using existing service.
    wa._property(db, property_id, owner_id)
    reserved = reserve_slot(db, phone=phone, executive_id=owner_id,
        property_id=property_id, assignment_cycle_id=approval["assignment_cycle_id"],
        now=now, approved_batch_id=batch_id, text_sha256=approval["text_sha256"], max_slots=approval.get("daily_limit", LIMIT))
    if not reserved:
        return {"status": "cupo_o_contacto_reservado"}
    key = reserved["_id"]
    request_id = "initial-" + key

    def recheck(fresh_doc, fresh_phone, thread_key, dispatch_id):
        stamp = utc(now_fn())
        local_day = stamp.astimezone(CHILE).date()
        if (os.getenv("PROCASA_CAPTACION_INITIAL_SEND_ENABLED", "0") != "1"
                or not wa.send_enabled() or not _business_window(stamp)
                or local_day.isoformat() != reserved["local_date"]
                or owner_id not in dict(current_team(db, local_day))):
            return False
        try:
            latest = _approved_item(db, batch_id, owner_id, property_id, stamp)
        except wa.Blocked:
            return False
        if latest != approval or fresh_phone != phone or wa._assignment_cycle(fresh_doc) != approval["assignment_cycle_id"]:
            return False
        fresh = db[RESERVATIONS].find_one({"_id": key, "state": "RESERVED",
                    "approved_batch_id": batch_id, "text_sha256": approval["text_sha256"]})
        if not fresh:
            return False
        current_phone, blocked = candidate(db, fresh_doc, owner_id, stamp,
            reserved_key=key, thread_key=thread_key, dispatch_id=dispatch_id)
        return current_phone == phone and not blocked

    try:
        result = (sender or wa.send)(db, owner_id, property_id, approval["text"], request_id,
                                    pre_provider_check=recheck)
        state = str(result.get("status") or "delivery_unknown")
    except wa.Blocked:
        state, result = "blocked", {"status": "blocked"}
    except Exception:
        state, result = "delivery_unknown", {"status": "delivery_unknown"}
    db[RESERVATIONS].update_one({"_id": key, "state": "RESERVED"}, {"$set": {
        "state": state.upper(), "result_at": utc(now_fn())}})
    return result
