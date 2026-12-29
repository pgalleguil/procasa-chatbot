"""Ledger formal de gestiones confirmadas de Captación."""

from __future__ import annotations

import hashlib
import unicodedata
import uuid
from datetime import date, datetime, time, timedelta, timezone

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from captacion_workforce import (
    DEFAULT_TIMEZONE,
    MEMBERSHIP_COLLECTION,
    applicable_target,
    clean_id,
    compliance_status,
    localize,
)
from config import Config
from captacion_contact_identity import (
    phone_learning_enabled,
    record_human_feedback,
    revoke_human_feedback,
)


ATTEMPT_COLLECTION = "captacion_action_attempts"
LEDGER_COLLECTION = "captacion_management_events"
ANOMALY_COLLECTION = "captacion_management_anomalies"
DAILY_METRICS_COLLECTION = "captacion_daily_metrics"
ASSIGNMENT_CYCLE_COLLECTION = "captacion_assignment_cycles"
KPI_REVISION_COLLECTION = "captacion_kpi_revision"
LEDGER_VERSION = "ledger_v2"

VALID_STARTED_ACTIONS = {
    ("call", "tel"),
    ("message", "wa"),
    ("message", "whatsapp"),
    ("message", "email"),
}
VALID_RESULTS = {
    "no_answer",
    "busy",
    "invalid_number",
    "contacted",
    "callback_requested",
    "message_sent",
}
CONTACT_EFFECTIVE_RESULTS = {"contacted", "callback_requested"}
CANCEL_RESULT = "cancel"
ATTEMPT_TTL_HOURS = 24
VALID_CREDIT_EVENT_TYPES = {
    "management_confirmed",
    "manual_decision_confirmed",
    "capture_confirmed",
    "known_broker_auto_match",
}

# Catálogo compartido por /captacion y sus reportes. Sus claves son los
# resultados técnicos que ya producen las reglas centrales de acreditación.
OUTCOME_GROUPS = {
    "pending_next_action": "Pendientes de nueva gestión",
    "management_in_progress": "Gestión en curso",
    "closed_without_capture": "Cerradas sin captación",
    "captured": "Captadas",
    "other_review": "Otros / Por revisar",
}
OUTCOME_COMMUNICATION_LABELS = {
    "no_respondio": "sin respuesta",
}
COMMERCIAL_OUTCOME_DEFINITIONS = {
    "ready_to_contact": ("por_contactar", "Por contactar", "pending_next_action", 10),
    "no_answer": ("no_respondio", "No respondió", "pending_next_action", 20),
    "busy": ("ocupado", "Ocupado", "pending_next_action", 20),
    "callback_requested": ("solicita_llamada_posterior", "Solicita llamada posterior", "pending_next_action", 30),
    "message_sent": ("mensaje_enviado", "Mensaje enviado", "management_in_progress", 40),
    "in_progress": ("en_gestion", "En gestión", "management_in_progress", 40),
    "contacted": ("contactado", "Contactado", "management_in_progress", 50),
    "broker_identified": ("corredor", "Corredor", "closed_without_capture", 70),
    "discarded": ("descartado", "Descartado", "closed_without_capture", 70),
    "unavailable": ("propiedad_no_disponible", "Propiedad no disponible", "closed_without_capture", 70),
    "listing_expired": ("publicacion_expirada", "Publicación expirada", "closed_without_capture", 70),
    "not_interested": ("no_interesado", "No interesado", "closed_without_capture", 70),
    "invalid_number": ("numero_invalido", "Número inválido", "closed_without_capture", 70),
    "captured": ("captado", "Captado", "captured", 100),
    "known_broker_auto_match": (
        "known_broker_auto_match",
        "Corredor conocido (depuración automática)",
        "closed_without_capture",
        70,
    ),
}
COMMERCIAL_RESULT_VALUES = set(COMMERCIAL_OUTCOME_DEFINITIONS)
CONTACT_RESULT_VALUES = set(VALID_RESULTS)
COMMERCIAL_RESULT_STATUS = {
    "ready_to_contact": "Por contactar",
    "in_progress": "En gestión",
    "not_interested": "No interesado",
    "captured": "Captado",
    "broker_identified": "Corredor",
    "known_broker_auto_match": "Corredor",
    "discarded": "Descartado",
    "unavailable": "Propiedad no disponible",
    "listing_expired": "Publicación expirada",
}

# Fuente Ãºnica de verdad para decisiones manuales que representan trabajo
# comercial real. El frontend no decide si una acciÃ³n acredita la meta.
MANUAL_DECISION_RULES = {
    "por contactar": {
        "result": "ready_to_contact",
        "once_per_assignment_cycle": True,
        "requires_transition": True,
    },
    "en gestion": {"result": "in_progress", "requires_transition": True},
    "contacto exitoso": {"result": "contacted", "contact_attempt": True, "contact_effective": True},
    "sin respuesta": {"result": "no_answer", "contact_attempt": True},
    "telefono invalido": {"result": "invalid_number", "contact_attempt": True},
    "reunion agendada": {
        "result": "callback_requested",
        "contact_attempt": True,
        "contact_effective": True,
    },
    "corredor": {"result": "broker_identified"},
    "descartado": {"result": "discarded"},
    "captado": {"result": "captured", "capture": True},
    "propiedad no disponible": {"result": "unavailable"},
    "publicacion expirada": {"result": "listing_expired"},
    "no interesado": {"result": "not_interested"},
}

# Preparar una ficha o declarar un contacto no demuestra un envío.
# Las decisiones de contacto no se acreditan a través de una nota/estado.
MANUAL_UNVERIFIED_CONTACT_STATES = frozenset({
    "por contactar", "en gestion", "contacto exitoso", "sin respuesta",
    "telefono invalido", "reunion agendada",
})

_INDEXES_READY = False


def _record_contact_identity_feedback(db, property_doc: dict, event: dict, commercial_result: str | None) -> None:
    """Persist human feedback and learn broker identity without rewriting listings."""
    portal = str(property_doc.get("origen") or property_doc.get("source_portal") or "").strip().lower()
    classification = {
        "broker_identified": "CORREDOR",
        "captured": "OWNER",
    }.get(str(commercial_result or ""))
    if not classification:
        return
    if classification == "CORREDOR":
        try:
            from broker_registry import learn_broker_identity_from_management

            learn_broker_identity_from_management(
                db,
                property_doc=property_doc,
                event=event,
            )
        except Exception:
            # Registry learning is retriable and must not roll back a valid
            # management event. The ledger remains the source evidence.
            import logging
            logging.getLogger(__name__).exception("No se pudo actualizar broker_identities")

    # The legacy phone identity remains supported for the existing Phone
    # Learning rollout. Universal registry learning above is portal-agnostic.
    if portal not in {"chilepropiedades", "chilepropiedades.cl"} and not phone_learning_enabled():
        return
    try:
        record_human_feedback(
            db,
            property_doc=property_doc,
            event=event,
            classification=classification,
        )
    except Exception:
        # Feedback persistence must not make a valid CRM status change fail.
        # The management event remains the source evidence for a retry/audit.
        import logging
        logging.getLogger(__name__).exception("No se pudo persistir identidad de contacto")


def _actor_assignment_context(property_doc: dict | None, actor_user: dict | None) -> dict:
    """Keep the assigned executive separate from the user performing the action."""
    property_doc = property_doc or {}
    actor_user = actor_user or {}
    gestion = property_doc.get("gestion") or {}
    assigned_name = str(
        gestion.get("ejecutivo_nombre")
        or gestion.get("ejecutivo_asignado")
        or ""
    ).strip()
    if assigned_name.casefold() in {"sin asignar", "sin asignado", "unassigned", "none", "null"}:
        assigned_name = ""
    return {
        "assigned_executive_id": clean_id(
            gestion.get("ejecutivo_id")
            or gestion.get("assigned_to")
            or gestion.get("assigned_to_id")
        ),
        "assigned_executive_name": assigned_name,
        "actor_role": str(actor_user.get("rol") or actor_user.get("role") or "").strip(),
    }


