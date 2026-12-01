from datetime import datetime, timedelta, timezone

from chatbot.search_intervention_policy import decide_intervention

BASE = datetime(2026, 11, 30, 14, tzinfo=timezone.utc)


def turn(i, actor, content):
    return {"provider_message_id": f"m{i}", "actor_type": actor,
            "timestamp": BASE + timedelta(minutes=i), "content": content}


def readiness(status="NEEDS_CLARIFICATION", **kwargs):
    return {"status": status, "criteria": {"property_type": "CASA"},
            "customer_request_refs": ["m1"],
            "draft_questions": ["¿Hasta qué presupuesto te gustaría buscar?",
                                "¿En qué comuna?"], **kwargs}


def decide(rows, status="NEEDS_CLARIFICATION", **kwargs):
    return decide_intervention(readiness(status), rows, [], capture_start=BASE, **kwargs)


def test_property_specific_qualification_does_not_trigger_search():
    for body in ["Busco para carnicería", "Este departamento cumple con todo, ¿se puede arrendar sin muebles?"]:
        result = decide([turn(1, "customer", body)])
        assert result["decision"] == "HOLD"


def test_executive_already_asked_customer_waits():
    result = decide([turn(1, "customer", "Busco arrendar"),
                     turn(2, "human_agent", "Si me da las características y el sector puedo buscar"),
                     turn(3, "customer", "Gracias")])
    assert result["reason"] == "existing_question_unanswered"


def test_one_question_only_and_review_not_send():
    result = decide([turn(1, "customer", "Busco una casa")])
    assert result["decision"] == "CLARIFICATION_REVIEW"
    assert result["draft_question"] == readiness()["draft_questions"][0]
    assert result["execution_authorized"] is False
    assert result["not_before"] == (BASE + timedelta(minutes=31)).isoformat()


def test_admin_can_help_if_executive_promised_search():
    rows = [turn(1, "customer", "¿Tiene otras alternativas?"),
            turn(2, "human_agent", "Voy a revisar en mi cartera y le comento"),
            turn(3, "customer", "Gracias")]
    assert decide(rows, "READY_FOR_ADMIN_REVIEW")["decision"] == "ADMIN_ALERT_REVIEW"
    assert decide(rows)["decision"] == "HOLD"


def test_alternatives_already_sent_no_duplicate():
    rows = [turn(1, "customer", "Busco una casa"),
            turn(2, "human_agent", "Le envío otra opción https://procasa.cl/123")]
    assert decide(rows, "READY_FOR_ADMIN_REVIEW")["reason"] == "alternatives_already_offered"


def test_visit_and_restrictions_override_search():
    rows = [turn(1, "customer", "Busco una casa")]
    assert decide(rows, visit_milestone="SOLICITADA")["reason"] == "visit_or_negotiation"
    assert decide(rows, restricted=True)["reason"] == "contact_restricted"


def test_missing_continuity_blocks_customer_question():
    result = decide_intervention(readiness(), [turn(1, "customer", "Busco una casa")], [])
    assert result["reason"] == "capture_continuity_unverified"


def test_criteria_signature_is_stable_for_list_reordering():
    a = readiness()
    b = readiness()
    a["criteria"] = {"comunas": ["Maipú", "Pudahuel"]}
    b["criteria"] = {"comunas": ["Pudahuel", "Maipu"]}
    rows = [turn(1, "customer", "Busco una casa")]
    assert decide_intervention(a, rows, [])["criteria_signature"] == decide_intervention(b, rows, [])["criteria_signature"]
