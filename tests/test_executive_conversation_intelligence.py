"""Regression tests for executive hybrid commercial classification.

Pure tests: no live DeepSeek, WaSender, CRM writes, or external HTTP.
"""
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from bson import ObjectId

from chatbot.executive_conversation_intelligence import (
    VERSION, _safe, classify_hybrid, rule_intent,
)
from chatbot import executive_intelligence_worker as worker


def turn(actor, text, msg_id="m1", *, cycle="cycle-A", session="133286", owner="69796bc4bbebf240378eb739"):
    return {
        "actor_type": actor, "content": text,
        "channel": "executive_whatsapp",
        "message_id": msg_id, "provider_message_id": msg_id,
        "timestamp": "2026-11-16T16:20:00+00:00" if actor == "human_agent" else "2026-11-16T16:21:00+00:00",
        "assignment_cycle_id": cycle,
        "assigned_executive_id": owner,
        "wasender_session_id": session,
    }


@pytest.mark.parametrize("message,expected", [
    ("No me escriban más", "OPT_OUT"),
    ("Quiero que me den de baja", "OPT_OUT"),
    ("Ya encontré una casa", "SEARCH_COMPLETED"),
    ("Ya arrendé un departamento", "SEARCH_COMPLETED"),
    ("Esa propiedad no me interesa", "PROPERTY_DECLINED"),
    ("No puedo visitar mañana", "NO_SIGNAL"),
    ("Quiero agendar una visita", "ASK_VISIT"),
    ("Quiero hablar con un ejecutivo", "ASK_CONTACT"),
    ("Mi oferta sería 2.700 UF", "GIVE_OFFER"),
    ("Ahora busco en Peñaflor", "ASK_ALTERNATIVES"),
    ("¿Cuánto cuesta?", "ASK_INFO"),
    ("Me interesa", "INTERESTED"),
])
def test_rules_distinguish_semantics(message, expected):
    assert rule_intent(message) == expected


def test_opt_out_not_equivalent_to_completed_search_or_property_decline():
    summaries = {}
    for text in ("No me escriban más", "Ya encontré una casa", "Esa propiedad no me interesa"):
        summaries[text] = classify_hybrid([turn("customer", text)], llm_enabled=False)
    assert summaries["No me escriban más"]["campaign"]["reason"] == "explicit_opt_out"
    assert summaries["Ya encontré una casa"]["campaign"]["reason"] == "search_completed"
    assert summaries["Esa propiedad no me interesa"]["campaign"]["reason"] is None
    assert all(not x["campaign"]["enforced"] for x in summaries.values())
    assert all(x["needs_review"] for x in list(summaries.values())[:2])


def test_hybrid_extracts_only_customer_supported_search_and_visits():
    calls = []
    def model(messages, previous):
        calls.append(messages)
        return {
            "intent": "ASK_VISIT", "confidence": .92, "needs_review": False,
            "search": {
                "operation": "ARRIENDO", "property_type": "DEPARTAMENTO",
                "comunas": ["Maipú", "Las Condes"],
                "max_price_uf": 20, "bedrooms": 2,
            }
        }
    messages = [
        turn("human_agent", "Tengo departamentos en Las Condes; agendemos una visita", "agent-1"),
        turn("customer", "Busco arriendo en Maipú, departamento de 2 dormitorios, hasta 20 UF.", "customer-1"),
    ]
    result = classify_hybrid(messages, llm_enabled=True, propose=model)
    assert calls and len(calls) == 1
    assert result["intent"] == "SEARCH_UPDATED"
    assert result["executive_management"]["case_type"] == "REQUISITOS_ACTUALIZADOS"
    assert result["executive_management"]["next_step_hint"] == "ACTUALIZAR_BUSQUEDA"
    assert "suggested_priority" not in result
    assert result["needs_review"]  # model-only visit requires human review
    assert result["search"] == {
        "operation": "ARRIENDO", "property_type": "DEPARTAMENTO",
        "comunas": ["Maipú"], "max_price_uf": 20, "bedrooms": 2,
    }
    assert result["contact"]["customer_responded"] is True
    assert result["campaign"]["enforced"] is False


