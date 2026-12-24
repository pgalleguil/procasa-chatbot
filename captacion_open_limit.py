"""Atomic per-executive reservations for opened, unworked captaciones."""
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from datetime import datetime, timezone
from captacion_kpis import KPI_PENDING_STATES, is_terminal_captacion_state

LIMIT = 3
MANUAL_RESULTS = ("Captado", "Corredor", "Sin teléfono", "Propiedad no disponible", "Duplicado")


def validate_result(status, current, notes, *, supervisor=False):
    if status == current:
        return
    if status not in MANUAL_RESULTS and not (supervisor and status == "Descartado"):
        raise ValueError("Elige un resultado de la lista actualizada.")
    if status != "Corredor" and not str(notes or "").strip():
        raise ValueError("Explica el resultado en las notas para cerrar esta ficha.")



def _ids(value):
    return [value, ObjectId(value)] if ObjectId.is_valid(value) else [value]


def team_opened(db, properties, names, selected=""):
    allowed = [name for name in names if name != "Sin asignar" and (not selected or selected == name)]
    users = list(db["usuarios"].find({"rol": "agente", "is_active": True,
                                      "nombre": {"$in": allowed}}, {"nombre": 1}).sort("nombre", 1))
    by_id = {r["_id"]: r for r in db["captacion_open_limits"].find(
        {"_id": {"$in": [str(u["_id"]) for u in users]}, "entries.0": {"$exists": True}})}
    rows = []
    for user in users:
        uid = str(user["_id"])
        state = opened(db, properties, uid, snapshot=by_id.get(uid, {}))
        rows.append(dict(state, name=user["nombre"]))
    return sorted(rows, key=lambda row: -row["count"])


def opened(db, properties, actor, requested=None, *, snapshot=None):
    """Compare and swap a single small document, even across web processes."""
    uid = str(actor)
    key = str(requested) if requested is not None else None
    slots = db["captacion_open_limits"]
    for _ in range(12):
        old = snapshot if snapshot is not None else (slots.find_one({"_id": uid}) or {})
        entries = old.get("entries", [])
        ids = {item["id"] for item in entries}
        if key:
            ids.add(key)
        docs = {str(d["_id"]): d for d in properties.find(
            {"_id": {"$in": [v for pid in ids for v in _ids(pid)]}},
            {"gestion.ejecutivo_id": 1, "gestion.estado": 1, "gestion.estado_captacion": 1,
             "gestion.notas": {"$slice": -1}, "operacion": 1, "gestion.assignment_cycle_id": 1,
             "gestion.fecha_asignacion": 1, "availability_status": 1, "comuna": 1,
             "tipo_propiedad": 1})} if ids else {}
        pending = {}
        for pid, doc in docs.items():
            g = doc.get("gestion") or {}
            if str(g.get("ejecutivo_id") or "") != uid or doc.get("availability_status") == "DESACTIVADO":
                continue
            states = (g.get("estado"), g.get("estado_captacion"))
            if any(is_terminal_captacion_state(s) for s in states):
                continue
            cycle = str(g.get("assignment_cycle_id") or g.get("fecha_asignacion") or "")
            # A note, a saved phone or a status edit alone cannot clear a reservation.
            previous = next((r for r in entries if r["id"] == pid and r["cycle"] == cycle), None)
            if previous or all(s in (*KPI_PENDING_STATES, "En gestión", "GESTION") for s in states):
                pending[pid] = previous or {"id": pid, "cycle": cycle}
        if pending:
            events = list(db["captacion_management_events"].find({
                "property_id": {"$in": [v for pid in pending for v in _ids(pid)]},
                "actor_user_id": {"$in": _ids(uid)},
                "event_type": {"$in": ["management_confirmed", "capture_confirmed", "known_broker_auto_match"]},
                "$or": [{"credited": True}, {"commercially_valid": True},
                        {"event_type": "management_confirmed", "channel": "wa", "result": "message_sent"}]},
                {"property_id": 1, "assignment_cycle_id": 1, "event_id": 1, "event_type": 1, "channel": 1, "result": 1,
                 "source_event_id": 1, "legacy_inferred": 1}))
            reversed_ids = {r["original_event_id"] for r in db["captacion_management_events"].find(
                {"event_type": "management_reversed", "original_event_id": {"$in": [e["event_id"] for e in events if e.get("event_id")]}},
                {"original_event_id": 1})} if events else set()
            for event in events:
                if event.get("event_type") == "management_confirmed":
                    if str(event.get("channel") or "").lower() not in ("wa", "whatsapp"):
                        continue
                    # Only the server-generated provider acknowledgement can
                    # free a slot. Older manually confirmed WA attempts have
                    # an arbitrary source_event_id and are not send evidence.
                    source = event.get("source_event_id")
                    if (event.get("result") != "message_sent"
                            or not isinstance(source, str)
                            or not source.startswith("captacion_wa:")
                            or len(source) <= len("captacion_wa:")
                            or event.get("event_id") != source
                            or event.get("legacy_inferred")):
                        continue
                pid = str(event["property_id"])
                if (pid in pending and event.get("event_id") not in reversed_ids and
                        event.get("assignment_cycle_id") and str(event["assignment_cycle_id"]) == pending[pid]["cycle"]):
                    pending.pop(pid)
        current = [r for r in entries if pending.get(r["id"]) == r]
        blocked = False
        if key in pending and pending[key] not in current:
            if len(current) >= LIMIT:
                blocked = True
            else:
                current.append(pending[key])
        if current != entries and snapshot is None:
            try:
                saved = slots.update_one({"_id": uid, "revision": old.get("revision", 0)},
                    {"$set": {"entries": current, "revision": old.get("revision", 0)+1,
                              "updated_at": datetime.now(timezone.utc)}}, upsert=not old)
            except DuplicateKeyError:
                continue
            if not saved.matched_count and saved.upserted_id is None:
                continue
        def review(pid):
            notes = (docs[pid].get("gestion") or {}).get("notas") or []
            if isinstance(notes, list) and notes and isinstance(notes[-1], dict):
                return str(notes[-1].get("content") or "").startswith("[Revisar captación]")
            return False
        return {"blocked": blocked, "limit": LIMIT, "count": len(current),
                "items": [{"id": r["id"], "review": review(r["id"]), "label": " · ".join(str(docs[r["id"]].get(k) or "")
                          for k in ("comuna", "tipo_propiedad", "operacion")).strip(" ·") or "Ficha"} for r in current]}
    raise RuntimeError("Otras aperturas simultáneas. Vuelve a intentar.")
