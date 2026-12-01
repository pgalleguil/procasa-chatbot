"""Durable, fail-closed reservations for a future search intervention sender.

Not called by the classifier/backfill. A reservation is not a send or consent.
An uncertain attempt remains reserved and must never be retried automatically.
"""
from __future__ import annotations

from datetime import datetime, timezone

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from .search_intervention_policy import _utc
from .business_calendar import is_business_time

COLLECTION = "crm_search_intervention_ledger"


def reserve_attempt(db, *, lead_id, cycle_id, decision, now=None):
    """Atomically consume a slot before any eventual provider call.

    The key is lead-wide, not per assignment, process or message. A new
    search episode must be explicitly reviewed before resetting its budget.
    No reset is provided by this module. Conservative across reassignments.
    """
    now = now or datetime.now(timezone.utc)
    kind = decision.get("decision")
    ref = decision.get("request_ref")
    signature = decision.get("criteria_signature")
    if (not lead_id or not cycle_id or not ref or not signature
            or decision.get("execution_authorized") is not True):
        return None
    if kind not in {"CLARIFICATION_REVIEW", "ADMIN_ALERT_REVIEW"}:
        return None
    if kind == "CLARIFICATION_REVIEW":
        earliest, latest = _utc(decision.get("not_before")), _utc(decision.get("expires_at"))
        if not earliest or not latest or not earliest <= now < latest or not is_business_time(now):
            return None
        if not decision.get("draft_question") or not decision.get("question_topic") or not decision.get("latest_customer_ref"):
            return None
    # The future sender must hold its canonical lead/session lock and
    # independently re-check latest message, consent, human activity and
    # provider identity immediately before making this reservation.
    key = str(lead_id)
    coll = db[COLLECTION]
    try:
        coll.update_one({"_id": key}, {"$setOnInsert": {
            "lead_id": lead_id, "question_slots_used": 0,
            "clarification_request_refs": [], "clarification_topics": [], "alert_signatures": [],
            "created_at": now,
        }}, upsert=True)
    except DuplicateKeyError:
        pass
    query = {"_id": key, "inflight": {"$exists": False}}
    attempt = {"kind": kind, "cycle_id": str(cycle_id), "request_ref": ref,
               "criteria_signature": signature, "reserved_at": now,
               "state": "RESERVED"}
    update = {"$set": {"inflight": attempt, "updated_at": now}}
    if kind == "CLARIFICATION_REVIEW":
        reply_ref = decision["latest_customer_ref"]
        topic = decision["question_topic"]
        previous_ref = decision.get("previous_clarification_ref")
        attempt.update({"question_topic": topic, "customer_anchor_ref": reply_ref})
        query.update({"question_slots_used": 1 if previous_ref else 0,
                      "clarification_request_refs": {"$ne": reply_ref},
                      "clarification_topics": {"$ne": topic}})
        if previous_ref:
            query["last_accepted_clarification.provider_message_id"] = previous_ref
            query["last_accepted_clarification.customer_anchor_ref"] = {"$ne": reply_ref}
        update["$inc"] = {"question_slots_used": 1}
        update["$addToSet"] = {"clarification_request_refs": reply_ref,
                               "clarification_topics": topic}
    else:
        query["alert_signatures"] = {"$ne": signature}
        update["$addToSet"] = {"alert_signatures": signature}
    return coll.find_one_and_update(query, update, return_document=ReturnDocument.AFTER)


def record_definitive_result(db, *, lead_id, reservation, accepted, provider_message_id=None, now=None):
    """Release only the exact attempt on a definitive provider outcome.

    A provider timeout or uncertain result must NOT call this function.
    Rejected attempts remain counted/deduplicated for manual review.
    """
    if accepted is True and not provider_message_id:
        return False
    if accepted is not True and accepted is not False:
        return False
    now = now or datetime.now(timezone.utc)
    attempt = {**reservation, "state": "ACCEPTED" if accepted else "REJECTED",
               "provider_message_id": provider_message_id, "finished_at": now}
    values = {"updated_at": now}
    if accepted and reservation.get("kind") == "CLARIFICATION_REVIEW":
        values["last_accepted_clarification"] = attempt
    result = db[COLLECTION].update_one(
        {"_id": str(lead_id), "inflight": reservation},
        {"$unset": {"inflight": ""}, "$push": {"attempts": attempt},
         "$set": values})
    return result.modified_count == 1
