from datetime import datetime,timezone,timedelta
from unittest.mock import Mock
from bson import ObjectId
import mongomock,pytest
from chatbot import captacion_admin_test as p
from chatbot import captacion_whatsapp as wa

NOW=datetime.now(timezone.utc).replace(microsecond=0)
@pytest.fixture
def setup(monkeypatch):
    db=mongomock.MongoClient().test
    admin_id,uid=ObjectId(),ObjectId()
    admin={'_id':admin_id,'rol':'supervisor','is_active':True,'telefono':'+56911111111'}
    user={'_id':uid,'rol':'agente','is_active':True,'nombre':'Agente prueba','telefono':'+56922222222'}
    db.usuarios.insert_many([admin,user])
    db.captacion_team_memberships.insert_one({'user_id':str(uid),'enabled':True,'start_date':'2020-01-01','end_date':None})
    monkeypatch.setenv('PROCASA_CAPTACION_ADMIN_TEST_USER_ID',str(admin_id))
    monkeypatch.setattr(wa,'send_enabled',lambda:True)
    monkeypatch.setattr(wa,'_conflict',lambda *a:False)
    session={'session_id':'123456','user_id':str(uid),'user_oid':uid,'token':'fixture-only'}
    def check(*a):return user,session,user['telefono']
    response=Mock(status_code=200);response.json.return_value={'success':True,'data':{'msgId':'fixture-sent'}}
    post=Mock(return_value=response)
    return db,admin,str(uid),session,check,post
def test_acceptance_fixed_admin_no_commercial_records(setup):
    db,admin,uid,session,check,post=setup
    result=p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    assert result['state']=='accepted'
    assert post.call_count==1 and post.call_args.kwargs['json']['to']==admin['telefono']
    assert 'PRUEBA PROCASA' in post.call_args.kwargs['json']['text']
    assert db.propiedades_captacion.count_documents({})==0 and db.leads.count_documents({})==0
    assert db.captacion_whatsapp_messages.count_documents({})==0
    with pytest.raises(wa.Blocked,match='prueba_diaria_ya_registrada'):
        p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    assert post.call_count==1
def test_wrong_admin_and_disabled(setup,monkeypatch):
    db,admin,uid,session,check,post=setup
    with pytest.raises(wa.Blocked):p.send_test(db,{**admin,'_id':ObjectId()},uid,now=NOW,post=post,session_check=check)
    monkeypatch.setattr(wa,'send_enabled',lambda:False)
    with pytest.raises(wa.Blocked):p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    post.assert_not_called()
def test_timeout_consumes_only_test_slot(setup):
    db,admin,uid,session,check,post=setup
    post.side_effect=TimeoutError('synthetic')
    assert p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)['state']=='delivery_unknown'
    with pytest.raises(wa.Blocked):p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    assert post.call_count==1
def msg(phone,text,mid,from_me=False,stamp=None):
    return {'event':'messages.upsert','data':{'messages':{'key':{'id':mid,'fromMe':from_me,'remoteJid':phone.lstrip('+')+'@s.whatsapp.net'},
             'message':{'conversation':text},'messageTimestamp':int((stamp or NOW+timedelta(seconds=1)).timestamp())}}}
def test_signed_response_classification_persists_and_deduplicates(setup):
    db,admin,uid,session,check,post=setup
    result=p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    job=db[p.JOBS].find_one()
    later=NOW+timedelta(seconds=5)
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],job['text'],'fixture-sent',True),now=later)=='captacion_admin_test_stored'
    reply='PRUEBA PROCASA '+result['code']+' Me interesa conversar'
    packet=msg(admin['telefono'],reply,'fixture-reply')
    assert p.capture_signed(db,session,admin['telefono'],packet,now=later)=='captacion_admin_test_stored'
    assert p.capture_signed(db,session,admin['telefono'],packet,now=later)=='captacion_admin_test_duplicate'
    data=p.status(db,admin,now=later)['jobs'][0]
    assert data['outbound_captured'] and data['classification']=='INITIAL_INTEREST'
    assert data['replies'][0]['text']=='Me interesa conversar'
    assert len(data['replies'])==1 and db.leads.count_documents({})==0
