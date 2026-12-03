"""Regression of the real office conversation and shared executive classifier."""
import pytest
from chatbot.conversation_policy import should_offer_visit_data
from chatbot.executive_semantics import intent
from chatbot.visit_intent_signal import explicit_visit_request
from chatbot.lead_temperature import derive_effective_temperature

@pytest.mark.parametrize("message", [
    "me interesa visistarla",
    "Me interesa visitarla",
    "me interesa visitarlo",
    "Me interesa visitar la propiedad",
    "Me interesa visistar la propiedad",
    "Me interesa ir a verla",
    "Estoy interesado en visitar el departamento",
    "Quiero visitar la propiedad",
    "kiero visistarla",
    "qiero visistarla",
    "me gustraia visitarla",
    "¿La puedo conocer?",
    "Me gustaría conocer el departamento",
    "¿Cuándo podemos visitar la casa?",
    "Quisiera coordinar una visita",
    "Quiero agendar una visita",
    "Me interesa visitarla https://www.procasa.cl/16999",
])
def test_explicit_visit_is_hot_in_both_channels(message):
    assert explicit_visit_request(message)
    # Even a generic model result must not suppress operational evidence.
    assert should_offer_visit_data(message, "consulta_general")
    assert should_offer_visit_data(message, "agendar_visita")
    assert intent(message) == "ASK_VISIT"
    assert derive_effective_temperature(
        {"lead_temperature_effective": "COLD"},
        overrides={"last_intent": intent(message)},
    ) == "HOT"


@pytest.mark.parametrize("message", [
    "Me interesa el departamento",
    "Me interesa el precio",
    "¿Cuánto cuesta?",
    "Tiene baño de visitas",
    "Envíame fotos de la visita virtual",
    "https://www.procasa.cl/16999",
    "No me interesa visitarla",
    "No me interesa visistarla",
    "No quiero visitarla",
    "No quiero visistarla",
    "No puedo visitar mañana",
    "Me dijo que le interesa visitarla",
    "Mi hermana quiere visitarla",
    "Si pudiera visitarla",
    "Quizás me interesa visitarla",
    "Ya visité la propiedad",
])
def test_shared_recognizer_abstains_without_affirmative_evidence(message):
    assert not explicit_visit_request(message)


@pytest.mark.parametrize("message", [
    "Me interesa el departamento",
    "¿Cuánto cuesta?",
    "Tiene baño de visitas",
    "https://www.procasa.cl/16999",
    "No me interesa visitarla",
    "No me interesa visistarla",
    "No quiero visitarla",
    "No quiero visistarla",
])
def test_both_paths_do_not_escalate_generic_interest_or_refusal(message):
    assert not should_offer_visit_data(message, "agendar_visita")
    assert intent(message) != "ASK_VISIT"
