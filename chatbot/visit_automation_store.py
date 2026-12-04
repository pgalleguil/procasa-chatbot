"""MongoDB persistence for shared owner checks and per-visit task reservations.

No outbound network calls. Callers must authenticate the exact sender session,
verify canonical property ownership and validate provider evidence before use.
"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256

from pymongo.errors import DuplicateKeyError
from .visit_automation_policy import availability_state, owner_deadline

AVAILABILITY = "crm_visit_availability"
ACTIONS = "crm_visit_automation_actions"


def reserve_owner_check(db, *, key, code, operation, owner_identity,
                        session_id, now=None, single_question=False):
    """Only one active check per property/operation/owner, across all leads."""
    from .visit_automation_policy import availability_key
    now = now or datetime.now(timezone.utc)
    if key != availability_key(code, operation, owner_identity) or not session_id:
        raise ValueError("invalid_owner_check_scope")
    coll = db[AVAILABILITY]
    record = coll.find_one({"_id": key}) or {}
    if availability_state(record, key=key, operation=operation, now=now) != "needs_confirmation":
        return False
    # Compare the exact version read; the unique _id prevents concurrent inserts.
    old_revision = record.get("revision")
    revision = int(old_revision or 0) + 1
    query = {"_id": key, "revision": old_revision}
    fields = {"code": str(code), "operation": operation, "owner_identity": owner_identity,
              "session_id": str(session_id), "status": "reserved", "revision": revision,
              "reserved_at": now, "deadline_at": owner_deadline(now),
              "single_question": single_question is True,
              "recheck": bool(record.get("confirmed_at") and record.get("verified") is True),
              "clarification_reserved": False}
    try:
        result = coll.update_one(query, {"$set": fields, "$unset": {
            "confirmed_at": "", "verified": "", "evidence_provider_id": "",
            "request_provider_id": "", "sent_at": "", "clarification_provider_id": "",
            "reply_action": "", "reply_evidence_id": "", "reply_observed_at": "",
            "clarification_content_sha256": "", "clarification_state": "", "clarification_reason": "",
            "request_echo_id": "", "clarification_echo_id": "", "clarification_reserved_at": ""}}, upsert=not bool(record))
        return bool(result.modified_count or result.upserted_id is not None)
    except DuplicateKeyError:
        return False


def mark_owner_sent(db, *, key, revision, session_id, provider_id, now=None):
    now = now or datetime.now(timezone.utc)
    if not provider_id:
        raise ValueError("missing_provider_evidence")
    result = db[AVAILABILITY].update_one(
        {"_id": key, "revision": revision, "session_id": str(session_id), "status": "reserved"},
        {"$set": {"status": "sent", "request_provider_id": str(provider_id),
                  "sent_at": now, "deadline_at": owner_deadline(now)}})
    return bool(result.modified_count)


def mark_owner_uncertain(db, *, key, revision, session_id):
    result = db[AVAILABILITY].update_one(
        {"_id": key, "revision": revision, "session_id": str(session_id), "status": "reserved"},
        {"$set": {"status": "delivery_unknown"}})
    return bool(result.modified_count)


def record_owner_response(db, *, key, revision, owner_identity, session_id,
                          request_provider_id, evidence_provider_id, status, now=None):
    """Accept only verified, correlated replies to a specific outstanding check.

    Correlation to the request and source phone must be established outside this
    repository. An ambiguous response must never be promoted to available.
    """
    if status not in {"available", "unavailable", "suspended", "reserved_property", "price_changed"}:
        raise ValueError("unsupported_owner_response")
    if not all((owner_identity, session_id, request_provider_id, evidence_provider_id)):
        return False
    now = now or datetime.now(timezone.utc)
    result = db[AVAILABILITY].update_one(
        {"_id": key, "revision": revision, "owner_identity": owner_identity,
         "session_id": str(session_id), "request_provider_id": str(request_provider_id),
         "status": "sent", "sent_at": {"$lte": now}, "deadline_at": {"$gt": now}},
        {"$set": {"status": status, "verified": True,
                  "evidence_provider_id": str(evidence_provider_id), "confirmed_at": now}})
    return bool(result.modified_count)


def reserve_action(db, *, case_id, action, scope, now=None):
    """One durable action per semantic identity, not per model evaluation.

    scope identifies an immutable opportunity, a particular set of missing
    fields, or the specific availability revision. No raw PII in IDs.
    """
    if not all((case_id, action, scope)):
        raise ValueError("missing_action_identity")
    key = sha256(f"{case_id}:{action}:{scope}".encode()).hexdigest()
    try:
        db[ACTIONS].insert_one({"_id": key, "case_id": case_id, "action": action,
                               "scope": scope, "status": "reserved",
                               "reserved_at": now or datetime.now(timezone.utc)})
        return key
    except DuplicateKeyError:
        return None


def finish_action(db, *, key, status, reference=None, now=None):
    if status not in {"accepted", "failed", "delivery_unknown", "completed", "cancelled"}:
        raise ValueError("invalid_action_result")
    result = db[ACTIONS].update_one({"_id": key, "status": "reserved"},
        {"$set": {"status": status, "reference": reference,
                  "result_at": now or datetime.now(timezone.utc)}})
    return bool(result.modified_count)


def reserve_owner_clarification(db, *, key, revision, owner_identity, session_id,
                                request_provider_id, now=None):
    """At most one clarification per inquiry, even with concurrent callbacks."""
    now = now or datetime.now(timezone.utc)
    if not all((owner_identity, session_id, request_provider_id)):
        return False
    result = db[AVAILABILITY].update_one(
        {"_id": key, "revision": revision, "owner_identity": owner_identity,
         "session_id": str(session_id), "request_provider_id": str(request_provider_id),
         "status": "sent", "sent_at": {"$lte": now}, "deadline_at": {"$gt": now},
         "clarification_reserved": {"$ne": True}},
        {"$set": {"clarification_reserved": True, "clarification_reserved_at": now}})
    return bool(result.modified_count)
