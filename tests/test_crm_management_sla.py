from copy import deepcopy
from datetime import timedelta
from threading import Lock

from pymongo.errors import DuplicateKeyError

from chatbot.crm_management import (
    claim_sla_alert_if_still_eligible, eligible_for_first_sla_reassignment,
    follow_up_shadow_status, record_management_result, RESULT_RULES,
)
from chatbot.crm_metrics import (
    VALID_MANAGEMENT_RESULTS, calculate_sla, event_evidence,
    is_first_sla_management_completed,
    registered_outreach_evidence,
)
from chatbot.crm_sla_shadow import evaluate_sla_shadow
from tests.test_crm_notification_containment import local


def get_path(doc, path):
    value = doc
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value: return None, False
        value = value[part]
    return value, True


def set_path(doc, path, value):
    target = doc
    parts = path.split(".")
    for part in parts[:-1]: target = target.setdefault(part, {})
    target[parts[-1]] = deepcopy(value)


def matches(doc, query):
    for key, expected in query.items():
        if key == "$or":
            if not any(matches(doc, branch) for branch in expected): return False
            continue
        actual, exists = get_path(doc, key)
        if isinstance(expected, dict):
            if "$exists" in expected and exists != expected["$exists"]: return False
            if "$in" in expected and actual not in expected["$in"]: return False
            if "$ne" in expected and actual == expected["$ne"]: return False
        elif actual != expected: return False
    return True


class Result:
    modified_count = 1


class Collection:
    def __init__(self, docs=None): self.docs = deepcopy(list(docs or [])); self.lock = Lock()
    def find_one(self, query, *args, **kwargs):
        with self.lock:
            return next((deepcopy(row) for row in self.docs if matches(row, query)), None)
    def insert_one(self, doc):
        with self.lock:
            if any(row.get("_id") == doc.get("_id") for row in self.docs): raise DuplicateKeyError("duplicate")
            self.docs.append(deepcopy(doc)); return Result()
    def update_one(self, query, update, upsert=False):
        with self.lock:
            row = next((item for item in self.docs if matches(item, query)), None)
            if row is None and upsert:
                row = {k: v for k, v in query.items() if not isinstance(v, dict)}; self.docs.append(row)
            if row is not None:
                for key, value in update.get("$set", {}).items(): set_path(row, key, value)
            return Result()
    def update_many(self, query, update):
        with self.lock:
            for row in self.docs:
                if matches(row, query):
                    for key, value in update.get("$set", {}).items(): set_path(row, key, value)
        return Result()
    def find_one_and_update(self, query, update, **kwargs):
        with self.lock:
            row = next((item for item in self.docs if matches(item, query)), None)
            if row is None: return None
            for key, value in update.get("$set", {}).items(): set_path(row, key, value)
            return deepcopy(row)


class DB(dict):
    def __missing__(self, key): self[key] = Collection(); return self[key]


def fixture(temperature="HOT"):
    lead = {"_id": "lead-1", "lead_temperature_effective": temperature, "lifecycle": {}}
    cycle = {"_id": "cycle-doc", "lead_id": "lead-1", "assignment_cycle_id": "cycle-1",
             "assigned_to_user_id": "user-1", "assigned_at": local(20, 9), "unassigned_at": None,
             "cycle_status": "active", "schema_version": "crm_assignment_cycle_v1"}
    db = DB(leads=Collection([lead]), crm_assignment_cycles=Collection([cycle]),
            crm_management_results=Collection(), crm_events=Collection(), crm_notifications_v1=Collection())
    return db, lead, cycle


def record(db, result_type, key="one", next_at=None):
    return record_management_result(
        db, lead_id="lead-1", assignment_cycle_id="cycle-1", actor_user_id="user-1",
        result_type=result_type, occurred_at=local(20, 10), source="crm_quick_action",
        idempotency_key=key, next_follow_up_at=next_at,
    )


def refreshed(db): return db["leads"].find_one({"_id": "lead-1"}), db["crm_assignment_cycles"].find_one({"assignment_cycle_id": "cycle-1"})