def test_outgoing_cannot_create_customer_intent_or_count_as_reply():
    messages = [
        turn("customer", "Hola", "before-agent"),
        turn("human_agent", "No le enviaré más mensajes. Ya compró un departamento.", "out"),
    ]
    messages[0]["timestamp"] = "2026-11-16T16:19:00+00:00"
    summary = classify_hybrid(messages, llm_enabled=False)
    assert summary["intent"] == "NO_SIGNAL"
    assert summary["contact"]["customer_responded"] is False
    assert summary["contact"]["awaiting"] == "CUSTOMER"
    assert summary["contact"]["agent_contacted"] is True


def test_previous_customer_intent_retained_without_reanalysis():
    customer = turn("customer", "¿Cuánto cuesta?", "user-1")
    prior = {"summary": {
        "intent": "ASK_INFO", "last_customer_message_id": "user-1",
        "search": {"comunas": ["Maipú"]},
    }}
    def prohibited(*args):
        raise AssertionError("same customer should not cause another model call")
    summary = classify_hybrid(
        [customer, turn("human_agent", "Le envío detalles", "agent-2")],
        previous=prior, llm_enabled=True, propose=prohibited,
    )
    assert summary["intent"] == "ASK_INFO"
    assert summary["search"]["comunas"] == ["Maipú"]


def test_provider_failure_fails_to_rules_and_never_stops_campaign_automatically(caplog):
    def failing(*_):
        raise RuntimeError("private-payload-sentinel")
    summary = classify_hybrid(
        [turn("customer", "Ya encontré una casa")],
        llm_enabled=True, propose=failing,
    )
    assert summary["intent"] == "SEARCH_COMPLETED"
    assert summary["source"] == "rules_fallback"
    assert summary["needs_review"] is True
    assert "private-payload-sentinel" not in caplog.text


def test_pii_scrubbed_before_model_prompt():
    text = "llámame +56983219804, email ejemplo@test.cl, rut 12.345.678-9"
    safe = _safe(text)
    assert "983219804" not in safe
    assert "ejemplo@test.cl" not in safe
    assert "12.345.678-9" not in safe


def test_low_confidence_model_cannot_invent_global_opt_out():
    summary = classify_hybrid(
        [turn("customer", "Por ahora prefiero esperar")],
        llm_enabled=True,
        propose=lambda *args: {
            "intent": "OPT_OUT", "confidence": .9, "needs_review": False,
            "search": {},
        },
    )
    assert summary["intent"] == "NO_SIGNAL"
    assert summary["campaign"]["reason"] is None


@pytest.fixture(autouse=True)
def capture_config(monkeypatch):
    monkeypatch.setenv("PROCASA_WASENDER_TEST_AGENT", '{"session_id":133286,"webhook_secret":"synthetic-secret-123","api_token":"synthetic-token-123","capture_enabled":true}')


class Cursor(list):
    def limit(self, n):
        return self[:n]


class FakeUsers:
    def find(self, query, projection):
        return Cursor([{"_id": ObjectId("69796bc4bbebf240378eb739"), "nombre": "Test Agent"}])
    def find_one(self, query, projection):
        if query.get("is_active") is True and "133286" in query["wasender.session_id"]["$in"]:
            return {"_id": query["_id"]}
        return None


class FakeLeads:
    def __init__(self):
        self.writes = []
    def find_one(self, selector, projection=None):
        # This synthetic classification fixture contains no office transcript.
        return {}
    def update_one(self, selector, mutation):
        self.writes.append((selector, mutation))
        return SimpleNamespace(modified_count=1)


def fake_doc():
    owner = "69796bc4bbebf240378eb739"
    return {
        "_id": ObjectId("690e13577fb5678251136b01"),
        "lifecycle": {
            "assigned_to_user_id": owner,
            "current_assignment_cycle_id": "cycle-A",
        },
        "commercial_intelligence": {
            "pending": True, "pending_message_id": "uuid-1",
            "pending_cycle_id": "cycle-A",
            "pending_session_id": "133286",
            "pending_source": "executive_whatsapp",
        },
        "messages": [
            turn("human_agent", "Buen día", "outgoing"),
            turn("customer", "Quiero agendar una visita", "incoming"),
        ],
    }


