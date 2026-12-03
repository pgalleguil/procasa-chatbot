"""Real pilot effects; isolated database, transport and document archive.

Only the owner response is synthetic. Real document generation, private Drive,
WhatsApp and existing signing handlers are reused. Nothing touches commercial
leads, owners, visit statistics or executive assignment/SLA.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone, timedelta
from uuid import uuid4

from . import visit_pilot as pilot
from .visit_automation_policy import utc, client_fields
from .visit_automation_messages import signature_invitation

DOCS = "visitas_pilot"
logger = logging.getLogger(__name__)


def is_pilot_code(code):
    return isinstance(code, str) and code.startswith("VIS-QA-")


def is_pilot_token(token):
    return isinstance(token, str) and token.startswith("qa_")


def collection_name(*, code=None, token=None):
    return DOCS if is_pilot_code(code) or is_pilot_token(token) else "visitas"


def document_scope(document, config=None):
    config = pilot.scope() if config is None else config
    return bool(config and document and document.get("pilot_test") is True
        and document.get("phone") == config["phone"]
        and (document.get("client_data") or {}).get("email") == config["email"]
        and document.get("property_code") == config["property_code"]
        and document.get("pilot_actor_id") == config["actor_id"]
        and document.get("pilot_drive_parent") == config["drive_parent"])


def token_filter(token):
    query = {"security.token": token, "status": {"$ne": "deleted"}}
    if not is_pilot_token(token):
        return query
    config = pilot.scope()
    if not config or not re.fullmatch(r"qa_[a-f0-9]{32}", token):
        query["_id"] = {"$exists": False}
    else:
        query.update({"pilot_test": True, "phone": config["phone"],
            "client_data.email": config["email"], "property_code": config["property_code"],
            "pilot_actor_id": config["actor_id"], "pilot_drive_parent": config["drive_parent"]})
    return query


def private_drive(parent):
    """Never invoke the production public-sharing helper for test artifacts."""
    from services.gdrive_sync import GDriveSync

    class PrivateDrive(GDriveSync):
        def share_item(self, file_or_folder_id):
            return None

    drive = PrivateDrive(parent_folder_id=parent)
    if drive.service is None:
        raise RuntimeError("pilot_drive_not_connected")
    info = drive.service.files().get(fileId=parent,
        fields="id,mimeType,trashed", supportsAllDrives=True).execute()
    if info.get("trashed") or info.get("mimeType") != "application/vnd.google-apps.folder":
        raise RuntimeError("pilot_drive_not_folder")
    page_token = None
    while True:
        permissions = drive.service.permissions().list(fileId=parent,
            fields="nextPageToken,permissions(type,role)", pageToken=page_token,
            supportsAllDrives=True).execute()
        if any(p.get("type") in {"anyone", "domain", "group"} for p in permissions.get("permissions", [])):
            raise RuntimeError("pilot_drive_not_private")
        page_token = permissions.get("nextPageToken")
        if not page_token:
            break
    return drive


def drive_for_document(document):
    if not document_scope(document):
        raise RuntimeError("pilot_document_scope_changed")
    folder = (document.get("security") or {}).get("gdrive_folder_id")
    parent = document["pilot_drive_parent"]
    if not folder:
        raise RuntimeError("pilot_archive_missing")
    drive = private_drive(parent)
    info = drive.service.files().get(fileId=folder,
        fields="parents,trashed", supportsAllDrives=True).execute()
    if info.get("trashed") or parent not in (info.get("parents") or []):
        raise RuntimeError("pilot_archive_outside_scope")
    # Also verify the child's own access controls.
    return private_drive(folder)


def _contact_isolated(db, phone):
    variants = [phone, phone[1:], phone[3:]]
    config = pilot.scope()
    office = bool(config and config["channel"] == "office" and phone == pilot.ADMIN_PHONE == config["phone"])
    lead_query = {"$or": [{k: {"$in": variants}} for k in ("phone","telefono","prospecto.telefono", "prospecto.phone","phone_normalized")]}
    if office:
        lead_query["lifecycle.current_assignment_cycle_id"] = {"$exists": True, "$nin": [None, ""]}
    if db["leads"].find_one(lead_query, {"_id": 1}):
        return False
    staff_query = {"$or": [{"telefono": {"$in": variants}}, {"phone": {"$in": variants}}]}
    if office:
        from bson import ObjectId
        staff_query["_id"] = {"$ne": ObjectId(pilot.ADMIN_ID)}
    if db["usuarios"].find_one(staff_query, {"_id": 1}):
        return False
    return not db["universo_cartera_prop360"].find_one({"$or": [
        {"datos_propietario." + k: {"$in": variants}} for k in
        ("telefono","fono_1","fono_2","fono_3","telefonos")
    ]}, {"_id": 1})


def claim(db, config, now):
    from pymongo import ReturnDocument
    row = db[pilot.COLLECTION].find_one({"_id": config["phone"],
        "state": {"$in": ["waiting_intent","collecting"]},
        "expires_at": {"$gt": now}, "inbox.0": {"$exists": True}})
    if not pilot.scope_matches(row, config):
        return None
    event = row["inbox"][0]
    result = db[pilot.COLLECTION].update_one({"_id": row["_id"], "case_id": row["case_id"],
        "state": row["state"], "revision": row["revision"],
        "inbox.0.provider_id": event["provider_id"], "expires_at": {"$gt": now}},
        {"$set": {"state": "processing", "processing_at": now},
         "$inc": {"revision": 1}, "$pop": {"inbox": -1},
         "$push": {"history": {"provider_id": event["provider_id"], "occurred_at": event["occurred_at"]}}})
    return (row, event) if result.modified_count == 1 else None


def _guard(row, state):
    return {"_id": row["_id"], "case_id": row["case_id"], "revision": row["revision"] + 1,
            "state": state}


def _current(db, row):
    config = pilot.scope()
    if not pilot.scope_matches(row, config):
        raise RuntimeError("pilot_scope_changed")
    current = db[pilot.COLLECTION].find_one({**_guard(row, "dispatching"),
        "expires_at": {"$gt": datetime.now(timezone.utc)}, "inbox.0": {"$exists": False}})
    if not current or not _contact_isolated(db, row["phone"]):
        raise RuntimeError("pilot_target_or_case_changed")
    actor = pilot.authorized_actor(db, config)
    if not actor or actor.get("username") != row["username"]:
        raise RuntimeError("pilot_actor_changed")
    if row.get("channel") == "office":
        if row["session_id"] != "office":
            raise RuntimeError("pilot_wrong_office_scope")
    elif str((actor.get("wasender") or {}).get("session_id")) != row["session_id"]:
        raise RuntimeError("pilot_session_changed")
    return actor


def _sender(db, row, actor):
    from .document_executive_delivery import resolve_document_sender, office_session
    if row.get("channel") == "office":
        session = office_session(db)
        if not session or session.get("user_id") != "office" or session.get("session_id") != "office":
            raise RuntimeError("pilot_office_not_ready")
        return session
    session = resolve_document_sender(db, {"created_by": actor["username"], "status": "created"}, actor["username"])
    if str(session["user_id"]) != row["actor_id"] or str(session["session_id"]) != row["session_id"]:
        raise RuntimeError("pilot_wrong_sender")
    return session


async def _send(db, row, message):
    from .document_executive_delivery import dispatch_document
    from .whatsapp_client import throttle_outgoing_message
    actor = await asyncio.to_thread(_current, db, row)
    session = await asyncio.to_thread(_sender, db, row, actor)
    await throttle_outgoing_message()
    await asyncio.to_thread(_current, db, row)
    return await asyncio.to_thread(dispatch_document, session, row["phone"], message)


async def create_order(db, row, values):
    """Archive original before exposing any signing token or sending a link."""
    import api_visitas
    from services.security_contracts import SecurityContracts
    from services.pdf_generator_visitas import PDFGeneratorVisitas

    actor = await asyncio.to_thread(_current, db, row)
    fields = client_fields(values)
    if len(fields) != 4 or fields["phone"] != row["phone"] or fields["email"].lower() != row["email"]:
        raise RuntimeError("pilot_invalid_identity")
    if re.sub(r"[.\-\s]", "", fields["rut"]) != pilot.TEST_RUT.replace("-", ""):
        raise RuntimeError("pilot_non_synthetic_rut")
    if "prueba" not in fields["nombre"].casefold().split():
        raise RuntimeError("pilot_non_synthetic_name")
    code = "VIS-QA-" + row["case_id"].upper()
    # Case UUID is the unique Mongo _id. An uncertain archive cannot be replayed.
    if await asyncio.to_thread(db[DOCS].find_one, {"_id": row["case_id"]}):
        raise RuntimeError("pilot_order_already_exists")
    now = datetime.now(timezone.utc)
    data = await api_visitas._enrich_with_property_data({
        "visita_code": code, "property_code": row["property_code"],
        "cliente_nombre": fields["nombre"], "cliente_rut": fields["rut"],
        "phone": row["phone"], "email": row["email"], "created_at": now,
        "ejecutivo_nombre": actor.get("nombre", ""), "ejecutivo_email": actor.get("email", ""),
        "ejecutivo_telefono": pilot.ADMIN_PHONE, "pilot_test": True})
    if data.get("_property_found") is not True:
        raise RuntimeError("pilot_property_not_found")
    drive = await asyncio.to_thread(private_drive, row["drive_parent"])
    original = await asyncio.to_thread(PDFGeneratorVisitas.generate_original_contract, data)
    digest = SecurityContracts.hash_document(original)
    folder = await asyncio.to_thread(drive.create_subfolder, row["drive_parent"], code)
    if not folder or folder == "mock_folder_id":
        raise RuntimeError("pilot_archive_folder_failed")
    file_id = await asyncio.to_thread(drive.upload_file, folder, code+"_original.pdf", original, "application/pdf")
    if not file_id or file_id == "mock_file_id":
        raise RuntimeError("pilot_archive_upload_failed")
    # Verify the actual bytes archived, not only a successful return.
    archived = await asyncio.to_thread(drive.download_file, file_id)
    if not archived or SecurityContracts.hash_document(archived) != digest:
        raise RuntimeError("pilot_archive_hash_mismatch")
    await asyncio.to_thread(_current, db, row)
    token = "qa_" + uuid4().hex
    doc = {"_id": row["case_id"], "visita_code": code, "pilot_test": True,
        "creation_source": "visit_automation", "automation_case_id": row["case_id"],
        "pilot_actor_id": row["actor_id"], "pilot_drive_parent": row["drive_parent"],
        "origen": "PILOTO QA", "property_code": row["property_code"], "phone": row["phone"],
        "client_data": {"nombre": fields["nombre"], "rut": fields["rut"], "email": row["email"],
                        "direccion": "", "comuna": ""},
        "property_data": {"property_code": row["property_code"],
            "comuna": data.get("property_comuna",""), "region": data.get("property_region",""),
            "tipo": data.get("property_tipo",""), "precio": data.get("precio",""),
            "operacion": data.get("operacion","")},
        "executive_data": {"nombre": actor.get("nombre",""), "email": actor.get("email",""),
                           "telefono": pilot.ADMIN_PHONE},
        "created_by": actor["username"], "executive": actor["username"],
        "created_at": now, "status": "created", "version": 1,
        "security": {"original_hash": digest, "original_pdf_drive_id": file_id,
            "gdrive_folder_id": folder, "token": token,
            "token_expiry": now+timedelta(hours=2), "token_used": False,
            "otp": None, "otp_expiry": None, "otp_attempts": 0},
        "timeline": [{"action": "visita_created", "source": "visit_pilot",
                      "server_timestamp": SecurityContracts.generate_server_timestamp()}],
        "access_logs": [], "whatsapp_invitation": {"state": "reserved"}}
    await asyncio.to_thread(db[DOCS].insert_one, doc)
    message = signature_invitation(name=fields["nombre"], property_code=row["property_code"],
        token=token[3:], executive_name=actor["nombre"]).replace("/visitas/view/"+token[3:], "/visitas/view/"+token)
    if row.get("channel") == "office":
        message = message.replace(f"Saludos, {actor['nombre']} – PROCASA.", "Saludos, equipo PROCASA.")
    message = "[PILOTO PROCASA — documento de prueba sin obligaciones comerciales]\n\n"+message
    try:
        state, pid, reason = await _send(db, row, message)
    except Exception:
        state, pid, reason = "delivery_unknown", None, "pilot_send_interrupted"
    await asyncio.to_thread(db[DOCS].update_one,
        {"_id": row["case_id"], "whatsapp_invitation.state": "reserved"},
        {"$set": {"whatsapp_invitation.state": state,
                  "whatsapp_invitation.provider_message_id": pid,
                  "whatsapp_invitation.reason": reason},
         "$push": {"timeline": {"action": "visita_sent" if state == "accepted" else "pilot_send_unconfirmed",
                                "server_timestamp": SecurityContracts.generate_server_timestamp(),
                                "provider_message_id": pid}}})
    if state == "accepted":
        await asyncio.to_thread(db[DOCS].update_one, {"_id": row["case_id"], "status": "created",
            "security.token_used": {"$ne": True}}, {"$set": {"status": "sent"}})
    return state, code


async def process_due(db):
    config = pilot.scope()
    if not config:
        return None
    now = datetime.now(timezone.utc)
    claimed = await asyncio.to_thread(claim, db, config, now)
    if not claimed:
        return None
    row, event = claimed
    guard = _guard(row, "processing")
    try:
        previous_at = utc(row.get("last_processed_at"))
        if previous_at and utc(event["occurred_at"]) < previous_at:
            patch, effect = {"state": "manual_review"}, None
        else:
            patch, effect = pilot.reduce_turn(row, event, now=now)
        patch["last_processed_at"] = event["occurred_at"]
        if not effect:
            await asyncio.to_thread(db[pilot.COLLECTION].update_one, guard, {"$set": patch})
            return patch["state"]
        # Never send while a newer inbound message is waiting. Re-plan the
        # outstanding data from the next event; an intervening refusal wins.
        next_state = patch["state"]
        reservation = dict(patch, state="dispatching", effect_id=event["provider_id"],
                           effect_kind=effect["kind"], dispatch_at=now)
        changed = await asyncio.to_thread(db[pilot.COLLECTION].update_one,
            {**guard, "inbox.0": {"$exists": False}, "expires_at": {"$gt": now}},
            {"$set": reservation})
        if changed.modified_count != 1:
            deferred = dict(patch, state="collecting",
                outstanding_fields=[k for k in row.get("outstanding_fields", [])
                                    if k not in (patch.get("values") or {})],
                schedule_question_pending=bool(row.get("schedule_question_pending")) and not bool(patch.get("preference")))
            if effect["kind"] == "admin_alert":
                deferred["state"] = "manual_review"
            await asyncio.to_thread(db[pilot.COLLECTION].update_one, guard, {"$set": deferred})
            return "deferred"
        dispatch_guard = _guard(row, "dispatching")
        if row.get("channel") == "office" and not row.get("intent_alert_state"):
            # One administrator alert for the entire test case. Reserve before
            # network I/O; a crash or uncertain receipt must never trigger a retry.
            reserved = await asyncio.to_thread(db[pilot.COLLECTION].update_one,
                {**dispatch_guard, "intent_alert_state": {"$exists": False}},
                {"$set": {"intent_alert_state": "reserved"}})
            if reserved.modified_count != 1:
                raise RuntimeError("pilot_alert_already_reserved")
            alert = (
                "[PILOTO PROCASA] VISITA SOLICITADA — OFICINA\n"
                f"Cliente de prueba: {row['phone']}\n"
                f"Propiedad: https://www.procasa.cl/{row['property_code']}\n"
                "Consulta al propietario omitida (simulación)."
            )
            ast, apid, ar = await _send(db, row, alert)
            await asyncio.to_thread(db[pilot.COLLECTION].update_one, dispatch_guard,
                {"$set": {"intent_alert_state": ast, "intent_alert_provider_id": apid,
                          "intent_alert_reason": ar}})
            if ast != "accepted":
                raise RuntimeError("pilot_intent_alert_not_confirmed")
            await asyncio.sleep(5)
        if effect["kind"] == "client_message":
            state, pid, reason = await _send(db, row, effect["message"])
            fields = {"state": next_state if state == "accepted" else "manual_review",
                      "last_delivery": state, "last_provider_id": pid, "last_reason": reason}
        elif effect["kind"] == "issue_order":
            state, code = await create_order(db, row, patch["values"])
            fields = {"state": "order_sent" if state == "accepted" else "manual_review",
                      "order_code": code, "last_delivery": state}
        elif effect["kind"] == "admin_alert":
            from .executive_session_admin_alerts import _pablo_recipient
            from .whatsapp_client import send_whatsapp_message_detailed
            await asyncio.to_thread(_current, db, row)
            recipient = await asyncio.to_thread(_pablo_recipient, db)
            if recipient != pilot.ADMIN_PHONE:
                raise RuntimeError("pilot_admin_not_verified")
            reason = "Propiedad no disponible" if effect["reason"] == "unavailable" else "Propietario sin respuesta"
            result = await send_whatsapp_message_detailed(recipient,
                f"[PILOTO PROCASA] BUSCAR ALTERNATIVAS\nPropiedad {row['property_code']}\nMotivo simulado: {reason}\nNo se contactó a un propietario real.")
            accepted = result.get("success") is True and bool(result.get("provider_message_id"))
            fields = {"state": "alternatives_required" if accepted else "manual_review",
                      "last_delivery": "accepted" if accepted else "delivery_unknown",
                      "last_provider_id": result.get("provider_message_id")}
        else:
            raise RuntimeError("unknown_pilot_effect")
        await asyncio.to_thread(db[pilot.COLLECTION].update_one, dispatch_guard, {"$set": fields})
        return fields["state"]
    except asyncio.CancelledError:
        # Durable reservation remains; do not automatically replay an uncertain effect.
        raise
    except Exception as exc:
        logger.warning("VISIT_PILOT effect_error=%s", type(exc).__name__)
        await asyncio.to_thread(db[pilot.COLLECTION].update_one,
            {"_id": row["_id"], "case_id": row["case_id"], "revision": row["revision"]+1,
             "state": {"$in": ["processing", "dispatching"]}},
            {"$set": {"state": "manual_review", "last_error": type(exc).__name__}})
        return "manual_review"
