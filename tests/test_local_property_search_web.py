from argparse import Namespace
import json
import time

import pytest
from fastapi.testclient import TestClient

from chatbot.local_property_search_web import build_profile, catalog_facets, create_app, parse_natural_query
from scripts.local_property_search_app import result_rows
from scripts.prepare_local_property_search_catalog import prepare_catalog
from scripts.validate_local_property_search_catalog import validate_catalog


ROWS = {
    "listing-1": {
        "listing_key": "listing-1", "source_type": "EXTERNAL", "source_portal": "Yapo",
        "operation": "VENTA", "property_type": "DEPARTAMENTO", "commune": "Las Condes",
        "title": "Departamento luminoso", "description": "Terraza amplia, buen estado",
        "canonical_url": "https://example.cl/listing-1", "price_clp": 250_000_000,
        "price_uf": 6250, "price_currency": "UF", "price_valid": False,
        "published": True, "operational_state": "UNKNOWN", "attributes": {"bedrooms": 2, "bathrooms": 2},
        "features": {"terraza": True}, "photos": ["https://images.example.cl/1.jpg"],
        "geo": {"latitude": -33.41, "longitude": -70.58, "verified": True},
        "price_conversion_uf_clp": 40_000,
    },
    "listing-2": {
        "listing_key": "listing-2", "source_type": "EXTERNAL", "source_portal": "Portal Sur",
        "operation": "ARRIENDO", "property_type": "CASA", "commune": "Maipú",
        "title": "Casa familiar", "description": "Patio y estacionamiento", "published": True,
        "operational_state": "UNKNOWN", "attributes": {},
    },
}


class FakeEngine:
    def __init__(self):
        self.args = Namespace(device="cuda")
        self.rows = {}
        self.signature = "abc"
        self.embedder = object()
        self.reranker = object()
        self.model_component_loads = 2
        self.index_build_count = 1

    def reload(self, progress=None):
        self.rows = ROWS
        if progress:
            progress("ready", 1, 1, len(self.rows))
        return len(self.rows), self.signature, False

    def search_many(self, profiles, limit):
        profile = profiles[0]
        match = {
            "listing_key": "listing-1", "source_type": "EXTERNAL",
            "url": ROWS["listing-1"]["canonical_url"], "price_clp": 250_000_000,
            "price_uf": 6250, "price_currency": "UF", "price_conversion_date": "2026-11-20",
            "price_conversion_uf_clp": 40_000, "attributes": {"bedrooms": 2, "bathrooms": 2},
            "commune": "Las Condes", "property_type": "DEPARTAMENTO", "title": "Departamento luminoso",
            "description_excerpt": "Terraza amplia, buen estado", "features": {"terraza": True},
            "source_portal": "Yapo", "score": 0.04, "bm25": 1.2, "cosine": 0.8,
            "review_reasons": ["EXTERNAL_HUMAN_VERIFICATION", "PRICE_UNVERIFIED"],
        }
        flattened = result_rows({"compatible": [], "review": [match]}, self.rows)
        return [{"profile_id": "local-web", "profile": profile, "as_of": "2026-11-27T00:00:00+00:00",
                 "catalog_sha256": self.signature, "elapsed_ms": 2, "compatible_count": 0,
                 "review_count": 1, "excluded": {"OPERATION": 1}, "mode": "hybrid", "reranked": True,
                 "results": flattened[:limit]}]


def facets():
    return catalog_facets(ROWS)


def test_natural_language_parser_handles_uf_commune_type_attributes_and_negation():
    parsed = parse_natural_query("departamento en venta en Las Condes hasta 6.000 UF, 2 dormitorios y sin estacionamiento", facets())
    assert parsed["operation"] == "venta"
    assert parsed["comunas"] == ["Las Condes"]
    assert parsed["property_types"] == ["DEPARTAMENTO"]
    assert parsed["minimum_attributes"] == {"bedrooms": 2}
    assert parsed["excluded_features"] == ["estacionamiento"]
    assert parsed["max_price_uf"] == 6000
    assert parsed.get("max_price_clp") is None


def test_profile_structured_filters_override_text_and_reject_non_catalog_facets():
    profile, parsed = build_profile("arriendo en Maipú", {"operation": "venta", "communes": ["Las Condes"],
        "property_types": ["DEPARTAMENTO"], "source_portals": ["Yapo"]}, facets())
    assert parsed["operation"] == "arriendo"
    assert profile["operation"] == "venta"
    assert profile["comunas"] == ["Las Condes"]
    assert profile["source_portals"] == ["Yapo"]
    with pytest.raises(ValueError):
        build_profile("", {"communes": ["Santiago inventado"]}, facets())


def test_catalog_facets_collapse_spelling_variants_that_match_the_same_commune():
    result = catalog_facets({
        "a": {"commune": "Ñuñoa", "property_type": "DEPARTAMENTO", "source_portal": "Yapo"},
        "b": {"commune": "Nunoa", "property_type": "DEPARTAMENTO", "source_portal": "Yapo"},
    })
    assert result["communes"] == [{"name": "Ñuñoa", "count": 2}]
    parsed = parse_natural_query("arriendo en Ñuñoa", result)
    assert parsed["comunas"] == ["Ñuñoa"]


