import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from chatbot.office_lid_inbound import (
    HELD_COLLECTION, JOB_COLLECTION, candidate_lid, office_session_verified,
    prepare_inbound, resolve_phone,
)

LID = "123456789123456@lid"
PHONE = "+56912345678"
TOKEN = "test-office-token"
NOW = datetime(2026, 12, 21, 12, 6, tzinfo=timezone.utc)


class Collection:
    def __init__(self):
        self.docs = {}
        self.writes = 0

    def find_one(self, query, projection):
        return next((d for d in self.docs.values()
                     if all(d.get(k) == v for k, v in query.items())), None)

    def update_one(self, query, update, upsert):
        self.writes += 1
        assert upsert
        self.docs.setdefault(query["_id"], {**query, **update["$setOnInsert"]})


class OfficeLidTests(unittest.TestCase):
    def setUp(self):
        self.db = {HELD_COLLECTION: Collection(), JOB_COLLECTION: Collection()}
        self.lookup = MagicMock(return_value=PHONE)

    def candidate(self, **overrides):
        return candidate_lid(**{
            "event": "messages.received", "key": {"remoteJid": LID, "fromMe": False},
            "msg": {}, "phone": "", **overrides,
        })

    def prepare(self, **overrides):
        return prepare_inbound(self.db, **{
            "lid": LID, "token": TOKEN, "provider_id": "provider-1",
            "provider_at": NOW - timedelta(seconds=2), "received_at": NOW,
            "text": "Hola", "lookup": self.lookup, **overrides,
        })

    def test_only_explicit_inbound_lid(self):
        self.assertEqual(self.candidate(), LID)
        self.assertEqual(self.candidate(event="messages.upsert"), LID)
        for key in ({"remoteJid": LID, "fromMe": True}, {"remoteJid": LID},
                    {"remoteJid": "56912345678@s.whatsapp.net", "fromMe": False},
                    {"remoteJid": "123456789@g.us", "fromMe": False},
                    {"remoteJid": LID, "fromMe": False, "senderLid": "987654321@lid"}):
            self.assertIsNone(self.candidate(key=key))
        self.assertIsNone(self.candidate(phone=PHONE))
        self.assertIsNone(self.candidate(event="message.sent"))
        self.assertIsNone(self.candidate(event="messages.update"))
        self.assertIsNone(self.candidate(msg={"chatId": "123456789@g.us"}))

    def test_only_signed_matching_office_session(self):
        for signature, session, token, expected in [
            (True, TOKEN, TOKEN, True), (False, TOKEN, TOKEN, False),
            (True, "executive", TOKEN, False), (True, None, TOKEN, False),
            (True, "", "", False),
        ]:
            self.assertEqual(office_session_verified(signature_enabled=signature,
                session_id=session, token=token), expected)

    def test_fresh_resolved_routes_to_existing_queue(self):
        self.assertEqual(self.prepare(), ("resolved", PHONE))
        self.lookup.assert_called_once_with(LID, TOKEN)
        self.assertEqual(self.db[HELD_COLLECTION].writes, 0)

    def test_old_incident_held_no_provider_call_and_idempotent(self):
        old = NOW - timedelta(hours=82, minutes=30)
        self.assertEqual(self.prepare(provider_at=old), ("held", None))
        self.assertEqual(self.prepare(provider_at=old), ("held", None))
        self.lookup.assert_not_called()
        doc = self.db[HELD_COLLECTION].docs["provider-1"]
        self.assertEqual(doc["reason"], "outside_freshness_window")
        self.assertEqual(doc["text"], "Hola")
        self.assertEqual(self.db[HELD_COLLECTION].writes, 1)

    def test_queue_duplicate_no_lookup_or_hold(self):
        self.db[JOB_COLLECTION].docs["existing"] = {
            "_id": "existing", "inbound_provider_message_id": "provider-1"}
        self.assertEqual(self.prepare(), ("duplicate", None))
        self.lookup.assert_not_called()
        self.assertFalse(self.db[HELD_COLLECTION].docs)

    def test_unmapped_held_never_automatically_replayed(self):
        self.lookup.return_value = None
        self.assertEqual(self.prepare(), ("held", None))
        self.lookup.return_value = PHONE
        self.assertEqual(self.prepare(), ("held", None))
        self.lookup.assert_called_once()
        self.assertEqual(self.db[HELD_COLLECTION].docs["provider-1"]["reason"],
                         "provider_mapping_unavailable")

    def test_missing_or_future_timestamp_not_sent(self):
        self.assertEqual(self.prepare(provider_at=None), ("held", None))
        self.assertEqual(self.prepare(provider_id="future",
            provider_at=NOW + timedelta(minutes=1)), ("held", None))
        self.lookup.assert_not_called()

    def test_no_id_never_guesses_identity(self):
        self.assertEqual(self.prepare(provider_id=None), ("missing_provider_id", None))
        self.lookup.assert_not_called()
        self.assertFalse(self.db[HELD_COLLECTION].docs)

    def test_storage_failure_propagates(self):
        self.db[JOB_COLLECTION].find_one = MagicMock(side_effect=RuntimeError("offline"))
        with self.assertRaises(RuntimeError):
            self.prepare()
        self.lookup.assert_not_called()

    @patch("chatbot.office_lid_inbound.httpx.Client")
    def test_provider_uses_only_office_token_and_valid_mapping(self, client):
        http = client.return_value.__enter__.return_value
        response = http.get.return_value
        response.status_code = 200
        response.json.return_value = {"success": True, "data": {"pn": "56912345678@s.whatsapp.net"}}
        self.assertEqual(resolve_phone(LID, TOKEN), PHONE)
        http.get.assert_called_once_with(
            "https://www.wasenderapi.com/api/pn-from-lid/" + LID,
            headers={"Authorization": "Bearer " + TOKEN})
        client.assert_called_once_with(timeout=4.0, follow_redirects=False)

    @patch("chatbot.office_lid_inbound.httpx.Client")
    def test_provider_error_or_lid_not_a_phone(self, client):
        response = client.return_value.__enter__.return_value.get.return_value
        response.status_code = 200
        for body in ({"success": False}, {"data": {"pn": LID}}, {"data": {"pn": "56900000000"}},
                     {"data": {"pn": "junk"}}, [], {"data": {}}):
            response.json.return_value = body
            self.assertIsNone(resolve_phone(LID, TOKEN))
        response.status_code = 429
        self.assertIsNone(resolve_phone(LID, TOKEN))


if __name__ == "__main__":
    unittest.main()
