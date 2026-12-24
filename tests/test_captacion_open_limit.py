import mongomock
from concurrent.futures import ThreadPoolExecutor
from captacion_open_limit import opened


def fixture():
    db = mongomock.MongoClient().crm
    for i in range(10):
        db.ads.insert_one({"_id":str(i), "gestion":{"ejecutivo_id":"a","estado":"NUEVO","assignment_cycle_id":"cycle"}})
    return db


def test_parallel_reopen_and_valid_action():
    db = fixture()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda i: opened(db,db.ads,"a",str(i)),range(10)))
    assert sum(not row["blocked"] for row in results)==3
    state = opened(db,db.ads,"a")
    assert state["count"]==3
    pid=state["items"][0]["id"]
    assert not opened(db,db.ads,"a",pid)["blocked"]
    db.ads.update_one({"_id":pid},{"$set":{"gestion.notas":["nota"],"gestion.estado":"En gestión","telefono":"123"}})
    assert opened(db,db.ads,"a")["count"]==3
    db.captacion_management_events.insert_one(dict(property_id=pid,actor_user_id="a",assignment_cycle_id="cycle",
        event_type="management_confirmed",event_id="captacion_wa:evt",source_event_id="captacion_wa:evt",
        credited=True,channel="whatsapp",result="message_sent"))
    assert opened(db,db.ads,"a")["count"]==2


def test_cycle_owner_terminal_and_unconfirmed():
    db=fixture()
    for i in range(3):
        opened(db,db.ads,"a",str(i))
    db.captacion_management_events.insert_one(dict(property_id="0",actor_user_id="a",assignment_cycle_id="old",
        event_type="management_confirmed",credited=True))
    assert opened(db,db.ads,"a","3")["blocked"]
    db.ads.update_one({"_id":"0"},{"$set":{"gestion.estado":"Corredor"}})
    assert not opened(db,db.ads,"a","3")["blocked"]
    db.ads.update_one({"_id":"1"},{"$set":{"gestion.ejecutivo_id":"b"}})
    assert opened(db,db.ads,"a")["count"]==2
    assert opened(db,db.ads,"b","1")["count"]==1
    db.ads.update_one({"_id":"2"},{"$set":{"gestion.assignment_cycle_id":"new"}})
    assert opened(db,db.ads,"a")["count"]==1


def test_entered_name_and_phone_registry(monkeypatch):
    from captacion_contact_identity import _seller_from_document, normalize_seller_name
    from broker_registry import learn_broker_identity_from_management, resolve_broker_identity
    db=fixture()
    doc={"_id":"1","origen":"yapo","phone_normalized":"56912345678","details":{"publicador":"Ejemplo Inmobiliaria"}}
    assert _seller_from_document(doc) == normalize_seller_name("Ejemplo Inmobiliaria")
    learn_broker_identity_from_management(db,property_doc=doc,event={"event_id":"test","actor_user_id":"a"})
    result=resolve_broker_identity(db,{"phone_normalized":"56912345678"},include_alias=False)
    assert result["matched"] and result["identity"]["active"]
    assert result["identity"]["canonical_name"] == "Ejemplo Inmobiliaria"



def test_contact_form_exact_match_releases_slot(monkeypatch):
    import api_captacion as api
    import captacion_management as mg
    from broker_registry import learn_broker_identity_from_management
    db = fixture()
    monkeypatch.setattr(api, "get_db", lambda: db)
    for module in (api, mg.Config):
        monkeypatch.setattr(module, "get_captacion_collection", lambda d: d.ads)
    for module in (api, mg):
        monkeypatch.setattr(module, "phone_learning_enabled", lambda: True)
    for name in ("log_event", "_invalidate_detail_cache", "_invalidate_captacion_list_cache"):
        monkeypatch.setattr(api, name, lambda *a, **kw: None)
    doc = {"_id": "1", "origen": "yapo", "phone_normalized": "56912345678",
           "details": {"publicador": "Ejemplo Inmobiliaria"}}
    learn_broker_identity_from_management(db, property_doc=doc, event={"event_id":"test","actor_user_id":"a"})
    assert opened(db, db.ads, "a", "2")["count"] == 1
    result = api.update_contact_info("2", telefono="+56 9 1234 5678", user_id="a", return_details=True)
    assert result["known_broker_auto_match"] and result["message"]
    assert db.ads.find_one({"_id": "2"})["gestion"]["estado"] == "Corredor"
    assert opened(db, db.ads, "a")["count"] == 0


def test_manual_progress_is_pending_until_verified_send():
    db = fixture()
    db.ads.update_one({"_id":"1"}, {"$set":{"gestion.estado":"En gestión",
                                             "gestion.first_valid_action_at":"yesterday"}})
    base = dict(property_id="1", actor_user_id="a", assignment_cycle_id="cycle", credited=True)
    db.captacion_management_events.insert_one(dict(base, event_type="manual_decision_confirmed", result="in_progress"))
    assert opened(db, db.ads, "a", "1")["count"] == 1
    db.captacion_management_events.insert_one(dict(base, event_type="management_confirmed", channel="wa", result="failed"))
    assert opened(db, db.ads, "a", "1")["count"] == 1
    # Simulate the pre-existing manual confirmation route and a legacy event.
    db.captacion_management_events.insert_one(dict(base, event_type="management_confirmed",
        channel="wa", result="message_sent", event_id="manual", source_event_id="manual"))
    assert opened(db, db.ads, "a")["count"] == 1
    db.captacion_management_events.insert_one(dict(base, event_type="management_confirmed",
        channel="wa", result="message_sent", event_id="captacion_wa:accepted",
        source_event_id="captacion_wa:accepted", commercially_valid=True, credited=False))
    assert opened(db, db.ads, "a")["count"] == 0
