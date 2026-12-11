"""Multi-turn dry simulation of the real policy/message builders.

The evidence below is manually annotated ground truth, NOT proof of NLP
accuracy. No live providers, customer records, PDF creation or signature.
"""
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field

import pytest
from chatbot import visit_automation_policy as p
from chatbot import visit_automation_messages as m

NOW = datetime(2026, 12, 2, 15, tzinfo=timezone.utc)
KEY = p.availability_key("5544", "Arriendo", "synthetic-owner")
VALUES = {"nombre": "Carolina Prueba", "rut": "12.345.678-5",
          "email": "carolina@example.test", "phone": "+56900000000"}
PREF = dict(search_id="search", verified=True, evidence_id="customer-2",
            kind="recurring", days=["sábado"], time_ranges=["mañana"])


def verified_available(at=NOW):
    return dict(_id=KEY, status="available", verified=True,
                evidence_provider_id="owner-reply", confirmed_at=at)


@dataclass
class Simulation:
    case: dict = field(default_factory=lambda: dict(
        property_code="5544", operation="Arriendo", owner_key=KEY,
        assignment_cycle_id="cycle", search_id="search", intent_active=True,
        contact_allowed=True))
    values: dict = field(default_factory=lambda: {"nombre": VALUES["nombre"], "phone": VALUES["phone"]})
    preference: dict | None = None
    availability: dict | None = None
    now: datetime = NOW
    transcript: list = field(default_factory=list)
    issued: int = 0

    def customer(self, text, *, values=None, preference=None, **flags):
        self.transcript.append(("cliente", text))
        if values:
            self.values.update(values)
            answered = {k for k, v in values.items() if p.valid_client_field(k, v)}
            self.case["outstanding_fields"] = [k for k in self.case.get("outstanding_fields", [])
                                               if k not in answered]
        if preference:
            self.preference = preference
            self.case["schedule_question_pending"] = False
        self.case.update(flags)

    def owner(self, text, *, verified_result=None):
        self.transcript.append(("propietario", text))
        if verified_result == "available":
            self.availability = verified_available(self.now)
        elif verified_result:
            self.availability = dict(_id=KEY, status=verified_result)

    def turn(self):
        actions = p.next_actions(self.case, self.availability, verified_values=self.values,
                                 preference=self.preference, now=self.now)
        if "REQUEST_OWNER_AVAILABILITY" in actions:
            self.transcript.append(("sistema_propietario", m.owner_availability_message(
                property_code="5544", operation="Arriendo")))
            self.availability = dict(_id=KEY, status="sent", deadline_at=p.owner_deadline(self.now))
        requested = next((a["REQUEST_CLIENT_FIELDS"] for a in actions if isinstance(a, dict)), [])
        ask_schedule = "REQUEST_CLIENT_DAYS_AND_TIMES" in actions
        if requested or ask_schedule:
            msg = m.client_request_message(verified_values=self.values,
                outstanding_fields=self.case.get("outstanding_fields", []),
                schedule_known=p.preference_known(self.preference,search_id="search",now=self.now),
                schedule_pending=self.case.get("schedule_question_pending", False),
                confirmed_available=True)
            assert msg
            self.transcript.append(("sistema_cliente", msg))
            self.case["outstanding_fields"] = self.case.get("outstanding_fields", []) + requested
            self.case["schedule_question_pending"] = ask_schedule or self.case.get("schedule_question_pending", False)
        if "ISSUE_ORDER_VIA_EXISTING_SERVICE" in actions:
            self.issued += 1
            self.case["order_id"] = "VIS-SYNTHETIC"
            self.transcript.append(("sistema_firma", m.signature_invitation(
                name=self.values["nombre"], property_code="5544", token="a"*32,
                executive_name="Ejecutivo Prueba")))
        if "ALERT_ADMIN_ALTERNATIVES" in actions:
            self.case["alternative_alert_recorded"] = True
            self.transcript.append(("alerta_admin", "Buscar alternativas"))
        return actions

    def count(self, channel):
        return sum(ch == channel for ch, _ in self.transcript)


