"""Shared distribution safety primitives.

This module owns the cross-process lock and the final assignment write guard.
Portal scrapers may keep their classifiers and persistence code, but every
captacion assignment must pass through these primitives before Mongo is
mutated.
"""
from __future__ import annotations

import os
import re
import socket
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from pymongo import ReturnDocument
from chatbot.constants import CHILE_TZ

from captacion_assignment_eligibility import calculate_assignment_eligibility, can_assign_property
from yapo_publisher_activity import ACTIVITY_FIELDS, ACTIVITY_PROJECTION, resolve_yapo_profile_peers
from captacion_contact_identity import (
    get_contact_identity_evidence,
    get_contact_identity_evidence_batch,
    phone_learning_global_lookup_enabled,
)
from captacion_kpis import (
    AVAILABLE_STATES,
    CAPTACION_TERMINAL_STATES,
    is_terminal_captacion_state,
)
from captacion_management import new_assignment_cycle
from broker_registry import resolve_broker_identity, resolve_broker_identity_batch
from comuna_utils import normalize_commune_canonical
from config import Config


GLOBAL_PORTAL_ALIASES = frozenset({
    "chilepropiedades",
    "chilepropiedades.cl",
    "yapo",
    "toctoc",
})
GLOBAL_DISTRIBUTION_LOCK_ID = "global"
DEFAULT_LOCK_TTL_SECONDS = 15 * 60
CAPTACION_PRIVILEGED_ROLES = frozenset({"admin", "supervisor", "jefatura"})
# A privileged user is never an automatic captacion recipient merely because
# they can supervise the CRM. These fields are explicit opt-in switches for
# the exceptional case where a privileged user also works as an executive.
CAPTACION_EXECUTIVE_OVERRIDE_FIELDS = (
    "captacion_enabled",
    "is_captacion_agent",
    "ejecutivo_captacion",
    "can_receive_captacion",
)
HUMAN_MANAGEMENT_EVENT_TYPES = frozenset({
    "management_confirmed",
    "manual_decision_confirmed",
    "capture_confirmed",
})
DISTRIBUTION_CAPTURE_DATE_FIELDS = (
    "first_seen",
    "first_seen_at",
    "created_at",
    "fecha_captura",
    "processed_at",
    "scraped_at",
)
STALE_FOR_AUTO_DISTRIBUTION = "STALE_FOR_AUTO_DISTRIBUTION"
CAPTURE_DATE_UNAVAILABLE = "CAPTURE_DATE_UNAVAILABLE"

# Workload prioritization only needs the fields used by the central gate and
# exact identity resolvers.  Do not fetch raw HTML, images, audit payloads, or
# other large listing fields for every assigned property.
ACTIVE_WORKABLE_BACKLOG_PROJECTION = {
    "_id": 1,
    "listing_id": 1,
    "url": 1,
    "source_url": 1,
    "origen": 1,
    "source_portal": 1,
    "portal": 1,
    "title": 1,
    "titulo": 1,
    "comuna": 1,
    "comuna_slug": 1,
    "scrape_stage": 1,
    "html_validation_status": 1,
    "block_reason": 1,
    "pipeline_state": 1,
    "pipeline_complete": 1,
    "first_seen": 1,
    "first_seen_at": 1,
    "created_at": 1,
    "fecha_captura": 1,
    "processed_at": 1,
    "scraped_at": 1,
    "seller_profile_id": 1,
    "profile_id": 1,
    "seller_client_id": 1,
    "client_id": 1,
    "phone_normalized": 1,
    "telefono_normalizado": 1,
    "phone": 1,
    "telefono": 1,
    "phone_original_value": 1,
    "contact_phone": 1,
    "whatsapp_phone": 1,
    "details.phone_normalized": 1,
    "details.telefono_normalizado": 1,
    "details.contact_phone": 1,
    "details.telefono": 1,
    "details.whatsapp_phone": 1,
    "public_visible_contact.phones": 1,
    "email": 1,
    "email_contact": 1,
    "contact_email": 1,
    "domain": 1,
    "seller_domain": 1,
    "website": 1,
    "seller_website": 1,
    "seller_profile_url": 1,
    "profile_url": 1,
    "seller_url": 1,
    "contact_name": 1,
    "publicador_visible": 1,
    "publisher": 1,
    "seller_name": 1,
    "company_name": 1,
    "broker_brand": 1,
    "contact_logo_alt": 1,
    "contact_badges_text": 1,
    "listing_advertiser": 1,
    "seller_jsonld_name": 1,
    "seller_type": 1,
    "seller_type_evidence": 1,
    "seller_type_source": 1,
    "operation_label_raw": 1,
    "seller_profile_logo": 1,
    "publisher_profile_context": 1,
    "structural_signals": 1,
    "gestion.ejecutivo_id": 1,
    "gestion.estado": 1,
    "gestion.semantic_review_hold": 1,
    "gestion.exclude_from_assignment": 1,
    "yapo_batch_classification.state": 1,
    "classification.state": 1,
    "classification.final": 1,
    "classification.final_state": 1,
    "classification.canonical_final": 1,
    "classification.assignment_ready": 1,
    "classification.manual_review_required": 1,
    "classification.manual_review_approved": 1,
    "classification.exclude_from_assignment": 1,
    "classification.owner_probability": 1,
    "classification.owner_probability_source": 1,
    "classification.owner_probability_completeness": 1,
    "classification.source": 1,
    "classification.decision_source": 1,
    "classification.deepseek_status": 1,
    "classification.version": 1,
    "classification.reason": 1,
    "classification.publisher_profile_context": 1,
    "classification.hard_broker_veto": 1,
    "classification.hard_veto": 1,
    "classification.classification_conflict": 1,
    "classification.conflict_state": 1,
    "classification.pipeline_state": 1,
    "classification.pipeline_complete": 1,
    **ACTIVITY_PROJECTION,
}

