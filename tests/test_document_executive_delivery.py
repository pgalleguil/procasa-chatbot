from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException

from chatbot.document_executive_delivery import (
    dispatch_document, document_recipient, resolve_document_sender,
)


@pytest.mark.parametrize("raw, expected", [
    ("9 1234 5678", "+56912345678"),
    ("+56 9 1234 5678", "+56912345678"),
    ("+1 202 555 0101", "+12025550101"),
])
def test_document_phone(raw, expected):
    assert document_recipient(raw) == expected


@pytest.mark.parametrize("raw", ["", "123", "123@g.us", "+56212345678"])
def test_reject_invalid_recipient(raw):
    with pytest.raises(HTTPException):
        document_recipient(raw)


def test_only_recorded_creator_session_can_send():
    users = Mock()
    users.find_one.side_effect = [
        {"username": "admin", "rol": "admin"},
        {"_id": "owner", "telefono": "+56912345678", "wasender": {"session_id": 123}},
    ]
    session = {"user_id": "owner", "session_id": "123", "token": "test"}
    with patch("chatbot.document_executive_delivery._session", return_value=session) as lookup, \
         patch("chatbot.document_executive_delivery._session_status", return_value="connected"), \
         patch("chatbot.document_executive_delivery.verify_provider_sender_identity") as verify:
        assert resolve_document_sender({"usuarios": users}, {"created_by": "owner"}, "admin") == session
        lookup.assert_called_once_with({"usuarios": users}, "123")
        verify.assert_called_once_with(session, expected_phone="+56912345678", force=True)


def test_non_owner_agent_cannot_send():
    users = Mock()
    users.find_one.return_value = {"username": "other", "rol": "agente"}
    with pytest.raises(HTTPException) as exc:
        resolve_document_sender({"usuarios": users}, {"created_by": "owner"}, "other")
    assert exc.value.status_code == 403


@pytest.mark.parametrize("state", ["disconnected", "unavailable"])
def test_unhealthy_session_requires_office_contingency(state):
    users = Mock()
    users.find_one.side_effect = [
        {"username": "owner", "rol": "agente"},
        {"_id": "owner", "telefono": "+56912345678", "wasender": {"session_id": 123}},
    ]
    with patch("chatbot.document_executive_delivery._session", return_value={"user_id": "owner"}), \
         patch("chatbot.document_executive_delivery._session_status", return_value=state):
        with pytest.raises(HTTPException) as exc:
            resolve_document_sender({"usuarios": users}, {"created_by": "owner"}, "owner")
    assert exc.value.status_code == 409


@pytest.mark.parametrize("status, body, expected", [
    (200, {"success": True, "data": {"id": "provider-1"}}, ("accepted", "provider-1", None)),
    (200, {"success": True}, ("delivery_unknown", None, "provider_id_missing")),
    (500, {}, ("delivery_unknown", None, "provider_response_unverifiable")),
    (401, {}, ("rejected", None, "authentication")),
])
def test_provider_result_is_not_assumed_sent(status, body, expected):
    post = Mock(return_value=SimpleNamespace(status_code=status, json=lambda: body))
    assert dispatch_document({"token": "owner-token"}, "+56912345678", "link", post=post) == expected
    assert post.call_count == 1
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer owner-token"


def test_network_error_does_not_retry():
    post = Mock(side_effect=TimeoutError)
    result = dispatch_document({"token": "owner-token"}, "+56912345678", "link", post=post)
    assert result[0] == "delivery_unknown"
    assert post.call_count == 1


def test_unlinked_creator_has_office_contingency():
    from chatbot.document_executive_delivery import OfficeDocumentFallback
    users = Mock()
    users.find_one.side_effect = [
        {"username": "owner", "rol": "agente"},
        {"_id": "owner", "telefono": "+56912345678"},
    ]
    with patch("chatbot.document_executive_delivery._session") as lookup:
        with pytest.raises(OfficeDocumentFallback) as exc:
            resolve_document_sender({"usuarios": users}, {"created_by": "owner"}, "owner")
        assert exc.value.reason == "session_not_linked"
        lookup.assert_not_called()


