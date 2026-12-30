"""Stage 1: granular reason labels, no scheduling or outbound actions."""
import pytest
from chatbot.captacion_reply_classification import reply_details,classify_reply

@pytest.mark.parametrize("text,category,detail",[
    ("No me escriban hasta la otra semana, estoy de vacaciones","CONTACT_LATER","VACATION"),
    ("No quiero recibir mensajes hasta la próxima semana","CONTACT_LATER","NEXT_WEEK"),
    ("Por ahora no me escriban","CONTACT_LATER","CONTACT_LATER"),
    ("No me escriban más","OPT_OUT","OPT_OUT"),
    ("No me escriban más, hoy vendí","OPT_OUT","OPT_OUT"),
    ("No me contacten nunca más","OPT_OUT","OPT_OUT"),
    ("No me envíen más mensajes","OPT_OUT","OPT_OUT"),
    ("Escríbeme mañana","CONTACT_LATER","CALLBACK_REQUESTED"),
    ("Contáctame más rato","CONTACT_LATER","LATER_TODAY"),
    ("Hablamos la otra semana","CONTACT_LATER","NEXT_WEEK"),
    ("Estoy de vacaciones, hablamos a la vuelta","CONTACT_LATER","VACATION"),
    ("Ya no la vendo, ahora la arriendo","UNAVAILABLE","CHANGED_TO_RENT"),
    ("Ya no la arriendo, ahora la vendo","UNAVAILABLE","CHANGED_TO_SALE"),
    ("Me arrepentí de vender","UNAVAILABLE","WITHDRAWN"),
    ("Ya lo vendí","UNAVAILABLE","SOLD"),
    ("Ya la arrendé","UNAVAILABLE","RENTED"),
    ("Está arrendado pero lo vendo","OWNER_AVAILABLE","RENTED_STILL_FOR_SALE"),
    ("Sigue disponible","OWNER_AVAILABLE","AVAILABILITY_ONLY"),
    ("Soy propietaria","OWNER_AVAILABLE","OWNER_CONFIRMED"),
    ("No soy corredor, soy el dueño","OWNER_AVAILABLE","OWNER_CONFIRMED"),
    ("Soy corredora, podemos hacer canje","BROKER","BROKER_CANJE"),
    ("Ya tengo corredora","REPRESENTED","REPRESENTED"),
    ("No me interesa","NOT_INTERESTED","NOT_INTERESTED"),
    ("No me interesa por ahora","CONTACT_LATER","CONTACT_LATER"),
    ("La propiedad no está disponible","UNAVAILABLE","UNAVAILABLE"),
    ("Me interesa, llámame mañana","INITIAL_INTEREST","INTEREST_FOLLOWUP"),
    ("Ya lo vendí, pero tengo otra propiedad","REVIEW","NEW_PROPERTY_REVIEW"),
    ("No se vendió y sigue disponible","OWNER_AVAILABLE","AVAILABILITY_ONLY"),
    ("Hola","NO_SIGNAL","ACKNOWLEDGEMENT"),
])
def test_first_reply_specific_reason(text,category,detail):
    result=reply_details(text)
    assert (result['category'],result['detail'])==(category,detail)
    assert classify_reply(text)==category and result['label']

def test_future_contact_is_only_a_label():
    assert reply_details("Llámame la próxima semana")["followup_requested"] is True
    assert reply_details("No me escriban hasta la próxima semana")["followup_requested"] is False
    assert reply_details("No me escriban más")["followup_requested"] is False
