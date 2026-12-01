"""Conservative search intervention policy. No transport or CRM mutation."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from .executive_semantics import plain
from .business_calendar import add_business_minutes, next_business_slot_utc, is_business_time


def _utc(value):
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def _ref(m):
    return str(m.get("provider_message_id") or m.get("message_id") or "")


def _ack(body):
    return bool(re.fullmatch(r"(?:ok|perfecto|genial|super|excelente|bueno|muchas gracias|gracias|saludos|de nada|ok gracias|si gracias)[,!. ]*", body))


def _explicit_search(body):
    # "Busco para carnicería" or "este cumple" is a property-specific
    # qualification, not authority to initiate another search.
    if re.search(r"\b(?:esta|este|esa|ese)(?: (?:propiedad|casa|departamento|depto|local))?\b.{0,40}\b(?:cumple|sirve|interesa)\b", body):
        return False
    return bool(re.search(
        r"\b(?:otras? (?:opciones|alternativas|propiedades|casas|departamentos|locales)|"
        r"mas (?:opciones|alternativas|propiedades|casas|locales|sitios|departamentos)|"
        r"(?:tiene|tienes|tendran) (?:algo|alguna otra|alguno mas)|"
        r"(?:busco|buscando|busqueda de) (?:un[ao]? |algo |de )?(?:casa|depto|departamento|local|sitio|terreno|oficina|arriendo|arrendar|comprar|lugar)|"
        r"(?:busco|buscando) algo mas cerca)\b", body))


def _human_question(body, raw):
    return ("?" in raw or bool(re.search(
        r"\b(?:si me da|si me indica|me puede indicar|me puedes indicar|"
        r"indiqueme|indicame|cual es su presupuesto|que sector|cuantos dormitorios|"
        r"me comparte|me confirma|me confirmas)\b", body)))


def _promise_search(body):
    return bool(re.search(r"\b(?:ver[eé]|voy a (?:revisar|buscar|ver)|voy buscar|buscare|revisare)\b.{0,80}\b(?:alternativas|cartera|propiedades|opciones)\b", body))


def _material_signature(criteria):
    def canonical(v):
        if isinstance(v, str):
            return plain(v)
        if isinstance(v, list):
            return sorted({json.dumps(canonical(x), sort_keys=True, ensure_ascii=False) for x in v})
        if isinstance(v, dict):
            return {k: canonical(x) for k, x in sorted(v.items())}
        return v
    return hashlib.sha256(json.dumps(canonical(criteria), sort_keys=True, ensure_ascii=False).encode()).hexdigest()



# Topic recognition is deliberately conservative. An unparsed response
# does not resolve a question or authorize another one.
_TOPIC_PATTERNS = {
    "budget": r"\b(?:presupuesto|cuanto(?:s)? (?:puedes|puede|quieres|quiere|pensado|pagarias|pagaria)|hasta cuanto|tope|monto|invertir|precio maximo|valor maximo)\b",
    "location": r"\b(?:comuna|comunas|sector|sectores|barrio|zona|ubicacion|donde)\b",
    "property_type": r"\b(?:tipo de propiedad|casa o departamento|departamento o casa|que propiedad)\b",
    "operation": r"\b(?:comprar o arrendar|arrendar o comprar|compra o arriendo|venta o arriendo)\b",
    "bedrooms": r"\b(?:dormitorios?|piezas?|habitaciones?)\b",
    "requirements": r"\b(?:caracteristicas|requisitos|indispensable|imprescindible|necesidades)\b",
}
_TOPIC_FIELDS = {
    "budget": ("max_price_clp", "max_price_uf"),
    "location": ("comunas",),
    "property_type": ("property_type", "property_types"),
    "operation": ("operation",),
    "bedrooms": ("bedrooms", "min_bedrooms", "max_bedrooms"),
}
_TOPIC_QUESTIONS = {
    "budget": "¿Hasta qué presupuesto te gustaría que busquemos?",
    "location": "¿En qué comuna o sector te gustaría que busquemos?",
    "property_type": "¿Qué tipo de propiedad estás buscando?",
    "operation": "¿Estás buscando comprar o arrendar?",
}


def _question_memory(turns, criteria, evidence, request):
    """Track asked, answered and uncertain topics using canonical references.

    Only an evidence-linked, later customer answer resolves a topic. No
    arbitrary text, thanks, or unrelated response can resolve it.
    """
    memory = {}
    start = request[0] - timedelta(hours=24)
    for turn in turns:
        stamp, source, actor, ref, body, raw = turn
        if stamp < start or actor not in {"human_agent", "bot", "automation", "search_clarification"}:
            continue
        if not _human_question(body, raw):
            continue
        topics = [key for key, pattern in _TOPIC_PATTERNS.items() if re.search(pattern, body)]
        if not topics:
            if stamp < request[0]:
                continue  # A prior generic greeting/visit offer is not a search question.
            topics = ["unclassified"]
        for topic in topics:
            answers = []
            for field in _TOPIC_FIELDS.get(topic, ()):
                item = evidence.get(field) or {}
                answer_ref = str(item.get("provider_message_id") or item.get("message_id") or "")
                if field not in criteria or not answer_ref:
                    continue
                answers.extend(t for t in turns if t[2] == "customer"
                               and t[3] == answer_ref and t[0] > stamp)
            answer = max(answers, key=lambda t: t[0], default=None)
            memory[topic] = {"question_ref": ref, "source": source,
                             "asked_at": stamp.isoformat(),
                             "status": "ANSWERED" if answer else "PENDING",
                             "answer_ref": answer[3] if answer else None}
    return memory


def decide_intervention(readiness, executive_turns, office_turns, *,
                        visit_milestone=None, negotiation=False,
                        restricted=False, capture_start=None):
    """Determine review candidate, not authority to send. Never contact on backfill."""
    refs = set(readiness.get("customer_request_refs") or [])
    criteria = readiness.get("criteria") or {}
    decision = {"decision": "HOLD", "reason": "no_explicit_search",
                "request_ref": None, "criteria_signature": _material_signature(criteria),
                "execution_authorized": False}
    if restricted:
        return {**decision, "reason": "contact_restricted"}
    if visit_milestone in {"SOLICITADA", "COORDINADA_POR_CHAT", "LLEGADA_OBSERVADA"} or negotiation:
        return {**decision, "reason": "visit_or_negotiation"}
    cutoff = _utc(capture_start)
    # Clarification requires verified continuity. An internal review can
    # still identify a request in an independently captured office thread.
    turns = []
    for source, rows in (("EXECUTIVE", executive_turns), ("OFFICE", office_turns)):
        for m in rows or []:
            if not isinstance(m, dict):
                continue
            stamp, ref = _utc(m.get("timestamp")), _ref(m)
            if not stamp or not ref:
                continue
            if source == "EXECUTIVE" and cutoff and stamp < cutoff:
                continue
            actor = m.get("actor_type")
            if actor not in {"customer", "human_agent", "bot", "automation"}:
                continue
            raw = str(m.get("content") or "")
            # Only a verified echo of this specific automation may support
            # a second clarification. All other automation blocks intervention.
            if (source == "EXECUTIVE" and actor == "automation"
                    and m.get("source") == "crm_search_clarification_api"
                    and m.get("automatic") is True
                    and m.get("provider_message_id")
                    and m.get("provider_echo_message_id")):
                actor = "search_clarification"
            turns.append((stamp, source, actor, ref, plain(raw), raw))
    turns.sort(key=lambda t: t[0])
    requests = [t for t in turns if t[2] == "customer" and t[3] in refs and _explicit_search(t[4])]
    if not requests:
        return decision
    request = requests[-1]
    decision["request_ref"] = request[3]
    decision["request_at"] = request[0].isoformat()
    after = [t for t in turns if t[0] > request[0]]
    memory = _question_memory(turns, criteria, readiness.get("criteria_evidence") or {}, request)
    decision["question_memory"] = memory
    if any(t[2] in {"human_agent", "bot"} and
           re.search(r"https?://", t[5]) and
           re.search(r"\b(?:otra|otras|alternativa|opcion|opciones)\b", t[4]) for t in after):
        return {**decision, "reason": "alternatives_already_offered"}
    outbound = [t for t in after if t[2] in {"human_agent", "bot", "automation", "search_clarification"}]
    unresolved_questions = [item for item in memory.values()
                            if item["status"] == "PENDING"]
    if unresolved_questions:
        return {**decision, "reason": "existing_question_unanswered"}
    if readiness.get("status") == "READY_FOR_ADMIN_REVIEW":
        # A promise to search is a reason for internal assistance, not
        # another customer-facing message. Do not duplicate fulfilled work.
        answered_refs = {item["question_ref"] for item in memory.values() if item["status"] == "ANSWERED"}
        if outbound and not all(_promise_search(t[4]) or _ack(t[4]) or t[3] in answered_refs for t in outbound):
            return {**decision, "reason": "human_management_after_request"}
        return {**decision, "decision": "ADMIN_ALERT_REVIEW", "reason": "actionable_search"}
    if readiness.get("status") != "NEEDS_CLARIFICATION":
        return {**decision, "reason": "ambiguous_or_conflicting_criteria"}
    if not cutoff:
        return {**decision, "reason": "capture_continuity_unverified"}
    if request[1] != "EXECUTIVE":
        return {**decision, "reason": "office_request_needs_handoff_review"}
    prior_question = None
    if outbound:
        if any(t[2] != "search_clarification" for t in outbound):
            return {**decision, "reason": "human_or_bot_management_after_request"}
        prior_question = outbound[-1]
        resolved = [item for item in memory.values()
                    if item["question_ref"] == prior_question[3]
                    and item["status"] == "ANSWERED"]
        if not resolved:
            return {**decision, "reason": "clarification_reply_unverified"}
        # Only the actual evidenced reply may advance the sequence; a
        # later unrelated message is not a new authorization.
        reply_refs = {item["answer_ref"] for item in resolved}
        if turns[-1][3] not in reply_refs:
            return {**decision, "reason": "clarification_reply_not_latest"}
    missing = readiness.get("missing_fields")
    if missing is None:
        # Legacy callers lack structured fields; only a review candidate.
        drafts = readiness.get("draft_questions") or []
        question = drafts[0] if drafts else None
        topic = None
    else:
        topic = next((key for key in ("operation", "property_type", "location", "budget")
                      if key in missing and key not in memory
                      and not any(field in criteria for field in _TOPIC_FIELDS[key])), None)
        question = _TOPIC_QUESTIONS.get(topic)
    if not question:
        return {**decision, "reason": "no_useful_question"}
    # 15 Chilean business minutes from the last captured turn, not the
    # original request. A conversation still active resets the waiting time.
    anchor = turns[-1]
    if anchor[2] != "customer" or _ack(anchor[4]):
        return {**decision, "reason": "no_substantive_latest_customer_turn"}
    due = add_business_minutes(anchor[0], 15)
    if not is_business_time(due):
        due = next_business_slot_utc(due)
    return {**decision, "decision": "CLARIFICATION_REVIEW",
            "reason": "essential_criteria_missing",
            "draft_question": question, "question_topic": topic,
            "latest_customer_ref": anchor[3],
            "previous_clarification_ref": prior_question[3] if prior_question else None,
            "not_before": due.isoformat(),
            "expires_at": add_business_minutes(anchor[0], 600).isoformat()}
