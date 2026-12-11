"""Canonical visit intent and prior-data projection, without outbound side effects.

Only current conversation and verified assigned-executive channel are read.
Do not infer identity from agent text or an ambiguous third-party reference.
"""
import re

from .executive_semantics import intent, plain, ambiguous
from .executive_opportunities import CANCEL_VISIT
from .visit_automation_evidence import client_reply
from .visit_automation_policy import client_fields, utc


def lead_operation(lead):
    mapping = {"a": "Arriendo", "arriendo": "Arriendo", "v": "Venta", "venta": "Venta"}
    raw = [lead.get("operacion"), (lead.get("prospecto") or {}).get("operacion")]
    known = {mapping.get(str(value).strip().casefold()) for value in raw if value}
    return next(iter(known)) if len(known) == 1 else None


def visit_context(lead, *, session_id=None, now=None, scope_since=None):
    conversation = str(lead.get("conversation_id") or "")
    life = lead.get("lifecycle") or {}
    cycle = str(life.get("current_assignment_cycle_id") or "")
    owner = str(life.get("assigned_to_user_id") or "")
    code = str(lead.get("codigo_propiedad") or lead.get("codigo") or "")
    result = {"active": False, "evidence_id": None, "source": None, "values": {},
              "missing": [], "outstanding": [], "schedule_known": False, "review": False,
              "blocked": False, "property_code": code}
    if not conversation or not cycle or not owner or not re.fullmatch(r"[0-9]{1,15}", code) or lead.get("property_resolution_error"):
        return result
    recorded_scope = ((lead.get("commercial_intelligence") or {}).get("summary") or {}).get("opportunity_scope") or {}
    if recorded_scope.get("property_code") and (recorded_scope["property_code"] != code or recorded_scope.get("operation") != lead_operation(lead)):
        # The canonical property changed since classification; do not reuse old intent.
        return result
    scope_since = scope_since or recorded_scope.get("since")
    scope_boundary = utc(scope_since) if scope_since else None
    turns = []
    for m in lead.get("messages") or []:
        if not isinstance(m, dict) or str(m.get("conversation_id") or "") != conversation:
            continue
        ts = utc(m.get("timestamp"))
        ref = m.get("provider_message_id") or m.get("message_id")
        if not ts or (now and ts > now) or (scope_boundary and ts < scope_boundary) or not ref:
            continue
        channel = m.get("channel") or ""
        source = m.get("source") or ""
        actor = m.get("actor_type")
        if channel == "executive_whatsapp":
            if (not session_id or str(m.get("wasender_session_id")) != str(session_id)
                    or str(m.get("assignment_cycle_id")) != cycle
                    or str(m.get("assigned_executive_id")) != owner
                    or not m.get("provider_message_id")
                    or actor not in ("customer", "human_agent", "automation")):
                continue
            if actor == "automation" and source not in ("crm_hot_auto_api", "crm_visit_data_api"):
                continue
            scope = "executive"
        elif channel in ("", "office_whatsapp", "whatsapp") and source in ("", "office_whatsapp", "wasender_inbound", "whatsapp_inbound", "whatsapp", "chatbot") and actor in ("customer", "bot"):
            scope = "office"
        else:
            continue
        if not isinstance(m.get("content"), str):
            continue
        turns.append((ts, str(ref), actor, scope, m["content"]))
    turns.sort(key=lambda row: (row[0], row[1]))
    values = client_fields({"phone": lead.get("phone")})
    # Structured fields have to be tied to this lead; a verified customer
    # statement supersedes a CRM value. Never take identity from owner/agent text.
    prospect = lead.get("prospecto") or {}
    values.update(client_fields({k: prospect.get(k) for k in ("nombre", "rut", "email")}))
    client_data_refs = {}
    requested = set()
    schedule_pending = False
    previous = ""
    for ts, ref, actor, scope, body in turns:
        t = plain(body)
        if actor != "customer":
            if actor == "human_agent":
                result["last_human_at"] = ts.isoformat()
            if actor == "automation" and re.search(r"\b(?:preparar|generar) tu orden de visita\b", t):
                result["last_auto_question_at"] = ts.isoformat()
            previous = body
            if re.search(r"\b(?:indicame|indiqueme|indicar|enviame|enviarme|envie|enviar|necesito|necesitamos|proporcionar|compartir|facilitar|entregar|cual es)\b", t) and not re.search(r"\b(?:si quieres|si desea|si quieres puedes|si prefieres|puedes adelantar)\b", t):
                for field, label in (("nombre", r"\bnombre(?: completo)?\b"), ("rut", r"\brut\b"), ("email", r"\b(?:correo|email|mail)\b")):
                    if re.search(label, t):
                        requested.add(field)
                if re.search(r"\b(?:horario|horarios|que dias|que dia)\b", t):
                    schedule_pending = True
            continue
        result["last_customer_ref"] = ref
        result["last_customer_at"] = ts.isoformat()
        signal = intent(body, previous)
        previous = ""
        parsed = client_reply(body, evidence_id=ref, search_id=conversation, now=ts,
                              authenticated=True, requested_fields=requested, schedule_requested=schedule_pending)
        flags = parsed["flags"]
        terminal = signal in ("OPT_OUT", "PROPERTY_DECLINED", "SEARCH_COMPLETED") or flags.get("contact_allowed") is False
        cancelled = flags.get("status") == "cancelled" or ("?" not in body and CANCEL_VISIT.fullmatch(t.strip(" ¿?¡!.,:")))
        if signal == "OPT_OUT" or flags.get("contact_allowed") is False:
            result["blocked"] = True
        if terminal or cancelled:
            result["active"] = False
            result.update(closed_at=ts.isoformat(), closed_evidence_id=ref,
                          closed_reason=signal.lower() if terminal else "explicit_customer_withdrawal")
        if flags.get("data_collection_declined") or flags.get("signature_mode") or flags.get("human_takeover"):
            result["blocked"] = True
        if signal == "ASK_VISIT" and not result["blocked"]:
            if not result["active"]:
                result["first_evidence_at"] = ts.isoformat()
                result["first_evidence_id"] = ref
            result.update(active=True, evidence_id=ref, source=scope, evidence_at=ts.isoformat())
        if parsed.get("preference_invalidated"):
            result["schedule_known"] = False
        if parsed.get("preference"):
            result["schedule_known"] = True
        if not ambiguous(body) and re.search(r"\b(?:me acomoda|puedo|tengo disponibilidad)\b", t) and re.search(r"\b(?:de )?lunes a viernes\b", t) and re.search(r"\bcualquier horario\b", t) and not re.search(r"\b(?:no|excepto|menos)\b", t):
            result["schedule_known"] = True
        if parsed.get("review") and re.search(r"\b(?:mi rut|mi correo|mi nombre|no es mi|de otra persona)\b", t) and not parsed["values"]:
            result["review"] = True
        for k, value in parsed["values"].items():
            values[k] = value
            requested.discard(k)
            if scope == "executive" and result["active"] and not result["blocked"] and not parsed.get("review"):
                client_data_refs[k] = ref
            else:
                client_data_refs.pop(k, None)
    result["values"] = values
    result["client_data_refs"] = client_data_refs
    result["missing"] = [k for k in ("nombre", "rut", "email", "phone") if k not in values]
    result["outstanding"] = sorted(requested.intersection(result["missing"]))
    result["schedule_pending"] = schedule_pending and not result["schedule_known"]
    return result


