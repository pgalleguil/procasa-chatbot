"""Multi-turn dry simulation of the real policy/message builders.

The evidence below is manually annotated ground truth, NOT proof of NLP
accuracy. No live providers, customer records, PDF creation or signature.
"""
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field

import pytest
from chatbot import visit_automation_policy as p
from chatbot import visit_automation_messages as m

NOW = datetime(2026, 12, 2, 15, tzinfo=timezone.utc)
KEY = p.availability_key("5544", "Arriendo", "synthetic-owner")
VALUES = {"nombre": "Carolina Prueba", "rut": "12.345.678-5",
          "email": "carolina@example.test", "phone": "+56900000000"}
PREF = dict(search_id="search", verified=True, evidence_id="customer-2",
            kind="recurring", days=["sábado"], time_ranges=["mañana"])


def verified_available(at=NOW):
    return dict(_id=KEY, status="available", verified=True,
                evidence_provider_id="owner-reply", confirmed_at=at)


@dataclass
class Simulation:
    case: dict = field(default_factory=lambda: dict(
        property_code="5544", operation="Arriendo", owner_key=KEY,
        assignment_cycle_id="cycle", search_id="search", intent_active=True,
        contact_allowed=True))
    values: dict = field(default_factory=lambda: {"nombre": VALUES["nombre"], "phone": VALUES["phone"]})
    preference: dict | None = None
    availability: dict | None = None
    now: datetime = NOW
    transcript: list = field(default_factory=list)
    issued: int = 0

    def customer(self, text, *, values=None, preference=None, **flags):
        self.transcript.append(("cliente", text))
        if values:
            self.values.update(values)
            answered = {k for k, v in values.items() if p.valid_client_field(k, v)}
            self.case["outstanding_fields"] = [k for k in self.case.get("outstanding_fields", [])
                                               if k not in answered]
        if preference:
            self.preference = preference
            self.case["schedule_question_pending"] = False
        self.case.update(flags)

    def owner(self, text, *, verified_result=None):
        self.transcript.append(("propietario", text))
        if verified_result == "available":
            self.availability = verified_available(self.now)
        elif verified_result:
            self.availability = dict(_id=KEY, status=verified_result)

    def turn(self):
        actions = p.next_actions(self.case, self.availability, verified_values=self.values,
                                 preference=self.preference, now=self.now)
        if "REQUEST_OWNER_AVAILABILITY" in actions:
            self.transcript.append(("sistema_propietario", m.owner_availability_message(
                property_code="5544", operation="Arriendo")))
            self.availability = dict(_id=KEY, status="sent", deadline_at=p.owner_deadline(self.now))
        requested = next((a["REQUEST_CLIENT_FIELDS"] for a in actions if isinstance(a, dict)), [])
        ask_schedule = "REQUEST_CLIENT_DAYS_AND_TIMES" in actions
        if requested or ask_schedule:
            msg = m.client_request_message(verified_values=self.values,
                outstanding_fields=self.case.get("outstanding_fields", []),
                schedule_known=p.preference_known(self.preference,search_id="search",now=self.now),
                schedule_pending=self.case.get("schedule_question_pending", False),
                confirmed_available=True)
            assert msg
            self.transcript.append(("sistema_cliente", msg))
            self.case["outstanding_fields"] = self.case.get("outstanding_fields", []) + requested
            self.case["schedule_question_pending"] = ask_schedule or self.case.get("schedule_question_pending", False)
        if "ISSUE_ORDER_VIA_EXISTING_SERVICE" in actions:
            self.issued += 1
            self.case["order_id"] = "VIS-SYNTHETIC"
            self.transcript.append(("sistema_firma", m.signature_invitation(
                name=self.values["nombre"], property_code="5544", token="a"*32,
                executive_name="Ejecutivo Prueba")))
        if "ALERT_ADMIN_ALTERNATIVES" in actions:
            self.case["alternative_alert_recorded"] = True
            self.transcript.append(("alerta_admin", "Buscar alternativas"))
        return actions

    def count(self, channel):
        return sum(ch == channel for ch, _ in self.transcript)


def test_conversation_partial_data_and_shared_preferences():
    s = Simulation()
    s.customer("Me gustaría visitar el departamento el sábado en la mañana", preference=PREF)
    assert s.turn() == ["REQUEST_OWNER_AVAILABILITY"]
    assert s.turn() == ["WAIT_OWNER"]
    s.owner("Sí, sigue disponible", verified_result="available")
    s.turn()
    question = s.transcript[-1][1]
    assert "RUT y correo electrónico" in question
    assert "días y horarios" not in question
    s.customer("Mi correo es carolina@example.test", values={"email": VALUES["email"]})
    assert s.turn() == []  # RUT still outstanding; do not immediately nag.
    s.customer("Mi RUT es 12.345.678-5", values={"rut": VALUES["rut"]})
    assert s.turn() == ["ISSUE_ORDER_VIA_EXISTING_SERVICE"]
    assert s.turn() == ["CONTINUE_COORDINATION"]
    assert s.count("sistema_propietario") == 1
    assert s.count("sistema_cliente") == 1
    assert s.count("sistema_firma") == s.issued == 1