def test_conversation_partial_data_and_shared_preferences():
    s = Simulation()
    s.customer("Me gustaría visitar el departamento el sábado en la mañana", preference=PREF)
    assert s.turn() == ["REQUEST_OWNER_AVAILABILITY"]
    assert s.turn() == ["WAIT_OWNER"]
    s.owner("Sí, sigue disponible", verified_result="available")
    s.turn()
    question = s.transcript[-1][1]
    assert "RUT y correo electrónico" in question
    assert "días y horarios" not in question
    s.customer("Mi correo es carolina@example.test", values={"email": VALUES["email"]})
    assert s.turn() == []  # RUT still outstanding; do not immediately nag.
    s.customer("Mi RUT es 12.345.678-5", values={"rut": VALUES["rut"]})
    assert s.turn() == ["ISSUE_ORDER_VIA_EXISTING_SERVICE"]
    assert s.turn() == ["CONTINUE_COORDINATION"]
    assert s.count("sistema_propietario") == 1
    assert s.count("sistema_cliente") == 1
    assert s.count("sistema_firma") == s.issued == 1


def test_conversation_known_data_no_redundant_questions():
    s = Simulation(values=dict(VALUES), preference=PREF, availability=verified_available())
    s.customer("¿Podemos agendar una visita?")
    assert s.turn() == ["ISSUE_ORDER_VIA_EXISTING_SERVICE"]
    assert s.count("sistema_cliente") == s.count("sistema_propietario") == 0


def test_conversation_only_schedule_missing():
    s = Simulation(values=dict(VALUES), availability=verified_available())
    assert s.turn() == ["REQUEST_CLIENT_DAYS_AND_TIMES"]
    msg = s.transcript[-1][1]
    assert "días y horarios" in msg and "RUT" not in msg and "correo" not in msg
    assert s.turn() == []
    s.customer("Los sábados por la mañana", preference=PREF)
    assert s.turn() == ["ISSUE_ORDER_VIA_EXISTING_SERVICE"]


@pytest.mark.parametrize("reply,result", [
    ("Ya lo arrendé", "unavailable"),
    ("Por ahora no recibimos visitas", "suspended"),
    ("Está reservado", "reserved_property"),
])
def test_owner_negative_one_internal_alert_no_customer_data(reply, result):
    s = Simulation()
    s.turn()
    s.owner(reply, verified_result=result)
    assert s.turn() == ["ALERT_ADMIN_ALTERNATIVES"]
    assert s.turn() == []
    assert s.count("alerta_admin") == 1
    assert s.count("sistema_cliente") == s.issued == 0


def test_owner_ambiguous_reply_and_timeout():
    s = Simulation()
    s.turn()
    s.owner("Sí, pero la otra casa no; ¿de cuál me habla?")
    assert s.turn() == ["WAIT_OWNER"]
    s.now = s.availability["deadline_at"]
    assert s.turn() == ["ALERT_ADMIN_ALTERNATIVES"]
    assert s.turn() == []
    assert s.issued == s.count("sistema_cliente") == 0


@pytest.mark.parametrize("reply,flags,expected", [
    ("Mejor no, ya no me interesa", {"status": "cancelled"}, []),
    ("No quiero enviar mi RUT por WhatsApp", {"data_collection_declined": True}, ["MANUAL_REVIEW_CLIENT_PRIVACY"]),
    ("Prefiero firmar en papel", {"signature_mode": "physical"}, ["CONTINUE_WITH_PHYSICAL_ORDER"]),
    ("No abro enlaces", {"signature_mode": "declined"}, ["OFFER_PHYSICAL_ORDER"]),
    ("El ejecutivo ya está coordinando conmigo", {"human_takeover": True}, ["MANUAL_REVIEW"]),
])
def test_customer_objections_stop_digital_requests(reply,flags,expected):
    s = Simulation(availability=verified_available())
    s.customer(reply, **flags)
    assert s.turn() == expected
    assert s.count("sistema_cliente") == s.issued == 0


def test_existing_manual_order_never_reissues_or_asks_again():
    s = Simulation(availability=verified_available())
    s.case["order_id"] = "VIS-MANUAL"
    assert s.turn() == ["CONTINUE_COORDINATION"]
    assert s.issued == s.count("sistema_cliente") == 0


def test_missing_property_and_no_permission():
    s = Simulation()
    s.case["property_code"] = None
    assert s.turn() == ["WAIT_FOR_CANONICAL_PROPERTY_OR_ASSIGNMENT"]
    s.case["property_code"] = "5544"
    s.case["contact_allowed"] = False
    assert s.turn() == ["MANUAL_REVIEW"]
    assert s.count("sistema_propietario") == s.count("sistema_cliente") == 0


