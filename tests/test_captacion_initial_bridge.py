from datetime import datetime, timezone, timedelta
from hashlib import sha256
from unittest.mock import Mock
from concurrent.futures import ThreadPoolExecutor
from bson import ObjectId
import pytest
import mongomock
from chatbot import captacion_initial_bridge as b
from chatbot import captacion_initial_campaign as c
from test_captacion_initial_campaign import member,listing,NOW

@pytest.fixture
def setup(monkeypatch):
    db=mongomock.MongoClient().test
    uid=member(db,'fixture')
    doc,phone=listing(db,uid,1)
    reviewer=ObjectId();db.usuarios.insert_one({'_id':reviewer,'rol':'supervisor','is_active':True})
    monkeypatch.setattr(c.wa,'_property',lambda *_:(doc,phone))
    monkeypatch.setattr(c.wa,'send_enabled',lambda:True)
    monkeypatch.setattr(b,'_verify_session',lambda *_:True)
    monkeypatch.setenv('PROCASA_CAPTACION_INITIAL_BRIDGE_ENABLED','1')
    monkeypatch.setenv('PROCASA_CAPTACION_INITIAL_SEND_ENABLED','1')
    text='Mensaje sintético no enviado'
    plan={'state':'DRAFT_NOT_APPROVED','local_date':NOW.astimezone(c.CHILE).date().isoformat(),
      'limit':1,'start':'09:00','end':'19:00','interval':30,'items':[{'property_id':str(doc['_id']),
      'executive_id':uid,'phone_hash':c._hash_phone(phone),'assignment_cycle_id':'cycle',
      'text':text,'text_sha256':sha256(text.encode()).hexdigest()}]}
    plan['sha256']=b._digest(plan)
    return db,uid,doc,phone,str(reviewer),plan

def approve(setup,**kwargs):
    db,uid,doc,phone,reviewer,plan=setup
    return b.approve_manifest(db,plan,reviewer,now=NOW,history_check=kwargs.get('history_check',lambda p:True))

def test_off_is_default(setup,monkeypatch):
    monkeypatch.delenv('PROCASA_CAPTACION_INITIAL_BRIDGE_ENABLED')
    with pytest.raises(c.wa.Blocked,match='campana_no_habilitada'):approve(setup)
    assert not setup[0][c.APPROVALS].count_documents({})

def test_approval_exact_one_batch_and_scoped_token(setup):
    result=approve(setup);db=setup[0]
    row=db[c.APPROVALS].find_one();assert row['bridge_token_sha256']!=result['token']
    assert row['items'][0]['daily_limit']==1 and row['approved_by']==setup[4]
    with pytest.raises(c.wa.Blocked,match='lote_diario_ya_existe'):approve(setup)
    with pytest.raises(c.wa.Blocked,match='lote_no_autorizado'):b.control(db,result['batch_id'],'x'*40,'status',now=NOW)
    assert b.control(db,result['batch_id'],result['token'],'status',now=NOW)['items'][0]['state']=='PENDING'

def test_no_consent_no_approval(setup):
    setup[0][c.PERMISSIONS].delete_many({})
    with pytest.raises(c.wa.Blocked,match='ficha_no_elegible'):approve(setup)
    assert not setup[0][c.APPROVALS].count_documents({})

def test_existing_permissions_confirmed_for_exact_batch(setup):
    db,uid,doc,phone,reviewer,plan=setup
    db[c.PERMISSIONS].delete_many({})
    result=b.approve_manifest(db,plan,reviewer,now=NOW,
        history_check=lambda _:True,permissions_confirmed=True)
    assert db[c.APPROVALS].find_one()['items'][0]['permissions_confirmed'] is True
    assert db[c.PERMISSIONS].count_documents({})==0
    sender=Mock(return_value={'status':'accepted'})
    b.dispatch(db,result['batch_id'],result['token'],uid,str(doc['_id']),
        now=NOW,history_check=lambda _:True,sender=sender)
    assert sender.call_count==1