def test_worker_interprets_only_current_authorized_cycle(monkeypatch):
    cycle = {"assignment_cycle_id": "cycle-A",
             "assigned_to_user_id": "69796bc4bbebf240378eb739",
             "cycle_status": "active", "unassigned_at": None}
    monkeypatch.setattr(worker, "active_assignment_cycle", lambda db, lead_id: cycle)
    db = {"usuarios": FakeUsers(), "leads": FakeLeads()}
    assert worker.process_claimed(db, fake_doc(), llm_enabled=False) == "ready"
    selector, mutation = db["leads"].writes[0]
    assert selector["commercial_intelligence.pending_message_id"] == "uuid-1"
    assert mutation["$set"]["commercial_intelligence.summary"]["intent"] == "ASK_VISIT"
    assert mutation["$set"]["commercial_intelligence.summary"]["contact"]["customer_responded"]
    assert mutation["$set"]["commercial_intelligence.summary"]["campaign"]["enforced"] is False


def test_worker_refuses_mismatched_owner_and_never_classifies(monkeypatch):
    cycle = {"assignment_cycle_id": "cycle-A",
             "assigned_to_user_id": "DIFFERENT_OWNER",
             "cycle_status": "active", "unassigned_at": None}
    monkeypatch.setattr(worker, "active_assignment_cycle", lambda db, lead_id: cycle)
    db = {"usuarios": FakeUsers(), "leads": FakeLeads()}
    assert worker.process_claimed(db, fake_doc(), llm_enabled=False) == "stale_assignment"
    assert "commercial_intelligence.summary" not in db["leads"].writes[0][1]["$set"]


def test_worker_filters_old_cycle_messages(monkeypatch):
    cycle = {"assignment_cycle_id": "cycle-A",
             "assigned_to_user_id": "69796bc4bbebf240378eb739",
             "cycle_status": "active", "unassigned_at": None}
    monkeypatch.setattr(worker, "active_assignment_cycle", lambda db, lead_id: cycle)
    doc = fake_doc()
    doc["messages"].append(turn("customer", "No me escriban más", "OLD", cycle="cycle-OLD"))
    db = {"usuarios": FakeUsers(), "leads": FakeLeads()}
    assert worker.process_claimed(db, doc, llm_enabled=False) == "ready"
    summary = db["leads"].writes[0][1]["$set"]["commercial_intelligence.summary"]
    assert summary["intent"] == "ASK_VISIT"

@pytest.mark.parametrize("message,case_type,action", [
    ("Quiero agendar una visita", "VISITA_SOLICITADA", "COORDINAR_VISITA"),
    ("¿Me pueden llamar?", "CONTACTO_SOLICITADO", "CONTACTAR_CLIENTE"),
    ("Quiero presentar una oferta", "OFERTA_PROPUESTA", "REVISAR_OFERTA"),
    ("Me interesa", "INTERES_EXPRESADO", "DAR_SEGUIMIENTO"),
    ("Esa propiedad no me interesa", "PROPIEDAD_DESCARTADA", "ACTUALIZAR_PREFERENCIAS"),
    ("Quiero vender mi casa", "CAPTACION_VENTA", "GESTIONAR_CAPTACION_VENTA"),
    ("Ya encontré una casa", "BUSQUEDA_FINALIZADA", "REVISAR_CIERRE_BUSQUEDA"),
    ("No me escriban más", "BAJA_COMUNICACIONES", "RESPETAR_RESTRICCION_CONTACTO"),
])
def test_executive_cases_are_commercial_not_chatbot_temperature(message, case_type, action):
    result = classify_hybrid([turn("customer", message)], llm_enabled=False)
    assert result["executive_management"]["case_type"] == case_type
    assert result["executive_management"]["next_step_hint"] == action
    assert result["executive_management"]["formal_crm_result"] is False
    assert "suggested_priority" not in result
    assert not ({"lead_temperature", "lead_temperature_effective", "temperature_at_assignment"} & set(result))


def test_executive_case_is_not_affected_by_prior_chatbot_hot_or_cold():
    message = turn("customer", "Quiero agendar una visita", "fresh")
    for temperature in ("HOT", "COLD", "NORMAL"):
        prior = {"lead_temperature_effective": temperature, "temperature_at_assignment": temperature}
        result = classify_hybrid([message], prior, llm_enabled=False)
        assert result["executive_management"]["case_type"] == "VISITA_SOLICITADA"
        assert result["executive_management"]["next_step_hint"] == "COORDINAR_VISITA"
        assert "suggested_priority" not in result
        assert prior == {"lead_temperature_effective": temperature, "temperature_at_assignment": temperature}