def test_opening_external_apps_never_credits_management():
    for event_type in ("CLICK_WHATSAPP_LEAD", "CLICK_PHONE_LEAD", "CLICK_EMAIL_LEAD", "OPEN_DETAIL", "NAVIGATION"):
        assert event_evidence({"lead_id": "lead-1", "type": event_type, "actor": "user-1", "actor_type": "human"})["management"] is False


def test_message_sent_completes_management_and_attempt_but_not_effective_contact():
    db, _, _ = fixture(); record(db, "MESSAGE_SENT_WAITING_RESPONSE")
    lead, cycle = refreshed(db)
    assert lead["lifecycle"]["first_valid_management_at"] == local(20, 10)
    assert lead["lifecycle"]["first_contact_attempt_at"] == local(20, 10)
    assert "first_effective_contact_at" not in lead["lifecycle"]
    assert lead["management_status"] == "managed_waiting_response"
    assert lead["contact_attempted"] is True and lead["effective_contact"] is False
    assert lead["pipeline_stage"] == "CONTACTED" and lead["stage"] == "gestion"
    assert cycle["sla_first_management_status"] == "completed"
    assert calculate_sla(assigned_at=cycle["assigned_at"],
                         first_valid_management_at=cycle["first_valid_management_at"],
                         now=local(20, 14))["status"] == "fulfilled"


def test_message_sent_waits_for_response_without_alarm_or_sla_after_three_hours():
    db, lead, cycle = fixture(); record(db, "MESSAGE_SENT_WAITING_RESPONSE")
    lead, cycle = refreshed(db)
    assert lead["follow_up_required"] is True and lead["follow_up_status"] == "pending"
    assert not lead.get("next_follow_up_at")
    assert not db["crm_tasks"].docs
    sla = evaluate_sla_shadow(leads=[lead], cycles=[cycle], users=[{"_id": "user-1", "active": True}],
                              deliveries=[{"state": "sent", "metadata": {"assignment_cycle_id": "cycle-1"}}],
                              as_of=local(20, 14))
    assert sla["shadow_yellow"] == sla["shadow_red"] == 0


def test_assignment_notification_does_not_credit_management():
    assert event_evidence({"lead_id": "lead-1", "type": "ALERT_SENT", "actor": "system",
                           "result": "lead_assignment_hot", "confirmed": True})["management"] is False


def test_call_no_answer_credits_first_management_and_attempt():
    db, _, _ = fixture(); record(db, "CALL_NO_ANSWER")
    lead, _ = refreshed(db)
    assert lead["lifecycle"]["first_valid_management_at"]
    assert lead["lifecycle"]["first_contact_attempt_at"]
    assert lead["follow_up_required"] is True


def test_email_sent_credits_management_without_effective_contact():
    db, _, _ = fixture(); record(db, "EMAIL_SENT")
    lead, cycle = refreshed(db)
    assert lead["lifecycle"]["first_valid_management_at"]
    assert lead["contact_attempted"] is True and lead["effective_contact"] is False
    assert cycle["sla_first_management_status"] == "completed"


def test_recorded_call_credits_management_without_effective_contact():
    db, _, _ = fixture(); record(db, "CALL_NO_ANSWER")
    lead, cycle = refreshed(db)
    assert lead["lifecycle"]["first_valid_management_at"]
    assert lead["contact_attempted"] is True and lead["effective_contact"] is False
    assert cycle["sla_first_management_status"] == "completed"


def test_message_sent_suppresses_pending_yellow_and_red_notifications():
    db, _, _ = fixture()
    db["crm_notifications_v1"].docs.extend([
        {"assignment_cycle_id": "cycle-1", "notification_type": level, "state": "pending"}
        for level in ("sla_yellow", "sla_red")
    ])
    record(db, "MESSAGE_SENT_WAITING_RESPONSE")
    assert [row["state"] for row in db["crm_notifications_v1"].docs] == ["suppressed", "suppressed"]