def test_prepare_catalog_maps_documented_property_media_and_location_fields_without_private_data(tmp_path):
    source = tmp_path / "source.json"
    target = tmp_path / "catalog.json"
    source.write_text(json.dumps([{
        "listing_key": "p-101", "property_code": "101", "source_type": "PROCASA",
        "operation": "VENTA", "property_type": "DEPARTAMENTO", "title": "Depto",
        "ubicacion": {"region": "Metropolitana", "comuna": "Ñuñoa", "sector": "Seminario",
                      "calle": "Dirección de referencia que no se exporta"},
        "main_image_url": "https://media.example.cl/101.jpg",
        "images": [{"url": "https://media.example.cl/101-2.jpg"}],
        "owner_email": "private@example.cl", "latitude": -33.45, "longitude": -70.6,
    }]), encoding="utf-8")
    assert prepare_catalog(source, target) == 1
    rows = json.loads(target.read_text(encoding="utf-8"))
    assert rows[0]["commune"] == "Ñuñoa"
    assert rows[0]["region"] == "Metropolitana"
    assert rows[0]["sector"] == "Seminario"
    assert rows[0]["photos"] == ["https://media.example.cl/101.jpg", "https://media.example.cl/101-2.jpg"]
    assert "ubicacion" not in rows[0] and "owner_email" not in rows[0]
    assert "latitude" not in rows[0] and "longitude" not in rows[0]
    summary = validate_catalog(target)
    assert summary["photo_rows"] == 1 and summary["sector_rows"] == 1


def test_api_local_search_history_export_static_assets_and_origin_guard(tmp_path):
    app = create_app(FakeEngine(), tmp_path / "history.sqlite", testing=True)
    with TestClient(app) as client:
        for _ in range(50):
            status = client.get("/api/status").json()
            if status["ready"]:
                break
            time.sleep(.01)
        assert status["ready"] is True
        assert status["offline_mode"] is True
        assert status["mongo"] == "sin conexión"
        assert status["models_loaded"] is True
        assert status["model_component_loads"] == 2
        assert status["index_build_count"] == 1
        assert client.get("/").status_code == 200
        assert "<html" in client.get("/").text
        assert client.get("/assets/app.js").status_code == 200
        facets_response = client.get("/api/facets")
        assert facets_response.json()["photo_rows"] == 1
        assert facets_response.json()["verified_geo_rows"] == 1
        assert client.get("/api/status", headers={"origin": "https://attacker.example"}).status_code == 403
        submitted = client.post("/api/search", json={"query": "departamento en venta en Las Condes hasta 6.000 UF",
            "filters": {"source_portals": ["Yapo"]}})
        assert submitted.status_code == 202
        job_id = submitted.json()["job_id"]
        for _ in range(150):
            job = client.get(f"/api/jobs/{job_id}").json()
            if job["status"] in {"done", "error"}:
                break
            time.sleep(.02)
        assert job["status"] == "done", job
        result = job["result"]
        assert result["reranked"] is True
        assert result["results"][0]["photos"] == ["https://images.example.cl/1.jpg"]
        assert result["results"][0]["geo"]["verified"] is True
        assert result["results"][0]["grupo"] == "review"
        assert "Por verificar" in result["results"][0]["estado"]
        history = client.get("/api/history").json()
        assert len(history) == 1
        exported = client.post("/api/export", json={"search_id": result["search_id"],
            "listing_keys": ["listing-1"]})
        assert exported.status_code == 200
        assert "Departamento luminoso" in exported.text
        assert client.post("/api/export", json={"search_id": result["search_id"],
            "listing_keys": ["not-in-search"]}).status_code == 422
        rerun = client.post(f"/api/history/{result['search_id']}/run", json={})
        assert rerun.status_code == 202
        for _ in range(150):
            rerun_job = client.get(f"/api/jobs/{rerun.json()['job_id']}").json()
            if rerun_job["status"] in {"done", "error"}:
                break
            time.sleep(.02)
        assert rerun_job["status"] == "done", rerun_job
        status_after = client.get("/api/status").json()
        assert status_after["model_component_loads"] == status["model_component_loads"]
        assert status_after["index_build_count"] == status["index_build_count"]
        server = type("Server", (), {"should_exit": False})()
        app.state.uvicorn_server = server
        assert client.post("/api/shutdown", json={}).json()["stopping"] is True
        assert server.should_exit is True


def test_procasa_sync_requires_sqlite_path_and_never_falls_back_to_mongo_uri(tmp_path, monkeypatch):
    catalog = tmp_path / "legacy.json"
    catalog.write_text("[]", encoding="utf-8")
    engine = FakeEngine()
    engine.args.catalog = catalog
    monkeypatch.setenv("MONGO_URI", "mongodb://write-credential-must-not-be-used")
    monkeypatch.delenv("MONGODB_READONLY_URI", raising=False)
    app = create_app(engine, tmp_path / "history.sqlite", testing=True)
    with TestClient(app) as client:
        response = client.post("/api/catalog/procasa-sync", json={})
        assert response.status_code == 409
        assert "catalog_operativo.db" in response.json()["detail"]
        assert client.get("/api/status").json()["procasa_readonly_sync_configured"] is False

    catalog_db = tmp_path / "catalog_operativo.db"
    engine = FakeEngine()
    engine.args.catalog = catalog_db
    from chatbot import local_procasa_catalog
    monkeypatch.setattr(local_procasa_catalog, "sync_from_mongo",
                        lambda *args, **kwargs: {"read_count": 2, "new_properties": 2,
                                                  "updated_properties": 0, "conflicts": 0})
    monkeypatch.setenv("MONGODB_READONLY_URI", "mongodb://read-only-test-placeholder")
    app = create_app(engine, tmp_path / "history-with-sync.sqlite", testing=True)
    with TestClient(app) as client:
        response = client.post("/api/catalog/procasa-sync", json={})
        assert response.status_code == 202
        job_id = response.json()["job_id"]
        for _ in range(100):
            job = client.get(f"/api/jobs/{job_id}").json()
            if job["status"] in {"done", "error"}:
                break
            time.sleep(.01)
        assert job["status"] == "done", job
        assert job["result"]["sync"]["new_properties"] == 2