def ensure_management_indexes(db) -> None:
    global _INDEXES_READY
    if _INDEXES_READY:
        return
    import time as _idx_time
    _idx0 = _idx_time.perf_counter()
    db[ATTEMPT_COLLECTION].create_index("attempt_id", unique=True, name="captacion_attempt_id")
    db[ATTEMPT_COLLECTION].create_index(
        [("actor_user_id", 1), ("status", 1), ("initiated_at", -1)], name="captacion_attempt_actor_status"
    )
    ledger = db[LEDGER_COLLECTION]
    index_information = getattr(ledger, "index_information", None)
    existing_dedup = index_information().get("captacion_management_dedup") if index_information else None
    if existing_dedup and not existing_dedup.get("sparse"):
        # El índice v1 no permitía varias observaciones no acreditables sin dedup_key.
        ledger.drop_index("captacion_management_dedup")
    db[LEDGER_COLLECTION].create_index("event_id", unique=True, sparse=True, name="captacion_event_id")
    db[LEDGER_COLLECTION].create_index("source_event_id", unique=True, sparse=True, name="captacion_source_event")
    db[LEDGER_COLLECTION].create_index("dedup_key", unique=True, sparse=True, name="captacion_management_dedup")
    db[LEDGER_COLLECTION].create_index("operation_id", unique=True, sparse=True, name="captacion_operation_id")
    db[LEDGER_COLLECTION].create_index(
        [("actor_user_id", 1), ("local_date", 1), ("credited", 1)], name="captacion_ledger_actor_day"
    )
    # Consultas del panel por día/semana y exclusión de reversas. Sin estos
    # índices el fast path temporal debía recorrer demasiado ledger antes de
    # poder resolver los IDs de propiedades.
    db[LEDGER_COLLECTION].create_index(
        [("occurred_at", 1), ("event_type", 1), ("credited", 1)],
        name="captacion_ledger_period",
    )
    db[LEDGER_COLLECTION].create_index(
        [("event_type", 1), ("original_event_id", 1)],
        name="captacion_ledger_reversal",
    )
    db[ANOMALY_COLLECTION].create_index(
        [("actor_user_id", 1), ("local_date", 1), ("status", 1)], name="captacion_anomaly_review"
    )
    db[DAILY_METRICS_COLLECTION].create_index(
        [("user_id", 1), ("local_date", 1)], unique=True, name="captacion_daily_metric_user_day"
    )
    db[ASSIGNMENT_CYCLE_COLLECTION].create_index("assignment_cycle_id", unique=True, name="captacion_assignment_cycle")
    _INDEXES_READY = True
    import logging
    logging.getLogger(__name__).debug(
        f"[CAPTACION_GOAL_PERF] team: ensure_indexes={(_idx_time.perf_counter() - _idx0) * 1000:.0f}ms"
    )


def normalize_started_action(action, channel) -> tuple[str, str]:
    action_value = str(action or "").strip().lower()
    channel_value = str(channel or "").strip().lower()
    if action_value == "call_initiated":
        action_value = "call"
    elif action_value == "message_sent":
        action_value = "message"
    if (action_value, channel_value) not in VALID_STARTED_ACTIONS:
        raise ValueError("Acción o canal no permitido")
    return action_value, channel_value


def normalize_result(result) -> str:
    value = str(result or "").strip().lower()
    aliases = {
        "sin respuesta": "no_answer",
        "no respondió": "no_answer",
        "ocupado": "busy",
        "número inválido": "invalid_number",
        "contactado": "contacted",
        "solicita llamada posterior": "callback_requested",
        "mensaje enviado": "message_sent",
        "cancelar": "cancel",
    }
    value = aliases.get(value, value)
    if value not in VALID_RESULTS | {CANCEL_RESULT}:
        raise ValueError("Resultado de gestión no permitido")
    return value


def normalize_commercial_result(result) -> str | None:
    """Normaliza el resultado comercial opcional de una gestión combinada."""
    if result in (None, ""):
        return None
    value = unicodedata.normalize("NFKD", str(result).strip().casefold())
    value = "".join(char for char in value if not unicodedata.combining(char))
    aliases = {
        "no interesado": "not_interested",
        "no_interesado": "not_interested",
        "captado": "captured",
        "captada": "captured",
        "corredor": "broker_identified",
        "descartado": "discarded",
        "propiedad no disponible": "unavailable",
        "publicacion expirada": "listing_expired",
        "en gestion": "in_progress",
        "por contactar": "ready_to_contact",
    }
    value = aliases.get(value, value)
    if value not in COMMERCIAL_RESULT_VALUES:
        raise ValueError("Resultado comercial no permitido")
    return value


