from datetime import datetime, timezone, timedelta

import mongomock
import captacion_demanda as demand


def test_explicit_interest_only():
    assert demand.request_segment("Busco arrendar un depto en Ñuñoa") == ("nunoa", "departamento", "arriendo")
    assert demand.request_segment("Quiero comprar una casa en Puente Alto") == ("puente-alto", "casa", "venta")
    for text in ("Quiero vender mi casa en Maipú", "Busco casa en Ñuñoa o Macul en venta",
                 "No busco departamento en venta en Ñuñoa", "Busco casa en venta o arriendo en Maipú",
                 "Busco casa en Santiago", "Me interesa una casa en Maipú"):
        assert demand.request_segment(text) is None


def test_missing_inventory_and_thresholds():
    assert demand.priority(0, 0) == "sin_senal"
    assert demand.priority(0, 3) == "sin_senal"
    assert demand.priority(6, 3, weeks=4) == "insuficiente"
    assert demand.priority(12, 2, 90, weeks=5) == "alta"
    assert demand.priority(8, 5, weeks=3) == "media"
    assert demand.priority(9, 30, weeks=3) == "normal"
    assert demand.priority(26, 4, weeks=1) == "insuficiente"


def test_dedup_and_unlisted_demand():
    db = mongomock.MongoClient().crm
    now = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)
    msg = {"timestamp": now, "role": "user", "content": "Busco casa en venta en Maipú"}
    db.leads.insert_many([
        {"messages": [msg, msg], "created_at": now, "tipo": "CASA", "operacion": "V", "comuna": "Maipú"},
        {"messages": [msg]}, {"messages": [dict(msg, role="assistant")]},
        {"source_events": [{"contact_date": now}], "prospecto": {"tipo": "casa", "operacion": "V", "comuna": "Maipú"}},
        {"messages": [dict(msg, timestamp=now-timedelta(days=32))]},
        {"messages": [dict(msg, timestamp=now+timedelta(days=1))]},
    ])
    data = demand.build(db, now)
    z = ("maipu", "casa", "venta")
    assert data[30]["rows"][z] == {"leads": 3, "direct": 2, "stock": 0, "before": 1, "weeks":1, "fresh":3, "exits":0, "other_exits":0}
    assert data[60]["rows"][z]["leads"] == 4
    assert "Busco" not in str(data)


def test_priority_filter_respects_scope():
    coll = mongomock.MongoClient().crm.ads
    for owner, area in (("a","Ñuñoa"), ("b","Ñuñoa"), ("a","Maipú")):
        coll.insert_one({"owner":owner, "comuna":area, "operation":"V", "property_type":"casa"})
    data = {"coverage":{"nunoa","maipu"}, "rows": {("nunoa","casa","venta"): {"leads": 16, "weeks":6, "stock": 1}}}
    keys = demand.matching_ids(coll, {"owner":"a"}, data, "alta")
    assert len(keys) == 1 and coll.find_one({"_id": keys[0]})["owner"] == "a"



def test_prospect_cannot_overwrite_unrelated_listing_and_stock_is_unique():
    db = mongomock.MongoClient().crm
    now = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)
    for code, active in (("A", True), ("A", True), ("B", False)):
        db.universo_cartera_prop360.insert_one({"codigo": code, "disponible_prop360": active,
            "ubicacion": {"comuna": "Ñuñoa"}, "tipo_operacion": {"tipo": "DEPTO", "arriendo": True}})
    db.leads.insert_one({"prospecto": {"codigo":"X", "tipo":"casa", "comuna":"Maipú", "operacion":"V"},
        "source_events": [{"property_code": code, "contact_date": now} for code in ("A", "B", "Z")]})
    assert demand.build(db, now)[30]["rows"] == {
        ("nunoa", "departamento", "arriendo"): {"stock": 1, "leads": 1, "direct": 0, "before": 0, "weeks":1, "fresh":1, "exits":0, "other_exits":0}}


def test_office_exits_are_not_demand_and_team_must_cover_area():
    db = mongomock.MongoClient().crm
    now = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)
    db.usuarios.insert_one(dict(is_active=True, rol="agente", comunas_interes_norm=["maipu", "talca"]))
    db.usuarios.insert_one(dict(is_active=False, rol="agente", comunas_interes_norm=["nunoa"]))
    db.universo_cartera_prop360.insert_one({"codigo": "A", "disponible_prop360": False,
        "ubicacion": {"comuna": "Maipú"}, "tipo_operacion": {"tipo": "casa", "venta": True}})
    for _ in range(10):
        db.universo_cartera_prop360_historial.insert_one(dict(codigo="A", tipo_evento="baja",
            fecha=now.isoformat(), oficina_id=5))
    data = demand.operational(demand.build(db, now))
    assert data["coverage"] == {"maipu"}
    zone = ("maipu","casa","venta")
    assert data["rows"][zone]["other_exits"] == 1
    assert demand.describe(data, zone)["key"] == "sin_senal"
    assert demand.describe(data, ("talca","casa","venta"))["key"] == "sin_senal"


def test_priority_independent_of_coverage_and_first_inbound_only():
    db = mongomock.MongoClient().crm
    now = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)
    zone = ("puente-alto", "casa", "arriendo")
    msg = dict(role="user", timestamp=now.isoformat(), content="Hola")
    for i in range(3):
        db.leads.insert_one(dict(comuna="Puente Alto", operacion="A", tipo="CASA",
            codigo_propiedad="X", prospecto=dict(codigo="X", comuna="Puente Alto", tipo="Casa", operacion="arriendo"),
            messages=[msg, msg]))
    data = demand.operational(demand.build(db, now))
    result = demand.describe(data, zone)
    assert result["key"] == "media" and result["summary"] == "3 interesados en 7 días"
    data["coverage"].add("puente-alto")
    assert demand.describe(data, zone) == result
    assert "cobertura" not in str(demand.LABELS).lower()
    assert demand.describe(data, ("puente-alto","casa","venta"))["key"] == "sin_senal"


def test_rotation_requires_full_exposure_and_does_not_count_as_leads():
    db = mongomock.MongoClient().crm
    now = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)
    for i in range(6):
        db.universo_cartera_prop360.insert_one(dict(codigo=str(i), ubicacion={"comuna":"Maipú"},
            tipo_operacion={"tipo":"casa","arriendo":True}, disponible_prop360=i>=3))
        for action, days in [("alta", 20 if i<5 else 2)] + ([("baja", 10)] if i<3 else []):
            db.universo_cartera_prop360_historial.insert_one(dict(codigo=str(i),oficina_id=2,
                tipo_evento=action, fecha=(now-timedelta(days=days)).isoformat()))
    data = demand.build(db, now)[30]["rows"][("maipu","casa","arriendo")]
    assert (data["leads"], data["entries"], data["observed"], data["quick"]) == (0,6,5,3)
    assert data["fast_turnover"]
