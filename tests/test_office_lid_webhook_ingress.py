"""Exercise the real webhook ingress prefix without starting workers or the app."""
import ast
import asyncio
import json
import logging
import sys
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import Header, HTTPException, Request
from fastapi.responses import JSONResponse

from chatbot.webhook_event_policy import is_outbound_message_event


def build_ingress():
    source = (Path(__file__).resolve().parents[1] / "webhook.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {"_normalize_webhook_phone", "_remote_peer_phone", "_is_non_inbound_send_event", "webhook"}
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
             and n.name in names]
    webhook = next(n for n in nodes if n.name == "webhook")
    webhook.decorator_list = []
    # Stop immediately before any commercial side effects, but after original
    # executive filtering, group checks and strict phone validation.
    end = next(i for i, node in enumerate(webhook.body)
               if isinstance(node, ast.ImportFrom) and node.module == "chatbot"
               and any(a.name == "visit_pilot" for a in node.names))
    webhook.body = webhook.body[:end] + [ast.Return(value=ast.Dict(
        keys=[ast.Constant("phone"), ast.Constant("from_me")],
        values=[ast.Name(id="phone", ctx=ast.Load()), ast.Name(id="from_me", ctx=ast.Load())]))]
    g = dict(asyncio=asyncio, json=json, time=time, datetime=datetime, timezone=timezone,
             Header=Header, Request=Request, HTTPException=HTTPException, JSONResponse=JSONResponse,
             logger=logging.getLogger("test.office_lid"), _WEB_THREAD_POOL=None,
             Config=types.SimpleNamespace(WASENDER_WEBHOOK_SECRET="fixture-secret",
                                          WASENDER_TOKEN="fixture-office"),
             is_outbound_message_event=is_outbound_message_event,
             background_tasks_status={}, get_user_by_phone=lambda phone: None)
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
                 "webhook_ingress", "exec"), g)
    return g["webhook"]


class WebhookLidIngressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.webhook = build_ingress()
        storage = types.ModuleType("chatbot.storage")
        storage.get_db = MagicMock(return_value={})
        self.storage_patch = patch.dict(sys.modules, {"chatbot.storage": storage})
        self.storage_patch.start()
        self.addCleanup(self.storage_patch.stop)
        self.prepare_patch = patch("chatbot.office_lid_inbound.prepare_inbound",
                                   return_value=("resolved", "+56912345678"))
        self.prepare = self.prepare_patch.start()
        self.addCleanup(self.prepare_patch.stop)

    async def call(self, *, signature="fixture-secret", session="fixture-office",
                   jid="123456789123456@lid", sender="", from_me=False, age=1):
        payload = {"event": "messages.received", "sessionId": session,
                   "data": {"messages": {"key": {"id": "fixture-id", "fromMe": from_me,
                      "remoteJid": jid, "senderPn": sender, "cleanedSenderPn": sender},
                      "messageTimestamp": int(time.time()) - age, "messageBody": "Hola"}}}
        req = MagicMock()
        req.body = AsyncMock(return_value=json.dumps(payload).encode())
        result = await self.webhook(req, signature)
        return json.loads(result.body) if isinstance(result, JSONResponse) else result

    async def test_fresh_lid_runs_through_original_guards(self):
        self.assertEqual(await self.call(), {"phone": "+56912345678", "from_me": False})
        self.prepare.assert_called_once()
        self.assertEqual(self.prepare.call_args.kwargs["provider_id"], "fixture-id")

    async def test_old_held_before_commercial_flow(self):
        self.prepare.return_value = ("held", None)
        self.assertEqual(await self.call(age=297030), {"status": "office_lid_held"})
        self.prepare.assert_called_once()

    async def test_normal_pn_untouched(self):
        self.assertEqual(await self.call(jid="56912345678@s.whatsapp.net"),
                         {"phone": "+56912345678", "from_me": False})
        self.assertEqual(await self.call(sender="56912345678"),
                         {"phone": "+56912345678", "from_me": False})
        self.prepare.assert_not_called()

    async def test_invalid_signature_and_wrong_session_do_not_resolve(self):
        with self.assertRaises(HTTPException) as rejected:
            await self.call(signature="invalid")
        self.assertEqual(rejected.exception.status_code, 401)
        self.assertEqual(await self.call(session="executive"), {"status": "invalid phone"})
        self.prepare.assert_not_called()

    async def test_group_does_not_resolve(self):
        self.assertEqual(await self.call(jid="123456789@g.us"), {"status": "group message ignored"})
        self.prepare.assert_not_called()

    async def test_duplicate_never_reaches_commercial_flow(self):
        self.prepare.return_value = ("duplicate", None)
        self.assertEqual(await self.call(), {"status": "office_lid_duplicate"})

    async def test_db_failure_returns_retryable_status(self):
        self.prepare.side_effect = RuntimeError("test")
        with self.assertRaises(HTTPException) as rejected:
            await self.call()
        self.assertEqual(rejected.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