def bump_captacion_kpi_revision(db) -> int:
    """Incrementa una revisión compartida para invalidar KPI entre workers."""
    collection = db[KPI_REVISION_COLLECTION]
    updater = getattr(collection, "find_one_and_update", None)
    if updater:
        from pymongo import ReturnDocument
        result = updater(
            {"_id": "captacion_kpi_revision"},
            {"$inc": {"revision": 1}, "$set": {"updated_at": datetime.now(timezone.utc)}},
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        return int((result or {}).get("revision") or 1)
    # Fallback para dobles de prueba/implementaciones de almacenamiento que no
    # exponen find_one_and_update. MongoDB usa el camino atómico anterior.
    current = get_captacion_kpi_revision(db) + 1
    collection.update_one(
        {"_id": "captacion_kpi_revision"},
        {"$set": {"revision": current, "updated_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    return current


def get_captacion_kpi_revision(db) -> int:
    row = db[KPI_REVISION_COLLECTION].find_one({"_id": "captacion_kpi_revision"}) or {}
    return int(row.get("revision") or 0)


def normalize_manual_status(status) -> str:
    value = unicodedata.normalize("NFKD", str(status or "").strip().casefold())
    return " ".join("".join(char for char in value if not unicodedata.combining(char)).split())


def evaluate_manual_decision(*, status, previous_status=None, notes=None, outcome=None, is_automatic=False) -> dict:
    """EvalÃºa una decisiÃ³n manual sin escribir ni acreditar eventos."""
    normalized_status = normalize_manual_status(status)
    rule = MANUAL_DECISION_RULES.get(normalized_status)
    evidence = str(notes or outcome or "").strip()
    changed = normalize_manual_status(previous_status) != normalized_status
    if is_automatic:
        return {"eligible": False, "reason": "automatic_change", "status": normalized_status}
    if not rule:
        return {"eligible": False, "reason": "status_not_creditable", "status": normalized_status}
    if normalized_status in MANUAL_UNVERIFIED_CONTACT_STATES:
        return {"eligible": False, "reason": "verified_contact_required", "status": normalized_status}
    if rule.get("requires_transition") and not changed:
        return {"eligible": False, "reason": "real_transition_required", "status": normalized_status}
        return {"eligible": False, "reason": "real_transition_required", "status": normalized_status}
    if rule.get("requires_context") and not evidence:
        return {"eligible": False, "reason": "context_required", "status": normalized_status}
    if not changed:
        return {"eligible": False, "reason": "no_meaningful_change", "status": normalized_status}
    return {
        "eligible": True,
        "reason": None,
        "status": normalized_status,
        "result": rule["result"],
        "contact_attempt": bool(rule.get("contact_attempt")),
        "contact_effective": bool(rule.get("contact_effective")),
        "capture": bool(rule.get("capture")),
        "evidence": evidence,
    }


def assignment_cycle_id(property_doc: dict) -> str:
    gestion = property_doc.get("gestion") or {}
    current = clean_id(gestion.get("assignment_cycle_id"))
    if current:
        return current
    seed = "|".join(
        [
            clean_id(property_doc.get("_id")),
            clean_id(gestion.get("ejecutivo_id")),
            clean_id(gestion.get("fecha_asignacion")),
        ]
    )
    return "legacy-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def new_assignment_cycle(*, property_id, user_id, assigned_at=None, assigned_by=None, reason="assignment") -> dict:
    assigned_at = assigned_at or datetime.now(timezone.utc)
    if assigned_at.tzinfo is None:
        assigned_at = assigned_at.replace(tzinfo=timezone.utc)
    return {
        "assignment_cycle_id": str(uuid.uuid4()),
        "property_id": clean_id(property_id),
        "user_id": clean_id(user_id),
        "assigned_at": assigned_at.astimezone(timezone.utc),
        "assigned_by": clean_id(assigned_by) or None,
        "reason": reason,
        "status": "active",
        "first_valid_action_at": None,
    }


def ensure_assignment_cycle(db, property_doc: dict) -> str:
    cycle_id = assignment_cycle_id(property_doc)
    gestion = property_doc.get("gestion") or {}
    cycle = {
        "assignment_cycle_id": cycle_id,
        "property_id": clean_id(property_doc.get("_id")),
        "user_id": clean_id(gestion.get("ejecutivo_id")),
        "assigned_at": gestion.get("fecha_asignacion"),
        "status": "active",
        "legacy_inferred": cycle_id.startswith("legacy-"),
        "updated_at": datetime.now(timezone.utc),
    }
    db[ASSIGNMENT_CYCLE_COLLECTION].update_one(
        {"assignment_cycle_id": cycle_id}, {"$setOnInsert": cycle}, upsert=True
    )
    if not gestion.get("assignment_cycle_id"):
        Config.get_captacion_collection(db).update_one(
            {"_id": property_doc["_id"], "gestion.assignment_cycle_id": {"$exists": False}},
            {"$set": {"gestion.assignment_cycle_id": cycle_id}},
        )
    return cycle_id


def close_active_assignment_cycles_for_broker(
    db,
    property_id,
    *,
    occurred_at=None,
    reason="broker_veto",
) -> int:
    """Close stale captacion cycles when a property becomes non-assignable.

    The property document and the cycle ledger are separate sources used by
    different CRM views.  Updating only ``gestion`` can leave an old cycle
    active and make a broker appear assigned after cleanup.  This helper is
    idempotent and closes only active cycles for the exact property id.
    """
    property_key = clean_id(property_id)
    if not property_key:
        return 0
    occurred_at = occurred_at or datetime.now(timezone.utc)
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=timezone.utc)
    result = db[ASSIGNMENT_CYCLE_COLLECTION].update_many(
        {"property_id": property_key, "status": "active"},
        {"$set": {
            "status": "closed",
            "closed_at": occurred_at.astimezone(timezone.utc),
            "closed_reason": str(reason),
            "updated_at": occurred_at.astimezone(timezone.utc),
        }},
    )
    return int(getattr(result, "modified_count", 0) or 0)


def reconcile_broker_assignment(
    db,
    property_doc: dict,
    *,
    reason: str = "broker_veto",
    occurred_at=None,
) -> dict:
    """Idempotently remove an assignment made invalid by broker evidence."""
    property_id = property_doc.get("_id")
    if property_id in (None, ""):
        return {"status": "missing_property_id", "assigned_removed": False, "cycles_closed": 0}
    occurred_at = occurred_at or datetime.now(timezone.utc)
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=timezone.utc)
    collection = Config.get_captacion_collection(db)
    current = collection.find_one({"_id": property_id}) or property_doc
    gestion = current.get("gestion") or {}
    previous_assignment = (
        gestion.get("ejecutivo_id")
        or gestion.get("ejecutivo_asignado")
        or gestion.get("ejecutivo_nombre")
    )
    already_reconciled = (
        not previous_assignment
        and str(gestion.get("estado") or "").strip().casefold() == "corredor"
        and str(gestion.get("estado_captacion") or "").strip().casefold() == "corredor"
        and not gestion.get("assignment_cycle_id")
    )
    if already_reconciled:
        return {
            "status": "already_reconciled",
            "assigned_removed": False,
            "cycles_closed": close_active_assignment_cycles_for_broker(
                db,
                property_id,
                occurred_at=occurred_at,
                reason=reason,
            ),
            "modified_count": 0,
        }
    history = {
        "timestamp": occurred_at.astimezone(timezone.utc),
        "from_state": gestion.get("estado") or gestion.get("estado_captacion") or "",
        "to_state": "Corredor",
        "source": "canonical_broker_reconciliation",
        "reason": str(reason),
        "previous_assignment": str(previous_assignment or ""),
    }
    result = collection.update_one(
        {"_id": property_id},
        {
            "$set": {
                "gestion.ejecutivo_id": None,
                "gestion.ejecutivo_asignado": None,
                "gestion.ejecutivo_nombre": None,
                "gestion.ejecutivo_email": None,
                "gestion.assignment_cycle_id": None,
                "gestion.estado": "Corredor",
                "gestion.estado_captacion": "Corredor",
                "gestion.assignment_reconciled_at": occurred_at.astimezone(timezone.utc),
                "gestion.assignment_reconciled_reason": str(reason),
            },
            "$push": {"gestion.status_history": history},
        },
    )
    cycles_closed = close_active_assignment_cycles_for_broker(
        db,
        property_id,
        occurred_at=occurred_at,
        reason=reason,
    )
    return {
        "status": "reconciled" if getattr(result, "modified_count", 0) else "already_reconciled",
        "assigned_removed": bool(previous_assignment),
        "cycles_closed": cycles_closed,
        "modified_count": int(getattr(result, "modified_count", 0) or 0),
    }


def record_known_broker_auto_match(
    db,
    *,
    property_doc: dict,
    identity: dict,
    actor_user_id,
    actor_name: str = "",
    now=None,
) -> dict:
    """Credit a visible phone lookup, never as a real contact attempt."""
    if not phone_learning_enabled() and not (property_doc.get("origen") == "yapo" and identity.get("executive_registry_match") is True):
        return {"matched": False, "credited": False, "reason": "global_lookup_disabled"}
    if str(identity.get("status") or "").upper() != "CORREDOR_CONFIRMED":
        return {"matched": False, "credited": False, "reason": "identity_not_human_broker"}

    property_id = clean_id(property_doc.get("_id") or property_doc.get("listing_id"))
    actor_id = clean_id(actor_user_id)
    identity_key = str(identity.get("identity_key") or "")
    if not property_id or not actor_id or not identity_key:
        return {"matched": False, "credited": False, "reason": "missing_match_context"}

    occurred_at = now or datetime.now(timezone.utc)
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=timezone.utc)
    occurred_at = occurred_at.astimezone(timezone.utc)
    cycle_id = ensure_assignment_cycle(db, property_doc)
    dedup_key = f"known-broker-auto-match:{property_id}:{cycle_id}:{identity_key}"
    ledger = db[LEDGER_COLLECTION]
    existing = ledger.find_one({"dedup_key": dedup_key})

    evidence = list(identity.get("evidence") or [])
    human_evidence = [item for item in evidence if item.get("source") == "HUMAN_FEEDBACK"]
    origin_evidence = human_evidence[0] if human_evidence else (evidence[0] if evidence else {})
    phone = str(identity.get("phone_normalized") or "")
    audit = {
        "phone_masked": f"***{phone[-4:]}" if phone else "(sin teléfono)",
        "identity_id": str(identity.get("_id") or identity_key),
        "identity_key": identity_key,
        "current_portal": str(property_doc.get("origen") or property_doc.get("source_portal") or "").strip().lower(),
        "current_property_id": property_id,
        "confirmation_origin_portal": origin_evidence.get("portal") or (identity.get("confirmed_portals") or [""])[0],
        "confirmation_origin_event_id": origin_evidence.get("event_id") or "",
        "original_confirmation_at": origin_evidence.get("occurred_at") or identity.get("last_human_confirmation_at"),
        "current_executive_id": actor_id,
        "current_executive_name": str(actor_name or ""),
        "matched_at": occurred_at,
        "state_before": str((property_doc.get("gestion") or {}).get("estado") or ""),
        "result_after": "known_broker_auto_match",
    }
    if existing:
        _mark_known_broker_property(db, property_doc, existing.get("event_id"), occurred_at, actor_name, write_history=False)
        return {
            "matched": True,
            "credited": bool(existing.get("credited")),
            "event_id": existing.get("event_id"),
            "audit": existing.get("audit") or audit,
            "message": "Teléfono identificado como corredor previamente. El dato fue marcado como Corredor y no requiere continuar la gestión.",
        }

    event_id = str(uuid.uuid4())
    event = {
        "event_id": event_id,
        "event_type": "known_broker_auto_match",
        "credited": True,
        "commercially_valid": True,
        "dedup_key": dedup_key,
        "property_id": property_id,
        "assignment_cycle_id": cycle_id,
        "actor_user_id": actor_id,
        "actor_name_snapshot": str(actor_name or ""),
        "action": "phone_lookup",
        "channel": "crm",
        "result": "known_broker_auto_match",
        "commercial_result": "known_broker_auto_match",
        "contact_result": None,
        "contact_attempt": False,
        "contact_effective": False,
        "notes": "Coincidencia automática por teléfono previamente confirmado por un humano.",
        "occurred_at": occurred_at,
        "local_date": localize(occurred_at, DEFAULT_TIMEZONE).date().isoformat(),
        "timezone": DEFAULT_TIMEZONE,
        "source_system": "captacion_crm",
        "migration_version": LEDGER_VERSION,
        "legacy_inferred": False,
        "identity_id": audit["identity_id"],
        "identity_key": identity_key,
        "identity_status": identity.get("status"),
        "audit": audit,
    }
    write = ledger.update_one({"dedup_key": dedup_key}, {"$setOnInsert": event}, upsert=True)
    if not getattr(write, "upserted_id", None):
        existing = ledger.find_one({"dedup_key": dedup_key}) or event
        _mark_known_broker_property(db, property_doc, existing.get("event_id"), occurred_at, actor_name, write_history=False)
        return {
            "matched": True,
            "credited": bool(existing.get("credited")),
            "event_id": existing.get("event_id"),
            "audit": existing.get("audit") or audit,
            "message": "Teléfono identificado como corredor previamente. El dato fue marcado como Corredor y no requiere continuar la gestión.",
        }

    _mark_known_broker_property(db, property_doc, event_id, occurred_at, actor_name, write_history=True)
    recalculate_daily_metric(db, actor_id, localize(occurred_at, DEFAULT_TIMEZONE).date(), now=occurred_at)
    audit_management_patterns(db, event)
    bump_captacion_kpi_revision(db)
    return {
        "matched": True,
        "credited": True,
        "event_id": event_id,
        "audit": audit,
        "message": "Teléfono identificado como corredor previamente. El dato fue marcado como Corredor y no requiere continuar la gestión.",
    }


def _mark_known_broker_property(db, property_doc: dict, event_id, occurred_at, actor_name, *, write_history: bool) -> None:
    """Close the current property idempotently after a known-broker match."""
    collection = Config.get_captacion_collection(db)
    current_status = str((property_doc.get("gestion") or {}).get("estado") or "")
    update = {
        "$set": {
            "gestion.estado": "Corredor",
            "gestion.estado_captacion": "Corredor",
            "gestion.fecha_ultima_gestion": occurred_at,
            "gestion.known_broker_auto_match": True,
            "gestion.known_broker_auto_match_event_id": event_id,
        }
    }
    if write_history and current_status != "Corredor":
        update["$push"] = {"gestion.status_history": {
            "timestamp": occurred_at,
            "from_state": current_status,
            "to_state": "Corredor",
            "user": str(actor_name or ""),
            "source": "KNOWN_BROKER_AUTO_MATCH",
        }}
    collection.update_one({"_id": property_doc.get("_id")}, update)
    close_active_assignment_cycles_for_broker(
        db,
        property_doc.get("_id"),
        occurred_at=occurred_at,
        reason="known_broker_auto_match",
    )


def management_dedup_key(property_id, actor_user_id, occurred_at, timezone_name=DEFAULT_TIMEZONE) -> str:
    local = localize(occurred_at, timezone_name)
    return f"{clean_id(property_id)}:{clean_id(actor_user_id)}:{local.date().isoformat()}"


def _write_credited_event_or_observation(db, event: dict) -> tuple[bool, str]:
    """Conserva todo evento válido y acredita solo el primero de su unidad diaria."""
    dedup_key = event["dedup_key"]
    write = db[LEDGER_COLLECTION].update_one(
        {"dedup_key": dedup_key}, {"$setOnInsert": event}, upsert=True
    )
    credited = bool(getattr(write, "upserted_id", None))
    if credited:
        return True, clean_id(event.get("event_id"))

    existing = db[LEDGER_COLLECTION].find_one({"dedup_key": dedup_key}, {"event_id": 1}) or {}
    observation = dict(event)
    observation.pop("dedup_key", None)
    observation["credited"] = False
    observation["credit_duplicate"] = True
    observation["duplicate_of_event_id"] = clean_id(existing.get("event_id")) or None
    observation["commercially_valid"] = True
    db[LEDGER_COLLECTION].insert_one(observation)
    return False, observation["duplicate_of_event_id"] or clean_id(observation.get("event_id"))


def start_management_attempt(
    db,
    *,
    property_doc: dict,
    actor_user: dict,
    action,
    channel,
    message=None,
    phone=None,
    template_used=None,
    now=None,
) -> dict:
    ensure_management_indexes(db)
    action_value, channel_value = normalize_started_action(action, channel)
    actor_user_id = clean_id(actor_user.get("_id"))
    if not actor_user_id:
        raise ValueError("El usuario no posee user_id")
    occurred_at = now or datetime.now(timezone.utc)
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=timezone.utc)
    attempt_id = str(uuid.uuid4())
    cycle_id = ensure_assignment_cycle(db, property_doc)
    document = {
        "attempt_id": attempt_id,
        "status": "pending_confirmation",
        "property_id": clean_id(property_doc.get("_id")),
        "assignment_cycle_id": cycle_id,
        "actor_user_id": actor_user_id,
        "actor_name_snapshot": actor_user.get("nombre") or actor_user.get("username") or "",
        "actor_email_snapshot": actor_user.get("email") or "",
        "action": action_value,
        "channel": channel_value,
        "message_snapshot": str(message or ""),
        "phone_snapshot": str(phone or ""),
        "template_snapshot": str(template_used or ""),
        "initiated_at": occurred_at.astimezone(timezone.utc),
        "expires_at": occurred_at.astimezone(timezone.utc) + timedelta(hours=ATTEMPT_TTL_HOURS),
        "source_system": "captacion_crm",
    }
    db[ATTEMPT_COLLECTION].insert_one(document)
    return {"attempt_id": attempt_id, "status": document["status"], "assignment_cycle_id": cycle_id}