def test_existing_permissions_confirmation_respects_withdrawal(setup):
    db,uid,doc,phone,reviewer,plan=setup
    result=b.approve_manifest(db,plan,reviewer,now=NOW,
        history_check=lambda _:True,permissions_confirmed=True)
    db[c.PERMISSIONS].update_one({'_id':c._hash_phone(phone)},
        {'$set':{'revoked_at':NOW}})
    sender=Mock()
    assert b.dispatch(db,result['batch_id'],result['token'],uid,str(doc['_id']),now=NOW,
        history_check=lambda _:True,sender=sender)['status']=='blocked'
    sender.assert_not_called()

def test_local_first_contact_allows_pending_technical_metadata(setup,monkeypatch):
    db,uid,doc,phone,reviewer,plan=setup
    coll=c.Config.get_captacion_collection(db)
    coll.update_one({'_id':doc['_id']},{'$set':{
        'classification.assignment_ready':False,'classification.exclude_from_assignment':True,
        'availability_checked_at':NOW-timedelta(days=7)}})
    monkeypatch.setattr(c,'can_assign_property',lambda *_:{
        'assignment_ready':False,'assignment_block_reasons':[
            'explicitly_excluded','classification_not_final_or_not_persisted',
            'owner_probability_missing','no_auditable_final_decision']})
    with pytest.raises(c.wa.Blocked,match='ficha_no_elegible'):
        approve(setup)
    result=b.approve_manifest(db,plan,reviewer,now=NOW,history_check=lambda _:True,
        permissions_confirmed=True,allow_pending_validation=True)
    assert db[c.APPROVALS].find_one()['items'][0]['allow_pending_validation'] is True
    sender=Mock(return_value={'status':'accepted'})
    b.dispatch(db,result['batch_id'],result['token'],uid,str(doc['_id']),
        now=NOW,history_check=lambda _:True,sender=sender)
    assert sender.call_count==1

def test_local_first_contact_does_not_override_hard_broker_or_removal(setup,monkeypatch):
    db,uid,doc,phone,reviewer,plan=setup
    monkeypatch.setattr(c,'can_assign_property',lambda *_:{
        'assignment_ready':False,'assignment_block_reasons':['owner_probability_missing','hard_broker_veto']})
    with pytest.raises(c.wa.Blocked,match='ficha_no_elegible'):
        b.approve_manifest(db,plan,reviewer,now=NOW,history_check=lambda _:True,
            permissions_confirmed=True,allow_pending_validation=True)
    monkeypatch.setattr(c,'can_assign_property',lambda *_:{'assignment_ready':True})
    c.Config.get_captacion_collection(db).update_one({'_id':doc['_id']},
        {'$set':{'availability_status':'DESACTIVADO'}})
    with pytest.raises(c.wa.Blocked,match='ficha_no_elegible'):
        b.approve_manifest(db,plan,reviewer,now=NOW,history_check=lambda _:True,
            permissions_confirmed=True,allow_pending_validation=True)

def test_manifest_edit_blocked(setup):
    setup[-1]['items'][0]['text']='changed'
    with pytest.raises(c.wa.Blocked,match='lote_modificado'):approve(setup)

def test_provider_history_incomplete_blocks_approval(setup):
    with pytest.raises(c.wa.Blocked,match='historial_proveedor'):approve(setup,history_check=lambda p:False)

def test_only_authenticated_supervisor_can_approve(setup):
    db,uid,doc,phone,reviewer,plan=setup
    with pytest.raises(c.wa.Blocked,match='supervisor_requerido'):
        b.approve_manifest(db,plan,uid,now=NOW,history_check=lambda _:True)

def test_pause_stop_and_resume(setup):
    a=approve(setup);db,uid,doc,*_=setup;args=(db,a['batch_id'],a['token']);sender=Mock()
    assert b.control(*args,'pause',now=NOW)['state']=='PAUSED'
    with pytest.raises(c.wa.Blocked,match='lote_no_activo'):b.dispatch(*args,uid,str(doc['_id']),now=NOW,sender=sender)
    assert b.control(*args,'resume',now=NOW)['state']=='APPROVED'
    assert b.control(*args,'stop',now=NOW)['state']=='STOPPED'
    assert b.control(*args,'resume',now=NOW)['state']=='STOPPED';sender.assert_not_called()