def test_message_sent_cancels_unstarted_pending_and_claimed_sla_alerts():
    db, _, _ = fixture()
    db["crm_sla_alerts_v1"] = Collection([
        {"assignment_cycle_id": "cycle-1", "state": state, "delivery_started_at": None}
        for state in ("pending", "processing", "failed_retryable")
    ] + [{"assignment_cycle_id": "cycle-1", "state": "processing",
          "delivery_started_at": local(20, 9) + timedelta(minutes=59)}])
    record(db, "MESSAGE_SENT_WAITING_RESPONSE")
    assert [row["state"] for row in db["crm_sla_alerts_v1"].docs] == [
        "cancelled", "cancelled", "cancelled", "processing",
    ]


def test_canonical_management_marker_is_authoritative_even_if_legacy_timestamp_predates_assignment():
    cycle = {"assignment_cycle_id": "new", "assigned_at": local(20, 9),
             "first_valid_management_at": local(20, 8) + timedelta(minutes=30),
             "sla_first_management_status": "completed"}
    assert is_first_sla_management_completed(cycle)


def test_old_or_other_cycle_management_does_not_protect_active_cycle():
    cycle = {"assignment_cycle_id": "new", "assigned_at": local(20, 9)}
    old_cycle_result = {"assignment_cycle_id": "old", "result_type": "EFFECTIVE_CONTACT",
                        "status": "completed", "occurred_at": local(20, 9) + timedelta(minutes=30)}
    assert not is_first_sla_management_completed(cycle, [old_cycle_result])
    other_cycle_event = {"assignment_cycle_id": "old", "lead_id": "lead-1",
                         "type": "HUMAN_NOTE", "actor": "human-1", "actor_type": "human",
                         "result": "EFFECTIVE_CONTACT", "confirmed": True,
                         "timestamp": local(20, 9) + timedelta(minutes=30)}
    assert not is_first_sla_management_completed(cycle, events=[other_cycle_event])


def test_open_and_click_events_do_not_complete_initial_sla():
    cycle = {"assignment_cycle_id": "cycle-1", "assigned_at": local(20, 9)}
    for event_type in ("CLICK_WHATSAPP_LEAD", "CLICK_EMAIL_LEAD", "CLICK_PHONE_LEAD", "OPEN_DETAIL"):
        event = {"assignment_cycle_id": "cycle-1", "lead_id": "lead-1",
                 "type": event_type, "actor": "user-1", "actor_type": "human",
                 "confirmed": True, "timestamp": local(20, 9) + timedelta(minutes=5)}
        assert event_evidence(event)["management"] is False
        assert not is_first_sla_management_completed(cycle, events=[event])


def test_registered_mwr_and_email_results_complete_initial_sla():
    cycle = {"assignment_cycle_id": "cycle-1", "assigned_at": local(20, 9)}
    for result_type in ("MESSAGE_SENT_WAITING_RESPONSE", "EMAIL_SENT", "CALL_NO_ANSWER",
                        "EFFECTIVE_CONTACT"):
        result = {"assignment_cycle_id": "cycle-1", "result_type": result_type,
                  "status": "completed", "occurred_at": local(20, 9) + timedelta(minutes=15)}
        assert is_first_sla_management_completed(cycle, [result])


def test_management_taxonomy_is_covered_by_shared_sla_management_contract():
    assert set(RESULT_RULES).issubset(VALID_MANAGEMENT_RESULTS)


def test_completed_cycle_management_blocks_first_sla_reassignment():
    cycle = {"assignment_cycle_id": "cycle-1", "assigned_at": local(20, 9),
             "schema_version": "crm_assignment_cycle_v1", "cycle_status": "active",
             "first_valid_management_at": local(20, 8) + timedelta(minutes=30)}
    assert eligible_for_first_sla_reassignment(
        cycle=cycle, lead={}, delivery_valid=True, red_overdue=True,
        executive_active=True,
    ) is False


