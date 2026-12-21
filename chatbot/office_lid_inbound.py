"""Narrow recovery for signed office WhatsApp inbound messages with only a LID.

No sends, CRM mutations or automatic replay of held messages. Normal PN
messages, other webhook types and executive sessions never enter this path.
"""
import re
import hmac
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor

import httpx

from chatbot.phone_utils import has_real_phone, normalize_phone_strict

HELD_COLLECTION = "chatbot_office_lid_review"
JOB_COLLECTION = "chatbot_inbound_jobs"
MAX_FRESH_SECONDS = 300
# Slow provider lookups cannot occupy the shared web or worker pools.
OFFICE_LID_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="office_lid")
_LID = re.compile(r"^[0-9]{8,25}@lid$")
_PN = re.compile(r"^\+?([0-9]{8,15})(?:@s\.whatsapp\.net)?$")


def candidate_lid(*, event, key, msg, phone):
    """Select only a direct incoming LID peer without a known phone."""
    if phone or event not in {"messages.received", "messages.upsert"}:
        return None
    if key.get("fromMe") is not False:
        return None
    lid = str(key.get("remoteJid") or "")
    if not _LID.fullmatch(lid):
        return None
    for value in (key.get("remoteJidAlt"), key.get("senderLid"),
                  msg.get("from"), msg.get("chatId")):
        value = str(value or "")
        if any(suffix in value for suffix in ("@g.us", "@broadcast", "@newsletter")):
            return None
        if _LID.fullmatch(value) and value != lid:
            return None
    return lid


def office_session_verified(*, signature_enabled, session_id, token):
    """The caller must already have validated the webhook signature."""
    return bool(signature_enabled and isinstance(token, str) and token
                and isinstance(session_id, str)
                and hmac.compare_digest(session_id.encode("utf-8"), token.encode("utf-8")))


def resolve_phone(lid, token):
    """Read-only provider lookup, authenticated with the office session only."""
    try:
        with httpx.Client(timeout=4.0, follow_redirects=False) as client:
            response = client.get(
                "https://www.wasenderapi.com/api/pn-from-lid/" + quote(lid, safe="@"),
                headers={"Authorization": "Bearer " + token},
            )
        if response.status_code != 200:
            return None
        body = response.json()
        if not isinstance(body, dict) or body.get("success") is False:
            return None
        data = body.get("data")
        pn = str(data.get("pn") or "") if isinstance(data, dict) else ""
        match = _PN.fullmatch(pn)
        if not match or not has_real_phone(match.group(1)):
            return None
        return normalize_phone_strict(match.group(1))
    except (httpx.HTTPError, ValueError, TypeError):
        return None


def prepare_inbound(db, *, lid, token, provider_id, provider_at, received_at,
                    text, lookup=resolve_phone):
    """Return (disposition, phone); all non-queued cases are held or duplicates.

    A held event is intentionally never auto-replayed. The normal durable
    queue remains the authority for idempotency when a fresh peer is resolved.
    """
    provider_id = str(provider_id or "").strip()
    if not provider_id:
        return "missing_provider_id", None
    if db[JOB_COLLECTION].find_one({"inbound_provider_message_id": provider_id}, {"_id": 1}):
        return "duplicate", None
    held = db[HELD_COLLECTION]
    if held.find_one({"_id": provider_id}, {"_id": 1}):
        return "held", None

    reason = None
    if provider_at is None:
        reason = "missing_timestamp"
    else:
        age = (received_at - provider_at).total_seconds()
        if age < -30 or age > MAX_FRESH_SECONDS:
            reason = "outside_freshness_window"

    if reason is None:
        phone = lookup(lid, token)
        if phone and has_real_phone(phone):
            return "resolved", normalize_phone_strict(phone)
        reason = "provider_mapping_unavailable"

    # Unique _id makes retries safe; $setOnInsert preserves the original evidence.
    held.update_one({"_id": provider_id}, {"$setOnInsert": {
        "lid": lid, "text": text, "provider_message_at": provider_at,
        "webhook_received_at": received_at, "reason": reason,
        "state": "review_required",
    }}, upsert=True)
    return "held", None
