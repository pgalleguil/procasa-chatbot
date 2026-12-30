"""Project only verified central reply dispositions, never manual credit or sends."""
from datetime import datetime, timezone

from config import Config


STATE_MAP = {
    "UNAVAILABLE": "Propiedad no disponible",
    "BROKER": "Corredor",
    "NOT_INTERESTED": "No interesado",
    "OPT_OUT": "No interesado",
    "OWNER_AVAILABLE": "Contacto exitoso",
    "INITIAL_INTEREST": "Contacto exitoso",
    "OPPORTUNITY": "Contacto exitoso",
    "INFO": "Contacto exitoso",
}


def _status(summary, current):
    if summary.get("requires_review") or not summary.get("primary_message_id"):
        return current
    intent = summary.get("primary_intent")
    # Deferred contacts, represented owners, ambiguous identity and courtesy
    # are not a new terminal outcome. Never treat third parties as brokers.
    if summary.get("stated_role") == "THIRD_PARTY" and intent not in ("OPT_OUT", "UNAVAILABLE"):
        return current
    if intent == "OPPORTUNITY" and not summary.get("opportunity_qualified"):
        return current
    target = STATE_MAP.get(intent, current)
    if target == "Contacto exitoso" and current == "Propiedad no disponible" and summary.get("availability") != "AVAILABLE":
        return current
    if target == "Contacto exitoso" and current in ("Corredor", "No interesado"):
        return current  # manual review required before reopening these dispositions
    return target


def central_reply_projection(db, row, *, apply=False):
    """Re-read exact same-cycle accepted dispatch and signed replies. CAS the
    entire prior gestion subdocument: a manual change or reassignment wins.
    No new message, follow-up, credit, classification-of-advertiser or quota.
    Dry-run by default for the narrowly scoped historical reconciliation.
    """
    from . import captacion_whatsapp as wa
    from .captacion_reply_classification import conversation_details
    if not row or row.get("qa_internal") or not row.get("property_id") or not row.get("assignment_cycle_id"):
        return None
    threads=db[wa.THREADS]
    row=threads.find_one({"_id":row["_id"], "property_id":row["property_id"],
        "executive_id":row["executive_id"], "assignment_cycle_id":row["assignment_cycle_id"],
        "$or":[{"active":True},{"opt_out":True}]})
    if not row:return None
    try:
        doc,phone=wa._property(db,row["property_id"],row["executive_id"],active=False)
    except wa.Blocked:return None
    g=doc.get("gestion") or {}; cycle=row["assignment_cycle_id"]
    if phone!=row.get("phone") or wa._assignment_cycle(doc)!=cycle or g.get("contacto_centralizado_cycle_id")!=cycle:
        return None
    if g.get("first_valid_action_at") or g.get("fecha_ultima_gestion") or g.get("last_update_operation_id") or g.get("notas"):
        return None
    dispatch_id=g.get("contacto_centralizado_dispatch_id")
    if not dispatch_id or not g.get("contacto_centralizado_batch_id"):return None
    attempt=db[wa.DISPATCHES].find_one({"_id":dispatch_id,"thread_id":row["_id"],"assignment_cycle_id":cycle,
        "management_origin":wa.ORIGIN_CENTRAL,"state":"accepted","approved_batch_id":g.get("contacto_centralizado_batch_id"),
        "provider_started_at":{"$type":"date"},"provider_message_id":{"$exists":True,"$ne":None}})
    if not attempt:return None
    scope={"thread_id":row["_id"],"property_id":doc["_id"],"executive_id":row["executive_id"],"assignment_cycle_id":cycle}
    start=attempt["provider_started_at"]
    inbound=list(db[wa.MESSAGES].find({**scope,"from_me":False,"source":"signed_webhook",
        "$or":[{"timestamp":{"$gte":start}}, {"timestamp":{"$gte":start.replace(microsecond=0)},"time_verification":"quoted_outgoing"}]},
        {"content":1,"timestamp":1}).sort([("timestamp",-1),("_id",-1)]))
    if not inbound:return None
    outbound=list(db[wa.MESSAGES].find({**scope,"from_me":True,"source":{"$in":["signed_webhook","api_receipt"]},
        "timestamp":{"$gte":start.replace(microsecond=0)}},{"content":1,"timestamp":1}).sort([("timestamp",-1),("_id",-1)]))
    summary=conversation_details(inbound,operation=doc.get("operacion"),opt_out=bool(row.get("opt_out")),outbound=outbound)
    old=g.get("respuesta_centralizada") or {}; current=g.get("estado")
    if current!=g.get("estado_captacion"):return None
    if old.get("assignment_cycle_id")==cycle:
        if old.get("message_count",0)>len(inbound) or old.get("outbound_message_count",0)>len(outbound):return None
        if current!=old.get("applied_state"):return None
    elif current!="En gestión":return None
    target=_status(summary,current)
    marker={"assignment_cycle_id":cycle,"dispatch_id":dispatch_id,"primary_intent":summary["primary_intent"],
        "primary_detail":summary["primary_detail"],"primary_label":summary["primary_label"],
        "primary_message_id":summary["primary_message_id"],"last_message_id":summary["last_message_id"],
        "message_count":len(inbound),"outbound_message_count":len(outbound),"requires_review":summary["requires_review"],
        "applied_state":target,"source":"CENTRAL_AUTOMATED","credited":False}
    result={"property_id":str(doc["_id"]),"before":current,"after":target,"detail":marker["primary_detail"],
        "label":marker["primary_label"],"review":marker["requires_review"],"changed":False}
    if not apply or all(old.get(k)==v for k,v in marker.items()):return result
    marker["updated_at"]=datetime.now(timezone.utc)
    changes={"gestion.respuesta_centralizada":marker}
    if target!=current:changes.update({"gestion.estado":target,"gestion.estado_captacion":target,"captacion_priority":1})
    # Exact prior subdocument and saved phone guard concurrent human updates.
    scope_write={"_id":doc["_id"],"gestion":g,"details.whatsapp_phone":(doc.get("details") or {}).get("whatsapp_phone"),
        "telefono_normalizado":doc.get("telefono_normalizado"),"phone_normalized":doc.get("phone_normalized")}
    if Config.get_captacion_collection(db).update_one(scope_write,{"$set":changes}).matched_count!=1:return None
    result["changed"]=True
    from api_captacion import _invalidate_detail_cache,_invalidate_captacion_list_cache
    from captacion_management import bump_captacion_kpi_revision
    from captacion_goals import clear_captacion_management_rows_cache
    if target!=current:bump_captacion_kpi_revision(db)
    _invalidate_detail_cache(str(doc["_id"]));_invalidate_captacion_list_cache();clear_captacion_management_rows_cache()
    return result
