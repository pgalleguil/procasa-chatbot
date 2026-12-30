import time, pytest, mongomock, copy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone,timedelta
from types import SimpleNamespace
from fastapi import FastAPI
from fastapi.testclient import TestClient
from bson import ObjectId
from chatbot import captacion_whatsapp as w, executive_whatsapp_audit as a, storage

@pytest.fixture
def flow(monkeypatch):
    for key in ('CAPTACION_WA_ENABLED','CAPTACION_WA_SEND_ENABLED','EXEC_AUDIT_ENABLED','EXEC_AUDIT_WRITE_ENABLED'):
        monkeypatch.setenv('PROCASA_'+key,'1')
    db=mongomock.MongoClient().test
    owner=str(ObjectId())
    s=dict(session_id='123',user_id=owner,token='fake',capture_enabled=True,secret='fixture')
    phone='+56912345678'
    prop=ObjectId()
    db[w.Config.CAPTACION_COLLECTION_NAME].insert_one(dict(_id=prop,gestion=dict(ejecutivo_id=owner,assignment_cycle_id='original'),classification=dict(state=w.VISIBLE_CLASSIFICATION_STATES[0]),details=dict(whatsapp_phone=phone)))
    monkeypatch.setattr(storage,'get_db',lambda:db)
    monkeypatch.setattr(a,'_session_from_storage',lambda sid:dict(s) if sid==s['session_id'] else None)
    monkeypatch.setattr(w,'_session_for_user',lambda *_:({'telefono':'test'},dict(s)))
    from chatbot import crm_executive_outbound as outgoing, crm_executive_outbound_api as api, commercial_visit_orchestration as visits
    monkeypatch.setattr(outgoing, '_enabled_session_ids', lambda:{'123'})
    monkeypatch.setattr(api, '_session_status', lambda *_:'connected')
    monkeypatch.setattr(outgoing, 'verify_provider_sender_identity', lambda *args,**kwargs:None)
    monkeypatch.setattr(w, '_provider_message_id', lambda *_:'receipt')
    monkeypatch.setattr(visits, 'enabled', lambda:False)
    monkeypatch.setattr(w, 'apply_captacion_visibility', lambda q:q)
    monkeypatch.setenv('PROCASA_VISIT_PILOT_ENABLED','0')
    monkeypatch.setenv('PROCASA_EXEC_AUDIT_REVERSE_LID_ENABLED','1')
    calls=[]
    def register(*args):
        calls.append(1)
        db[w.DISPATCHES].update_one({'_id':args[3]},{'$set':{'management_registered':True}})
        return dict(registered=True,credited=True)
    monkeypatch.setattr(w,'_register_management',register)
    def post(*args,**kwargs):
        assert db[w.THREADS].count_documents({'active':True})==1
        return SimpleNamespace(status_code=200,json=lambda:dict(success=True,id='receipt'))
    assert w.send(db,owner,prop,'Hola','request01',post=post)['status']=='accepted'
    db[w.THREADS].update_one({}, {'$set':{'linked_at':datetime.now(timezone.utc)-timedelta(seconds=10)}})
    app=FastAPI()
    app.include_router(a.router)
    def push(event,secret='fixture'):
        return TestClient(app).post('/webhook/ejecutivos/'+s['session_id'],json=event,headers={'X-Webhook-Signature':secret})
    event=dict(event='messages.received',timestamp=int(time.time())-1,data=dict(messages=dict(key=dict(remoteJid=phone[1:]+'@s.whatsapp.net',fromMe=False,id='reply'),messageBody='OK')))
    yield SimpleNamespace(**locals())
    assert calls==[1] and db.leads.count_documents({})==0

def test_chain(flow):
    f=flow
    assert f.push(f.event,'bad').status_code==401
    assert f.push(f.event).json()['status']=='captacion_stored'
    f.event['event']='messages.upsert'
    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(lambda _:f.push(f.event).json()['status'],range(8)))==['captacion_duplicate']*8
    echo=dict(event='message.sent',timestamp=int(time.time()),data=dict(status='sent',id='echo',to=f.phone,content='Hola'))
    assert f.push(echo).json()['status']=='captacion_stored'
    assert sorted(x['content'] for x in w.history(f.db,f.owner,f.prop)['messages'])==['Hola','OK']
    assert f.db[w.MESSAGES].count_documents({'from_me':False,'property_id':f.prop})==1

@pytest.mark.parametrize('kind',['audioMessage','imageMessage','videoMessage','stickerMessage','documentMessage'])
def test_media(flow,kind):
    f=flow
    m=f.event['data']['messages']
    del m['messageBody']
    m['message']={kind:{'url':'private.invalid'}}
    assert f.push(f.event).json()['status']=='captacion_stored'
    row=f.db[w.MESSAGES].find_one({'from_me':False})
    assert row['media_marker'] and 'private.invalid' not in str(row)

