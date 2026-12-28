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
    doc = {"_id": ObjectId(), "gestion": {"assignment_cycle_id": "cycle-1"}}
    session = {"session_id": "123", "user_id": "owner"}
    row = {"property_id": doc["_id"], "executive_id": "owner", "session_id": "123", "phone": "+56912345678", "assignment_cycle_id": "cycle-1"}
    assert wa._same_thread(row, doc, session, row["phone"])
    assert not wa._same_thread(row, {"_id": ObjectId()}, session, row["phone"])
    assert not wa._same_thread(row, doc, {**session, "user_id": "other"}, row["phone"])


def test_signed_capture_requires_active_link_and_deduplicates(monkeypatch):
    monkeypatch.setenv("PROCASA_CAPTACION_WA_ENABLED", "1")
    owner = str(ObjectId())
    doc = {"_id": ObjectId(), "gestion": {"assignment_cycle_id": "cycle-1"}}
    phone = "+56912345678"
    session = {"session_id": "123", "user_id": owner}
    row = {"_id": wa._thread_key(session, phone), "property_id": doc["_id"], "phone": phone,
           "executive_id": owner, "session_id": "123", "assignment_cycle_id": "cycle-1", "linked_at": datetime.now(timezone.utc) - timedelta(minutes=1)}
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


def test_reassignment_cycle_rejects_old_thread():
    doc = {"_id": ObjectId(), "gestion": {"assignment_cycle_id": "new-cycle"}}
    session = {"session_id": "123", "user_id": "owner"}
    row = {"property_id": doc["_id"], "executive_id": "owner", "session_id": "123",
           "phone": "+56912345678", "assignment_cycle_id": "old-cycle"}
    assert not wa._same_thread(row, doc, session, row["phone"])


def test_supervisor_history_never_enables_send(monkeypatch):
    owner = str(ObjectId())
    monkeypatch.setattr(wa, "_lookup_property", lambda *_: {"gestion": {"ejecutivo_id": owner}})
    monkeypatch.setattr(wa, "history", lambda *_: {"enabled": True, "can_send": True, "messages": []})
    result = wa.supervisor_history({}, "property")
    assert result["read_only"] and not result["can_send"]


def test_send_uncertainty_locks_and_never_retries(monkeypatch):
    from chatbot import crm_executive_outbound as outgoing
    monkeypatch.setenv("PROCASA_CAPTACION_WA_ENABLED", "1")
    monkeypatch.setenv("PROCASA_CAPTACION_WA_SEND_ENABLED", "1")
    owner = str(ObjectId())
    doc = {"_id": ObjectId(), "gestion": {"assignment_cycle_id": "cycle-1"}}
    phone = "+56912345678"
    user = {"telefono": "56999999999"}
    session = {"session_id": "123", "user_id": owner, "token": "fake-token"}
    row = {"_id": wa._thread_key(session, phone), "property_id": doc["_id"], "phone": phone,
           "executive_id": owner, "session_id": "123", "assignment_cycle_id": "cycle-1",
           "linked_at": datetime.now(timezone.utc)}
    db = {wa.THREADS: MagicMock(), wa.DISPATCHES: MagicMock()}
    db[wa.THREADS].find_one.return_value = row
    db[wa.THREADS].update_one.return_value = SimpleNamespace(modified_count=1)
    db[wa.DISPATCHES].find_one.return_value = None
    monkeypatch.setattr(wa, "_session_for_user", lambda *_: (user, session))
    monkeypatch.setattr(wa, "_property", lambda *_: (doc, phone))
    monkeypatch.setattr(wa, "_conflict", lambda *_: False)
    monkeypatch.setattr(outgoing, "_enabled_session_ids", lambda: {"123"})
    monkeypatch.setattr(wa, "link", lambda *_: {"status": "linked"})
    from chatbot import crm_executive_outbound_api as api
    monkeypatch.setattr(api, "_session_status", lambda *_: "connected")
    monkeypatch.setattr(outgoing, "verify_provider_sender_identity", lambda *a, **k: None)
    provider = MagicMock(side_effect=TimeoutError)
    assert wa.send(db, owner, doc["_id"], "mensaje", "request-1", post=provider) == {"status": "delivery_unknown"}
    assert db[wa.THREADS].update_one.call_count == 1
    db[wa.DISPATCHES].find_one.return_value = {"state": "delivery_unknown", "content_sha256": wa._hash("mensaje")}
    assert wa.send(db, owner, doc["_id"], "mensaje", "request-1", post=provider) == {"status": "delivery_unknown"}
    assert provider.call_count == 1


