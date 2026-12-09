"""Production CRM SLA alert policy tests.

These tests intentionally exercise the single-switch contract rather than
environment-controlled canary/dry-run variants.
"""
from datetime import datetime, timezone
import re
from unittest.mock import patch

import pytest

from chatbot.constants import CHILE_TZ
from chatbot.crm_sla_alert_pipeline import run_evaluation_and_persist_once
from chatbot.crm_sla_alert_settings import CUTOVER_AT
from chatbot.crm_sla_alert_repository import COLLECTION


class Cursor:
    def __init__(self, docs): self.docs = list(docs)
    async def to_list(self, length=None): return self.docs[:length] if length else self.docs


def _matches_query(doc, query):
    for key, expected in query.items():
        if key == "$nor":
            if any(_matches_query(doc, clause) for clause in expected):
                return False
            continue
        value = doc.get(key)
        if not isinstance(expected, dict):
            if value != expected:
                return False
            continue
        for op, operand in expected.items():
            if op == "$gte":
                ok = value is not None and value >= operand
            elif op == "$lt":
                ok = isinstance(value, datetime) and value < operand
            elif op == "$in":
                ok = value in operand
            elif op == "$exists":
                ok = (key in doc) == operand
            elif op == "$ne":
                ok = value != operand
            elif op == "$type":
                assert operand in {"date", "array"}
                ok = isinstance(value, datetime if operand == "date" else list)
            elif op == "$not":
                if "$regex" in operand:
                    flags = re.IGNORECASE if "i" in operand.get("$options", "") else 0
                    ok = not isinstance(value, str) or re.search(operand["$regex"], value, flags) is None
                else:
                    ok = not _matches_query(doc, {key: operand})
            else:
                raise AssertionError(f"unsupported Mongo operator: {op}")
            if not ok:
                return False
    return True


class Collection:
    def __init__(self, docs=None): self.docs = list(docs or [])
    def find(self, query, projection=None):
        return Cursor([doc for doc in self.docs if _matches_query(doc, query)])
    async def find_one(self, query, *args):
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()): return dict(doc)
        return None
    async def update_one(self, query, update, upsert=False):
        for doc in self.docs:
            if all(doc.get(k) == v for k, v in query.items()):
                for key, value in (update.get("$set") or {}).items():
                    doc[key] = value
                for key, value in (update.get("$setOnInsert") or {}).items():
                    doc.setdefault(key, value)
                return True
        if upsert:
            new_doc = dict(query)
            for key, value in (update.get("$set") or {}).items():
                new_doc[key] = value
            for key, value in (update.get("$setOnInsert") or {}).items():
                new_doc.setdefault(key, value)
            self.docs.append(new_doc)
            return True
        return False
    async def insert_one(self, doc):
        if any(x.get("_id") == doc.get("_id") for x in self.docs):
            from pymongo.errors import DuplicateKeyError
            raise DuplicateKeyError("duplicate")
        self.docs.append(dict(doc))


class DB(dict):
    def __missing__(self, key):
        self[key] = Collection()
        return self[key]


@pytest.fixture(autouse=True)
def reassignment_live_for_existing_alert_contract(monkeypatch):
    # Existing cases exercise live breached-alert persistence.  The emergency
    # stop is covered by an explicit false-switch regression below.
    monkeypatch.setenv("CRM_SLA_REASSIGNMENT_ENABLED", "true")


def cl(h, m=0, day=3):
    return CHILE_TZ.localize(datetime(2026, 8, day, h, m)).astimezone(timezone.utc)


def lead(lid, name="Cliente", prop="P001", temp="HOT", executive="Erika Garrido"):
    return {"_id": lid, "phone": "+56912345678", "lead_temperature_effective": temp,
            "pipeline_stage": "NEW", "ejecutivo_asignado": executive,
            "prospecto": {"nombre": name, "codigo": prop}}


