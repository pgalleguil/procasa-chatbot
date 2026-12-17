import pytest
import mongomock
import yapo_google as audit
from api_captacion import build_yapo_classification_indicator as indicator

def test_review(monkeypatch):
    db = mongomock.MongoClient().test
    calls = []
    def search(name):
        calls.append(name)
        return {"organic": [{"title":"Ana Pérez · Perfil personal", "link":"https://a.cl"}]}
    monkeypatch.setattr(audit, "lookup", search)
    for i, state in enumerate(["INCIERTO", "CORREDOR_SEGURO", "CORREDOR_PROBABLE", "DUEÑO_PROBABLE", "DUEÑO_SEGURO"]):
        db.ads.insert_one(dict(_id=i, origen="Yapo", classification_state=state,
                               seller_name="Ana Pérez", gestion={"estado":"NUEVO"}))
    db.ads.insert_one(dict(origen="Yapo", classification_state="INCIERTO", seller_name="Ana Pérez",
                           yapo_batch_classification={"state":"CORREDOR_SEGURO"}))
    assert audit.run(db, db.ads) == 3 and not calls
    assert audit.run(db, db.ads, True) == 3
    assert audit.run(db, db.ads, True) == 0
    assert len(calls) == 3
    doc = db.ads.find_one({"_id":0})
    assert doc["gestion"] == {"estado":"NUEVO"} and doc["classification_state"] == "INCIERTO"
    assert indicator(doc)["google"]["label"] == "Sin señales"
    db.google_audit_usage.update_one({}, {"$set":{"used":4500}})
    assert not audit.reserve(db)

def test_homonyms():
    rows = [{"title":"Ana Pérez Soto - Corredora de propiedades","link":"https://"+host}
            for host in ["a.cl","b.cl"]]
    for name, expected in [("Ana Pérez","unknown"),("Ana Pérez Soto","risk"),("Ana Paz","unknown")]:
        assert audit.evaluate(name, {"organic":rows}, "INCIERTO")["result"] == expected
    with pytest.raises(ValueError):
        audit.evaluate("Ana Paz", {"error":"timeout"}, "INCIERTO")
    for name in ["Ana", "Ana 99999999", "Sin nombre"]:
        assert not audit.publisher({"seller_name":name})


def test_google_result_inside_advertiser_cell():
    from jinja2 import Environment
    from pathlib import Path
    source = (Path(__file__).parents[1]/"templates/captacion_list.html").read_text("utf8")
    start = source.index('<td class="text-center" data-label="Anunciante / indicador"')
    cell = Environment(autoescape=True).from_string(source[start:source.index("</td>",start)+5])
    for state, result, expected in [
        ("INCIERTO", "weak", "Google · Dudoso"),
        ("DUEÑO_PROBABLE", "unknown", "Google · Inconcluso"),
        ("DUEÑO_SEGURO", "clear", "Google · Sin señales"),
        ("INCIERTO", None, "Google · Sin revisar"),
        ("CORREDOR_SEGURO", None, None),
    ]:
        doc = dict(origen="yapo",classification_state=state)
        if result:
            doc["google_audit"] = {"result":result, "detail":"<script>"}
        item = dict(extraction_generation="nueva", yapo_classification_indicator=indicator(doc))
        html = cell.render(item=item)
        assert "<script>" not in html
        if expected:
            assert expected in html
        else:
            assert "Google ·" not in html

def test_broker_with_real_estate_company():
    row = {"title": "Ana Pérez Soto - Broker en Capitalizarme.com", "link": "https://cl.linkedin.com/in/test"}
    assert audit.evaluate("Ana Pérez Soto", {"organic": [row]}, "INCIERTO")["result"] == "risk"
    assert audit.evaluate("Ana Pérez", {"organic": [row]}, "INCIERTO")["result"] == "unknown"
    row["title"] = "Ana Pérez - Corredora de propiedades"
    assert audit.evaluate("Ana Pérez", {"organic": [row]}, "INCIERTO")["result"] == "weak"
    row["title"] = "Ana Pérez Soto - Broker de seguros"
    assert audit.evaluate("Ana Pérez Soto", {"organic": [row]}, "INCIERTO")["result"] == "unknown"


def test_foreign_listing_and_review_filter():
    row = {"title":"8 Ana Pérez - Propiedades e inmuebles en Argentina", "link":"https://zonaprop.com.ar"}
    assert audit.evaluate("Ana Pérez", {"organic":[row]}, "INCIERTO")["result"] == "unknown"
    ads = mongomock.MongoClient().test.ads
    for key in audit.LABELS:
        ad = {"classification":{"state":"INCIERTO"}}
        if key != "pending":
            ad["google_audit"] = {"result":key}
        ads.insert_one(ad)
    for key in audit.FILTER_LABELS:
        assert ads.count_documents(audit.google_review_query(key)) == (4 if key=="reviewed" else 1)
