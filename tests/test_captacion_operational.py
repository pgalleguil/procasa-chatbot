from datetime import datetime, timezone, timedelta

from captacion_operational import _sets_for_portfolio, load_operational_portfolio
from captacion_visibility import _CURRENT_EXTRACTION_VERSIONS
import mongomock


def test_operational_cards_ignore_historical_credit_reversals_and_other_owners():
    now = datetime(2026, 12, 15, 13, tzinfo=timezone.utc)
    cutoff = now - timedelta(days=2)
    version = _CURRENT_EXTRACTION_VERSIONS["yapo"][0]
    def prop(pid, owner="a", state="NUEVO", followup=None, at=cutoff):
        return {"_id": pid, "origen": "yapo", "fecha_extraccion_at": at,
                "yapo_batch_classification": {"classifier_version": version},
                "gestion": {"ejecutivo_id": owner, "estado": state, "next_followup": followup}}
    def event(pid, eid, when=now, owner="a", **extra):
        return {"property_id": pid, "event_id": eid, "event_type": "management_confirmed",
                "actor_user_id": owner, "occurred_at": when, "credited": True,
                "contact_attempt": True, **extra}
    props = [prop("old"), prop("managed", followup=now - timedelta(hours=1)),
             prop("reversed"), prop("other"), prop("closed", state="Captado"),
             prop("missing", at=None), prop("unassigned", owner=None),
             prop("captured", state="Captado")]
    events = [event("old", "e1", cutoff-timedelta(seconds=1)),
              event("managed", "e2", contact_effective=True),
              event("managed", "e3", contact_effective=True),
              event("reversed", "e4"), event("other", "e5", owner="b"),
              {**event("captured", "e6"), "event_type": "capture_confirmed"}]
    counts, queues = _sets_for_portfolio(props, events, {"e4"}, now)
    assert counts["total"] == 8 and counts["assigned"] == 7
    assert counts["managed"] == 2 and counts["pending"] == 4
    assert counts["missing_cutoff"] == 1 and counts["pending_closed"] == 1
    assert counts["effective"] == 1 and counts["captured"] == 1
    assert counts["overdue"] == 1 and counts["today"] == 0
    assert set(queues["pendientes"]) == {"old", "reversed", "other", "closed"}
    assert queues["seguimientos"] == ["managed"]
    assert queues["sin_asignar"] == ["unassigned"]
    assert queues["captadas"] == ["captured"]

    db = mongomock.MongoClient().db
    db.properties.insert_many(props)
    db.captacion_management_events.insert_many(events + [
        {"event_type": "management_reversed", "original_event_id": "e4"}
    ])
    scoped_counts, scoped_queues = load_operational_portfolio(
        db, db.properties, {"gestion.ejecutivo_id": "a"}, now
    )
    assert scoped_counts["total"] == 7
    assert scoped_counts["managed"] == 2
    assert scoped_counts["pending"] == 4
    assert scoped_queues["sin_asignar"] == []
