"""Real MongoDB integration. Opt in ONLY with a loopback, disposable server.

EXEC_AUDIT_TEST_MONGO_URI=mongodb://127.0.0.1:27931
No mocks for atomic claims, projections, CAS, or aggregation expressions.
"""
import json
import os
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from bson import ObjectId
from pymongo import MongoClient
from pymongo.uri_parser import parse_uri

from chatbot import executive_intelligence_worker as worker
from chatbot import executive_whatsapp_audit as audit

OWNER = ObjectId('000000000000000000000001')
NOW = datetime.now(timezone.utc)


@pytest.fixture
def db(monkeypatch):
    uri = os.getenv('EXEC_AUDIT_TEST_MONGO_URI')
    if not uri:
        pytest.skip('requires explicitly configured disposable local MongoDB')
    parsed = parse_uri(uri)
    assert all(host in {'127.0.0.1', 'localhost', '::1'} for host, _ in parsed['nodelist'])
    assert not parsed.get('username') and not parsed.get('password')
    client = MongoClient(uri, serverSelectionTimeoutMS=2000, tz_aware=True)
    client.admin.command('ping')
    name = 'executive_audit_test_' + uuid4().hex
    database = client[name]
    database.usuarios.insert_one({'_id': OWNER, 'nombre': 'Synthetic Agent', 'rol': 'agente',
                                 'is_active': True, 'wasender': {'session_id': 100}})
    monkeypatch.setenv('PROCASA_WASENDER_SYNTHETIC_AGENT', json.dumps({
        'session_id': 100, 'webhook_secret': 'synthetic-secret-only',
        'api_token': 'synthetic-token-only', 'capture_enabled': True}))
    yield database
    # Only this newly created, uniquely named database on a loopback server.
    assert name.startswith('executive_audit_test_') and len(name) == 53
    client.drop_database(name)
    client.close()


def seed(db, count=2):
    lead = {'_id': ObjectId(), 'phone': '+56911112222',
            'lifecycle': {'assigned_to_user_id': str(OWNER), 'current_assignment_cycle_id': 'cycle-A'},
            'messages': [], 'commercial_intelligence': {
                'pending': True, 'pending_message_id': str(count - 1), 'pending_cycle_id': 'cycle-A',
                'pending_session_id': '100', 'pending_source': 'executive_whatsapp', 'pending_at': NOW}}
    for i in range(count):
        lead['messages'].append({'message_id': str(i), 'provider_message_id': str(i),
            'timestamp': (NOW + timedelta(seconds=i)).isoformat(), 'timestamp_source': 'provider',
            'channel': 'executive_whatsapp', 'assignment_cycle_id': 'cycle-A',
            'assigned_executive_id': str(OWNER), 'wasender_session_id': '100',
            'actor_type': 'customer' if i % 2 else 'human_agent',
            'content': 'Busco casa hasta 3500 UF' if i == 1 else 'Hola'})
    db.leads.insert_one(lead)
    db.crm_assignment_cycles.insert_one({'lead_id': str(lead['_id']), 'assignment_cycle_id': 'cycle-A',
        'assigned_to_user_id': str(OWNER), 'cycle_status': 'active', 'unassigned_at': None,
        'assigned_at': NOW - timedelta(hours=1)})
    return lead


def test_atomic_claim_only_one_worker_and_no_history_transfer(db):
    lead = seed(db)
    with ThreadPoolExecutor(max_workers=6) as pool:
        claims = list(pool.map(lambda _: worker._claim(db, lead['_id'], now=NOW), range(6)))
    winners = [c for c in claims if c]
    assert len(winners) == 1
    assert 'messages' not in winners[0]


def test_real_pipeline_incremental_batches_preserve_first_need(db):
    lead = seed(db, count=450)
    for number in range(3):
        claimed = worker._claim(db, lead['_id'], now=NOW + timedelta(minutes=number))
        assert worker._load_window(db, claimed)
        assert len(claimed['messages']) <= worker.WINDOW + 2
        assert worker.process_claimed(db, claimed, llm_enabled=False) == 'ready'
        saved = db.leads.find_one({'_id': lead['_id']})
        assert saved['commercial_intelligence']['summary']['search']['max_price_uf'] == 3500
        assert saved['commercial_intelligence']['pending'] is (number < 2)
    assert saved['commercial_intelligence']['last_processed_message_id'] == '449'