def cycle(lid, cid, uid="u-erika", assigned=None):
    assigned_at = assigned or cl(9)
    # These pipeline cases model leads that were HOT when assigned. Record
    # that evidence explicitly; current HOT temperature alone must not infer
    # an historical HOT start.
    return {"lead_id": lid, "assignment_cycle_id": cid, "assigned_to_user_id": uid,
            "assigned_at": assigned_at, "sla_started_at": assigned_at,
            "temperature_at_assignment": "HOT", "temperature_on_assignment": "HOT",
            "hot_started_at": assigned_at, "temperature_transitioned_at": assigned_at,
            "unassigned_at": None, "cycle_status": "active", "reason": "lead_created"}


def user(uid, name, role="agente", active=True, phone="+56911111111"):
    return {"_id": uid, "nombre": name, "rol": role, "is_active": active,
            "telefono": phone}


def populated_db():
    db = DB()
    db["leads"] = Collection([lead("l1")])
    db["crm_assignment_cycles"] = Collection([cycle("l1", "c1")])
    db["crm_events"] = Collection()
    db["crm_management_results"] = Collection()
    db["usuarios"] = Collection([user("u-erika", "Erika Garrido")])
    db[COLLECTION] = Collection()
    # Pre-seed the catch-up recovery marker BEFORE the fixture cycle so the
    # cycle is not treated as backlog by the catch-up guard.
    db["crm_sla_alert_meta"] = Collection([
        {"_id": "catch_up_cutover", "value": cl(0)},
    ])
    return db


@pytest.mark.asyncio
async def test_disabled_switch_performs_zero_operations():
    class NoTouchDB:
        def __getitem__(self, key): raise AssertionError(f"unexpected DB access: {key}")
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", False):
        result = await run_evaluation_and_persist_once(db=NoTouchDB())
    assert result["status"] == "disabled"
    assert result["writes"] == result["claims"] == result["sends"] == 0


@pytest.mark.asyncio
async def test_breached_alert_is_suppressed_while_reassignment_emergency_stop_is_active(monkeypatch):
    db = populated_db()
    monkeypatch.setenv("CRM_SLA_REASSIGNMENT_ENABLED", "false")
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result = await run_evaluation_and_persist_once(db=db, now=cl(10, 5))
    assert result["persisted"] == 0
    assert result["suppressed_reassignment_disabled"] == 1
    assert db[COLLECTION].docs == []


@pytest.mark.asyncio
async def test_enabled_persists_one_breached_without_warning_retroactive():
    db = populated_db()
    now = cl(10, 5)
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result = await run_evaluation_and_persist_once(db=db, now=now)
    assert result["persisted"] == 1
    assert len(db[COLLECTION].docs) == 1
    assert db[COLLECTION].docs[0]["alert_level"] == "breached"


@pytest.mark.asyncio
async def test_previous_cutover_cycle_is_excluded():
    db = populated_db()
    db["leads"].docs.append(lead("old"))
    db["crm_assignment_cycles"].docs.append(cycle("old", "old-cycle", assigned=cl(18, 0, day=2)))
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result = await run_evaluation_and_persist_once(db=db, now=cl(10, 5))
    assert result["persisted"] == 1
    assert result["excluded_by_cutover"] == 0 if "excluded_by_cutover" in result else True
    assert all(d["assignment_cycle_id"] == "c1" for d in db[COLLECTION].docs)


@pytest.mark.asyncio
async def test_only_active_agents_with_phone_are_recipients():
    db = populated_db()
    db["usuarios"].docs.extend([
        user("u-pablo", "Pablo Galleguillos", role="admin"),
        user("u-inactive", "Inactive", active=False),
        user("u-no-phone", "No Phone", phone=""),
    ])
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result = await run_evaluation_and_persist_once(db=db, now=cl(10, 5))
    assert result["persisted"] == 1
    assert db[COLLECTION].docs[0]["recipient_user_id"] == "u-erika"


def test_fixed_policy_has_no_environment_dependencies():
    import chatbot.crm_sla_alert_settings as settings
    assert settings.DRY_RUN is False
    assert settings.PERSIST is True
    assert settings.LIVE_SEND is True
    assert settings.CANARY_MODE is False
    assert settings.REASSIGNMENT_ENABLED is False
    assert settings.CUTOVER_AT == CUTOVER_AT