def test_private_wrong_code_wrong_session_and_expiry_never_stored(setup):
    db,admin,uid,session,check,post=setup
    r=p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    db[p.JOBS].update_one({}, {'$unset':{'provider_started_at':''}})  # legacy or no actual attempt
    later=NOW+timedelta(seconds=5)
    for text in ('texto privado','PRUEBA PROCASA 0000000000 Soy corredor'):
        assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],text,'private'),now=later) is None
    assert p.capture_signed(db,{**session,'session_id':'other'},admin['telefono'],msg(admin['telefono'],'PRUEBA PROCASA '+r['code']+' Soy corredor','x'),now=later) is None
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],'PRUEBA PROCASA '+r['code']+' Soy corredor','x'),now=NOW+timedelta(days=2)) is None
    assert db[p.MESSAGES].count_documents({})==0
def test_office_mirror_only_exact_tag(setup):
    db,admin,uid,session,check,post=setup
    r=p.send_test(db,admin,uid,now=NOW,post=post,session_check=check);job=db[p.JOBS].find_one()
    later=NOW+timedelta(seconds=5)
    assert p.ignore_office(db,job['executive_phone'],job['text'],False,now=later)
    assert p.ignore_office(db,job['executive_phone'],'PRUEBA PROCASA '+r['code']+' Soy corredor',True,now=later)
    assert not p.ignore_office(db,job['executive_phone'],'mensaje normal',False,now=later)
    assert not p.ignore_office(db,'+56933333333',job['text'],False,now=later)
def test_lid_requires_exact_reverse_identity(setup):
    db,admin,uid,session,check,post=setup
    p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    assert p.resolve_lid(db,session,'12345',now=NOW,reverse=lambda *_:'12345')==admin['telefono']
    assert p.resolve_lid(db,session,'12345',now=NOW,reverse=lambda *_:'99999') is None
def test_crm_page_retired_and_menu_removed():
    from pathlib import Path
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from chatbot.captacion_whatsapp_api import router
    app=FastAPI();app.include_router(router);client=TestClient(app)
    response=client.get('/captacion/mensajeria-inicial',follow_redirects=False)
    assert response.status_code==303 and response.headers['location']=='/captacion'
    assert 'href="/captacion/mensajeria-inicial"' not in Path('templates/captacion_list.html').read_text()
    assert not Path('templates/captacion_initial_campaign.html').exists()


def test_local_http_scoped_token_exact_recipient(setup,monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from chatbot import captacion_whatsapp_api as api
    db,admin,uid,*_=setup
    monkeypatch.setenv('PROCASA_CAPTACION_ADMIN_TEST_LOCAL_TOKEN','a'*64)
    monkeypatch.setattr(api,'get_db',lambda:db)
    send=Mock(return_value={'state':'accepted','code':'FIXTURE'})
    monkeypatch.setattr(p,'send_test',send)
    app=FastAPI();app.include_router(api.router);client=TestClient(app)
    path='/api/captacion/campana-inicial/admin-test-local'
    assert client.post('/api/captacion/campana-inicial/admin-test',json={}).status_code==404
    assert client.post(path,json={'executive_id':uid,'confirm':True}).status_code==403
    assert client.post(path,headers={'Authorization':'Bearer '+'b'*64},json={'executive_id':uid,'confirm':True}).status_code==403
    headers={'Authorization':'Bearer '+'a'*64}
    assert client.post(path,headers=headers,json={'executive_id':uid,'confirm':False}).status_code==400
    assert client.post(path,headers=headers,json={'executive_id':uid,'confirm':True,'phone':'arbitrary'}).status_code==400
    send.assert_not_called()
    assert client.post(path,headers=headers,json={'executive_id':uid,'confirm':True}).status_code==200
    send.assert_called_once();assert send.call_args.args[1]['_id']==admin['_id']

def test_existing_historical_lead_is_not_modified_by_tagged_probe(setup,monkeypatch):
    db,admin,uid,session,check,post=setup
    lead={'phone':admin['telefono'],'status':'historical_fixture','messages':[{'content':'previous'}]}
    db.leads.insert_one(lead)
    before=db.leads.find_one({'_id':lead['_id']})
    monkeypatch.setattr(wa,'_conflict',lambda *a:True)
    # Even with a historical lead, an exact internal probe stays isolated.
    result=p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    reply='PRUEBA PROCASA '+result['code']+' Soy corredor'
    later=NOW+timedelta(seconds=5)
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],reply,'qa-reply'),now=later)=='captacion_admin_test_stored'
    db[p.JOBS].update_one({}, {'$unset':{'provider_started_at':''}}) # no verified start/echo for natural reply
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],'Mensaje normal','regular'),now=later) is None
    assert db.leads.find_one({'_id':lead['_id']})==before
    assert db[p.JOBS].find_one()['classification']=='BROKER'
    assert db[p.MESSAGES].count_documents({})==1
    assert db.captacion_whatsapp_messages.count_documents({})==0

