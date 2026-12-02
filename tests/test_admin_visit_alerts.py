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
            "codigo": "6639", "comuna": "Chillán",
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
    assert "6639" in msg
    assert LEAD_ID in msg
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
