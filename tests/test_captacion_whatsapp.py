"""Unit contracts for the gated captacion integration; no network or production DB."""
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from chatbot import captacion_whatsapp as wa


def test_flags_default_off(monkeypatch):
    monkeypatch.delenv("PROCASA_CAPTACION_WA_ENABLED", raising=False)
    monkeypatch.setenv("PROCASA_CAPTACION_WA_SEND_ENABLED", "1")
    assert not wa.enabled()
    assert not wa.send_enabled()
    assert wa.capture_signed({}, {}, "+56912345678", {}) is None


def test_phone_mismatch_fails_closed():
    with pytest.raises(wa.Blocked):
        wa._phone({"telefono_normalizado": "56912345678", "details": {"whatsapp_phone": "56987654321"}})
    assert wa._phone({"telefono_normalizado": "56912345678", "details": {"whatsapp_phone": "+56 9 1234 5678"}}) == "+56912345678"


def test_same_thread_is_exact():
    doc = {"_id": ObjectId()}
    session = {"session_id": "123", "user_id": "owner"}
    row = {"property_id": doc["_id"], "executive_id": "owner", "session_id": "123", "phone": "+56912345678"}
    assert wa._same_thread(row, doc, session, row["phone"])
    assert not wa._same_thread(row, {"_id": ObjectId()}, session, row["phone"])
    assert not wa._same_thread(row, doc, {**session, "user_id": "other"}, row["phone"])


def test_signed_capture_requires_active_link_and_deduplicates(monkeypatch):
    monkeypatch.setenv("PROCASA_CAPTACION_WA_ENABLED", "1")
    owner = str(ObjectId())
    doc = {"_id": ObjectId()}
    phone = "+56912345678"
    session = {"session_id": "123", "user_id": owner}
    row = {"_id": wa._thread_key(session, phone), "property_id": doc["_id"], "phone": phone,
           "executive_id": owner, "session_id": "123", "linked_at": datetime.now(timezone.utc) - timedelta(minutes=1)}
    db = {wa.THREADS: MagicMock(), wa.MESSAGES: MagicMock()}
    db[wa.THREADS].find_one.return_value = None
    assert wa.capture_signed(db, session, phone, {}) is None
    db[wa.MESSAGES].insert_one.assert_not_called()
    db[wa.THREADS].find_one.return_value = row
    monkeypatch.setattr(wa, "_session_for_user", lambda *_: ({}, session))
    monkeypatch.setattr(wa, "_property", lambda *_: (doc, phone))
    monkeypatch.setattr(wa, "_conflict", lambda *_: False)
    from chatbot import executive_pilot_webhook as parser
    event = {"timestamp": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
             "timestamp_source": "provider", "provider_message_id": "id-1",
             "from_me": False, "content": "Mensaje comercial"}
    monkeypatch.setattr(parser, "_parse_message", lambda *_: event)
    assert wa.capture_signed(db, session, phone, {}) == "captacion_stored"
    stored = db[wa.MESSAGES].insert_one.call_args.args[0]
    assert stored["property_id"] == doc["_id"]
    assert stored["content"] == "Mensaje comercial"
    db[wa.MESSAGES].insert_one.side_effect = DuplicateKeyError("duplicate")
    assert wa.capture_signed(db, session, phone, {}) == "captacion_duplicate"
    event["timestamp"] = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    assert wa.capture_signed(db, session, phone, {}) is None


def test_send_disabled_never_calls_provider(monkeypatch):
    monkeypatch.delenv("PROCASA_CAPTACION_WA_SEND_ENABLED", raising=False)
    provider = MagicMock()
    with pytest.raises(wa.Blocked):
        wa.send({}, "owner", "prop", "hello", "request-1", post=provider)
    provider.assert_not_called()
