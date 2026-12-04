"""Canonical visit intent and prior-data projection, without outbound side effects.

Only current conversation and verified assigned-executive channel are read.
Do not infer identity from agent text or an ambiguous third-party reference.
"""
from datetime import timezone
import re

from .executive_semantics import intent, plain, ambiguous
from .visit_automation_evidence import client_reply, EMAIL, RUT
from .visit_automation_policy import client_fields, valid_client_field, utc


def visit_context(lead, *, session_id=None, now=None):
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
    turns = []
    for m in lead.get("messages") or []:
        if not isinstance(m, dict) or str(m.get("conversation_id") or "") != conversation:
            continue
        ts = utc(m.get("timestamp"))
        ref = m.get("provider_message_id") or m.get("message_id")
        if not ts or (now and ts > now) or not ref:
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
    requested = set()
    schedule_pending = False
    previous = ""
    for ts, ref, actor, scope, body in turns:
        t = plain(body)
        if actor != "customer":
            previous = body
            if "?" in body or re.search(r"\b(?:indicame|indiqueme|enviame|envie|necesito|datos|antecedentes)\b", t):
                for field, label in (("nombre", r"\bnombre(?: completo)?\b"), ("rut", r"\brut\b"), ("email", r"\b(?:correo|email|mail)\b")):
                    if re.search(label, t):
                        requested.add(field)
                if re.search(r"\b(?:horario|horarios|que dias|que dia)\b", t):
                    schedule_pending = True
            continue
        signal = intent(body, previous)
        previous = ""
        parsed = client_reply(body, evidence_id=ref, search_id=conversation, now=ts,
                              authenticated=True, requested_fields=requested, schedule_requested=schedule_pending)
        flags = parsed["flags"]
        if signal == "OPT_OUT" or flags.get("contact_allowed") is False:
            result["blocked"] = True
            result["active"] = False
        if (flags.get("status") == "cancelled" or signal in ("PROPERTY_DECLINED", "SEARCH_COMPLETED", "ASK_ALTERNATIVES", "SEARCH_UPDATED")
                or re.search(r"\b(?:no quiero (?:visitar|la visita)|cancel(?:a|ar|emos) la visita)\b", t)):
            result["active"] = False
        if flags.get("data_collection_declined") or flags.get("signature_mode") or flags.get("human_takeover"):
            result["blocked"] = True
        if signal == "ASK_VISIT" and not result["blocked"]:
            result.update(active=True, evidence_id=ref, source=scope)
        if parsed.get("preference_invalidated"):
            result["schedule_known"] = False
        if parsed.get("preference"):
            result["schedule_known"] = True
        if not ambiguous(body) and re.search(r"\b(?:me acomoda|puedo|tengo disponibilidad)\b", t) and re.search(r"\b(?:de )?lunes a viernes\b", t) and re.search(r"\bcualquier horario\b", t) and not re.search(r"\b(?:no|excepto|menos)\b", t):
            result["schedule_known"] = True
        if parsed.get("review") and re.search(r"\b(?:mi rut|mi correo|mi nombre|no es mi|de otra persona)\b", t):
            result["review"] = True
        for k, value in parsed["values"].items():
            values[k] = value
            requested.discard(k)
    result["values"] = values
    result["missing"] = [k for k in ("nombre", "rut", "email", "phone") if k not in values]
    result["outstanding"] = sorted(requested.intersection(result["missing"]))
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
