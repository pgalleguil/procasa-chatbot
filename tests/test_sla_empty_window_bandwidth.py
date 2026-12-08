"""Regression: an empty live SLA window must not query evidence collections."""
import asyncio
from datetime import datetime, timezone

from chatbot import crm_sla_alert_evaluator as evaluator


def test_empty_live_window_skips_evidence_queries(monkeypatch):
    now = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
    cycle = {"lead_id": "lead-1", "assignment_cycle_id": "cycle-1"}
    calls = []

    class Cursor:
        def __init__(self, rows):
            self.rows = rows

        async def to_list(self, length=None):
            return self.rows

    class Collection:
        def __init__(self, name):
            self.name = name

        def find(self, *args, **kwargs):
            calls.append(self.name)
            return Cursor({
                "crm_assignment_cycles": [cycle],
                "leads": [{"_id": "lead-1"}],
            }[self.name])

    class Database:
        def __getitem__(self, name):
            assert name in {"crm_assignment_cycles", "leads"}, name
            return Collection(name)

    monkeypatch.setattr(evaluator, "_within_live_alert_window", lambda *args: False)
    result = asyncio.run(evaluator.evaluate_sla_alerts(
        db=Database(), now=now, alert_cutover=now, live_current_only=True,
    ))
    assert calls == ["crm_assignment_cycles", "leads"]
    assert result["total_cycles_evaluated"] == 1
    assert result["current_window_cycles"] == 0
    assert result["excluded_by_reason"] == {"outside_current_alert_window": 1}
    assert result["included"] == 0
    assert result["alerts"] == []
    assert result["provider_calls"] == result["writes"] == 0


def test_live_monitor_excludes_managed_cycles_before_loading_leads(monkeypatch):
    now = datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)
    managed_marker = {"lead_id": "old-1", "assignment_cycle_id": "c1",
                      "first_valid_management_at": now}
    managed_status = {"lead_id": "old-2", "assignment_cycle_id": "c2",
                      "sla_first_management_status": "COMPLETED"}
    pending = {"lead_id": "new-1", "assignment_cycle_id": "c3"}
    calls = []

    class Cursor:
        def __init__(self, rows):
            self.rows = rows

        async def to_list(self, length=None):
            return self.rows

    class Collection:
        def __init__(self, name):
            self.name = name

        def find(self, query, *args, **kwargs):
            calls.append((self.name, query))
            if self.name == "crm_assignment_cycles":
                assert query["first_valid_management_at"] == {"$in": [None, ""]}
                assert query["sla_first_management_status"] == {
                    "$not": {"$regex": "^completed$", "$options": "i"}}
                # Deliberately return all rows to exercise the defensive
                # canonical Python guard too.
                return Cursor([managed_marker, managed_status, pending])
            assert self.name == "leads"
            assert query == {"_id": {"$in": ["new-1"]}}
            return Cursor([{"_id": "new-1"}])

    class Database:
        def __getitem__(self, name):
            return Collection(name)

    monkeypatch.setattr(evaluator, "_within_live_alert_window", lambda *args: False)
    result = asyncio.run(evaluator.evaluate_sla_alerts(
        db=Database(), now=now, alert_cutover=now, live_current_only=True,
    ))
    assert result["total_cycles_evaluated"] == 1
    assert result["included"] == 0
    assert [name for name, _ in calls] == ["crm_assignment_cycles", "leads"]