def confirm_management_attempt(db, *, attempt_id, actor_user: dict, result, notes=None, commercial_result=None, now=None) -> dict:
    ensure_management_indexes(db)
    result_value = normalize_result(result)
    commercial_result_value = normalize_commercial_result(commercial_result)
    actor_user_id = clean_id(actor_user.get("_id"))
    attempt = db[ATTEMPT_COLLECTION].find_one({"attempt_id": clean_id(attempt_id)})
    if not attempt:
        raise LookupError("Intento de gestión no encontrado")
    if clean_id(attempt.get("actor_user_id")) != actor_user_id:
        raise PermissionError("El intento pertenece a otro usuario")
    if attempt.get("status") != "pending_confirmation":
        raise ValueError("El intento ya fue resuelto")

    occurred_at = now or datetime.now(timezone.utc)
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=timezone.utc)
    expires_at = attempt["expires_at"]
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if occurred_at.astimezone(timezone.utc) > expires_at:
        db[ATTEMPT_COLLECTION].update_one(
            {"attempt_id": attempt["attempt_id"], "status": "pending_confirmation"},
            {"$set": {"status": "expired", "resolved_at": occurred_at.astimezone(timezone.utc)}},
        )
        raise ValueError("El intento expiró; inicia una nueva gestión")

    # Snapshot assignment context before writing the human event.  The actor
    # may be a supervisor or personal account acting on behalf of an agent.
    property_doc_snapshot = None
    for candidate in (attempt.get("property_id"),):
        if candidate in (None, ""):
            continue
        property_doc_snapshot = Config.get_captacion_collection(db).find_one({"_id": candidate})
        if property_doc_snapshot:
            break
        try:
            property_doc_snapshot = Config.get_captacion_collection(db).find_one({"_id": ObjectId(str(candidate))})
        except Exception:
            property_doc_snapshot = None
        if property_doc_snapshot:
            break
    actor_assignment_context = _actor_assignment_context(property_doc_snapshot, actor_user)

    if result_value == CANCEL_RESULT:
        db[ATTEMPT_COLLECTION].update_one(
            {"attempt_id": attempt["attempt_id"], "status": "pending_confirmation"},
            {"$set": {"status": "cancelled", "result": result_value, "notes": str(notes or ""), "resolved_at": occurred_at.astimezone(timezone.utc)}},
        )
        return {"status": "cancelled", "credited": False, "contact_effective": False}

    # A legacy client can still log an intent or cancel it, but it cannot
    # self-certify WhatsApp delivery or close a captacion via that channel.
    # Only the integrated provider workflow writes captacion_wa: events.
    if str(attempt.get("channel") or "").strip().lower() in {"wa", "whatsapp"}:
        raise ValueError("Envía el WhatsApp desde el CRM; no se admite confirmación manual.")

    local = localize(occurred_at, DEFAULT_TIMEZONE)
    dedup_key = management_dedup_key(attempt["property_id"], actor_user_id, occurred_at)
    event_id = str(uuid.uuid4())
    event = {
        "event_id": event_id,
        "event_type": "management_confirmed",
        "credited": True,
        "dedup_key": dedup_key,
        "property_id": attempt["property_id"],
        "assignment_cycle_id": attempt.get("assignment_cycle_id"),
        "actor_user_id": actor_user_id,
        "actor_name_snapshot": actor_user.get("nombre") or attempt.get("actor_name_snapshot") or "",
        "actor_email_snapshot": actor_user.get("email") or attempt.get("actor_email_snapshot") or "",
        "action": attempt["action"],
        "channel": attempt["channel"],
        "result": commercial_result_value or result_value,
        "contact_result": result_value,
        "commercial_result": commercial_result_value,
        "contact_attempt": True,
        "notes": str(notes or ""),
        "contact_effective": result_value in CONTACT_EFFECTIVE_RESULTS,
        "occurred_at": occurred_at.astimezone(timezone.utc),
        "local_date": local.date().isoformat(),
        "timezone": DEFAULT_TIMEZONE,
        "source_event_id": attempt["attempt_id"],
        "source_system": "captacion_crm",
        "migration_version": LEDGER_VERSION,
        "legacy_inferred": False,
        "commercially_valid": True,
        "created_at": occurred_at.astimezone(timezone.utc),
        **actor_assignment_context,
    }
    try:
        credited, resolved_event_id = _write_credited_event_or_observation(db, event)
    except DuplicateKeyError:
        if not operation_id:
            raise
        existing_operation = db[LEDGER_COLLECTION].find_one({
            "operation_id": operation_id,
            "property_id": property_id,
            "actor_user_id": actor_user_id,
        })
        if not existing_operation:
            raise
        return {
            "status": "confirmed" if existing_operation.get("credited") else "not_credited",
            "credited": bool(existing_operation.get("credited")),
            "event_id": existing_operation.get("event_id"),
            "property_id": property_id,
            "assignment_cycle_id": existing_operation.get("assignment_cycle_id"),
            "reason": existing_operation.get("non_credit_reason"),
        }
    db[ATTEMPT_COLLECTION].update_one(
        {"attempt_id": attempt["attempt_id"], "status": "pending_confirmation"},
        {"$set": {
            "status": "confirmed",
            "result": result_value,
            "notes": str(notes or ""),
            "resolved_at": occurred_at.astimezone(timezone.utc),
            "credited": credited,
            "ledger_event_id": resolved_event_id,
        }},
    )
    property_doc_for_feedback = property_doc_snapshot
    if credited:
        if commercial_result_value in COMMERCIAL_RESULT_STATUS:
            candidates = [attempt["property_id"]]
            try:
                candidates.append(ObjectId(attempt["property_id"]))
            except Exception:
                pass
            for candidate in candidates:
                property_doc = Config.get_captacion_collection(db).find_one({"_id": candidate})
                if property_doc:
                    property_doc_for_feedback = property_doc
                    current_status = (property_doc.get("gestion") or {}).get("estado_captacion") or (property_doc.get("gestion") or {}).get("estado") or "NUEVO"
                    Config.get_captacion_collection(db).update_one(
                        {"_id": candidate},
                        {"$set": {
                            "gestion.estado": COMMERCIAL_RESULT_STATUS[commercial_result_value],
                            "gestion.estado_captacion": COMMERCIAL_RESULT_STATUS[commercial_result_value],
                        }, "$push": {"gestion.status_history": {
                            "timestamp": occurred_at.astimezone(timezone.utc),
                            "from_state": current_status,
                            "to_state": COMMERCIAL_RESULT_STATUS[commercial_result_value],
                            "user": actor_user.get("nombre") or "",
                            "source": "combined_contact_and_commercial_result",
                        }}},
                    )
                    break
        if property_doc_for_feedback is not None:
            _record_contact_identity_feedback(db, property_doc_for_feedback, event, commercial_result_value)
        _record_first_action_for_cycle(db, event)
        recalculate_daily_metric(db, actor_user_id, local.date(), now=occurred_at)
        audit_management_patterns(db, event)
        bump_captacion_kpi_revision(db)
    return {
        "status": "confirmed",
        "credited": credited,
        "event_id": resolved_event_id,
        "property_id": attempt["property_id"],
        "assignment_cycle_id": attempt.get("assignment_cycle_id"),
        "occurred_at": occurred_at.astimezone(timezone.utc),
        "contact_effective": result_value in CONTACT_EFFECTIVE_RESULTS,
        "local_date": local.date().isoformat(),
    }