def test_new_message_during_classification_cannot_be_cleared(db):
    lead = seed(db)
    claimed = worker._claim(db, lead['_id'], now=NOW)
    def model(*_):
        db.leads.update_one({'_id': lead['_id']}, {'$set': {'commercial_intelligence.pending_message_id': 'new'}})
        return dict(intent='SEARCH_UPDATED', confidence=.5, search={}, needs_review=True)
    assert worker.process_claimed(db, claimed, propose=model) == 'superseded'
    saved = db.leads.find_one({'_id': lead['_id']})
    assert saved['commercial_intelligence']['pending']
    assert 'summary' not in saved['commercial_intelligence']


def test_expired_worker_cannot_finish_new_lease(db):
    lead = seed(db)
    old = worker._claim(db, lead['_id'], now=NOW)
    new = worker._claim(db, lead['_id'], now=NOW + timedelta(seconds=91))
    assert old['commercial_intelligence']['lease_token'] != new['commercial_intelligence']['lease_token']
    assert worker._finish(db, old, summary={'intent': 'OPT_OUT'}, status='ready') == 'superseded'
    assert db.leads.find_one({'_id': lead['_id']})['commercial_intelligence']['lease_token'] == new['commercial_intelligence']['lease_token']


@pytest.mark.parametrize('mutation', ['owner', 'cycle', 'disabled', 'capture'])
def test_revalidation_after_model_rejects_revocation(db, monkeypatch, mutation):
    lead = seed(db)
    claimed = worker._claim(db, lead['_id'], now=NOW)
    def model(*_):
        if mutation == 'owner':
            db.leads.update_one({'_id': lead['_id']}, {'$set': {'lifecycle.assigned_to_user_id': 'other'}})
        elif mutation == 'cycle':
            db.crm_assignment_cycles.update_one({'assignment_cycle_id': 'cycle-A'}, {'$set': {'cycle_status': 'closed'}})
        elif mutation == 'disabled':
            db.usuarios.update_one({'_id': OWNER}, {'$set': {'is_active': False}})
        else:
            monkeypatch.setenv('PROCASA_WASENDER_SYNTHETIC_AGENT', '{}')
        return dict(intent='SEARCH_UPDATED', search={}, confidence=.5, needs_review=False)
    assert worker.process_claimed(db, claimed, propose=model) in ('stale_assignment', 'superseded')
    assert 'summary' not in db.leads.find_one({'_id': lead['_id']})['commercial_intelligence']


def test_old_cycle_and_private_channel_never_leave_mongo(db):
    lead = seed(db)
    private = dict(lead['messages'][0], content='private-sentinel', message_id='private', channel='office')
    old = dict(private, channel='executive_whatsapp', assignment_cycle_id='old-cycle', message_id='old')
    db.leads.update_one({'_id': lead['_id']}, {'$push': {'messages': {'$each': [private, old]}}})
    claimed = worker._claim(db, lead['_id'], now=NOW)
    assert worker._load_window(db, claimed)
    assert all(m['content'] != 'private-sentinel' for m in claimed['messages'])


def test_duplicate_append_is_atomic_and_no_crm_side_effect(db):
    lead = seed(db)
    cycle = db.crm_assignment_cycles.find_one({'assignment_cycle_id': 'cycle-A'})
    parsed = dict(timestamp=NOW.isoformat(), timestamp_source='provider',
                  provider_message_id='new-event', from_me=False, content='Quiero agendar una visita')
    session = {'user_id': str(OWNER), 'session_id': '100'}
    def append(_):
        return audit._record_authorized(db, session=session, phone=lead['phone'], parsed=parsed, lead=lead, cycle=cycle)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(append, range(6)))
    assert results.count('stored') == 1
    assert len(db.leads.find_one({'_id': lead['_id']})['messages']) == 3
    assert db.crm_assignment_cycles.find_one({'_id': cycle['_id']}) == cycle
    assert db.crm_events.count_documents({}) == 0


