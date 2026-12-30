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


def record_permission(db, data, actor_id, *, now=None):
    """Record an existing, evidenced owner authorization for one exact contact.

    The operator confirms actual consent received independently; this route
    never treats a published phone or checkbox as consent evidence. The grant
    is usable only for the reviewed property/cycle and today's batch. No send.
    """
    now = utc(now or datetime.now(timezone.utc))
    local = now.astimezone(CHILE)
    required = {"property_id", "executive_id", "assignment_cycle_id", "phone_hash",
                "source", "evidence_reference", "consent_date", "confirm"}
    if not isinstance(data, dict) or set(data) != required or data.get("confirm") is not True:
        raise wa.Blocked("confirmacion_requerida")
    if not ObjectId.is_valid(actor_id) or not db["usuarios"].find_one(
            {"_id": ObjectId(actor_id), "rol": {"$in": ["admin", "supervisor", "jefatura"]}, "is_active": True}, {"_id": 1}):
        raise wa.Blocked("supervisor_requerido")
    pid, uid, cycle, contact_hash = [data[k] for k in ("property_id", "executive_id", "assignment_cycle_id", "phone_hash")]
    if (not isinstance(pid, str) or not ObjectId.is_valid(pid) or not isinstance(uid, str)
            or not isinstance(cycle, str) or not cycle or not isinstance(contact_hash, str)
            or not re.fullmatch(r"[a-f0-9]{64}", contact_hash)
            or uid not in dict(current_team(db, local.date()))):
        raise wa.Blocked("ficha_no_autorizada")
    source = data["source"]
    evidence = data["evidence_reference"]
    date = data["consent_date"]
    if (source not in ("CONTRATO", "CORREO", "FORMULARIO", "REGISTRO_CONSENTIMIENTO", "OTRO_RESPALDO")
            or not isinstance(evidence, str) or not 8 <= len(evidence.strip()) <= 500
            or evidence.strip().casefold() in ("autorizado", "confirmado", "permiso confirmado", "si tengo permiso", "sí tengo permiso", "autorizado por administrador")
            or not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date)):
        raise wa.Blocked("respaldo_permiso_requerido")
    try:
        reported_date = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        raise wa.Blocked("fecha_permiso_invalida") from None
    if reported_date > local.date():
        raise wa.Blocked("fecha_permiso_invalida")
    doc = wa._lookup_property(db, pid)
    phone = wa._phone(doc)
    if (not phone or _hash_phone(phone) != contact_hash or wa._assignment_cycle(doc) != cycle
            or str((doc.get("gestion") or {}).get("ejecutivo_id")) != uid
            or doc.get("origen") != "yapo" or doc.get("source_portal", "yapo") != "yapo"
            or _management_history(db, doc) or _contact_history(db, doc, phone) or wa.contact_opted_out(db, phone, doc)):
        raise wa.Blocked("ficha_no_elegible")
    collection = db[PERMISSIONS]
    existing = collection.find_one({"_id": contact_hash})
    if existing and (existing.get("revoked_at") is not None or existing.get("status") != "ACTIVE"
            or existing.get("phone") != phone or str(existing.get("property_id")) != pid):
        raise wa.Blocked("permiso_previo_conflictivo_o_revocado")
    if existing and _permission(db, doc, phone, now):
        return {"status": "already_registered", "property_id": pid}
    expires = local.replace(hour=23, minute=59, second=59, microsecond=999999).astimezone(timezone.utc)
    row = {"_id": contact_hash, "status": "ACTIVE", "scope": SCOPE, "channel": "WHATSAPP",
        "phone": phone, "property_id": pid, "executive_id": uid, "assignment_cycle_id": cycle,
        "granted_at": now, "granted_at_basis": "verified_at", "consent_reported_date": date,
        "expires_at": expires, "reviewed_at": now, "reviewed_by": actor_id,
        "evidence_source": source, "evidence_reference": evidence.strip(), "revoked_at": None}
    if existing:
        previous = {k: existing.get(k) for k in ("reviewed_at", "reviewed_by", "consent_reported_date",
                                                "evidence_source", "evidence_reference", "expires_at", "assignment_cycle_id")}
        update = collection.update_one({"_id": contact_hash, "status": "ACTIVE", "revoked_at": None,
            "phone": phone, "property_id": pid, "expires_at": existing.get("expires_at")},
            {"$set": {k: v for k, v in row.items() if k != "_id"}, "$push": {"review_history": previous}})
        if update.modified_count != 1:
            raise wa.Blocked("permiso_modificado_actualizar")
    else:
        try:
            collection.insert_one(row)
        except DuplicateKeyError:
            raise wa.Blocked("permiso_modificado_actualizar") from None
    return {"status": "registered", "property_id": pid, "expires_at": expires.isoformat()}