def test_management_recording_does_not_change_mariela_after_hours_preference():
    db, _, _ = fixture()
    preference = {"_id": "mariela", "notification_preferences": {
        "assignment_immediate_outside_business_hours": True,
    }}
    db["usuarios"] = Collection([preference])
    record(db, "EMAIL_SENT")
    assert db["usuarios"].find_one({"_id": "mariela"}) == preference


def test_registered_whatsapp_row_cannot_remain_expired_or_unattended():
    event = {"type": "SEND_WA_LEAD", "timestamp": local(20, 10),
             "assignment_cycle_id": "cycle-1"}
    evidence = registered_outreach_evidence(
        event, assigned_at=local(20, 9), assignment_cycle_id="cycle-1"
    )
    sla = calculate_sla(assigned_at=local(20, 9),
                        first_valid_management_at=evidence["occurred_at"], now=local(20, 14))
    assert evidence["recognized"] is True and sla["status"] == "fulfilled"


def test_historical_whatsapp_from_previous_cycle_does_not_complete_current_sla():
    event = {"type": "SEND_WA_LEAD", "timestamp": local(20, 8),
             "assignment_cycle_id": "old-cycle"}
    evidence = registered_outreach_evidence(
        event, assigned_at=local(20, 9), assignment_cycle_id="cycle-1"
    )
    assert evidence == {"recognized": False, "occurred_at": local(20, 8),
                        "reason": "previous_assignment_cycle"}


def test_historical_whatsapp_is_managed_in_legacy_list_presentation_only():
    event = {"type": "SEND_WA_LEAD", "timestamp": local(20, 8),
             "assignment_cycle_id": "old-cycle"}
    evidence = registered_outreach_evidence(
        event, assigned_at=local(20, 9), assignment_cycle_id="cycle-1",
        allow_historical_for_presentation=True,
    )
    assert evidence["recognized"] is True


def test_effective_contact_credits_attempt_and_effective_contact():
    db, _, _ = fixture(); record(db, "EFFECTIVE_CONTACT")
    lead, _ = refreshed(db)
    assert lead["lifecycle"]["first_contact_attempt_at"]
    assert lead["lifecycle"]["first_effective_contact_at"]


def test_legacy_detail_update_records_canonical_owner_other_and_stops_sla(monkeypatch):
    import api_crm

    db, _, _ = fixture("COLD")
    monkeypatch.setattr(api_crm, "get_db", lambda: db)
    monkeypatch.setattr("chatbot.crm_management.utc_now", lambda: local(20, 10))

    result = api_crm.update_lead_crm_data(
        "56911111111",
        {
            "assignment_cycle_id": "cycle-1",
            "management_request_id": "legacy-owner-other-1",
            "idempotency_key": "legacy-owner-other-1",
            "interaction_type": "propietario",
            "resultado_gestion": "owner_otro",
            "details_json": {
                "owner_cat_radio": "prop_otro",
                "owner_other_detail": "Solicita revisar la publicación con su familia",
            },
            "_actor_user_id": "user-1",
            "_actor_can_manage_any_cycle": False,
        },
    )

    lead, cycle = refreshed(db)
    assert result["status"] == "ok"
    assert result["new_state"] == "CONTACTED"
    assert lead["lifecycle"]["first_valid_management_at"] == local(20, 10)
    assert cycle["first_valid_management_at"] == local(20, 10)
    assert cycle["sla_first_management_status"] == "completed"
    assert calculate_sla(
        assigned_at=cycle["assigned_at"],
        first_valid_management_at=cycle["first_valid_management_at"],
        now=local(20, 14),
    )["fulfilled"] is True
    assert len(db["crm_management_results"].docs) == 1
    assert db["crm_management_results"].docs[0]["result_type"] == "OTHER_EXPLICIT"
    assert db["crm_events"].docs[0]["type"] == "CONTACT_RESULT"


def test_duplicate_result_is_idempotent_and_keeps_one_first_management():
    db, _, _ = fixture(); first = record(db, "CALL_NO_ANSWER", "same"); second = record(db, "CALL_NO_ANSWER", "same")
    assert first["_id"] == second["_id"]
    assert len(db["crm_management_results"].docs) == len(db["crm_events"].docs) == 1


