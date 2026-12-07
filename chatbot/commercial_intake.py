"""Durable commercial intake, separated from chatbot delivery."""
from __future__ import annotations
import re
from datetime import datetime, timezone
from pymongo import ReturnDocument
from .crm_metrics import create_assignment_cycle
from .property_lookup import (
    canonical_portal,
    extract_property_external_id,
    find_property_by_any_identifier,
    get_prop_location,
    get_prop_operation,
    lookup_property_link,
    normalize_property_url,
)
from .lead_router import find_responsible_executive
from api_captacion import (
    _normalize_operacion,
    _normalize_tipo,
    get_zone_for_comuna,
    normalize_commune_v2,
)

COLLECTION = "commercial_processing_events"
WAITING_PROPERTY = "waiting_property"
WAITING_INVENTORY = "waiting_inventory_sync"
RECONCILING = "reconciling"
INACTIVE_PROPERTY = "inventory_inactive"
FAILED_RECIPIENT = "failed_recipient"
WAITING_OPPORTUNITY_REVIEW = "waiting_opportunity_review"
COMPLETED = "completed"

def _release_visit_alert(db, event):
    try:
        from .admin_visit_alerts import enabled, bind_office_visits
        if not enabled() or not event or event.get("is_test"):
            return
        lead = db["leads"].find_one({"_id": event.get("lead_id")})
        if lead:
            bind_office_visits(db, lead=lead, event=event)
    except Exception:
        import logging
        logging.getLogger(__name__).warning("ADMIN_VISIT_ALERT intake_release_error")


def _now():
    return datetime.now(timezone.utc)

def _candidate(text, lead, *, allow_stored_property_fallback: bool = True):
    # Prefer a concrete property reference in this inbound message.  A
    # previously assigned property's code is only the fallback; otherwise a
    # second-property inquiry is silently folded into the old opportunity.
    urls = re.findall(r"https?://[^\s]+", str(text or ""), flags=re.I)
    if urls: return urls[-1]
    mlc = re.search(r"\bMLC[-_]?\d+\b", str(text or ""), flags=re.I)
    if mlc: return mlc.group(0)
    match = re.search(r"\b\d{4,12}\b", str(text or ""))
    if match:
        return match.group(0)
    # A newly reengaged customer may now be selling their own home or
    # searching in another area. Never reuse an old campaign property's code
    # to create a false new commercial assignment.
    if not allow_stored_property_fallback:
        return None
    code = (lead.get("prospecto") or {}).get("codigo")
    if code: return str(code).strip()
    return None


def property_reference_identity(raw):
    """Return stable identity fields for a pending property reference."""
    value = str(raw or "").strip()
    if not value:
        return {}
    embedded_url = re.search(r"https?://[^\s<>\]\)\"]+", value, flags=re.IGNORECASE)
    if embedded_url:
        value = embedded_url.group(0).rstrip(".,;:)")
    if value.lower().startswith(("http://", "https://")):
        portal = canonical_portal(value) or None
        return {
            "source_property_code": value,
            "source_portal": portal,
            "source_external_id": extract_property_external_id(value, portal),
            "source_url_normalized": normalize_property_url(value),
        }
    return {
        "source_property_code": value,
        "source_inventory_code": value,
    }


def _prop360_correlated_reference(db, lead, event, raw):
    """Recover an original portal inquiry only from a unique, near-simultaneous
    Prop360 event already linked to the same canonical lead, never from a
    generic stored property code or a title match.
    """
    from zoneinfo import ZoneInfo
    portal = canonical_portal(raw)
    allowed = {
        "mercadolibre": {"portal inmobiliario", "mercado libre", "mercadolibre"},
        "portal_inmobiliario": {"portal inmobiliario", "mercado libre", "mercadolibre"},
        "trovit": {"trovit", "proppit"},
    }.get(portal)
    if not allowed or event.get("commercial_processing_state") not in {WAITING_INVENTORY, RECONCILING}:
        return None, {}
    if event.get("resolution_error") or event.get("is_test"):
        return None, {}

    def as_utc(value, local=False):
        try:
            dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=ZoneInfo("America/Santiago") if local else timezone.utc)
            return dt.astimezone(timezone.utc)
        except (ValueError, TypeError, OverflowError):
            return None

    received = as_utc(event.get("received_at"))
    if not received:
        return None, {}
    candidates = []
    nearby_codes = set()
    for source in lead.get("source_events") or []:
        if source.get("source_system") != "prop360":
            continue
        contact = as_utc(source.get("contact_date"), local=True)
        if not contact or abs((contact - received).total_seconds()) > 120:
            continue
        code = str(source.get("property_code") or "").strip()
        event_id = str(source.get("source_event_id") or "").strip()
        if not code or not event_id:
            continue
        nearby_codes.add(code)
        if str(source.get("portal_source") or "").strip().casefold() not in allowed:
            continue
        ledger = db["lead_ingest_events"].find_one({
            "source_system": "prop360", "source_event_id": event_id,
            "lead_id": lead["_id"], "property_code": code,
            "status": {"$in": ["lead_persisted", "commercial_cycle_created",
                               "notification_enqueued", "completed", "assignment_review_required"]},
        })
        if ledger:
            candidates.append((code, event_id))
    if len(set(candidates)) != 1 or len(nearby_codes) != 1:
        return None, {}
    code, event_id = candidates[0]
    if str((lead.get("prospecto") or {}).get("codigo") or "").strip() != code:
        return None, {}
    prop = find_property_by_any_identifier(db, code)
    if not prop or str(prop.get("codigo") or "") != code:
        return None, {}
    from .property_lookup import operation_from_property_url
    operation = operation_from_property_url(raw)
    if operation in {"venta", "arriendo"} and (prop.get("tipo_operacion") or {}).get(operation) is not True:
        return None, {}
    return prop, {"portal": portal, "external_id": extract_property_external_id(raw, portal),
                  "operation": operation, "match_method": "correlated_prop360_event",
                  "prop360_source_event_id": event_id}


