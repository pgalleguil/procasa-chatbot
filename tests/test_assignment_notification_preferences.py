from datetime import datetime, timezone

from chatbot.crm_delivery import executive_wants_immediate_assignment_notification
from chatbot.crm_metrics import calculate_sla
from chatbot.constants import CHILE_TZ


class _Users:
    def __init__(self, users):
        self.users = users

    def find_one(self, query, projection=None):
        for user in self.users:
            if all(user.get(key) == value for key, value in query.items()):
                return user
        return None


class _DB:
    def __init__(self, users):
        self.users = _Users(users)

    def __getitem__(self, name):
        assert name == "usuarios"
        return self.users


def test_preference_defaults_off_and_is_resolved_by_id_or_exact_name():
    db = _DB([
        {"_id": "mariela-id", "nombre": "Mariela Arriagada",
         "notification_preferences": {"assignment_immediate_outside_business_hours": True}},
        {"_id": "other-id", "nombre": "Otra Ejecutiva"},
        {"_id": "null-id", "nombre": "Null", "notification_preferences": None},
        {"_id": "false-id", "nombre": "False", "notification_preferences": {
            "assignment_immediate_outside_business_hours": False,
        }},
    ])

    assert executive_wants_immediate_assignment_notification(db, "mariela-id") is True
    assert executive_wants_immediate_assignment_notification(db, "Mariela Arriagada") is True
    assert executive_wants_immediate_assignment_notification(db, "other-id") is False
    assert executive_wants_immediate_assignment_notification(db, "null-id") is False
    assert executive_wants_immediate_assignment_notification(db, "false-id") is False
    assert executive_wants_immediate_assignment_notification(db, "missing") is False


def test_sunday_after_hours_notice_does_not_change_sla_calculation():
    # Sunday 22:30 in America/Santiago; the notification preference is not an
    # input to calculate_sla and cannot satisfy or restart the SLA clock.
    assigned = CHILE_TZ.localize(datetime(2026, 9, 27, 22, 30)).astimezone(timezone.utc)
    now = CHILE_TZ.localize(datetime(2026, 9, 28, 10, 0)).astimezone(timezone.utc)
    expected = calculate_sla(assigned_at=assigned, now=now, temperature="HOT")
    db = _DB([{"_id": "mariela-id", "nombre": "Mariela Arriagada",
               "notification_preferences": {"assignment_immediate_outside_business_hours": True}}])

    assert executive_wants_immediate_assignment_notification(db, "mariela-id") is True
    assert calculate_sla(assigned_at=assigned, now=now, temperature="HOT") == expected


def test_manual_assignment_honors_opt_in_before_opening_after_close_and_weekend():
    from chatbot.manual_entry import _manual_assignment_at
    from chatbot.crm_metrics import commercial_sla_start_at
    from chatbot.lead_router import get_next_business_slot

    db = _DB([
        {"_id": "mariela-id", "nombre": "Mariela Arriagada",
         "notification_preferences": {"assignment_immediate_outside_business_hours": True}},
        {"_id": "other-id", "nombre": "Otra Ejecutiva"},
    ])
    for local_time in (
        datetime(2026, 11, 24, 8, 44, 15),
        datetime(2026, 11, 24, 20, 4),
        datetime(2026, 11, 28, 14, 0),
        datetime(2026, 11, 24, 12, 0),
    ):
        now = CHILE_TZ.localize(local_time)
        slot = get_next_business_slot(now)
        opted_in = _manual_assignment_at(db, recipient="mariela-id", now=now, business_slot=slot)
        ordinary = _manual_assignment_at(db, recipient="other-id", now=now, business_slot=slot)
        missing = _manual_assignment_at(db, recipient="unknown", now=now, business_slot=slot)

        assert opted_in == now
        assert ordinary == missing == slot
        assert commercial_sla_start_at(opted_in) == commercial_sla_start_at(slot)


def test_manual_creation_uses_preference_for_both_new_assignment_paths():
    from pathlib import Path

    source = Path("chatbot/manual_entry.py").read_text(encoding="utf-8")
    assert source.count("assigned_at = _manual_assignment_at(") == 2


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


@pytest.mark.parametrize("temperature", ["COLD", None])
def test_queued_hot_notice_is_suppressed_after_canonical_temperature_changes(
    monkeypatch, temperature
):
    import mongomock
    from chatbot import crm_hot_delivery as delivery
    from config import Config

    db = mongomock.MongoClient().test
    db["leads"].insert_one({
        "_id": "lead-1", "stage": "NEW",
        "lead_temperature_effective": temperature,
        "lead_temperature": "HOT",
    })
    db["crm_assignment_cycles"].insert_one({
        "assignment_cycle_id": "cycle-1",
        "notification_eligible": True,
        "reason": "lead_created",
        "cycle_origin": "inbound_message",
        "cycle_status": "active",
    })
    notice = {
        "_id": "notice-1", "lead_id": "lead-1",
        "assignment_cycle_id": "cycle-1",
        "message_domain": "commercial_notification",
    }
    monkeypatch.setattr(Config, "LEAD_HOT_NOTIFICATIONS_ENABLED", True)
    monkeypatch.setattr(delivery, "claim_next", lambda *a, **kw: notice)
    monkeypatch.setattr(delivery, "verified_commercial_source", lambda *a: True)
    finalized = []
    monkeypatch.setattr(
        delivery, "finalize_attempt", lambda *a, **kw: finalized.append(kw)
    )
    def forbidden_sender(*a, **kw):
        pytest.fail("A stale HOT notification reached the provider")

    result = delivery.process_one_hot_sync(
        db, worker_id="test-worker", sender=forbidden_sender
    )
    assert result == {"status": "suppressed", "reason": "lead_no_longer_hot"}
    assert finalized[0]["state"] == "suppressed"
    assert finalized[0]["error"] == "lead_no_longer_hot"
    assert db["leads"].find_one({"_id": "lead-1"})["lead_temperature_effective"] == temperature