def test_raw_portal_phone_is_not_eligible():
    with pytest.raises(wa.Blocked, match="guardar_telefono_primero"):
        wa._phone({"contact_phone": "56912345678", "telefono_normalizado": "56912345678"})


def test_fallback_rejects_uncertain_attempt(monkeypatch):
    monkeypatch.setenv("PROCASA_CAPTACION_WA_ENABLED", "1")
    monkeypatch.setenv("PROCASA_CAPTACION_WA_SEND_ENABLED", "1")
    owner = str(ObjectId())
    doc = {"_id": ObjectId(), "gestion": {"assignment_cycle_id": "cycle-1"}}
    phone = "+56912345678"
    session = {"session_id": "123", "user_id": owner}
    row = {"_id": wa._thread_key(session, phone), "property_id": doc["_id"], "phone": phone,
           "executive_id": owner, "session_id": "123", "assignment_cycle_id": "cycle-1"}
    db = {wa.THREADS: MagicMock(), wa.DISPATCHES: MagicMock()}
    db[wa.THREADS].find_one.return_value = row
    db[wa.DISPATCHES].find_one.return_value = {"state": "delivery_unknown", "content_sha256": wa._hash("mensaje"),
                                             "assignment_cycle_id": "cycle-1"}
    monkeypatch.setattr(wa, "_session_for_user", lambda *_: ({}, session))
    monkeypatch.setattr(wa, "_property", lambda *_: (doc, phone))
    monkeypatch.setattr(wa, "_conflict", lambda *_: False)
    with pytest.raises(wa.Blocked, match="contingencia_no_autorizada"):
        wa.manual_fallback(db, owner, doc["_id"], "mensaje", "request-1")
    db[wa.DISPATCHES].update_one.assert_not_called()


def test_initial_echo_at_whole_second_requires_matching_dispatch(monkeypatch):
    monkeypatch.setenv("PROCASA_CAPTACION_WA_ENABLED", "1")
    owner = str(ObjectId())
    doc = {"_id": ObjectId(), "gestion": {"assignment_cycle_id": "cycle-1"}}
    phone = "+56912345678"
    session = {"session_id": "123", "user_id": owner}
    linked_at = (datetime.now(timezone.utc) - timedelta(seconds=5)).replace(microsecond=500000)
    row = {"_id": wa._thread_key(session, phone), "property_id": doc["_id"], "phone": phone,
           "executive_id": owner, "session_id": "123", "assignment_cycle_id": "cycle-1", "linked_at": linked_at}
    db = {wa.THREADS: MagicMock(), wa.MESSAGES: MagicMock(), wa.DISPATCHES: MagicMock()}
    db[wa.THREADS].find_one.return_value = row
    monkeypatch.setattr(wa, "_session_for_user", lambda *_: ({}, session))
    monkeypatch.setattr(wa, "_property", lambda *_: (doc, phone))
    monkeypatch.setattr(wa, "_conflict", lambda *_: False)
    from chatbot import executive_pilot_webhook as parser
    event = {"timestamp": linked_at.replace(microsecond=0).isoformat(),
             "timestamp_source": "provider", "provider_message_id": "first-echo",
             "from_me": True, "content": "Mensaje inicial"}
    monkeypatch.setattr(parser, "_parse_message", lambda *_: event)
    db[wa.DISPATCHES].find_one.return_value = None
    assert wa.capture_signed(db, session, phone, {}) is None
    db[wa.DISPATCHES].find_one.return_value = {"_id": "dispatch"}
    db[wa.DISPATCHES].find.return_value.limit.return_value = []
    assert wa.capture_signed(db, session, phone, {}) == "captacion_stored"
    event["from_me"] = False
    assert wa.capture_signed(db, session, phone, {}) is None