def record_manual_management_decision(
    db,
    *,
    property_doc: dict,
    actor_user: dict,
    status,
    previous_status=None,
    notes=None,
    outcome=None,
    is_automatic=False,
    now=None,
    operation_id=None,
) -> dict:
    """Acredita una conclusiÃ³n comercial manual usando la misma deduplicaciÃ³n diaria."""
    decision = evaluate_manual_decision(
        status=status,
        previous_status=previous_status,
        notes=notes,
        outcome=outcome,
        is_automatic=is_automatic,
    )
    if not decision["eligible"]:
        return {"status": "not_credited", "credited": False, "reason": decision["reason"]}

    ensure_management_indexes(db)
    actor_user_id = clean_id(actor_user.get("_id"))
    property_id = clean_id(property_doc.get("_id"))
    if not actor_user_id or not property_id:
        raise ValueError("La gestiÃ³n requiere una propiedad y un user_id identificables")
    operation_id = clean_id(operation_id) or None
    if operation_id:
        existing_operation = db[LEDGER_COLLECTION].find_one({
            "operation_id": operation_id,
            "property_id": property_id,
            "actor_user_id": actor_user_id,
        })
        if existing_operation:
            return {
                "status": "confirmed" if existing_operation.get("credited") else "not_credited",
                "credited": bool(existing_operation.get("credited")),
                "event_id": existing_operation.get("event_id"),
                "property_id": property_id,
                "assignment_cycle_id": existing_operation.get("assignment_cycle_id"),
                "reason": existing_operation.get("non_credit_reason"),
            }
    occurred_at = now or datetime.now(timezone.utc)
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=timezone.utc)
    local = localize(occurred_at, DEFAULT_TIMEZONE)
    dedup_key = management_dedup_key(property_id, actor_user_id, occurred_at)
    event_id = str(uuid.uuid4())
    event_type = "capture_confirmed" if decision["capture"] else "manual_decision_confirmed"
    cycle_id = ensure_assignment_cycle(db, property_doc)
    rule = MANUAL_DECISION_RULES[decision["status"]]
    if rule.get("once_per_assignment_cycle") and db[LEDGER_COLLECTION].find_one({
        "property_id": property_id,
        "actor_user_id": actor_user_id,
        "assignment_cycle_id": cycle_id,
        "result": decision["result"],
        "event_type": "manual_decision_confirmed",
    }):
        db[LEDGER_COLLECTION].insert_one({
            "event_id": event_id,
            **({"operation_id": operation_id} if operation_id else {}),
            "event_type": "manual_decision_confirmed",
            "credited": False,
            "credit_duplicate": True,
            "commercially_valid": True,
            "property_id": property_id,
            "assignment_cycle_id": cycle_id,
            "actor_user_id": actor_user_id,
            "actor_name_snapshot": actor_user.get("nombre") or actor_user.get("username") or "",
            "actor_email_snapshot": actor_user.get("email") or "",
            "action": "manual_decision",
            "channel": "manual",
            "result": decision["result"],
            "contact_result": None,
            "commercial_result": decision["result"],
            "status_snapshot": str(status or ""),
            "previous_status_snapshot": str(previous_status or ""),
            "notes": decision["evidence"],
            "contact_attempt": decision["contact_attempt"],
            "contact_effective": decision["contact_effective"],
            "occurred_at": occurred_at.astimezone(timezone.utc),
            "local_date": local.date().isoformat(),
            "timezone": DEFAULT_TIMEZONE,
            "source_event_id": f"manual:{event_id}",
            "source_system": "captacion_crm",
            "migration_version": LEDGER_VERSION,
            "legacy_inferred": False,
            "non_credit_reason": "assignment_cycle_decision_already_recorded",
            "created_at": occurred_at.astimezone(timezone.utc),
            **_actor_assignment_context(property_doc, actor_user),
        })
        return {
            "status": "not_credited",
            "credited": False,
            "reason": "assignment_cycle_decision_already_recorded",
        }
    event = {
        "event_id": event_id,
        **({"operation_id": operation_id} if operation_id else {}),
        "event_type": event_type,
        "credited": True,
        "dedup_key": dedup_key,
        "property_id": property_id,
        "assignment_cycle_id": cycle_id,
        "actor_user_id": actor_user_id,
        "actor_name_snapshot": actor_user.get("nombre") or actor_user.get("username") or "",
        "actor_email_snapshot": actor_user.get("email") or "",
        "action": "manual_decision",
        "channel": "manual",
        "result": decision["result"],
        "contact_result": None,
        "commercial_result": decision["result"],
        "status_snapshot": str(status or ""),
        "previous_status_snapshot": str(previous_status or ""),
        "notes": decision["evidence"],
        "contact_attempt": decision["contact_attempt"],
        "contact_effective": decision["contact_effective"],
        "occurred_at": occurred_at.astimezone(timezone.utc),
        "local_date": local.date().isoformat(),
        "timezone": DEFAULT_TIMEZONE,
        "source_event_id": f"manual:{event_id}",
        "source_system": "captacion_crm",
        "migration_version": LEDGER_VERSION,
        "legacy_inferred": False,
        "commercially_valid": True,
        "created_at": occurred_at.astimezone(timezone.utc),
        **_actor_assignment_context(property_doc, actor_user),
    }
    credited, resolved_event_id = _write_credited_event_or_observation(db, event)
    if credited:
        _record_contact_identity_feedback(db, property_doc, event, decision["result"])
        _record_first_action_for_cycle(db, event)
        recalculate_daily_metric(db, actor_user_id, local.date(), now=occurred_at)
        audit_management_patterns(db, event)
        bump_captacion_kpi_revision(db)
    return {
        "status": "confirmed",
        "credited": credited,
        "event_id": resolved_event_id,
        "property_id": property_id,
        "assignment_cycle_id": cycle_id,
        "occurred_at": occurred_at.astimezone(timezone.utc),
        "contact_effective": decision["contact_effective"],
        "capture": decision["capture"],
        "local_date": local.date().isoformat(),
    }