def test_wrong_sender_blocks_executive_and_requires_office():
    from chatbot.crm_executive_outbound import OutboundBlocked
    from chatbot.document_executive_delivery import OfficeDocumentFallback
    users = Mock()
    users.find_one.side_effect = [
        {"username": "owner", "rol": "agente"},
        {"_id": "owner", "telefono": "+56912345678", "wasender": {"session_id": 123}},
    ]
    with patch("chatbot.document_executive_delivery._session", return_value={"user_id": "owner"}), \
         patch("chatbot.document_executive_delivery._session_status", return_value="connected"), \
         patch("chatbot.document_executive_delivery.verify_provider_sender_identity",
               side_effect=OutboundBlocked("sender_identity_mismatch")):
        with pytest.raises(HTTPException) as exc:
            resolve_document_sender({"usuarios": users}, {"created_by": "owner"}, "owner")
        assert isinstance(exc.value, OfficeDocumentFallback)
        assert exc.value.reason == "sender_identity_mismatch"


def test_disconnected_creator_has_office_contingency():
    from chatbot.document_executive_delivery import OfficeDocumentFallback
    users = Mock()
    users.find_one.side_effect = [
        {"username": "owner", "rol": "agente"},
        {"_id": "owner", "telefono": "+56912345678", "wasender": {"session_id": 123}},
    ]
    with patch("chatbot.document_executive_delivery._session", return_value={"user_id": "owner"}), \
         patch("chatbot.document_executive_delivery._session_status", return_value="disconnected"):
        with pytest.raises(OfficeDocumentFallback):
            resolve_document_sender({"usuarios": users}, {"created_by": "owner"}, "owner")


@pytest.mark.asyncio
@pytest.mark.parametrize("collection,preflight,executive_result,office_result,expected_calls,expected_transport,expected_state", [
    ("visitas", None, ("accepted", "exec-1", None), None, ["executive"], "executive_wasender_api", "accepted"),
    ("contracts", "session_not_linked", None, ("accepted", "office-1", None), ["office"], "office_wasender_api", "accepted"),
    ("visitas", "session_disconnected", None, ("accepted", "office-1", None), ["office"], "office_wasender_api", "accepted"),
    ("contracts", "sender_identity_mismatch", None, ("accepted", "office-1", None), ["office"], "office_wasender_api", "accepted"),
    ("visitas", None, ("rejected", None, "session_disconnected"), ("accepted", "office-1", None), ["executive", "office"], "office_wasender_api", "accepted"),
    ("contracts", None, ("delivery_unknown", None, "provider_transport_uncertain"), None, ["executive"], "executive_wasender_api", "delivery_unknown"),
    ("visitas", None, ("rejected", None, "recipient_not_registered"), None, ["executive"], "executive_wasender_api", "rejected"),
    ("contracts", "session_not_linked", None, None, [], "office_wasender_api", "rejected"),
    ("visitas", "session_unavailable", None, ("delivery_unknown", None, "provider_transport_uncertain"), ["office"], "office_wasender_api", "delivery_unknown"),
])
async def test_document_routing_and_admin_incident(collection, preflight, executive_result, office_result,
                                                    expected_calls, expected_transport, expected_state):
    from datetime import datetime, timezone
    from chatbot import document_executive_delivery as mod
    executive = {"user_id": "executive", "session_id": "123", "token": "exec-token"}
    office = {"user_id": "office", "session_id": "office", "token": "office-token"}
    docs = Mock()
    docs.update_one = AsyncMock(return_value=SimpleNamespace(modified_count=1))
    document = {"_id": "doc-1", "created_by": "owner", "status": "created", "security": {"token": None}}
    calls = []
    def dispatch(session, recipient, message):
        calls.append(session["user_id"])
        return executive_result if session["user_id"] == "executive" else office_result
    resolver = Mock(return_value=executive)
    if preflight:
        resolver.side_effect = mod.OfficeDocumentFallback(preflight)
    alert = AsyncMock()
    with patch("chatbot.storage.get_db", return_value={}), \
         patch.object(mod, "resolve_document_sender", resolver), \
         patch.object(mod, "office_session", return_value=office if office_result else None), \
         patch.object(mod, "dispatch_document", side_effect=dispatch), \
         patch.object(mod, "throttle_outgoing_message", AsyncMock()), \
         patch.object(mod, "alert_document_problem", alert):
        kwargs = dict(collection=collection, document=document, username="owner", phone="+56912345678",
                      message="link", token="token", expiry=datetime.now(timezone.utc),
                      action="document_sent", server_timestamp="now", ip="ip", ua="ua")
        if expected_state == "accepted":
            result = await mod.send_document_invitation({collection: docs}, **kwargs)
            assert result["transport"] == expected_transport
        else:
            with pytest.raises(HTTPException):
                await mod.send_document_invitation({collection: docs}, **kwargs)
    assert calls == expected_calls
    final = docs.update_one.call_args.args[1]["$set"]
    assert final["whatsapp_invitation.state"] == expected_state
    if expected_transport == "office_wasender_api" or expected_state != "accepted":
        alert.assert_awaited_once()
        assert alert.call_args.kwargs["transport"] == expected_transport
        assert alert.call_args.kwargs["outcome"] == expected_state
    else:
        alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_alert_has_no_customer_link_and_records_provider_id():
    from chatbot import document_executive_delivery as mod
    docs = Mock()
    docs.update_one = AsyncMock(return_value=SimpleNamespace(modified_count=1))
    office = {"user_id": "office", "session_id": "office", "token": "office-token"}
    sender = Mock(return_value=("accepted", "admin-1", None))
    with patch("chatbot.executive_session_admin_alerts._pablo_recipient", return_value="+56912345678"), \
         patch.object(mod, "office_session", return_value=office), \
         patch.object(mod, "dispatch_document", sender), \
         patch.object(mod, "throttle_outgoing_message", AsyncMock()):
        await mod.alert_document_problem(docs, {"_id": "doc"}, db={}, collection="contracts",
            document={"_id": "doc", "created_by": "Erika", "contract_code": "PROC-TEST"},
            reason="session_not_linked", transport="office_wasender_api", outcome="accepted", attempt="test")
    assert sender.call_args.args[1] == "+56912345678"
    assert "PROC-TEST" in sender.call_args.args[2]
    assert "Erika" in sender.call_args.args[2]
    assert "WhatsApp no vinculado" in sender.call_args.args[2]
    assert "https://" not in sender.call_args.args[2]
    assert docs.update_one.call_args.args[1]["$set"]["whatsapp_invitation.admin_alert.provider_message_id"] == "admin-1"


