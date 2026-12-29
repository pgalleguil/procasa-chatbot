from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
import copy

from bson import ObjectId
import mongomock
import pytest

from chatbot import captacion_initial_campaign as campaign
from config import Config

NOW = datetime(2026, 12, 29, 15, tzinfo=timezone.utc)


@pytest.fixture
def db():
    return mongomock.MongoClient().test


def member(db, name, *, enabled=True, active=True, explicit=True):
    uid = ObjectId()
    db.usuarios.insert_one({"_id": uid, "nombre": name, "rol": "agente", "is_active": active})
    if explicit:
        db.captacion_team_memberships.insert_one({
            "user_id": str(uid), "enabled": enabled,
            "start_date": "2026-01-01", "end_date": None})
    return str(uid)


def listing(db, uid, n, *, consent=True, **overrides):
    phone = f"+5690200{n:04d}"
    doc = {"_id": ObjectId(), "listing_id": f"fixture-{n}",
           "origen": "yapo", "operacion": "venta", "title": "Casa de prueba",
           "comuna": "Providencia", "pipeline_complete": True,
           "classification": {"state": "DUEÑO_PROBABLE", "final_state": "DUEÑO_PROBABLE",
                              "assignment_ready": True, "owner_probability": .8,
                              "source": "structural_rules"},
           "availability_status": "ACTIVO", "availability_checked_at": NOW,
           "gestion": {"estado": "NUEVO", "ejecutivo_id": uid, "assignment_cycle_id": "cycle"},
           "details": {"whatsapp_phone": phone}, "telefono_normalizado": phone.lstrip("+"),
           "captacion_sort_date": NOW - timedelta(minutes=n)}
    doc.update(overrides)
    Config.get_captacion_collection(db).insert_one(doc)
    if consent:
        db[campaign.PERMISSIONS].insert_one({"_id": campaign._hash_phone(phone), "phone": phone,
            "property_id": str(doc["_id"]), "scope": campaign.SCOPE, "status": "ACTIVE",
            "channel": "WHATSAPP", "granted_at": NOW - timedelta(days=1),
            "reviewed_by": "fixture-reviewer", "evidence_reference": "fixture-opt-in"})
    return doc, phone


def test_preview_five_per_active_member_and_never_writes(db):
    a, b = member(db, "A"), member(db, "B")
    inactive = member(db, "Inactivo", active=False)
    implicit = member(db, "No miembro", explicit=False)
    for owner, start in ((a, 0), (b, 10), (inactive, 20), (implicit, 30)):
        for i in range(start, start+7):
            listing(db, owner, i)
    names_before = sorted(db.list_collection_names())
    counts_before = {n: db[n].count_documents({}) for n in names_before}
    result = campaign.preview(db, NOW)
    assert result["mode"] == "preview_only" and result["sending_enabled"] is False
    assert result["ready_total"] == 10
    assert [(x["executive"], len(x["ready"])) for x in result["data"]] == [("A", 5), ("B", 5)]
    assert sorted(db.list_collection_names()) == names_before
    assert counts_before == {n: db[n].count_documents({}) for n in names_before}
    assert "phone" not in result["data"][0]["ready"][0]
    assert "****" in result["data"][0]["ready"][0]["phone_masked"]