@pytest.mark.parametrize("status,expected,provider_calls", [
    ("disconnected", "manual_fallback", 0),
    ("unavailable", "retry", 0),
    ("connected", "accepted", 1),
])
def test_send_channel_decision(monkeypatch, status, expected, provider_calls):
    from chatbot import crm_executive_outbound as outgoing, crm_executive_outbound_api as api
    monkeypatch.setenv("PROCASA_CAPTACION_WA_ENABLED", "1")
    monkeypatch.setenv("PROCASA_CAPTACION_WA_SEND_ENABLED", "1")
    owner = str(ObjectId())
    doc = {"_id": ObjectId(), "gestion": {"assignment_cycle_id": "cycle-1"}}
    phone = "+56912345678"
    user = {"telefono": "56999999999"}
    session = {"session_id": "123", "user_id": owner, "token": "fake-token"}
    row = {"_id": wa._thread_key(session, phone), "property_id": doc["_id"], "phone": phone,
           "executive_id": owner, "session_id": "123", "assignment_cycle_id": "cycle-1",
           "linked_at": datetime.now(timezone.utc)}
    db = {wa.THREADS: MagicMock(), wa.DISPATCHES: MagicMock()}
    db[wa.THREADS].find_one.return_value = row
    db[wa.THREADS].update_one.return_value = SimpleNamespace(modified_count=1)
    db[wa.DISPATCHES].find_one.return_value = None
    monkeypatch.setattr(wa, "_session_for_user", lambda *_: (user, session))
    monkeypatch.setattr(wa, "_property", lambda *_: (doc, phone))
    monkeypatch.setattr(wa, "_conflict", lambda *_: False)
    monkeypatch.setattr(wa, "link", lambda *_: {"status": "linked"})
    monkeypatch.setattr(outgoing, "_enabled_session_ids", lambda: {"123"})
    monkeypatch.setattr(api, "_session_status", lambda *_: status)
    monkeypatch.setattr(outgoing, "verify_provider_sender_identity", lambda *a, **k: None)
    monkeypatch.setattr(wa, "_provider_message_id", lambda _: "receipt")
    response = SimpleNamespace(status_code=200, json=lambda: {"success": True})
    provider = MagicMock(return_value=response)
    register = MagicMock(return_value={"registered": True, "credited": True})
    monkeypatch.setattr(wa, "_register_management", register)
    result = wa.send(db, owner, doc["_id"], "mensaje", "request-1", post=provider)
    assert result["status"] == expected
    assert register.call_count == (1 if expected == "accepted" else 0)
    if expected == "accepted":
        assert result["management_registered"] and result["management_credited"]
    assert provider.call_count == provider_calls
    if provider_calls:
        assert provider.call_args.kwargs["json"]["text"] == "mensaje"
        assert provider.call_args.kwargs["headers"]["Authorization"] == "Bearer fake-token"