def test_leased_front_rows_do_not_starve_other_leads(db):
    for _ in range(20):
        lead = seed(db)
        worker._claim(db, lead['_id'], now=NOW)
    eligible = seed(db)
    result = worker.process_pending_batch(db, limit=1, llm_enabled=False)
    assert result['processed'] == 1
    assert db.leads.find_one({'_id': eligible['_id']})['commercial_intelligence']['pending'] is False


def test_checkpoint_loss_is_visible(db):
    lead = seed(db)
    db.leads.update_one({'_id': lead['_id']}, {'$set': {
        'commercial_intelligence.version': worker.VERSION,
        'commercial_intelligence.last_processed_cycle_id': 'cycle-A',
        'commercial_intelligence.last_processed_message_id': 'missing'}})
    claimed = worker._claim(db, lead['_id'], now=NOW)
    assert worker.process_claimed(db, claimed, llm_enabled=False) == 'ready'
    summary = db.leads.find_one({'_id': lead['_id']})['commercial_intelligence']['summary']
    assert summary['history_incomplete'] and summary['needs_review']


def test_v1_search_is_rebuilt_not_blindly_trusted(db):
    lead = seed(db)
    db.leads.update_one({'_id': lead['_id']}, {'$set': {
        'commercial_intelligence.version': 'executive_hybrid_v1',
        'commercial_intelligence.last_processed_cycle_id': 'cycle-A',
        'commercial_intelligence.last_processed_message_id': '1',
        'commercial_intelligence.summary': {'intent': 'OPT_OUT', 'search': {'max_price_uf': 99999}}}})
    claimed = worker._claim(db, lead['_id'], now=NOW)
    assert worker.process_claimed(db, claimed, llm_enabled=False) == 'ready'
    summary = db.leads.find_one({'_id': lead['_id']})['commercial_intelligence']['summary']
    assert summary['search']['max_price_uf'] == 3500
    assert summary['contact_permission'] == 'OPTED_OUT'


def test_pending_index_is_idempotent(db):
    worker.ensure_indexes(db)
    worker.ensure_indexes(db)
    index = db.leads.index_information()['executive_intelligence_pending_lease']
    assert index['partialFilterExpression'] == {'commercial_intelligence.pending': True}


def test_office_append_preserves_executive_evidence(db, monkeypatch):
    from chatbot import storage, conversation_observability, crm_updates
    lead = seed(db, 120)
    monkeypatch.setattr(storage, 'get_db', lambda: db)
    monkeypatch.setattr(conversation_observability, 'resolve_or_create_conversation', lambda *a, **k: 'synthetic-conversation')
    monkeypatch.setattr(crm_updates, 'bump_crm_leads_version', lambda *a, **k: None)
    storage.guardar_mensaje(lead['phone'], 'assistant', 'Respuesta de oficina', lead_id=str(lead['_id']))
    saved = db.leads.find_one({'_id': lead['_id']})
    assert len(saved['messages']) == 121
    assert saved['messages'][:120] == lead['messages']
    history = storage.obtener_conversacion(lead['phone'])
    assert len(history) == 1 and history[0]['content'] == 'Respuesta de oficina'


def test_real_mongo_global_optout_is_durable_and_campaign_safe(db):
    from chatbot.price_drop_campaign_classifier import lead_must_not_be_contacted
    from chatbot.price_drop_leads_v2 import _contact_suppression_reasons
    lead = seed(db)
    cycle = db.crm_assignment_cycles.find_one({'assignment_cycle_id': 'cycle-A'})
    session = {'user_id': str(OWNER), 'session_id': '100'}
    parsed = dict(timestamp=NOW.isoformat(), timestamp_source='provider',
                  provider_message_id='client-global-stop', from_me=False,
                  content='No quiero más avisos')
    assert audit._record_authorized(
        db, session=session, phone=lead['phone'], parsed=parsed,
        lead=lead, cycle=cycle) == 'stored'
    saved = db.leads.find_one({'_id': lead['_id']})
    assert saved['price_drop_v2']['opted_out'] is True
    assert saved['price_drop_campaign_v1']['opted_out'] is True
    assert saved['contact_restrictions']['marketing_opt_out'] is True
    assert saved['contact_restrictions']['marketing_opt_out_provider_id'] == 'client-global-stop'
    assert lead_must_not_be_contacted(saved)
    assert 'explicit_opt_out' in _contact_suppression_reasons(saved)
    assert audit._record_authorized(
        db, session=session, phone=lead['phone'], parsed=parsed,
        lead=lead, cycle=cycle) == 'duplicate_or_reassigned'
    assert len(db.leads.find_one({'_id': lead['_id']})['messages']) == 3
    # A later customer-initiated service request is still a valid message;
    # it must never undo the marketing restriction.
    parsed = dict(parsed, provider_message_id='new-service',
                  content='Ahora necesito arrendar un departamento')
    assert audit._record_authorized(
        db, session=session, phone=lead['phone'], parsed=parsed,
        lead=lead, cycle=cycle) == 'stored'
    after = db.leads.find_one({'_id': lead['_id']})
    assert after['contact_restrictions']['marketing_opt_out'] is True
    assert lead_must_not_be_contacted(after)
    assert after.get('conversation_status') is None