def test_second_lead_reuses_owner_availability_until_day_15():
    first = Simulation()
    first.turn()
    first.owner("Sí, disponible", verified_result="available")
    second = Simulation(values=dict(VALUES), preference=PREF,
                        availability=first.availability, now=NOW+timedelta(days=14))
    assert second.turn() == ["ISSUE_ORDER_VIA_EXISTING_SERVICE"]
    assert second.count("sistema_propietario") == 0
    third = Simulation(availability=first.availability, now=NOW+timedelta(days=15))
    assert third.turn() == ["REQUEST_OWNER_AVAILABILITY"]
    assert third.issued == 0


def commercial_fixture(monkeypatch):
    """Use the actual Mongo orchestration with a fake provider and no live calls."""
    import mongomock
    from bson import ObjectId
    from chatbot import commercial_visit_orchestration as mod
    db = mongomock.MongoClient().test
    now = datetime.now(timezone.utc)
    monkeypatch.setenv("PROCASA_COMMERCIAL_VISITS_ENABLED", "1")
    monkeypatch.setenv("PROCASA_COMMERCIAL_VISITS_CUTOVER_UTC", (now-timedelta(hours=1)).isoformat())
    monkeypatch.setattr(mod, "broker_evidence", lambda lead: False)
    monkeypatch.setattr(mod, "throttle_outgoing_message_sync", lambda: None)
    monkeypatch.setattr(mod, "_session_status", lambda session: "connected")
    owner_id = str(ObjectId())
    sid = "123"
    session = {"session_id": sid, "user_id": owner_id, "token": "synthetic"}
    monkeypatch.setattr(mod, "eligible_manual_session", lambda *args, **kw:
        {"session": session, "recipient": kw["lead"]["phone"]})
    db[mod.PROPERTY_COLLECTION_NAME].insert_one({
        "codigo": "5544", "estado": {"disponible_prop360": True, "estado_prop360": "Activa"},
        "tipo_operacion": {"arriendo": True, "tipo": "Departamento",
                           "precio_arriendo": {"precio_clp": 400000}},
        "datos_propietario": {"telefono": "+56912345679", "fono_1": "+56912345679",
                             "nombre": "Propietario Prueba", "rut": "synthetic"},
    })
    def lead_for(phone="+56912345678", age=1, source="office"):
        lid, cycle = ObjectId(), str(ObjectId())
        row = {"_id": lid, "phone": phone, "conversation_id": str(lid),
               "conversation_owner": "human", "codigo_propiedad": "5544", "operacion": "Arriendo",
               "lifecycle": {"current_assignment_cycle_id": cycle, "assigned_to_user_id": owner_id},
               "prospecto": {"nombre": "Cliente Prueba", "rut": VALUES["rut"], "email": VALUES["email"]}}
        msg = {"message_id": "msg", "conversation_id": str(lid), "actor_type": "customer",
            "role": "user", "content": "Quiero visitar el departamento",
            "timestamp": (now-timedelta(minutes=age)).isoformat()}
        if source == "executive":
            msg.update(channel="executive_whatsapp", source="executive_whatsapp",
                       provider_message_id="pid", assigned_executive_id=owner_id,
                       assignment_cycle_id=cycle, wasender_session_id=sid)
        row["messages"] = [msg]
        db.leads.insert_one(row)
        return row, {"lead_id": lid, "cycle_id": cycle, "owner_id": owner_id,
                     "session_id": sid, "source": source, "now": now,
                     "pending_message_id": "msg" if source=="executive" else None}
    return mod, db, now, session, lead_for


