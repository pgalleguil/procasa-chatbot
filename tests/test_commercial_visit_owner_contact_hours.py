"""Regression: owner messages never start outside the Chile contact window."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from chatbot import commercial_visit_orchestration as visit

CL = ZoneInfo("America/Santiago")


@pytest.mark.parametrize("day,hour,minute,expected_day,expected_hour,expected_minute", [
    (4, 23, 59, 5, 9, 0),
    (5, 0, 57, 5, 9, 0),
    (5, 8, 59, 5, 9, 0),
    (5, 9, 0, 5, 9, 0),
    (5, 19, 59, 5, 19, 59),
    (5, 20, 0, 6, 9, 0),
    (6, 10, 30, 6, 10, 30),
    (6, 20, 0, 7, 9, 0),
])
def test_owner_window(day, hour, minute, expected_day, expected_hour, expected_minute):
    at = datetime(2026, 12, day, hour, minute, tzinfo=CL).astimezone(timezone.utc)
    expected = datetime(2026, 12, expected_day, expected_hour, expected_minute, tzinfo=CL)
    assert visit.owner_send_due(at) == expected


@pytest.mark.parametrize("month", [6, 12])
def test_owner_window_uses_local_time_in_both_seasons(month):
    at = datetime(2026, month, 5, 8, 59, tzinfo=CL).astimezone(timezone.utc)
    assert visit.owner_send_due(at) == datetime(2026, month, 5, 9, tzinfo=CL)


def test_all_owner_entrypoints_stop_before_db_or_transport_at_night():
    at = datetime(2026, 12, 5, 0, 57, tzinfo=CL).astimezone(timezone.utc)
    def unexpected(*args, **kwargs):
        pytest.fail("Provider must not be called outside owner contact hours")
    # Invalid stand-ins deliberately fail on any attempted DB access.
    assert visit.request_owner(None, {}, {}, {}, now=at, post=unexpected) == "owner_contact_hours"
    assert visit._request_owner(None, {}, {}, {}, now=at, post=unexpected) == "owner_contact_hours"
    assert visit.clarify_owner(None, {}, {}, {}, {}, now=at, post=unexpected) == "owner_contact_hours"