def test_signed_web_echo_credits_verified_manual_dispatch_only(monkeypatch):
    monkeypatch.setenv("PROCASA_CAPTACION_WA_ENABLED", "1")
    owner = str(ObjectId())
    doc = {"_id": ObjectId(), "gestion": {"assignment_cycle_id": "cycle-1"}}
    phone = "+56912345678"
    session = {"session_id": "123", "user_id": owner}
    now = datetime.now(timezone.utc) - timedelta(seconds=5)
    row = {"_id": wa._thread_key(session, phone), "property_id": doc["_id"], "phone": phone,
           "executive_id": owner, "session_id": "123", "assignment_cycle_id": "cycle-1",
           "linked_at": now - timedelta(minutes=1)}
    db = {wa.THREADS: MagicMock(), wa.MESSAGES: MagicMock(), wa.DISPATCHES: MagicMock()}
    db[wa.THREADS].find_one.return_value = row
    monkeypatch.setattr(wa, "_session_for_user", lambda *_: ({}, session))
    monkeypatch.setattr(wa, "_property", lambda *_: (doc, phone))
    monkeypatch.setattr(wa, "_conflict", lambda *_: False)
    from chatbot import executive_pilot_webhook as parser
    parsed = {"timestamp": now.isoformat(), "timestamp_source": "provider",
              "provider_message_id": "web-echo", "from_me": True, "content": "hola"}
    monkeypatch.setattr(parser, "_parse_message", lambda *_: parsed)
    register = MagicMock(return_value={"registered": True, "credited": True})
    monkeypatch.setattr(wa, "_register_management", register)
    dispatch = {"_id": "dispatch", "state": "manual_opened", "result_at": now}
    db[wa.DISPATCHES].find.return_value.limit.return_value = []
    assert wa.capture_signed(db, session, phone, {}) == "captacion_stored"
    register.assert_not_called()
    db[wa.DISPATCHES].find.return_value.limit.return_value = [dispatch, dispatch]
    assert wa.capture_signed(db, session, phone, {}) == "captacion_stored"
    register.assert_not_called()
    db[wa.DISPATCHES].find.return_value.limit.return_value = [dispatch]
    assert wa.capture_signed(db, session, phone, {}) == "captacion_stored"
    register.assert_called_once_with(db, owner, doc["_id"], "dispatch", "cycle-1", now)
    register.reset_mock()
    parsed["from_me"] = False
    wa.capture_signed(db, session, phone, {})
    register.assert_not_called()


def test_captacion_history_replaces_market_and_is_visible_without_modal():
    from pathlib import Path
    from jinja2 import Environment, FileSystemLoader
    root = Path(__file__).resolve().parents[1] / "templates"
    template = (root / "captacion_detail.html").read_text(encoding="utf-8")
    Environment(loader=FileSystemLoader(root)).get_template("captacion_detail.html")
    assert "Análisis de Mercado" not in template
    assert "Conversación con el propietario" in template
    assert template.count('id="captacionWaPanel"') == 1
    assert template.index('id="captacionWaPanel"') < template.index('id="commModal"')
    assert "text.textContent = item.content" in template
    assert "Inteligencia de Demanda" in template


@pytest.mark.parametrize("echo_source", [None, "signed_webhook"])
def test_api_receipt_and_signed_echo_display_once(echo_source):
    stamp = datetime(2026, 12, 23, 20, 23, 46, 118000, tzinfo=timezone.utc)
    scope = {"thread_id": "thread", "property_id": ObjectId(),
             "executive_id": "owner", "assignment_cycle_id": "cycle"}
    receipt = {"_id": wa._hash("123", "109793737"), "timestamp": stamp,
               "from_me": True, "content": "hola"}
    echo = {"_id": wa._hash("123", "WA-key"), "timestamp": stamp.replace(second=47, microsecond=0),
            "from_me": True, "content": "hola"}
    if echo_source:
        echo["source"] = echo_source
    dispatch = {"_id": "dispatch", "provider_message_id": "109793737",
                "result_at": stamp, "content_sha256": wa._hash("hola")}
    db = {wa.MESSAGES: MagicMock(), wa.DISPATCHES: MagicMock()}
    db[wa.DISPATCHES].find.return_value = [dispatch]
    db[wa.MESSAGES].find.return_value.limit.return_value = [receipt, echo]
    assert wa._superseded_receipts(db, scope, "123", [receipt, echo]) == {receipt["_id"]}
    # A second distinct accepted send or an ambiguous echo must not disappear.
    db[wa.DISPATCHES].find.return_value = [dispatch, {**dispatch, "_id": "second",
        "provider_message_id": "another-receipt", "result_at": stamp + timedelta(seconds=2)}]
    assert wa._superseded_receipts(db, scope, "123", [receipt, echo]) == set()
    db[wa.DISPATCHES].find.return_value = [dispatch]
    db[wa.MESSAGES].find.return_value.limit.return_value = [receipt, echo, {**echo, "_id": "other"}]
    assert wa._superseded_receipts(db, scope, "123", [receipt, echo]) == set()
    # If the echo never arrives, the accepted receipt remains visible.
    db[wa.MESSAGES].find.return_value.limit.return_value = [receipt]
    assert wa._superseded_receipts(db, scope, "123", [receipt]) == set()
    # Incoming messages never participate in receipt reconciliation.
    assert wa._superseded_receipts(db, scope, "123", [{**echo, "from_me": False}]) == set()