def test_opportunity_ledger_persists_across_new_message_and_reassignment(db):
    lead = seed(db)
    db.leads.update_one({'_id': lead['_id']}, {
        '$set': {'messages.1.content': 'Quiero agendar una visita'}})
    claimed = worker._claim(db, lead['_id'], now=NOW)
    assert worker._load_window(db, claimed)
    assert worker.process_claimed(db, claimed, llm_enabled=False) == 'ready'
    saved = db.leads.find_one({'_id': lead['_id']})
    cases = saved['commercial_intelligence']['opportunities']
    assert len(cases) == 1
    assert cases[0]['status'] == 'PENDIENTE_GESTION'
    assert cases[0]['case_type'] == 'VISITA_SOLICITADA'
    assert saved['commercial_intelligence']['summary']['executive_management']['active_opportunity_id'] == cases[0]['opportunity_id']

    agent_reply = dict(lead['messages'][0], message_id='2', provider_message_id='2',
                       timestamp=(NOW + timedelta(seconds=2)).isoformat(),
                       content='Perfecto, lo reviso')
    customer_thanks = dict(lead['messages'][1], message_id='3', provider_message_id='3',
                           timestamp=(NOW + timedelta(seconds=3)).isoformat(),
                           content='Gracias')
    db.leads.update_one({'_id': lead['_id']}, {
        '$push': {'messages': {'$each': [agent_reply, customer_thanks]}},
        '$set': {
            'commercial_intelligence.pending': True,
            'commercial_intelligence.pending_message_id': '3',
            'commercial_intelligence.pending_at': NOW + timedelta(seconds=3),
        }})
    claimed2 = worker._claim(db, lead['_id'], now=NOW + timedelta(seconds=4))
    assert worker._load_window(db, claimed2)
    assert worker.process_claimed(db, claimed2, llm_enabled=False) == 'ready'
    after = db.leads.find_one({'_id': lead['_id']})
    cases2 = after['commercial_intelligence']['opportunities']
    assert len(cases2) == 1
    assert cases2[0]['opportunity_id'] == cases[0]['opportunity_id']
    assert cases2[0]['agent_reply_observed'] is True
    assert cases2[0]['status'] == 'PENDIENTE_GESTION'
    management = after['commercial_intelligence']['summary']['executive_management']
    assert management['case_type'] == 'VISITA_SOLICITADA'
    assert management['last_message_case_type'] == 'SIN_SENAL_CLARA'
    assert management['pending_customer_request'] is True
    assert after['commercial_intelligence']['opportunities_revision'] == 2

    db.crm_assignment_cycles.update_one({'assignment_cycle_id': 'cycle-A'}, {
        '$set': {'cycle_status': 'closed', 'unassigned_at': NOW + timedelta(seconds=5)}})
    db.crm_assignment_cycles.insert_one({
        'lead_id': str(lead['_id']), 'assignment_cycle_id': 'cycle-B',
        'assigned_to_user_id': str(OWNER), 'cycle_status': 'active',
        'unassigned_at': None, 'assigned_at': NOW + timedelta(seconds=5)})
    next_message = dict(customer_thanks, message_id='4', provider_message_id='4',
                        timestamp=(NOW + timedelta(seconds=6)).isoformat(),
                        assignment_cycle_id='cycle-B', content='Hola')
    db.leads.update_one({'_id': lead['_id']}, {
        '$push': {'messages': next_message},
        '$set': {
            'lifecycle.current_assignment_cycle_id': 'cycle-B',
            'commercial_intelligence.pending': True,
            'commercial_intelligence.pending_cycle_id': 'cycle-B',
            'commercial_intelligence.pending_message_id': '4',
            'commercial_intelligence.pending_at': NOW + timedelta(seconds=6),
        }})
    claimed3 = worker._claim(db, lead['_id'], now=NOW + timedelta(seconds=7))
    assert worker._load_window(db, claimed3)
    assert worker.process_claimed(db, claimed3, llm_enabled=False) == 'ready'
    next_saved = db.leads.find_one({'_id': lead['_id']})
    assert len(next_saved['commercial_intelligence']['opportunities']) == 1
    assert next_saved['commercial_intelligence']['opportunities'][0]['assignment_cycle_id'] == 'cycle-A'
    assert next_saved['commercial_intelligence']['summary']['executive_management']['open_opportunities_count'] == 0
    assert next_saved['commercial_intelligence']['summary']['executive_management']['active_opportunity_id'] is None


