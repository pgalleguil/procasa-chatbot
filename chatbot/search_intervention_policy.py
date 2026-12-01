"""Conservative search intervention policy. No transport or CRM mutation."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone

from .executive_semantics import plain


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
            turns.append((stamp, source, actor, ref, plain(raw), raw))
    turns.sort(key=lambda t: t[0])
    requests = [t for t in turns if t[2] == "customer" and t[3] in refs and _explicit_search(t[4])]
    if not requests:
        return decision
    request = requests[-1]
    decision["request_ref"] = request[3]
    decision["request_at"] = request[0].isoformat()
    after = [t for t in turns if t[0] > request[0]]
    if any(t[2] in {"human_agent", "bot"} and
           re.search(r"https?://", t[5]) and
           re.search(r"\b(?:otra|otras|alternativa|opcion|opciones)\b", t[4]) for t in after):
        return {**decision, "reason": "alternatives_already_offered"}
    # A later question from either sales channel must be answered by a
    # substantive customer message, not an acknowledgment.
    outbound = [t for t in after if t[2] in {"human_agent", "bot", "automation"}]
    for question in reversed(outbound):
        if _human_question(question[4], question[5]):
            if not any(t[2] == "customer" and t[0] > question[0] and not _ack(t[4])
                       for t in after):
                return {**decision, "reason": "existing_question_unanswered"}
            break
    if readiness.get("status") == "READY_FOR_ADMIN_REVIEW":
        # A promise to search is a reason for internal assistance, not
        # another customer-facing message. Do not duplicate fulfilled work.
        if outbound and not all(_promise_search(t[4]) or _ack(t[4]) for t in outbound):
            return {**decision, "reason": "human_management_after_request"}
        return {**decision, "decision": "ADMIN_ALERT_REVIEW", "reason": "actionable_search"}
    if readiness.get("status") != "NEEDS_CLARIFICATION":
        return {**decision, "reason": "ambiguous_or_conflicting_criteria"}
    if not cutoff:
        return {**decision, "reason": "capture_continuity_unverified"}
    if request[1] != "EXECUTIVE":
        return {**decision, "reason": "office_request_needs_handoff_review"}
    if outbound:
        return {**decision, "reason": "human_or_bot_management_after_request"}
    if not readiness.get("draft_questions"):
        return {**decision, "reason": "no_useful_question"}
    # One question per candidate. Recompute only after a substantive reply.
    return {**decision, "decision": "CLARIFICATION_REVIEW",
            "reason": "essential_criteria_missing",
            "draft_question": readiness["draft_questions"][0],
            "not_before": (request[0] + timedelta(minutes=30)).isoformat(),
            "expires_at": (request[0] + timedelta(hours=24)).isoformat()}