@pytest.mark.parametrize("list_envelope", [False, True])
def test_linked_lid_captacion_reaches_signed_webhook(monkeypatch, list_envelope):
    from chatbot import executive_whatsapp_audit as audit
    monkeypatch.setenv("PROCASA_CAPTACION_WA_ENABLED", "1")
    monkeypatch.setenv("PROCASA_EXEC_AUDIT_REVERSE_LID_ENABLED", "1")
    monkeypatch.setenv("PROCASA_VISIT_PILOT_ENABLED", "0")
    from chatbot import commercial_visit_orchestration as visits
    monkeypatch.setattr(visits, "enabled", lambda: False)
    owner, prop = str(ObjectId()), ObjectId()
    phone, lid = "+56912345678", "123456789012345@lid"
    session = {"session_id": "123", "user_id": owner, "token": "test-token"}
    doc = {"_id": prop, "gestion": {"assignment_cycle_id": "cycle"}}
    row = {"_id": wa._thread_key(session, phone), "property_id": prop, "phone": phone,
           "executive_id": owner, "session_id": "123", "assignment_cycle_id": "cycle",
           "active": True, "linked_at": datetime.now(timezone.utc) - timedelta(minutes=1)}
    db = {wa.THREADS: MagicMock(), wa.MESSAGES: MagicMock()}
    db[wa.THREADS].find.return_value.limit.return_value = [row]
    db[wa.THREADS].find_one.return_value = row
    monkeypatch.setattr(wa, "_session_for_user", lambda *_: ({}, session))
    monkeypatch.setattr(wa, "_property", lambda *_: (doc, phone))
    monkeypatch.setattr(wa, "_conflict", lambda *_: False)
    monkeypatch.setattr(audit, "_peer_phone", lambda *_: (None, lid))
    monkeypatch.setattr(audit, "_verified_lid_phone", lambda *a, **k: None)
    monkeypatch.setattr(audit, "_authorized_lead", lambda *a, **k: None)
    lookup = MagicMock(return_value=lid)
    monkeypatch.setattr(audit, "_cached_lid_from_pn", lookup)
    payload = {"event": "messages.received", "timestamp": int(datetime.now(timezone.utc).timestamp()),
               "data": {"messages": {"key": {"id": "reply-1", "fromMe": False, "remoteJid": lid},
                                      "messageBody": "Sí, me interesa"}}}
    if list_envelope:
        payload["data"]["messages"] = [payload["data"]["messages"]]
    assert audit._handle_authorized(db, session, payload, write=True) == "captacion_stored"
    lookup.assert_called_once_with(phone, session)
    assert db[wa.MESSAGES].insert_one.call_args.args[0]["property_id"] == prop
    assert db[wa.MESSAGES].insert_one.call_args.args[0]["from_me"] is False
    # A private/unmapped event never persists content.
    db[wa.MESSAGES].insert_one.reset_mock()
    lookup.return_value = "111111111111111@lid"
    assert audit._handle_authorized(db, session, payload, write=True) == "ignored"
    db[wa.MESSAGES].insert_one.assert_not_called()
    # Dry-run must not resolve a new captacion LID or store.
    lookup.reset_mock()
    assert audit._handle_authorized(db, session, payload, write=False) == "ignored"
    lookup.assert_not_called()
    db[wa.MESSAGES].insert_one.assert_not_called()


