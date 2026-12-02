from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from chatbot import admin_visit_alerts as alerts


OID = "a" * 32
LEAD_ID = "6b0ee53ee2fdc0f55391fbe1"


def opportunity(**changes):
    return dict(opportunity_id=OID, intent="ASK_VISIT",
                status="PENDIENTE_GESTION", assignment_cycle_id="cycle",
                executive_id="owner", wasender_session_id="session",
                evidence_kind="verified_model", evidence_message_ids=["evidence"],
                created_at="2026-12-01T15:47:50+00:00", **{}) | changes


def new(previous, ledger):
    return alerts.new_alerts(previous, ledger, cycle_id="cycle",
                             owner_id="owner", session_id="session")


def lead():
    return {"_id": LEAD_ID, "prospecto": {"nombre": "Cliente de prueba"},
            "codigo": "6639", "comuna": "Chillán", "phone": "+56911112222",
            "operacion": "V", "tipo": "CASA",
            "lifecycle": {"current_assignment_cycle_id": "cycle",
                          "assigned_to_user_id": "owner",
                          "assigned_to_display_name": "Ejecutivo de prueba"},
            "commercial_intelligence": {"opportunities": [opportunity()]}}


def test_new_visit_only_and_deduplication():
    item = opportunity()
    original = deepcopy(item)
    records = new([], [item, item])
    assert len(records) == 1
    assert records[0]["opportunity_id"] == OID
    assert records[0]["status"] == "pending"
    assert new([item], [item]) == []
    assert item == original


@pytest.mark.parametrize("changes", [
    {"intent": "NO_SIGNAL"}, {"status": "DESCARTADA"},
    {"assignment_cycle_id": "old"}, {"executive_id": "other"},
    {"wasender_session_id": "other"}, {"evidence_message_ids": []},
    {"evidence_kind": "unverified"}, {"opportunity_id": "$bad"},
])
def test_no_alert_for_unqualified_or_unsafe_opportunities(changes):
    assert new([], [opportunity(**changes)]) == []


def test_message_and_stale_assignment():
    doc = lead()
    msg = alerts._message(doc, OID)
    assert "VISITA SOLICITADA" in msg
    assert "https://www.procasa.cl/6639" in msg
    assert "Cliente: Cliente de prueba | +56911112222" in msg
    assert "Venta | Casa | Chillán" in msg
    assert f"CRM: https://procasa-chatbot-yr8d.onrender.com/crm/lead-id/{LEAD_ID}" in msg.splitlines()
    assert "📋 *EJECUTIVO DE PRUEBA | VISITA SOLICITADA*" == msg.splitlines()[0]
    assert len(msg.splitlines()) == 7
    assert "Origen: Canal no informado | Sin portal identificado" in msg.splitlines()
    doc["lifecycle"]["current_assignment_cycle_id"] = "new"
    assert alerts._message(doc, OID) is None


@pytest.mark.asyncio
async def test_sender_uses_verified_recipient_and_records_acceptance(monkeypatch):
    monkeypatch.setenv(alerts.FLAG, "1")
    monkeypatch.setattr(alerts, "_pending", lambda *_: [(LEAD_ID, OID)])
    monkeypatch.setattr(alerts, "_claim", lambda *_: lead())
    outcomes = []
    monkeypatch.setattr(alerts, "_finish", lambda *args: outcomes.append(args))
    sender = AsyncMock(return_value={"success": True, "provider_message_id": "id"})
    assert await alerts.process_due(object(), send=sender,
                                     recipient_lookup=lambda _: "admin-test") == ["accepted"]
    assert sender.await_args.args[0] == "admin-test"
    assert outcomes[0][-2:] == ("accepted", "id")


