"""Durable, idempotent inbound queue for chatbot responses.

The webhook is only a producer.  This module owns batching, claiming, LLM
execution and provider delivery so an inbound message can never enter two
response pipelines.
"""
from __future__ import annotations

from .message_scope import office_messages

import asyncio
import inspect
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

from pymongo import ASCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError

logger = logging.getLogger(__name__)

JOB_COLLECTION = "chatbot_inbound_jobs"
KIND_JOB = "inbound_job"
KIND_BATCH = "response_batch"
ST_RECEIVED = "received"
ST_BATCHING = "batching"
ST_PENDING = "pending"
ST_PROCESSING = "processing"
ST_RESPONDED = "responded"
ST_FAILED_RETRYABLE = "failed_retryable"
ST_FAILED_TERMINAL = "failed_terminal"
ST_DELIVERY_UNKNOWN = "delivery_unknown"
TERMINAL_STATES = (ST_RESPONDED, ST_FAILED_TERMINAL, ST_DELIVERY_UNKNOWN)
ACTIVE_BATCH_STATES = (ST_BATCHING, ST_PENDING, ST_PROCESSING, ST_FAILED_RETRYABLE)
ID_LIKE_RE = re.compile(r"^(?:[0-9a-f]{24}|[0-9a-f-]{32,36}|[A-Za-z0-9_-]{40,})$", re.I)


def utc_now():
    return datetime.now(timezone.utc)