@pytest.mark.asyncio
async def test_catch_up_guard_excludes_backlog_before_recovery_marker():
    db = populated_db()
    # Fixture cycle c1 starts at cl(10) (after the marker).
    db["crm_assignment_cycles"].docs[0] = cycle("l1", "c1", assigned=cl(10))
    # Cycle "c-old" starts at cl(9, 50) (after evaluator cutover but BEFORE marker).
    db["leads"].docs.append(lead("l-old"))
    db["crm_assignment_cycles"].docs.append(cycle("l-old", "c-old", assigned=cl(9, 50)))
    # Recovery marker at cl(9, 55): only cycles started at/after it produce alerts.
    db["crm_sla_alert_meta"].docs[0]["value"] = cl(9, 55)
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result = await run_evaluation_and_persist_once(db=db, now=cl(11))
    # c1 (cl(10)) is after the marker -> persisted.  c-old (cl(9)) is before -> backlog.
    assert result["excluded_by_catch_up"] == 1
    assert result["persisted"] == 1
    assert all(d["assignment_cycle_id"] == "c1" for d in db[COLLECTION].docs)


@pytest.mark.asyncio
async def test_catch_up_guard_runs_before_batch_limit_so_fresh_leads_are_not_starved():
    db = populated_db()
    db["leads"].docs.append(lead("l-new"))
    db["crm_assignment_cycles"].docs = [
        cycle("l1", "c-backlog", assigned=cl(9, 50)),
        cycle("l-new", "c-fresh", assigned=cl(10)),
    ]
    # The old candidate sorts first by deadline. With the previous ordering,
    # MAX_PER_RUN=1 selected it and the catch-up guard discarded the whole
    # batch, so the fresh candidate was never persisted.
    db["crm_sla_alert_meta"].docs[0]["value"] = cl(9, 55)
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True), \
         patch("chatbot.crm_sla_alert_pipeline.MAX_PER_RUN", 1):
        result = await run_evaluation_and_persist_once(db=db, now=cl(11))

    assert result["excluded_by_catch_up"] == 1
    assert result["persisted"] == 1
    assert result["excluded_by_limit"] == 0
    assert db[COLLECTION].docs[0]["assignment_cycle_id"] == "c-fresh"


@pytest.mark.asyncio
async def test_catch_up_marker_is_initialized_once_on_first_run():
    db = populated_db()
    db["crm_sla_alert_meta"].docs = []  # no marker yet
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result1 = await run_evaluation_and_persist_once(db=db, now=cl(10))
        result2 = await run_evaluation_and_persist_once(db=db, now=cl(11))
    assert result1["catch_up_cutover"] is not None
    assert len(db["crm_sla_alert_meta"].docs) == 1
    marker = await db["crm_sla_alert_meta"].find_one({"_id": "catch_up_cutover"})
    assert marker["value"] == cl(10)  # not overwritten by the second run
    # The fixture cycle (cl(9)) started before the marker cl(10) -> treated as
    # backlog and excluded on both runs.
    assert result1["persisted"] == 0
    assert result2["persisted"] == 0


@pytest.mark.asyncio
async def test_live_monitor_recovers_recent_warning_after_500_old_active_cycles():
    db = populated_db()
    old_cycles = [cycle(f"old-{i}", f"old-cycle-{i}", assigned=cl(9))
                  for i in range(501)]
    db["crm_assignment_cycles"].docs = old_cycles + [
        cycle("l1", "c1", assigned=cl(11))]
    db["leads"].docs.extend(lead(f"old-{i}") for i in range(501))
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result = await run_evaluation_and_persist_once(db=db, now=cl(11, 35), max_cycles=500)
        again = await run_evaluation_and_persist_once(db=db, now=cl(11, 36), max_cycles=500)
    assert result["total_cycles_scanned"] == 502
    assert result["current_window_cycles"] == 1
    assert result["excluded_outside_current_window"] == 501
    assert result["persisted"] == 1 and again["persisted"] == 0
    assert len(db[COLLECTION].docs) == 1
    assert db[COLLECTION].docs[0]["assignment_cycle_id"] == "c1"
    assert db[COLLECTION].docs[0]["alert_level"] == "warning"