@pytest.mark.parametrize("condition", ["different_cycle", "conflicting_flow", "oversized", "duplicate_phone", "wrong_session"])
def test_linked_lid_fails_closed(monkeypatch, condition):
    from chatbot import executive_whatsapp_audit as audit
    monkeypatch.setenv("PROCASA_CAPTACION_WA_ENABLED", "1")
    monkeypatch.setenv("PROCASA_EXEC_AUDIT_REVERSE_LID_ENABLED", "1")
    owner, prop = str(ObjectId()), ObjectId()
    phone, lid = "+56912345678", "123456789012345@lid"
    session = {"session_id": "123", "user_id": owner, "token": "test-token"}
    doc = {"_id": prop, "gestion": {"assignment_cycle_id": "cycle"}}
    row = {"_id": wa._thread_key(session, phone), "property_id": prop, "phone": phone,
           "executive_id": owner, "session_id": "123", "assignment_cycle_id": "cycle"}
    current = {**session, "session_id": "999"} if condition == "wrong_session" else session
    if condition == "different_cycle":
        row["assignment_cycle_id"] = "old"
    rows = [row] * (13 if condition == "oversized" else 2 if condition == "duplicate_phone" else 1)
    db = {wa.THREADS: MagicMock()}
    db[wa.THREADS].find.return_value.limit.return_value = rows
    monkeypatch.setattr(wa, "_session_for_user", lambda *_: ({}, current))
    monkeypatch.setattr(wa, "_property", lambda *_: (doc, phone))
    monkeypatch.setattr(wa, "_conflict", lambda *_: condition == "conflicting_flow")
    lookup = MagicMock(return_value=lid)
    monkeypatch.setattr(audit, "_cached_lid_from_pn", lookup)
    assert wa.resolve_linked_lid(db, session, lid) is None
    lookup.assert_not_called()


def test_authorized_media_stores_marker_not_private_payload(monkeypatch):
    monkeypatch.setenv("PROCASA_CAPTACION_WA_ENABLED", "1")
    owner, prop = str(ObjectId()), ObjectId()
    phone = "+56912345678"
    session = {"session_id": "123", "user_id": owner}
    doc = {"_id": prop, "gestion": {"assignment_cycle_id": "cycle"}}
    row = {"_id": wa._thread_key(session, phone), "property_id": prop, "phone": phone,
           "executive_id": owner, "session_id": "123", "assignment_cycle_id": "cycle",
           "linked_at": datetime.now(timezone.utc) - timedelta(minutes=1)}
    db = {wa.THREADS: MagicMock(), wa.MESSAGES: MagicMock()}
    db[wa.THREADS].find_one.return_value = row
    monkeypatch.setattr(wa, "_session_for_user", lambda *_: ({}, session))
    monkeypatch.setattr(wa, "_property", lambda *_: (doc, phone))
    monkeypatch.setattr(wa, "_conflict", lambda *_: False)
    payload = {"event": "messages.received", "timestamp": int(datetime.now(timezone.utc).timestamp()),
               "data": {"messages": {"key": {"id": "audio-reply", "fromMe": False,
                                      "remoteJid": "56912345678@s.whatsapp.net"},
                                      "message": {"audioMessage": {"url": "PRIVATE_DATA", "mediaKey": "SECRET_DATA"}}}}}
    assert wa.capture_signed(db, session, phone, payload) == "captacion_stored"
    entry = db[wa.MESSAGES].insert_one.call_args.args[0]
    assert entry["media_marker"] == "audio" and entry["from_me"] is False
    assert "PRIVATE_DATA" not in str(entry) and "SECRET_DATA" not in str(entry)
    db[wa.MESSAGES].insert_one.reset_mock()
    payload["data"]["messages"]["key"]["remoteJid"] = "56955554444@s.whatsapp.net"
    assert wa.capture_signed(db, session, phone, payload) is None
    db[wa.MESSAGES].insert_one.assert_not_called()
    # Old/unknown timestamp cannot be converted to a valid response.
    payload["data"]["messages"]["key"]["remoteJid"] = "56912345678@s.whatsapp.net"
    payload.pop("timestamp")
    assert wa.capture_signed(db, session, phone, payload) is None
    db[wa.MESSAGES].insert_one.assert_not_called()