def test_restart_lid(flow,monkeypatch):
    f=flow
    monkeypatch.setattr(a,'_pn_from_lid',lambda *_:None)
    for i in range(2):
        new=mongomock.MongoClient().test
        for c in f.db.list_collection_names():
            for row in f.db[c].find(): new[c].insert_one(row)
        f.db=new
        monkeypatch.setattr(storage,'get_db',lambda:new)
        a._REVERSE_LID_CACHE.clear()
        lid=str(12345678900+i)+'@lid'
        monkeypatch.setattr(a,'_lid_from_pn',lambda *_:lid)
        f.event['data']['messages']['key'].update(remoteJid=lid,id=str(i))
        assert f.push(f.event).json()['status']=='captacion_stored'
    assert new[w.MESSAGES].count_documents({'from_me':False})==2

@pytest.mark.parametrize('case',['session','cycle','conflict','capacity','same_second'])
def test_current_loss(flow,case,monkeypatch):
    f=flow
    if case=='batch':
        m=f.event['data']['messages']
        m2=copy.deepcopy(m)
        m2['key']['id']='reply2'
        f.event['data']['messages']=[m,m2]
    if case=='session': f.s['session_id']='124'
    if case=='cycle': f.db[w.Config.CAPTACION_COLLECTION_NAME].update_one({}, {'$set':{'gestion.assignment_cycle_id':'next'}})
    if case=='delay':
        f.db[w.THREADS].update_one({}, {'$set':{'linked_at':datetime.now(timezone.utc)-timedelta(days=7)}})
        f.event['timestamp']-=6*86400
    if case=='same_second':
        f.db[w.THREADS].update_one({}, {'$set':{'linked_at':datetime.fromtimestamp(f.event['timestamp']+.4,timezone.utc)}})
    if case=='conflict': f.db.leads.insert_one({'phone':f.phone})
    if case=='capacity':
        monkeypatch.setattr(a,'_pn_from_lid',lambda *_:None)
        f.event['data']['messages']['key']['remoteJid']='12345678900@lid'
        for i in range(12): f.db[w.THREADS].insert_one(dict(active=True,session_id='123',executive_id=f.owner))
    r=f.push(f.event)
    assert r.status_code==200 and r.json()['status']=='ignored'
    assert f.db[w.MESSAGES].count_documents({'from_me':False})==0
    if case=='conflict': f.db.leads.delete_many({})

def test_flat_timestamp_preserved(flow):
    f=flow
    r=f.push(dict(event='message.sent',data=dict(id='flat',to=f.phone,status='sent',content='Otro',timestamp=int(time.time()))))
    assert r.status_code==200 and r.json()['status']=='captacion_stored'

def test_parallel_first_arrival(flow):
    f=flow
    with ThreadPoolExecutor(4) as pool:
        results=list(pool.map(lambda _:f.push(f.event).json()['status'], range(8)))
    assert results.count('captacion_stored')==1 and results.count('captacion_duplicate')==7
    assert len(w.history(f.db,f.owner,f.prop)['messages'])==2

def test_unlinked(flow):
    f=flow
    f.event['data']['messages']['key']['remoteJid']='56955554444@s.whatsapp.net'
    assert f.push(f.event).json()['status']=='ignored'
    assert f.db[w.MESSAGES].count_documents({'from_me':False})==0


def test_batch_and_delay(flow):
    f=flow
    f.db[w.THREADS].update_one({}, {'$set':{'linked_at':datetime.now(timezone.utc)-timedelta(days=7)}})
    f.event['timestamp']-=6*86400
    m=f.event['data']['messages']
    m2=copy.deepcopy(m)
    m2['key']['id']='reply2'
    f.event['data']['messages']=[m,m2]
    assert f.push(f.event).json()['statuses']==['captacion_stored','captacion_stored']
    assert f.push(f.event).json()['statuses']==['captacion_duplicate','captacion_duplicate']
    assert f.db[w.MESSAGES].count_documents({'from_me':False})==2

def test_durable_alias_with_13_links(flow,monkeypatch):
    f=flow
    lid='12345678900@lid'
    monkeypatch.setattr(a,'_pn_from_lid',lambda *_:f.phone)
    f.event['data']['messages']['key']['remoteJid']=lid
    assert f.push(f.event).json()['status']=='captacion_stored'
    assert f.db[w.THREADS].find_one({'property_id':f.prop})['verified_lid']==lid
    for i in range(12):
        f.db[w.THREADS].insert_one(dict(active=True,session_id='123',executive_id=f.owner))
    monkeypatch.setattr(a,'_pn_from_lid',lambda *_:None)
    monkeypatch.setattr(a,'_verified_lid_phone',lambda *a,**k:None)
    a._REVERSE_LID_CACHE.clear()
    f.event['data']['messages']['key']['id']='reply-after-restart'
    assert f.push(f.event).json()['status']=='captacion_stored'
    assert f.db[w.MESSAGES].count_documents({'from_me':False,'property_id':f.prop})==2