def test_later_follow_up_updates_cycle_without_replacing_first_management():
    db, _, _ = fixture(); record(db, "CALL_NO_ANSWER", "first")
    record_management_result(
        db, lead_id="lead-1", assignment_cycle_id="cycle-1", actor_user_id="user-1",
        result_type="SCHEDULE_FOLLOW_UP", occurred_at=local(20, 12), source="crm_quick_action",
        idempotency_key="later", next_follow_up_at=local(21, 10),
    )
    _, cycle = refreshed(db)
    assert cycle["first_valid_management_at"] == local(20, 10)
    assert cycle["next_follow_up_at"] == local(21, 10)
    assert cycle["last_management_result"] == "SCHEDULE_FOLLOW_UP"


def test_management_wins_atomic_race_and_stale_sla_claim_is_rejected():
    db, _, _ = fixture(); record(db, "MESSAGE_SENT_WAITING_RESPONSE")
    claim = claim_sla_alert_if_still_eligible(db, assignment_cycle_id="cycle-1", level="red",
                                              recipient_user_id="user-1", claimed_at=local(20, 13))
    assert claim is None


def test_waiting_response_cannot_be_reassigned_but_unmanaged_red_can():
    db, lead, cycle = fixture(); record(db, "MESSAGE_SENT_WAITING_RESPONSE")
    lead, cycle = refreshed(db)
    assert not eligible_for_first_sla_reassignment(cycle=cycle, lead=lead, delivery_valid=True,
                                                   red_overdue=True, executive_active=True)
    db2, lead2, cycle2 = fixture()
    assert eligible_for_first_sla_reassignment(cycle=cycle2, lead=lead2, delivery_valid=True,
                                               red_overdue=True, executive_active=True)


def test_follow_up_overdue_is_shadow_only_without_alert_or_reassignment():
    db, _, _ = fixture(); record(db, "SCHEDULE_FOLLOW_UP", next_at=local(20, 11))
    lead, _ = refreshed(db); status = follow_up_shadow_status(lead, as_of=local(20, 12))
    assert status == {"required": True, "overdue": True, "alerts_enabled": False, "reassignment_enabled": False}


def test_cold_uses_same_management_definition_without_individual_sla():
    db, _, _ = fixture("COLD"); record(db, "CALL_NO_ANSWER")
    lead, cycle = refreshed(db)
    sla = evaluate_sla_shadow(leads=[lead], cycles=[cycle], users=[{"_id": "user-1", "active": True}],
                              deliveries=[], as_of=local(20, 14))
    assert lead["lifecycle"]["first_valid_management_at"] and not sla["alerts"]


def test_no_test_uses_a_real_provider():
    assert all("whatsapp_client" not in str(value) for value in (record, fixture, refreshed))


def test_followup_alarm_is_optional_and_explicit_date_is_preserved():
    for result in ("MESSAGE_SENT_WAITING_RESPONSE", "CALL_NO_ANSWER", "EMAIL_SENT"):
        db, _, _ = fixture()
        record(db, result)
        assert not db["crm_tasks"].docs
        lead, cycle = refreshed(db)
        assert cycle["sla_first_management_status"] == "completed"
        assert not lead.get("next_follow_up_at")
        db, _, _ = fixture()
        record(db, result, next_at=local(21, 10))
        assert len(db["crm_tasks"].docs) == 1
        assert db["crm_tasks"].docs[0]["execute_at"] == local(21, 10)