def test_stale_classification_never_writes_new_ledger(db):
    lead = seed(db)
    db.leads.update_one({'_id': lead['_id']}, {
        '$set': {'messages.1.content': 'Quiero agendar una visita'}})
    claimed = worker._claim(db, lead['_id'], now=NOW)
    def competing_message(*_args):
        db.leads.update_one({'_id': lead['_id']}, {
            '$set': {'commercial_intelligence.pending_message_id': 'new-event'}})
        return {'intent': 'NO_SIGNAL', 'search': {}, 'confidence': .7, 'needs_review': True}
    assert worker.process_claimed(db, claimed, propose=competing_message) == 'superseded'
    saved = db.leads.find_one({'_id': lead['_id']})
    assert 'opportunities' not in saved['commercial_intelligence']


def test_visit_outbox_real_mongo_office_resolution_and_concurrency(db, monkeypatch):
    from chatbot import admin_visit_alerts as alerts
    from chatbot.chatbot_queue import JOB_COLLECTION, KIND_JOB
    monkeypatch.setenv(alerts.FLAG, "1")
    alerts.ensure_indexes(db)
    lead = seed(db)
    db.leads.update_one({"_id": lead["_id"]}, {"$set": {
        "conversation_id": "office-conv",
        "messages": [{"role": "user", "actor_type": "customer", "timestamp": NOW.isoformat()},
                     {"role": "assistant", "lead_intent": "ASK_VISIT",
                      "batch_id": "batch", "generation_id": "generation"}]}})
    db[JOB_COLLECTION].insert_one({"_id": "job", "kind": KIND_JOB,
                                   "phone": lead["phone"], "is_from_me": False})
    batch = {"_id": "batch", "phone": lead["phone"], "conversation_id": "office-conv",
             "snapshot": [{"job_id": "job", "provider_id": "provider", "received_at": NOW}]}
    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(lambda _: alerts.record_office_visit(
            db, claimed=batch, generation_id="generation"), range(6)))
    assert outcomes.count(True) == 1
    saved = db.leads.find_one({"_id": lead["_id"]})
    entry = saved["commercial_intelligence"]["visit_admin_alerts"][0]
    assert entry["status"] == "waiting_property"
    assert alerts._pending(db, 3) == []
    db.leads.update_one({"_id": lead["_id"]}, {"$set": {"codigo": "6639"}})
    saved = db.leads.find_one({"_id": lead["_id"]})
    event = {"commercial_processing_state": "completed", "resolved_property_code": "6639",
             "assignment_cycle_id": "cycle-A", "source_inbound_provider_id": "provider",
             "received_at": NOW}
    alerts.bind_office_visits(db, lead=saved, event=event)
    oid = entry["opportunity_id"]
    assert alerts._pending(db, 3) == [(lead["_id"], oid)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        claims = list(pool.map(lambda _: alerts._claim(db, lead["_id"], oid), range(6)))
    assert len([x for x in claims if x]) == 1
    claimed = next(x for x in claims if x)
    assert "VISITA SOLICITADA" in alerts._message(claimed, oid)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda i: alerts._reserve_shared(
            db, claimed, str(i), now=NOW), range(6)))
    assert results.count(True) == 1
    assert not alerts._reserve_shared(db, claimed, "repeat", now=NOW + timedelta(hours=1))
    assert not alerts._reserve_shared(db, claimed, "future", now=NOW + timedelta(days=30))
    alerts._finish(db, lead["_id"], oid, "accepted", "synthetic-provider")
    assert alerts._pending(db, 3) == []
    assert db.leads.find_one({"_id": lead["_id"]})["commercial_intelligence"]["visit_admin_alerts"][0]["provider_message_id"] == "synthetic-provider"