def test_stage_one_detail_vacation_switch_and_stop_through_signed_webhook(flow):
    f=flow
    messages=f.event['data']['messages']
    messages['messageBody']='No me escriban hasta la otra semana, estoy de vacaciones'
    assert f.push(f.event).json()['status']=='captacion_stored'
    saved=f.db[w.MESSAGES].find_one({'provider_message_id':'reply'})
    assert saved['reply_classification']=='CONTACT_LATER' and saved['reply_detail']=='VACATION'
    assert f.db[w.SUPPRESSIONS].count_documents({})==0
    assert f.db[w.THREADS].find_one()['active'] is True
    messages['key']['id']='switch';messages['messageBody']='Ya no la vendo, ahora la arriendo'
    assert f.push(f.event).json()['status']=='captacion_stored'
    assert f.db[w.MESSAGES].find_one({'provider_message_id':'switch'})['reply_detail']=='CHANGED_TO_RENT'
    messages['key']['id']='stop';messages['messageBody']='No me escriban más'
    assert f.push(f.event).json()['status']=='captacion_stored'
    assert f.db[w.SUPPRESSIONS].count_documents({'blocked':True})==1
    assert not f.db[w.THREADS].find_one()['active']
    assert f.db[w.MESSAGES].count_documents({'from_me':False})==3


def test_same_second_inbound_quarantines_unquoted_and_recovers_explicit_quote(flow):
    f=flow; from chatbot import executive_pilot_webhook as parser
    floor=datetime.now(timezone.utc).replace(microsecond=0)-timedelta(seconds=5)
    linked=floor+timedelta(milliseconds=100)
    f.db[w.THREADS].update_one({}, {'$set':{'linked_at':linked}})
    dispatch=f.db[w.DISPATCHES].find_one()
    f.db[w.DISPATCHES].update_one({'_id':dispatch['_id']},{'$set':{'provider_started_at':floor+timedelta(milliseconds=200),'created_at':floor+timedelta(milliseconds=150)}})
    packet={'timestamp':floor.isoformat(),'timestamp_source':'provider','provider_message_id':'unquoted','from_me':True,'content':'Hola'}
    f.monkeypatch.setattr(parser,'_parse_message',lambda *_:packet)
    packet.update(from_me=False,content='me interesa')
    assert f.push(f.event).json()['status']=='captacion_pending_temporal'
    assert f.push(f.event).json()['status']=='captacion_pending_temporal'
    assert f.db[w.PENDING_TIME].count_documents({'state':'PENDING_TIME_REVIEW'})==1
    assert f.db[w.MESSAGES].count_documents({'from_me':False})==0
    # Exact quote to the accepted provider receipt proves correspondence.
    f.event['data']['messages']['message']={'extendedTextMessage':{'text':'me interesa','contextInfo':{'stanzaId':'receipt'}}}
    packet.update(provider_message_id='quoted')
    assert f.push(f.event).json()['status']=='captacion_stored'
    assert f.db[w.MESSAGES].find_one({'provider_message_id':'quoted'})['time_verification']=='quoted_outgoing'
    assert len(w.history(f.db,f.owner,f.prop)['messages'])==2
    assert w.history(f.db,f.owner,f.prop)['pending_temporal']==1

def test_same_second_quote_before_echo_reconciles_once(flow):
    f=flow;from chatbot import executive_pilot_webhook as parser
    floor=datetime.now(timezone.utc).replace(microsecond=0)-timedelta(seconds=5)
    f.db[w.THREADS].update_one({}, {'$set':{'linked_at':floor+timedelta(milliseconds=100)}})
    dispatch=f.db[w.DISPATCHES].find_one()
    f.db[w.DISPATCHES].update_one({'_id':dispatch['_id']},{'$set':{'provider_started_at':floor+timedelta(milliseconds=200),'created_at':floor+timedelta(milliseconds=150),'state':'provider_attempt'},'$unset':{'provider_message_id':''}})
    f.event['data']['messages']['message']={'extendedTextMessage':{'text':'me interesa','contextInfo':{'stanzaId':'early-echo'}}}
    packet={'timestamp':floor.isoformat(),'timestamp_source':'provider','provider_message_id':'early-reply','from_me':False,'content':'me interesa'}
    f.monkeypatch.setattr(parser,'_parse_message',lambda *_:packet)
    assert f.push(f.event).json()['status']=='captacion_pending_temporal'
    packet.update(provider_message_id='early-echo',from_me=True,content='Hola')
    echo=dict(event='message.sent',data=dict(id='early-echo',to=f.phone,status='sent',content='Hola',timestamp=int(floor.timestamp())))
    assert f.push(echo).json()['status']=='captacion_stored'
    assert f.db[w.PENDING_TIME].find_one()['state']=='RESOLVED'
    assert f.db[w.MESSAGES].count_documents({'provider_message_id':'early-reply','from_me':False})==1
    assert f.db[w.MESSAGES].find_one({'provider_message_id':'early-reply'})['reply_classification']=='INITIAL_INTEREST'