def data_question(context):
    """At most one combined question, excluding already requested fields."""
    if not context["active"] or context["blocked"] or context["review"] or "phone" in context["missing"]:
        return ""
    labels = {"nombre": "nombre completo", "rut": "RUT", "email": "correo electrónico"}
    missing = [labels[k] for k in context["missing"] if k in labels and k not in context["outstanding"]]
    if not missing:
        return ""
    joined = " y ".join(missing) if len(missing) <= 2 else ", ".join(missing[:-1]) + " y " + missing[-1]
    return "Para preparar tu orden de visita, ¿me podrías indicar tu " + joined + "?"


def matching_visit(db, lead, context):
    """Reconcile a real non-pilot document with the same lead and property."""
    if not context.get("active") or not context.get("first_evidence_at"):
        return None
    phone = context.get("values", {}).get("phone")
    if not phone:
        return None
    first = utc(context["first_evidence_at"])
    variants = [phone, phone[1:], phone[3:]]
    query = {
        "property_code": {"$in": [context["property_code"], int(context["property_code"])]},
        "phone": {"$in": variants}, "pilot_test": {"$ne": True},
        "status": {"$in": ["created", "sent", "opened", "otp_requested", "otp_verified", "signed"]},
        "created_at": {"$gte": first},
    }
    operation = lead_operation(lead)
    if operation:
        query["property_data.operacion"] = operation
    row = db["visitas"].find_one(query, {"visita_code": 1, "status": 1, "security.signed_hash": 1,
         "security.server_hmac": 1, "security.token_used": 1,
         "whatsapp_invitation.state": 1}, sort=[("created_at", -1)])
    if not row:
        return None
    sec = row.get("security") or {}
    status = row["status"]
    if status == "signed":
        milestone = "ORDEN_FIRMADA" if sec.get("signed_hash") and sec.get("server_hmac") and sec.get("token_used") is True else "ORDEN_FIRMA_POR_VERIFICAR"
    elif status in ("sent", "opened", "otp_requested", "otp_verified"):
        milestone = "ORDEN_ENVIADA"
    else:
        milestone = "ORDEN_GENERADA"
    return {"code": row.get("visita_code"), "milestone": milestone}