def test_visit_alert_executive_cas_enqueues_once_real_mongo(db, monkeypatch):
    from chatbot import admin_visit_alerts as alerts
    monkeypatch.setenv(alerts.FLAG, "1")
    lead = seed(db)
    db.leads.update_one({"_id": lead["_id"]}, {"$set": {
        "messages.1.content": "Quiero agendar una visita", "codigo": "6639"}})
    claimed = worker._claim(db, lead["_id"], now=NOW)
    assert worker._load_window(db, claimed)
    assert worker.process_claimed(db, claimed, llm_enabled=False) == "ready"
    saved = db.leads.find_one({"_id": lead["_id"]})
    ledger = saved["commercial_intelligence"]["opportunities"]
    outbox = saved["commercial_intelligence"]["visit_admin_alerts"]
    assert len(outbox) == 1
    assert outbox[0]["opportunity_id"] == ledger[0]["opportunity_id"]
    assert outbox[0]["status"] == "pending"
    assert alerts._claim(db, lead["_id"], outbox[0]["opportunity_id"])
    assert not alerts._claim(db, lead["_id"], outbox[0]["opportunity_id"])


def test_visit_availability_shared_reservation_and_verified_reply(db):
    from chatbot import visit_automation_policy as policy
    from chatbot import visit_automation_store as store
    key = policy.availability_key("5544", "Arriendo", "synthetic-owner")
    args = dict(key=key, code="5544", operation="Arriendo",
                owner_identity="synthetic-owner", session_id="100", now=NOW)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: store.reserve_owner_check(db, **args), range(6)))
    assert results.count(True) == 1
    assert store.mark_owner_sent(db, key=key, revision=1, session_id="100",
                                 provider_id="request", now=NOW)
    response = dict(key=key, revision=1, owner_identity="synthetic-owner",
                    session_id="100", request_provider_id="request",
                    evidence_provider_id="reply", status="available", now=NOW)
    assert not store.record_owner_response(db, **dict(response, session_id="wrong"))
    assert not store.record_owner_response(db, **dict(response, request_provider_id="wrong"))
    assert store.record_owner_response(db, **response)
    assert not store.record_owner_response(db, **response)
    assert not store.reserve_owner_check(db, **dict(args, now=NOW+timedelta(days=14)))
    assert store.reserve_owner_check(db, **dict(args, now=NOW+timedelta(days=15)))
    assert db[store.AVAILABILITY].find_one({"_id": key})["revision"] == 2


def test_visit_action_reservation_is_atomic(db):
    from chatbot import visit_automation_store as store
    with ThreadPoolExecutor(max_workers=6) as pool:
        keys = list(pool.map(lambda _: store.reserve_action(
            db, case_id="case", action="ALERT_ADMIN_ALTERNATIVES", scope="revision-1"), range(6)))
    assert len([k for k in keys if k]) == 1
    key = next(k for k in keys if k)
    assert store.finish_action(db, key=key, status="accepted", reference="provider")
    assert not store.finish_action(db, key=key, status="accepted", reference="different")
    assert not store.reserve_action(db, case_id="case", action="ALERT_ADMIN_ALTERNATIVES", scope="revision-1")