@pytest.mark.parametrize("source", ["events","attempts","messages","threads","cycle","notes","date","lead","duplicate","reserve"])
def test_historical_or_duplicate_contact_is_excluded(db, source):
    uid = member(db, "A")
    doc, phone = listing(db, uid, 1)
    other = str(ObjectId())
    coll = Config.get_captacion_collection(db)
    if source == "events":
        db.captacion_management_events.insert_one({"property_id":str(doc["_id"]),"actor_user_id":other})
    elif source == "attempts":
        db.captacion_action_attempts.insert_one({"property_id":str(doc["_id"]),"actor_user_id":other})
    elif source == "messages":
        db.captacion_whatsapp_messages.insert_one({"property_id":doc["_id"],"executive_id":other})
    elif source == "threads":
        db.captacion_whatsapp_threads.insert_one({"property_id":ObjectId(),"phone":phone,"active":False})
    elif source == "cycle":
        db.captacion_assignment_cycles.insert_one({"property_id":str(doc["_id"]),"first_valid_action_at":NOW})
    elif source == "notes":
        coll.update_one({"_id":doc["_id"]},{"$set":{"gestion.notas":["gestión anterior"]}})
    elif source == "date":
        coll.update_one({"_id":doc["_id"]},{"$set":{"captacion_management_date":NOW}})
    elif source == "lead":
        db.leads.insert_one({"phone":phone.lstrip("+")})
    elif source == "duplicate":
        duplicate = copy.deepcopy(doc)
        duplicate["_id"] = ObjectId()
        duplicate["gestion"]["estado"] = "En gestión"
        coll.insert_one(duplicate)
    else:
        db[campaign.RESERVATIONS].insert_one({"_id":campaign._hash_phone(phone),"executive_id":other})
    result=campaign.preview(db,NOW)
    assert result["ready_total"] == 0
    assert result["data"][0]["preliminary"] == []


def test_no_consent_uncertain_stale_and_opt_out_are_not_eligible(db):
    uid = member(db, "A")
    listing(db, uid, 1, consent=False)
    listing(db, uid, 2, classification={"state":"INCIERTO"})
    listing(db, uid, 3, availability_checked_at=NOW-timedelta(days=8))
    listing(db, uid, 4, contact_restrictions={"marketing_opt_out": True})
    result=campaign.preview(db,NOW)
    assert result["ready_total"] == 0
    counts=result["data"][0]["blocked_reasons"]
    for code in ["autorizacion_whatsapp_pendiente","clasificacion_no_confirmada","vigencia_no_verificada","no_contactar"]:
        assert counts[code] >= 1


def test_revoked_or_mismatched_permissions_do_not_grant_contact(db):
    uid = member(db, "A")
    _, p1 = listing(db, uid, 1)
    _, p2 = listing(db, uid, 2)
    db[campaign.PERMISSIONS].update_one({"_id":campaign._hash_phone(p1)},{"$set":{"revoked_at":NOW}})
    db[campaign.PERMISSIONS].update_one({"_id":campaign._hash_phone(p2)},{"$set":{"property_id":str(ObjectId())}})
    assert campaign.preview(db,NOW)["ready_total"] == 0


def test_daily_quota_and_phone_unique_across_workers(db):
    uid = member(db,"A")
    def reserve(i, owner=uid, now=NOW):
        return campaign.reserve_slot(db,phone=f"+5690200{i:04d}",executive_id=owner,
            property_id=ObjectId(),assignment_cycle_id="cycle",now=now,
            approved_batch_id="synthetic-approval",text_sha256="a"*64)
    with ThreadPoolExecutor(max_workers=12) as pool:
        results=list(pool.map(reserve,range(16)))
    assert sum(r is not None for r in results)==5
    assert sorted(r["slot"] for r in results if r)==[1,2,3,4,5]
    first=next(i for i,r in enumerate(results) if r)
    assert reserve(first,owner="different") is None
    assert reserve(first,now=NOW+timedelta(days=1)) is None
    assert reserve(99,now=NOW+timedelta(days=1)) is not None


def test_preview_honors_used_slots_even_for_unknown_delivery(db):
    uid=member(db,"A")
    for i in range(7):
        listing(db,uid,i)
    for i in range(3):
        db[campaign.RESERVATIONS].insert_one({"_id":f"synthetic-{i}",
          "executive_id":uid,"local_date":NOW.astimezone(campaign.CHILE).date().isoformat(),
          "slot":i+1,"state":"DELIVERY_UNKNOWN"})
    result=campaign.preview(db,NOW)["data"][0]
    assert result["used"]==3 and result["remaining"]==2 and len(result["ready"])==2


