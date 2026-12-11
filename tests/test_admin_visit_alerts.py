from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock
from datetime import datetime, timezone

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
    monkeypatch.setattr(alerts, "_reserve_shared", lambda *_, **__: True)
    monkeypatch.setattr(alerts, "_record_delivery", lambda *_: None)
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
    monkeypatch.setattr(alerts, "_reserve_shared", lambda *_, **__: True)
    monkeypatch.setattr(alerts, "_record_delivery", lambda *_: None)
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


def test_office_request_is_persisted_before_property_resolution(monkeypatch):
    monkeypatch.setenv(alerts.FLAG, "1")
    db = MagicMock()
    from chatbot.chatbot_queue import JOB_COLLECTION
    repos = {"leads": MagicMock(), JOB_COLLECTION: MagicMock()}
    db.__getitem__.side_effect = repos.__getitem__
    repos[JOB_COLLECTION].find.return_value = [{"_id": "job"}]
    repos["leads"].find_one.return_value = {"_id": LEAD_ID, "conversation_id": "conv"}
    repos["leads"].update_one.return_value.modified_count = 1
    claim = {"_id": "batch:123", "phone": "+56911112222",
             "conversation_id": "conv",
             "snapshot": [{"job_id": "job", "provider_id": "provider",
                           "received_at": datetime.now(timezone.utc)}]}
    assert alerts.record_office_visit(db, claimed=claim, generation_id="generation")
    query, update = repos["leads"].update_one.call_args.args
    assert query["messages"]["$elemMatch"]["lead_intent"] == "ASK_VISIT"
    assert query["messages"]["$elemMatch"]["generation_id"] == "generation"
    assert update["$push"][alerts.FIELD]["status"] == "waiting_property"
    repos["leads"].update_one.return_value.modified_count = 0
    assert not alerts.record_office_visit(db, claimed=claim, generation_id="generation")
    repos[JOB_COLLECTION].find.return_value = [{"_id": "job", "is_test": True}]
    assert not alerts.record_office_visit(db, claimed=claim, generation_id="generation")


def test_office_request_requires_resolved_property_and_current_owner(monkeypatch):
    monkeypatch.setenv(alerts.FLAG, "1")
    db = MagicMock()
    doc = lead()
    doc["conversation_id"] = "conv"
    event = {"commercial_processing_state": "waiting_property",
             "resolved_property_code": "6639", "assignment_cycle_id": "cycle",
             "source_inbound_provider_id": "provider", "received_at": datetime.now(timezone.utc)}
    alerts.bind_office_visits(db, lead=doc, event=event)
    db.__getitem__.assert_not_called()
    event["commercial_processing_state"] = "completed"
    alerts.bind_office_visits(db, lead=doc, event=event)
    query, update = db["leads"].update_one.call_args.args
    assert update["$set"][alerts.FIELD + ".$[visit].status"] == "pending"
    assert update["$set"][alerts.FIELD + ".$[visit].property_code"] == "6639"
    assert query["lifecycle.current_assignment_cycle_id"] == "cycle"


def test_office_alert_can_render_without_executive_conversation():
    doc = lead()
    doc["conversation_id"] = "conv"
    doc["commercial_intelligence"] = {"visit_admin_alerts": [
        {"source": "office_chatbot", "opportunity_id": OID, "conversation_id": "conv",
         "property_code": "6639", "cycle_id": "cycle", "owner_id": "owner"}]}
    assert "VISITA SOLICITADA" in alerts._message(doc, OID)
    doc["codigo"] = "999"
    assert alerts._message(doc, OID) is None


def test_cross_channel_deduplication_is_shared_even_without_conversation():
    from pymongo.errors import DuplicateKeyError
    db = MagicMock()
    doc = lead()
    keys = db["crm_visit_admin_delivery_keys"]
    assert alerts._reserve_shared(db, doc, OID)
    first = keys.insert_one.call_args.args[0]["_id"]
    doc["conversation_id"] = "conv"
    keys.insert_one.side_effect = DuplicateKeyError("duplicate")
    assert not alerts._reserve_shared(db, doc, OID)
    assert keys.insert_one.call_args.args[0]["_id"] == first