def test_conversation_known_data_no_redundant_questions():
    s = Simulation(values=dict(VALUES), preference=PREF, availability=verified_available())
    s.customer("¿Podemos agendar una visita?")
    assert s.turn() == ["ISSUE_ORDER_VIA_EXISTING_SERVICE"]
    assert s.count("sistema_cliente") == s.count("sistema_propietario") == 0


def test_conversation_only_schedule_missing():
    s = Simulation(values=dict(VALUES), availability=verified_available())
    assert s.turn() == ["REQUEST_CLIENT_DAYS_AND_TIMES"]
    msg = s.transcript[-1][1]
    assert "días y horarios" in msg and "RUT" not in msg and "correo" not in msg
    assert s.turn() == []
    s.customer("Los sábados por la mañana", preference=PREF)
    assert s.turn() == ["ISSUE_ORDER_VIA_EXISTING_SERVICE"]


@pytest.mark.parametrize("reply,result", [
    ("Ya lo arrendé", "unavailable"),
    ("Por ahora no recibimos visitas", "suspended"),
    ("Está reservado", "reserved_property"),
])
def test_owner_negative_one_internal_alert_no_customer_data(reply, result):
    s = Simulation()
    s.turn()
    s.owner(reply, verified_result=result)
    assert s.turn() == ["ALERT_ADMIN_ALTERNATIVES"]
    assert s.turn() == []
    assert s.count("alerta_admin") == 1
    assert s.count("sistema_cliente") == s.issued == 0


def test_owner_ambiguous_reply_and_timeout():
    s = Simulation()
    s.turn()
    s.owner("Sí, pero la otra casa no; ¿de cuál me habla?")
    assert s.turn() == ["WAIT_OWNER"]
    s.now = s.availability["deadline_at"]
    assert s.turn() == ["ALERT_ADMIN_ALTERNATIVES"]
    assert s.turn() == []
    assert s.issued == s.count("sistema_cliente") == 0


@pytest.mark.parametrize("reply,flags,expected", [
    ("Mejor no, ya no me interesa", {"status": "cancelled"}, []),
    ("No quiero enviar mi RUT por WhatsApp", {"data_collection_declined": True}, ["MANUAL_REVIEW_CLIENT_PRIVACY"]),
    ("Prefiero firmar en papel", {"signature_mode": "physical"}, ["CONTINUE_WITH_PHYSICAL_ORDER"]),
    ("No abro enlaces", {"signature_mode": "declined"}, ["OFFER_PHYSICAL_ORDER"]),
    ("El ejecutivo ya está coordinando conmigo", {"human_takeover": True}, ["MANUAL_REVIEW"]),
])
def test_customer_objections_stop_digital_requests(reply,flags,expected):
    s = Simulation(availability=verified_available())
    s.customer(reply, **flags)
    assert s.turn() == expected
    assert s.count("sistema_cliente") == s.issued == 0


def test_existing_manual_order_never_reissues_or_asks_again():
    s = Simulation(availability=verified_available())
    s.case["order_id"] = "VIS-MANUAL"
    assert s.turn() == ["CONTINUE_COORDINATION"]
    assert s.issued == s.count("sistema_cliente") == 0


def test_missing_property_and_no_permission():
    s = Simulation()
    s.case["property_code"] = None
    assert s.turn() == ["WAIT_FOR_CANONICAL_PROPERTY_OR_ASSIGNMENT"]
    s.case["property_code"] = "5544"
    s.case["contact_allowed"] = False
    assert s.turn() == ["MANUAL_REVIEW"]
    assert s.count("sistema_propietario") == s.count("sistema_cliente") == 0


def test_second_lead_reuses_owner_availability_until_day_15():
    first = Simulation()
    first.turn()
    first.owner("Sí, disponible", verified_result="available")
    second = Simulation(values=dict(VALUES), preference=PREF,
                        availability=first.availability, now=NOW+timedelta(days=14))
    assert second.turn() == ["ISSUE_ORDER_VIA_EXISTING_SERVICE"]
    assert second.count("sistema_propietario") == 0
    third = Simulation(availability=first.availability, now=NOW+timedelta(days=15))
    assert third.turn() == ["REQUEST_OWNER_AVAILABILITY"]
    assert third.issued == 0
