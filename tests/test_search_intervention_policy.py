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
    assert result["not_before"] == (BASE + timedelta(minutes=16)).isoformat()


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


def test_budget_reply_resolves_only_budget_topic_not_other_requested_fields():
    rows = [turn(1, "customer", "Busco una casa"),
            turn(2, "human_agent", "¿Hasta cuánto puedes invertir y en qué sector?"),
            turn(3, "customer", "Hasta 97 millones")]
    ready = readiness()
    ready["criteria"]["max_price_clp"] = 97000000
    ready["criteria_evidence"] = {"max_price_clp": {"provider_message_id": "m3"}}
    result = decide_intervention(ready, rows, [], capture_start=BASE)
    assert result["question_memory"]["budget"]["status"] == "ANSWERED"
    assert result["question_memory"]["location"]["status"] == "PENDING"
    assert result["reason"] == "existing_question_unanswered"


def test_admin_alert_can_follow_evidence_backed_answer():
    rows = [turn(1, "customer", "Busco una casa"),
            turn(2, "human_agent", "¿Hasta cuánto puedes invertir?"),
            turn(3, "customer", "97 millones")]
    ready = readiness("READY_FOR_ADMIN_REVIEW")
    ready["criteria"]["max_price_clp"] = 97000000
    ready["criteria_evidence"] = {"max_price_clp": {"provider_message_id": "m3"}}
    result = decide_intervention(ready, rows, [], capture_start=BASE)
    assert result["decision"] == "ADMIN_ALERT_REVIEW"
    assert result["question_memory"]["budget"]["answer_ref"] == "m3"


def test_prior_question_is_not_repeated_even_when_later_request_exists():
    rows = [turn(0, "human_agent", "¿Cuál es tu presupuesto?"),
            turn(1, "customer", "Busco una casa")]
    result = decide(rows)
    assert result["reason"] == "existing_question_unanswered"


def test_business_wait_carries_over_weekend():
    friday = datetime(2026, 12, 4, 21, 55, tzinfo=timezone.utc)
    row = {"actor_type": "customer", "content": "Busco una casa",
           "provider_message_id": "m1", "timestamp": friday}
    result = decide_intervention(readiness(), [row], [], capture_start=friday)
    assert result["not_before"] == datetime(2026, 12, 7, 12, 10, tzinfo=timezone.utc).isoformat()


def test_select_question_by_missing_topic_not_old_draft():
    ready = readiness()
    ready["missing_fields"] = ["budget", "location"]
    ready["criteria"]["max_price_clp"] = 97000000
    result = decide_intervention(ready, [turn(1, "customer", "Busco una casa")], [], capture_start=BASE)
    assert result["question_topic"] == "location"
    assert "presupuesto" not in result["draft_question"]


def test_second_question_requires_verified_echo_and_answer_to_first():
    rows = [turn(1, "customer", "Busco una casa"),
            {**turn(2, "automation", "¿Hasta qué presupuesto te gustaría que busquemos?"),
             "source": "crm_search_clarification_api", "automatic": True,
             "provider_echo_message_id": "echo2"},
            turn(3, "customer", "Hasta 97 millones")]
    ready = readiness()
    ready["criteria"]["max_price_clp"] = 97000000
    ready["criteria_evidence"] = {"max_price_clp": {"provider_message_id": "m3"}}
    ready["missing_fields"] = ["location"]
    result = decide_intervention(ready, rows, [], capture_start=BASE)
    assert result["decision"] == "CLARIFICATION_REVIEW"
    assert result["previous_clarification_ref"] == "m2"
    assert result["latest_customer_ref"] == "m3"
    assert result["question_topic"] == "location"
    assert decide_intervention(ready, rows[:-1], [], capture_start=BASE)["decision"] == "HOLD"
    rows[1].pop("provider_echo_message_id")
    assert decide_intervention(ready, rows, [], capture_start=BASE)["decision"] == "HOLD"