def test_executive_new_summary_does_not_retain_old_temperature_suggestion():
    old = {"summary": {"intent": "ASK_VISIT", "suggested_priority": "HOT",
                       "latest_important_request": {"intent": "ASK_VISIT",
                           "provider_message_id": "old", "timestamp": "2026-11-16T16:21:00+00:00",
                           "executive_message_after_request": False,
                           "fulfillment": "UNKNOWN"}}}
    summary = classify_hybrid([turn("customer", "Hola", "fresh")], old, llm_enabled=False)
    assert "suggested_priority" not in summary
    assert summary["executive_management"]["case_type"] == "SIN_SENAL_CLARA"
    assert summary["executive_management"]["next_step_hint"] == "COORDINAR_VISITA"
    assert summary["executive_management"]["pending_customer_request"]



def test_reply_to_automatic_followup_does_not_accept_stale_visit():
    human = turn("human_agent", "¿Quiere agendar una visita?", "human")
    automated = turn("automation", "¿Continúa buscando propiedad?", "auto")
    automated.update(source="crm_exec_silence_api", automatic=True,
                     timestamp="2026-11-16T17:00:00+00:00")
    customer = turn("customer", "Sí, gracias", "reply")
    customer["timestamp"] = "2026-11-16T17:02:00+00:00"
    result = classify_hybrid([human, automated, customer], llm_enabled=False)
    assert result["intent"] != "ASK_VISIT"
    assert result["contact"]["awaiting"] == "EXECUTIVE"
    assert result["contact"]["window_agent_messages"] == 1
    assert result["contact"]["window_customer_messages"] == 1


def test_automatic_followup_never_counts_as_human_management():
    automated = turn("automation", "¿Continúa buscando propiedad?", "auto")
    automated.update(source="crm_exec_silence_api", automatic=True)
    result = classify_hybrid([automated], llm_enabled=False)
    assert result["contact"]["agent_contacted"] is False
    assert result["contact"]["window_agent_messages"] == 0
    assert result["contact"]["last_actor"] == "automation"
    assert result["contact"]["formal_crm_management"] is False


@pytest.mark.parametrize("message,expected", [
    ("En cuanto está la parcela", "ASK_INFO"),
    ("Estoy en búsqueda de un departamento de 1-2 dormitorios", "SEARCH_UPDATED"),
    ("Consulta tienes en tu cartera más locales, sitios, casas con posibilidad de arriendo comercial", "ASK_ALTERNATIVES"),
    ("Si puedes mándame más info", "ASK_INFO"),
])
def test_real_colloquial_commercial_signals(message, expected):
    assert rule_intent(message) == expected


def test_acknowledgement_does_not_erase_previous_commercial_request():
    ask = turn("customer", "En cuanto está la parcela", "ask")
    ack = turn("customer", "Muchas gracias", "ack")
    ack["timestamp"] = "2026-11-16T16:22:00+00:00"
    result = classify_hybrid([turn("human_agent", "Hola", "hello"), ask, ack], llm_enabled=False)
    assert result["intent"] == "ASK_INFO"
    assert result["intent_evidence_provider_ids"] == ["ask"]
    assert result["last_customer_message_id"] == "ack"


def test_funnel_office_information_not_executive_response():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    office = [{"actor_type": "customer", "role": "user", "message_id": "office",
               "timestamp": "2026-11-16T15:00:00+00:00",
               "content": "Tengo un estudio de diseño donde trabajamos con corte láser y carpintería."}]
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "agent")], office, [], {})
    assert result["contact_state"] == "CONTACTADO_SIN_RESPUESTA"
    assert result["commercial_situation"] == "REQUISITOS_TECNICOS"
    assert result["responsible_review"] == "REVISAR_EJECUTIVO"
    assert result["evidence"][0]["source"] == "OFFICE"
    assert result["reporting_only"] is True


def test_funnel_ack_and_promise_are_not_delivery():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    customer = turn("customer", "Me encuentro en búsqueda de un local comercial", "need")
    promise = turn("human_agent", "Voy buscar alternativas y se las envío", "promise")
    promise["timestamp"] = "2026-11-16T16:22:00+00:00"
    ack = turn("customer", "Genial muchas gracias", "ack")
    ack["timestamp"] = "2026-11-16T16:23:00+00:00"
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello"), customer, promise, ack], [], [], {})
    assert result["commercial_situation"] == "GESTION_PROMETIDA_POR_VERIFICAR"
    assert result["contact_state"] == "RESPONDIO_EJECUTIVO"
    assert result["promise_evidence"] == "promise"


