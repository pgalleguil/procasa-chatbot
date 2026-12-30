"""Central first-contact origin is server-attested; no network or real DB."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest, mongomock
from bson import ObjectId
import captacion_management as management
from chatbot import captacion_initial_campaign as campaign, captacion_whatsapp as wa

@pytest.fixture
def scope(monkeypatch):
    db=mongomock.MongoClient().test
    owner=str(ObjectId());prop=ObjectId();phone='+56912345678';cycle='fixture-cycle'
    session={'session_id':'123','user_id':owner,'token':'fixture'}
    user={'_id':ObjectId(owner),'nombre':'Ejecutiva prueba','rol':'agente','telefono':'+56922222222'}
    doc={'_id':prop,'gestion':{'ejecutivo_id':owner,'assignment_cycle_id':cycle,'estado':'NUEVO','estado_captacion':'NUEVO','ejecutivo_nombre':'Ejecutiva prueba'},
         'classification':{'state':wa.VISIBLE_CLASSIFICATION_STATES[0]},'details':{'whatsapp_phone':phone}}
    collection=db[wa.Config.CAPTACION_COLLECTION_NAME];collection.insert_one(doc)
    monkeypatch.setattr(management,'_INDEXES_READY',False)
    monkeypatch.setattr(management.Config,'get_captacion_collection',lambda d:collection)
    monkeypatch.setattr(management,'recalculate_daily_metric',lambda *a,**k:{})
    monkeypatch.setattr(management,'bump_captacion_kpi_revision',lambda *a:None)
    import api_captacion,captacion_goals
    monkeypatch.setattr(api_captacion,'_invalidate_detail_cache',lambda *a:None)
    monkeypatch.setattr(api_captacion,'_invalidate_captacion_list_cache',lambda *a:None)
    monkeypatch.setattr(captacion_goals,'clear_captacion_management_rows_cache',lambda *a:None)
    monkeypatch.setattr(wa,'_session_for_user',lambda *_:(user,session))
    monkeypatch.setattr(wa,'_property',lambda *a,**k:(collection.find_one({'_id':prop}),phone))
    monkeypatch.setattr(wa,'_conflict',lambda *_:False)
    monkeypatch.setenv('PROCASA_CAPTACION_WA_ENABLED','1')
    monkeypatch.setenv('PROCASA_CAPTACION_WA_SEND_ENABLED','1')
    from chatbot import crm_executive_outbound as outgoing, crm_executive_outbound_api as api
    monkeypatch.setattr(outgoing,'_enabled_session_ids',lambda:{'123'})
    monkeypatch.setattr(outgoing,'verify_provider_sender_identity',lambda *a,**k:None)
    monkeypatch.setattr(api,'_session_status',lambda s:'connected')
    now=datetime.now(timezone.utc)
    key=wa._thread_key(session,phone)
    db[wa.THREADS].insert_one({'_id':key,'property_id':prop,'executive_id':owner,'session_id':'123','phone':phone,
                              'assignment_cycle_id':cycle,'active':True,'linked_at':now-timedelta(minutes=1)})
    monkeypatch.setattr(wa,'link',lambda *a:{'status':'linked'})
    reservation=campaign.reserve_slot(db,phone=phone,executive_id=owner,property_id=prop,
        assignment_cycle_id=cycle,now=now,approved_batch_id='fixture-batch',text_sha256=wa._hash('Hola'))
    request='initial-'+reservation['_id']
    return SimpleNamespace(**locals())


def test_central_request_cannot_be_forged_from_crm(scope):
    f=scope
    post=MagicMock()
    with pytest.raises(wa.Blocked,match='origen_campana_no_autorizado'):
        wa.send(f.db,f.owner,f.prop,'Hola',f.request,post=post)
    with pytest.raises(wa.Blocked,match='origen_campana_no_autorizado'):
        wa.send(f.db,f.owner,f.prop,'Distinto',f.request,post=post,pre_provider_check=lambda *a:True)
    post.assert_not_called()
    assert f.db[wa.DISPATCHES].count_documents({})==0


def test_first_central_contact_no_manual_credit_and_later_manual_counts(scope):
    f=scope
    monkeypatch=f.monkeypatch
    monkeypatch.setattr(wa,'_provider_message_id',lambda *_:'central-id')
    post=MagicMock(return_value=SimpleNamespace(status_code=200,json=lambda:{'success':True}))
    res=wa.send(f.db,f.owner,f.prop,'Hola',f.request,post=post,pre_provider_check=lambda *a:True)
    assert res=={'status':'accepted','management_registered':True,'management_credited':False}
    ledger=f.db[management.LEDGER_COLLECTION]
    event=ledger.find_one()
    assert event['event_type']=='central_initial_contact' and event['credited'] is False
    assert event['actor_user_id']=='SYSTEM_CENTRAL_CAPTACION' and event['sending_executive_id']==f.owner
    assert 'dedup_key' not in event
    current=f.collection.find_one({'_id':f.prop})['gestion']
    assert current['primer_whatsapp_origen']==wa.ORIGIN_CENTRAL
    assert current['estado']=='En gestión'
    assert 'fecha_ultima_gestion' not in current and 'first_valid_action_at' not in current
    assert f.db[wa.MESSAGES].find_one({'from_me':True})['management_origin']==wa.ORIGIN_CENTRAL
    # Replaying the verified projection does not add credit or events.
    attempt=f.db[wa.DISPATCHES].find_one()
    assert wa._register_management(f.db,f.owner,f.prop,attempt['_id'],f.cycle,f.now)=={'registered':True,'credited':False}
    assert ledger.count_documents({})==1
    # A subsequent genuine manual WhatsApp receives its own credit.
    monkeypatch.setattr(wa,'_provider_message_id',lambda *_:'manual-id')
    assert wa.send(f.db,f.owner,f.prop,'Seguimiento','manual-01',post=post)['management_credited'] is True
    assert ledger.count_documents({'credited':True,'actor_user_id':f.owner})==1
    assert f.collection.find_one({'_id':f.prop})['gestion']['primer_whatsapp_origen']==wa.ORIGIN_CENTRAL
    history=wa.history(f.db,f.owner,f.prop)['messages']
    assert [m['management_origin'] for m in history]==[wa.ORIGIN_CENTRAL,wa.ORIGIN_EXECUTIVE]


def test_signed_echo_and_owner_reply_keep_origin_and_classification(scope):
    f=scope;mp=f.monkeypatch
    mp.setattr(wa,'_provider_message_id',lambda *_:'central-api')
    post=MagicMock(return_value=SimpleNamespace(status_code=200,json=lambda:{'success':True}))
    wa.send(f.db,f.owner,f.prop,'Hola',f.request,post=post,pre_provider_check=lambda *a:True)
    from chatbot import executive_pilot_webhook as parser
    stamp=datetime.now(timezone.utc)-timedelta(milliseconds=100)
    packet={'timestamp':stamp.isoformat(),'timestamp_source':'provider','provider_message_id':'central-echo','from_me':True,'content':'Hola'}
    mp.setattr(parser,'_parse_message',lambda *_:packet)
    assert wa.capture_signed(f.db,f.session,f.phone,{})=='captacion_stored'
    assert f.db[wa.MESSAGES].find_one({'provider_message_id':'central-echo'})['management_origin']==wa.ORIGIN_CENTRAL
    packet.update(provider_message_id='owner-reply',from_me=False,content='Me interesa')
    assert wa.capture_signed(f.db,f.session,f.phone,{})=='captacion_stored'
    assert wa.capture_signed(f.db,f.session,f.phone,{})=='captacion_duplicate'
    stored=f.db[wa.MESSAGES].find_one({'provider_message_id':'owner-reply'})
    assert stored['reply_classification']=='INITIAL_INTEREST'
    history=wa.history(f.db,f.owner,f.prop)['messages']
    assert len(history)==2
    assert next(m for m in history if m['from_me'])['management_origin']==wa.ORIGIN_CENTRAL
    reply=next(m for m in history if not m['from_me'])
    assert reply['reply_label']=='Interés inicial'
    assert f.db[management.LEDGER_COLLECTION].count_documents({'credited':True})==0


def test_existing_crm_conversation_labels_only():
    html=Path('templates/captacion_detail.html').read_text(encoding='utf8')
    assert 'Primer contacto centralizado' in html and 'item.reply_label' in html
    assert not Path('templates/captacion_initial_campaign.html').exists()


def test_explicit_stop_blocks_phone_across_capture_assignments(scope):
    f=scope;mp=f.monkeypatch
    mp.setattr(wa,'_provider_message_id',lambda *_:'sent')
    post=MagicMock(return_value=SimpleNamespace(status_code=200,json=lambda:{'success':True}))
    wa.send(f.db,f.owner,f.prop,'Hola',f.request,post=post,pre_provider_check=lambda *a:True)
    from chatbot import executive_pilot_webhook as parser
    p={'timestamp':datetime.now(timezone.utc).isoformat(),'timestamp_source':'provider',
       'provider_message_id':'stop','from_me':False,'content':'No me vuelvan a escribir'}
    mp.setattr(parser,'_parse_message',lambda *_:p)
    assert wa.capture_signed(f.db,f.session,f.phone,{})=='captacion_stored'
    assert f.db[wa.SUPPRESSIONS].count_documents({'blocked':True})==1
    assert f.collection.find_one({'_id':f.prop})['contact_restrictions']['marketing_opt_out'] is True
    assert wa.contact_opted_out(f.db,f.phone,{})
    assert not wa.contact_opted_out(f.db,'+56987654321',{})
    other=ObjectId()
    other_doc={'_id':other,'gestion':{'ejecutivo_id':str(ObjectId()),'assignment_cycle_id':'other'},'details':{'whatsapp_phone':f.phone}}
    assert campaign.candidate(f.db,other_doc,other_doc['gestion']['ejecutivo_id'],f.now)==(None,['no_contactar'])
    no_send=MagicMock()
    mp.setattr(wa,'_property',lambda *a,**k:(other_doc,f.phone))
    with pytest.raises(wa.Blocked,match='contacto_no_autoriza'):
        wa.send(f.db,other_doc['gestion']['ejecutivo_id'],other,'Hola','request-other',post=no_send)
    no_send.assert_not_called()


def test_legacy_optout_on_another_session_still_blocks(scope):
    f=scope
    f.db[wa.THREADS].insert_one({'_id':'legacy','phone':f.phone,'session_id':'999','opt_out':True})
    assert wa.contact_opted_out(f.db,f.phone)


def test_qa_suppression_namespace_is_isolated(scope):
    f=scope
    isolated=wa._QACaptureDB(f.db)
    isolated[wa.SUPPRESSIONS].insert_one({'_id':'fixture','blocked':True})
    assert f.db[wa.SUPPRESSIONS].count_documents({})==0
    assert f.db[wa.QA_SUPPRESSIONS].count_documents({})==1

def test_primary_intent_from_canonical_scope_and_durable_projection(scope):
    f=scope
    fields=dict(thread_id=f.key,property_id=f.prop,executive_id=f.owner,
                assignment_cycle_id=f.cycle,source="signed_webhook",from_me=False)
    f.db[wa.MESSAGES].insert_many([
        dict(fields,_id="sold",content="Ya se vendió",timestamp=f.now-timedelta(seconds=2),reply_classification="UNAVAILABLE",reply_detail="SOLD"),
        dict(fields,_id="courtesy",content="Gracias por preguntar",timestamp=f.now,reply_classification="REVIEW",reply_detail="REVIEW"),
        dict(fields,_id="old-cycle",content="Me interesa",timestamp=f.now+timedelta(seconds=1),assignment_cycle_id="otro"),
        dict(fields,_id="different-property",content="Me interesa",timestamp=f.now+timedelta(seconds=2),property_id=ObjectId()),
    ])
    row=f.db[wa.THREADS].find_one({"_id":f.key})
    wa._refresh_reply_summary(f.db,row,f.doc)
    saved=f.db[wa.THREADS].find_one({"_id":f.key})["reply_summary_v2"]
    assert saved["primary_detail"]=="SOLD" and saved["last_turn_intent"]=="NO_SIGNAL"
    assert saved["message_count"]==2 and saved["primary_message_id"]=="sold"
    for before in (None,"courtesy"):
        data=wa.history(f.db,f.owner,f.prop,before=before)
        assert data["conversation_classification"]["primary_detail"]=="SOLD"
        assert data["conversation_classification"]["last_message_id"]=="courtesy"
    current=wa.history(f.db,f.owner,f.prop)["messages"]
    assert [x["reply_detail"] for x in current]==["SOLD","ACKNOWLEDGEMENT"]
    assert f.db[wa.MESSAGES].find_one({"_id":"courtesy"})["reply_detail"]=="REVIEW"
    assert f.db[management.LEDGER_COLLECTION].count_documents({})==0
    assert f.db[wa.DISPATCHES].count_documents({})==0


def test_context_is_scoped_and_visible_without_mutating_receipt(scope):
    f=scope
    fields=dict(thread_id=f.key,property_id=f.prop,executive_id=f.owner,
                assignment_cycle_id=f.cycle,source="signed_webhook")
    f.db[wa.MESSAGES].insert_many([
        dict(fields,_id="out",from_me=True,content="¿Te gustaría conocer cómo trabajamos?",timestamp=f.now-timedelta(seconds=5)),
        dict(fields,_id="wrong-cycle",from_me=True,content="¿Te envío una propuesta para vender tu casa?",timestamp=f.now-timedelta(seconds=3),assignment_cycle_id="old"),
        dict(fields,_id="wrong-property",from_me=True,content="¿Te envío una propuesta para vender tu casa?",timestamp=f.now-timedelta(seconds=2),property_id=ObjectId()),
        dict(fields,_id="in",from_me=False,content="Sí",timestamp=f.now,reply_classification="REVIEW"),
    ])
    result=wa.history(f.db,f.owner,f.prop)
    summary=result["conversation_classification"]
    assert summary["primary_intent"]=="INITIAL_INTEREST" and not summary["opportunity_qualified"]
    reply=next(m for m in result["messages"] if not m["from_me"])
    assert reply["reply_classification"]=="INITIAL_INTEREST" and reply["reply_label"]=="Interés inicial"
    assert f.db[wa.MESSAGES].find_one({"_id":"in"})["reply_classification"]=="REVIEW"
    assert f.db[wa.DISPATCHES].count_documents({})==0
    assert f.db[management.LEDGER_COLLECTION].count_documents({})==0


def test_late_outbound_context_reprojects_existing_reply(scope):
    f=scope
    fields=dict(thread_id=f.key,property_id=f.prop,executive_id=f.owner,
                assignment_cycle_id=f.cycle,source="signed_webhook")
    f.db[wa.MESSAGES].insert_one(dict(fields,_id="in-late",from_me=False,
        content="Sí",timestamp=f.now,reply_classification="REVIEW"))
    row=f.db[wa.THREADS].find_one({"_id":f.key})
    wa._refresh_reply_summary(f.db,row,f.doc)
    before=f.db[wa.THREADS].find_one({"_id":f.key})["reply_summary_v2"]
    assert before["primary_intent"]=="REVIEW" and before["outbound_message_count"]==0
    f.db[wa.MESSAGES].insert_one(dict(fields,_id="out-late",from_me=True,
        content="¿Te gustaría conocer cómo trabajamos?",timestamp=f.now-timedelta(seconds=5)))
    wa._refresh_reply_summary(f.db,row,f.doc)
    after=f.db[wa.THREADS].find_one({"_id":f.key})["reply_summary_v2"]
    assert after["primary_intent"]=="INITIAL_INTEREST" and after["outbound_message_count"]==1
    assert f.db[wa.MESSAGES].find_one({"_id":"in-late"})["reply_classification"]=="REVIEW"
    assert f.db[wa.DISPATCHES].count_documents({})==0