def _permission(db, doc, phone, now):
    # Only a separately documented owner opt-in is reusable here. A portal
    # listing, a number saved in CRM, or an operator checkbox is not opt-in.
    p = db[PERMISSIONS].find_one({"_id": _hash_phone(phone)})
    if not p or p.get("status") != "ACTIVE" or p.get("scope") != SCOPE:
        return False
    start, expiry = utc(p.get("granted_at")), utc(p.get("expires_at"))
    return bool(p.get("channel") == "WHATSAPP" and p.get("phone") == phone
                and str(p.get("property_id")) == str(doc["_id"])
                and (not p.get("assignment_cycle_id") or p["assignment_cycle_id"] == wa._assignment_cycle(doc))
                and p.get("revoked_at") is None and start and start <= now
                and (p.get("expires_at") is None or (expiry and expiry > now))
                and str(p.get("reviewed_by") or "").strip()
                and len(str(p.get("evidence_reference") or "").strip()) >= 8)


PENDING_ASSIGNMENT_METADATA = {
    "classification_not_final_or_not_persisted", "no_auditable_final_decision",
    "owner_probability_missing", "pipeline_incomplete",
}
REMOVED_AVAILABILITY = {"DESACTIVADO", "INACTIVO", "REMOVED", "AD_REMOVED", "EXPIRED",
                        "VENDIDO", "ARRENDADO", "RETIRADO"}


def _quality_reasons(db, doc, now, *, allow_pending_validation=False):
    reasons = []
    cls = doc.get("classification") or {}
    g = doc.get("gestion") or {}
    state = cls.get("state")
    allowed = OWNER_STATES | ({"INCIERTO"} if allow_pending_validation or
        (doc.get("pipeline_complete") is True and cls.get("assignment_ready") is True) else set())
    if state not in allowed or cls.get("final_state", state) not in allowed:
        reasons.append("clasificacion_no_confirmada")
    identity = resolve_broker_identity(db, doc)
    gate = can_assign_property(doc, {"broker_identity_match": identity})
    gate_reasons = set(gate.get("assignment_block_reasons") or [])
    hard_blocks = gate_reasons
    unexplained_exclusion = bool(doc.get("exclude_from_assignment") or cls.get("exclude_from_assignment"))
    if allow_pending_validation:
        pending = bool(gate_reasons & PENDING_ASSIGNMENT_METADATA)
        hard_blocks = gate_reasons - PENDING_ASSIGNMENT_METADATA
        if pending and not g.get("exclude_from_assignment"):
            hard_blocks.discard("explicitly_excluded")
        unexplained_exclusion = unexplained_exclusion and not pending
    if (not identity.get("available") or identity.get("matched") or identity.get("conflict")
            or hard_blocks or g.get("exclude_from_assignment") or unexplained_exclusion
            or (not gate.get("assignment_ready") and not gate_reasons)):
        reasons.append("bloqueo_clasificacion")
    if allow_pending_validation:
        if str(doc.get("availability_status") or "").strip().upper() in REMOVED_AVAILABILITY:
            reasons.append("propiedad_retirada")
    else:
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


def candidate(db, doc, owner_id, now, *, reserved_key=None, thread_key=None, dispatch_id=None,
              permissions_confirmed=False, allow_pending_validation=False):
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
    reasons = _quality_reasons(db, doc, now, allow_pending_validation=allow_pending_validation)
    if permissions_confirmed:
        # The supervisor confirmed existing consent for this exact batch.
        # A recorded withdrawal still blocks outreach.
        denied = db[PERMISSIONS].find_one({
            "_id": _hash_phone(phone),
            "$or": [{"revoked_at": {"$ne": None}}, {"status": {"$ne": "ACTIVE"}}],
        }, {"_id": 1})
        if denied:
            reasons.append("no_contactar")
    elif not _permission(db, doc, phone, now):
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
    return local.weekday() < 5 and 9 <= local.hour < 20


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