def test_internal_qa_reuses_capture_but_isolates_storage(monkeypatch):
    from config import Config
    monkeypatch.setenv("PROCASA_CAPTACION_WA_ENABLED", "1")
    owner, prop = str(ObjectId()), ObjectId()
    phone = "+56912345678"
    session = {"session_id": wa.QA_SESSION, "user_id": owner}
    now = datetime.now(timezone.utc)
    doc = {"_id": prop, "origen": "qa_interna", "gestion": {"ejecutivo_id": owner,
        "assignment_cycle_id": "qa-fixture", "estado": "QA_INTERNA"},
        "classification": {"state": wa.VISIBLE_CLASSIFICATION_STATES[0]},
        "details": {"whatsapp_phone": phone}}
    row = {"_id": wa._thread_key(session, phone), "property_id": prop,
        "phone": phone, "executive_id": owner, "session_id": wa.QA_SESSION,
        "assignment_cycle_id": "qa-fixture", "qa_internal": True, "active": True,
        "linked_at": now-timedelta(seconds=10), "expires_at": now+timedelta(minutes=5)}
    db = {name: MagicMock() for name in (wa.QA_PROPERTIES, wa.QA_THREADS, wa.QA_MESSAGES,
        wa.QA_DISPATCHES, Config.CAPTACION_COLLECTION_NAME, wa.THREADS,
        wa.MESSAGES, wa.DISPATCHES, "leads")}
    db[wa.QA_THREADS].find_one.return_value = row
    db[wa.QA_PROPERTIES].find.return_value.limit.return_value = [doc]
    db[wa.QA_PROPERTIES].find_one.return_value = {"_id": prop}
    db[wa.QA_DISPATCHES].find.return_value.limit.return_value = []
    db["leads"].find_one.return_value = None
    monkeypatch.setattr(wa, "_session_for_user", lambda *_: ({}, session))
    monkeypatch.setattr(wa, "_conflict", lambda *_: False)
    event = {"event": "messages.received", "timestamp": int(now.timestamp()),
        "data": {"messages": {"key": {"id": "internal-reply", "fromMe": False,
                                       "remoteJid": "56912345678@s.whatsapp.net"},
                               "messageBody": "OK"}}}
    assert wa.qa_capture_signed(db, session, phone, event) == "captacion_qa_captacion_stored"
    assert db[wa.QA_MESSAGES].insert_one.call_args.args[0]["property_id"] == prop
    assert db[wa.QA_MESSAGES].insert_one.call_args.args[0]["content"] == "OK"
    assert wa.qa_office_message(db, phone, "OK", False)
    assert wa.qa_office_message(db, phone, wa.QA_TEXT, True)
    assert not wa.qa_office_message(db, phone, "conversación distinta", False)
    assert not wa.qa_office_message(db, "+56955554444", "OK", False)
    db[wa.QA_MESSAGES].insert_one.reset_mock()
    event["data"]["messages"]["messageBody"] = "texto privado distinto"
    assert wa.qa_capture_signed(db, session, phone, event) == "captacion_qa_ignored"
    db[wa.QA_MESSAGES].insert_one.assert_not_called()
    assert wa.qa_capture_signed(db, {**session, "session_id": "999"}, phone, event) is None
    for name in (Config.CAPTACION_COLLECTION_NAME, wa.THREADS, wa.MESSAGES, wa.DISPATCHES, "leads"):
        db[name].insert_one.assert_not_called()
        db[name].update_one.assert_not_called()
    row["expires_at"] = now - timedelta(seconds=1)
    assert not wa.qa_office_message(db, phone, "OK", False)
    assert wa.qa_capture_signed(db, session, phone, event) is None
    row["expires_at"] = now + timedelta(hours=1)
    assert not wa.qa_office_message(db, phone, "OK", False)