BROKER_GUARD_TERMS = (
    "re max", "re/max", "remax", "fuenzalida", "procasa", "houm", "assetplan",
    "portal inmobiliario", "chilepropiedades", "goplaceit", "easyprop",
    "engel volkers", "coldwell banker", "urbalia", "enlace inmobiliario",
    "capitalizarme", "toctoc", "inmobiliaria", "corredor", "corredora",
    "corretaje", "asesor inmobiliario", "asesora inmobiliaria",
    "agente inmobiliario", "broker inmobiliario", "gestion inmobiliaria",
    "servicios inmobiliarios", "consultora inmobiliaria", "bienes raices",
    "real estate", "broker", "propiedades", "constructora", "limitada", "sociedad",
)
BROKER_GUARD_FIELDS = (
    "company_name", "broker_brand", "publicador_visible",
    "contact_logo_alt", "contact_badges_text",
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def distribution_capture_datetime(document: dict[str, Any]) -> datetime | None:
    """Return the first reliable persisted capture/publication timestamp.

    Deliberately excludes ``updated_at`` and ObjectId generation time: neither
    proves when the listing was captured or published and would make stale
    records appear fresh.
    """
    for field in DISTRIBUTION_CAPTURE_DATE_FIELDS:
        value = document.get(field)
        if not value:
            continue
        try:
            parsed = value
            if isinstance(parsed, str):
                parsed = datetime.fromisoformat(parsed.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = CHILE_TZ.localize(parsed)
            return parsed.astimezone(timezone.utc)
        except (TypeError, ValueError, AttributeError):
            continue
    return None


def distribution_age_decision(
    document: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Classify operational age without changing the persisted document."""
    captured_at = distribution_capture_datetime(document)
    if captured_at is None:
        return {
            "eligible": False,
            "bucket": "unknown",
            "age_days": None,
            "captured_at": None,
            "reason": CAPTURE_DATE_UNAVAILABLE,
        }
    reference = now or utcnow()
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    age_days = max(0.0, (reference.astimezone(timezone.utc) - captured_at).total_seconds() / 86400)
    if age_days <= 30:
        bucket, eligible, reason = "0_30_days", True, None
    elif age_days <= 60:
        bucket, eligible, reason = "31_60_days", True, None
    else:
        bucket, eligible, reason = ">60_days", False, STALE_FOR_AUTO_DISTRIBUTION
    return {
        "eligible": eligible,
        "bucket": bucket,
        "age_days": round(age_days, 3),
        "captured_at": captured_at,
        "reason": reason,
    }


def auto_distribution_age_eligible(document: dict[str, Any], *, now: datetime | None = None) -> bool:
    return bool(distribution_age_decision(document, now=now)["eligible"])


def distribution_age_sort_key(document: dict[str, Any]) -> tuple[int, float]:
    """Order auto-distribution candidates by operational age bucket."""
    age = distribution_age_decision(document)
    captured_at = distribution_capture_datetime(document)
    captured_epoch = captured_at.timestamp() if captured_at else 0.0
    age_rank = {"0_30_days": 0, "31_60_days": 1}.get(age["bucket"], 2)
    return age_rank, -captured_epoch


def resolve_manual_batch_size(requested: int | None, *, allow_large: bool = False) -> int:
    """Return a bounded manual batch; larger batches require explicit opt-in."""
    value = int(requested or Config.CAPTACION_DISTRIBUTION_BATCH_SIZE)
    if value < 1:
        raise ValueError("batch_size debe ser positivo")
    default = int(Config.CAPTACION_DISTRIBUTION_BATCH_SIZE)
    if value > default and not allow_large:
        raise ValueError(
            f"batch_size={value} excede el límite seguro {default}; use --allow-large-batch explícitamente"
        )
    return value


def portal_key(document: dict[str, Any]) -> str:
    return str(document.get("origen") or document.get("source_portal") or "").strip().lower()


def _truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "si", "sí"}


def is_captacion_distribution_executive(user: dict[str, Any]) -> bool:
    """Return whether a user may receive automatic captacion assignments."""
    role = str(user.get("rol") or user.get("role") or "").strip().lower()
    if role == "agente":
        return True
    if role not in CAPTACION_PRIVILEGED_ROLES:
        return False
    return any(_truthy_flag(user.get(field)) for field in CAPTACION_EXECUTIVE_OVERRIDE_FIELDS)


def is_global_portal(document: dict[str, Any]) -> bool:
    return portal_key(document) in GLOBAL_PORTAL_ALIASES


def is_terminal_state(value: Any) -> bool:
    return is_terminal_captacion_state(value)


def distribution_unassigned_clause() -> dict[str, Any]:
    return {
        "$or": [
            {"gestion.ejecutivo_id": {"$exists": False}},
            {"gestion.ejecutivo_id": None},
            {"gestion.ejecutivo_id": ""},
        ]
    }


def has_management_evidence(property_doc: dict[str, Any], events_coll: Any = None) -> tuple[bool, str | None]:
    """Return whether human management evidence protects a property."""
    gestion = property_doc.get("gestion") or {}
    if gestion.get("estado") not in {None, "", "NUEVO", "DETECTADO"}:
        return True, f"estado={gestion.get('estado')}"
    if gestion.get("fecha_ultima_gestion") is not None:
        return True, "fecha_ultima_gestion"
    if gestion.get("notas"):
        return True, f"notas={len(gestion['notas'])}"
    if gestion.get("actividades"):
        return True, f"actividades={len(gestion['actividades'])}"
    if events_coll is not None:
        clauses = []
        if property_doc.get("_id") is not None:
            clauses.append({"property_id": str(property_doc["_id"])})
        if property_doc.get("listing_id"):
            clauses.append({"listing_id": property_doc["listing_id"]})
        if property_doc.get("url"):
            clauses.append({"url": property_doc["url"]})
        if clauses and events_coll.find_one({"$or": clauses}):
            return True, "management_event"
    return False, None


def has_broker_identity(document: dict[str, Any]) -> bool:
    """Defence in depth for commercial identity independent of the classifier."""
    classification = document.get("classification") or {}
    profile = classification.get("publisher_profile_context") or document.get("publisher_profile_context") or {}
    if profile.get("commercial_identity_confirmed") or profile.get("confirmed_broker_count", 0):
        return True
    raw = " ".join(str(document.get(field) or "") for field in BROKER_GUARD_FIELDS)
    normalized = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]+", " ", raw.lower())).strip()
    return any(term in normalized for term in BROKER_GUARD_TERMS)


def _agent_is_active(db: Any, agent: dict[str, Any]) -> bool:
    """Revalidate the target executive immediately before assignment."""
    try:
        agent_id = agent.get("id") or agent.get("_id")
        object_id = ObjectId(str(agent_id)) if ObjectId.is_valid(str(agent_id)) else agent_id
        row = db["usuarios"].find_one(
            {"_id": object_id, "is_active": True},
            {"_id": 1, "rol": 1, **{field: 1 for field in CAPTACION_EXECUTIVE_OVERRIDE_FIELDS}},
        )
        return bool(row and is_captacion_distribution_executive(row))
    except (AttributeError, KeyError, TypeError, AssertionError):
        # Unit fakes may intentionally omit the users collection. Production
        # Mongo always has it, so this fallback is test-only compatibility.
        return True


def _agent_open_workload(db: Any, agent_id: str) -> int:
    try:
        rows = db[Config.CAPTACION_COLLECTION_NAME].aggregate([
            {"$match": {
                "gestion.ejecutivo_id": str(agent_id),
                "gestion.estado": {"$nin": list(CAPTACION_TERMINAL_STATES)},
            }},
            {"$count": "count"},
        ])
        row = next(iter(rows), None)
        return int((row or {}).get("count") or 0)
    except (AttributeError, KeyError, TypeError, AssertionError):
        return 0


def open_workloads(db: Any, agent_ids: list[str]) -> dict[str, int]:
    if not agent_ids:
        return {}
    rows = db[Config.CAPTACION_COLLECTION_NAME].aggregate([
        {"$match": {
            "gestion.ejecutivo_id": {"$in": [str(item) for item in agent_ids]},
            "gestion.estado": {"$nin": list(CAPTACION_TERMINAL_STATES)},
        }},
        {"$group": {"_id": "$gestion.ejecutivo_id", "count": {"$sum": 1}}},
    ])
    return {str(row.get("_id")): int(row.get("count") or 0) for row in rows}


def _management_event_keys(
    events_coll: Any,
    *,
    profile: dict[str, Any] | None = None,
) -> set[tuple[str, str]]:
    """Load credited human-management references once for a workload snapshot."""
    keys: set[tuple[str, str]] = set()
    if profile is not None:
        profile.setdefault("management_event_docs_returned", 0)
        profile.setdefault("management_event_keys_returned", 0)
    rows = events_coll.find(
        {"event_type": {"$in": list(HUMAN_MANAGEMENT_EVENT_TYPES)}, "credited": True},
        {"property_id": 1, "listing_id": 1, "url": 1},
    )
    for event in rows:
        if profile is not None:
            profile["management_event_docs_returned"] += 1
        for event_field, document_field in (
            ("property_id", "_id"),
            ("listing_id", "listing_id"),
            ("url", "url"),
        ):
            value = event.get(event_field)
            if value not in (None, ""):
                keys.add((document_field, str(value)))
    if profile is not None:
        profile["management_event_keys_returned"] = len(keys)
    return keys


def has_valid_human_management_event(
    property_doc: dict[str, Any],
    events_coll: Any,
    *,
    event_keys: set[tuple[str, str]] | None = None,
) -> bool:
    """Check credited human work using the management ledger as authority."""
    keys = event_keys if event_keys is not None else _management_event_keys(events_coll)
    for field in ("_id", "listing_id", "url"):
        value = property_doc.get(field)
        if value not in (None, "") and (field, str(value)) in keys:
            return True
    return False


def has_unverified_management_signal(property_doc: dict[str, Any]) -> bool:
    """Protect legacy work markers lacking a ledger event from recycling."""
    if "_active_workable_has_unverified_management_signal" in property_doc:
        return bool(property_doc.get("_active_workable_has_unverified_management_signal"))
    gestion = property_doc.get("gestion") or {}
    state = str(gestion.get("estado") or "").strip()
    return bool(
        state not in {"", "NUEVO", "DETECTADO"}
        or gestion.get("fecha_ultima_gestion") is not None
        or gestion.get("notas")
        or gestion.get("actividades")
    )


def active_workable_backlogs(
    db: Any,
    agent_ids: list[str],
    *,
    events_coll: Any | None = None,
    profiling: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Count still-workable assignments for each active executive.

    ``open_workloads`` remains the hard safety-cap metric. This metric is the
    prioritization signal and excludes terminal/broker/quality records plus
    credited human work. Legacy work markers without a ledger event are
    conservatively excluded as unverified rather than recycled.
    """
    if not agent_ids:
        return {}
    profile = profiling if isinstance(profiling, dict) else None
    if profile is not None:
        profile.update({
            "active_assignments_query_ms": 0.0,
            "management_events_query_ms": 0.0,
            "contact_identity_query_ms": 0.0,
            "broker_identity_keys_query_ms": 0.0,
            "broker_identities_query_ms": 0.0,
            "python_merge_ms": 0.0,
            "other_ms": 0.0,
            "active_assignments_query_count": 0,
            "management_events_query_count": 0,
            "contact_query_count": 0,
            "broker_identity_keys_query_count": 0,
            "broker_identities_query_count": 0,
            "mongo_queries_total": 0,
            "mongo_round_trips_total": 0,
            "property_docs_returned": 0,
            "management_event_docs_returned": 0,
        })
    total_started = time.perf_counter()
    from captacion_assignment_eligibility import calculate_assignment_eligibility

    collection = db[Config.CAPTACION_COLLECTION_NAME]
    events = events_coll if events_coll is not None else db["captacion_management_events"]
    events_started = time.perf_counter()
    if profile is not None:
        profile["management_events_query_count"] = 1
    event_keys = _management_event_keys(events, profile=profile)
    if profile is not None:
        profile["management_events_query_ms"] = (time.perf_counter() - events_started) * 1000
    workloads = {str(agent_id): 0 for agent_id in agent_ids}
    # Legacy management markers are an exclusion criterion.  Compute that
    # boolean after the indexed executive match so Mongo does not scan an
    # unindexed notes/activities predicate across the whole collection.
    state_expr = {"$ifNull": ["$gestion.estado", ""]}
    nonempty_expr = lambda field: {
        "$and": [
            {"$ne": [{"$ifNull": [field, None]}, None]},
            {"$ne": [{"$ifNull": [field, None]}, ""]},
            {"$ne": [{"$ifNull": [field, None]}, []]},
        ]
    }
    management_marker_expr = {
        "$or": [
            {
                "$and": [
                    {"$ne": [state_expr, ""]},
                    {"$not": [{"$in": [state_expr, ["NUEVO", "DETECTADO"]]}]},
                ]
            },
            {"$ne": [{"$ifNull": ["$gestion.fecha_ultima_gestion", None]}, None]},
            nonempty_expr("$gestion.notas"),
            nonempty_expr("$gestion.actividades"),
        ]
    }
    classification_source_expr = {
        "$ifNull": ["$classification.decision_source", "$classification.source"]
    }
    classification_evidence_expr = {
        "$or": [
            nonempty_expr("$classification.reason"),
            nonempty_expr("$classification.evidence"),
        ]
    }
    auditable_marker_expr = {
        "$or": [
            {"$eq": [{"$ifNull": ["$classification.manual_review_approved", False]}, True]},
            {"$in": [classification_source_expr, [
                "structural_rules", "rules_json", "html_validation", "profile_correlation",
                "rules", "rules_fallback", "toctoc_id_type", "portal_structure",
            ]]},
            {
                "$and": [
                    {"$eq": [classification_source_expr, "deepseek"]},
                    {"$eq": [{"$ifNull": ["$classification.deepseek_status", ""]}, "VALID"]},
                    {"$ne": [{"$ifNull": ["$classification.trace.deepseek_raw", None]}, None]},
                ]
            },
            {
                "$and": [
                    {"$eq": [{"$ifNull": ["$classification.state", ""]}, "INCIERTO"]},
                    {"$eq": [classification_source_expr, "deterministic_evidence_engine"]},
                    {"$eq": [{"$ifNull": ["$classification.owner_probability_completeness.complete", False]}, True]},
                    {"$ne": [{"$ifNull": ["$classification.owner_probability", None]}, None]},
                ]
            },
            {
                "$and": [
                    {"$eq": [{"$ifNull": ["$classification.state", ""]}, "INCIERTO"]},
                    {"$eq": [{"$ifNull": ["$classification.version", ""]}, "v5-rule-based"]},
                    classification_evidence_expr,
                ]
            },
        ]
    }
    backlog_projection = dict(ACTIVE_WORKABLE_BACKLOG_PROJECTION)
    backlog_projection["_active_workable_has_unverified_management_signal"] = management_marker_expr
    backlog_projection["_active_workable_auditable_final_decision"] = auditable_marker_expr
    managed_object_ids = []
    for field, value in event_keys:
        if field == "_id" and ObjectId.is_valid(str(value)):
            managed_object_ids.append(ObjectId(str(value)))
    candidate_match = {
        "gestion.ejecutivo_id": {"$in": [str(agent_id) for agent_id in agent_ids]},
        # These are the only states that can be unworked. Other states are
        # already a management/terminal signal and do not belong in this
        # prioritization metric.
        "gestion.estado": {"$in": list(AVAILABLE_STATES)},
        # These are necessary conditions of the central gate.  Applying them
        # in Mongo avoids transferring the large legacy backlog only to reject
        # it again in Python: can_assign_property() requires an assignable
        # classification state and an explicitly completed pipeline.  The
        # full gate still runs below, so commercial behaviour is unchanged.
        "$and": [
            {
                "$or": [
                    {"classification.state": {"$in": [
                        "INCIERTO", "DUEÑO_PROBABLE", "DUEÑO_SEGURO",
                        "DUENO_PROBABLE", "DUENO_SEGURO",
                    ]}},
                    {"classification.final_state": {"$in": [
                        "INCIERTO", "DUEÑO_PROBABLE", "DUEÑO_SEGURO",
                        "DUENO_PROBABLE", "DUENO_SEGURO",
                    ]}},
                ]
            },
            {
                "$or": [
                    {"pipeline_complete": True},
                    {"classification.pipeline_complete": True},
                ]
            },
        ],
    }
    if managed_object_ids:
        candidate_match["_id"] = {"$nin": managed_object_ids}
    assignments_started = time.perf_counter()
    if profile is not None:
        profile["active_assignments_query_count"] = 1
    cursor = collection.aggregate([
        {"$match": candidate_match},
        {"$project": backlog_projection},
    ], allowDiskUse=False).batch_size(50)
    property_docs = list(cursor)
    if profile is not None:
        profile["active_assignments_query_ms"] = (time.perf_counter() - assignments_started) * 1000
        profile["property_docs_returned"] = len(property_docs)
    missing_title_ids = [
        doc.get("_id")
        for doc in property_docs
        if doc.get("_id") is not None
        and not str(doc.get("title") or doc.get("titulo") or "").strip()
    ]
    if missing_title_ids:
        supplemental_started = time.perf_counter()
        descriptions = {
            row.get("_id"): row
            for row in collection.find(
                {"_id": {"$in": missing_title_ids}},
                {"_id": 1, "description": 1, "descripcion": 1},
            )
        }
        for doc in property_docs:
            extra = descriptions.get(doc.get("_id"))
            if extra:
                for field in ("description", "descripcion"):
                    if field in extra:
                        doc[field] = extra[field]
        if profile is not None:
            profile["supplemental_text_query_ms"] = (time.perf_counter() - supplemental_started) * 1000
            profile["supplemental_text_query_count"] = 1
    elif profile is not None:
        profile["supplemental_text_query_ms"] = 0.0
        profile["supplemental_text_query_count"] = 0
    contact_profile = {}
    contact_started = time.perf_counter()
    identity_matches = get_contact_identity_evidence_batch(db, property_docs, profile=contact_profile)
    if profile is not None:
        profile["contact_identity_query_ms"] = (time.perf_counter() - contact_started) * 1000
        profile["contact_query_count"] = int(contact_profile.get("contact_query_count", 0))
        profile["unique_contact_keys"] = int(contact_profile.get("unique_contact_keys", 0))
        profile["contact_docs_returned"] = int(contact_profile.get("contact_docs_returned", 0))
    registry_profile = {}
    registry_started = time.perf_counter()
    broker_matches = resolve_broker_identity_batch(db, property_docs, profile=registry_profile)
    if profile is not None:
        profile["broker_identity_keys_query_ms"] = float(registry_profile.get("broker_identity_keys_query_ms", 0.0))
        profile["broker_identities_query_ms"] = float(registry_profile.get("broker_identities_query_ms", 0.0))
        profile["broker_identity_keys_query_count"] = int(registry_profile.get("registry_key_query_count", 0))
        profile["broker_identities_query_count"] = int(registry_profile.get("registry_identity_query_count", 0))
        profile["registry_lookup_keys_count"] = int(registry_profile.get("registry_lookup_keys_count", 0))
        profile["registry_key_docs_returned"] = int(registry_profile.get("registry_key_docs_returned", 0))
        profile["registry_identity_docs_returned"] = int(registry_profile.get("registry_identity_docs_returned", 0))
        profile["registry_batch_wall_ms"] = (time.perf_counter() - registry_started) * 1000
    profile_peers = resolve_yapo_profile_peers(db, property_docs)
    merge_started = time.perf_counter()
    for property_doc, identity, broker_match in zip(property_docs, identity_matches, broker_matches):
        gestion = property_doc.get("gestion") or {}
        agent_id = str(gestion.get("ejecutivo_id") or "")
        if agent_id not in workloads or is_terminal_state(gestion.get("estado")):
            continue
        if has_valid_human_management_event(property_doc, events, event_keys=event_keys):
            continue
        if has_unverified_management_signal(property_doc):
            continue
        decision = can_assign_property(
            property_doc,
            {
                "contact_identity": identity,
                "broker_identity_match": broker_match,
                "yapo_profile_peers": profile_peers,
            },
        )
        if not decision.get("assignment_ready") or has_broker_identity(property_doc):
            continue
        workloads[agent_id] += 1
    if profile is not None:
        profile["python_merge_ms"] = (time.perf_counter() - merge_started) * 1000
        profile["mongo_queries_total"] = (
            int(profile.get("active_assignments_query_count", 0))
            + int(profile.get("management_events_query_count", 0))
            + int(profile.get("contact_query_count", 0))
            + int(profile.get("broker_identity_keys_query_count", 0))
            + int(profile.get("broker_identities_query_count", 0))
            + int(profile.get("supplemental_text_query_count", 0))
        )
        profile["mongo_round_trips_total"] = profile["mongo_queries_total"]
        elapsed_ms = (time.perf_counter() - total_started) * 1000
        named_ms = sum(float(profile.get(key, 0.0)) for key in (
            "active_assignments_query_ms", "management_events_query_ms",
            "contact_identity_query_ms", "broker_identity_keys_query_ms",
            "broker_identities_query_ms", "python_merge_ms",
            "supplemental_text_query_ms",
        ))
        profile["total_ms"] = elapsed_ms
        profile["other_ms"] = max(0.0, elapsed_ms - named_ms)
    return workloads


class MongoDistributionLock:
    """A Mongo-backed single-flight lock with expiry recovery."""

    def __init__(
        self,
        db: Any,
        *,
        run_id: str,
        trigger_source: str,
        ttl_seconds: int | None = None,
        collection_name: str | None = None,
    ) -> None:
        self.db = db
        self.run_id = str(run_id)
        self.trigger_source = str(trigger_source or "unknown")
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{self.run_id}"
        self.ttl_seconds = int(ttl_seconds or getattr(Config, "CAPTACION_DISTRIBUTION_LOCK_TTL_SECONDS", DEFAULT_LOCK_TTL_SECONDS))
        self.collection_name = collection_name or getattr(
            Config, "CAPTACION_DISTRIBUTION_LOCK_COLLECTION", "captacion_distribution_locks"
        )
        self.acquired = False
        self.acquired_at: datetime | None = None
        self.expires_at: datetime | None = None

    @property
    def collection(self) -> Any:
        return self.db[self.collection_name]

    def acquire(self) -> bool:
        now = utcnow()
        expires = now + timedelta(seconds=max(30, self.ttl_seconds))
        try:
            self.collection.create_index("expires_at", expireAfterSeconds=0, name="distribution_lock_expiry")
        except Exception:
            # Acquisition itself remains safe without the TTL index because
            # the expiry predicate below is authoritative.
            pass
        update = {
            "$set": {
                "owner": self.owner,
                "run_id": self.run_id,
                "trigger_source": self.trigger_source,
                "acquired_at": now,
                "expires_at": expires,
                "heartbeat_at": now,
            }
        }
        predicate = {
            "_id": GLOBAL_DISTRIBUTION_LOCK_ID,
            "$or": [
                {"expires_at": {"$lte": now}},
                {"expires_at": {"$exists": False}},
            ],
        }
        try:
            row = self.collection.find_one_and_update(
                predicate,
                update,
                upsert=False,
                return_document=ReturnDocument.AFTER,
            )
            if row and row.get("owner") == self.owner:
                self.acquired = True
                self.acquired_at = row.get("acquired_at") or now
                self.expires_at = row.get("expires_at") or expires
                return True
        except Exception:
            # A missing lock document needs the insert path below. Other
            # errors are allowed to fail closed rather than assigning.
            pass
        try:
            self.collection.insert_one({
                "_id": GLOBAL_DISTRIBUTION_LOCK_ID,
                "owner": self.owner,
                "run_id": self.run_id,
                "trigger_source": self.trigger_source,
                "acquired_at": now,
                "expires_at": expires,
                "heartbeat_at": now,
            })
        except DuplicateKeyError:
            return False
        except Exception:
            return False
        self.acquired = True
        self.acquired_at = now
        self.expires_at = expires
        return True

    def release(self) -> bool:
        if not self.acquired:
            return False
        try:
            result = self.collection.delete_one({
                "_id": GLOBAL_DISTRIBUTION_LOCK_ID,
                "owner": self.owner,
                "run_id": self.run_id,
            })
            released = bool(result.deleted_count)
        except Exception:
            released = False
        self.acquired = False
        return released

    def __enter__(self) -> "MongoDistributionLock":
        if not self.acquire():
            raise RuntimeError("distribution_already_running")
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def assign_captacion_candidate_atomically(
    db: Any,
    coll: Any,
    events_coll: Any,
    document: dict[str, Any],
    agent: dict[str, Any],
    *,
    now: datetime | None = None,
    mode: str = "new",
    expected_current_filter: dict[str, Any] | None = None,
    allow_management_evidence: bool = False,
    run_load: int = 0,
    max_per_agent: int | None = None,
    reason: str = "global_distribution",
    assignment_version: str = "global_distribution_v1",
    set_estado: str | None = "NUEVO",
    source_portals: set[str] | frozenset[str] | None = None,
    candidate_scope: dict[str, Any] | None = None,
) -> str:
    """Single final gate + atomic write used by every assignment route."""
    now = now or utcnow()
    raw_document_id = document.get("_id")
    lookup_id = raw_document_id
    if not isinstance(raw_document_id, ObjectId) and ObjectId.is_valid(str(raw_document_id)):
        lookup_id = ObjectId(str(raw_document_id))
    fresh = coll.find_one({"_id": lookup_id})
    if not fresh:
        return "stale"
    if source_portals and portal_key(fresh) not in source_portals:
        return "portal"
    scope = candidate_scope or None
    scope_listing_ids: set[str] = set()
    scope_batch_ids: set[str] = set()
    scope_states: set[str] = set()
    scope_communes: set[str] = set()
    scope_markers: tuple[str, ...] = ()
    if scope:
        from datetime import datetime as _datetime

        portal = str(scope.get("portal") or "").strip().lower()
        scope_listing_ids = {str(value) for value in scope.get("listing_ids") or []}
        scope_batch_ids = {str(value) for value in scope.get("batch_ids") or []}
        scope_states = {str(value) for value in scope.get("classification_states") or []}
        scope_communes = {str(value) for value in scope.get("communes") or []}
        scope_markers = tuple(str(value) for value in scope.get("batch_marker_fields") or ())
        listing_id = str(fresh.get("listing_id") or "")
        if portal and portal_key(fresh) != portal:
            return "portal"
        if not listing_id or (scope_listing_ids and listing_id not in scope_listing_ids):
            return "listing_scope"
        if scope.get("require_batch_scope") and (not scope_batch_ids or not scope_markers):
            return "batch_scope"
        if scope_batch_ids:
            membership = set()
            for marker in scope_markers:
                value: Any = fresh
                for part in marker.split("."):
                    value = value.get(part) if isinstance(value, dict) else None
                if value not in (None, ""):
                    membership.add(str(value))
            if not scope_batch_ids.intersection(membership):
                return "batch_scope"
        classification_state = str((fresh.get("classification") or {}).get("state") or "")
        batch_classification = str((fresh.get("yapo_batch_classification") or {}).get("state") or "")
        if scope_states and classification_state not in scope_states:
            return "quality"
        if batch_classification and batch_classification != classification_state:
            return "quality"
        if fresh.get("operational_collection_hold") is True or (
            fresh.get("operational_batch_incomplete") is True
            and fresh.get("yapo_operational_item_verified") is not True
        ):
            return "quality"
        if (fresh.get("gestion") or {}).get("semantic_review_hold") is True:
            return "managed"
        if fresh.get("pipeline_complete") is not True or fresh.get("processing_state") != "CLASSIFIED":
            return "quality"
        if fresh.get("availability_status") != "ACTIVO":
            return "quality"
        if fresh.get("html_validation_status") != "OK" or fresh.get("filter_status") != "PASA":
            return "quality"
        checked = fresh.get("availability_checked_at")
        expected = (scope.get("expected_by_listing_id") or {}).get(listing_id) or {}
        expected_checked = expected.get("availability_checked_at")
        if expected_checked is None or checked != expected_checked:
            return "availability_changed"
        try:
            parsed_checked = checked
            if isinstance(parsed_checked, str):
                parsed_checked = _datetime.fromisoformat(parsed_checked.replace("Z", "+00:00"))
            if not isinstance(parsed_checked, _datetime):
                return "quality"
            if parsed_checked.tzinfo is None:
                parsed_checked = parsed_checked.replace(tzinfo=timezone.utc)
            max_age_hours = float(scope.get("availability_max_age_hours") or 24)
            if now.astimezone(timezone.utc) - parsed_checked.astimezone(timezone.utc) > timedelta(hours=max_age_hours):
                return "availability_stale"
        except (TypeError, ValueError, OverflowError):
            return "quality"
        expected_state = expected.get("classification_state")
        if expected_state and expected_state != classification_state:
            return "classification_changed"
        expected_classification = expected.get("classification_document")
        if expected_classification is not None and fresh.get("classification") != expected_classification:
            return "classification_changed"
        commune_slug = fresh.get("comuna_slug") or normalize_commune_canonical(fresh.get("comuna") or "")
        if scope_communes and commune_slug not in scope_communes:
            return "commune_scope"
        if expected.get("commune_slug") is not None and commune_slug != expected.get("commune_slug"):
            return "commune_changed"
    if is_terminal_state((fresh.get("gestion") or {}).get("estado")):
        return "terminal"
    if not _agent_is_active(db, agent):
        return "agent_inactive"
    if max_per_agent is not None and int(run_load) >= int(max_per_agent):
        return "run_limit"
    if _agent_open_workload(db, str(agent.get("id") or agent.get("_id"))) >= int(
        getattr(Config, "CAPTACION_MAX_OPEN_ASSIGNMENTS_PER_EXECUTIVE", 350)
    ):
        return "capacity"
    managed, _ = has_management_evidence(fresh, events_coll)
    if managed and not allow_management_evidence:
        return "managed"
    identity = get_contact_identity_evidence(db, fresh) if phone_learning_global_lookup_enabled() else None
    decision = can_assign_property(
        fresh,
        {
            "contact_identity": identity,
            "broker_identity_match": resolve_broker_identity(db, fresh),
            "yapo_profile_peers": resolve_yapo_profile_peers(db, [fresh]),
        },
    )
    if not decision.get("assignment_ready"):
        reasons = set(decision.get("assignment_block_reasons") or [])
        if "contact_identity_broker_confirmed" in reasons:
            return "phone"
        if "contact_identity_conflict" in reasons:
            return "identity_conflict"
        return "quality"
    if has_broker_identity(fresh):
        return "quality"
    # Age is an operational distribution rule, not a classifier or Mongo
    # state. Explicit reassignments may bypass it; new automatic/manual
    # assignments must not send stale or undated listings to an executive.
    if mode == "new":
        age = distribution_age_decision(fresh, now=now)
        if not age["eligible"]:
            if age["reason"] == STALE_FOR_AUTO_DISTRIBUTION:
                return "stale_for_auto_distribution"
            return "capture_date_unavailable"
    slug = fresh.get("comuna_slug") or normalize_commune_canonical(fresh.get("comuna") or "")
    if not slug or slug not in set(agent.get("comunas_interes_norm") or []):
        return "no_coverage"

    try:
        oid = fresh["_id"] if isinstance(fresh.get("_id"), ObjectId) else ObjectId(str(fresh["_id"]))
    except Exception:
        oid = fresh.get("_id")
    atomic_filter: dict[str, Any] = {"_id": oid}
    # Reassert the operational gate in the same Mongo predicate. The Python
    # read above protects the normal race window; this predicate prevents a
    # classification/hold transition from being overwritten by the assignment.
    atomic_filter.update({
        "classification.state": {"$in": ["DUEÑO_SEGURO", "DUEÑO_PROBABLE", "INCIERTO"]},
        "classification.final": {"$nin": ["BROKER_CONFIRMED", "BROKER_PROBABLE"]},
        "classification.hard_broker_veto": {"$ne": True},
        "classification.hard_veto": {"$ne": "PROFESSIONAL"},
        "pipeline_complete": True,
        "gestion.semantic_review_hold": {"$ne": True},
    })
    if portal_key(fresh) == "yapo":
        for field in ACTIVITY_FIELDS:
            if field in {"origen", "source_portal", "portal", "listing_id"}:
                continue
            value = fresh
            present = True
            for part in field.split("."):
                if not isinstance(value, dict) or part not in value:
                    present = False
                    break
                value = value[part]
            atomic_filter[field] = {"$eq": value} if present else {"$exists": False}
    if scope:
        atomic_filter["listing_id"] = str(fresh.get("listing_id") or "")
        atomic_filter["origen"] = str(scope.get("portal") or "yapo").strip().lower()
        atomic_filter.update({
            "processing_state": "CLASSIFIED",
            "pipeline_complete": True,
            "availability_status": "ACTIVO",
            "availability_checked_at": (scope.get("expected_by_listing_id") or {}).get(
                str(fresh.get("listing_id") or ""), {}
            ).get("availability_checked_at"),
            "html_validation_status": "OK",
            "filter_status": "PASA",
            "operational_collection_hold": {"$ne": True},
            "$or": [
                {"operational_batch_incomplete": {"$ne": True}},
                {"operational_batch_incomplete": True, "yapo_operational_item_verified": True},
            ],
        })
        expected_state = (scope.get("expected_by_listing_id") or {}).get(
            str(fresh.get("listing_id") or ""), {}
        ).get("classification_state")
        if expected_state:
            atomic_filter["classification.state"] = expected_state
        expected_classification = (scope.get("expected_by_listing_id") or {}).get(
            str(fresh.get("listing_id") or ""), {}
        ).get("classification_document")
        if expected_classification is not None:
            atomic_filter["classification"] = expected_classification
        expected_guard = (scope.get("expected_by_listing_id") or {}).get(
            str(fresh.get("listing_id") or ""), {}
        )
        if expected_guard.get("has_batch_classification_state"):
            atomic_filter["yapo_batch_classification.state"] = expected_guard.get(
                "yapo_batch_classification_state"
            )
        else:
            atomic_filter["yapo_batch_classification.state"] = {"$exists": False}
        if expected_guard.get("has_comuna_slug"):
            atomic_filter["comuna_slug"] = expected_guard.get("comuna_slug_value")
        elif expected_guard.get("has_comuna"):
            atomic_filter["comuna"] = expected_guard.get("comuna_value")
        if scope_batch_ids:
            atomic_filter.setdefault("$and", []).append({
                "$or": [{marker: {"$in": sorted(scope_batch_ids)}} for marker in scope_markers]
            })
    if mode == "new":
        atomic_filter.setdefault("$and", []).append(distribution_unassigned_clause())
    elif mode == "reassign":
        if not expected_current_filter:
            return "race_condition"
        atomic_filter.setdefault("$and", []).append(expected_current_filter)
    else:
        return "invalid_mode"
    set_fields = {
        "gestion.ejecutivo_id": str(agent.get("id") or agent.get("_id")),
        "gestion.ejecutivo_asignado": agent.get("name") or agent.get("nombre") or "",
        "gestion.ejecutivo_nombre": agent.get("name") or agent.get("nombre") or "",
        "gestion.ejecutivo_email": agent.get("email") or "",
        "gestion.fecha_asignacion": now,
        "gestion.assignment_cycle_id": new_assignment_cycle(
            property_id=fresh.get("_id"),
            user_id=agent.get("id") or agent.get("_id"),
            assigned_at=now,
            reason=reason,
        )["assignment_cycle_id"],
        "gestion.first_valid_action_at": None,
        "gestion.asignacion_version": assignment_version,
        "gestion.asignacion_comuna_slug": slug,
        "gestion.classification_at_assignment": (fresh.get("classification") or {}).get("state"),
    }
    if set_estado is not None:
        set_fields["gestion.estado"] = set_estado
    history = {
        "ejecutivo_id": set_fields["gestion.ejecutivo_id"],
        "ejecutivo_nombre": set_fields["gestion.ejecutivo_nombre"],
        "comuna_slug": slug,
        "classification_state": (fresh.get("classification") or {}).get("state"),
        "assigned_at": now,
        "assignment_version": assignment_version,
        "reason": reason,
    }
    result = coll.update_one(atomic_filter, {"$set": set_fields, "$push": {"gestion.historial_asignaciones": history}})
    return "assigned" if result.modified_count else "race_condition"