def test_double_click_and_timeout_never_repeat(setup):
    a=approve(setup);db,uid,doc,*_=setup;args=(db,a['batch_id'],a['token'],uid,str(doc['_id']))
    sender=Mock(side_effect=TimeoutError('synthetic'))
    with ThreadPoolExecutor(max_workers=5) as pool:
        result=list(pool.map(lambda _:b.dispatch(*args,now=NOW,history_check=lambda _:True,sender=sender),range(5)))
    assert sender.call_count==1
    assert db[b.JOBS].find_one()['state']=='DELIVERY_UNKNOWN'
    assert b.dispatch(*args,now=NOW+timedelta(seconds=45),history_check=lambda _:True,sender=sender)['status']=='delivery_unknown'
    assert sender.call_count==1

def test_management_after_approval_blocks(setup):
    a=approve(setup);db,uid,doc,*_=setup
    db.captacion_management_events.insert_one({'property_id':str(doc['_id'])});sender=Mock()
    assert b.dispatch(db,a['batch_id'],a['token'],uid,str(doc['_id']),now=NOW,history_check=lambda _:True,sender=sender)['status']=='blocked'
    sender.assert_not_called()

def test_provider_log_match_and_incomplete():
    def get(path,token,params=None):
        if path=='/whatsapp-sessions':return [{'id':1,'log_messages':True}]
        return {'data':[{'to':'+56912345678'}],'last_page':1}
    assert b.provider_history_clear(['+56999999999'],get=get,token='fixture')
    assert not b.provider_history_clear(['+56912345678'],get=get,token='fixture')
    assert not b.provider_history_clear(['+56999999999'],get=lambda *a:[{'id':1,'log_messages':False}],token='fixture')

def test_provider_history_reads_past_third_page():
    requested=[]
    def get(path, token, params=None):
        if path=='/whatsapp-sessions':
            return [{'id':1,'log_messages':True}]
        requested.append(params['page'])
        return {'data':[{'to':'+56912345678'}] if params['page']==6 else [],'last_page':6}
    assert b.provider_history_clear(['+56999999999'],get=get,token='fixture')
    assert requested==list(range(1,7))
    assert not b.provider_history_clear(['+56912345678'],get=get,token='fixture')

def test_lower_cap_atomic(setup):
    db,uid,*_=setup
    def reserve(n):
        return c.reserve_slot(db,phone=f'+5690200{n:04d}',executive_id=uid,property_id=ObjectId(),
            assignment_cycle_id='cycle',now=NOW,approved_batch_id='fixture',text_sha256='a'*64,max_slots=1)
    with ThreadPoolExecutor(max_workers=10) as pool:results=list(pool.map(reserve,range(10)))
    assert sum(x is not None for x in results)==1