def _as_utc(value):
    """Mongo may return naive UTC datetimes depending on client configuration."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _as_comparable(value, reference):
    normalized = _as_utc(value)
    return normalized.replace(tzinfo=None) if reference.tzinfo is None else normalized


def _valid_text(value):
    text = str(value or "").strip()
    return text if text and not ID_LIKE_RE.fullmatch(text) else None


def ensure_queue_indexes(db):
    coll = db[JOB_COLLECTION]
    coll.create_index(
        [("inbound_provider_message_id", ASCENDING)],
        unique=True,
        partialFilterExpression={"kind": KIND_JOB},
        name="uniq_inbound_provider_message",
    )
    coll.create_index(
        [("kind", ASCENDING), ("state", ASCENDING), ("window_end_at", ASCENDING)],
        name="batch_claim",
    )
    # Exactly one active batch may exist for a conversation across webhook
    # producers, workers and service instances.  The unique constraint is the
    # concurrency boundary; the read below is only a recovery path after E11000.
    coll.create_index(
        [("active_conversation_key", ASCENDING)], unique=True,
        partialFilterExpression={"kind": KIND_BATCH, "active_conversation_key": {"$exists": True}},
        name="uniq_active_chatbot_batch",
    )


def cancel_pending_batches_for_human(db, *, phone, takeover_at=None):
    """Cancel unsent pending batches; processing batches are cut off at delivery."""
    now = takeover_at or utc_now()
    result = db[JOB_COLLECTION].update_many(
        {"kind": KIND_BATCH, "phone": phone,
         "state": {"$in": [ST_BATCHING, ST_PENDING, ST_FAILED_RETRYABLE]},
         "outbound_provider_message_id": {"$exists": False}},
        {"$set": {"state": ST_FAILED_TERMINAL,
                  "last_error": "human_takeover_before_delivery",
                  "updated_at": now},
         "$unset": {"active_conversation_key": "", "next_attempt_at": ""}},
    )
    return result.modified_count


def _human_takeover_after_batch_start(db, *, phone, started_at):
    try:
        lead = db["leads"].find_one(
            {"phone": phone}, {"human_takeover_at": 1, "lifecycle.human_takeover_at": 1, "is_paused": 1}
        ) or {}
    except (KeyError, AssertionError, AttributeError):
        # Minimal queue-only test doubles and isolated queue consumers do not
        # necessarily expose the leads repository.
        return False
    # A paused conversation must also suppress batches generated before handoff.
    if lead.get("is_paused") is True:
        return True
    takeover = lead.get("human_takeover_at") or (lead.get("lifecycle") or {}).get("human_takeover_at")
    if not takeover:
        return False
    try:
        takeover = _as_utc(takeover if hasattr(takeover, "tzinfo") else datetime.fromisoformat(str(takeover)))
        started = _as_utc(started_at if hasattr(started_at, "tzinfo") else datetime.fromisoformat(str(started_at)))
        return takeover >= started
    except (TypeError, ValueError, AttributeError):
        # A malformed cutoff must not suppress a response silently.
        return False


def _recent_bot_response_is_duplicate(db, *, phone, response):
    try:
        from .conversation_policy import is_substantial_duplicate
    except ImportError:
        from chatbot.conversation_policy import is_substantial_duplicate

    try:
        lead = db["leads"].find_one({"phone": phone}, {"messages": 1}) or {}
    except (KeyError, AssertionError, AttributeError):
        return False
    assistant_messages = [
        str(item.get("content") or "") for item in office_messages(lead.get("messages"))
        if item.get("role") == "assistant"
        and item.get("delivery_status") not in {"generated", "provider_attempt", "suppressed", "delivery_unknown"}
    ]
    # process_user_message persists the just-generated message before queue
    # delivery. Exclude that one instance and compare against prior responses.
    if assistant_messages and assistant_messages[-1].strip() == str(response or "").strip():
        assistant_messages = assistant_messages[:-1]
    return is_substantial_duplicate(response, assistant_messages[-5:])


def _update_generated_response(db, *, phone, batch_id, status, content=None,
                               generation_id=None, provider_message_id=None):
    """Reconcile the generated lead message with the durable delivery state."""
    try:
        from .storage import update_generated_response_delivery
    except ImportError:
        from chatbot.storage import update_generated_response_delivery
    try:
        return update_generated_response_delivery(
            phone, db=db, batch_id=batch_id, status=status, content=content,
            generation_id=generation_id, provider_message_id=provider_message_id,
        )
    except (KeyError, AssertionError, AttributeError):
        # Queue-only test doubles may not expose the leads collection.
        return False


def _lead_event_context(db, claimed):
    # The batch carries canonical IDs when the producer has them. Do not add a
    # synchronous lead lookup to the delivery critical path.
    return {
        "batch_id": claimed.get("_id"),
        "lead_id": claimed.get("lead_id"),
        "conversation_id": claimed.get("conversation_id"),
    }


def _batch_settings(max_wait_seconds=None):
    quiet = max(int(os.getenv("CHATBOT_BATCH_QUIET_SECONDS", "15")), 1)
    maximum = max(int(os.getenv("CHATBOT_BATCH_MAX_WAIT_SECONDS", str(max_wait_seconds or 60))), quiet)
    return quiet, maximum


def _conversation_key(phone, conversation_id=None):
    return f"conversation:{conversation_id}" if conversation_id else f"phone:{phone}"


def _release_terminal_conversation_lock(coll, conversation_key, now):
    """Release a stale active key left by a terminal batch from older paths."""
    return coll.update_many(
        {"kind": KIND_BATCH, "active_conversation_key": conversation_key,
         "state": {"$in": list(TERMINAL_STATES)}},
        {"$unset": {"active_conversation_key": ""}, "$set": {"updated_at": now}},
    )


def create_inbound_job(
    db,
    *,
    inbound_provider_message_id,
    conversation_id=None,
    lead_id=None,
    phone,
    text,
    received_at=None,
    provider_message_at=None,
    webhook_received_at=None,
    is_from_me=False,
    max_wait_seconds=None,
    _sealed_attach_retries=0,
):
    """Idempotently persist one inbound and attach it to one durable batch."""
    provider_id = str(inbound_provider_message_id or "").strip()
    clean_text = _valid_text(text)
    if not provider_id:
        raise ValueError("inbound_provider_message_id_required")
    if not clean_text:
        raise ValueError("invalid_inbound_text")
    if is_from_me:
        raise ValueError("outbound_message_not_queueable")

    now = received_at or utc_now()
    coll = db[JOB_COLLECTION]
    try:
        lead = db["leads"].find_one({"phone": phone}, {"_id": 1, "conversation_id": 1}) or {}
        lead_id = lead_id or (str(lead.get("_id")) if lead.get("_id") else None)
        conversation_id = conversation_id or lead.get("conversation_id")
    except (KeyError, AssertionError, AttributeError):
        pass
    job_id = str(uuid.uuid4())
    job = {
        "_id": job_id,
        "kind": KIND_JOB,
        "inbound_provider_message_id": provider_id,
        "conversation_id": conversation_id,
        "lead_id": lead_id,
        "phone": phone,
        "received_at": now,
        "text": clean_text,
        "state": ST_RECEIVED,
        "attempts": 0,
        "is_from_me": False,
        "created_at": now,
        "updated_at": now,
        "message_domain": "chatbot",
        "message_type": "inbound_message",
        "recipient_role": "client",
        "state_source": JOB_COLLECTION,
        "responsible_service": "chatbot_response_delivery",
        "idempotency_key": f"chatbot:inbound:{provider_id}",
    }
    if provider_message_at is not None:
        job["provider_message_at"] = _as_utc(provider_message_at)
    if webhook_received_at is not None:
        job["webhook_received_at"] = _as_utc(webhook_received_at)
    if provider_message_at is not None and webhook_received_at is not None:
        job["provider_ingress_delay_seconds"] = round(
            (_as_utc(webhook_received_at) - _as_utc(provider_message_at)).total_seconds(), 3
        )
    try:
        coll.insert_one(job)
        if job.get("provider_ingress_delay_seconds", 0) >= 120:
            logger.warning(
                "[CHATBOT_INGRESS_DELAY] provider_message_id=%s delay_seconds=%s",
                provider_id, job["provider_ingress_delay_seconds"],
            )
    except DuplicateKeyError:
        existing = coll.find_one({
            "kind": KIND_JOB,
            "inbound_provider_message_id": provider_id,
        })
        if not existing:
            raise
        # A webhook retry may arrive while the first producer is between the
        # job insert and its batch attach.  Reuse a fully attached job, but
        # continue through the attach path when the first attempt left it
        # unbatched so the retry can repair that durable state.
        if existing.get("batch_id"):
            return existing["_id"]
        job_id = existing["_id"]

    quiet_seconds, maximum_wait_seconds = _batch_settings(max_wait_seconds)
    conversation_key = _conversation_key(phone, conversation_id)
    # Repair any terminal legacy batch before looking for an active one.  A
    # terminal result can never accept another inbound message.
    _release_terminal_conversation_lock(coll, conversation_key, now)
    # The unique partial index makes this insert atomic across processes.  A
    # competing producer gets E11000 and attaches to the winning active batch.
    batch = coll.find_one({
        "kind": KIND_BATCH,
        "active_conversation_key": conversation_key,
        "state": {"$in": list(ACTIVE_BATCH_STATES)},
    })
    if batch is None:
        batch_id = f"batch:{uuid.uuid4()}"
        try:
            coll.insert_one({
                "_id": batch_id,
                "kind": KIND_BATCH,
                "phone": phone,
                "conversation_id": conversation_id,
                "lead_id": lead_id,
                "active_conversation_key": conversation_key,
                # Seed the first job before the separate job-state update. A
                # worker can claim between those two writes; an empty batch
                # must never be mistaken for an invalid customer snapshot.
                "job_ids": [job_id],
                "state": ST_BATCHING,
                "attempts": 0,
                "conversation_sequence": 0,
                "window_started_at": now,
                "last_message_at": now,
                "window_end_at": now + timedelta(seconds=quiet_seconds),
                "max_window_end_at": now + timedelta(seconds=maximum_wait_seconds),
                "created_at": now,
                "updated_at": now,
                "delivery_attempts": [],
                "message_domain": "chatbot",
                "message_type": "chatbot_response",
                "recipient_role": "client",
                "state_source": JOB_COLLECTION,
                "responsible_service": "chatbot_response_delivery",
                "idempotency_key": f"chatbot:batch:{batch_id}",
            })
        except DuplicateKeyError:
            _release_terminal_conversation_lock(coll, conversation_key, now)
            batch = coll.find_one({"kind": KIND_BATCH, "active_conversation_key": conversation_key,
                                   "state": {"$in": list(ACTIVE_BATCH_STATES)}})
            if batch is None:
                raise
        else:
            batch = coll.find_one({"_id": batch_id})
    batch_id = batch["_id"]

    attached = coll.update_one(
        {"_id": job_id, "kind": KIND_JOB, "state": ST_RECEIVED},
        {"$set": {"state": ST_BATCHING, "batch_id": batch_id, "updated_at": now}},
    )
    if attached.modified_count != 1:
        # The legacy worker can win the attach race after the job insert. The
        # webhook producer must acknowledge that idempotent outcome instead of
        # returning 503, which otherwise causes provider redelivery and a
        # second durable path. Only accept the race when the persisted job
        # already points to this exact batch.
        attached_job = coll.find_one({"_id": job_id, "kind": KIND_JOB}) or {}
        attached_batch_id = attached_job.get("batch_id")
        if not attached_batch_id:
            raise RuntimeError("inbound_job_attach_failed")
        if attached_batch_id != batch_id:
            # A compatibility worker may have won the race and attached the
            # job to another durable batch.  The producer batch created above
            # must not remain claimable with the same inbound in its snapshot.
            coll.update_one(
                {"_id": batch_id, "kind": KIND_BATCH,
                 "state": {"$in": list(ACTIVE_BATCH_STATES)}},
                {"$set": {"state": ST_FAILED_TERMINAL,
                           "last_error": "superseded_inbound_attach_race",
                           "updated_at": now},
                 "$unset": {"active_conversation_key": ""}},
            )
        if job_id not in (coll.find_one({"_id": attached_batch_id}, {"job_ids": 1}) or {}).get("job_ids", []):
            coll.update_one(
                {"_id": attached_batch_id, "kind": KIND_BATCH},
                {"$addToSet": {"job_ids": job_id}},
            )
        return job_id
    # A message may arrive while LLM generation is active.  It still attaches
    # to the same active batch and advances its sequence; the worker will mark
    # its stale snapshot and regenerate before provider delivery.
    maximum_deadline = _as_comparable(batch.get("max_window_end_at", now + timedelta(seconds=maximum_wait_seconds)), now)
    previous_deadline = _as_comparable(batch.get("window_end_at", now + timedelta(seconds=quiet_seconds)), now)
    current_deadline = min(
        now + timedelta(seconds=quiet_seconds),
        maximum_deadline,
    )
    linked = coll.update_one(
        {"_id": batch_id, "kind": KIND_BATCH, "active_conversation_key": conversation_key},
        {"$addToSet": {"job_ids": job_id}, "$set": {
            "updated_at": now, "last_message_at": now,
            "window_end_at": max(previous_deadline, current_deadline),
        }, "$inc": {"conversation_sequence": 1}},
    )
    if linked.matched_count != 1:
        # An outbound response can seal this batch between the producer's
        # lookup and job attachment. Its active key is then released so a
        # fresh batch can accept this inbound. Never return success for a job
        # that the sealed snapshot did not include.
        restored = coll.update_one(
            {"_id": job_id, "kind": KIND_JOB, "batch_id": batch_id,
             "state": ST_BATCHING},
            {"$set": {"state": ST_RECEIVED, "updated_at": now},
             "$unset": {"batch_id": ""}},
        )
        if restored.matched_count != 1 or _sealed_attach_retries >= 3:
            raise RuntimeError("inbound_job_raced_with_delivery_seal")
        return create_inbound_job(
            db, inbound_provider_message_id=provider_id,
            conversation_id=conversation_id, lead_id=lead_id,
            phone=phone, text=clean_text, received_at=now,
            provider_message_at=provider_message_at,
            webhook_received_at=webhook_received_at,
            max_wait_seconds=max_wait_seconds,
            _sealed_attach_retries=_sealed_attach_retries + 1,
        )
    return job_id


def batch_inbound_jobs(db, *, phone, batch_id=None, max_wait_seconds=15, now=None):
    """Compatibility entry point; attach legacy received jobs without closing early."""
    now = now or utc_now()
    coll = db[JOB_COLLECTION]
    jobs = list(coll.find({
        "kind": {"$in": [KIND_JOB, None]},
        "phone": phone,
        "state": ST_RECEIVED,
        "is_from_me": False,
        # This compatibility function is only for pre-domain legacy rows.
        # Canonical webhook rows must never be picked up by it.
        "$or": [{"message_domain": {"$exists": False}},
                {"message_domain": None}],
    }).sort("received_at", ASCENDING))
    if not jobs:
        return None
    first = jobs[0]
    conversation_key = _conversation_key(phone, first.get("conversation_id"))
    existing_batch = coll.find_one({
        "kind": KIND_BATCH,
        "active_conversation_key": conversation_key,
        "state": {"$in": list(ACTIVE_BATCH_STATES)},
    })
    # The compatibility worker may race the canonical producer after the job
    # insert. Reuse the producer's active batch when it already exists.
    batch_id = (existing_batch or {}).get("_id") or batch_id or f"batch:{uuid.uuid4()}"
    window_end = first.get("received_at", now) + timedelta(seconds=max_wait_seconds)
    batch = existing_batch or {
        "_id": batch_id,
        "kind": KIND_BATCH,
        "phone": phone,
        "conversation_id": first.get("conversation_id"),
        "lead_id": first.get("lead_id"),
        "active_conversation_key": conversation_key,
        # Populate the batch before changing job states. claim_pending_batch
        # accepts the short-lived received state, so a concurrent claim gets a
        # real snapshot rather than terminalizing an empty batch.
        "job_ids": [job["_id"] for job in jobs],
        "state": ST_BATCHING,
        "attempts": 0,
        # The attach loop increments this for each state transition below.
        # Start at zero so a seeded snapshot is not double-counted.
        "conversation_sequence": 0,
        "window_end_at": window_end,
        "created_at": now,
        "updated_at": now,
        "delivery_attempts": [],
        "message_domain": "chatbot",
        "message_type": "chatbot_response",
        "recipient_role": "client",
        "state_source": JOB_COLLECTION,
        "responsible_service": "chatbot_response_delivery",
        "idempotency_key": f"chatbot:batch:{batch_id}",
    }
    if existing_batch is None:
        try:
            coll.insert_one(batch)
        except DuplicateKeyError:
            # A canonical producer won the unique conversation-key race.
            # Continue by attaching to its durable batch instead of surfacing
            # a transient webhook failure.
            batch = coll.find_one({
                "kind": KIND_BATCH,
                "active_conversation_key": conversation_key,
                "state": {"$in": list(ACTIVE_BATCH_STATES)},
            })
            if batch is None:
                raise
            batch_id = batch["_id"]
    for job in jobs:
        updated = coll.update_one(
            {"_id": job["_id"], "state": ST_RECEIVED},
            {"$set": {"kind": KIND_JOB, "state": ST_BATCHING,
                      "batch_id": batch_id, "updated_at": now,
                      "message_domain": "chatbot"}},
        )
        if updated.modified_count:
            coll.update_one(
                {"_id": batch_id},
                {"$addToSet": {"job_ids": job["_id"]},
                 "$inc": {"conversation_sequence": 1}},
            )
    return coll.find_one({"_id": batch_id})


def claim_pending_batch(db, *, worker_id, lease_seconds=120, now=None):
    """Atomically claim a due, undelivered batch and freeze its message snapshot."""
    now = now or utc_now()
    coll = db[JOB_COLLECTION]
    query = {
        "kind": KIND_BATCH,
        "message_domain": "chatbot",
        "state": {"$in": [ST_BATCHING, ST_PENDING, ST_FAILED_RETRYABLE]},
        "window_end_at": {"$lte": now},
        "outbound_provider_message_id": {"$exists": False},
        "accepted_delivery_token": {"$exists": False},
        "$and": [
            {"$or": [{"lease_until": {"$exists": False}}, {"lease_until": {"$lte": now}}]},
            {"$or": [{"next_attempt_at": {"$exists": False}}, {"next_attempt_at": {"$lte": now}}]},
        ],
    }
    candidate = coll.find_one(query, sort=[("window_end_at", ASCENDING)])
    if not candidate:
        return None
    jobs = list(coll.find({
        "_id": {"$in": candidate.get("job_ids", [])},
        "kind": KIND_JOB,
        # The compatibility producer adds message_domain in the same attach
        # window. Accept a legacy missing value only for these inbound jobs;
        # never mix an explicitly different domain into the chatbot queue.
        "$or": [{"message_domain": "chatbot"},
                {"message_domain": {"$exists": False}}],
        # ``batch_inbound_jobs`` historically wrote the batch and job state in
        # two operations. Include received jobs during that compatibility
        # window so a concurrent claim still freezes a valid snapshot.
        "state": {"$in": [ST_RECEIVED, ST_BATCHING, ST_PENDING, ST_FAILED_RETRYABLE]},
    }).sort("received_at", ASCENDING))
    messages = [
        {"job_id": job["_id"], "provider_id": job.get("inbound_provider_message_id"),
         "text": _valid_text(job.get("text")), "received_at": job.get("received_at")}
        for job in jobs
    ]
    if not candidate.get("job_ids"):
        # An empty batch may be observed transiently while a legacy producer
        # is completing its attach. Leave it claimable and visible to health;
        # never convert that race into a terminal customer failure.
        return None
    if not messages or any(not item["text"] for item in messages):
        coll.update_one(
            {"_id": candidate["_id"], "state": candidate["state"]},
            {"$set": {"state": ST_FAILED_TERMINAL, "last_error": "invalid_or_empty_snapshot",
                      "updated_at": now}, "$unset": {"active_conversation_key": ""}},
        )
        return None
    delivery_token = candidate.get("delivery_token") or str(uuid.uuid4())
    return coll.find_one_and_update(
        {"_id": candidate["_id"], "state": candidate["state"],
         "$or": [{"lease_until": {"$exists": False}}, {"lease_until": {"$lte": now}}]},
        {"$set": {
            "state": ST_PROCESSING,
            "lease_owner": worker_id,
            "lease_until": now + timedelta(seconds=lease_seconds),
            "processing_started_at": now,
            "updated_at": now,
            "snapshot": messages,
            "combined_text": "\n".join(item["text"] for item in messages),
            "snapshot_at": now,
            "snapshot_sequence": candidate.get("conversation_sequence", 0),
            "delivery_token": delivery_token,
        }, "$inc": {"claim_count": 1}},
        return_document=ReturnDocument.AFTER,
    )


def seal_batch_for_delivery(db, *, batch_id, worker_id, delivery_token,
                            snapshot_sequence, now=None):
    """Atomically fence new inbounds before provider I/O.

    If a producer already attached new content, the sequence check fails and
    the worker must regenerate. If the fence wins, the old batch releases its
    active key so subsequent arrivals create a different response batch.
    """
    now = now or utc_now()
    return db[JOB_COLLECTION].find_one_and_update(
        {"_id": batch_id, "kind": KIND_BATCH, "state": ST_PROCESSING,
         "lease_owner": worker_id, "delivery_token": delivery_token,
         "conversation_sequence": snapshot_sequence,
         "$or": [
             {"active_conversation_key": {"$exists": True}},
             # After a confirmed HTTP 429, the prior delivery seal has already
             # released this key. Re-claim that same stable snapshot without
             # demanding a key that cannot reappear. Unknown deliveries stay
             # terminal and are never eligible for this path.
             {"delivery_sealed_at": {"$exists": True},
              "delivery_attempts": {"$elemMatch": {
                  "status": "failed_retryable", "error": "http_429"}}},
         ]},
        {"$set": {"delivery_sealed_at": now, "updated_at": now},
         "$unset": {"active_conversation_key": ""}},
        return_document=ReturnDocument.AFTER,
    )


def record_delivery_attempt(db, *, batch_id, worker_id, delivery_token, status,
                            provider_message_id=None, http_status=None, error=None, now=None):
    now = now or utc_now()
    attempt = {
        "at": now,
        "worker_id": worker_id,
        "delivery_token": delivery_token,
        "status": status,
        "provider_message_id": provider_message_id,
        "http_status": http_status,
        "error": error,
    }
    result = db[JOB_COLLECTION].update_one(
        {"_id": batch_id, "kind": KIND_BATCH, "lease_owner": worker_id,
         "delivery_token": delivery_token},
        {"$push": {"delivery_attempts": attempt}, "$set": {"updated_at": now}},
    )
    if result.matched_count != 1:
        raise RuntimeError("delivery_attempt_lease_lost")


def finalize_batch(db, *, batch_id, state, outbound_provider_message_id=None,
                   error=None, worker_id=None, delivery_token=None,
                   next_attempt_at=None, now=None):
    now = now or utc_now()
    selector = {"_id": batch_id, "kind": KIND_BATCH}
    if worker_id:
        selector["lease_owner"] = worker_id
    if delivery_token:
        selector["delivery_token"] = delivery_token
    update = {
        "state": state,
        "updated_at": now,
        "last_error": error,
        "next_attempt_at": next_attempt_at,
    }
    if outbound_provider_message_id:
        update["outbound_provider_message_id"] = outbound_provider_message_id
        update["accepted_delivery_token"] = delivery_token
    if state == ST_RESPONDED:
        update["responded_at"] = now
    unset = {"lease_owner": "", "lease_until": ""}
    if state in TERMINAL_STATES:
        # Release the conversation only after a terminal delivery decision.
        # Retryable batches deliberately keep ownership of the active key.
        unset["active_conversation_key"] = ""
    result = db[JOB_COLLECTION].find_one_and_update(
        selector,
        {"$set": update, "$unset": unset},
        return_document=ReturnDocument.AFTER,
    )
    if not result:
        raise RuntimeError("finalize_batch_lease_lost")
    db[JOB_COLLECTION].update_many(
        {"_id": {"$in": result.get("job_ids", [])}, "kind": KIND_JOB},
        {"$set": {"state": state, "batch_id": batch_id, "updated_at": now}},
    )
    return result


def recover_expired_batches(db, *, worker_id=None, max_age_seconds=300, now=None):
    now = now or utc_now()
    return list(db[JOB_COLLECTION].find({
        "kind": KIND_BATCH,
        "state": ST_PROCESSING,
        "lease_until": {"$lte": now},
    }))


def reconcile_expired_leases(db, *, now=None):
    """Make expired claims explicit; never blindly resend an uncertain delivery."""
    now = now or utc_now()
    coll = db[JOB_COLLECTION]
    recovered = {"retryable": 0, "delivery_unknown": 0}
    expired = list(coll.find({
        "kind": KIND_BATCH,
        "state": ST_PROCESSING,
        "lease_until": {"$lte": now},
    }))
    for batch in expired:
        attempts = batch.get("delivery_attempts") or []
        last_status = attempts[-1].get("status") if attempts else None
        delivery_started_without_outcome = last_status == "started"
        state = ST_DELIVERY_UNKNOWN if delivery_started_without_outcome else ST_FAILED_RETRYABLE
        error = (
            "lease_expired_after_delivery_started"
            if delivery_started_without_outcome
            else "lease_expired_before_delivery"
        )
        result = coll.update_one(
            {"_id": batch["_id"], "state": ST_PROCESSING,
             "lease_until": {"$lte": now}},
            {"$set": {"state": state, "last_error": error, "updated_at": now,
                      "next_attempt_at": now},
             "$unset": {"lease_owner": "", "lease_until": ""}},
        )
        if result.modified_count:
            recovered["delivery_unknown" if state == ST_DELIVERY_UNKNOWN else "retryable"] += 1
    return recovered


def get_queue_health(db, *, heartbeat=None, now=None, heartbeat_max_age_seconds=30):
    now = now or utc_now()
    coll = db[JOB_COLLECTION]
    states = {}
    for state in (ST_RECEIVED, ST_BATCHING, ST_PENDING, ST_PROCESSING, ST_RESPONDED,
                  ST_FAILED_RETRYABLE, ST_FAILED_TERMINAL, ST_DELIVERY_UNKNOWN):
        states[state] = coll.count_documents({"kind": KIND_BATCH, "state": state})
    oldest = coll.find_one(
        {"kind": KIND_BATCH, "state": {"$in": [ST_BATCHING, ST_PENDING, ST_FAILED_RETRYABLE]}},
        sort=[("window_end_at", ASCENDING)],
    )
    expired = coll.count_documents({
        "kind": KIND_BATCH, "state": ST_PROCESSING, "lease_until": {"$lte": now},
    })
    jobs_without_batch = coll.count_documents({
        "kind": KIND_JOB, "batch_id": {"$exists": False},
    })
    terminal_invalid_batches = coll.count_documents({
        "kind": KIND_BATCH, "state": ST_FAILED_TERMINAL,
        "last_error": "invalid_or_empty_snapshot",
    })
    empty_batches = coll.count_documents({
        "kind": KIND_BATCH, "state": {"$nin": list(TERMINAL_STATES)},
        "$or": [{"job_ids": {"$size": 0}}, {"job_ids": {"$exists": False}}],
    })
    stuck_due_batches = coll.count_documents({
        "kind": KIND_BATCH,
        "state": {"$in": [ST_BATCHING, ST_PENDING, ST_FAILED_RETRYABLE]},
        "window_end_at": {"$lte": now - timedelta(seconds=30)},
        "$or": [{"next_attempt_at": {"$exists": False}}, {"next_attempt_at": {"$lte": now}}],
    })
    recent_errors = list(coll.find(
        {"kind": KIND_BATCH, "last_error": {"$nin": [None, ""]}},
        {"_id": 1, "state": 1, "last_error": 1, "updated_at": 1},
    ).sort("updated_at", -1).limit(5))
    heartbeat_at = (heartbeat or {}).get("last_heartbeat")
    if isinstance(heartbeat_at, str):
        heartbeat_at = datetime.fromisoformat(heartbeat_at)
    if heartbeat_at and heartbeat_at.tzinfo is None:
        heartbeat_at = heartbeat_at.replace(tzinfo=timezone.utc)
    heartbeat_age = (now - heartbeat_at.astimezone(timezone.utc)).total_seconds() if heartbeat_at else None
    degraded_reasons = []
    if heartbeat_age is None or heartbeat_age > heartbeat_max_age_seconds:
        degraded_reasons.append("worker_heartbeat_stale_or_missing")
    if expired:
        degraded_reasons.append("expired_processing_leases")
    if jobs_without_batch:
        degraded_reasons.append("jobs_without_batch")
    if empty_batches:
        degraded_reasons.append("empty_batches")
    if stuck_due_batches:
        degraded_reasons.append("stuck_due_batches")
    if states[ST_FAILED_RETRYABLE]:
        degraded_reasons.append("failed_retryable_present")
    if states[ST_DELIVERY_UNKNOWN]:
        degraded_reasons.append("delivery_unknown_present")
    return {
        "metrics_available": True,
        "worker_heartbeat": heartbeat_at,
        "worker_heartbeat_age_seconds": heartbeat_age,
        "jobs_by_state": states,
        "oldest_pending_at": oldest.get("window_end_at") if oldest else None,
        "processing_with_expired_lease": expired,
        "jobs_without_batch": jobs_without_batch,
        "empty_batches": empty_batches,
        "terminal_invalid_batches": terminal_invalid_batches,
        "stuck_due_batches": stuck_due_batches,
        "delivery_unknown": states[ST_DELIVERY_UNKNOWN],
        "recent_worker_errors": recent_errors,
        "degraded_reasons": degraded_reasons,
    }


def get_pending_counts(db):
    health = get_queue_health(db)
    return {
        f"inbound_{key}": value for key, value in health["jobs_by_state"].items()
    } | {"oldest_pending": health["oldest_pending_at"]}


async def process_one_batch(db, *, worker_id, llm, sender, now=None):
    """Process at most one due batch. Injection points keep tests/provider dry."""
    claimed = await asyncio.to_thread(
        claim_pending_batch, db, worker_id=worker_id, now=now
    )
    if not claimed:
        return None
    batch_id = claimed["_id"]
    token = claimed["delivery_token"]
    text = _valid_text(claimed.get("combined_text"))
    if not text:
        return await asyncio.to_thread(
            finalize_batch, db, batch_id=batch_id, state=ST_FAILED_TERMINAL,
            error="invalid_or_empty_snapshot", worker_id=worker_id,
            delivery_token=token,
        )
    max_regenerations = max(int(os.getenv("CHATBOT_BATCH_MAX_REGENERATIONS", "2")), 0)
    regenerations = 0
    generation_id = None

    async def _invoke_llm(current_text):
        params = inspect.signature(llm).parameters
        accepts_kwargs = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in params.values()
        )
        kwargs = {}
        if accepts_kwargs or "batch_id" in params:
            kwargs["batch_id"] = batch_id
        if accepts_kwargs or "job_id" in params:
            kwargs["job_id"] = (claimed.get("job_ids") or [None])[0]
        nonlocal generation_id
        generation_id = str(uuid.uuid4())
        if accepts_kwargs or "generation_id" in params:
            kwargs["generation_id"] = generation_id
        return await llm(claimed["phone"], current_text, **kwargs)

    while True:
        try:
            response = await _invoke_llm(text)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return await asyncio.to_thread(
                finalize_batch, db, batch_id=batch_id, state=ST_FAILED_RETRYABLE,
                error=f"llm:{type(exc).__name__}:{str(exc)[:300]}", worker_id=worker_id,
                delivery_token=token,
                next_attempt_at=(now or utc_now()) + timedelta(seconds=30),
            )
        response = _valid_text(response)
        if not response:
            # A blocked conversation deliberately produces no outbound message.
            return await asyncio.to_thread(
                finalize_batch, db, batch_id=batch_id, state=ST_RESPONDED,
                error="suppressed_no_auto_response", worker_id=worker_id,
                delivery_token=token,
            )

        latest = await asyncio.to_thread(
            db[JOB_COLLECTION].find_one, {"_id": batch_id, "lease_owner": worker_id,
                                           "delivery_token": token},
        )
        if not latest:
            raise RuntimeError("batch_lease_lost_before_delivery")
        if latest.get("conversation_sequence", 0) <= claimed.get("conversation_sequence", 0):
            break
        if regenerations >= max_regenerations:
            await asyncio.to_thread(
                record_delivery_attempt, db, batch_id=batch_id, worker_id=worker_id,
                delivery_token=token, status="stale_regeneration_limit",
                error="new_inbound_after_snapshot",
            )
            return await asyncio.to_thread(
                # Do not retry the same stale snapshot indefinitely.  Closing
                # this turn without delivery preserves the invariant that no
                # incomplete response is sent and releases the next inbound
                # message to form a fresh, complete turn.
                finalize_batch, db, batch_id=batch_id, state=ST_FAILED_TERMINAL,
                error="stale_regeneration_limit", worker_id=worker_id, delivery_token=token,
            )
        jobs = await asyncio.to_thread(lambda: list(db[JOB_COLLECTION].find({
            "_id": {"$in": latest.get("job_ids", [])}, "kind": KIND_JOB,
        }).sort("received_at", ASCENDING)))
        messages = [
            {"job_id": job["_id"], "provider_id": job.get("inbound_provider_message_id"),
             "text": _valid_text(job.get("text")), "received_at": job.get("received_at")}
            for job in jobs
        ]
        if not messages or any(not item["text"] for item in messages):
            return await asyncio.to_thread(
                finalize_batch, db, batch_id=batch_id, state=ST_FAILED_TERMINAL,
                error="invalid_or_empty_snapshot", worker_id=worker_id, delivery_token=token,
            )
        claimed = await asyncio.to_thread(
            db[JOB_COLLECTION].find_one_and_update,
            {"_id": batch_id, "lease_owner": worker_id, "delivery_token": token},
            {"$set": {"snapshot": messages, "combined_text": "\n".join(x["text"] for x in messages),
                      "snapshot_at": utc_now(), "snapshot_sequence": latest.get("conversation_sequence", 0),
                      "updated_at": utc_now()}},
            return_document=ReturnDocument.AFTER,
        )
        text = claimed["combined_text"]
        regenerations += 1

    # Administrative visit notification is independent of bot/provider delivery.
    try:
        from .admin_visit_alerts import record_office_visit
        await asyncio.to_thread(record_office_visit, db, claimed=claimed,
                                generation_id=generation_id)
    except Exception as exc:
        logger.warning("ADMIN_VISIT_ALERT office_queue_error=%s", type(exc).__name__)

    # Commercial work is a separate durable state machine. It observes the
    # verified inbound snapshot, but cannot reuse or block chatbot delivery.
    try:
        lead = await asyncio.to_thread(
            db["leads"].find_one, {"phone": claimed["phone"]},
            {"conversation_status": 1, "conversation_status_reason": 1,
             "price_drop_v2.opted_out": 1,
             "price_drop_campaign_v1.opted_out": 1},
        )
        lead = lead or {}
        globally_suppressed = (
            lead.get("conversation_status") in {
                "STOPPED_BY_CLIENT", "STOPPED", "BLOCKED", "BLOCKED_EXTERNAL_BROKER",
            }
            or (lead.get("price_drop_v2") or {}).get("opted_out") is True
            or (lead.get("price_drop_campaign_v1") or {}).get("opted_out") is True
        )
        # A new, explicit customer service request is not unsolicited outreach.
        # Process only those permitted inbound turns; marketing opt-outs stay
        # persisted and still exclude the customer from future campaigns.
        from .customer_initiated_reengagement import customer_initiated_service_request_allowed
        allowed_snapshots = [
            item for item in (claimed.get("snapshot") or [])
            if not globally_suppressed
            or customer_initiated_service_request_allowed(lead, item.get("text") or "")
        ]
        if globally_suppressed and not allowed_snapshots:
            logger.info("[COMMERCIAL_INTAKE] skipped for globally suppressed lead")
        else:
            # Replies to an already SENT V2 campaign are *follow-up* on an
            # existing lead, not a new commercial assignment. Prevent the
            # regular intake from generating an executive HOT notice while
            # keeping the normal conversational worker and V2 attribution.
            from .price_drop_leads_v2 import active_context as v2_campaign_context
            price_drop_ctx = await asyncio.to_thread(
                v2_campaign_context, db, phone=claimed["phone"], message=text,
                for_tracking=True,
            )
            if price_drop_ctx is not None:
                logger.info(
                    "[PRICE_DROP_ADMIN_ONLY] commercial intake bypassed for existing campaign lead"
                )
            else:
                from .commercial_intake import ensure_indexes, process_inbound
                await asyncio.to_thread(ensure_indexes, db)
                for item in allowed_snapshots:
                    job = await asyncio.to_thread(
                        db[JOB_COLLECTION].find_one, {"_id": item["job_id"]}
                    )
                    if job:
                        await asyncio.to_thread(
                            process_inbound, db,
                            inbound_provider_id=item.get("provider_id"),
                            phone=claimed["phone"], text=item.get("text") or "",
                            received_at=job.get("received_at"), is_test=bool(job.get("is_test")),
                            allow_stored_property_fallback=not globally_suppressed,
                        )
    except Exception:
        logger.exception("[COMMERCIAL_INTAKE] durable commercial processing failed")

    from chatbot.conversation_policy import (
        outbound_phone_request,
        safe_phone_free_response,
        outbound_unconfirmed_visit_claim,
        safe_visit_claim_free_response,
    )
    try:
        from .storage import record_observability_event
    except ImportError:
        from chatbot.storage import record_observability_event

    # A human message received after generation is a hard cutoff. The check is
    # deliberately immediately before delivery so it also covers a response
    # generated before the executive message but delayed by provider I/O.
    if await asyncio.to_thread(
        _human_takeover_after_batch_start,
        db, phone=claimed["phone"], started_at=claimed.get("processing_started_at") or claimed.get("snapshot_at"),
    ):
        await asyncio.to_thread(_update_generated_response,
            db, phone=claimed["phone"], batch_id=batch_id,
            generation_id=generation_id, status="suppressed", content=response,
        )
        await asyncio.to_thread(
            record_delivery_attempt, db, batch_id=batch_id, worker_id=worker_id,
            delivery_token=token, status="bot_response_suppressed_human_takeover",
            error="human_message_after_batch_start",
        )
        await asyncio.to_thread(record_observability_event,
            "bot_response_suppressed_human_takeover", _lead_event_context(db, claimed))
        return await asyncio.to_thread(
            finalize_batch, db, batch_id=batch_id, state=ST_RESPONDED,
            error="suppressed_human_takeover", worker_id=worker_id,
            delivery_token=token,
        )

    if outbound_phone_request(response):
        await asyncio.to_thread(
            record_delivery_attempt, db, batch_id=batch_id, worker_id=worker_id,
            delivery_token=token, status="blocked_phone_request",
            error="outbound_explicit_phone_request",
        )
        await asyncio.to_thread(record_observability_event, "phone_request_blocked", {
            **_lead_event_context(db, claimed),
        })
        response = safe_phone_free_response(response)

    if outbound_unconfirmed_visit_claim(response):
        await asyncio.to_thread(
            record_observability_event,
            "visit_claim_blocked",
            _lead_event_context(db, claimed),
        )
        response = safe_visit_claim_free_response(response)

    if await asyncio.to_thread(
        _recent_bot_response_is_duplicate,
        db, phone=claimed["phone"], response=response,
    ):
        await asyncio.to_thread(
            record_observability_event,
            "bot_response_duplicate_blocked",
            _lead_event_context(db, claimed),
        )
        from chatbot.conversation_policy import (
            duplicate_response_fallback, is_actionable_customer_message,
        )
        if not is_actionable_customer_message(text):
            response = duplicate_response_fallback(response)

    await asyncio.to_thread(_update_generated_response,
        db, phone=claimed["phone"], batch_id=batch_id,
        generation_id=generation_id, status="generated", content=response,
    )

    # There is a real race AFTER the post-LLM sequence check: bookkeeping,
    # commercial intake and safety guards can take seconds. Seal atomically
    # before "started" and provider I/O, or requeue the entire batch with its
    # newly attached messages. Never mark those unprocessed jobs responded.
    sealed = await asyncio.to_thread(
        seal_batch_for_delivery, db, batch_id=batch_id, worker_id=worker_id,
        delivery_token=token,
        snapshot_sequence=claimed.get("snapshot_sequence",
                                      claimed.get("conversation_sequence", 0)),
    )
    if not sealed:
        await asyncio.to_thread(
            _update_generated_response, db, phone=claimed["phone"],
            batch_id=batch_id, generation_id=generation_id,
            status="suppressed", content=response,
        )
        await asyncio.to_thread(
            record_delivery_attempt, db, batch_id=batch_id, worker_id=worker_id,
            delivery_token=token, status="stale_snapshot_before_provider",
            error="new_inbound_during_response_preparation",
        )
        return await asyncio.to_thread(
            finalize_batch, db, batch_id=batch_id,
            state=ST_FAILED_RETRYABLE,
            error="stale_snapshot_before_provider",
            worker_id=worker_id, delivery_token=token,
            next_attempt_at=now or utc_now(),
        )

    await asyncio.to_thread(
        record_delivery_attempt, db, batch_id=batch_id, worker_id=worker_id,
        delivery_token=token,
        status="started",
    )
    await asyncio.to_thread(_update_generated_response,
        db, phone=claimed["phone"], batch_id=batch_id,
        generation_id=generation_id, status="provider_attempt", content=response,
    )
    # Keep the original cutoff above, and perform a final cutoff after all
    # guards and bookkeeping but immediately before the provider call.
    if await asyncio.to_thread(
        _human_takeover_after_batch_start,
        db, phone=claimed["phone"], started_at=claimed.get("processing_started_at") or claimed.get("snapshot_at"),
    ):
        await asyncio.to_thread(_update_generated_response,
            db, phone=claimed["phone"], batch_id=batch_id,
            generation_id=generation_id, status="suppressed", content=response,
        )
        await asyncio.to_thread(record_delivery_attempt, db, batch_id=batch_id,
            worker_id=worker_id, delivery_token=token,
            status="bot_response_suppressed_human_takeover",
            error="human_message_before_provider")
        await asyncio.to_thread(record_observability_event,
            "bot_response_suppressed_human_takeover", _lead_event_context(db, claimed))
        return await asyncio.to_thread(
            finalize_batch, db, batch_id=batch_id, state=ST_RESPONDED,
            error="suppressed_human_takeover", worker_id=worker_id,
            delivery_token=token,
        )
    try:
        receipt = await sender(claimed["phone"], response)
    except asyncio.CancelledError:
        await asyncio.to_thread(_update_generated_response,
            db, phone=claimed["phone"], batch_id=batch_id,
            generation_id=generation_id, status="delivery_unknown", content=response,
        )
        await asyncio.to_thread(
            finalize_batch, db, batch_id=batch_id, state=ST_DELIVERY_UNKNOWN,
            error="send_cancelled_after_attempt_started", worker_id=worker_id,
            delivery_token=token,
        )
        raise
    except Exception as exc:
        await asyncio.to_thread(_update_generated_response,
            db, phone=claimed["phone"], batch_id=batch_id,
            generation_id=generation_id, status="delivery_unknown", content=response,
        )
        await asyncio.to_thread(
            record_delivery_attempt, db, batch_id=batch_id, worker_id=worker_id,
            delivery_token=token,
            status=ST_DELIVERY_UNKNOWN, error=type(exc).__name__,
        )
        return await asyncio.to_thread(
            finalize_batch, db, batch_id=batch_id, state=ST_DELIVERY_UNKNOWN,
            error=f"send:{type(exc).__name__}", worker_id=worker_id,
            delivery_token=token,
        )

    http_status = receipt.get("http_status")
    provider_id = receipt.get("provider_message_id")
    if receipt.get("provider_call_uncertain"):
        state, error, retry_at = ST_DELIVERY_UNKNOWN, "provider_call_uncertain", None
    elif receipt.get("success") and provider_id:
        await asyncio.to_thread(_update_generated_response,
            db, phone=claimed["phone"], batch_id=batch_id,
            generation_id=generation_id, status="accepted", content=response,
            provider_message_id=provider_id,
        )
        await asyncio.to_thread(
            record_delivery_attempt, db, batch_id=batch_id, worker_id=worker_id,
            delivery_token=token,
            status="accepted", provider_message_id=provider_id, http_status=http_status,
        )
        await asyncio.to_thread(record_observability_event, "RESPONSE_SENT", {
            **_lead_event_context(db, claimed),
            "provider_message_id": provider_id,
            "response_len": len(response or ""),
        })
        # Attribution is independent of the regular durable delivery state.
        # Failure here must never cause a second WhatsApp send.
        try:
            from .price_drop_campaign_real import record_bot_reply
            await asyncio.to_thread(
                record_bot_reply, db, phone=claimed["phone"],
                provider_message_id=str(provider_id), text=response,
            )
        except Exception:
            logger.exception("[PRICE_DROP_CAMPAIGN] bot reply audit unavailable")
        return await asyncio.to_thread(
            finalize_batch, db, batch_id=batch_id, state=ST_RESPONDED,
            outbound_provider_message_id=provider_id, worker_id=worker_id,
            delivery_token=token,
        )
    elif receipt.get("success") and not provider_id:
        state, error = ST_DELIVERY_UNKNOWN, "accepted_without_provider_message_id"
        retry_at = None
    elif http_status == 401:
        state, error, retry_at = ST_FAILED_TERMINAL, "provider_authentication_failed_http_401", None
        logger.error(
            "[WHATSAPP_PROVIDER_AUTH_FAILURE] http_status=401 provider_message_id=null"
        )
    elif http_status == 403:
        state, error, retry_at = ST_FAILED_TERMINAL, "provider_authorization_failed_http_403", None
        logger.error(
            "[WHATSAPP_PROVIDER_AUTH_FAILURE] http_status=403 provider_message_id=null"
        )
    elif http_status == 422:
        state, error, retry_at = ST_FAILED_TERMINAL, "http_422", None
    elif http_status == 429:
        retry_after = max(int(receipt.get("retry_after") or 60), 1)
        state, error = ST_FAILED_RETRYABLE, "http_429"
        retry_at = (now or utc_now()) + timedelta(seconds=retry_after)
    else:
        state, error, retry_at = ST_FAILED_RETRYABLE, f"http_{http_status or 'unknown'}", None
    await asyncio.to_thread(_update_generated_response,
        db, phone=claimed["phone"], batch_id=batch_id,
        generation_id=generation_id, status="delivery_unknown", content=response,
    )
    await asyncio.to_thread(
        record_delivery_attempt, db, batch_id=batch_id, worker_id=worker_id,
        delivery_token=token,
        status=state, http_status=http_status, error=error,
    )
    return await asyncio.to_thread(
        finalize_batch, db, batch_id=batch_id, state=state, error=error,
        worker_id=worker_id,
        delivery_token=token, next_attempt_at=retry_at,
    )


async def chatbot_response_worker_loop():
    from chatbot.core import process_user_message_sync
    from chatbot.storage import get_db, run_in_threadpool
    from chatbot.whatsapp_client import send_whatsapp_message_detailed

    worker_id = f"chatbot_response_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    try:
        from webhook import background_tasks_status
    except ImportError:
        background_tasks_status = {}
    status = background_tasks_status.setdefault("chatbot_response", {})
    logger.info("[CHATBOT_WORKER] starting worker=%s", worker_id)
    try:
        db = await run_in_threadpool(get_db)
        await run_in_threadpool(ensure_queue_indexes, db)
        last_health_refresh = 0.0
        while True:
            heartbeat = utc_now()
            status.update({"status": "running", "last_heartbeat": heartbeat.isoformat(),
                           "worker_id": worker_id})
            loop = asyncio.get_running_loop()
            await run_in_threadpool(reconcile_expired_leases, db)
            legacy_phones = await run_in_threadpool(
                db[JOB_COLLECTION].distinct, "phone",
                {"state": ST_RECEIVED, "is_from_me": False,
                 # New webhook jobs are explicitly stamped as chatbot
                 # domain.  Only legacy documents without that stamp may use
                 # the compatibility batcher; otherwise it can race the
                 # canonical create_inbound_job attach window.
                 "$or": [{"message_domain": {"$exists": False}},
                         {"message_domain": None}]},
            )
            for phone in legacy_phones:
                await run_in_threadpool(batch_inbound_jobs, db, phone=phone)

            # Observability only: processing and recovery continue at their original cadence.
            if time.monotonic() - last_health_refresh >= 60.0:
                status["health_snapshot"] = await run_in_threadpool(
                    get_queue_health, db, heartbeat=status,
                )
                status["health_snapshot_at"] = utc_now().isoformat()
                last_health_refresh = time.monotonic()

            async def llm(phone, text, batch_id=None, job_id=None, generation_id=None):
                return await run_in_threadpool(
                    process_user_message_sync, phone, text,
                    telemetry_context={"batch_id": batch_id, "job_id": job_id,
                                       "generation_id": generation_id},
                )

            try:
                processed = await process_one_batch(
                    db, worker_id=worker_id, llm=llm,
                    sender=send_whatsapp_message_detailed,
                )
                if not processed:
                    await asyncio.sleep(2)
            except asyncio.CancelledError:
                status.update({"status": "stopped", "last_heartbeat": utc_now().isoformat()})
                raise
            except Exception as exc:
                status.update({"status": "error", "last_error": type(exc).__name__,
                               "last_heartbeat": utc_now().isoformat()})
                logger.exception("[CHATBOT_WORKER] loop failure")
                await asyncio.sleep(5)
    except asyncio.CancelledError:
        raise