def test_session_preflight_historical_lead_but_no_live_visit(setup,monkeypatch):
    from chatbot import crm_executive_outbound as out, crm_executive_outbound_api as api, commercial_visit_orchestration as visit
    db,admin,uid,session,check,post=setup
    user=db.usuarios.find_one({'_id':ObjectId(uid)})
    db.leads.insert_one({'phone':admin['telefono']})
    monkeypatch.setattr(wa,'_session_for_user',lambda *args:(user,session))
    monkeypatch.setattr(out,'_enabled_session_ids',lambda:{session['session_id']})
    monkeypatch.setattr(api,'_session_status',lambda s:'connected')
    monkeypatch.setattr(out,'verify_provider_sender_identity',lambda *a,**k:None)
    monkeypatch.setattr(visit,'enabled',lambda:False)
    assert p._session_check(db,uid,admin['telefono'])[2]==user['telefono']
    monkeypatch.setattr(visit,'enabled',lambda:True)
    monkeypatch.setattr(visit,'owner_request_for_peer',lambda *a:{'active':True})
    with pytest.raises(wa.Blocked,match='consulta_visita_activa'):p._session_check(db,uid,admin['telefono'])


def test_natural_reply_existing_confirmed_job_isolated_and_deduplicated(setup):
    db,admin,uid,session,check,post=setup
    lead={'phone':admin['telefono'],'status':'historical','messages':[{'content':'previous'}]}
    db.leads.insert_one(lead)
    before=db.leads.find_one({'_id':lead['_id']})
    r=p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    job=db[p.JOBS].find_one()
    # Legacy job created before update still works without sending another.
    legacy=f"PRUEBA PROCASA {r['code']} — prueba interna. Responde con código."
    db[p.JOBS].update_one({'_id':job['_id']},{'$set':{'text':legacy}})
    sent=NOW+timedelta(seconds=1)
    later=NOW+timedelta(seconds=5)
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],legacy,'fixture-sent',True,sent),now=later)=='captacion_admin_test_stored'
    reply=msg(admin['telefono'],'SOY CORREDOR','natural-one',stamp=sent+timedelta(seconds=1))
    assert p.capture_signed(db,session,admin['telefono'],reply,now=later)=='captacion_admin_test_stored'
    assert p.capture_signed(db,session,admin['telefono'],reply,now=later)=='captacion_admin_test_duplicate'
    data=p.status(db,admin,now=later)['jobs'][0]
    assert data['outbound_captured'] and data['classification']=='BROKER'
    assert data['replies'][0]['text']=='SOY CORREDOR' and len(data['replies'])==1
    assert post.call_count==1
    assert db.leads.find_one({'_id':lead['_id']})==before
    assert db.captacion_whatsapp_messages.count_documents({})==0


def test_natural_reply_rejects_wrong_peer_session_and_outside_window(setup):
    db,admin,uid,session,check,post=setup
    p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    job=db[p.JOBS].find_one()
    sent=NOW+timedelta(seconds=2)
    later=NOW+timedelta(seconds=4)
    packet=msg(admin['telefono'],'Soy corredor','natural',stamp=sent+timedelta(seconds=1))
    db[p.JOBS].update_one({}, {'$unset':{'provider_started_at':''}})
    assert p.capture_signed(db,session,admin['telefono'],packet,now=later) is None
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],job['text'],'fixture-sent',True,sent),now=later)=='captacion_admin_test_stored'
    assert p.capture_signed(db,{**session,'session_id':'wrong'},admin['telefono'],packet,now=later) is None
    other='+56933333333'
    assert p.capture_signed(db,session,other,msg(other,'Soy corredor','wrong',stamp=sent),now=later) is None
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],'Soy corredor','early',stamp=NOW+timedelta(seconds=1)),now=later) is None
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],'PRUEBA PROCASA 0000000000 Soy corredor','bad',stamp=sent),now=later) is None
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],'Soy corredor','exec',True,sent),now=later) is None
    end=sent+p.NATURAL_REPLY_WINDOW
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],'Soy corredor','late',stamp=end),now=end) is None
    changed=NOW+timedelta(seconds=6)
    db.usuarios.update_one({'_id':admin['_id']},{'$set':{'telefono':other}})
    assert p.capture_signed(db,session,admin['telefono'],packet,now=changed) is None
    assert db[p.MESSAGES].count_documents({'direction':'inbound'})==0