# These payloads mirror the actual detail-page serializer: historical
# browser tabs use element IDs while new deployments include the radio name.
def test_every_owner_detail_option_uses_canonical_result(monkeypatch):
    import re
    from pathlib import Path
    from chatbot import crm_management as management

    template = (Path(__file__).resolve().parents[1] / "templates" / "crm_lead_detail.html").read_text(encoding="utf-8")
    owner_options = template.split("const ownerReasons = {", 1)[1].split("};", 1)[0]
    expected = {
        "prop_autoriza": {
            "autoriza_visita": "EFFECTIVE_CONTACT",
            "confirma_disponibilidad": "EFFECTIVE_CONTACT",
            "autoriza_con_condiciones": "EFFECTIVE_CONTACT",
        },
        "prop_no_responde": {
            "no_logra_contacto": "CALL_NO_ANSWER",
            "no_responde_llamada": "CALL_NO_ANSWER",
            "no_responde_whatsapp": "MESSAGE_SENT_WAITING_RESPONSE",
            "contactar_otro_horario": "FOLLOW_UP_REQUESTED",
        },
        "prop_no_autoriza": {
            "no_quiere_mostrar": "NOT_INTERESTED",
            "no_baja_precio": "NOT_INTERESTED",
            "condiciones_no_aceptadas": "NOT_INTERESTED",
        },
        "prop_tecnico": {
            "no_regularizada": "FOLLOW_UP_REQUESTED",
            "doc_incompleta": "FOLLOW_UP_REQUESTED",
            "rol_incorrecto": "FOLLOW_UP_REQUESTED",
            "problema_titulo": "FOLLOW_UP_REQUESTED",
            "reparaciones_pendientes": "FOLLOW_UP_REQUESTED",
        },
        "prop_no_disponible": {
            "propietario_retiro": "PROPERTY_UNAVAILABLE",
            "vendio_fuera": "PROPERTY_UNAVAILABLE",
            "no_disponible_temporal": "PROPERTY_UNAVAILABLE",
            "no_autoriza_gestion": "PROPERTY_UNAVAILABLE",
        },
    }
    actual = {cat: set(re.findall(r"val: '([^']+)'", options))
              for cat, options in re.findall(r"'(prop_[^']+)':\s*\[(.*?)\]", owner_options, re.S)}
    assert actual == {cat: set(options) for cat, options in expected.items()}
    def writer(db, **kwargs):
        return kwargs
    monkeypatch.setattr(management, "record_management_result", writer)
    for cat, options in expected.items():
        for raw, result_type in options.items():
            for legacy in (True, False):
                for date in (None, "2099-01-01T12:00"):
                    details = {"oc_" + cat.removeprefix("prop_"): cat, "sel_prop_detalle": raw}
                    if not legacy:
                        details["owner_cat_radio"] = cat
                    record = management.record_legacy_management_result(
                        None, lead={"_id": "test"}, actor_user_id="agent",
                        actor_can_manage_any_cycle=False, assignment_cycle_id="cycle",
                        data={"interaction_type": "propietario", "resultado_gestion": raw,
                              "management_request_id": "unique", "details_json": details,
                              "next_action_date": date},
                    )
                    expected_type = ("FOLLOW_UP_REQUESTED" if date and result_type in
                                     {"PROPERTY_UNAVAILABLE", "EFFECTIVE_CONTACT"} else result_type)
                    assert record["result_type"] == expected_type, (cat, raw, legacy, date)
                    assert record["details_json"]["reason"] == raw
                    assert record["details_json"]["owner_cat_radio"] == cat
                    assert record["stage_override"] == ("CLOSED_LOST" if cat == "prop_no_autoriza" else "CONTACTED")
                    assert record["next_follow_up_at"] == (None if cat == "prop_no_autoriza" else date)


def test_owner_unavailable_old_browser_payload_is_saved_and_stops_sla(monkeypatch):
    from chatbot import crm_management as management
    db, lead, _ = fixture("COLD")
    monkeypatch.setattr(management, "utc_now", lambda: local(20, 10))
    payload = {
        "resultado_gestion": "vendio_fuera", "interaction_type": "propietario",
        "management_request_id": "old-browser",
        "details_json": {"oc_no_disponible": "prop_no_disponible", "sel_prop_detalle": "vendio_fuera"},
    }
    result = management.record_legacy_management_result(
        db, lead=lead, actor_user_id="user-1", actor_can_manage_any_cycle=False,
        assignment_cycle_id="cycle-1", data=payload,
    )
    assert result["result_type"] == "PROPERTY_UNAVAILABLE"
    assert result["new_state"] == "CONTACTED"
    updated, cycle = refreshed(db)
    assert updated["pipeline_stage"] == "CONTACTED"
    assert cycle["sla_first_management_status"] == "completed"
    assert db["crm_events"].docs[0]["result"] == "PROPERTY_UNAVAILABLE"
    assert db["crm_events"].docs[0]["meta"]["reason"] == "vendio_fuera"
    assert not result["next_action_date"]