def test_funnel_restrictions_and_capture_epoch():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    customer = turn("customer", "Solo estaba mirando. No estaré en condiciones de ahorrar por el próximo año", "defer")
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello"), customer], [], [], {})
    assert result["commercial_situation"] == "BUSQUEDA_POSTERGADA"
    assert result["responsible_review"] == "NO_INSISTIR"
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello"), customer], [], [], {},
                                        capture_start="2026-11-17T00:00:00+00:00")
    assert result["contact_state"] == "SIN_CONTACTO_VERIFICADO"
    assert result["capture_scope"] == "VERIFIED_EPOCH"
    assert not result["evidence"]


def test_funnel_never_interprets_agent_claim_as_customer_intent():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    result = commercial_funnel_snapshot([turn("human_agent", "El cliente ya compró una casa", "hello")], [], [], {})
    assert result["commercial_situation"] == "CONTACTADO_SIN_RESPUESTA"
    assert not result["evidence"]


@pytest.mark.parametrize("message,expected", [
    ("Donde se encuentra el galpón?", "ASK_INFO"),
    ("Aceptan subsidio", "ASK_INFO"),
    ("Que otros requisitos son", "ASK_INFO"),
    ("Yo viajo el miércoles a Viña, para coordinar verlo", "ASK_VISIT"),
    ("Me encantaría visitarlo de estar disponible", "ASK_VISIT"),
])
def test_more_real_commercial_intents(message, expected):
    assert rule_intent(message) == expected


def test_funnel_hot_reply_before_first_human_message_is_a_reply():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    auto = dict(turn("human_agent", "Hola, soy su asesora", "hot"),
                actor_type="automation", automatic=True, source="crm_hot_auto_api",
                provider_echo_message_id="echo")
    client = turn("customer", "Aceptan subsidio", "reply")
    human = turn("human_agent", "Sí, se acepta", "answer")
    human["timestamp"] = "2026-11-16T16:22:00+00:00"
    result = commercial_funnel_snapshot([auto, client, human], [], [], {})
    assert result["contact_state"] == "RESPONDIO_EJECUTIVO"
    assert result["commercial_situation"] == "CONSULTA_RESPONDIDA_POR_CHAT"
    assert result["information_answered"][0]["topic"] == "SUBSIDIO"
    assert result["reporting_only"] is True


def test_funnel_portal_rental_demand_mismatch_and_naive_bson_capture():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    portal = {"actor_type": "customer", "role": "user", "source_event_id": "event",
              "timestamp": "2026-11-16T15:00:00+00:00",
              "content": "[Proppit] Tipo de operación: Alquiler - Departamento - Presupuesto: $450.000 [Mensaje del cliente] Quiero información"}
    human = turn("human_agent", "Te comparto el departamento en venta", "agent")
    result = commercial_funnel_snapshot([human], [], [portal], {}, capture_start=datetime(2026, 11, 16, 14))
    assert result["capture_scope"] == "VERIFIED_EPOCH"
    assert result["commercial_situation"] == "OPERACION_NO_COMPATIBLE"
    assert result["portal_operation_mismatch"] is True
    assert result["responsible_review"] == "REVISAR_EJECUTIVO"


def test_funnel_visit_coordination_and_arrival_are_not_sale():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    ask = turn("customer", "Podemos agendar visita?", "ask")
    confirmed = turn("human_agent", "Confirmado a las 17.30", "confirmed")
    confirmed["timestamp"] = "2026-11-16T16:22:00+00:00"
    at1 = turn("human_agent", "Ya llegué", "at1")
    at1["timestamp"] = "2026-11-16T17:29:00+00:00"
    at2 = turn("customer", "Llegué", "at2")
    at2["timestamp"] = "2026-11-16T17:31:00+00:00"
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello"), ask, confirmed, at1, at2], [], [], {})
    assert result["visit_milestone"] == "LLEGADA_OBSERVADA"
    assert "at2" in result["visit_evidence_refs"]
    assert result["reporting_only"] is True


def test_funnel_price_answer_is_not_pending():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    ask = turn("customer", "En cuanto está la parcela", "ask")
    answer = turn("human_agent", "Buenas tardes, el arriendo de la parcela es 2.900.792", "answer")
    answer["timestamp"] = "2026-11-16T16:22:00+00:00"
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello"), ask, answer], [], [], {})
    assert result["commercial_situation"] == "CONSULTA_RESPONDIDA_POR_CHAT"
    assert result["information_answered"][0]["answer_ref"] == "answer"
    assert result["responsible_review"] == "CLIENTE_O_SEGUIMIENTO"
    assert not result["information_unresolved"]


