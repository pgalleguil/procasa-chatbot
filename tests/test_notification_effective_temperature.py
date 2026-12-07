"""Regression: notification headings must agree with canonical CRM temperature."""
import pytest

from chatbot.lead_router import format_whatsapp_template


@pytest.mark.parametrize(
    "temperature,legacy,context,priority,expected",
    [
        ("COLD", "HOT", "initial", "HIGH", "Nuevo cliente asignado"),
        ("COLD", "COLD", "", "HIGH", "Nuevo cliente asignado"),
        ("HOT", "COLD", "", "LOW", "Nuevo cliente de atención prioritaria"),
        ("HOT", "HOT", "initial", "HIGH", "Nuevo cliente de atención prioritaria"),
        (None, "HOT", "initial", "HIGH", "Nuevo cliente asignado"),
        ("WARM", "HOT", "initial", "HIGH", "Nuevo cliente asignado"),
    ],
)
def test_assignment_heading_uses_effective_temperature_only(
    temperature, legacy, context, priority, expected
):
    lead = {
        "nombre": "Cliente de prueba",
        "phone": "+56900000000",
        "lead_temperature_effective": temperature,
        "lead_temperature": legacy,
        "hot_context": context,
        "priority_bucket": priority,
        "source_type": "prop360",
        "operacion": "Arriendo",
        "comuna": "Ñuñoa",
    }
    url = "https://crm.example.test/lead"
    message = format_whatsapp_template(
        lead, "Ejecutiva", "17252", management_url=url
    )
    assert expected in message.splitlines()[0]
    assert ("atención prioritaria" in message.splitlines()[0]) == (temperature == "HOT")
    assert url in message
    assert lead["lead_temperature_effective"] == temperature


def test_update_does_not_claim_new_hot_assignment():
    message = format_whatsapp_template(
        {"lead_temperature_effective": "HOT", "hot_context": "initial"},
        "Ejecutiva",
        "17252",
        is_new_assignment=False,
        management_url="https://crm.example.test/lead",
    )
    assert "Actualización de cliente asignado" in message.splitlines()[0]
    assert "atención prioritaria" not in message.splitlines()[0]