def test_natural_reply_admin_mirror_is_ignored_not_double_stored(setup):
    db,admin,uid,session,check,post=setup
    p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    job=db[p.JOBS].find_one()
    sent=NOW+timedelta(seconds=1)
    later=NOW+timedelta(seconds=5)
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],job['text'],'fixture-sent',True,sent),now=later)=='captacion_admin_test_stored'
    mirror_id=ObjectId()
    db.usuarios.insert_one({'_id':mirror_id,'rol':'agente','is_active':True,'telefono':admin['telefono']})
    mirror={'session_id':'mirror','user_oid':mirror_id,'user_id':str(mirror_id)}
    phone=job['executive_phone']
    packet=msg(phone,'Soy corredor','mirror-reply',True,sent+timedelta(seconds=1))
    assert p.capture_signed(db,mirror,phone,packet,now=later)=='captacion_admin_test_mirror_ignored'
    assert p.capture_signed(db,mirror,phone,msg(phone,'Conversación normal','mirror-in',False,sent),now=later) is None
    assert db[p.MESSAGES].count_documents({'direction':'inbound'})==0
    assert db.leads.count_documents({})==0


def test_natural_reply_ambiguous_test_is_not_collected(setup):
    db,admin,uid,session,check,post=setup
    p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    job=db[p.JOBS].find_one()
    sent=NOW+timedelta(seconds=1)
    later=NOW+timedelta(seconds=5)
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],job['text'],'fixture-sent',True,sent),now=later)=='captacion_admin_test_stored'
    job=db[p.JOBS].find_one()
    db[p.JOBS].insert_one({**job,'_id':'ambiguous-fixture','code':'AAAAAAAAAA'})
    packet=msg(admin['telefono'],'Soy corredor','natural',stamp=sent)
    assert p.capture_signed(db,session,admin['telefono'],packet,now=later) is None
    assert db[p.MESSAGES].count_documents({'direction':'inbound'})==0


def test_early_signed_response_reconciled_when_echo_arrives(setup):
    db,admin,uid,session,check,post=setup
    p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    job=db[p.JOBS].find_one()
    db[p.JOBS].update_one({'_id':job['_id']},{'$set':{'provider_started_at':NOW}})
    sent=NOW+timedelta(seconds=1); later=NOW+timedelta(seconds=10)
    early=msg(admin['telefono'],'Soy corredor','early-reply',stamp=sent+timedelta(seconds=1))
    assert p.capture_signed(db,session,admin['telefono'],early,now=later)=='captacion_admin_test_pending'
    assert db[p.MESSAGES].count_documents({'direction':'pending_inbound'})==1
    assert db[p.MESSAGES].count_documents({'direction':'inbound'})==0
    assert p.capture_signed(db,session,admin['telefono'],early,now=later)=='captacion_admin_test_duplicate'
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],job['text'],'fixture-sent',True,sent),now=later)=='captacion_admin_test_stored'
    assert db[p.MESSAGES].count_documents({'direction':'pending_inbound'})==0
    assert db[p.MESSAGES].count_documents({'direction':'inbound'})==1
    assert p.status(db,admin,now=later)['jobs'][0]['classification']=='BROKER'
    assert db.leads.count_documents({})==0


def test_early_pending_before_provider_start_and_rejected_attempt_not_captured(setup):
    db,admin,uid,session,check,post=setup
    p.send_test(db,admin,uid,now=NOW,post=post,session_check=check)
    db[p.JOBS].update_one({}, {'$set':{'provider_started_at':NOW+timedelta(seconds=5)}})
    later=NOW+timedelta(seconds=10)
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],'Privado','before',stamp=NOW+timedelta(seconds=2)),now=later) is None
    db[p.JOBS].update_one({}, {'$set':{'state':'rejected'}})
    assert p.capture_signed(db,session,admin['telefono'],msg(admin['telefono'],'Privado','rejected',stamp=NOW+timedelta(seconds=6)),now=later) is None
    assert db[p.MESSAGES].count_documents({})==0