def test_http_routes_gated_when_disabled(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from chatbot.captacion_whatsapp_api import router
    monkeypatch.delenv('PROCASA_CAPTACION_INITIAL_BRIDGE_ENABLED',raising=False)
    app=FastAPI();app.include_router(router);client=TestClient(app)
    for route in ('approve','bridge'):
        assert client.post('/api/captacion/campana-inicial/'+route,json={}).status_code==403

def test_no_campaign_view_in_crm():
    from pathlib import Path
    assert not Path('templates/captacion_initial_campaign.html').exists()
    assert '/captacion/mensajeria-inicial' not in Path('templates/captacion_list.html').read_text()


def test_disconnected_executive_cannot_be_approved(setup, monkeypatch):
    monkeypatch.setattr(b,'_verify_session',lambda *_:False)
    with pytest.raises(c.wa.Blocked,match='sesion_no_verificada'):approve(setup)
    assert setup[0][c.APPROVALS].count_documents({})==0

def test_disconnected_after_approval_is_omitted_without_reservation(setup, monkeypatch):
    result=approve(setup);db,uid,doc,*_=setup
    monkeypatch.setattr(b,'_verify_session',lambda *_:False)
    sender=Mock()
    assert b.dispatch(db,result['batch_id'],result['token'],uid,str(doc['_id']),now=NOW,history_check=lambda _:True,sender=sender)['status']=='sesion_no_verificada'
    sender.assert_not_called()
    assert db[c.RESERVATIONS].count_documents({})==0

def test_separate_local_approval_token_and_explicit_confirmation(setup, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from chatbot import captacion_whatsapp_api as api
    db,uid,doc,phone,reviewer,plan=setup
    monkeypatch.setenv('PROCASA_CAPTACION_LOCAL_APPROVAL_TOKEN','a'*64)
    monkeypatch.setenv('PROCASA_CAPTACION_LOCAL_APPROVAL_USER_ID',reviewer)
    monkeypatch.setenv('PROCASA_CAPTACION_ADMIN_TEST_LOCAL_TOKEN','b'*64)
    monkeypatch.setattr(api,'get_db',lambda:db)
    approve_call=Mock(return_value={'batch_id':'initial-fixture','token':'x'*43,'items':1})
    monkeypatch.setattr(b,'approve_manifest',approve_call)
    app=FastAPI();app.include_router(api.router);client=TestClient(app)
    path='/api/captacion/campana-inicial/approve-local'
    payload={'manifest':plan,'confirm':True}
    assert client.post(path,json=payload).status_code==403
    assert client.post(path,json=payload,headers={'Authorization':'Bearer '+'b'*64}).status_code==403
    headers={'Authorization':'Bearer '+'a'*64}
    assert client.post(path,json={'manifest':plan,'confirm':False},headers=headers).status_code==400
    assert client.post(path,json={**payload,'send':True},headers=headers).status_code==400
    approve_call.assert_not_called()
    assert client.post(path,json=payload,headers=headers).status_code==200
    approve_call.assert_called_once_with(db,plan,reviewer)
    approve_call.reset_mock()
    assert client.post(path,json={**payload,'permissions_confirmed':False},headers=headers).status_code==400
    assert client.post(path,json={**payload,'permissions_confirmed':True},headers=headers).status_code==200
    approve_call.assert_called_once_with(db,plan,reviewer,permissions_confirmed=True,allow_pending_validation=True)
    monkeypatch.setenv('PROCASA_CAPTACION_ADMIN_TEST_LOCAL_TOKEN','a'*64)
    assert client.post(path,json=payload,headers=headers).status_code==403
    monkeypatch.delenv('PROCASA_CAPTACION_INITIAL_BRIDGE_ENABLED')
    assert client.post(path,json=payload,headers=headers).status_code==403


def recovery_plan(plan, **changes):
    import copy
    revised=copy.deepcopy(plan)
    previous=revised.pop('sha256')
    revised['stopped_manifest_sha256']=previous
    text='Mensaje corregido de prueba'
    revised['items'][0].update(text=text,text_sha256=sha256(text.encode()).hexdigest(),**changes)
    revised['sha256']=b._digest(revised)
    return revised


def test_stopped_reapproval_preserves_daily_identity_and_rotates_token(setup):
    db,uid,doc,phone,actor,plan=setup
    a=approve(setup)
    b.control(db,a['batch_id'],a['token'],'stop',now=NOW)
    revised=recovery_plan(plan)
    with pytest.raises(c.wa.Blocked):b.approve_manifest(db,revised,actor,now=NOW,history_check=lambda _:True)
    resumed=b.approve_manifest(db,revised,actor,now=NOW,history_check=lambda _:True,permissions_confirmed=True)
    assert resumed['batch_id']==a['batch_id'] and resumed['token']!=a['token']
    row=db[c.APPROVALS].find_one()
    assert row['prior_approvals'][0]['items'][0]['text']==plan['items'][0]['text']
    assert row['items'][0]['text']==revised['items'][0]['text']
    with pytest.raises(c.wa.Blocked,match='lote_no_autorizado'):
        b.control(db,a['batch_id'],a['token'],'resume',now=NOW)
    sender=Mock(return_value={'status':'accepted'})
    b.dispatch(db,resumed['batch_id'],resumed['token'],uid,str(doc['_id']),now=NOW,history_check=lambda _:True,sender=sender)
    assert sender.call_count==1 and not db[c.APPROVALS].find_one().get('dispatch_claim')


@pytest.mark.parametrize('state',['ACCEPTED','BLOCKED','DELIVERY_UNKNOWN','STARTED'])
def test_stopped_reapproval_never_retries_attempted(setup,state):
    db,uid,doc,phone,actor,plan=setup
    a=approve(setup)
    b.control(db,a['batch_id'],a['token'],'stop',now=NOW)
    db[b.JOBS].insert_one({'batch_id':a['batch_id'],'property_id':str(doc['_id']),'state':state})
    with pytest.raises(c.wa.Blocked):
        b.approve_manifest(db,recovery_plan(plan),actor,now=NOW,history_check=lambda _:True,permissions_confirmed=True)
    assert db[c.APPROVALS].find_one()['state']=='STOPPED'


@pytest.mark.parametrize('changes',[{'property_id':str(ObjectId())},{'phone_hash':'different'},{'assignment_cycle_id':'different'}])
def test_stopped_reapproval_never_transfers_identity(setup,changes):
    db,uid,doc,phone,actor,plan=setup
    a=approve(setup)
    b.control(db,a['batch_id'],a['token'],'stop',now=NOW)
    with pytest.raises(c.wa.Blocked):
        b.approve_manifest(db,recovery_plan(plan,**changes),actor,now=NOW,history_check=lambda _:True,permissions_confirmed=True)


def test_stopped_reapproval_blocked_during_dispatch_claim(setup):
    db,uid,doc,phone,actor,plan=setup
    a=approve(setup);b.control(db,a['batch_id'],a['token'],'stop',now=NOW)
    db[c.APPROVALS].update_one({'_id':a['batch_id']},{'$set':{'dispatch_claim':'in-flight'}})
    with pytest.raises(c.wa.Blocked):
        b.approve_manifest(db,recovery_plan(plan),actor,now=NOW,history_check=lambda _:True,permissions_confirmed=True)


@pytest.fixture
def preprovider_blocked(setup,monkeypatch):
    from types import SimpleNamespace
    from chatbot import crm_executive_outbound as outgoing, crm_executive_outbound_api as api
    db,uid,doc,phone,actor,plan=setup
    wa=c.wa
    session={'session_id':'123','user_id':uid,'token':'synthetic'}
    user={'telefono':'+56900000000'}
    monkeypatch.setattr(wa,'_session_for_user',lambda *_:(user,session))
    monkeypatch.setattr(wa,'_conflict',lambda *_:False)
    monkeypatch.setattr(outgoing,'_enabled_session_ids',lambda:{'123'})
    monkeypatch.setattr(outgoing,'verify_provider_sender_identity',lambda *a,**k:None)
    monkeypatch.setattr(api,'_session_status',lambda *_:'connected')
    monkeypatch.setattr(wa,'_provider_message_id',lambda _:'synthetic-receipt')
    monkeypatch.setattr(wa,'_register_management',lambda *a,**k:{'registered':True,'credited':False})
    monkeypatch.setenv('PROCASA_CAPTACION_INITIAL_SEND_ENABLED','1')
    initial=approve(setup)
    provider=Mock(return_value=SimpleNamespace(status_code=200,json=lambda:{'success':True}))
    def blocked_sender(db_,owner,prop,text,request,*,pre_provider_check):
        def stop_fence(*args):
            b.control(db,initial['batch_id'],initial['token'],'stop',now=NOW)
            return pre_provider_check(*args)
        return wa.send(db_,owner,prop,text,request,post=provider,pre_provider_check=stop_fence)
    def initial_dispatch(db_,**kw):
        return c.dispatch_approved(db_,**kw,clock=lambda:NOW,sender=blocked_sender)
    assert b.dispatch(db,initial['batch_id'],initial['token'],uid,str(doc['_id']),now=NOW,
        history_check=lambda _:True,sender=initial_dispatch)['status']=='blocked'
    provider.assert_not_called()
    assert db[wa.DISPATCHES].find_one()['state']=='blocked'
    assert 'provider_started_at' not in db[wa.DISPATCHES].find_one()
    revised=recovery_plan(plan)
    revised['preprovider_recovery_sha256']=revised.pop('stopped_manifest_sha256')
    revised.pop('sha256')
    revised['sha256']=b._digest(revised)
    return db,uid,doc,phone,actor,initial,revised,provider


def test_preprovider_recovery_complete_same_slot_and_one_call(preprovider_blocked):
    db,uid,doc,phone,actor,initial,revised,provider=preprovider_blocked
    stamp=NOW+timedelta(seconds=31)
    actual=b.approve_manifest(db,revised,actor,now=stamp,history_check=lambda _:True,permissions_confirmed=True)
    assert actual['batch_id']==initial['batch_id']
    assert b.control(db,actual['batch_id'],actual['token'],'status',now=stamp)['items'][0]['state']=='PENDING'
    def sender(*args,**kwargs):
        return c.wa.send(*args,**kwargs,post=provider)
    def dispatch(db_,**kw):
        return c.dispatch_approved(db_,**kw,clock=lambda:stamp,sender=sender)
    result=b.dispatch(db,actual['batch_id'],actual['token'],uid,str(doc['_id']),now=stamp,
        history_check=lambda _:True,sender=dispatch)
    assert result['status']=='accepted'
    assert provider.call_count==1
    assert db[c.RESERVATIONS].count_documents({})==1
    r=db[c.RESERVATIONS].find_one();assert r['state']=='ACCEPTED' and r['slot']==1 and r['prior_attempt']['state']=='BLOCKED'
    d=db[c.wa.DISPATCHES].find_one();assert d['state']=='accepted' and d['prior_attempts'][0]['state']=='blocked'
    assert 'provider_started_at' not in d['prior_attempts'][0] and 'provider_started_at' in d
    assert db[b.JOBS].find_one()['prior_attempts'][0]['state']=='BLOCKED'
    assert b.dispatch(db,actual['batch_id'],actual['token'],uid,str(doc['_id']),now=stamp,
        history_check=lambda _:True,sender=dispatch)['status']=='accepted'
    assert provider.call_count==1


@pytest.mark.parametrize('change',['provider_started','rejected','thread_message','reservation_unknown','permission_revoked'])
def test_preprovider_recovery_excludes_unsafe_cases(preprovider_blocked,change):
    db,uid,doc,phone,actor,initial,revised,provider=preprovider_blocked
    if change=='provider_started':db[c.wa.DISPATCHES].update_one({}, {'$set':{'provider_started_at':NOW}})
    if change=='rejected':db[b.JOBS].update_one({}, {'$set':{'state':'REJECTED'}})
    if change=='thread_message':db[c.wa.MESSAGES].insert_one({'thread_id':db[c.wa.THREADS].find_one()['_id']})
    if change=='reservation_unknown':db[c.RESERVATIONS].update_one({}, {'$set':{'state':'DELIVERY_UNKNOWN'}})
    if change=='permission_revoked':db[c.PERMISSIONS].update_one({}, {'$set':{'revoked_at':NOW}})
    with pytest.raises(c.wa.Blocked):
        b.approve_manifest(db,revised,actor,now=NOW+timedelta(seconds=31),history_check=lambda _:True,permissions_confirmed=True)
    provider.assert_not_called()


def test_provider_rejection_reason_persisted_on_first_real_attempt(setup,monkeypatch):
    from types import SimpleNamespace
    from chatbot import crm_executive_outbound as outgoing, crm_executive_outbound_api as api
    db,uid,doc,phone,actor,plan=setup
    wa=c.wa; session={'session_id':'123','user_id':uid,'token':'synthetic'}
    monkeypatch.setattr(wa,'_session_for_user',lambda *_:({'telefono':'+56900000000'},session))
    monkeypatch.setattr(wa,'_conflict',lambda *_:False)
    monkeypatch.setattr(outgoing,'_enabled_session_ids',lambda:{'123'})
    monkeypatch.setattr(outgoing,'verify_provider_sender_identity',lambda *a,**k:None)
    monkeypatch.setattr(api,'_session_status',lambda *_:'connected')
    provider=Mock(return_value=SimpleNamespace(status_code=429,json=lambda:{'success':False,'message':'Too many requests'}))
    res=wa.send(db,uid,str(doc['_id']),'fixture','request-1',post=provider)
    assert res['status']=='rejected'
    record=db[wa.DISPATCHES].find_one()
    assert record['provider_error_reason']=='rate_limit' and record['provider_http_status']==429