@pytest.mark.asyncio
async def test_disabled_or_unverified_recipient_never_sends(monkeypatch):
    sender = AsyncMock()
    monkeypatch.setenv(alerts.FLAG, "0")
    assert await alerts.process_due(object(), send=sender) == []
    monkeypatch.setenv(alerts.FLAG, "1")
    monkeypatch.setattr(alerts, "_pending", lambda *_: [(LEAD_ID, OID)])
    monkeypatch.setattr(alerts, "_claim", lambda *_: pytest.fail("must not reserve"))
    assert await alerts.process_due(object(), send=sender,
                                     recipient_lookup=lambda _: None) == []
    sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_uncertain_send_is_not_retried(monkeypatch):
    monkeypatch.setenv(alerts.FLAG, "1")
    monkeypatch.setattr(alerts, "_pending", lambda *_: [(LEAD_ID, OID)])
    monkeypatch.setattr(alerts, "_claim", lambda *_: lead())
    states = []
    monkeypatch.setattr(alerts, "_finish", lambda *args: states.append(args[-2]))
    sender = AsyncMock(return_value={"success": False, "provider_call_uncertain": True})
    assert await alerts.process_due(object(), send=sender,
                                     recipient_lookup=lambda _: "admin-test") == ["delivery_unknown"]
    assert states == ["delivery_unknown"]
    sender.assert_awaited_once()


def test_published_currency_and_operation_are_preserved():
    doc = lead()
    listing = {"codigo": "6639", "tipo_operacion": {
        "tipo": "Casa",
        "precio_venta": {"moneda_publicada": "CLP", "precio_publicado": 175000000,
                         "precio_uf": 4261.5},
        "precio_arriendo": {"moneda_publicada": "UF", "precio_publicado": 35.5},
    }}
    msg = alerts._message(doc, OID, listing)
    assert "Precio: $175.000.000 | UF 4.262" in msg.splitlines()
    assert "(ref" not in msg
    assert "Venta | Casa | Chillán" in msg
    assert "UF 35,5" not in msg
    doc["operacion"] = "A"
    assert "Precio: UF 35,5" in alerts._message(doc, OID, listing)
    assert "$175.000.000" not in alerts._message(doc, OID, listing)


def test_missing_listing_and_invalid_phone_are_explicit():
    doc = lead()
    doc["prospecto"]["precio_uf"] = 4261.5
    assert "Precio: UF 4.262" in alerts._message(doc, OID).splitlines()
    doc["phone"] = "invalid"
    doc["codigo"] = "https://untrusted.example/"
    msg = alerts._message(doc, OID, {"codigo": "other", "tipo_operacion": {
        "precio_venta": {"moneda_publicada": "CLP", "precio_publicado": 1}}})
    assert "Cliente: Cliente de prueba | No informado" in msg
    assert "Propiedad: No disponible" in msg
    assert "untrusted.example" not in msg


@pytest.mark.parametrize("fields, expected", [
    ({"canal_envio": "Lead Manual", "origen": "Enlace Inmobiliario"}, "Correo | Enlace Inmobiliario"),
    ({"canal_envio": "Convecta (Prop360) - Proppit", "origen": "Proppit"}, "Convecta | Proppit"),
    ({"canal_envio": "Convecta (Prop360) - Yapo"}, "Convecta | Yapo"),
    ({"canal_envio": "Convecta (Prop360)", "origen": "Portal Inmobiliario"}, "Convecta | Portal Inmobiliario"),
    ({"canal_envio": "WhatsApp", "portal_origen": "mercadolibre"}, "WhatsApp | Mercado Libre"),
    ({"prospecto": {"origen": "WhatsApp"}}, "WhatsApp | Sin portal identificado"),
])
def test_origin_channel_and_portal(fields, expected):
    assert alerts._origin(fields) == expected


def test_initial_whatsapp_precedes_later_convecta():
    doc = {"canal_envio": "Convecta (Prop360)", "origen": "Portal Inmobiliario",
           "portal_origen": "mercadolibre", "conversation_id": "conv",
           "messages": [{"role": "user", "actor_type": "customer",
                         "timestamp": "2026-12-01T15:18:21+00:00"}],
           "source_events": [{"contact_date": "2026-12-01T13:55:32.88"}]}
    assert alerts._origin(doc) == "WhatsApp | Mercado Libre"
    doc["source_events"][0]["contact_date"] = "2026-12-01T11:00:00"
    assert alerts._origin(doc) == "Convecta | Portal Inmobiliario"


def test_sale_rounding_and_rent_decimals():
    assert alerts._amount(4261.5, "UF", "Venta") == "UF 4.262"
    assert alerts._amount(35.5, "UF", "Arriendo") == "UF 35,5"
    assert alerts._amount(175000000, "CLP", "Venta") == "$175.000.000"