def record_confirmed_whatsapp_management(db, *, property_doc, actor_user, dispatch_id, cycle_id, occurred_at):
    """Credit verified commercial sending, not a click or successful contact."""
    from captacion_kpis import KPI_PENDING_STATES, is_terminal_captacion_state
    actor = clean_id(actor_user.get("_id"))
    prop = clean_id(property_doc.get("_id"))
    gestion = property_doc.get("gestion") or {}
    if (not actor or not prop or not cycle_id or not dispatch_id
            or clean_id(gestion.get("ejecutivo_id")) != actor
            or clean_id(gestion.get("assignment_cycle_id")) != cycle_id
            or any(is_terminal_captacion_state(gestion.get(k)) for k in ("estado", "estado_captacion"))):
        raise ValueError("captacion_whatsapp_assignment_changed")
    ensure_management_indexes(db)
    now = occurred_at if occurred_at.tzinfo else occurred_at.replace(tzinfo=timezone.utc)
    local = localize(now, DEFAULT_TIMEZONE)
    source_id = "captacion_wa:" + str(dispatch_id)
    ledger = db[LEDGER_COLLECTION]
    event = ledger.find_one({"source_event_id": source_id})
    if not event:
        event = {
            "event_id": source_id, "source_event_id": source_id,
            "event_type": "management_confirmed", "credited": True,
            "dedup_key": management_dedup_key(prop, actor, now),
            "property_id": prop, "assignment_cycle_id": cycle_id,
            "actor_user_id": actor, "actor_name_snapshot": actor_user.get("nombre") or "",
            "actor_email_snapshot": actor_user.get("email") or "",
            "action": "message", "channel": "wa", "result": "message_sent",
            "contact_result": "message_sent", "commercial_result": None,
            "contact_attempt": True, "contact_effective": False,
            "occurred_at": now, "local_date": local.date().isoformat(),
            "timezone": DEFAULT_TIMEZONE, "source_system": "captacion_crm",
            "migration_version": LEDGER_VERSION, "legacy_inferred": False,
            "commercially_valid": True, "created_at": now,
            "notes": "Envío WhatsApp confirmado por proveedor",
            **_actor_assignment_context(property_doc, actor_user),
        }
        try:
            credited, _ = _write_credited_event_or_observation(db, event)
        except DuplicateKeyError:
            # Concurrent retries can only recover this exact source event.
            existing = ledger.find_one({"source_event_id": source_id})
            if not existing:
                raise
            event = existing
            credited = bool(existing.get("credited"))
    else:
        credited = bool(event.get("credited"))
    # Never replace a later commercial result, terminal state or reassignment.
    if (event.get("actor_user_id") != actor or event.get("property_id") != prop
            or event.get("assignment_cycle_id") != cycle_id):
        raise ValueError("captacion_whatsapp_source_mismatch")
    collection = Config.get_captacion_collection(db)
    scope = {"_id": property_doc["_id"], "gestion.ejecutivo_id": gestion.get("ejecutivo_id"),
             "gestion.assignment_cycle_id": gestion.get("assignment_cycle_id")}
    pending = dict(scope, **{
        "gestion.estado": {"$in": list(KPI_PENDING_STATES)},
        "gestion.estado_captacion": {"$in": list(KPI_PENDING_STATES)},
    })
    collection.update_one(pending, {"$set": {"gestion.estado": "En gestión",
                                             "gestion.estado_captacion": "En gestión",
                                             "captacion_priority": 1}})
    collection.update_one(scope, {"$max": {"gestion.fecha_ultima_gestion": now,
                                           "captacion_management_date": now}})
    # Record the first WhatsApp origin separately from the first credited
    # manual action. A central first contact is never overwritten by a later
    # manual message within the same assignment cycle.
    collection.update_one({**scope, "gestion.primer_whatsapp_cycle_id": {"$ne": cycle_id}},
                          {"$set": {"gestion.primer_whatsapp_origen": "EXECUTIVE",
                                     "gestion.primer_whatsapp_at": now,
                                     "gestion.primer_whatsapp_cycle_id": cycle_id}})
    # Replaying an accepted dispatch can repair downstream projections after
    # a crash; the source and daily unique indexes prevent extra credit.
    if credited:
        _record_first_action_for_cycle(db, event)
        recalculate_daily_metric(db, actor, local.date(), now=now)
        bump_captacion_kpi_revision(db)
    from api_captacion import _invalidate_detail_cache, _invalidate_captacion_list_cache
    from captacion_goals import clear_captacion_management_rows_cache
    _invalidate_detail_cache(prop)
    _invalidate_captacion_list_cache()
    clear_captacion_management_rows_cache()
    return {"registered": True, "credited": credited}


def record_central_initial_contact(db, *, property_doc, sending_user, dispatch_id, cycle_id, occurred_at, batch_id):
    """Confirmed first contact by the central campaign: audit, never KPI credit.

    The real sender's WhatsApp session is recorded separately from the actor.
    Keep manual first-action dates and manual daily dedup keys untouched.
    """
    from captacion_kpis import KPI_PENDING_STATES, is_terminal_captacion_state
    assigned = clean_id(sending_user.get("_id"))
    prop = clean_id(property_doc.get("_id"))
    gestion = property_doc.get("gestion") or {}
    if (not assigned or not prop or not cycle_id or not dispatch_id or not batch_id
            or clean_id(gestion.get("ejecutivo_id")) != assigned
            or clean_id(gestion.get("assignment_cycle_id")) != cycle_id
            or any(is_terminal_captacion_state(gestion.get(k)) for k in ("estado", "estado_captacion"))):
        raise ValueError("captacion_central_assignment_changed")
    ensure_management_indexes(db)
    now = occurred_at if occurred_at.tzinfo else occurred_at.replace(tzinfo=timezone.utc)
    local = localize(now, DEFAULT_TIMEZONE)
    source_id = "captacion_wa:" + str(dispatch_id)
    ledger = db[LEDGER_COLLECTION]
    event = {
        "event_id": source_id, "source_event_id": source_id,
        "event_type": "central_initial_contact", "credited": False, "commercially_valid": False,
        "property_id": prop, "assignment_cycle_id": cycle_id,
        "actor_user_id": "SYSTEM_CENTRAL_CAPTACION", "actor_name_snapshot": "Captación centralizada",
        "sending_executive_id": assigned, "sending_executive_name": sending_user.get("nombre") or "",
        "action": "message", "channel": "wa", "result": "message_sent",
        "contact_result": "message_sent", "contact_attempt": True, "contact_effective": False,
        "occurred_at": now, "local_date": local.date().isoformat(), "timezone": DEFAULT_TIMEZONE,
        "source_system": "captacion_automation", "management_origin": "CENTRAL_AUTOMATED",
        "approved_batch_id": str(batch_id), "migration_version": LEDGER_VERSION,
        "legacy_inferred": False, "created_at": now,
        "notes": "Primer mensaje centralizado confirmado por proveedor; no acredita gestión del ejecutivo",
        **_actor_assignment_context(property_doc, {"rol": "system"}),
    }
    try:
        ledger.update_one({"source_event_id": source_id}, {"$setOnInsert": event}, upsert=True)
    except DuplicateKeyError:
        pass  # a concurrent retry may have inserted the exact source
    stored = ledger.find_one({"source_event_id": source_id})
    if (not stored or stored.get("event_type") != "central_initial_contact"
            or stored.get("sending_executive_id") != assigned
            or stored.get("property_id") != prop or stored.get("assignment_cycle_id") != cycle_id
            or stored.get("approved_batch_id") != str(batch_id)):
        raise ValueError("captacion_central_source_mismatch")
    collection = Config.get_captacion_collection(db)
    scope = {"_id": property_doc["_id"], "gestion.ejecutivo_id": gestion.get("ejecutivo_id"),
             "gestion.assignment_cycle_id": gestion.get("assignment_cycle_id")}
    pending = dict(scope, **{"gestion.estado": {"$in": list(KPI_PENDING_STATES)},
                            "gestion.estado_captacion": {"$in": list(KPI_PENDING_STATES)}})
    collection.update_one(pending, {"$set": {"gestion.estado": "En gestión",
                                             "gestion.estado_captacion": "En gestión", "captacion_priority": 1}})
    collection.update_one({**scope, "gestion.primer_whatsapp_cycle_id": {"$ne": cycle_id}},
                          {"$set": {"gestion.primer_whatsapp_origen": "CENTRAL_AUTOMATED",
                                     "gestion.primer_whatsapp_at": now,
                                     "gestion.primer_whatsapp_cycle_id": cycle_id}})
    collection.update_one(scope, {"$set": {"gestion.contacto_centralizado_cycle_id": cycle_id,
        "gestion.contacto_centralizado_dispatch_id": str(dispatch_id),
        "gestion.contacto_centralizado_batch_id": str(batch_id)},
        "$max": {"gestion.contacto_centralizado_at": now}})
    # No first_valid_action_at, management dedup_key, daily metric, or
    # fecha_ultima_gestion is written for central sends.
    from api_captacion import _invalidate_detail_cache, _invalidate_captacion_list_cache
    from captacion_goals import clear_captacion_management_rows_cache
    _invalidate_detail_cache(prop)
    _invalidate_captacion_list_cache()
    clear_captacion_management_rows_cache()
    return {"registered": True, "credited": False}