def _property_is_active(prop):
    """Do not route a lead to a property explicitly marked inactive."""
    if not isinstance(prop, dict):
        return False
    root_value = prop.get("disponible_prop360")
    if root_value is not None:
        return bool(root_value)
    state = prop.get("estado") or {}
    state_value = state.get("disponible_prop360")
    if state_value is not None:
        return bool(state_value)
    status = str(state.get("estado_prop360") or prop.get("estado_prop360") or "").strip().lower()
    if status:
        return status not in {"baja", "pasiva", "no disponible", "inactiva", "inactive"}
    return True


_PORTALS_WITH_OPERATION_PATHS = {
    "enlaceinmobiliario", "mercadolibre", "portal_inmobiliario",
    "procasa", "toctoc", "yapo",
}


def _commercial_property_context(prop, prop_meta=None):
    """Build lead classification fields from a resolved Prop360 document.

    A URL path can select Venta/Arriendo only when it belongs to a supported
    portal and Prop360 says that operation is available. This keeps legitimate
    dual-operation portal links while preventing an unrelated URL slug from
    overriding the resolved property's canonical operation.
    """
    prop_meta = prop_meta or {}
    location = get_prop_location(prop)
    property_operation = get_prop_operation(prop)
    operation_flags = prop.get("tipo_operacion", {}) or {}
    requested = str(prop_meta.get("operation") or "").strip().lower()
    portal = str(prop_meta.get("portal") or "").strip().lower()
    requested_flag = {"venta": "venta", "arriendo": "arriendo"}.get(requested)
    operation_override = None
    if requested_flag and portal in _PORTALS_WITH_OPERATION_PATHS:
        if "venta" in operation_flags or "arriendo" in operation_flags:
            supports_requested = operation_flags.get(requested_flag) is True
        else:
            canonical = str(property_operation.get("operacion") or "").strip().lower()
            supports_requested = not canonical or requested in canonical
        if supports_requested:
            operation_override = requested

    operation_data = get_prop_operation(prop, operation_override=operation_override)
    return {
        "comuna": location.get("comuna") or "",
        "tipo": operation_data.get("tipo") or "",
        "operacion": operation_data.get("operacion") or "",
        "operacion_fuente": operation_override,
    }


def _pending_other_count(db, lead_id, event_id):
    query = {
        "lead_id": lead_id,
        "_id": {"$ne": event_id},
        "commercial_processing_state": {"$in": [WAITING_INVENTORY, RECONCILING]},
    }
    coll = db[COLLECTION]
    count_documents = getattr(coll, "count_documents", None)
    if callable(count_documents):
        return int(count_documents(query))
    find = getattr(coll, "find", None)
    if callable(find):
        return len(list(find(query)))
    return 0

def ensure_indexes(db):
    db[COLLECTION].create_index("source_inbound_provider_id", unique=True,
        partialFilterExpression={"source_inbound_provider_id": {"$exists": True}},
        name="uq_commercial_source_inbound")
    db[COLLECTION].create_index([("commercial_processing_state", 1), ("next_attempt_at", 1)],
        name="commercial_processing_ready")
    db[COLLECTION].create_index(
        [("commercial_processing_state", 1), ("source_portal", 1), ("source_external_id", 1)],
        name="commercial_waiting_inventory_identity",
    )
    db[COLLECTION].create_index(
        [("commercial_processing_state", 1), ("source_url_normalized", 1)],
        name="commercial_waiting_inventory_url",
    )

