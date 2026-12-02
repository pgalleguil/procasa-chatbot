"""Internal ASK_VISIT alerts to the verified administrator, never the customer.

The intelligence worker appends new alert records in the same CAS as the
opportunity ledger. The async sender claims each record before using the
independent office WhatsApp transport. Ambiguous sends require manual review.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import os
import re

from pymongo import ReturnDocument

logger = logging.getLogger(__name__)
FLAG = "PROCASA_ADMIN_VISIT_ALERTS_ENABLED"
FIELD = "commercial_intelligence.visit_admin_alerts"
PENDING = FIELD + ".status"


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
                or oid in existing or item.get("intent") != "ASK_VISIT"
                or item.get("status") not in {"DETECTADA", "PENDIENTE_GESTION", "EN_GESTION"}
                or str(item.get("assignment_cycle_id")) != str(cycle_id)
                or str(item.get("executive_id")) != str(owner_id)
                or str(item.get("wasender_session_id")) != str(session_id)
                or item.get("evidence_kind") not in {"customer_rule", "verified_model"}
                or not item.get("evidence_message_ids")):
            continue
        existing.add(oid)
        alerts.append({"opportunity_id": oid, "status": "pending",
                       "cycle_id": str(cycle_id), "owner_id": str(owner_id),
                       "requested_at": item.get("created_at"),
                       "queued_at": datetime.now(timezone.utc)})
    return alerts


def ensure_indexes(db):
    db["leads"].create_index(
        [(PENDING, 1)], name="visit_admin_alerts_pending",
        partialFilterExpression={PENDING: "pending"},
    )


def _claim(db, lead_id, oid):
    return db["leads"].find_one_and_update(
        {"_id": lead_id, FIELD: {"$elemMatch": {
            "opportunity_id": oid, "status": "pending"}}},
        {"$set": {FIELD + ".$.status": "reserved",
                  FIELD + ".$.reserved_at": datetime.now(timezone.utc)}},
        projection={"_id": 1, "prospecto": 1, "codigo": 1,
                    "codigo_propiedad": 1, "comuna": 1,
                    "lifecycle": 1, "ejecutivo_asignado": 1,
                    "commercial_intelligence.opportunities": 1},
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


def _message(doc, oid):
    """Use only canonical lead metadata; no conversation text in notifications."""
    lead_id = str(doc["_id"])
    opportunity = next((x for x in (doc.get("commercial_intelligence") or {}).get("opportunities", [])
                        if x.get("opportunity_id") == oid), None)
    if (not opportunity or opportunity.get("intent") != "ASK_VISIT"
            or opportunity.get("status") not in {"DETECTADA", "PENDIENTE_GESTION", "EN_GESTION"}):
        return None
    life = doc.get("lifecycle") or {}
    if (str(life.get("current_assignment_cycle_id")) != str(opportunity.get("assignment_cycle_id"))
            or str(life.get("assigned_to_user_id")) != str(opportunity.get("executive_id"))):
        return None
    if not re.fullmatch(r"[a-fA-F0-9]{24}", lead_id):
        return None
    prospect = doc.get("prospecto") or {}
    def clean(value):
        return " ".join(str(value or "No informado").split())[:160]
    return ("🏠 PROCASA | VISITA SOLICITADA\n"
            f"Cliente: {clean(prospect.get('nombre'))}\n"
            f"Ejecutivo: {clean(life.get('assigned_to_display_name') or doc.get('ejecutivo_asignado'))}\n"
            f"Propiedad: {clean(doc.get('codigo_propiedad') or doc.get('codigo') or prospect.get('codigo'))}\n"
            f"Comuna: {clean(doc.get('comuna') or prospect.get('comuna'))}\n"
            "Acción: coordinar visita con el cliente.\n"
            f"CRM: https://procasa-chatbot-yr8d.onrender.com/crm/lead-id/{lead_id}")


async def process_due(db, *, limit=3, send=None, recipient_lookup=None):
    if not enabled():
        return []
    from .executive_session_admin_alerts import _pablo_recipient
    from .whatsapp_client import send_whatsapp_message_detailed
    recipient_lookup = recipient_lookup or _pablo_recipient
    sender = send or send_whatsapp_message_detailed
    outcomes = []
    for lead_id, oid in await asyncio.to_thread(_pending, db, limit):
        # Verify destination before reserving an attempt. Leave pending if
        # unavailable; a later worker pass may recover the verified recipient.
        recipient = await asyncio.to_thread(recipient_lookup, db)
        if not recipient:
            logger.error("ADMIN_VISIT_ALERT recipient_unverified")
            break
        doc = await asyncio.to_thread(_claim, db, lead_id, oid)
        if doc is None:
            continue
        status, provider_id = "delivery_unknown", None
        try:
            message = _message(doc, oid)
            if message is None:
                status = "stale_or_closed"
            else:
                result = await sender(recipient, message)
                provider_id = result.get("provider_message_id")
                status = ("accepted" if result.get("success") is True and provider_id
                          else "delivery_unknown" if result.get("provider_call_uncertain")
                          or result.get("success") is True else "failed")
        except asyncio.CancelledError:
            # A reservation must survive restart; do not retry an uncertain send.
            raise
        except Exception as exc:
            logger.error("ADMIN_VISIT_ALERT send_error=%s", type(exc).__name__)
        await asyncio.to_thread(_finish, db, lead_id, oid, status, provider_id)
        logger.info("ADMIN_VISIT_ALERT result=%s", status)
        outcomes.append(status)
    return outcomes
