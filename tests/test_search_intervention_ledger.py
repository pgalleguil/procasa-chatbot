from datetime import datetime, timedelta, timezone

from chatbot.search_intervention_ledger import reserve_attempt, record_definitive_result

NOW = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)


class Collection:
    def __init__(self):
        self.doc = None
    def update_one(self, query, update, upsert=False):
        from types import SimpleNamespace
        if upsert:
            if self.doc is None:
                self.doc = {"_id": query["_id"], **update["$setOnInsert"]}
            return SimpleNamespace(modified_count=0)
        if self.doc.get("inflight") != query.get("inflight"):
            return SimpleNamespace(modified_count=0)
        self.doc.pop("inflight", None)
        self.doc.update(update["$set"])
        self.doc.setdefault("attempts", []).append(update["$push"]["attempts"])
        return SimpleNamespace(modified_count=1)
    def find_one_and_update(self, query, update, return_document=None):
        if "inflight" in self.doc:
            return None
        if "question_slots_used" in query and self.doc["question_slots_used"] != query["question_slots_used"]:
            return None
        for key in ("provider_message_id", "customer_anchor_ref"):
            path = "last_accepted_clarification." + key
            if path in query:
                actual = self.doc.get("last_accepted_clarification", {}).get(key)
                expected = query[path]
                if isinstance(expected, dict):
                    if actual == expected["$ne"]:
                        return None
                elif actual != expected:
                    return None
        for key in ("clarification_request_refs", "clarification_topics", "alert_signatures"):
            if key in query and query[key]["$ne"] in self.doc[key]:
                return None
        self.doc.update(update["$set"])
        for key, value in update.get("$inc", {}).items():
            self.doc[key] += value
        for key, value in update.get("$addToSet", {}).items():
            self.doc[key].append(value)
        return self.doc.copy()


def decision(ref, kind="CLARIFICATION_REVIEW", signature="criteria-A", authorized=True, topic="budget", previous=None):
    return {"decision": kind, "request_ref": ref, "criteria_signature": signature,
            "execution_authorized": authorized, "draft_question": "¿Hasta qué presupuesto?",
            "question_topic": topic, "latest_customer_ref": ref, "previous_clarification_ref": previous,
            "not_before": (NOW - timedelta(minutes=1)).isoformat(),
            "expires_at": (NOW + timedelta(minutes=1)).isoformat()}


def test_two_slots_survive_reclassification_and_reassignment():
    coll = Collection()
    db = {"crm_search_intervention_ledger": coll}
    def reserve(ref, cycle="a", topic="budget", previous=None):
        return reserve_attempt(db, lead_id="lead", cycle_id=cycle,
            decision=decision(ref, topic=topic, previous=previous), now=NOW)
    first = reserve("m1")
    assert first["question_slots_used"] == 1
    assert reserve("m2") is None  # uncertain/in-flight cannot be bypassed
    assert record_definitive_result(db, lead_id="lead", reservation=first["inflight"],
                                    accepted=True, provider_message_id="p1", now=NOW)
    assert reserve("m1") is None
    assert reserve("m2", cycle="b") is None
    assert reserve("m2", cycle="b", topic="budget", previous="p1") is None
    assert reserve("m2", cycle="b", topic="location", previous="wrong") is None
    second = reserve("m2", cycle="b", topic="location", previous="p1")
    assert second["question_slots_used"] == 2
    assert record_definitive_result(db, lead_id="lead", reservation=second["inflight"],
                                    accepted=False, now=NOW)
    assert reserve("m3", cycle="b") is None


def test_shadow_never_reserves_and_same_criteria_alert_is_deduplicated():
    coll = Collection()
    db = {"crm_search_intervention_ledger": coll}
    def reserve(ref, signature, authorized=True):
        return reserve_attempt(db, lead_id="lead", cycle_id="a",
            decision=decision(ref, "ADMIN_ALERT_REVIEW", signature, authorized), now=NOW)
    assert reserve("m1", "A", False) is None
    assert coll.doc is None
    first = reserve("m1", "A")
    assert record_definitive_result(db, lead_id="lead", reservation=first["inflight"],
                                    accepted=True, provider_message_id="p1", now=NOW)
    assert reserve("m2", "A") is None
    assert reserve("m2", "B")