def test_funnel_partial_answer_does_not_resolve_transport():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    ask = turn("customer", "Dónde se encuentra? El galpón cuáles son los metros o micros que se encuentran cerca?", "ask")
    answer = turn("human_agent", "Se encuentra en la comuna de La Pintana, como referencia avenida Gabriela y acceso sur", "answer")
    answer["timestamp"] = "2026-11-16T16:22:00+00:00"
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello"), ask, answer], [], [], {})
    assert result["commercial_situation"] == "INFORMACION_PARCIAL"
    assert [x["topic"] for x in result["information_answered"]] == ["UBICACION"]
    assert [x["topic"] for x in result["information_unresolved"]] == ["TRANSPORTE"]


def test_funnel_pending_documentation_is_not_resolved_by_property_link():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    ask = turn("customer", "Qué otros requisitos son", "ask")
    promise = turn("human_agent", "Se los envío cuando llegue a mi casa", "promise")
    promise["timestamp"] = "2026-11-16T16:22:00+00:00"
    link = turn("human_agent", "https://www.procasa.cl/1234", "link")
    link["timestamp"] = "2026-11-16T16:23:00+00:00"
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello"), ask, promise, link], [], [], {})
    assert result["commercial_situation"] == "GESTION_PROMETIDA_POR_VERIFICAR"
    assert result["information_unresolved"][0]["topic"] == "DOCUMENTACION"


def test_funnel_inventory_gap_is_not_client_silence():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    ask = turn("customer", "Estoy en búsqueda de un departamento de 1-2 dormitorios", "ask")
    answer = turn("human_agent", "No tengo en estos momentos, lo siento", "answer")
    answer["timestamp"] = "2026-11-16T16:22:00+00:00"
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello"), ask, answer], [], [], {})
    assert result["commercial_situation"] == "ALTERNATIVAS_SIN_INVENTARIO_CONFIRMADO"
    assert result["responsible_review"] == "REVISAR_EJECUTIVO"


def test_funnel_post_visit_negotiation_is_not_old_pending_visit():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    ask = turn("customer", "Podemos agendar visita?", "ask")
    confirmed = turn("human_agent", "Confirmado a las 17.30", "confirmed")
    confirmed["timestamp"] = "2026-11-16T16:22:00+00:00"
    at1 = turn("human_agent", "Ya llegué", "at1")
    at1["timestamp"] = "2026-11-16T17:29:00+00:00"
    at2 = turn("customer", "Llegué", "at2")
    at2["timestamp"] = "2026-11-16T17:31:00+00:00"
    objection = turn("customer", "La verdad eso me complicó porque en otros lados no se paga ese concepto", "objection")
    objection["timestamp"] = "2026-11-16T18:30:00+00:00"
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello"), ask, confirmed, at1, at2, objection], [], [], {})
    assert result["commercial_situation"] == "NEGOCIACION_POST_VISITA"
    assert result["visit_milestone"] == "LLEGADA_OBSERVADA"
    assert result["post_visit_negotiation"] is True
    assert result["reporting_only"] is True


def test_action_plan_preserves_office_visit_and_pending_documentation():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    office = [
        {"actor_type": "bot", "role": "assistant", "message_id": "bot",
         "timestamp": "2026-11-16T15:00:00+00:00",
         "content": "¿Qué día o rango horario te acomoda para visitarla?"},
        {"actor_type": "customer", "role": "user", "message_id": "visit",
         "timestamp": "2026-11-16T15:01:00+00:00",
         "content": "martes por la mañana"},
    ]
    ask = turn("customer", "Qué otros requisitos son", "ask")
    promise = turn("human_agent", "Se los envío cuando llegue a mi casa", "promise")
    promise["timestamp"] = "2026-11-16T16:22:00+00:00"
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello"), ask, promise], office, [], {})
    actions = {x["action"]: x for x in result["action_candidates"]}
    assert result["visit_milestone"] == "SOLICITADA"
    assert actions["COORDINAR_VISITA"]["evidence_refs"] == ["visit"]
    assert actions["RESPONDER_CONSULTA"]["topic"] == "DOCUMENTACION"
    assert actions["RESPONDER_CONSULTA"]["reminder_business_minutes"] == 15
    assert actions["RESPONDER_CONSULTA"]["fallback_review_business_minutes"] == 30
    assert not any(x["execution_authorized"] for x in actions.values())