@pytest.mark.asyncio
async def test_duplicate_visit_does_not_call_provider(monkeypatch):
    monkeypatch.setenv(alerts.FLAG, "1")
    monkeypatch.setattr(alerts, "_pending", lambda *_: [(LEAD_ID, OID)])
    monkeypatch.setattr(alerts, "_claim", lambda *_: lead())
    monkeypatch.setattr(alerts, "_reserve_shared", lambda *_, **__: False)
    monkeypatch.setattr(alerts, "_finish", lambda *args: None)
    sender = AsyncMock()
    assert await alerts.process_due(object(), send=sender,
                                     recipient_lookup=lambda _: "admin-test") == ["duplicate_or_missing_context"]
    sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_visit_alert_two_recipients_independent_delivery(monkeypatch):
    monkeypatch.setenv(alerts.FLAG, "1")
    monkeypatch.setattr(alerts, "_pending", lambda *_: [(LEAD_ID, OID)])
    monkeypatch.setattr(alerts, "_claim", lambda *_: lead())
    monkeypatch.setattr(alerts, "_finish", lambda *_: None)
    claims = []
    def reserve(*args, recipient_key):
        claims.append(recipient_key)
        return True
    monkeypatch.setattr(alerts, "_reserve_shared", reserve)
    records = []
    monkeypatch.setattr(alerts, "_record_delivery", lambda *args: records.append(args[2:]))
    pause = AsyncMock()
    monkeypatch.setattr(alerts.asyncio, "sleep", pause)
    sender = AsyncMock(side_effect=[RuntimeError("synthetic failure"),
                                   {"success": True, "provider_message_id": "jorge-id"}])
    assert await alerts.process_due(object(), send=sender,
        recipient_lookup=lambda _: "pablo-test", supervisor_lookup=lambda _: "jorge-test") == ["partial_delivery"]
    pause.assert_awaited_once_with(5)
    assert claims == ["pablo", "jorge"]
    assert [call.args[0] for call in sender.await_args_list] == ["pablo-test", "jorge-test"]
    assert sender.await_args_list[0].args[1] == sender.await_args_list[1].args[1]
    assert records == [("pablo", "delivery_unknown", None), ("jorge", "accepted", "jorge-id")]


@pytest.mark.asyncio
async def test_unverified_supervisor_leaves_alert_pending(monkeypatch):
    monkeypatch.setenv(alerts.FLAG, "1")
    monkeypatch.setattr(alerts, "_pending", lambda *_: [(LEAD_ID, OID)])
    monkeypatch.setattr(alerts, "_claim", lambda *_: pytest.fail("must remain pending"))
    sender = AsyncMock()
    assert await alerts.process_due(object(), send=sender,
        recipient_lookup=lambda _: "pablo-test", supervisor_lookup=lambda _: None) == []
    sender.assert_not_awaited()


def test_supervisor_recipient_requires_verified_active_account():
    db = MagicMock()
    users = db["usuarios"]
    users.find_one.return_value = {"telefono": "+56940904971"}
    assert alerts._jorge_recipient(db) == "+56940904971"
    query = users.find_one.call_args.args[0]
    assert query["rol"] == "supervisor" and query["is_active"] is True
    users.find_one.return_value = {"telefono": "+56911112222"}
    assert alerts._jorge_recipient(db) is None


def test_reconcile_waiting_office_alert_after_manual_assignment(monkeypatch):
    from chatbot import visit_handoff_context
    from chatbot import crm_notifications
    from bson import ObjectId
    db = MagicMock()
    collections = {name: MagicMock() for name in (
        "leads", "crm_assignment_cycles", "universo_cartera_prop360")}
    db.__getitem__.side_effect = collections.__getitem__
    doc = lead()
    doc["_id"] = ObjectId(LEAD_ID)
    doc["conversation_id"] = "conversation"
    doc["commercial_intelligence"]["visit_admin_alerts"] = [
        {"opportunity_id": OID, "source": "office_chatbot", "status": "waiting_property",
         "conversation_id": "conversation", "source_provider_ids": ["inbound"],
         "request_received_at": datetime.now(timezone.utc)}]
    collections["leads"].find.return_value.limit.return_value = [doc]
    collections["crm_assignment_cycles"].find_one.return_value = {"notification_eligible": True}
    collections["universo_cartera_prop360"].find_one.return_value = {"_id": "property"}
    monkeypatch.setattr(crm_notifications, "verified_commercial_source", lambda db, cycle: True)
    monkeypatch.setattr(visit_handoff_context, "visit_context", lambda *a, **k: {"active": True})
    monkeypatch.setattr(visit_handoff_context, "matching_visit", lambda *a, **k: None)
    alerts.reconcile_resolved_office_visits(db)
    query, update = collections["leads"].update_one.call_args.args
    assert query["lifecycle.current_assignment_cycle_id"] == "cycle"
    assert query[alerts.FIELD]["$elemMatch"]["status"] == "waiting_property"
    assert update["$set"][alerts.FIELD + ".$.status"] == "pending"
    assert update["$set"][alerts.FIELD + ".$.property_code"] == "6639"
    collections["leads"].update_one.reset_mock()
    monkeypatch.setattr(visit_handoff_context, "visit_context", lambda *a, **k: {"active": False})
    alerts.reconcile_resolved_office_visits(db)
    collections["leads"].update_one.assert_not_called()