def test_commercial_two_channels_owner_question_shared_and_ambiguous_reply(monkeypatch):
    mod, db, now, session, make_lead = commercial_fixture(monkeypatch)
    first, args = make_lead()
    key = mod.open_case(db, **args)
    assert key
    assert mod.open_case(db, **args) is None
    second, args2 = make_lead("+56987654321", source="executive")
    other_key = mod.open_case(db, **args2)
    assert other_key and other_key != key
    _, stale = make_lead("+56934567890", age=90)
    assert mod.open_case(db, **stale) is None
    case = db[mod.CASES].find_one({"_id": key})
    lead, ctx, info, prop = mod.current_case(db, case, now)
    sends = []
    def dispatch(session, phone, message, **kw):
        sends.append((phone, message))
        return "accepted", "request-1", None
    monkeypatch.setattr(mod, "dispatch_document", dispatch)
    assert mod.request_owner(db, case, prop, info, now=now) == "accepted"
    assert len(sends) == 1 and sends[0][0] == prop["phone"]
    assert "https://www.procasa.cl/5544" in sends[0][1]
    assert "RUT" not in sends[0][1]
    other = db[mod.CASES].find_one({"_id": other_key})
    assert mod.request_owner(db, other, prop, info, now=now) == "owner_busy"
    assert len(sends) == 1
    reply_time = datetime.now(timezone.utc)+timedelta(seconds=2)
    def reply(text, mid, **extra):
        return {"content": text, "provider_message_id": mid, "from_me": False,
                "timestamp_source": "provider", "timestamp": reply_time.isoformat(), **extra}
    assert not mod.capture_owner_reply(db, {**session,"session_id":"other"},prop["phone"],reply("Sí","wrong"),now=reply_time)
    assert mod.capture_owner_reply(db,session,prop["phone"],reply("¿Cuándo me depositan?","r1"),now=reply_time)
    assert not mod._confirmed(db,prop,reply_time)
    assert mod.capture_owner_reply(db,session,prop["phone"],reply("Sí, sigue disponible","r2"),now=reply_time)
    assert mod._confirmed(db,prop,reply_time)
    assert mod.request_owner(db,other,prop,info,now=reply_time) == "already_requested"
    assert len(sends) == 1


@pytest.mark.asyncio
async def test_commercial_queue_never_issues_before_owner_confirmation(monkeypatch):
    from unittest.mock import AsyncMock
    mod, db, now, session, make_lead = commercial_fixture(monkeypatch)
    lead, args = make_lead()
    key = mod.open_case(db,**args)
    assert key
    dispatches = []
    monkeypatch.setattr(mod,"dispatch_document",lambda *a, **kw: (dispatches.append(a) or ("accepted","p1",None)))
    issue = AsyncMock(return_value=("order_sent","VIS-TEST"))
    monkeypatch.setattr(mod,"issue_order",issue)
    notify = AsyncMock()
    monkeypatch.setattr(mod,"_notify",notify)
    await mod.process_due(db,limit=1)
    issue.assert_not_awaited()
    assert len(dispatches)==1
    db[mod.CASES].update_one({"_id":key},{"$set":{"due_at":now}})
    await mod.process_due(db,limit=1)
    issue.assert_not_awaited()
    assert len(dispatches)==1
    prop = mod.resolve_property(db,lead)
    row = db[mod.AVAILABILITY].find_one({"_id":prop["key"]})
    db[mod.AVAILABILITY].update_one({"_id":prop["key"]},{"$set":{
        "status":"available","verified":True,"confirmed_at":now,
        "evidence_provider_id":"owner-confirmed"}})
    db[mod.CASES].update_one({"_id":key},{"$set":{"due_at":now}})
    await mod.process_due(db,limit=1)
    issue.assert_awaited_once()
    assert db[mod.CASES].find_one({"_id":key})["state"]=="completed"
    await mod.process_due(db,limit=1)
    issue.assert_awaited_once()


@pytest.mark.asyncio
async def test_commercial_queue_no_owner_response_ends_in_manual_review(monkeypatch):
    from unittest.mock import AsyncMock
    mod, db, now, session, make_lead = commercial_fixture(monkeypatch)
    lead,args=make_lead()
    key=mod.open_case(db,**args)
    assert key
    monkeypatch.setattr(mod,"dispatch_document",lambda *a,**kw: ("accepted","p1",None))
    issue=AsyncMock()
    notify=AsyncMock()
    monkeypatch.setattr(mod,"issue_order",issue)
    monkeypatch.setattr(mod,"_notify",notify)
    await mod.process_due(db,limit=1)
    prop=mod.resolve_property(db,lead)
    db[mod.AVAILABILITY].update_one({"_id":prop["key"]},{"$set":{"deadline_at":now-timedelta(seconds=1)}})
    db[mod.CASES].update_one({"_id":key},{"$set":{"due_at":now}})
    await mod.process_due(db,limit=1)
    issue.assert_not_awaited()
    notify.assert_awaited_once()
    assert db[mod.CASES].find_one({"_id":key})["reason"]=="no_response"


