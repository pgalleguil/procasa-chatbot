"""Internal ASK_VISIT alerts to the verified administrator, never the customer.

The intelligence worker appends new alert records in the same CAS as the
opportunity ledger. The async sender claims each record before using the
independent office WhatsApp transport. Ambiguous sends require manual review.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
import logging
import os
import re
import unicodedata
from zoneinfo import ZoneInfo

from bson import ObjectId
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

logger = logging.getLogger(__name__)
FLAG = "PROCASA_ADMIN_VISIT_ALERTS_ENABLED"
FIELD = "commercial_intelligence.visit_admin_alerts"
PENDING = FIELD + ".status"
SEND_INTERVAL_SECONDS = 5


def enabled():
    return os.getenv(FLAG, "0") == "1"


def new_alerts(previous, ledger, *, cycle_id, owner_id, session_id):
    """Only new, evidence-backed, still-open requests in the authorized cycle."""
    existing = {item.get("opportunity_id") for item in (previous or [])
                if isinstance(item, dict)}
    alerts = []
    for item in ledger or []:
        if not isinstance(item, dict):
            continue
        oid = item.get("opportunity_id")
        if (not isinstance(oid, str) or not re.fullmatch(r"[a-f0-9]{32}", oid)
                or oid in existing or item.get("intent") != "ASK_VISIT" or item.get("visit_milestone")
                or item.get("status") not in {"DETECTADA", "PENDIENTE_GESTION", "EN_GESTION"}
                or str(item.get("assignment_cycle_id")) != str(cycle_id)
                or str(item.get("executive_id")) != str(owner_id)
                or str(item.get("wasender_session_id")) != str(session_id)
                or item.get("evidence_kind") not in {"customer_rule", "verified_model"}
                or not item.get("evidence_message_ids")):
            continue
        existing.add(oid)
        alerts.append({"opportunity_id": oid, "status": "pending",
                       "property_code": item.get("property_code"), "operation": item.get("operation"),
                       "cycle_id": str(cycle_id), "owner_id": str(owner_id),
                       "requested_at": item.get("created_at"),
                       "queued_at": datetime.now(timezone.utc)})
    return alerts


def record_office_visit(db, *, claimed, generation_id):
    """Queue only a persisted office ASK_VISIT classification of this batch.

    Property resolution and assignment are independent, so missing-property
    requests wait for the existing commercial-intake workflow.
    """
    if not enabled() or not generation_id:
        return False
    batch_id = str(claimed.get("_id") or "")
    snapshots = claimed.get("snapshot") or []
    if not batch_id or not snapshots:
        return False
    from .chatbot_queue import JOB_COLLECTION, KIND_JOB
    ids = [x.get("job_id") for x in snapshots if x.get("job_id") and x.get("provider_id")]
    if len(ids) != len(snapshots):
        return False
    jobs = list(db[JOB_COLLECTION].find(
        {"_id": {"$in": ids}, "kind": KIND_JOB, "phone": claimed.get("phone")},
        {"_id": 1, "is_test": 1, "is_from_me": 1},
    ))
    if len(jobs) != len(ids) or any(x.get("is_test") or x.get("is_from_me") for x in jobs):
        return False
    evidence = {"role": "assistant", "lead_intent": "ASK_VISIT",
                "batch_id": batch_id, "generation_id": generation_id,
                "channel": {"$nin": ["executive_whatsapp"]}}
    lead_filter = {"phone": claimed.get("phone"),
                   "messages": {"$elemMatch": evidence}}
    if claimed.get("conversation_id"):
        lead_filter["conversation_id"] = claimed["conversation_id"]
    lead = db["leads"].find_one(lead_filter, {"_id": 1, "conversation_id": 1})
    if not lead or not lead.get("conversation_id"):
        return False
    oid = sha256(("office:" + batch_id).encode()).hexdigest()[:32]
    alert = {"opportunity_id": oid, "source": "office_chatbot",
             "conversation_id": lead["conversation_id"], "status": "waiting_property",
             "source_provider_ids": [str(x["provider_id"]) for x in snapshots],
             "request_received_at": max((x.get("received_at") for x in snapshots
                                         if isinstance(x.get("received_at"), datetime)),
                                        default=datetime.now(timezone.utc)),
             "queued_at": datetime.now(timezone.utc)}
    result = db["leads"].update_one(
        {**lead_filter, "_id": lead["_id"], FIELD + ".opportunity_id": {"$ne": oid}},
        {"$push": {FIELD: alert}},
    )
    return bool(result.modified_count)


def bind_office_visits(db, *, lead, event):
    """Bind waiting office alerts only to authoritative resolved intake events."""
    if not enabled() or event.get("is_test"):
        return
    if event.get("commercial_processing_state") != "completed":
        return
    code = str(event.get("resolved_property_code") or "")
    conversation = lead.get("conversation_id")
    life = lead.get("lifecycle") or {}
    cycle = str(life.get("current_assignment_cycle_id") or "")
    owner = str(life.get("assigned_to_user_id") or "")
    if (not conversation or not cycle or not owner or code != _property_code(lead)
            or str(event.get("assignment_cycle_id") or "") != cycle):
        return
    provider_id = str(event.get("source_inbound_provider_id") or "")
    received = event.get("received_at")
    if not provider_id or not isinstance(received, datetime):
        return
    # Current intake may be the later message that supplies a previously
    # missing property; keep the request in the same conversation.
    db["leads"].update_one(
        {"_id": lead["_id"], "conversation_id": conversation,
         "lifecycle.current_assignment_cycle_id": life["current_assignment_cycle_id"],
         FIELD: {"$elemMatch": {"source": "office_chatbot",
                                "conversation_id": conversation,
                                "status": "waiting_property"}}},
        {"$set": {FIELD + ".$[visit].status": "pending",
                  FIELD + ".$[visit].property_code": code,
                  FIELD + ".$[visit].cycle_id": cycle,
                  FIELD + ".$[visit].owner_id": owner}},
        array_filters=[{"visit.source": "office_chatbot",
                        "visit.conversation_id": conversation,
                        "visit.status": "waiting_property", "$or": [
                            {"visit.source_provider_ids": provider_id},
                            {"visit.request_received_at": {"$lte": received}},
                        ]}],
    )


def reconcile_resolved_office_visits(db, *, limit=3):
    """Recover persisted office requests after assignment outside normal intake.

    Never create a new request or bypass shared recipient deduplication. Only
    verified current cycles, active property, and uncancelled customer intent.
    """
    from .crm_notifications import verified_commercial_source
    from .visit_handoff_context import visit_context, matching_visit, lead_operation
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=24)
    rows = db["leads"].find({
        FIELD: {"$elemMatch": {"source": "office_chatbot", "status": "waiting_property", "request_received_at": {"$gte": cutoff}}},
        "assignment_type": "PROPERTY",
        "prospecto.link_pendiente": False,
        "lifecycle.current_assignment_cycle_id": {"$exists": True},
        "commercial_intelligence.summary.contact_permission": {"$ne": "OPTED_OUT"},
    }, {"conversation_id": 1, "lifecycle": 1, "codigo": 1, "codigo_propiedad": 1,
        "prospecto": 1, "messages": 1, "phone": 1, "operacion": 1,
        "property_resolution_error": 1, FIELD: 1,
        "commercial_intelligence.pending_session_id": 1, "commercial_intelligence.summary.opportunity_scope": 1}).limit(max(1, min(limit, 20)))
    for lead in rows:
        life = lead.get("lifecycle") or {}
        cycle_id = str(life.get("current_assignment_cycle_id") or "")
        owner = str(life.get("assigned_to_user_id") or "")
        code = _property_code(lead)
        conversation = lead.get("conversation_id")
        operation = lead_operation(lead)
        if not all((cycle_id, owner, code, conversation, operation)):
            continue
        cycle = db["crm_assignment_cycles"].find_one({
            "assignment_cycle_id": cycle_id, "lead_id": {"$in": [lead["_id"], str(lead["_id"])]},
            "assigned_to_user_id": owner, "cycle_status": "active",
            "unassigned_at": None, "property_code": code,
        })
        if not verified_commercial_source(db, cycle):
            continue
        if not db["universo_cartera_prop360"].find_one(
            {"codigo": code, "disponible_prop360": True, "tipo_operacion." + ("venta" if operation == "Venta" else "arriendo"): True}, {"_id": 1}):
            continue
        session_id = (lead.get("commercial_intelligence") or {}).get("pending_session_id")
        context = visit_context(lead, session_id=session_id, now=now)
        if not context.get("active") or context.get("blocked") or context.get("review") or matching_visit(db, lead, context):
            continue
        for alert in (lead.get("commercial_intelligence") or {}).get("visit_admin_alerts", []):
            if (alert.get("source") != "office_chatbot" or alert.get("status") != "waiting_property"
                    or alert.get("conversation_id") != conversation or not alert.get("source_provider_ids")
                    or not isinstance(alert.get("request_received_at"), datetime)
                    or _stamp(alert["request_received_at"]).astimezone(timezone.utc) < cutoff):
                continue
            db["leads"].update_one({
                "_id": lead["_id"], "conversation_id": conversation,
                "lifecycle.current_assignment_cycle_id": cycle_id,
                "lifecycle.assigned_to_user_id": owner,
                "prospecto.link_pendiente": False,
                "commercial_intelligence.summary.contact_permission": {"$ne": "OPTED_OUT"},
                FIELD: {"$elemMatch": {"opportunity_id": alert["opportunity_id"], "status": "waiting_property"}},
            }, {"$set": {FIELD + ".$.status": "pending", FIELD + ".$.property_code": code,
                         FIELD + ".$.cycle_id": cycle_id, FIELD + ".$.owner_id": owner,
                         FIELD + ".$.operation": operation}})


def _delivery_key(doc, recipient_key):
    return sha256(f"{doc['_id']}:{_property_code(doc)}:{recipient_key}".encode()).hexdigest()


def _jorge_recipient(db):
    from .whatsapp_client import normalize_whatsapp_recipient
    user = db["usuarios"].find_one(
        {"_id": ObjectId("69796bc4bbebf240378eb738"), "nombre": "Jorge Pablo Caro",
         "rol": "supervisor", "is_active": True}, {"telefono": 1},
    )
    if not user:
        return None
    try:
        phone = normalize_whatsapp_recipient(user.get("telefono"))
    except (ValueError, TypeError):
        return None
    return phone if phone == "+56940904971" else None


def _record_delivery(db, doc, recipient_key, status, provider_id):
    db["crm_visit_admin_delivery_keys"].update_one(
        {"_id": _delivery_key(doc, recipient_key), "status": "reserved"},
        {"$set": {"status": status, "provider_message_id": provider_id,
                  "result_at": datetime.now(timezone.utc)}},
    )


def _reserve_shared(db, doc, oid, *, now=None, recipient_key="pablo"):
    """Exactly one reserved notification per canonical lead, property and recipient.

    Both ingress channels share this permanent unique key. An ambiguous
    provider result must not trigger another automatic attempt.
    """
    code = _property_code(doc)
    if not code:
        return False
    identity = _delivery_key(doc, recipient_key)
    try:
        db["crm_visit_admin_delivery_keys"].insert_one(
            {"_id": identity, "lead_id": doc["_id"], "property_code": code,
             "opportunity_id": oid, "recipient_key": recipient_key,
             "status": "reserved", "reserved_at": now or datetime.now(timezone.utc)},
        )
        return True
    except DuplicateKeyError:
        return False


def ensure_indexes(db):
    db["leads"].create_index(
        [(PENDING, 1)], name="visit_admin_alerts_pending",
        partialFilterExpression={PENDING: "pending"},
    )
    db["leads"].create_index([(PENDING, 1)], name="visit_admin_alerts_waiting_property",
        partialFilterExpression={PENDING: "waiting_property"})


def _claim(db, lead_id, oid):
    return db["leads"].find_one_and_update(
        {"_id": lead_id, FIELD: {"$elemMatch": {
            "opportunity_id": oid, "status": "pending"}}},
        {"$set": {FIELD + ".$.status": "reserved",
                  FIELD + ".$.reserved_at": datetime.now(timezone.utc)}},
        projection={"_id": 1, "prospecto": 1, "codigo": 1,
                    "codigo_propiedad": 1, "comuna": 1, "phone": 1,
                    "operacion": 1, "tipo": 1, "precio_uf": 1, "precio_clp": 1,
                    "canal_envio": 1, "origen": 1, "portal_origen": 1,
                    "conversation_id": 1, "messages": {"$slice": 1}, "source_events": 1,
                    "lifecycle": 1, "ejecutivo_asignado": 1,
                    "commercial_intelligence.opportunities": 1, FIELD: 1},
        return_document=ReturnDocument.AFTER,
    )


def _finish(db, lead_id, oid, status, provider_id=None):
    db["leads"].update_one(
        {"_id": lead_id, FIELD: {"$elemMatch": {
            "opportunity_id": oid, "status": "reserved"}}},
        {"$set": {FIELD + ".$.status": status,
                  FIELD + ".$.provider_message_id": provider_id,
                  FIELD + ".$.result_at": datetime.now(timezone.utc)}},
    )


def _pending(db, limit):
    rows = db["leads"].find({PENDING: "pending"},
        {"_id": 1, FIELD: 1}).limit(max(1, min(limit, 20)))
    pairs = []
    for row in rows:
        for alert in (row.get("commercial_intelligence") or {}).get("visit_admin_alerts", []):
            if alert.get("status") == "pending":
                pairs.append((row["_id"], alert["opportunity_id"]))
                if len(pairs) >= limit:
                    return pairs
    return pairs


def _property_code(doc):
    prospect = doc.get("prospecto") or {}
    code = str(doc.get("codigo_propiedad") or doc.get("codigo")
               or prospect.get("codigo_propiedad") or prospect.get("codigo") or "").strip()
    return code if re.fullmatch(r"[0-9]{1,15}", code) else None


def _property(db, doc):
    code = _property_code(doc)
    if not code:
        return {}
    return db["universo_cartera_prop360"].find_one(
        {"codigo": code},
        {"_id": 0, "codigo": 1, "tipo_operacion": 1, "ubicacion.comuna": 1},
    ) or {}


def _operation(doc):
    prospect = doc.get("prospecto") or {}
    aliases = {"V": "Venta", "VENTA": "Venta", "A": "Arriendo",
               "ARRIENDO": "Arriendo", "ALQUILER": "Arriendo"}
    for value in (doc.get("operacion"), prospect.get("operacion"),
                  prospect.get("operacion_fuente")):
        label = aliases.get(str(value or "").strip().upper())
        if label:
            return label
    return None


def _amount(value, currency, operation):
    if isinstance(value, bool) or value is None:
        return None
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount <= 0 or amount > Decimal("1000000000000000"):
            return None
        integer = currency == "CLP" or operation == "Venta"
        rounded = amount.quantize(Decimal("1" if integer else "0.01"), rounding=ROUND_HALF_UP)
        raw = format(rounded, ",.0f" if integer else ",.2f")
        if not integer:
            raw = raw.rstrip("0").rstrip(".")
        formatted = raw.translate(str.maketrans(",.", ".,"))
        return ("$" if currency == "CLP" else "UF ") + formatted
    except (InvalidOperation, ValueError, TypeError):
        return None


def _price(doc, property_data, operation):
    """Both currencies, preserving the published amount and available stored equivalents."""
    if operation not in ("Venta", "Arriendo"):
        return "No informado"
    ops = property_data.get("tipo_operacion") or {}
    data = ops.get("precio_venta" if operation == "Venta" else "precio_arriendo") or {}
    published = {}
    for currency_key, value_key in (("moneda_publicada", "precio_publicado"),
                                    ("moneda_publicacion", "precio_publicado_original")):
        currency = str(data.get(currency_key) or "").upper()
        if currency in ("CLP", "UF"):
            price = _amount(data.get(value_key), currency, operation)
            if price:
                published[currency] = price
                break
    prospect = doc.get("prospecto") or {}
    amounts = []
    for currency, key in (("CLP", "precio_clp"), ("UF", "precio_uf")):
        price = published.get(currency)
        if not price:
            price = _amount(data.get(key), currency, operation)
            if not price and not published and not data:
                price = _amount(prospect.get(key) or doc.get(key), currency, operation)
        if price:
            amounts.append(price)
    return " | ".join(amounts) or "No informado"


def _source_key(value):
    normalized = unicodedata.normalize("NFKD", str(value or "").lower())
    return re.sub(r"[^a-z0-9]", "", normalized)


def _portal(value):
    return {
        "mercadolibre": "Mercado Libre", "portal inmobiliario": "Portal Inmobiliario",
        "portalinmobiliario": "Portal Inmobiliario", "yapo": "Yapo",
        "proppit": "Proppit", "propit": "Proppit", "propoit": "Proppit",
        "enlaceinmobiliario": "Enlace Inmobiliario",
        "chilepropiedades": "ChilePropiedades", "sitioweb": "Sitio Web",
        "procasa": "Sitio Web", "otro": "Otro", "toctoc": "TOCTOC",
    }.get(_source_key(value))


def _stamp(value):
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=ZoneInfo("America/Santiago")) if parsed.tzinfo is None else parsed
    except (ValueError, TypeError, OverflowError):
        return None


def _origin(doc):
    """Distinguish acquisition channel from portal; prefer proven initial entry."""
    prospect = doc.get("prospecto") or {}
    raw = _source_key(doc.get("canal_envio"))
    if raw.startswith("convecta"):
        channel = "Convecta"
    elif raw in {"leadmanual", "manual", "correo", "email", "correoelectronico"}:
        channel = "Correo"
    elif raw == "whatsapp":
        channel = "WhatsApp"
    else:
        channel = None
    original_portal = (_portal(prospect.get("portal_origen"))
                       or _portal(doc.get("portal_origen"))
                       or _portal(prospect.get("origen")))
    first = next(iter(doc.get("messages") or []), {})
    first_at = _stamp(first.get("timestamp"))
    office_first = (doc.get("conversation_id") and first.get("role") == "user"
                    and first.get("actor_type") in (None, "customer")
                    and first.get("channel") in (None, "whatsapp", "office_whatsapp"))
    events = [x for x in (doc.get("source_events") or []) if isinstance(x, dict)]
    event_times = [t for x in events if (t := _stamp(x.get("contact_date"))) is not None]
    # Later Convecta deduplication must not replace an earlier verified
    # chatbot ingress. Never infer precedence from ingestion delay alone.
    if (channel == "Convecta" and office_first and first_at and event_times
            and all(first_at < t for t in event_times)
            and (original_portal or _source_key(prospect.get("origen")) == "whatsapp")):
        return "WhatsApp | " + (original_portal or "Sin portal identificado")
    if channel is None and (office_first or _source_key(prospect.get("origen")) == "whatsapp"):
        channel = "WhatsApp"
    if channel in {"Convecta", "Correo"}:
        portal = _portal(doc.get("origen")) or original_portal
        if not portal and raw.startswith("convecta"):
            portal = _portal(raw.removeprefix("convectaprop360"))
    else:
        portal = original_portal or _portal(doc.get("origen"))
    return (channel or "Canal no informado") + " | " + (portal or "Sin portal identificado")


def _message(doc, oid, property_data=None):
    """Only canonical CRM data, never untrusted chat text or owner contacts."""
    lead_id = str(doc["_id"])
    intelligence = doc.get("commercial_intelligence") or {}
    life = doc.get("lifecycle") or {}
    alert = next((x for x in intelligence.get("visit_admin_alerts", [])
                  if x.get("opportunity_id") == oid), {})
    if alert.get("source") == "office_chatbot":
        if (not doc.get("conversation_id")
                or alert.get("conversation_id") != doc["conversation_id"]
                or alert.get("property_code") != _property_code(doc)
                or (alert.get("operation") and alert["operation"] != _operation(doc))
                or str(life.get("current_assignment_cycle_id") or "") != alert.get("cycle_id")
                or str(life.get("assigned_to_user_id") or "") != alert.get("owner_id")):
            return None
    else:
        opportunity = next((x for x in intelligence.get("opportunities", [])
                            if x.get("opportunity_id") == oid), None)
        if (not opportunity or opportunity.get("intent") != "ASK_VISIT"
                or opportunity.get("status") not in {"DETECTADA", "PENDIENTE_GESTION", "EN_GESTION"}):
            return None
        if opportunity.get("visit_milestone") or (opportunity.get("property_code") and str(opportunity["property_code"]) != _property_code(doc)) or (opportunity.get("operation") and opportunity["operation"] != _operation(doc)):
            return None
        if (str(life.get("current_assignment_cycle_id")) != str(opportunity.get("assignment_cycle_id"))
                or str(life.get("assigned_to_user_id")) != str(opportunity.get("executive_id"))):
            return None
    if not re.fullmatch(r"[a-fA-F0-9]{24}", lead_id):
        return None
    prospect = doc.get("prospecto") or {}
    def clean(value):
        return " ".join(str(value or "No informado").split())[:160]
    code = _property_code(doc)
    property_data = property_data or {}
    # Do not accidentally join metadata from another listing.
    if not code or str(property_data.get("codigo")) != code:
        property_data = {}
    operation = _operation(doc)
    ops = property_data.get("tipo_operacion") or {}
    location = property_data.get("ubicacion") or {}
    property_url = f"https://www.procasa.cl/{code}" if code else "No disponible"
    phone = str(doc.get("phone") or "").strip()
    if not re.fullmatch(r"\+?[0-9]{7,15}", phone):
        phone = "No informado"
    executive = clean(life.get("assigned_to_display_name") or doc.get("ejecutivo_asignado")).replace("*", "")
    property_type = clean(ops.get("tipo") or prospect.get("tipo") or doc.get("tipo"))
    commune = clean(location.get("comuna") or doc.get("comuna") or prospect.get("comuna"))
    return (f"📋 *{executive.upper()} | VISITA SOLICITADA*\n"
            f"Cliente: {clean(prospect.get('nombre'))} | {phone}\n"
            f"{clean(operation)} | {property_type.capitalize()} | {commune}\n"
            f"Precio: {_price(doc, property_data, operation)}\n"
            f"Origen: {_origin(doc)}\n"
            f"Propiedad: {property_url}\n"
            f"CRM: https://procasa-chatbot-yr8d.onrender.com/crm/lead-id/{lead_id}")


def _still_actionable(db, doc, oid):
    """Recheck persisted customer context, not just a stale outbox snapshot."""
    from .visit_handoff_context import visit_context, matching_visit
    intel = doc.get("commercial_intelligence") or {}
    summary = intel.get("summary") or {}
    if summary.get("contact_permission") == "OPTED_OUT" or summary.get("search_status") == "COMPLETED":
        return False
    session_id = intel.get("pending_session_id")
    context = visit_context(doc, session_id=session_id, now=datetime.now(timezone.utc))
    if context.get("blocked") or context.get("review") or not context.get("active"):
        return False
    return not matching_visit(db, doc, context)


async def process_due(db, *, limit=3, send=None, recipient_lookup=None,
                      supervisor_lookup=None):
    if not enabled():
        return []
    # Reconcile before claiming; an already queued alert retains its identity.
    live_delivery = send is None and recipient_lookup is None and supervisor_lookup is None
    if live_delivery:
        try:
            await asyncio.to_thread(reconcile_resolved_office_visits, db, limit=limit)
        except Exception as exc:
            # A recovery scan failure must not block ordinary queued alerts.
            logger.warning("ADMIN_VISIT_ALERT recovery_error=%s", type(exc).__name__)
    from .executive_session_admin_alerts import _pablo_recipient
    from .whatsapp_client import send_whatsapp_message_detailed
    # Explicit injected lookups support isolated dry tests; normal operation
    # always uses the two verified, independently authorized destinations.
    lookups = {"pablo": recipient_lookup or _pablo_recipient}
    if supervisor_lookup is not None or recipient_lookup is None:
        lookups["jorge"] = supervisor_lookup or _jorge_recipient
    sender = send or send_whatsapp_message_detailed
    outcomes = []
    attempted_send = False
    for lead_id, oid in await asyncio.to_thread(_pending, db, limit):
        recipients = {}
        for key, lookup in lookups.items():
            try:
                recipients[key] = await asyncio.to_thread(lookup, db)
            except Exception:
                recipients[key] = None
        # Leave pending until both authorized destinations can be verified.
        # Never silently omit a recipient or redirect to an unverified phone.
        if not all(recipients.values()) or len(set(recipients.values())) != len(recipients):
            logger.error("ADMIN_VISIT_ALERT recipient_unverified_or_duplicate")
            break
        doc = await asyncio.to_thread(_claim, db, lead_id, oid)
        if doc is None:
            continue
        status, provider_id = "delivery_unknown", None
        try:
            try:
                property_data = await asyncio.to_thread(_property, db, doc)
            except Exception as exc:
                logger.warning("ADMIN_VISIT_ALERT property_lookup_error=%s", type(exc).__name__)
                property_data = {}
            message = _message(doc, oid, property_data)
            if message is None:
                status = "stale_or_closed"
            else:
                deliveries = []
                for key, recipient in recipients.items():
                    if live_delivery and attempted_send:
                        await asyncio.sleep(SEND_INTERVAL_SECONDS)
                    if live_delivery:
                        # Re-read ownership, property and cancellation immediately before reserving.
                        fresh = await asyncio.to_thread(db["leads"].find_one, {"_id": lead_id})
                        if not fresh or not _message(fresh, oid, property_data) or _property_code(fresh) != _property_code(doc) or _operation(fresh) != _operation(doc) or not await asyncio.to_thread(_still_actionable, db, fresh, oid):
                            deliveries.append("stale_or_closed")
                            continue
                    if not await asyncio.to_thread(_reserve_shared, db, doc, oid,
                                                   recipient_key=key):
                        deliveries.append("duplicate_or_missing_context")
                        continue
                    result_status, result_id = "delivery_unknown", None
                    try:
                        if attempted_send and not live_delivery:
                            await asyncio.sleep(SEND_INTERVAL_SECONDS)
                        attempted_send = True
                        result = await sender(recipient, message)
                        result_id = result.get("provider_message_id")
                        result_status = (
                            "accepted" if result.get("success") is True and result_id
                            else "delivery_unknown" if result.get("provider_call_uncertain")
                            or result.get("success") is True else "failed")
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.error("ADMIN_VISIT_ALERT recipient=%s send_error=%s",
                                     key, type(exc).__name__)
                    try:
                        await asyncio.to_thread(_record_delivery, db, doc, key, result_status, result_id)
                    except Exception as exc:
                        logger.error("ADMIN_VISIT_ALERT recipient=%s result_write_error=%s",
                                     key, type(exc).__name__)
                        result_status = "delivery_unknown"
                    deliveries.append(result_status)
                    if result_id and not provider_id:
                        provider_id = result_id
                status = deliveries[0] if len(set(deliveries)) == 1 else "partial_delivery"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("ADMIN_VISIT_ALERT send_error=%s", type(exc).__name__)
        await asyncio.to_thread(_finish, db, lead_id, oid, status, provider_id)
        logger.info("ADMIN_VISIT_ALERT result=%s", status)
        outcomes.append(status)
    return outcomes