def preprovider_recovery_proof(db, batch_id, item):
    """Exact terminal reservation and dispatch with no provider call marker."""
    key=item['phone_hash']; pid=item['property_id']; uid=item['executive_id']; cycle=item['assignment_cycle_id']
    reserved=db[RESERVATIONS].find_one({'_id':key,'approved_batch_id':batch_id,'property_id':pid,
        'executive_id':uid,'assignment_cycle_id':cycle,'state':'BLOCKED','preprovider_recovered':{'$exists':False}})
    if not reserved or reserved.get('local_date')!=batch_id.removeprefix('initial-') or not isinstance(reserved.get('slot'),int) or not 1<=reserved['slot']<=LIMIT:return None
    doc=wa._lookup_property(db,pid);phone=wa._phone(doc)
    if _hash_phone(phone)!=key or wa._assignment_cycle(doc)!=cycle:return None
    thread=db[wa.THREADS].find_one({'property_id':doc['_id'],'executive_id':uid,'assignment_cycle_id':cycle,
        'phone':phone,'active':True,'opt_out':{'$ne':True},'send_lock':{'$exists':False}})
    if not thread:return None
    dispatch_id=wa._hash(thread['_id'],'initial-'+key)
    old=db[wa.DISPATCHES].find_one({'_id':dispatch_id,'thread_id':thread['_id'],'state':'blocked',
        'assignment_cycle_id':cycle,'approved_batch_id':batch_id,'management_origin':wa.ORIGIN_CENTRAL,
        'provider_started_at':{'$exists':False},'provider_message_id':None,
        'result_at':{'$exists':True},'prior_attempts':{'$exists':False},
        'content_sha256':reserved['text_sha256']})
    if not old or db[wa.MESSAGES].find_one({'thread_id':thread['_id']},{'_id':1}):return None
    if db[wa.DISPATCHES].count_documents({'thread_id':thread['_id']})!=1:return None
    return reserved,thread,old


def dispatch_approved(db, *, batch_id, owner_id, property_id, clock=None, sender=None):
    """Disabled-by-default internal adapter; no public route or scheduler.

    An approved batch must have either individually recorded consent or
    the supervisor confirmation for the exact recipients. A reservation is never freed even when a crash leaves delivery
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
    recovery=approval.get("preprovider_recovery") is True
    proof=preprovider_recovery_proof(db,batch_id,approval) if recovery else None
    if recovery and not proof:raise wa.Blocked("recuperacion_no_verificada")
    if proof and proof[2]['_id']!=approval.get('recovery_dispatch_id'):raise wa.Blocked("recuperacion_no_verificada")
    phone, reasons = candidate(db, doc, owner_id, now,
                               reserved_key=proof[0]['_id'] if proof else None,
                               thread_key=proof[1]['_id'] if proof else None,
                               dispatch_id=proof[2]['_id'] if proof else None,
                               permissions_confirmed=approval.get("permissions_confirmed") is True,
                               allow_pending_validation=approval.get("allow_pending_validation") is True)
    if (not phone or reasons or _hash_phone(phone) != approval["phone_hash"]
            or wa._assignment_cycle(doc) != approval["assignment_cycle_id"]):
        raise wa.Blocked("ficha_no_elegible")
    # Prove current property and sender identity/cycle using existing service.
    wa._property(db, property_id, owner_id)
    if recovery:
        old_res,old_thread,old_dispatch=proof
        if db[RESERVATIONS].count_documents({'executive_id':owner_id,'local_date':old_res['local_date']})>approval.get("daily_limit",LIMIT):
            raise wa.Blocked("cupo_agotado")
        audit={k:old_res[k] for k in ('state','created_at','result_at','text_sha256') if k in old_res}
        update={'state':'RESERVED','text_sha256':approval['text_sha256'],'preprovider_recovered':True,
                'recovery_dispatch_id':old_dispatch['_id'],'recovery_at':now,'prior_attempt':audit}
        if db[RESERVATIONS].update_one({'_id':old_res['_id'],'state':'BLOCKED','preprovider_recovered':{'$exists':False},
            'text_sha256':old_res['text_sha256']},{'$set':update}).modified_count!=1:
            raise wa.Blocked("recuperacion_no_verificada")
        reserved=db[RESERVATIONS].find_one({'_id':old_res['_id'],'state':'RESERVED','preprovider_recovered':True})
    else:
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
            reserved_key=key, thread_key=thread_key, dispatch_id=dispatch_id,
            permissions_confirmed=latest.get("permissions_confirmed") is True,
            allow_pending_validation=latest.get("allow_pending_validation") is True)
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