@pytest.mark.asyncio
async def test_recent_rental_with_dual_listing_and_verified_executive_skips_owner(monkeypatch):
    from unittest.mock import AsyncMock
    mod, db, now, session, make_lead = commercial_fixture(monkeypatch)
    lead, args = make_lead(source="executive")
    db.leads.update_one({"_id": lead["_id"]}, {"$set": {"conversation_owner": "bot"}})
    stamp = (now-timedelta(days=2)).astimezone(mod.CHILE).strftime("%d/%m/%Y %H:%M:%S")
    db[mod.PROPERTY_COLLECTION_NAME].update_one({"codigo": "5544"}, {"$set": {
        "tipo_operacion.venta": True, "tipo_operacion.precio_venta": {"precio_uf": 4000},
        "bitacora": [{"valor": "Propiedad nueva en arriendo: $ 400.000", "fecha": stamp}]}})
    key = mod.open_case(db, **args)
    assert key
    prop = mod.resolve_property(db, lead)
    assert prop["operation"] == "Arriendo"
    assert mod._confirmed(db, prop, now)["source"] == "prop360_recent_listing"
    dispatch = []
    monkeypatch.setattr(mod, "dispatch_document", lambda *a, **kw: dispatch.append(a))
    issue = AsyncMock(return_value=("order_sent", "TEST"))
    monkeypatch.setattr(mod, "issue_order", issue)
    await mod.process_due(db, limit=1)
    assert dispatch == []
    issue.assert_awaited_once()
    assert db[mod.CASES].find_one({"_id": key})["availability_basis"] == "prop360_recent_listing"


def test_recent_listing_grace_expiry_and_negative_evidence(monkeypatch):
    mod, db, now, session, make_lead = commercial_fixture(monkeypatch)
    lead, _ = make_lead()
    prop = mod.resolve_property(db, lead)
    def event(label, days):
        return {"valor": label, "fecha": (now-timedelta(days=days)).isoformat()}
    prop["property"]["bitacora"] = [event("Propiedad nueva en venta: UF 4000", 1),
        event("Baja el precio de arriendo", 1), event("Propiedad nueva en arriendo: $400000", 30)]
    assert mod._commercial_availability(None, prop, now) == "needs_confirmation"
    prop["property"]["bitacora"].append(event("Propiedad nueva en arriendo: $400000", 29))
    assert mod._commercial_availability(None, prop, now) == "recent_listing"
    assert mod._commercial_availability({"_id": prop["key"], "status": "unavailable"}, prop, now) == "unavailable"


@pytest.mark.asyncio
async def test_visit_enrichment_uses_requested_operation_and_published_currency(monkeypatch):
    from unittest.mock import AsyncMock
    import api_visitas
    from chatbot import storage
    prop = {"codigo": "5544", "ubicacion": {"comuna": "Puente Alto"},
            "tipo_operacion": {"tipo": "Casa", "venta": True, "arriendo": True,
                "precio_venta": {"precio_uf": 4057, "precio_clp": 167000000, "moneda_publicada": "UF"},
                "precio_arriendo": {"precio_clp": 750000}}}
    collection = type("Collection", (), {"find_one": AsyncMock(return_value=prop)})()
    monkeypatch.setattr(storage, "get_async_db", lambda: {api_visitas.PROPERTY_COLLECTION_NAME: collection})
    rental = await api_visitas._enrich_with_property_data({"property_code": "5544"}, operation_override="Arriendo")
    sale = await api_visitas._enrich_with_property_data({"property_code": "5544"}, operation_override="Venta")
    assert (rental["operacion"], rental["precio"]) == ("Arriendo", "$750.000")
    assert (sale["operacion"], sale["precio"]) == ("Venta", "4.057 UF")


def test_visit_reconciliation_does_not_mix_operations(monkeypatch):
    mod, db, now, session, make_lead = commercial_fixture(monkeypatch)
    lead, args = make_lead()
    ctx = mod.visit_context(lead, session_id=args["session_id"], now=now)
    base = {"property_code": "5544", "phone": lead["phone"], "created_at": now, "status": "created"}
    db.visitas.insert_one({**base, "visita_code": "SALE", "property_data": {"operacion": "Venta"}})
    assert mod.matching_visit(db, lead, ctx) is None
    db.visitas.insert_one({**base, "visita_code": "RENTAL", "property_data": {"operacion": "Arriendo"}})
    assert mod.matching_visit(db, lead, ctx)["code"] == "RENTAL"
    assert mod.lead_operation({"operacion": "A", "prospecto": {"operacion": "venta"}}) is None