@pytest.mark.parametrize("collection", ["visitas", "contracts"])
@pytest.mark.parametrize("kind", ["otp", "confirmation"])
@pytest.mark.parametrize("scenario,expected_calls,expected_state,expected_transport", [
    ("connected", ["exec"], "accepted", "executive_wasender_api"),
    ("disconnected", ["office"], "accepted", "office_wasender_api"),
    ("definite_rejection", ["exec", "office"], "accepted", "office_wasender_api"),
    ("uncertain", ["exec"], "delivery_unknown", "executive_wasender_api"),
    ("recipient_rejected", ["exec"], "rejected", "executive_wasender_api"),
    ("office_unavailable", [], "rejected", "office_wasender_api"),
    ("duplicate", [], "not_claimed", None),
    ("superseded", [], "superseded", None),
])
def test_commercial_document_lifecycle(collection, kind, scenario, expected_calls, expected_state, expected_transport):
    from datetime import datetime, timezone
    from chatbot import document_executive_delivery as mod
    generation = datetime.now(timezone.utc)
    doc = {"_id": "doc", "created_by": "owner", "phone": "+56912345678",
           "status": "otp_requested" if kind == "otp" else "signed"}
    docs = Mock()
    docs.find_one.side_effect = [doc, None if scenario == "superseded" else {"_id": "doc"}, {"_id": "doc"}]
    docs.update_one.return_value = SimpleNamespace(modified_count=0 if scenario == "duplicate" else 1)
    executive = {"user_id": "owner", "session_id": "133526", "token": "exec"}
    office = {"user_id": "office", "session_id": "office", "token": "office"}
    owner = Mock(return_value=executive)
    if scenario in ("disconnected", "office_unavailable"):
        owner.side_effect = mod.OfficeDocumentFallback("session_disconnected")
    sends = []
    def dispatch(session, recipient, message):
        sends.append(session["token"])
        assert recipient == doc["phone"]
        if session == executive:
            if scenario == "definite_rejection":
                return "rejected", None, "session_disconnected"
            if scenario == "uncertain":
                return "delivery_unknown", None, "provider_transport_uncertain"
            if scenario == "recipient_rejected":
                return "rejected", None, "recipient_not_registered"
        return "accepted", "provider-1", None
    with patch.object(mod, "resolve_document_owner_session", owner), \
         patch.object(mod, "office_session", return_value=None if scenario == "office_unavailable" else office), \
         patch.object(mod, "dispatch_document", side_effect=dispatch), \
         patch("chatbot.whatsapp_client.throttle_outgoing_message_sync"):
        result = mod.send_document_lifecycle({collection: docs}, collection, "doc", doc["phone"],
                                             "sensitive-test-otp" if kind == "otp" else "signed",
                                             kind, generation=generation if kind == "otp" else None)
    assert result == expected_state
    assert sends == expected_calls
    if expected_transport is None:
        return
    claim = docs.update_one.call_args_list[0].args[0]
    slot = "whatsapp_lifecycle." + kind
    if kind == "otp":
        assert claim["security.last_otp_request"] == generation
        assert claim[slot + ".generation"] == {"$ne": generation}
    else:
        assert "delivery_unknown" in claim[slot + ".state"]["$nin"]
        assert claim["notifications.whatsapp_sent_at"] is None
    update = docs.update_one.call_args.args[1]
    assert update["$set"][slot + ".state"] == expected_state
    assert update["$set"][slot + ".transport"] == expected_transport
    assert "sensitive-test-otp" not in str(update)
    if expected_state == "accepted":
        msg = update["$push"]["messages"]
        assert msg["sender_session_id"] == ("office" if expected_transport == "office_wasender_api" else "133526")
        assert msg["provider_message_id"] == "provider-1"
        assert msg["message_type"] == kind + "_sent"
        assert ("notifications.whatsapp_sent_at" in update["$set"]) == (kind == "confirmation")
    else:
        assert "messages" not in update["$push"]
        assert "notifications.whatsapp_sent_at" not in update["$set"]