def _record_first_action_for_cycle(db, event: dict) -> None:
    cycle_id = event.get("assignment_cycle_id")
    occurred_at = event.get("occurred_at")
    db[ASSIGNMENT_CYCLE_COLLECTION].update_one(
        {"assignment_cycle_id": cycle_id, "$or": [{"first_valid_action_at": None}, {"first_valid_action_at": {"$exists": False}}]},
        {"$set": {"first_valid_action_at": occurred_at, "first_event_id": event.get("event_id")}},
    )
    property_id = event.get("property_id")
    candidates = [property_id]
    try:
        candidates.append(ObjectId(property_id))
    except Exception:
        pass
    Config.get_captacion_collection(db).update_one(
        {
            "_id": {"$in": candidates},
            "gestion.assignment_cycle_id": cycle_id,
            "$or": [{"gestion.first_valid_action_at": None}, {"gestion.first_valid_action_at": {"$exists": False}}],
        },
        {"$set": {
            "gestion.first_valid_action_at": occurred_at,
            "gestion.fecha_ultima_gestion": occurred_at,
            "captacion_management_date": occurred_at,
        }},
    )


def _membership_for_day(db, user_id, local_day: date) -> dict | None:
    day_value = local_day.isoformat()
    return db[MEMBERSHIP_COLLECTION].find_one(
        {
            "user_id": clean_id(user_id),
            "enabled": True,
            "start_date": {"$lte": day_value},
            "$or": [{"end_date": None}, {"end_date": {"$exists": False}}, {"end_date": {"$gte": day_value}}],
        }
    )


def _active_credited_events(db, user_id, local_day: date) -> list[dict]:
    rows = list(db[LEDGER_COLLECTION].find(
        {
            "actor_user_id": clean_id(user_id),
            "local_date": local_day.isoformat(),
            "event_type": {"$in": list(VALID_CREDIT_EVENT_TYPES)},
            "$or": [{"credited": True}, {"commercially_valid": True}],
        }
    ))
    credited_ids = {
        clean_id(row.get("event_id")) for row in rows
        if row.get("credited") and row.get("event_id")
    }
    reversed_ids = {
        row.get("original_event_id")
        for row in db[LEDGER_COLLECTION].find(
            {"event_type": "management_reversed", "original_event_id": {"$in": list(credited_ids)}},
            {"original_event_id": 1},
        )
    }
    active_credited_ids = credited_ids - {clean_id(value) for value in reversed_ids}
    return [
        row for row in rows
        if (
            row.get("credited") and clean_id(row.get("event_id")) in active_credited_ids
        ) or (
            row.get("commercially_valid")
            and clean_id(row.get("duplicate_of_event_id")) in active_credited_ids
        )
    ]


def summarize_management_metrics(events: list[dict]) -> dict:
    """Separa las cuatro métricas comerciales usando propiedades únicas."""
    managed = {row["property_id"] for row in events}
    attempts = {
        row["property_id"]
        for row in events
        if row.get("event_type") == "management_confirmed" or row.get("contact_attempt")
    }
    contacts = {row["property_id"] for row in events if row.get("contact_effective")}
    captures = {row["property_id"] for row in events if row.get("event_type") == "capture_confirmed"}
    return {
        "managed_properties": len(managed),
        "contact_attempts": len(attempts),
        "effective_contacts": len(contacts),
        "captures": len(captures),
    }


def _outcome_definition(row: dict) -> dict:
    result = clean_id(row.get("final_result") or row.get("result")).lower()
    definition = COMMERCIAL_OUTCOME_DEFINITIONS.get(result)
    if definition:
        detail, label, group, priority = definition
        if result == "message_sent" and clean_id(row.get("channel")).lower() == "email":
            detail, label = "correo_enviado", "Correo enviado"
        return {"result": result, "detail": detail, "label": label, "group": group, "priority": priority}
    return {
        "result": result or "unknown",
        "detail": result or "sin_resultado",
        "label": clean_id(row.get("result_label") or row.get("result") or "Sin resultado"),
        "group": "other_review",
        "priority": 0,
    }


def resolve_management_unit_outcomes(events: list[dict]) -> list[dict]:
    """Resuelve exactamente un resultado por propiedad/ejecutivo/día."""
    credited_units = set()
    candidates = {}
    for row in events:
        property_id = clean_id(row.get("property_id"))
        actor_user_id = clean_id(row.get("actor_user_id")) or clean_id(row.get("actor"))
        local_date = clean_id(row.get("local_date"))
        if not local_date and row.get("occurred_at"):
            local_date = localize(row.get("occurred_at"), DEFAULT_TIMEZONE).date().isoformat()
        if not property_id or not actor_user_id or not local_date:
            continue
        unit = (property_id, actor_user_id, local_date)
        if row.get("credited", True):
            credited_units.add(unit)
        if not row.get("commercially_valid", row.get("credited", True)):
            continue
        definition = _outcome_definition(row)
        occurred_at = row.get("occurred_at") or datetime.min.replace(tzinfo=timezone.utc)
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        # El resultado más concluyente prevalece; empates se resuelven por el
        # último evento manual válido y finalmente por event_id.
        order = (definition["priority"], occurred_at.astimezone(timezone.utc), clean_id(row.get("event_id")))
        if unit not in candidates or order > candidates[unit][0]:
            candidates[unit] = (order, definition)
    resolved = []
    for unit in sorted(credited_units):
        definition = (candidates.get(unit) or (None, _outcome_definition({})))[1]
        resolved.append({"property_id": unit[0], "actor_user_id": unit[1], "local_date": unit[2], **definition})
    return resolved