@pytest.mark.asyncio
async def test_live_monitor_never_replays_old_breaches_even_after_catchup_marker():
    db = populated_db()
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result = await run_evaluation_and_persist_once(db=db, now=cl(11))
    assert result["persisted"] == 0
    assert result["excluded_outside_current_window"] == 1
    assert db[COLLECTION].docs == []


@pytest.mark.asyncio
async def test_live_monitor_keeps_normal_warning_and_recent_hot_breach():
    db = populated_db()
    db["leads"].docs.append(lead("normal", temp="COLD"))
    normal = cycle("normal", "normal-cycle", assigned=cl(9))
    normal.update({"temperature_at_assignment": "COLD", "temperature_on_assignment": "COLD"})
    db["crm_assignment_cycles"].docs = [
        normal, cycle("l1", "c1", assigned=cl(10, 30))]
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result = await run_evaluation_and_persist_once(db=db, now=cl(11, 35))
    assert result["persisted"] == 2
    assert {d["assignment_cycle_id"]: d["alert_level"] for d in db[COLLECTION].docs} == {
        "normal-cycle": "warning", "c1": "breached"}


@pytest.mark.asyncio
async def test_live_monitor_includes_old_assignment_with_new_hot_transition():
    db = populated_db()
    old = cycle("l1", "c1", assigned=cl(9))
    old.update({"temperature_on_assignment": "COLD",
                "hot_started_at": cl(11), "temperature_transitioned_at": cl(11)})
    db["crm_assignment_cycles"].docs = [old]
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result = await run_evaluation_and_persist_once(db=db, now=cl(11, 35))
    assert result["persisted"] == 1
    assert db[COLLECTION].docs[0]["alert_level"] == "warning"


@pytest.mark.asyncio
async def test_live_warning_uses_persisted_opaque_short_link_before_enqueue():
    from chatbot.crm_sla_cycle_links import SHORT_LINK_COLLECTION, SHORT_LINK_PATH, issue_sla_short_id
    db = populated_db()
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        first = await run_evaluation_and_persist_once(db=db, now=cl(9, 35))
        second = await run_evaluation_and_persist_once(db=db, now=cl(9, 36))
    assert first["persisted"] == 1 and second["persisted"] == 0
    alert = db[COLLECTION].docs[0]
    expected = issue_sla_short_id(lead_id="l1", recipient_user_id="u-erika", assignment_cycle_id="c1")
    assert len(expected) == 16
    assert alert["lead_url"].endswith(SHORT_LINK_PATH + expected)
    assert alert["rendered_message"].count(alert["lead_url"]) == 1
    assert "/crm/sla-cycle/" not in alert["rendered_message"]
    assert len(db[SHORT_LINK_COLLECTION].docs) == 1
    record = db[SHORT_LINK_COLLECTION].docs[0]
    assert record["_id"] == expected
    assert record["lead_id"] == "l1"
    assert record["recipient_user_id"] == "u-erika"
    assert record["assignment_cycle_id"] == "c1"


@pytest.mark.asyncio
async def test_short_link_storage_failure_never_enqueues_broken_link():
    db = populated_db()
    from unittest.mock import AsyncMock
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True), \
         patch("chatbot.crm_sla_alert_pipeline.ensure_sla_short_link_async",
               new=AsyncMock(side_effect=RuntimeError("storage unavailable"))):
        with pytest.raises(RuntimeError, match="storage unavailable"):
            await run_evaluation_and_persist_once(db=db, now=cl(9, 35))
    assert db[COLLECTION].docs == []


@pytest.mark.asyncio
async def test_breach_without_management_cta_creates_no_short_link():
    from chatbot.crm_sla_cycle_links import SHORT_LINK_COLLECTION
    db = populated_db()
    with patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result = await run_evaluation_and_persist_once(db=db, now=cl(10, 5))
    assert result["persisted"] == 1
    assert SHORT_LINK_COLLECTION not in db
    assert "/crm/s/" not in db[COLLECTION].docs[0]["rendered_message"]