@pytest.mark.asyncio
async def test_visit_pilot_real_mongo_capture_claim_and_effect_isolation(db, monkeypatch):
    from chatbot import visit_pilot as p
    from chatbot import visit_pilot_effects as effects
    from unittest.mock import AsyncMock
    phone = "+56900000000"
    monkeypatch.setenv(p.FLAG, "1")
    monkeypatch.setenv("PROCASA_VISIT_PILOT_CLIENT_PHONE", phone)
    monkeypatch.setenv("PROCASA_VISIT_PILOT_CLIENT_EMAIL", "qa@example.test")
    monkeypatch.setenv("PROCASA_VISIT_PILOT_PROPERTY_CODE", "5544")
    monkeypatch.setenv("PROCASA_VISIT_PILOT_DRIVE_FOLDER", "synthetic-private-folder")
    db.usuarios.insert_one({"_id":ObjectId(p.ADMIN_ID), "username":"qa-user",
        "nombre":"Ejecutivo Prueba","rol":"agente","is_active":True,
        "telefono":p.ADMIN_PHONE,"wasender":{"session_id":999}})
    result = p.open_case(db,username="qa-user",now=NOW)
    assert result["state"] == "waiting_intent"
    session = {"user_id":p.ADMIN_ID,"session_id":"999"}
    event = {"from_me":False,"timestamp_source":"provider","timestamp":NOW,
        "provider_message_id":"qa-in-1","content":"Me gustaría visitar la propiedad"}
    assert not p.capture_inbound(db,session=dict(session,user_id=str(OWNER)),phone=phone,parsed=event,now=NOW)
    assert not p.capture_inbound(db,session=session,phone="+56911112222",parsed=event,now=NOW)
    with ThreadPoolExecutor(max_workers=6) as pool:
        assert all(pool.map(lambda _: p.capture_inbound(db,session=session,phone=phone,parsed=event,now=NOW),range(6)))
    assert len(db[p.COLLECTION].find_one({"_id":phone})["inbox"]) == 1
    send = AsyncMock(return_value=("accepted","synthetic-provider-id",None))
    monkeypatch.setattr(effects,"_send",send)
    assert await effects.process_due(db) == "collecting"
    assert await effects.process_due(db) is None
    assert send.await_count == 1
    assert "RUT" in send.await_args.args[2]
    assert db.leads.count_documents({}) == 0
    assert db.visitas.count_documents({}) == 0
    assert db.visitas_pilot.count_documents({}) == 0
    assert p.capture_inbound(db,session=session,phone=phone,parsed=event,now=NOW)
    assert await effects.process_due(db) is None
    assert send.await_count == 1
    refusal = dict(event,provider_message_id="qa-in-2",content="No quiero enviar mi RUT")
    assert p.capture_inbound(db,session=session,phone=phone,parsed=refusal,now=NOW)
    assert await effects.process_due(db) == "manual_review"
    assert send.await_count == 1
    assert db[p.COLLECTION].find_one({"_id":phone})["state"] == "manual_review"