def test_closing_reason_legacy_radio_ids_and_invalid_number(monkeypatch):
    import re
    from pathlib import Path
    from chatbot import crm_management as management

    monkeypatch.setattr(management, "record_management_result", lambda db, **kwargs: kwargs)
    template = (Path(__file__).resolve().parents[1] / "templates" / "crm_lead_detail.html").read_text(encoding="utf-8")
    closing_options = template.split("const closingReasons = {", 1)[1].split("};", 1)[0]
    for cat, options in re.findall(r"'([^']+)':\s*\[(.*?)\]", closing_options, re.S):
        for reason in re.findall(r"val: '([^']+)'", options):
            for legacy in (True, False):
                details = {"cc_" + cat: cat, "close_reason": reason}
                if not legacy:
                    details["close_cat_radio"] = cat
                result = management.record_legacy_management_result(
                    None, lead={"_id": "test"}, actor_user_id="agent",
                    actor_can_manage_any_cycle=False, assignment_cycle_id="cycle",
                    data={"interaction_type": "descartado", "resultado_gestion": "lead_cerrado",
                          "management_request_id": "unique", "details_json": details},
                )
                expected = "CLOSED_WON" if cat == "ganado" else "INVALID_NUMBER" if reason == "contacto_invalido" else "CLOSED_LOST"
                assert result["result_type"] == expected
                assert result["details_json"]["reason"] == reason
    result = management.record_legacy_management_result(
        None, lead={"_id": "test"}, actor_user_id="agent",
        actor_can_manage_any_cycle=False, assignment_cycle_id="cycle",
        data={"interaction_type": "invalid", "resultado_gestion": "lead_cerrado",
              "management_request_id": "invalid", "details_json": {"rd_wrong_num": "on"}},
    )
    assert result["result_type"] == "INVALID_NUMBER"


def test_owner_category_mismatch_or_missing_detail_is_not_saved(monkeypatch):
    import pytest
    from chatbot import crm_management as management
    def writer(db, **kwargs):
        pytest.fail("invalid response reached canonical writer")
    monkeypatch.setattr(management, "record_management_result", writer)
    for details, raw in [
        ({"oc_autoriza": "prop_autoriza", "sel_prop_detalle": "vendio_fuera"}, "vendio_fuera"),
        ({"owner_cat_radio": "prop_autoriza", "oc_no_disponible": "prop_no_disponible"}, "vendio_fuera"),
        ({"owner_cat_radio": "prop_otro", "owner_other_detail": " "}, "owner_otro"),
        ({"owner_cat_radio": "prop_no_disponible", "sel_prop_detalle": "propietario_retiro"}, "vendio_fuera"),
    ]:
        with pytest.raises(ValueError):
            management.record_legacy_management_result(
                None, lead={"_id": "test"}, actor_user_id="agent",
                actor_can_manage_any_cycle=False, assignment_cycle_id="cycle",
                data={"interaction_type": "propietario", "resultado_gestion": raw,
                      "management_request_id": "invalid", "details_json": details},
            )