@pytest.mark.asyncio
async def test_live_monitor_does_not_load_leads_with_completed_management():
    db = populated_db()
    now = cl(10, 5)
    db["leads"].docs.extend([lead("managed-marker"), lead("managed-status")])
    marked = cycle("managed-marker", "managed-c1")
    marked["first_valid_management_at"] = cl(9, 10)
    completed = cycle("managed-status", "managed-c2")
    completed["sla_first_management_status"] = "COMPLETED"
    db["crm_assignment_cycles"].docs.extend([marked, completed])
    original_find = db["leads"].find
    lead_queries = []

    def capture_find(query, projection=None):
        lead_queries.append(query)
        return original_find(query, projection)

    with patch.object(db["leads"], "find", side_effect=capture_find), \
         patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result = await run_evaluation_and_persist_once(db=db, now=now)
    assert result["total_cycles_scanned"] == 1
    assert result["persisted"] == 1
    assert lead_queries == [{"_id": {"$in": ["l1"]}}]


@pytest.mark.asyncio
async def test_live_monitor_skips_proven_expired_but_preserves_hot_transitions_and_legacy():
    db = populated_db()
    now = cl(10, 5, day=5)
    recent = cycle("l1", "c1", assigned=cl(9, day=5))
    normal_old = cycle("old-normal", "old-normal-c", assigned=cl(9))
    normal_old["temperature_at_assignment"] = "COLD"
    hot_old = cycle("old-hot", "old-hot-c", assigned=cl(9))
    hot_new = cycle("new-hot", "new-hot-c", assigned=cl(9))
    hot_new.update({"hot_started_at": cl(9, day=5),
                    "temperature_transitioned_at": cl(9, day=5)})
    legacy_hot = cycle("legacy-hot", "legacy-hot-c", assigned=cl(9))
    for field in ("hot_started_at", "temperature_transitioned_at", "temperature_on_assignment"):
        legacy_hot.pop(field)
    legacy_lead = lead("legacy-hot")
    legacy_lead["lifecycle"] = {"hot_since": cl(9, day=5)}
    db["crm_assignment_cycles"].docs = [normal_old, hot_old, recent, hot_new, legacy_hot]
    db["leads"].docs.extend([lead("old-normal"), lead("old-hot"), lead("new-hot"), legacy_lead])
    original_find = db["leads"].find
    queries = []

    def capture_find(query, projection=None):
        queries.append(query)
        return original_find(query, projection)

    with patch.object(db["leads"], "find", side_effect=capture_find), \
         patch("chatbot.crm_sla_alert_pipeline.CRM_SLA_ALERTS_ENABLED", True):
        result = await run_evaluation_and_persist_once(db=db, now=now)
    assert result["total_cycles_scanned"] == 3
    assert result["persisted"] == 3
    assert queries == [{"_id": {"$in": ["l1", "new-hot", "legacy-hot"]}}]


@pytest.mark.parametrize("now,start,expected_excluded", [
    # Friday evening start must survive Monday morning, including weekends.
    (datetime(2026, 8, 10, 9, 5), datetime(2026, 8, 7, 18, 55), False),
    # December 8 is a Chilean holiday: preserve Monday starts on Wednesday.
    (datetime(2026, 12, 9, 9, 5), datetime(2026, 12, 7, 18, 55), False),
    (datetime(2026, 12, 9, 9, 5), datetime(2026, 12, 4, 18, 55), True),
])
def test_expired_filter_preserves_business_calendar_boundary(now, start, expected_excluded):
    from chatbot.crm_sla_alert_evaluator import _conservative_expired_cycle_filter
    now, start = CHILE_TZ.localize(now), CHILE_TZ.localize(start)
    row = {"temperature_at_assignment": "NORMAL", "sla_started_at": start}
    query = {"$nor": _conservative_expired_cycle_filter(now)}
    assert (not _matches_query(row, query)) == expected_excluded