@pytest.mark.parametrize("terms, expected", [
    ({"moneda_publicada": "UF", "precio_publicado": 23700,
      "precio_uf": 23700, "precio_clp": 973249506}, "23.700 UF"),
    ({"moneda_publicada": "CLP", "precio_publicado_original": 85000000,
      "precio_uf": 2069.9, "precio_clp": 85000000}, "$85.000.000"),
    ({"moneda_publicacion": "UF", "precio_publicado": "118,03",
      "precio_clp": 4846947}, "118,03 UF"),
    ({"moneda_publicada": "UF", "precio_publicado": 1234.567,
      "precio_clp": 50000000}, "1.234,567 UF"),
    ({"moneda_publicada": "CLP", "precio_publicado": 850000,
      "precio_uf": 20.7}, "$850.000"),
    ({"precio_uf": 55}, "55 UF"),
    ({"precio_clp": 750000}, "$750.000"),
    ({"precio_uf": 175, "precio_clp": 7147838}, ""),
    ({"moneda_publicada": "UF", "moneda_publicacion": "CLP", "precio_uf": 100}, ""),
    ({"moneda_publicada": "UF", "precio_publicado": 100, "precio_publicado_original": 200}, ""),
    ({"revision_precio": {"status": "needs_review"}, "precio_uf": 100}, ""),
    ({"moneda_publicada": "UF", "precio_clp": 500000}, ""),
    ({"precio_clp": 0}, ""),
])
def test_original_visit_price(terms, expected):
    from api_visitas import _published_visit_price
    assert _published_visit_price(terms) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,currency,amount,expected", [
    ("Venta", "UF", 23700, "23.700 UF"),
    ("Venta", "CLP", 85000000, "$85.000.000"),
    ("Arriendo", "UF", 118.03, "118,03 UF"),
    ("Arriendo", "CLP", 850000, "$850.000"),
])
async def test_manual_and_automatic_visit_use_same_price(monkeypatch, operation, currency, amount, expected):
    from unittest.mock import AsyncMock
    import api_visitas
    from chatbot import storage
    terms = {"moneda_publicada": currency, "precio_publicado": amount,
             "precio_uf": 123, "precio_clp": 12345678}
    prop = {"codigo": "5544", "ubicacion": {"comuna": "Puente Alto"},
            "tipo_operacion": {"tipo": "Casa", "venta": operation == "Venta",
                               "arriendo": operation == "Arriendo",
                               "precio_" + operation.lower(): terms},
            "resumen": {"precio_clp": 99999999}}
    collection = type("Collection", (), {"find_one": AsyncMock(return_value=prop)})()
    monkeypatch.setattr(storage, "get_async_db", lambda: {api_visitas.PROPERTY_COLLECTION_NAME: collection})
    for override in (None, operation):
        result = await api_visitas._enrich_with_property_data(
            {"property_code": "5544", "precio": "$1"}, operation_override=override)
        assert result["_property_found"] is True
        assert result["precio"] == expected
        assert result["operacion"] == operation
        assert not result.get("_property_price_error")


@pytest.mark.asyncio
async def test_ambiguous_visit_price_cannot_fall_back_to_client_or_other_operation(monkeypatch):
    from unittest.mock import AsyncMock
    import api_visitas
    from chatbot import storage
    from fastapi import HTTPException
    prop = {"codigo": "5544", "tipo_operacion": {"tipo": "Casa", "venta": True,
            "arriendo": True, "precio_venta": {"precio_uf": 4500},
            "precio_arriendo": {"precio_uf": 175, "precio_clp": 7147838}}}
    collection = type("Collection", (), {"find_one": AsyncMock(return_value=prop)})()
    monkeypatch.setattr(storage, "get_async_db", lambda: {api_visitas.PROPERTY_COLLECTION_NAME: collection})
    result = await api_visitas._enrich_with_property_data(
        {"property_code": "5544", "precio": "$1"}, operation_override="Arriendo")
    assert result["precio"] == ""
    with pytest.raises(HTTPException) as exc:
        api_visitas._require_published_visit_price(result)
    assert exc.value.status_code == 422
