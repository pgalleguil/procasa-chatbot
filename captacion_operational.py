"""Read-only operational cards and queues for the current Captaciones portfolio."""
from datetime import datetime, timezone

import pytz

from captacion_management import LEDGER_COLLECTION, VALID_CREDIT_EVENT_TYPES
from captacion_kpis import CAPTACION_TERMINAL_STATES
from captacion_visibility import captacion_extraction_generation

QUEUE_LABELS = {
    "pendientes": "Sin gestión acreditada",
    "seguimientos": "Seguimientos por realizar",
    "contactos": "Contactos efectivos",
    "captadas": "Captaciones confirmadas",
    "sin_asignar": "Sin asignar",
}
CHILE = pytz.timezone("America/Santiago")


def _utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _followup_utc(value):
    # The detail form persists naive strings in Chilean local time. BSON
    # datetimes, in contrast, are UTC even when decoded without tzinfo.
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            try:
                return CHILE.localize(parsed, is_dst=None).astimezone(timezone.utc)
            except (pytz.AmbiguousTimeError, pytz.NonExistentTimeError):
                return None
        return _utc(parsed)
    return _utc(value)


def _matches_owner(event, gestion):
    owner_id = str(gestion.get("ejecutivo_id") or "").strip()
    owner_name = str(gestion.get("ejecutivo_asignado") or "").strip().casefold()
    if owner_id:
        return str(event.get("actor_user_id") or "").strip() == owner_id
    return bool(owner_name and owner_name == str(event.get("actor_name_snapshot") or "").strip().casefold())


def _sets_for_portfolio(properties, events, reversed_ids, now):
    now = _utc(now)
    queues = {key: set() for key in QUEUE_LABELS}
    assigned, managed, attempts, missing, overdue, today, closed = (set() for _ in range(7))
    by_id = {str(doc["_id"]): doc for doc in properties}
    cutoffs = {}
    for pid, doc in by_id.items():
        gestion = doc.get("gestion") or {}
        if not (gestion.get("ejecutivo_id") or gestion.get("ejecutivo_asignado")):
            queues["sin_asignar"].add(pid)
            continue
        assigned.add(pid)
        if captacion_extraction_generation(doc) == "nueva":
            batch = doc.get("yapo_batch_classification") or {}
            cutoff = _utc(doc.get("fecha_extraccion_at")) or _utc(batch.get("classified_at"))
            if cutoff is None:
                missing.add(pid)
            else:
                cutoffs[pid] = cutoff
        if gestion.get("estado") in CAPTACION_TERMINAL_STATES:
            closed.add(pid)
    for event in events:
        pid = str(event.get("property_id") or "")
        if pid not in assigned or pid in missing or event.get("event_id") in reversed_ids:
            continue
        if not _matches_owner(event, by_id[pid].get("gestion") or {}):
            continue
        occurred = _utc(event.get("occurred_at"))
        if not occurred or occurred > now or (pid in cutoffs and occurred < cutoffs[pid]):
            continue
        if event.get("credited") is True:
            managed.add(pid)
        if event.get("event_type") == "management_confirmed" or event.get("contact_attempt"):
            attempts.add(pid)
        if event.get("contact_effective"):
            queues["contactos"].add(pid)
            attempts.add(pid)
        if event.get("event_type") == "capture_confirmed":
            queues["captadas"].add(pid)

    queues["pendientes"] = assigned - managed - missing
    # Historial heredado no se acredita como nuevo trabajo. No se reabre ni
    # se modifica un estado cerrado: se muestra cuántos pendientes lo tienen.
    pending_closed = len(queues["pendientes"] & closed)
    local_day = now.astimezone(CHILE).date()
    for pid in managed - closed:
        due = _followup_utc((by_id[pid].get("gestion") or {}).get("next_followup"))
        if not due or (pid in cutoffs and due < cutoffs[pid]):
            continue
        if due < now:
            overdue.add(pid)
        elif due.astimezone(CHILE).date() == local_day:
            today.add(pid)
    queues["seguimientos"] = overdue | today
    counts = {
        "total": len(by_id), "assigned": len(assigned), "managed": len(managed),
        "pending": len(queues["pendientes"]), "pending_closed": pending_closed,
        "unassigned": len(queues["sin_asignar"]), "missing_cutoff": len(missing),
        "attempts": len(attempts), "effective": len(queues["contactos"]),
        "captured": len(queues["captadas"]), "followups": len(queues["seguimientos"]),
        "overdue": len(overdue), "today": len(today),
        "coverage": round(100 * len(managed) / len(assigned), 1) if assigned else None,
        "contact_rate": round(100 * len(queues["contactos"]) / len(attempts), 1) if attempts else None,
    }
    return counts, {key: [by_id[pid]["_id"] for pid in sorted(ids)] for key, ids in queues.items()}


def load_operational_portfolio(db, coll, query, now=None):
    """One projected portfolio read and at most two scoped ledger reads."""
    now = now or datetime.now(timezone.utc)
    properties = list(coll.find(query, {
        "_id": 1, "origen": 1, "fecha_extraccion_at": 1,
        "yapo_batch_classification.classifier_version": 1,
        "yapo_batch_classification.classified_at": 1,
        "gestion.ejecutivo_id": 1, "gestion.ejecutivo_asignado": 1,
        "gestion.estado": 1, "gestion.next_followup": 1,
    }))
    ids = [str(doc["_id"]) for doc in properties
           if (doc.get("gestion") or {}).get("ejecutivo_id")
           or (doc.get("gestion") or {}).get("ejecutivo_asignado")]
    events = []
    reversed_ids = set()
    if ids:
        ledger = db[LEDGER_COLLECTION]
        events = list(ledger.find({
            "property_id": {"$in": ids},
            "event_type": {"$in": list(VALID_CREDIT_EVENT_TYPES)},
            "$or": [{"credited": True}, {"commercially_valid": True}],
        }, {
            "_id": 0, "property_id": 1, "event_id": 1, "event_type": 1,
            "actor_user_id": 1, "actor_name_snapshot": 1, "occurred_at": 1,
            "credited": 1, "contact_attempt": 1, "contact_effective": 1,
        }))
        event_ids = [row["event_id"] for row in events if row.get("event_id")]
        if event_ids:
            reversed_ids = {row["original_event_id"] for row in ledger.find({
                "event_type": "management_reversed",
                "original_event_id": {"$in": event_ids},
            }, {"original_event_id": 1}) if row.get("original_event_id")}
    return _sets_for_portfolio(properties, events, reversed_ids, now)