def test_lifecycle_owner_resolution_does_not_require_customer_login():
    from chatbot import document_executive_delivery as mod
    users = Mock()
    users.find_one.return_value = {"_id": "owner", "telefono": "+56912345678", "wasender": {"session_id": "123"}}
    session = {"user_id": "owner", "session_id": "123", "token": "test"}
    doc = {"created_by": "owner-email", "status": "signed",
           "whatsapp_invitation": {"transport": "executive_wasender_api", "sender_user_id": "owner"}}
    with patch.object(mod, "_session", return_value=session), \
         patch.object(mod, "_session_status", return_value="connected"), \
         patch.object(mod, "verify_provider_sender_identity") as verify:
        assert mod.resolve_document_owner_session({"usuarios": users}, doc) == session
        users.find_one.assert_called_once_with({"username": "owner-email", "is_active": True, "rol": "agente"})
        verify.assert_called_once_with(session, expected_phone="+56912345678", force=True)
        doc["whatsapp_invitation"]["sender_user_id"] = "other"
        with pytest.raises(HTTPException):
            mod.resolve_document_owner_session({"usuarios": users}, doc)


@pytest.mark.parametrize("recipient,pilot", [("+56998765432", False), ("+56912345678", True)])
def test_lifecycle_rejects_recipient_changes_and_pilot_scope(recipient, pilot):
    from chatbot import document_executive_delivery as mod
    docs = Mock()
    docs.find_one.return_value = {"_id": "doc", "phone": "+56912345678", "pilot_test": pilot}
    with patch.object(mod, "dispatch_document") as dispatch, pytest.raises(HTTPException):
        mod.send_document_lifecycle({"visitas": docs}, "visitas", "doc", recipient, "message", "confirmation")
    dispatch.assert_not_called()
    docs.update_one.assert_not_called()
