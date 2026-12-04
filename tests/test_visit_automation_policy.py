from datetime import datetime, timedelta, timezone
import pytest
from chatbot import visit_automation_policy as policy

NOW = datetime(2026, 12, 2, 15, tzinfo=timezone.utc)
KEY = policy.availability_key("5544", "Venta", "verified-owner")
CASE = dict(property_code="5544", owner_key=KEY, operation="Venta",
            assignment_cycle_id="cycle", search_id="search", intent_active=True,
            contact_allowed=True)
VALUES = dict(nombre="Cliente Prueba", rut="12.345.678-5",
              email="cliente@example.test", phone="+56911112222")
PREF = dict(search_id="search", verified=True, evidence_id="msg",
            kind="recurring", days=["sábado"], time_ranges=["mañana"])

def available(at=NOW, key=KEY):
    return dict(_id=key, status="available", verified=True,
                evidence_provider_id="owner-msg", confirmed_at=at)

@pytest.mark.parametrize("operation,days", [("Venta",30),("Arriendo",15)])
def test_availability_exact_window(operation,days):
    k = policy.availability_key("5544",operation,"owner")
    r = available(key=k)
    assert policy.availability_state(r,key=k,operation=operation,now=NOW+timedelta(days=days,seconds=-1))=="available"
    assert policy.availability_state(r,key=k,operation=operation,now=NOW+timedelta(days=days))=="needs_confirmation"

def test_owner_and_operation_are_isolated():
    assert KEY != policy.availability_key("5544","Venta","other")
    assert KEY != policy.availability_key("5544","Arriendo","verified-owner")
    assert policy.availability_state(available(),key="other",operation="Venta",now=NOW)=="needs_confirmation"

def test_unverified_owner_evidence_never_authorizes_order():
    r = available()
    r["verified"] = False
    assert policy.next_actions(CASE,r,verified_values=VALUES,preference=PREF,now=NOW)==["REQUEST_OWNER_AVAILABILITY"]

def test_reuse_known_data_and_schedule():
    assert policy.next_actions(CASE,available(),verified_values=VALUES,preference=PREF,now=NOW)==["ISSUE_ORDER_VIA_EXISTING_SERVICE"]

def test_only_missing_fields_are_requested():
    values = dict(VALUES)
    values.pop("rut")
    values.pop("email")
    assert policy.next_actions(dict(CASE,outstanding_fields=["email"]),available(),
        verified_values=values,preference=PREF,now=NOW)==[{"REQUEST_CLIENT_FIELDS":["rut"]}]

def test_do_not_repeat_outstanding_question():
    assert policy.next_actions(dict(CASE,schedule_question_pending=True),available(),
        verified_values=VALUES,preference=None,now=NOW)==[]

def test_expired_exact_date_or_other_search_requires_new_preference():
    p = dict(PREF,kind="specific",slots=["2026-12-01"],valid_until=NOW-timedelta(days=1))
    assert policy.next_actions(CASE,available(),verified_values=VALUES,preference=p,now=NOW)==["REQUEST_CLIENT_DAYS_AND_TIMES"]
    assert not policy.preference_known(dict(PREF,search_id="other"),search_id="search",now=NOW)

def test_flexible_preference_is_valid_if_explicit():
    p = dict(PREF,kind="flexible")
    assert policy.preference_known(p,search_id="search",now=NOW)

def test_friday_owner_timeout_skips_weekend():
    start = datetime(2026,12,4,20,tzinfo=timezone.utc) # Friday 17 Chile
    assert policy.owner_deadline(start)==datetime(2026,12,7,20,tzinfo=timezone.utc)
    r = dict(_id=KEY,status="sent",deadline_at=policy.owner_deadline(start))
    assert policy.next_actions(CASE,r,verified_values=VALUES,preference=PREF,now=start)==["WAIT_OWNER"]
    assert policy.next_actions(CASE,r,verified_values=VALUES,preference=PREF,now=policy.owner_deadline(start))==["ALERT_ADMIN_ALTERNATIVES"]

