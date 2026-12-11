import pytest
from chatbot import visit_automation_messages as m

VALUES = dict(nombre="Carolina Prueba", rut="12.345.678-5",
              email="cliente@example.test", phone="+56911112222")

def request(values=VALUES, **kw):
    return m.client_request_message(verified_values=values, confirmed_available=True, **kw)

def test_complete_information_no_extra_message():
    assert request(schedule_known=True) is None

def test_only_missing_data_and_schedule():
    msg = request(dict(VALUES, rut="", email=""), schedule_known=False)
    assert "RUT y correo electrónico" in msg
    assert "días y horarios" in msg
    assert "nombre completo" not in msg
    assert VALUES["phone"] not in msg

def test_reuse_schedule_and_outstanding_questions():
    assert request(dict(VALUES, rut="", email=""), schedule_known=True,
                   outstanding_fields=["email"]).count("RUT") == 1
    assert "correo electrónico" not in request(dict(VALUES, rut="", email=""),
                   schedule_known=True, outstanding_fields=["email"])
    assert request(dict(VALUES, rut=""), outstanding_fields=["rut"],
                   schedule_pending=True) is None

def test_only_schedule_when_data_complete():
    msg = request()
    assert "días y horarios" in msg
    assert "RUT" not in msg and "correo electrónico" not in msg

def test_no_collection_if_unavailable_or_paper_preferred():
    assert m.client_request_message(verified_values=VALUES) is None
    assert request(digital_declined=True) is None
    with pytest.raises(ValueError):
        request(dict(VALUES, phone="bad"))

def test_signature_message_actual_three_steps_and_canonical_link():
    token = "a" * 32
    msg = m.signature_invitation(name=VALUES["nombre"], property_code="5544",
                  token=token, executive_name="Ejecutivo Prueba")
    assert all(f"{i}." in msg for i in range(1,4))
    assert "https://www.procasa.cl/5544" in msg
    assert f"{m.BASE_URL}/visitas/view/{token}" in msg
    assert "4 dígitos" in msg and "en la página" in msg
    assert "presencialmente" in msg
    assert VALUES["rut"] not in msg and VALUES["email"] not in msg
    with pytest.raises(ValueError):
        m.signature_invitation(name=VALUES["nombre"], property_code="5544",
            token="https://evil.test", executive_name="Ejecutivo Prueba")

def test_owner_message_does_not_disclose_customer():
    msg = m.owner_availability_message(property_code="5544", operation="Arriendo")
    assert "arriendo" in msg and "días y horarios" not in msg
    assert msg.count("¿Sigue disponible") == 1
    assert "https://www.procasa.cl/5544" in msg
    assert "RUT" not in msg and "correo" not in msg


def test_owner_recheck_and_clarification_use_public_link():
    first = m.owner_availability_message(property_code="5544", operation="Venta")
    again = m.owner_availability_message(property_code="5544", operation="Venta", recheck=True)
    assert "nueva solicitud" not in first and "nueva solicitud" in again
    assert "https://www.procasa.cl/5544" in first and "https://www.procasa.cl/5544" in again
    assert "¿Sigue disponible para venta?" in again
    clarification = m.owner_clarification_message(property_code="5544", operation="Venta")
    assert "https://www.procasa.cl/5544" in clarification and clarification.count("?") == 1


def test_manual_signature_invitation_has_neutral_opening_and_preserves_legal_text():
    link = f"{m.BASE_URL}/visitas/view/" + "a" * 32
    msg = m.manual_signature_invitation(property_code="5544", link=link)
    assert msg.startswith("Le comparto la Orden de Visita")
    assert "Hola" not in msg
    assert "https://www.procasa.cl/5544" in msg
    assert msg.count(link) == 1
    assert "personal, confidencial e intransferible" in msg
    assert "titular de este número telefónico" in msg
    assert "acepta las condiciones asociadas a la visita" in msg
    assert "Ley N° 19.799" in msg


def test_automatic_signature_invitation_does_not_repeat_greeting():
    msg = m.signature_invitation(name=VALUES["nombre"], property_code="5544",
                                 token="a" * 32, executive_name="Ejecutivo Prueba")
    assert msg.startswith("Le comparto la Orden de Visita")
    assert "Hola" not in msg
    assert VALUES["nombre"].split()[0] not in msg


def test_signature_otp_uses_formal_address_and_page_instruction():
    msg = m.signature_otp_message("1234")
    assert "*1234*" in msg
    assert "5 minutos" in msg
    assert "página de firma" in msg
    assert "no comparta" in msg
    assert "No compartas" not in msg


def test_signature_completion_does_not_claim_email_or_appointment_confirmation():
    msg = m.signature_completion_message()
    assert msg.startswith("Gracias. Su Orden de Visita quedó firmada")
    assert "Ley N° 19.799" in msg
    assert "correo" not in msg
    assert "Seguimos con la coordinación de su visita." in msg
    assert "Hola" not in msg
    sent = m.signature_completion_message(email_sent=True)
    assert "Ya se envió una copia" in sent