def test_action_plan_manual_effective_contact_requires_verification():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello")], [], [], {},
                                        crm_contact_result={"event_ref": "event", "result": "EFFECTIVE_CONTACT"})
    assert result["contact_state"] == "CONTACTADO_SIN_RESPUESTA"
    assert [x["action"] for x in result["action_candidates"]] == ["VERIFICAR_CONTACTO_DECLARADO"]


def test_action_plan_preserves_separate_portal_budgets():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    portal = {"actor_type": "customer", "role": "user", "source_event_id": "event",
              "timestamp": "2026-11-16T15:00:00+00:00",
              "content": "[Proppit] - Tipo de operación: Venta - Casa - Presupuesto: $148.000.000 - $184.600.000 - Info relevante: 3-5 dormitorios - Departamento - Presupuesto: $95.000.000 / UF2.000 - Info relevante: 2-3 dormitorios - Ubicaciones: Santiago [Mensaje del cliente] Me gustaría recibir más información acerca de esta propiedad"}
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello")], [], [portal], {})
    assert result["need_signal"] == "ASK_INFO"
    demands = result["portal_demand_evidence"]
    assert len(demands) == 2
    assert demands[0]["property_type"] == "Casa"
    assert "$184.600.000" in demands[0]["budget_text"]
    assert demands[1]["property_type"] == "Departamento"
    assert "$95.000.000" in demands[1]["budget_text"]
    assert not any(d["verified_for_search"] for d in demands)


def test_action_plan_opt_out_does_not_propose_new_customer_contact():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    stop = turn("customer", "No me escriban más", "stop")
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello"), stop], [], [], {})
    assert result["commercial_situation"] == "BAJA_COMUNICACIONES"
    assert [a["action"] for a in result["action_candidates"]] == ["NO_INSISTIR"]


def test_temporary_rejection_not_overridden_by_stale_property_decline():
    from chatbot.executive_conversation_intelligence import commercial_funnel_snapshot
    customer = turn("customer", "Hola, por el momento no", "reply")
    result = commercial_funnel_snapshot([turn("human_agent", "Hola", "hello"), customer], [], [], {"intent": "PROPERTY_DECLINED"})
    assert result["commercial_situation"] == "CONTACTO_RECHAZADO"


def test_v5_search_ready_uses_only_evidenced_criteria():
    from chatbot.executive_conversation_intelligence import _search_action_readiness
    summary = {"search": {"operation": "VENTA", "comunas": ["Maipú"],
                           "property_types": ["CASA"], "max_price_clp": 97000000,
                           "bedrooms": 4},
               "field_evidence": {"DEMAND": {
                   "operation": {"source": "original_listing"},
                   **{key: {"status": "confirmed", "provider_message_id": key}
                      for key in ("comunas", "property_types", "max_price_clp")}
               }}}
    result = _search_action_readiness(summary, [(None, "EXECUTIVE", "SEARCH_UPDATED", "m1")])
    assert result["status"] == "READY_FOR_ADMIN_REVIEW"
    assert result["criteria"]["max_price_clp"] == 97000000
    assert "bedrooms" not in result["criteria"]
    assert result["operation_from_original_listing"]
    assert result["draft_questions"] == []
    assert result["execution_authorized"] is False


def test_v5_search_incomplete_prioritizes_at_most_two_questions():
    from chatbot.executive_conversation_intelligence import _search_action_readiness
    result = _search_action_readiness({}, [(None, "OFFICE", "ASK_ALTERNATIVES", "m1")])
    assert result["status"] == "NEEDS_CLARIFICATION"
    assert len(result["draft_questions"]) == 2
    assert set(result["missing_fields"]) == {"operation", "location", "property_type", "budget"}
    assert result["execution_authorized"] is False


def test_v5_portal_only_or_operation_conflict_does_not_draft_outreach():
    from chatbot.executive_conversation_intelligence import _search_action_readiness
    for obs, mismatch in [
        ([(None, "PORTAL", "CRITERIOS_PORTAL", "p1")], False),
        ([(None, "EXECUTIVE", "SEARCH_UPDATED", "m1")], True),
    ]:
        result = _search_action_readiness({}, obs, mismatch=mismatch)
        assert result["status"] == "MANUAL_REVIEW"
        assert result["draft_questions"] == []
        assert result["execution_authorized"] is False
