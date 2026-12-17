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
    assert indicator(doc)["google"]["label"] == "Sin indicios de corredor"
    db.google_audit_usage.update_one({}, {"$set":{"used":4500}})
    assert not audit.reserve(db)

def test_homonyms():
    rows = [{"title":"Ana Pérez Soto - Corredora de propiedades","link":"https://"+host}
            for host in ["a.cl","b.cl"]]
    for name, expected in [("Ana Pérez","weak"),("Ana Pérez Soto","risk"),("Ana Paz","unknown")]:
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
        ("INCIERTO", "weak", "Google · Coincidencia dudosa"),
        ("DUEÑO_PROBABLE", "unknown", "Google · Sin resultados concluyentes"),
        ("DUEÑO_SEGURO", "clear", "Google · Sin indicios de corredor"),
        ("INCIERTO", None, "Google · Sin revisar · nombre insuficiente"),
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