@pytest.mark.parametrize("status",["unavailable","suspended","reserved_property","no_response"])
def test_negative_availability_alerts_once(status):
    r=dict(_id=KEY,status=status)
    assert policy.next_actions(CASE,r,verified_values=VALUES,preference=PREF,now=NOW)==["ALERT_ADMIN_ALTERNATIVES"]
    assert policy.next_actions(dict(CASE,alternative_alert_recorded=True),r,verified_values=VALUES,preference=PREF,now=NOW)==[]

def test_cancelled_and_unsigned_paper_choice():
    assert policy.next_actions(dict(CASE,status="cancelled"),available(),verified_values=VALUES,preference=PREF,now=NOW)==[]
    assert policy.next_actions(dict(CASE,signature_mode="physical"),available(),verified_values=VALUES,preference=PREF,now=NOW)==["CONTINUE_WITH_PHYSICAL_ORDER"]
    assert policy.next_actions(dict(CASE,order_id="VIS-TEST"),available(),verified_values=VALUES,preference=PREF,now=NOW)==["CONTINUE_COORDINATION"]

def test_invalid_rut_phone_and_placeholder_name():
    assert policy.valid_rut("12.345.678-5")
    assert not policy.valid_rut("12.345.678-0")
    assert not policy.valid_rut("00.000.000-0")
    assert not policy.valid_client_field("nombre","Sin nombre")
    assert policy.next_actions(CASE,available(),verified_values=dict(VALUES,phone="invalid"),preference=PREF,now=NOW)==["MANUAL_REVIEW_CLIENT_IDENTITY"]


def test_owner_pending_alerts_use_business_clock_and_never_remind_owner():
    start = datetime(2026,12,4,21,45,tzinfo=timezone.utc)  # Friday 18:45 Chile
    r = dict(_id=KEY,status="sent",sent_at=start,deadline_at=policy.owner_deadline(start))
    monday = datetime(2026,12,7,12,15,tzinfo=timezone.utc)
    def plan(now, **flags):
        return policy.next_actions(dict(CASE, **flags),r,verified_values=VALUES,preference=PREF,now=now)
    assert plan(monday-timedelta(seconds=1)) == ["WAIT_OWNER"]
    assert plan(monday) == ["WAIT_OWNER","ALERT_EXECUTIVE_OWNER_PENDING"]
    assert plan(monday+timedelta(minutes=90),owner_wait_exec_alert_recorded=True) == ["WAIT_OWNER","ALERT_ADMIN_OWNER_PENDING"]
    assert plan(monday+timedelta(minutes=90),owner_wait_exec_alert_recorded=True,owner_wait_admin_alert_recorded=True) == ["WAIT_OWNER"]
    assert plan(r["deadline_at"]) == ["ALERT_ADMIN_ALTERNATIVES"]


def test_shared_inquiry_scope_and_expired_reply_and_single_clarification():
    import mongomock
    from chatbot import visit_automation_store as store
    db = mongomock.MongoClient().test
    key = policy.availability_key("5544","Venta","owner")
    args = dict(key=key,code="5544",operation="Venta",owner_identity="owner",session_id="session")
    assert store.reserve_owner_check(db,**args,now=NOW,single_question=True)
    assert not store.reserve_owner_check(db,**dict(args,session_id="another-session"),now=NOW+timedelta(minutes=1))
    assert store.mark_owner_sent(db,key=key,revision=1,session_id="session",provider_id="request-1",now=NOW)
    scope = dict(key=key,revision=1,owner_identity="owner",session_id="session",request_provider_id="request-1")
    assert store.reserve_owner_clarification(db,**scope,now=NOW+timedelta(minutes=1))
    assert not store.reserve_owner_clarification(db,**scope,now=NOW+timedelta(minutes=2))
    assert not store.record_owner_response(db,**scope,evidence_provider_id="late",status="available",now=policy.owner_deadline(NOW))
    assert store.record_owner_response(db,**scope,evidence_provider_id="on-time",status="available",now=NOW+timedelta(minutes=5))
    assert not store.reserve_owner_check(db,**args,now=NOW+timedelta(days=29))
    assert store.reserve_owner_check(db,**args,now=NOW+timedelta(days=31),single_question=True)
    row = db[store.AVAILABILITY].find_one({"_id":key})
    assert row["revision"] == 2 and row["recheck"] is True and row["clarification_reserved"] is False
    assert not store.record_owner_response(db,**scope,evidence_provider_id="old",status="available",now=NOW+timedelta(days=31))