def _approved_fixture(db, monkeypatch, *, consent=True):
    from hashlib import sha256
    uid = member(db, "A")
    doc, phone = listing(db, uid, 1, consent=consent)
    reviewer = ObjectId()
    db.usuarios.insert_one({"_id":reviewer,"rol":"supervisor","is_active":True})
    text = "Mensaje de prueba exclusivamente sintético"
    item = {"property_id":str(doc["_id"]),"executive_id":uid,
            "phone_hash":campaign._hash_phone(phone),"assignment_cycle_id":"cycle",
            "text":text,"text_sha256":sha256(text.encode()).hexdigest()}
    db[campaign.APPROVALS].insert_one({"_id":"batch-fixture","state":"APPROVED",
        "approved_at":NOW-timedelta(minutes=10),"expires_at":NOW+timedelta(minutes=10),
        "local_date":NOW.astimezone(campaign.CHILE).date().isoformat(),
        "approved_by":str(reviewer),"items":[item]})
    monkeypatch.setattr(campaign.wa, "_property", lambda *a, **k:(doc,phone))
    monkeypatch.setattr(campaign.wa, "send_enabled",lambda:True)
    monkeypatch.setenv("PROCASA_CAPTACION_INITIAL_SEND_ENABLED","1")
    return uid, doc, phone


def test_dispatch_disabled_by_default(db, monkeypatch):
    from unittest.mock import Mock
    monkeypatch.delenv("PROCASA_CAPTACION_INITIAL_SEND_ENABLED",raising=False)
    mock=Mock()
    with pytest.raises(campaign.wa.Blocked,match="campana_no_habilitada"):
        campaign.dispatch_approved(db,batch_id="x",owner_id="y",property_id="z",sender=mock)
    mock.assert_not_called()


@pytest.mark.parametrize("batch_confirmed", [False, True])
def test_dispatch_approved_exact_batch_reuses_crm_sender_once(db, monkeypatch, batch_confirmed):
    uid, doc, phone = _approved_fixture(db, monkeypatch, consent=not batch_confirmed)
    if batch_confirmed:
        db[campaign.APPROVALS].update_one({"_id":"batch-fixture"},
            {"$set":{"items.0.permissions_confirmed":True}})
    calls=[]
    def sender(db_, owner, prop, text, request, *, pre_provider_check):
        assert owner==uid and str(prop)==str(doc["_id"])
        assert text=="Mensaje de prueba exclusivamente sintético"
        # Emulate the existing authorized thread/link and dispatch reservation.
        key="fixture-thread"; did="fixture-dispatch"
        db_.captacion_whatsapp_threads.insert_one({"_id":key,"phone":phone,"property_id":doc["_id"]})
        db_.captacion_whatsapp_dispatches.insert_one({"_id":did,"thread_id":key})
        assert pre_provider_check(doc,phone,key,did)
        calls.append(request)
        return {"status":"accepted","management_registered":True}
    kwargs=dict(batch_id="batch-fixture",owner_id=uid,property_id=str(doc["_id"]),
                clock=lambda:NOW,sender=sender)
    assert campaign.dispatch_approved(db,**kwargs)["status"]=="accepted"
    with pytest.raises(campaign.wa.Blocked,match="ficha_no_elegible"):
        campaign.dispatch_approved(db,**kwargs)
    assert len(calls)==1
    assert db[campaign.RESERVATIONS].find_one()["state"]=="ACCEPTED"


def test_first_contact_pending_validation_reaches_final_sender_fence(db, monkeypatch):
    uid,doc,phone=_approved_fixture(db,monkeypatch,consent=False)
    db[campaign.APPROVALS].update_one({"_id":"batch-fixture"},
        {"$set":{"items.0.permissions_confirmed":True,"items.0.allow_pending_validation":True}})
    coll=campaign.Config.get_captacion_collection(db)
    coll.update_one({"_id":doc["_id"]},{"$set":{
        "classification.assignment_ready":False,"classification.exclude_from_assignment":True,
        "availability_checked_at":NOW-timedelta(days=8)}})
    monkeypatch.setattr(campaign,"can_assign_property",lambda *_:{
        "assignment_ready":False,"assignment_block_reasons":["owner_probability_missing","explicitly_excluded"]})
    def sender(db_,owner,prop,text,request,*,pre_provider_check):
        fresh=coll.find_one({"_id":doc["_id"]})
        assert pre_provider_check(fresh,phone,"fixture-thread","fixture-dispatch")
        fresh["availability_status"]="DESACTIVADO"
        assert not pre_provider_check(fresh,phone,"fixture-thread","fixture-dispatch")
        return {"status":"blocked"}
    result=campaign.dispatch_approved(db,batch_id="batch-fixture",owner_id=uid,
        property_id=str(doc["_id"]),clock=lambda:NOW,sender=sender)
    assert result["status"]=="blocked"
    assert db[campaign.RESERVATIONS].find_one()["state"]=="BLOCKED"