def _state(db, event_id, state, reason, now):
    db[COLLECTION].update_one({"_id": event_id}, {"$set": {
        "commercial_processing_state": state, "updated_at": now},
        "$push": {"history": {"at": now, "state": state, "reason": reason}}})

def process_inbound(db, *, inbound_provider_id, phone, text, received_at=None,
                    is_test=False, allow_stored_property_fallback: bool = True):
    """Persist one commercial event; property-less inbound never gets assigned."""
    from .phone_utils import has_real_phone, normalize_phone_strict, phone_identity_variants
    source_id = str(inbound_provider_id)
    raw_phone = str(phone or "").strip()
    normalized_phone = normalize_phone_strict(raw_phone)
    phone_is_real = has_real_phone(raw_phone)
    existing_event = db[COLLECTION].find_one({"source_inbound_provider_id": source_id})
    if existing_event and existing_event.get("commercial_processing_state") == COMPLETED:
        _release_visit_alert(db, existing_event)
        return existing_event

    lead = None
    if existing_event and existing_event.get("lead_id") is not None:
        linked_id = existing_event.get("lead_id")
        lead = db["leads"].find_one({"_id": linked_id})
        if not lead and isinstance(linked_id, str):
            try:
                from bson import ObjectId
                lead = db["leads"].find_one({"_id": ObjectId(linked_id)})
            except Exception:
                lead = None
        if lead and not phone_is_real:
            stored_phones = (
                lead.get("contact_phone_normalized"),
                lead.get("contact_phone"),
                lead.get("phone"),
                (lead.get("prospecto") or {}).get("phone"),
            )
            stored_phone = next((value for value in stored_phones if has_real_phone(value)), None)
            if stored_phone:
                normalized_phone = normalize_phone_strict(stored_phone)
                phone_is_real = True

    if not lead and phone_is_real:
        lead = db["leads"].find_one({
            "phone": {"$in": phone_identity_variants(raw_phone)},
        })
    phone = normalized_phone if phone_is_real else raw_phone
    now = _now()
    event = db[COLLECTION].find_one_and_update(
        {"source_inbound_provider_id": source_id},
        {"$setOnInsert": {
            "source_inbound_provider_id": str(inbound_provider_id),
            "lead_id": lead.get("_id") if lead else None, "phone": phone,
            "received_at": received_at or now, "created_at": now, "updated_at": now,
            "attempts": 0, "is_test": bool(is_test),
            "message_domain": "commercial_processing", "message_type": "property_resolution",
            "responsible_service": "commercial_intake",
            "idempotency_key": f"commercial:inbound:{inbound_provider_id}",
            "history": [{"at": now, "state": "received", "reason": "inbound"}]}},
        upsert=True, return_document=ReturnDocument.AFTER)
    db[COLLECTION].update_one({"_id": event["_id"]}, {"$set": {
        "source_message": str(text or ""),
        "updated_at": now,
    }})
    if not lead:
        reason = "lead_not_available" if phone_is_real else "invalid_contact_phone"
        if not phone_is_real:
            db[COLLECTION].update_one({"_id": event["_id"]}, {"$set": {
                "notification_eligible": False,
            }})
        _state(db, event["_id"], WAITING_PROPERTY, reason, now)
        return db[COLLECTION].find_one({"_id": event["_id"]})
    if not phone_is_real:
        db[COLLECTION].update_one({"_id": event["_id"]}, {"$set": {
            "lead_id": lead["_id"], "notification_eligible": False,
        }})
        _state(db, event["_id"], WAITING_PROPERTY, "invalid_contact_phone", now)
        return db[COLLECTION].find_one({"_id": event["_id"]})
    stored_reference = event.get("source_property_code")
    if stored_reference and event.get("commercial_processing_state") in {WAITING_INVENTORY, RECONCILING}:
        # A Prop360 ingestion may have enriched prospecto.codigo after the
        # WhatsApp event failed. Keep the original external reference while
        # resuming that event, rather than replacing the MLC URL with 7733.
        raw = str(stored_reference).strip()
    else:
        raw = _candidate(
            text, lead, allow_stored_property_fallback=allow_stored_property_fallback,
        )
    if not raw:
        db["leads"].update_one({"_id": lead["_id"]}, {"$set": {
            "commercial_processing_state": WAITING_PROPERTY, "assignment_type": "NO_PROPERTY",
            "commercial_notification_eligible": False}})
        _state(db, event["_id"], WAITING_PROPERTY, "property_not_provided", now)
        return db[COLLECTION].find_one({"_id": event["_id"]})
    prop_meta = {}
    if str(raw).lower().startswith(("http://", "https://")) or re.search(r"\bMLC[-_]?\d+\b", str(raw), re.I):
        prop, prop_meta = lookup_property_link(db, raw)
        if not prop_meta.get("error_code"):
            correlated_prop, correlated_meta = _prop360_correlated_reference(db, lead, event, raw)
            if correlated_prop and (not prop or str(prop.get("codigo") or "") == str(correlated_prop.get("codigo") or "")):
                prop = correlated_prop
                prop_meta = {**prop_meta, **correlated_meta}
    else:
        prop = find_property_by_any_identifier(db, raw)
    if not prop:
        identity = property_reference_identity(raw)
        ambiguous = prop_meta.get("error_code") == "AMBIGUOUS_PROPERTY_REFERENCE"
        db["leads"].update_one({"_id": lead["_id"]}, {"$set": {
            "commercial_processing_state": WAITING_INVENTORY,
            "assignment_type": "AMBIGUOUS_PROPERTY_REFERENCE" if ambiguous else "MISSING_PROPERTY",
            "property_resolution_error": "AMBIGUOUS_PROPERTY_REFERENCE" if ambiguous else None,
            **identity, "last_lookup_at": now,
            "commercial_notification_eligible": False}, "$inc": {"lookup_attempts": 1}})
        db[COLLECTION].update_one({"_id": event["_id"]}, {"$set": {
            **identity, "source_message": str(text or ""),
            "resolution_error": "AMBIGUOUS_PROPERTY_REFERENCE" if ambiguous else None,
            "candidate_property_codes": prop_meta.get("candidate_codes", []),
            "last_lookup_at": now, "notification_eligible": False},
            "$inc": {"lookup_attempts": 1}})
        _state(db, event["_id"], WAITING_INVENTORY,
               "ambiguous_property_reference" if ambiguous else "property_not_in_inventory", now)
        return db[COLLECTION].find_one({"_id": event["_id"]})
    if not _property_is_active(prop):
        db["leads"].update_one({"_id": lead["_id"]}, {"$set": {
            "commercial_processing_state": INACTIVE_PROPERTY,
            "assignment_type": "INACTIVE_PROPERTY",
            "commercial_notification_eligible": False}})
        db[COLLECTION].update_one({"_id": event["_id"]}, {"$set": {
            "notification_eligible": False, "assignment_type": "INACTIVE_PROPERTY",
            "source_message": str(text or "")}})
        _state(db, event["_id"], INACTIVE_PROPERTY, "property_inactive", now)
        return db[COLLECTION].find_one({"_id": event["_id"]})
    code = str(prop.get("codigo") or raw)
    identity = property_reference_identity(raw)
    # Cache only a source-verified external publication -> exact Prop360 code.
    # This never authorizes a new executive by itself: cycle creation and the
    # active-recipient gate below remain authoritative.
    if (prop_meta.get("match_method") == "publisher_verified_internal_code"
            and prop_meta.get("verified_internal_code") == code):
        from .portal_verified_reference import persist_verified_portal_link
        persist_verified_portal_link(db, str(raw), code, "public_portal")
    property_context = _commercial_property_context(prop, prop_meta)
    previous_prospect = lead.get("prospecto") or {}
    comuna = property_context["comuna"] or previous_prospect.get("comuna") or lead.get("comuna") or ""
    tipo = property_context["tipo"] or previous_prospect.get("tipo") or lead.get("tipo") or ""
    property_operation = (
        property_context["operacion"]
        or previous_prospect.get("operacion")
        or lead.get("operacion")
        or ""
    )
    operation = property_context["operacion_fuente"]
    # Reuse the pure normalization helpers used by classification. Deliberately
    # do not call classify(), which can inspect message history and resolve refs.
    from .processing_service import LeadProcessingService
    tipo_code = _normalize_tipo(tipo)
    operation_code = _normalize_operacion(property_operation)
    commune_ui = LeadProcessingService._normalize_commune_ui(comuna)
    classification = {
        "comuna": comuna,
        "comuna_norm": normalize_commune_v2(comuna),
        "tipo": tipo_code,
        "operacion": operation_code,
        "cluster_id": f"{commune_ui}-{tipo_code}-{operation_code}",
        "zone": get_zone_for_comuna(comuna) if comuna else "unknown",
    }

    # A lead is assigned to a property only ONCE.  process_inbound runs once per
    # inbound message, so follow-up messages about the same property must reuse
    # the existing active cycle and its recipient.  Re-running the router here
    # would advance the round-robin on every message, rotate the executive,
    # close the previous cycle and emit a fresh HOT notification to a different
    # person for the same lead (observed: one conversation notified both Hernán
    # and María Paz, and the lead ended assigned to the wrong executive).
    from .crm_metrics import active_assignment_cycle
    active_cycle = active_assignment_cycle(db, lead["_id"])
    from .crm_assignment_integrity import assignment_context, record_assignment_integrity_alert
    assignment_state = assignment_context(db, lead)
    if active_cycle:
        cycle_prop = str((active_cycle or {}).get("property_code") or "").strip()
        if cycle_prop:
            same_property = cycle_prop == str(code).strip()
        else:
            same_property = str(
                (lead.get("prospecto") or {}).get("codigo") or ""
            ).strip() == str(code).strip()
    else:
        same_property = False

    if active_cycle and not same_property:
        inquiry_id = f"commercial-property:{lead['_id']}:{code}:{inbound_provider_id}"
        db["crm_commercial_property_inquiries"].update_one(
            {"_id": inquiry_id},
            {"$setOnInsert": {
                "lead_id": lead["_id"], "property_code": code,
                "source_inbound_provider_id": str(inbound_provider_id),
                "source_portal": prop_meta.get("portal"),
                "source_external_id": prop_meta.get("external_id"),
                "received_at": now,
                "status": "review_required",
                "active_assignment_cycle_id": active_cycle.get("assignment_cycle_id"),
                "active_property_code": cycle_prop,
                "source_message": str(text or ""),
            }},
            upsert=True,
        )
        record_assignment_integrity_alert(
            db,
            lead_id=lead["_id"],
            issue_code="new_property_interest_requires_opportunity_review",
            evidence={
                "property_code": code, "active_property_code": cycle_prop,
                "active_cycle_id": active_cycle.get("assignment_cycle_id"),
                "source_inbound_provider_id": str(inbound_provider_id),
                "signature": f"{active_cycle.get('assignment_cycle_id')}:{code}",
            },
        )
        db[COLLECTION].update_one({"_id": event["_id"]}, {"$set": {
            **identity,
            "lead_id": lead["_id"], "resolved_property_code": code,
            "related_assignment_cycle_id": active_cycle.get("assignment_cycle_id"),
            "notification_eligible": False, "property_resolved_at": now,
            "source_message": str(text or ""),
        }})
        _state(db, event["_id"], WAITING_OPPORTUNITY_REVIEW,
               "different_property_requires_separate_opportunity_review", now)
        return db[COLLECTION].find_one({"_id": event["_id"]})

    lifecycle = lead.get("lifecycle") or {}
    if len(assignment_state.get("active_cycles") or []) > 1 or (
        (lifecycle.get("current_assignment_cycle_id") or lifecycle.get("assignment_cycle_id"))
        and not (assignment_state.get("active_cycles") or [])
    ):
        record_assignment_integrity_alert(
            db,
            lead_id=lead["_id"],
            issue_code="commercial_intake_blocked_by_assignment_conflict",
            evidence={"issues": assignment_state.get("issues"),
                      "active_cycle_ids": [row.get("assignment_cycle_id") for row in assignment_state.get("active_cycles") or []],
                      "signature": f"{lead['_id']}:{':'.join(assignment_state.get('issues') or [])}"},
        )
        db[COLLECTION].update_one({"_id": event["_id"]}, {"$set": {
            "lead_id": lead["_id"], "resolved_property_code": code,
            "notification_eligible": False, "property_resolved_at": now,
        }})
        _state(db, event["_id"], WAITING_OPPORTUNITY_REVIEW,
               "assignment_cycle_conflict_or_stale_pointer", now)
        return db[COLLECTION].find_one({"_id": event["_id"]})

    if active_cycle and assignment_state.get("status") == "conflict":
        record_assignment_integrity_alert(
            db,
            lead_id=lead["_id"],
            issue_code="commercial_intake_blocked_by_assignment_conflict",
            evidence={
                "issues": assignment_state.get("issues"),
                "cycle_id": active_cycle.get("assignment_cycle_id"),
                "signature": f"{active_cycle.get('assignment_cycle_id')}:{':'.join(assignment_state.get('issues') or [])}",
            },
        )
        db[COLLECTION].update_one({"_id": event["_id"]}, {"$set": {
            "lead_id": lead["_id"], "resolved_property_code": code,
            "related_assignment_cycle_id": active_cycle.get("assignment_cycle_id"),
            "notification_eligible": False, "property_resolved_at": now,
        }})
        _state(db, event["_id"], WAITING_OPPORTUNITY_REVIEW,
               "assignment_mirror_conflict", now)
        return db[COLLECTION].find_one({"_id": event["_id"]})

    existing_owner = str(
        lead.get("ejecutivo_asignado") or (lead.get("prospecto") or {}).get("ejecutivo") or ""
    ).strip()
    lead_stage = str(lead.get("pipeline_stage") or lead.get("stage") or "").strip().upper()
    if lead_stage in {"ARCHIVED", "CLOSED", "CLOSED_LOST", "CLOSED_WON", "SUPPRESSED"}:
        record_assignment_integrity_alert(
            db,
            lead_id=lead["_id"],
            issue_code="closed_lead_reactivation_requires_context_review",
            evidence={"stage": lead_stage, "property_code": code,
                      "source_inbound_provider_id": str(inbound_provider_id),
                      "signature": f"{lead['_id']}:{lead_stage}:{code}"},
        )
        _state(db, event["_id"], WAITING_OPPORTUNITY_REVIEW,
               "closed_lead_requires_explicit_reactivation", now)
        return db[COLLECTION].find_one({"_id": event["_id"]})

    assigned_labels = {"No Asignado", "No asignado", "Sin Asignar", "Sin asignar", ""}
    # A Prop360 merge may have written both owner mirrors but failed before
    # creating the cycle. Only the exact correlated original event permits
    # completing this partial assignment; unrelated legacy owners stay blocked.
    repair_owner = bool(
        not active_cycle
        and prop_meta.get("match_method") == "correlated_prop360_event"
        and existing_owner and existing_owner not in assigned_labels
        and lead.get("ejecutivo_asignado") == existing_owner
        and previous_prospect.get("ejecutivo") == existing_owner
        and not lifecycle.get("current_assignment_cycle_id")
        and not lifecycle.get("assignment_cycle_id")
        and not lifecycle.get("assigned_to_user_id")
        and assignment_state.get("issues") == ["assignment_without_active_cycle"]
        and not db["crm_assignment_cycles"].find_one({"lead_id": {"$in": [lead["_id"], str(lead["_id"])]}})
    )
    if not active_cycle and existing_owner and existing_owner not in assigned_labels and not repair_owner:
        current_property = str(
            (lead.get("prospecto") or {}).get("codigo") or lead.get("codigo") or ""
        ).strip()
        if current_property and current_property != str(code).strip():
            record_assignment_integrity_alert(
                db,
                lead_id=lead["_id"],
                issue_code="new_property_interest_requires_opportunity_review",
                evidence={"property_code": code, "lead_property_code": current_property,
                          "owner_name": existing_owner,
                          "signature": f"{lead['_id']}:{current_property}:{code}"},
            )
            _state(db, event["_id"], WAITING_OPPORTUNITY_REVIEW,
                   "different_property_without_canonical_cycle", now)
            return db[COLLECTION].find_one({"_id": event["_id"]})
        lifecycle = lead.get("lifecycle") or {}
        record_assignment_integrity_alert(
            db,
            lead_id=lead["_id"],
            issue_code="assigned_lead_without_active_cycle_requires_review",
            evidence={"owner_name": existing_owner, "property_code": code,
                      "has_cycle_pointer": bool(
                          lifecycle.get("current_assignment_cycle_id")
                          or lifecycle.get("assignment_cycle_id")
                      ),
                      "signature": f"{lead['_id']}:{existing_owner}:{code}"},
        )
        _state(db, event["_id"], WAITING_OPPORTUNITY_REVIEW,
               "assigned_lead_without_active_cycle", now)
        return db[COLLECTION].find_one({"_id": event["_id"]})

    reuse = bool(active_cycle) and same_property
    cycle = None
    if reuse:
        recipient_user_id = str((active_cycle or {}).get("assigned_to_user_id") or "")
        try:
            from bson import ObjectId
            recipient = db["usuarios"].find_one({"_id": ObjectId(recipient_user_id), "is_active": True, "rol": "agente"})
        except Exception:
            recipient = None
        recipient_phone = (
            ((recipient or {}).get("telefono") or (recipient or {}).get("tel")
             or (recipient or {}).get("movil")) if recipient else None
        )
        if recipient and recipient_phone:
            cycle = active_cycle
            assignment_type = "PROPERTY"
        else:
            record_assignment_integrity_alert(
                db,
                lead_id=lead["_id"],
                issue_code="active_assignment_owner_unavailable",
                evidence={"cycle_id": active_cycle.get("assignment_cycle_id"),
                          "owner_user_id": recipient_user_id,
                          "signature": str(active_cycle.get("assignment_cycle_id"))},
            )
            db[COLLECTION].update_one({"_id": event["_id"]}, {"$set": {
                "lead_id": lead["_id"], "resolved_property_code": code,
                "assignment_cycle_id": active_cycle.get("assignment_cycle_id"),
                "notification_eligible": False,
            }})
            _state(db, event["_id"], FAILED_RECIPIENT,
                   "canonical_assignment_owner_unavailable", now)
            return db[COLLECTION].find_one({"_id": event["_id"]})
    if not reuse:
        if repair_owner:
            executive, assignment_type = existing_owner, "PROPERTY"
        else:
            executive, _unused, assignment_type = find_responsible_executive(
                property_code=code, comuna=comuna, lead_phone=phone)
        recipient = db["usuarios"].find_one({"nombre": executive, "is_active": True, "rol": "agente"})
        recipient_phone = (recipient or {}).get("telefono") or (recipient or {}).get("tel") or (recipient or {}).get("movil")
    if not recipient or not recipient_phone:
        db[COLLECTION].update_one({"_id": event["_id"]}, {"$set": {
            "notification_eligible": False, "provider_called": False, "assignment_type": assignment_type}})
        _state(db, event["_id"], FAILED_RECIPIENT, "active_recipient_phone_missing", now)
        return db[COLLECTION].find_one({"_id": event["_id"]})
    if cycle is None:
        cycle = create_assignment_cycle(db, lead=lead, assigned_to_user_id=str(recipient["_id"]),
            assigned_by="commercial_intake", reason="inbound_message", assigned_at=now,
            assigned_to_display_name=recipient["nombre"], property_code=code)
        db["crm_assignment_cycles"].update_one({"assignment_cycle_id": cycle["assignment_cycle_id"],
                                                 "source_event_id": {"$exists": False}},
            {"$set": {"source_inbound_provider_id": str(inbound_provider_id),
                      "source_event_id": str(inbound_provider_id), "source_event_verified": True}})
        cycle = db["crm_assignment_cycles"].find_one({"assignment_cycle_id": cycle["assignment_cycle_id"]}) or cycle
    # A concurrent channel may have committed the cycle after the read above.
    # Notifications and mirrors must follow the winning cycle's owner.
    cycle_owner_id = str(cycle.get("assigned_to_user_id") or "")
    if cycle_owner_id and cycle_owner_id != str(recipient.get("_id")):
        try:
            from bson import ObjectId
            recipient = db["usuarios"].find_one({"_id": ObjectId(cycle_owner_id), "is_active": True})
        except Exception:
            recipient = db["usuarios"].find_one({"nombre": cycle.get("assigned_to_display_name"), "is_active": True})
        recipient_phone = (recipient or {}).get("telefono") or (recipient or {}).get("tel") or (recipient or {}).get("movil")
        if not recipient or not recipient_phone:
            record_assignment_integrity_alert(
                db, lead_id=lead["_id"], issue_code="active_assignment_owner_unavailable",
                evidence={"cycle_id": cycle.get("assignment_cycle_id"),
                          "owner_user_id": cycle_owner_id,
                          "signature": str(cycle.get("assignment_cycle_id"))},
            )
            _state(db, event["_id"], FAILED_RECIPIENT, "canonical_assignment_owner_unavailable", now)
            return db[COLLECTION].find_one({"_id": event["_id"]})
        assignment_type = "PROPERTY"
        reuse = True
        executive = recipient.get("nombre") or cycle.get("assigned_to_display_name")
    pending_other = _pending_other_count(db, lead["_id"], event["_id"])
    lead_lifecycle = lead.get("lifecycle") or {}
    expected_cycle_pointer = lead_lifecycle.get("current_assignment_cycle_id")
    cycle_pointer_guard = {"$or": [
        {"lifecycle.current_assignment_cycle_id": {"$exists": False}},
        {"lifecycle.current_assignment_cycle_id": None},
        {"lifecycle.current_assignment_cycle_id": cycle["assignment_cycle_id"]},
    ]} if expected_cycle_pointer is None else {"lifecycle.current_assignment_cycle_id": cycle["assignment_cycle_id"]}
    mirror_result = db["leads"].update_one({"_id": lead["_id"], "$and": [
        cycle_pointer_guard,
        {"$or": [
            {"ejecutivo_asignado": recipient["nombre"]},
            {"ejecutivo_asignado": {"$exists": False}},
            {"ejecutivo_asignado": None},
            {"ejecutivo_asignado": {"$in": list(assigned_labels)}},
        ]},
        {"$or": [
            {"lifecycle.assigned_to_user_id": str(cycle.get("assigned_to_user_id") or "")},
            {"lifecycle.assigned_to_user_id": {"$exists": False}},
            {"lifecycle.assigned_to_user_id": None},
        ]},
    ]}, {"$set": {
        "ejecutivo_asignado": recipient["nombre"], "prospecto.ejecutivo": recipient["nombre"],
        "prospecto.codigo": code,
        "prospecto.codigo_propiedad": code,
        "prospecto.comuna": comuna or previous_prospect.get("comuna"),
        "prospecto.tipo": tipo or previous_prospect.get("tipo"),
        "prospecto.operacion": property_operation or previous_prospect.get("operacion"),
        "prospecto.operacion_fuente": operation,
        "prospecto.portal_origen": prop_meta.get("portal"),
        "prospecto.external_id_origen": prop_meta.get("external_id"),
        "codigo": code,
        "codigo_propiedad": code,
        **classification,
        "operacion_fuente": operation,
        "portal_origen": prop_meta.get("portal"),
        "external_id_origen": prop_meta.get("external_id"),
        "lifecycle.current_assignment_cycle_id": cycle["assignment_cycle_id"],
        "lifecycle.assignment_cycle_id": cycle["assignment_cycle_id"],
        "lifecycle.assigned_at": cycle.get("assigned_at"),
        "lifecycle.cycle_started_at": cycle.get("cycle_started_at") or cycle.get("assigned_at"),
        "lifecycle.sla_started_at": cycle.get("sla_started_at") or cycle.get("assigned_at"),
        "lifecycle.assigned_to_user_id": cycle.get("assigned_to_user_id"),
        "lifecycle.assigned_to_display_name": cycle.get("assigned_to_display_name"),
        "commercial_processing_state": COMPLETED,
        "assignment_type": assignment_type,
        "commercial_notification_eligible": True,
        "prospecto.link_pendiente": bool(pending_other),
    }})
    if getattr(mirror_result, "matched_count", 0) != 1:
        fresh_after_race = db["leads"].find_one({"_id": lead["_id"]}) or lead
        winner_state = assignment_context(db, fresh_after_race)
        if (winner_state.get("status") != "consistent"
                or str((winner_state.get("cycle") or {}).get("assignment_cycle_id")) != str(cycle.get("assignment_cycle_id"))):
            record_assignment_integrity_alert(
                db, lead_id=lead["_id"], issue_code="commercial_intake_owner_mirror_compare_and_set_failed",
                evidence={"cycle_id": cycle.get("assignment_cycle_id"),
                          "issues": winner_state.get("issues"),
                          "signature": str(cycle.get("assignment_cycle_id"))},
            )
            db[COLLECTION].update_one({"_id": event["_id"]}, {"$set": {
                "lead_id": lead["_id"], "resolved_property_code": code,
                "related_assignment_cycle_id": cycle.get("assignment_cycle_id"),
                "notification_eligible": False,
            }})
            _state(db, event["_id"], WAITING_OPPORTUNITY_REVIEW,
                   "assignment_changed_during_owner_mirror_write", now)
            return db[COLLECTION].find_one({"_id": event["_id"]})
    fresh = db["leads"].find_one({"_id": lead["_id"]}) or lead
    # A reused assignment already owns its notification lifecycle. Resolving
    # or retrying property context must not enqueue a second notification.
    notification = event.get("notification_id") if reuse else None
    if not reuse:
        if str(fresh.get("lead_temperature_effective") or "").upper() == "HOT":
            from .crm_hot_delivery import assign_and_enqueue_hot
            notification = assign_and_enqueue_hot(db, lead=fresh, recipient_user_id=str(recipient["_id"]),
                recipient_name=recipient["nombre"], recipient_phone=str(recipient_phone),
                payload={"phone": phone, "property_code": code, "nombre": (fresh.get("prospecto") or {}).get("nombre"),
                         "last_message": text}, assigned_by="commercial_intake", reason="inbound_message",
                assigned_at=now, source_event_id=str(inbound_provider_id))["notification"]
        else:
            from .crm_non_hot_digest import accumulate_non_hot_lead
            notification = accumulate_non_hot_lead(db, lead=fresh, cycle=cycle)
    notification_id = (
        notification.get("_id") if isinstance(notification, dict) else notification
    )
    db[COLLECTION].update_one({"_id": event["_id"]}, {"$set": {
        **identity,
        "lead_id": fresh["_id"], "resolved_property_code": code,
        "assignment_cycle_id": cycle["assignment_cycle_id"], "assignment_type": assignment_type,
        "notification_id": notification_id, "notification_eligible": True,
        "property_resolved_at": now, "source_message": str(text or ""),
        **({"resolution_method": "correlated_prop360_event",
            "prop360_source_event_id": prop_meta["prop360_source_event_id"]}
           if prop_meta.get("match_method") == "correlated_prop360_event" else {})}})
    _state(db, event["_id"], COMPLETED, "property_resolved_and_routed", now)
    if prop_meta.get("match_method") == "correlated_prop360_event":
        prop360_id = prop_meta["prop360_source_event_id"]
        db["lead_ingest_events"].update_one({
            "source_system": "prop360", "source_event_id": prop360_id,
            "lead_id": lead["_id"], "property_code": code,
            "status": "assignment_review_required",
        }, {"$set": {"status": "completed", "assignment_cycle_id": cycle["assignment_cycle_id"],
                     "recovered_via": "correlated_whatsapp_event", "recovered_at": now}})
        db["leads"].update_one({
            "_id": lead["_id"], "source_events": {"$elemMatch": {
                "source_system": "prop360", "source_event_id": prop360_id, "property_code": code,
                "assignment_cycle_id": None,
            }},
        }, {"$set": {"source_events.$.assignment_cycle_id": cycle["assignment_cycle_id"]}})
    completed = db[COLLECTION].find_one({"_id": event["_id"]})
    _release_visit_alert(db, completed)
    return completed