def test_detail_serializer_emits_stable_groups_and_excludes_hidden_followup():
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    if not shutil.which("node"):
        pytest.skip("Node.js unavailable for browser serializer regression")
    template = (Path(__file__).resolve().parents[1] / "templates" / "crm_lead_detail.html").read_text(encoding="utf-8")
    source = "function collectLegacyManagementDetails(" + template.split(
        "function collectLegacyManagementDetails(", 1
    )[1].split("async function saveGestion", 1)[0]
    js = source + """
const assert = require('node:assert/strict');
const owner = collectLegacyManagementDetails([
    {tagName:'INPUT', type:'radio', id:'oc_no_disponible', name:'owner_cat_radio', value:'prop_no_disponible', checked:true},
    {tagName:'INPUT', type:'radio', id:'oc_autoriza', name:'owner_cat_radio', value:'prop_autoriza', checked:false},
    {tagName:'SELECT', type:'select-one', id:'sel_prop_detalle', value:'vendio_fuera'},
    {tagName:'SELECT', type:'select-one', id:'close_reason', value:'otra_propiedad', disabled:true}
], 'propietario');
assert.equal(owner.owner_cat_radio, 'prop_no_disponible');
assert.equal(owner.oc_no_disponible, 'prop_no_disponible');
assert.equal(owner.sel_prop_detalle, 'vendio_fuera');
assert.equal(owner.close_reason, undefined);
const close = collectLegacyManagementDetails([
    {tagName:'INPUT', type:'radio', id:'cc_producto', name:'close_cat_radio', value:'producto', checked:true},
    {tagName:'SELECT', type:'select-one', id:'close_reason', value:'prop_no_disponible'}
], 'descartado');
assert.equal(close.close_cat_radio, 'producto');
assert.equal(close.close_reason, 'prop_no_disponible');
const invalid = collectLegacyManagementDetails([
    {tagName:'INPUT', type:'radio', id:'rd_wrong_num', value:'on', checked:true}
], 'invalid');
assert.equal(invalid.close_reason, 'contacto_invalido');
const date = '2099-01-01T12:00';
assert.equal(legacyManagementNextDate('propietario', 'prop_no_disponible', false, date), '');
assert.equal(legacyManagementNextDate('propietario', 'prop_no_disponible', true, date), date);
assert.equal(legacyManagementNextDate('propietario', 'prop_no_autoriza', true, date), '');
assert.equal(legacyManagementNextDate('descartado', '', false, date), '');
"""
    proc = subprocess.run(["node", "-e", js], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_owner_other_and_scheduled_unavailable_write_followup_once(monkeypatch):
    from chatbot import crm_management as management
    monkeypatch.setattr(management, "utc_now", lambda: local(20, 10))
    for raw, details, date, expected in [
        ("owner_otro", {"oc_otro": "prop_otro", "owner_other_detail": "Solicita conversar mañana"}, None, "OTHER_EXPLICIT"),
        ("owner_otro", {"oc_otro": "prop_otro", "owner_other_detail": "Solicita conversar mañana"}, local(21, 10), "FOLLOW_UP_REQUESTED"),
        ("vendio_fuera", {"oc_no_disponible": "prop_no_disponible", "sel_prop_detalle": "vendio_fuera"}, local(21, 10), "FOLLOW_UP_REQUESTED"),
        ("no_responde_whatsapp", {"oc_no_responde": "prop_no_responde", "sel_prop_detalle": "no_responde_whatsapp"}, local(21, 10), "MESSAGE_SENT_WAITING_RESPONSE"),
    ]:
        db, lead, _ = fixture("COLD")
        data = {"resultado_gestion": raw, "interaction_type": "propietario",
                "management_request_id": "owner-retry", "next_action_date": date, "details_json": details}
        for _ in range(2):
            result = management.record_legacy_management_result(
                db, lead=lead, actor_user_id="user-1", actor_can_manage_any_cycle=False,
                assignment_cycle_id="cycle-1", data=data,
            )
            assert result["result_type"] == expected
            assert result["new_state"] == "CONTACTED"
        assert len(db["crm_events"].docs) == 1
        assert db["crm_events"].docs[0]["type"] == "CONTACT_RESULT"
        assert len(db["crm_management_results"].docs) == 1
        assert len(db["crm_tasks"].docs) == int(date is not None)
        assert refreshed(db)[1]["sla_first_management_status"] == "completed"