def test_dispatch_requires_owner_opt_in_and_exact_text(db, monkeypatch):
    from unittest.mock import Mock
    uid, doc, phone=_approved_fixture(db,monkeypatch,consent=False)
    mock=Mock()
    kwargs=dict(batch_id="batch-fixture",owner_id=uid,property_id=str(doc["_id"]),clock=lambda:NOW,sender=mock)
    with pytest.raises(campaign.wa.Blocked,match="ficha_no_elegible"):
        campaign.dispatch_approved(db,**kwargs)
    assert db[campaign.RESERVATIONS].count_documents({})==0
    db[campaign.APPROVALS].update_one({"_id":"batch-fixture"},{"$set":{"items.0.text":"texto cambiado"}})
    with pytest.raises(campaign.wa.Blocked,match="mensaje_no_aprobado"):
        campaign.dispatch_approved(db,**kwargs)
    mock.assert_not_called()


@pytest.mark.parametrize("batch_confirmed", [False, True])
@pytest.mark.parametrize("change", ["revocation","prior_message","approval_changed","assignment"])
def test_race_is_blocked_in_existing_sender_fence(db, monkeypatch, change, batch_confirmed):
    uid, doc, phone=_approved_fixture(db,monkeypatch)
    if batch_confirmed:
        db[campaign.APPROVALS].update_one({"_id":"batch-fixture"},
            {"$set":{"items.0.permissions_confirmed":True}})
    def sender(db_, owner, prop, text, request, *, pre_provider_check):
        fresh=copy.deepcopy(doc)
        if change=="revocation":
            db_[campaign.PERMISSIONS].update_one({"_id":campaign._hash_phone(phone)},{"$set":{"revoked_at":NOW}})
        elif change=="prior_message":
            db_.captacion_whatsapp_messages.insert_one({"property_id":doc["_id"]})
        elif change=="approval_changed":
            db_[campaign.APPROVALS].update_one({"_id":"batch-fixture"},{"$set":{"revoked_at":NOW}})
        elif change=="assignment":
            fresh["gestion"]["assignment_cycle_id"]="new-cycle"
        assert not pre_provider_check(fresh,phone,"fixture-thread","fixture-dispatch")
        return {"status":"blocked"}
    assert campaign.dispatch_approved(db,batch_id="batch-fixture",owner_id=uid,
       property_id=str(doc["_id"]),clock=lambda:NOW,sender=sender)["status"]=="blocked"
    assert db[campaign.RESERVATIONS].find_one()["state"]=="BLOCKED"


def test_uncertain_outcome_never_reuses_slot_or_phone(db, monkeypatch):
    uid, doc, phone=_approved_fixture(db,monkeypatch)
    def sender(*args,**kwargs):
        raise TimeoutError("fixture")
    kwargs=dict(batch_id="batch-fixture",owner_id=uid,property_id=str(doc["_id"]),
                clock=lambda:NOW,sender=sender)
    assert campaign.dispatch_approved(db,**kwargs)["status"]=="delivery_unknown"
    assert db[campaign.RESERVATIONS].find_one()["state"]=="DELIVERY_UNKNOWN"
    with pytest.raises(campaign.wa.Blocked,match="ficha_no_elegible"):
        campaign.dispatch_approved(db,**kwargs)