def summarize_grouped_outcomes(events: list[dict]) -> dict:
    units = resolve_management_unit_outcomes(events)
    groups = {key: {"label": label, "total": 0, "details": {}} for key, label in OUTCOME_GROUPS.items()}
    detailed = {}
    detail_labels = {}
    for detail, label, group_key, _priority in COMMERCIAL_OUTCOME_DEFINITIONS.values():
        groups[group_key]["details"].setdefault(detail, 0)
        detailed.setdefault(detail, 0)
        detail_labels[detail] = label
    # El CRM confirma email con message_sent + channel=email.
    groups["management_in_progress"]["details"].setdefault("correo_enviado", 0)
    detailed.setdefault("correo_enviado", 0)
    detail_labels["correo_enviado"] = "Correo enviado"
    for unit in units:
        group = groups[unit["group"]]
        group["total"] += 1
        group["details"][unit["detail"]] = group["details"].get(unit["detail"], 0) + 1
        detailed[unit["detail"]] = detailed.get(unit["detail"], 0) + 1
        detail_labels[unit["detail"]] = unit["label"]
    for group in groups.values():
        if sum(group["details"].values()) != group["total"]:
            raise ValueError("El detalle no coincide con su categoría de resultados")
    if sum(group["total"] for group in groups.values()) != len(units):
        raise ValueError("La suma agrupada no coincide con las propiedades gestionadas")
    return {
        "outcome_groups": groups,
        "detailed_outcomes": detailed,
        "detail_labels": detail_labels,
        "requires_outcome_review": groups["other_review"]["total"] > 0,
        "units": units,
    }


def summarize_final_outcomes(events: list[dict]) -> dict:
    """Clasifica una sola vez cada unidad propiedad/ejecutivo/día acreditada.

    Los eventos posteriores de la misma unidad siguen en el ledger como
    observaciones válidas y pueden definir su resultado final, pero nunca
    incrementan la cantidad de propiedades gestionadas.
    """
    return summarize_grouped_outcomes(events)["detailed_outcomes"]


def recalculate_daily_metric(db, user_id, local_day: date | str, now=None) -> dict:
    ensure_management_indexes(db)
    local_day = date.fromisoformat(local_day) if isinstance(local_day, str) else local_day
    membership = _membership_for_day(db, user_id, local_day)
    target_info = applicable_target(db, membership, local_day) if membership else {
        "target": 0, "exempt": True, "reason": "Sin membresía activa", "close_hour": 19
    }
    events = _active_credited_events(db, user_id, local_day)
    counts = summarize_management_metrics(events)
    timestamp = now or datetime.now(timezone.utc)
    status = compliance_status(
        count=counts["managed_properties"],
        target=target_info["target"],
        local_day=local_day,
        now=localize(timestamp, (membership or {}).get("timezone") or DEFAULT_TIMEZONE),
        close_hour=target_info.get("close_hour", 19),
        exempt=target_info.get("exempt", False),
    )
    metric = {
        "user_id": clean_id(user_id),
        "local_date": local_day.isoformat(),
        **counts,
        "target": target_info["target"],
        "compliance_status": status,
        "target_reason": target_info.get("reason"),
        "metric_version": LEDGER_VERSION,
        "recalculated_at": datetime.now(timezone.utc),
    }
    db[DAILY_METRICS_COLLECTION].update_one(
        {"user_id": metric["user_id"], "local_date": metric["local_date"]}, {"$set": metric}, upsert=True
    )
    return metric


def record_capture_event(db, *, property_doc: dict, actor_user: dict, now=None) -> dict:
    return record_manual_management_decision(
        db,
        property_doc=property_doc,
        actor_user=actor_user,
        status="Captado",
        previous_status=None,
        notes=None,
        now=now,
    )


def reverse_management_event(db, *, event_id, actor_user: dict, reason, replacement_status=None, now=None) -> dict:
    ensure_management_indexes(db)
    original = db[LEDGER_COLLECTION].find_one({"event_id": clean_id(event_id), "credited": True})
    if not original:
        raise LookupError("Evento acreditado no encontrado")
    if db[LEDGER_COLLECTION].find_one({"event_type": "management_reversed", "original_event_id": original["event_id"]}):
        raise ValueError("El evento ya fue reversado")
    reason = str(reason or "").strip()
    if not reason:
        raise ValueError("El motivo de reversa es obligatorio")
    replacement_status = str(replacement_status or "").strip()
    state_result = clean_id(original.get("result")).lower()
    feeds_state_kpi = bool(original.get("status_snapshot")) and state_result in COMMERCIAL_RESULT_VALUES
    if feeds_state_kpi and not replacement_status:
        raise ValueError("La reversa requiere replacement_status para mantener consistente el estado operativo")
    if replacement_status:
        valid_statuses = {
            "Por contactar", "En gestión", "Contacto exitoso", "Sin respuesta",
            "Teléfono inválido", "Reunión agendada", "Corredor", "Descartado",
            "Captado", "Propiedad no disponible", "Publicación expirada", "No interesado", "Duplicado",
        }
        if replacement_status not in valid_statuses:
            raise ValueError("replacement_status no permitido")
        candidates = [original.get("property_id")]
        try:
            candidates.append(ObjectId(original.get("property_id")))
        except Exception:
            pass
        prop = None
        property_storage_id = None
        for candidate in candidates:
            prop = Config.get_captacion_collection(db).find_one({"_id": candidate})
            if prop:
                property_storage_id = candidate
                break
        if not prop:
            raise LookupError("Propiedad asociada al evento no encontrada")
        gestion = prop.get("gestion") or {}
        current_status = gestion.get("estado_captacion") or gestion.get("estado") or "NUEVO"
        if normalize_manual_status(current_status) != normalize_manual_status(original.get("status_snapshot")):
            raise ValueError("El estado cambió después del evento; indique un nuevo estado mediante el flujo normal")
    occurred_at = now or datetime.now(timezone.utc)
    reversal = {
        "event_id": str(uuid.uuid4()),
        "event_type": "management_reversed",
        "credited": False,
        "original_event_id": original["event_id"],
        "property_id": original.get("property_id"),
        "actor_user_id": clean_id(actor_user.get("_id")),
        "actor_name_snapshot": actor_user.get("nombre") or "",
        "reason": reason,
        "previous_value": {"credited": True, "result": original.get("result")},
        "resulting_effect": {"credited": False, "replacement_status": replacement_status or None},
        "occurred_at": occurred_at.astimezone(timezone.utc),
        "source_system": "captacion_admin",
        "migration_version": LEDGER_VERSION,
        "legacy_inferred": False,
    }
    db[LEDGER_COLLECTION].insert_one(reversal)
    original_result = str(original.get("result") or original.get("commercial_result") or "")
    if original_result in {"broker_identified", "captured"}:
        revoke_human_feedback(db, original_event_id=original["event_id"], revocation_event=reversal)
    if replacement_status:
        Config.get_captacion_collection(db).update_one(
            {"_id": property_storage_id},
            {"$set": {
                "gestion.estado": replacement_status,
                "gestion.estado_captacion": replacement_status,
                "gestion.fecha_ultima_gestion": occurred_at,
                "captacion_management_date": occurred_at,
            }, "$push": {"gestion.status_history": {
                "timestamp": occurred_at,
                "user": actor_user.get("nombre") or "Administrador",
                "from_state": original.get("status_snapshot"),
                "to_state": replacement_status,
                "reason": "reversa de evento de gestión",
            }}},
        )
    recalculate_daily_metric(db, original["actor_user_id"], original["local_date"], now=occurred_at)
    bump_captacion_kpi_revision(db)
    return reversal


def audit_management_patterns(db, event: dict) -> list[dict]:
    """Genera alertas para supervisión; nunca bloquea la gestión."""
    actor_user_id = event["actor_user_id"]
    occurred_at = event["occurred_at"]
    local_date = event["local_date"]
    findings = []
    recent_count = db[LEDGER_COLLECTION].count_documents(
        {"actor_user_id": actor_user_id, "credited": True, "occurred_at": {"$gte": occurred_at - timedelta(minutes=5), "$lte": occurred_at}}
    )
    if recent_count >= 5:
        findings.append(("high_velocity", f"{recent_count} propiedades en 5 minutos"))
    repeated_count = db[LEDGER_COLLECTION].count_documents(
        {"actor_user_id": actor_user_id, "credited": True, "local_date": local_date, "result": event.get("result")}
    )
    if repeated_count >= 8:
        findings.append(("repetitive_result", f"{repeated_count} resultados {event.get('result')}"))
    for anomaly_type, detail in findings:
        signature = f"{actor_user_id}:{local_date}:{anomaly_type}:{event.get('event_id')}"
        db[ANOMALY_COLLECTION].update_one(
            {"signature": signature},
            {"$setOnInsert": {
                "signature": signature,
                "type": anomaly_type,
                "detail": detail,
                "actor_user_id": actor_user_id,
                "local_date": local_date,
                "event_id": event.get("event_id"),
                "status": "pending_review",
                "created_at": datetime.now(timezone.utc),
            }},
            upsert=True,
        )
    return [{"type": kind, "detail": detail} for kind, detail in findings]