@pytest.mark.asyncio
async def test_office_pilot_alert_and_customer_questions_are_separate_and_unique(db, monkeypatch):
    from chatbot import visit_pilot as p
    from chatbot import visit_pilot_effects as effects
    from unittest.mock import AsyncMock
    monkeypatch.setenv(p.FLAG, "1")
    monkeypatch.setenv("PROCASA_VISIT_PILOT_CHANNEL", "office")
    monkeypatch.setenv("PROCASA_VISIT_PILOT_CLIENT_PHONE", p.ADMIN_PHONE)
    monkeypatch.setenv("PROCASA_VISIT_PILOT_CLIENT_EMAIL", "qa@example.test")
    monkeypatch.setenv("PROCASA_VISIT_PILOT_PROPERTY_CODE", "5544")
    monkeypatch.setenv("PROCASA_VISIT_PILOT_DRIVE_FOLDER", "synthetic-private-folder")
    db.usuarios.insert_one({"_id":ObjectId(p.ADMIN_ID), "username":"qa-user",
        "nombre":"Ejecutivo Prueba","rol":"agente","is_active":True,"telefono":p.ADMIN_PHONE})
    legacy = db.leads.insert_one({"phone":p.ADMIN_PHONE, "messages":[]}).inserted_id
    p.open_case(db, username="qa-user", now=NOW)
    cfg = p.scope()
    case = db[p.COLLECTION].find_one({"_id":p.ADMIN_PHONE})
    assert case["values"] == {"phone":p.ADMIN_PHONE}
    assert effects._contact_isolated(db,p.ADMIN_PHONE)
    event = {"from_me":False,"timestamp_source":"provider","timestamp":NOW,
        "provider_message_id":"office-qa-1","content":"Me gustaría visitar la propiedad"}
    session = {"user_id":p.ADMIN_ID,"session_id":"office"}
    assert not p.capture_inbound(db,session=dict(session,session_id="999"),phone=p.ADMIN_PHONE,parsed=event,now=NOW)
    assert p.capture_inbound(db,session=session,phone=p.ADMIN_PHONE,parsed=event,now=NOW)
    send = AsyncMock(side_effect=[("accepted","qa-alert-id",None),("accepted","qa-question-id",None)])
    monkeypatch.setattr(effects,"_send",send)
    monkeypatch.setattr(effects.asyncio,"sleep",AsyncMock())
    assert await effects.process_due(db) == "collecting"
    assert send.await_count == 2
    assert "VISITA SOLICITADA" in send.await_args_list[0].args[2]
    assert "correo electrónico" in send.await_args_list[1].args[2]
    assert "qa@example.test" not in send.await_args_list[1].args[2]
    assert p.capture_inbound(db,session=session,phone=p.ADMIN_PHONE,parsed=event,now=NOW)
    assert await effects.process_due(db) is None
    assert send.await_count == 2
    assert db.leads.find_one({"_id":legacy})["messages"] == []
    assert db.visitas.count_documents({}) == 0
    assert db.visitas_pilot.count_documents({}) == 0
    db.leads.update_one({"_id":legacy},{"$set":{"lifecycle.current_assignment_cycle_id":"active-cycle"}})
    assert not effects._contact_isolated(db,p.ADMIN_PHONE)


def test_real_visit_typo_escalates_existing_assignment_to_hot(db, monkeypatch):
    from chatbot import crm_service
    from chatbot.conversation_policy import should_offer_visit_data
    from chatbot.constants import LeadIntent
    from chatbot.executive_semantics import intent
    phone = "+56900001234"
    lead_id = db[crm_service.COLLECTION_CONVERSATIONS].insert_one({
        "phone": phone, "lead_temperature_effective":"COLD",
        "stage":"NEW", "last_intent":"ASK_INFO"
    }).inserted_id
    cycle_id = db.crm_assignment_cycles.insert_one({
        "lead_id":lead_id, "assignment_cycle_id":"visit-hot-regression-cycle",
        "assigned_to_user_id":str(OWNER), "cycle_status":"active",
        "unassigned_at":None, "temperature_at_assignment":"COLD",
        "sla_segments":[{"policy":"NON_HOT","segment_start":NOW-timedelta(minutes=30),
                         "segment_end":None,"end_reason":None}]
    }).inserted_id
    monkeypatch.setattr(crm_service,"get_db",lambda:db)
    monkeypatch.setattr(crm_service,"log_event",lambda *a,**k:None)
    msg = "me interesa visistarla"
    assert should_offer_visit_data(msg,"consulta_general")
    assert intent(msg) == "ASK_VISIT"
    assert crm_service.CrmService.update_intent(phone,LeadIntent.ASK_VISIT)
    saved = db[crm_service.COLLECTION_CONVERSATIONS].find_one({"_id":lead_id})
    cycle = db.crm_assignment_cycles.find_one({"_id":cycle_id})
    assert saved["last_intent"] == "ASK_VISIT"
    assert saved["lead_temperature_effective"] == "HOT"
    assert saved["lifecycle"]["hot_since"]
    assert cycle["temperature_at_assignment"] == "HOT"
    assert cycle["hot_started_at"]
    assert cycle["sla_segments"][0]["segment_end"] is not None
    assert cycle["sla_segments"][1]["policy"] == "HOT"
    assert cycle["assigned_to_user_id"] == str(OWNER)
    original_hot = cycle["hot_started_at"]
    crm_service.CrmService.update_intent(phone,LeadIntent.ASK_VISIT)
    after = db.crm_assignment_cycles.find_one({"_id":cycle_id})
    assert after["hot_started_at"] == original_hot
    assert len(after["sla_segments"]) == 2
    assert db.crm_assignment_cycles.count_documents({"lead_id":lead_id}) == 1