def test_actual_crm_send_fence_blocks_before_provider(db, monkeypatch):
    from unittest.mock import MagicMock
    from chatbot import crm_executive_outbound as outgoing
    from chatbot import crm_executive_outbound_api as outbound_api
    uid=member(db,"A")
    doc, phone=listing(db,uid,1)
    user={"telefono":"+56902341234"}
    session={"session_id":"synthetic-session","user_id":uid,"token":"fixture-token"}
    monkeypatch.setenv("PROCASA_CAPTACION_WA_ENABLED","1")
    monkeypatch.setenv("PROCASA_CAPTACION_WA_SEND_ENABLED","1")
    monkeypatch.setattr(campaign.wa,"_session_for_user",lambda *_:(user,session))
    monkeypatch.setattr(campaign.wa,"_property",lambda *_:(doc,phone))
    monkeypatch.setattr(campaign.wa,"_conflict",lambda *_:False)
    monkeypatch.setattr(outgoing,"_enabled_session_ids",lambda:{session["session_id"]})
    monkeypatch.setattr(outgoing,"verify_provider_sender_identity",lambda *a,**k:None)
    monkeypatch.setattr(outbound_api,"_session_status",lambda *_:"connected")
    post=MagicMock()
    guard=MagicMock(return_value=False)
    result=campaign.wa.send(db,uid,str(doc["_id"]),"fixture","request-1",post=post,pre_provider_check=guard)
    assert result=={"status":"blocked"}
    assert guard.call_count==1
    post.assert_not_called()
    row=db.captacion_whatsapp_dispatches.find_one()
    assert row["state"]=="blocked"
    assert "send_lock" not in db.captacion_whatsapp_threads.find_one()


def test_preview_api_auth(monkeypatch,db):
    import asyncio
    import sys
    from types import SimpleNamespace
    from fastapi import HTTPException
    from chatbot import captacion_whatsapp_api as api
    actor={"rol":"agente"}
    async def get_user(_):return actor
    monkeypatch.setitem(sys.modules,"webhook",SimpleNamespace(get_current_user_doc=get_user))
    monkeypatch.setattr(api,"get_db",lambda:db)
    with pytest.raises(HTTPException) as err:
        asyncio.run(api.captacion_initial_campaign_preview(None))
    assert err.value.status_code==403
    actor["rol"]="supervisor"
    response=asyncio.run(api.captacion_initial_campaign_preview(None))
    assert response.status_code==200
    assert response.headers["cache-control"]=="no-store"


def permission_payload(doc,phone,uid,**overrides):
    payload={"property_id":str(doc["_id"]),"executive_id":uid,"assignment_cycle_id":"cycle",
        "phone_hash":campaign._hash_phone(phone),"source":"FORMULARIO","evidence_reference":"Formulario de consentimiento ficticio 001",
        "consent_date":"2026-12-29","confirm":True}
    payload.update(overrides);return payload


def test_record_permission_requires_individual_evidence_and_explicit_confirm(db):
    uid=member(db,"A");doc,phone=listing(db,uid,1,consent=False)
    actor=ObjectId();db.usuarios.insert_one({"_id":actor,"is_active":True,"rol":"supervisor"})
    invalid=[{"confirm":False},{"evidence_reference":""},{"evidence_reference":"autorizado por administrador"},
             {"source":"YAPO_PUBLICADO"},{"consent_date":"2026-12-30"},{"phone_hash":"x"*64},{"assignment_cycle_id":"other"}]
    for override in invalid:
        with pytest.raises(campaign.wa.Blocked):
            campaign.record_permission(db,permission_payload(doc,phone,uid,**override),str(actor),now=NOW)
    assert db[campaign.PERMISSIONS].count_documents({})==0
    result=campaign.record_permission(db,permission_payload(doc,phone,uid),str(actor),now=NOW)
    assert result["status"]=="registered"
    grant=db[campaign.PERMISSIONS].find_one()
    assert grant["granted_at_basis"]=="verified_at" and grant["reviewed_by"]==str(actor)
    assert grant["property_id"]==str(doc["_id"]) and grant["assignment_cycle_id"]=="cycle"
    assert campaign._permission(db,doc,phone,NOW)
    assert not campaign._permission(db,doc,phone,NOW+timedelta(days=1))
    assert campaign.record_permission(db,permission_payload(doc,phone,uid),str(actor),now=NOW)["status"]=="already_registered"
    assert db[campaign.PERMISSIONS].count_documents({})==1
    assert db[campaign.RESERVATIONS].count_documents({})==0
    assert db[campaign.APPROVALS].count_documents({})==0
    assert db[campaign.wa.MESSAGES].count_documents({})==0


def test_record_permission_never_overrides_global_stop_or_revocation(db):
    uid=member(db,"A");doc,phone=listing(db,uid,1,consent=False)
    actor=ObjectId();db.usuarios.insert_one({"_id":actor,"is_active":True,"rol":"supervisor"})
    db[campaign.wa.SUPPRESSIONS].insert_one({"_id":campaign.wa._hash("captacion-marketing-opt-out",phone),"blocked":True})
    with pytest.raises(campaign.wa.Blocked,match="ficha_no_elegible"):
        campaign.record_permission(db,permission_payload(doc,phone,uid),str(actor),now=NOW)
    assert db[campaign.PERMISSIONS].count_documents({})==0
    db[campaign.wa.SUPPRESSIONS].delete_many({})
    campaign.record_permission(db,permission_payload(doc,phone,uid),str(actor),now=NOW)
    db[campaign.PERMISSIONS].update_one({"_id":campaign._hash_phone(phone)},{"$set":{"status":"REVOKED","revoked_at":NOW}})
    with pytest.raises(campaign.wa.Blocked,match="permiso_previo_conflictivo_o_revocado"):
        campaign.record_permission(db,permission_payload(doc,phone,uid),str(actor),now=NOW)
    assert not campaign._permission(db,doc,phone,NOW)


def test_record_permission_requires_supervisor_and_exact_current_assignment(db):
    uid=member(db,"A");doc,phone=listing(db,uid,1,consent=False)
    with pytest.raises(campaign.wa.Blocked,match="supervisor_requerido"):
        campaign.record_permission(db,permission_payload(doc,phone,uid),uid,now=NOW)
    actor=ObjectId();db.usuarios.insert_one({"_id":actor,"rol":"supervisor","is_active":True})
    Config.get_captacion_collection(db).update_one({"_id":doc["_id"]},{"$set":{"gestion.assignment_cycle_id":"different"}})
    with pytest.raises(campaign.wa.Blocked,match="ficha_no_elegible"):
        campaign.record_permission(db,permission_payload(doc,phone,uid),str(actor),now=NOW)
    assert db[campaign.PERMISSIONS].count_documents({})==0


def test_local_permission_endpoint_uses_independent_scope_and_no_send_gate(db,monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from chatbot import captacion_whatsapp_api as api
    uid=member(db,"A");doc,phone=listing(db,uid,1,consent=False)
    actor=ObjectId();db.usuarios.insert_one({"_id":actor,"rol":"supervisor","is_active":True})
    monkeypatch.setenv("PROCASA_CAPTACION_LOCAL_APPROVAL_TOKEN","a"*64)
    monkeypatch.setenv("PROCASA_CAPTACION_ADMIN_TEST_LOCAL_TOKEN","b"*64)
    monkeypatch.setenv("PROCASA_CAPTACION_LOCAL_APPROVAL_USER_ID",str(actor))
    monkeypatch.delenv("PROCASA_CAPTACION_INITIAL_SEND_ENABLED",raising=False)
    monkeypatch.setattr(api,"get_db",lambda:db)
    original=campaign.record_permission
    monkeypatch.setattr(campaign,"record_permission",lambda d,p,a:original(d,p,a,now=NOW))
    app=FastAPI();app.include_router(api.router);client=TestClient(app)
    path="/api/captacion/campana-inicial/permission-local"
    data=permission_payload(doc,phone,uid)
    assert client.post(path,json=data).status_code==403
    assert client.post(path,json=data,headers={"Authorization":"Bearer "+"b"*64}).status_code==403
    headers={"Authorization":"Bearer "+"a"*64}
    assert client.post(path,json={**data,"confirm":False},headers=headers).status_code==409
    assert client.post(path,json=data,headers=headers).status_code==200
    assert db[campaign.PERMISSIONS].count_documents({})==1
    assert db[campaign.APPROVALS].count_documents({})==0
    assert db[campaign.RESERVATIONS].count_documents({})==0
