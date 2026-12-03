from argparse import Namespace
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from chatbot.local_property_search_web import (build_profile, catalog_facets, create_app,
    explain_cards, parse_natural_query, request_match_metrics)
from chatbot.local_property_search import LocalPropertyIndex
from scripts.local_property_search_app import classify_result, result_rows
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


@pytest.mark.parametrize("query", [
    "departamento venta Ñuñoa cerca del metro",
    "depto en venta en Nunoa a pasos de estación del metro",
    "departamento para comprar en Ñuñoa próximo al metro",
])
def test_natural_language_metro_proximity_becomes_a_mandatory_filter(query):
    parsed = parse_natural_query(query, catalog_facets({
        "a": {"commune": "Ñuñoa", "property_type": "DEPARTAMENTO", "source_portal": "PROCASA"},
    }))
    assert parsed["operation"] == "venta"
    assert parsed["comunas"] == ["Ñuñoa"]
    assert parsed["property_types"] == ["DEPARTAMENTO"]
    assert parsed["required_features"] == ["cercanía al metro"]
    assert "cercanía al metro" not in parsed.get("preferred_features", [])


def test_soft_metro_proximity_language_is_a_preference_not_a_hard_requirement():
    parsed = parse_natural_query("departamento venta Ñuñoa, idealmente cerca del metro", catalog_facets({
        "a": {"commune": "Ñuñoa", "property_type": "DEPARTAMENTO", "source_portal": "PROCASA"},
    }))
    assert parsed.get("required_features", []) == []
    assert parsed["preferred_features"] == ["cercanía al metro"]


@pytest.mark.parametrize(("query", "required", "excluded", "preferred"), [
    ("Casa en arriendo en Las Condes, 3 dormitorios, 2 baños y 1 estacionamiento, hasta $1.200.000, cerca de un colegio particular",
     ["cercanía a colegio"], [], []),
    ("Departamento en venta en Las Condes, 2 dormitorios, cerca del Colegio San Ignacio",
     ["cercanía a colegio: san ignacio"], [], []),
    ("Casa en venta en Maipú, cerca de una plaza y en un sector tranquilo",
     ["cercanía a plaza", "sector tranquilo"], [], []),
    ("Departamento en arriendo en Maipú, lejos de discotecas y del barrio rojo",
     [], ["cercanía a discotecas", "cercanía a barrio rojo"], []),
    ("Casa en venta en Las Condes, idealmente cerca de un parque",
     [], [], ["cercanía a parque"]),
    ("Departamento venta Las Condes cerca de supermercado y farmacia",
     ["cercanía a supermercado", "cercanía a servicios de salud"], [], []),
    ("Departamento en venta en Las Condes, no cerca del metro",
     [], ["cercanía al metro"], []),
    ("Departamento venta vista playa",
     ["vista al mar/playa"], [], []),
    ("Departamento venta vista despejada hacia el mar",
     ["vista al mar/playa"], [], []),
    ("Departamento venta idealmente con vista al mar",
     [], [], ["vista al mar/playa"]),
    ("Departamento venta sin vista a la playa",
     [], ["vista al mar/playa"], []),
])
def test_common_customer_location_requests_are_interpreted_as_hard_filters_or_preferences(
        query, required, excluded, preferred):
    parsed = parse_natural_query(query, facets())
    assert parsed.get("required_features", []) == required
    assert parsed.get("excluded_features", []) == excluded
    assert parsed.get("preferred_features", []) == preferred


def test_natural_query_combines_baseline_attributes_budget_and_neighborhood_requirements():
    query = ("Casa en arriendo en Las Condes, 3 dormitorios, 2 baños, 1 estacionamiento, "
             "hasta $1.200.000, cerca de un colegio particular y tranquila")
    profile, _ = build_profile(query, {}, facets())
    assert profile["operation"] == "arriendo"
    assert profile["comunas"] == ["Las Condes"]
    assert profile["property_types"] == ["CASA"]
    assert profile["minimum_attributes"] == {"bedrooms": 3, "bathrooms": 2, "parking": 1}
    assert profile["max_price_clp"] == 1_200_000
    assert profile["required_features"] == ["cercanía a colegio", "sector tranquilo"]


def test_requirement_match_percent_counts_only_explicit_evidence_not_model_score():
    query = "departamento venta Ñuñoa cerca supermercado"
    search_facets = catalog_facets({
        "listing": {"commune": "Ñuñoa", "property_type": "Departamento", "source_portal": "PROCASA"},
    })
    profile, _ = build_profile(query, {}, search_facets)
    known = {"operation": "VENTA", "commune": "Ñuñoa", "property_type": "Departamento",
             "description": "Cerca de comercios, restaurantes y supermercados"}
    unknown = {**known, "description": "Supermercados en la comuna"}
    known_metrics = request_match_metrics(profile, known)
    unknown_metrics = request_match_metrics(profile, unknown)
    assert known_metrics == {"match_percent": 100, "match_confirmed": 4, "match_total": 4,
                             "match_unknown": []}
    assert unknown_metrics == {"match_percent": 75, "match_confirmed": 3, "match_total": 4,
                               "match_unknown": ["cercanía a supermercado"]}


def test_match_percent_ignores_unrequested_communes_and_counts_sea_view_evidence():
    search_facets = catalog_facets({
        "nunoa": {"commune": "Ñuñoa", "property_type": "Departamento", "source_portal": "PROCASA"},
        "vina": {"commune": "Viña del Mar", "property_type": "Casa", "source_portal": "PROCASA"},
    })
    profile, _ = build_profile("departamento venta vista playa", {}, search_facets)
    assert profile["required_features"] == ["vista al mar/playa"]
    assert profile["match_scope"]["commune"] is False
    assert profile["match_scope"]["property_type"] is True

    unknown = request_match_metrics(profile, {
        "operation": "VENTA", "commune": "Ñuñoa", "property_type": "Departamento",
        "description": "Vista despejada y luminosa",
    })
    explicit = request_match_metrics(profile, {
        "operation": "VENTA", "commune": "Ñuñoa", "property_type": "Departamento",
        "image_captions": ["Vista panorámica hacia la playa"], "image_captions_verified": True,
    })
    assert unknown == {"match_percent": 67, "match_confirmed": 2, "match_total": 3,
                       "match_unknown": ["vista al mar/playa"]}
    assert explicit == {"match_percent": 100, "match_confirmed": 3, "match_total": 3,
                        "match_unknown": []}


def test_listing_text_claim_does_not_count_as_visual_evidence_for_sea_view():
    facets_data = catalog_facets({
        "nunoa": {"commune": "Ñuñoa", "property_type": "Departamento", "source_portal": "PROCASA"},
        "vina": {"commune": "Viña del Mar", "property_type": "Casa", "source_portal": "PROCASA"},
    })
    profile, _ = build_profile("departamento venta vista playa", {}, facets_data)
    claimed = request_match_metrics(profile, {
        "operation": "VENTA", "commune": "Ñuñoa", "property_type": "Departamento",
        "description": "Vista panorámica hacia la playa",
    })
    assert claimed == {"match_percent": 67, "match_confirmed": 2, "match_total": 3,
                       "match_unknown": ["vista al mar/playa"]}

    candidate = {"listing_key": "claim-only", "operation": "VENTA", "commune": "Ñuñoa",
                 "property_type": "Departamento", "description": "Vista panorámica hacia la playa",
                 "source_type": "PROCASA", "source_portal": "PROCASA"}
    result = LocalPropertyIndex([candidate]).search(profile, now=datetime(2026, 11, 27, tzinfo=timezone.utc))
    result.update({"elapsed_ms": 1, "catalog_sha256": "fixture", "as_of": "2026-11-27T00:00:00+00:00"})
    explained = explain_cards(result, {"claim-only": candidate}, profile)
    assert explained["compatible_count"] == 0
    assert any("falta evidencia visual" in reason for reason in explained["review"][0]["coincidencias"])


def test_named_school_is_not_misread_as_a_second_commune_filter():
    search_facets = catalog_facets({
        "providencia": {"commune": "Providencia", "property_type": "DEPARTAMENTO", "source_portal": "PROCASA"},
        "san-ignacio": {"commune": "San Ignacio", "property_type": "DEPARTAMENTO", "source_portal": "PROCASA"},
    })
    parsed = parse_natural_query("departamento en venta en Providencia, cerca del Colegio San Ignacio", search_facets)
    assert parsed["comunas"] == ["Providencia"]
    assert parsed["required_features"] == ["cercanía a colegio: san ignacio"]


def test_property_type_parser_prefers_exact_catalog_type_over_compound_variants():
    search_facets = catalog_facets({
        "house": {"commune": "Maipú", "property_type": "Casa", "source_portal": "PROCASA"},
        "house-parcel": {"commune": "Maipú", "property_type": "Casa / Parcela", "source_portal": "PROCASA"},
        "office": {"commune": "Las Condes", "property_type": "Oficina", "source_portal": "PROCASA"},
        "office-local": {"commune": "Las Condes", "property_type": "Oficina / Local Comercial", "source_portal": "PROCASA"},
    })
    assert parse_natural_query("casa en venta en Maipú", search_facets)["property_types"] == ["Casa"]
    assert parse_natural_query("oficina en arriendo en Las Condes", search_facets)["property_types"] == ["Oficina"]


def test_unconfirmed_metro_requirement_is_labeled_as_pending_not_a_match():
    result = classify_result({"review_reasons": ["UNKNOWN_REQUIRED_FEATURE_CERCANIA_AL_METRO"]}, False)
    assert result["ajuste"] == "Datos obligatorios pendientes"
    assert result["motivos"] == ["La ficha no confirma cercanía al metro"]


@pytest.mark.parametrize(("reason", "expected"), [
    ("UNKNOWN_REQUIRED_FEATURE_CERCANIA_A_COLEGIO", "La ficha no confirma cercanía a un colegio"),
    ("UNKNOWN_REQUIRED_FEATURE_CERCANIA_A_COLEGIO_SAN_IGNACIO", "La ficha no confirma cercanía al colegio indicado"),
    ("UNKNOWN_REQUIRED_FEATURE_CERCANIA_A_PLAZA", "La ficha no confirma cercanía a una plaza"),
    ("UNKNOWN_REQUIRED_FEATURE_SECTOR_TRANQUILO", "La ficha no confirma un entorno tranquilo"),
])
def test_unconfirmed_common_requirements_are_labeled_as_pending(reason, expected):
    result = classify_result({"review_reasons": [reason]}, False)
    assert result["ajuste"] == "Datos obligatorios pendientes"
    assert result["motivos"] == [expected]


def test_spatial_match_explanation_does_not_claim_coordinate_verification():
    from chatbot.local_property_search import LocalPropertyIndex
    candidate = {**ROWS["listing-1"], "listing_key": "near-plaza", "operation": "VENTA",
                 "source_type": "PROCASA", "source_portal": "PROCASA",
                 "property_type": "DEPARTAMENTO", "commune": "Las Condes", "price_clp": 250_000_000,
                 "price_currency": "CLP", "price_uf": None,
                 "price_valid": True, "published": True, "operational_state": "ACTIVE",
                 "internal_available": True, "internal_availability_state": "AVAILABLE_PER_PROP360",
                 "source_update_fresh": True, "source_updated_at": "2026-11-27T00:00:00+00:00",
                 "last_price_verified_at": datetime(2026, 11, 27, tzinfo=timezone.utc),
                 "description": "A una cuadra de la plaza"}
    profile = {"operation": "venta", "comunas": ["Las Condes"], "property_types": ["DEPARTAMENTO"],
               "max_price_clp": 300_000_000, "minimum_attributes": {"bedrooms": 2},
               "required_features": ["cercanía a plaza"]}
    result = LocalPropertyIndex([candidate]).search(profile, now=datetime(2026, 11, 27, tzinfo=timezone.utc))
    result.update({"elapsed_ms": 0, "catalog_sha256": "fixture", "as_of": "2026-11-27T00:00:00+00:00"})
    result.setdefault("mode", "bm25")
    result.setdefault("reranked", False)
    explained = explain_cards(result, {"near-plaza": candidate}, profile)
    assert explained["compatible_count"] == 1, explained["review"][0].get("review_reasons")
    assert any("La ficha declara cercanía a una plaza" in item
               and "distancia no validada por coordenadas" in item
               for item in explained["compatible"][0]["coincidencias"])


def test_end_to_end_parser_hard_filters_and_semantic_ranking_are_separate():
    class Vector:
        def __matmul__(self, other):
            return 0.95

    class Embedder:
        def encode(self, texts):
            return [Vector() for _ in texts]

    class Reranker:
        def score(self, query, texts):
            return [10_000 if "luminoso" in text else 0 for text in texts]

    common = {"source_type": "PROCASA", "source_portal": "PROCASA", "operation": "VENTA",
        "property_type": "DEPARTAMENTO", "commune": "Ñuñoa", "price_clp": 140_000_000,
        "price_valid": True, "published": True, "operational_state": "ACTIVE",
        "internal_available": True, "internal_availability_state": "AVAILABLE_PER_PROP360",
        "source_update_fresh": True, "source_updated_at": "2026-11-27T00:00:00+00:00",
        "attributes": {"bedrooms": 2, "bathrooms": 2}}
    fixtures = {
        "close-luminous": {**common, "description": "A pasos del metro; luminoso y despejado"},
        "close": {**common, "description": "Cerca del metro"},
        "unknown-luminous": {**common, "description": "Luminoso y despejado, barrio residencial"},
        "wrong-operation": {**common, "operation": "ARRIENDO", "description": "A pasos del metro, luminoso"},
        "wrong-commune": {**common, "commune": "Macul", "description": "A pasos del metro, luminoso"},
        "wrong-type": {**common, "property_type": "CASA", "description": "A pasos del metro, luminoso"},
        "over-budget": {**common, "price_clp": 160_000_000, "description": "A pasos del metro, luminoso"},
        "too-small": {**common, "attributes": {"bedrooms": 1, "bathrooms": 2}, "description": "A pasos del metro, luminoso"},
        "too-few-bathrooms": {**common, "attributes": {"bedrooms": 2, "bathrooms": 1}, "description": "A pasos del metro, luminoso"},
    }
    rows = [{"listing_key": key, **value} for key, value in fixtures.items()]
    query = "departamento en venta en Ñuñoa cerca del metro, 2 dormitorios y 2 baños, hasta $150.000.000, luminoso"
    profile, parsed = build_profile(query, {}, catalog_facets({r["listing_key"]: r for r in rows}))
    assert profile["operation"] == "venta"
    assert profile["comunas"] == ["Ñuñoa"]
    assert profile["property_types"] == ["DEPARTAMENTO"]
    assert profile["max_price_clp"] == 150_000_000
    assert profile["minimum_attributes"] == {"bedrooms": 2, "bathrooms": 2}
    assert profile["required_features"] == ["cercanía al metro"]

    result = LocalPropertyIndex(rows, Embedder(), reranker=Reranker()).search(
        profile, now=datetime(2026, 11, 27, tzinfo=timezone.utc))
    assert result["mode"] == "hybrid" and result["reranked"] is True
    assert {item["listing_key"] for item in result["compatible"]} == {"close-luminous", "close"}
    assert [item["listing_key"] for item in result["compatible"]][0] == "close-luminous"
    assert [item["listing_key"] for item in result["review"]] == ["unknown-luminous"]
    assert result["excluded"] == {"OPERATION": 1, "COMMUNE": 1, "TYPE": 1, "OVER_BUDGET": 1,
                                   "MINIMUM_BEDROOMS": 1, "MINIMUM_BATHROOMS": 1}
    assert "UNKNOWN_REQUIRED_FEATURE_CERCANIA_AL_METRO" in result["review"][0]["review_reasons"]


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


def test_api_local_search_history_export_static_assets_and_origin_guard(tmp_path, monkeypatch):
    from chatbot.local_property_verifier import LocalAnnouncementVerifier
    monkeypatch.setattr(LocalAnnouncementVerifier, "verify", lambda self, row: {
        "status": "CURRENT", "checked_at": datetime.now(timezone.utc).isoformat(), "identity_verified": True,
        "price_status": "PRICE_MATCH", "price_value": 5800, "price_currency": "UF",
        "final_url": row["canonical_url"], "photos": ["https://images.example.cl/1.jpg"],
        "source_portal": "Yapo", "detail": "fixture: anuncio coincidente",
    })
    app = create_app(FakeEngine(), tmp_path / "history.sqlite", testing=True)
    app.state.runtime._gpu_status = lambda: None
    with TestClient(app) as client:
        load_jobs = [job["job_id"] for job in app.state.runtime.jobs.values() if job["kind"] == "load"]
        assert len(load_jobs) == 1
        for _ in range(50):
            status = client.get("/api/status").json()
            load_job = client.get(f"/api/jobs/{load_jobs[0]}").json()
            if status["ready"] and load_job["status"] == "done":
                break
            time.sleep(.01)
        assert status["ready"] is True and load_job["status"] == "done", load_job
        assert status["offline_mode"] is True
        assert status["mongo"] == "sin conexión"
        assert status["models_loaded"] is True
        assert status["model_component_loads"] == 2
        assert status["index_build_count"] == 1
        assert client.get("/").status_code == 200
        assert "<html" in client.get("/").text
        assert client.get("/assets/result-view.js").status_code == 200
        assert 'id="result-sort"' in client.get("/").text
        app_js = client.get("/assets/app.js")
        assert app_js.status_code == 200
        assert 'filterTab: "all"' in app_js.text
        assert "Sin evidencia en la ficha:" in app_js.text
        assert "evidencia completa en ficha" in app_js.text
        assert 'value="50" selected' in client.get("/").text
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
        assert result["results"][0]["grupo"] == "compatible"
        assert result["results"][0]["estado"] == "Publicación verificada"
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


def _wait_for_startup(client, runtime):
    load_jobs = [job["job_id"] for job in runtime.jobs.values() if job["kind"] == "load"]
    assert len(load_jobs) == 1
    for _ in range(100):
        status = client.get("/api/status").json()
        job = client.get(f"/api/jobs/{load_jobs[0]}").json()
        if status["ready"] and job["status"] == "done":
            return status, job
        time.sleep(.01)
    raise AssertionError({"status": status, "job": job})


def test_application_start_syncs_prop360_readonly_before_loading_catalog(tmp_path, monkeypatch):
    from chatbot import local_procasa_catalog
    events = []
    report = {"state": "COMPLETED", "read_count": 2, "new_properties": 1,
              "updated_properties": 1, "conflicts": 0}
    def readonly_sync(path, **kwargs):
        events.append(("sync", str(path), kwargs.get("uf_conversion")))
        return report
    monkeypatch.setattr(local_procasa_catalog, "sync_from_mongo", readonly_sync)
    monkeypatch.setenv("MONGODB_READONLY_URI", "mongodb://readonly-test-placeholder")
    monkeypatch.setenv("MONGO_URI", "mongodb://admin-must-not-be-used")
    engine = FakeEngine()
    engine.args.catalog = tmp_path / "catalog_operativo.db"
    engine.args.procasa_sync_on_start = True
    original_reload = engine.reload
    def ordered_reload(progress=None):
        events.append(("load",))
        return original_reload(progress)
    engine.reload = ordered_reload
    app = create_app(engine, tmp_path / "history.sqlite", testing=True)
    app.state.runtime._gpu_status = lambda: None
    with TestClient(app) as client:
        status, job = _wait_for_startup(client, app.state.runtime)
        assert [item[0] for item in events] == ["sync", "load"]
        assert status["ready"] is True
        assert status["catalog_sync_state"] == "SYNCED"
        assert status["catalog_sync_warning"] is None
        assert status["catalog_sync_report"] == report
        assert status["procasa_sync_on_start"] is True
        assert job["status"] == "done"


def test_startup_without_any_mongo_uri_loads_local_catalog_and_shows_warning(tmp_path, monkeypatch):
    from chatbot import local_procasa_catalog
    monkeypatch.delenv("MONGODB_READONLY_URI", raising=False)
    monkeypatch.delenv("MONGO_URI", raising=False)
    monkeypatch.delenv("MONGODB_URI", raising=False)
    monkeypatch.setenv("PROCASA_MONGO_ENV_FILE", str(tmp_path / "missing.env"))
    def forbidden_sync(*args, **kwargs):
        raise AssertionError("No debe llamar a Mongo sin conexión configurada")
    monkeypatch.setattr(local_procasa_catalog, "sync_from_mongo", forbidden_sync)
    engine = FakeEngine()
    engine.args.catalog = tmp_path / "catalog_operativo.db"
    engine.args.procasa_sync_on_start = True
    app = create_app(engine, tmp_path / "history.sqlite", testing=True)
    app.state.runtime._gpu_status = lambda: None
    with TestClient(app) as client:
        status, job = _wait_for_startup(client, app.state.runtime)
        assert status["ready"] is True
        assert status["catalog_sync_state"] == "NOT_CONFIGURED"
        assert "No hay conexión MongoDB" in status["catalog_sync_warning"]
        assert status["models_loaded"] is True
        assert job["status"] == "done"


def test_startup_sync_failure_is_visible_and_uses_existing_sqlite_snapshot(tmp_path, monkeypatch):
    from chatbot import local_procasa_catalog
    monkeypatch.setenv("MONGODB_READONLY_URI", "mongodb://readonly-test-placeholder")
    monkeypatch.setattr(local_procasa_catalog, "sync_from_mongo",
                        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("timeout de lectura")))
    engine = FakeEngine()
    engine.args.catalog = tmp_path / "catalog_operativo.db"
    engine.args.procasa_sync_on_start = True
    app = create_app(engine, tmp_path / "history.sqlite", testing=True)
    app.state.runtime._gpu_status = lambda: None
    with TestClient(app) as client:
        status, job = _wait_for_startup(client, app.state.runtime)
        assert status["ready"] is True
        assert status["catalog_sync_state"] == "FAILED"
        assert "timeout de lectura" in status["catalog_sync_warning"]
        assert status["rows"] == len(ROWS)
        assert job["status"] == "done"


def test_procasa_sync_requires_sqlite_path_and_accepts_existing_mongo_uri(tmp_path, monkeypatch):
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
        assert client.get("/api/status").json()["procasa_readonly_sync_configured"] is True

    catalog_db = tmp_path / "catalog_operativo.db"
    engine = FakeEngine()
    engine.args.catalog = catalog_db
    from chatbot import local_procasa_catalog
    monkeypatch.setattr(local_procasa_catalog, "sync_from_mongo",
                        lambda *args, **kwargs: {"read_count": 2, "new_properties": 2,
                                                  "updated_properties": 0, "conflicts": 0})
    monkeypatch.delenv("MONGODB_READONLY_URI", raising=False)
    monkeypatch.setenv("PROCASA_MONGO_ENV_FILE", str(tmp_path / "missing.env"))
    app = create_app(engine, tmp_path / "history-with-sync.sqlite", testing=True)
    with TestClient(app) as client:
        for _ in range(100):
            status = client.get("/api/status").json()
            if status["ready"] and status["active_jobs"] == 0:
                break
            time.sleep(.01)
        assert status["ready"] is True, status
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


@pytest.mark.parametrize(("query", "key", "value"), [
    ("departamento venta hasta UF 6.000", "max_price_uf", 6000),
    ("departamento venta presupuesto de UF 2.500", "max_price_uf", 2500),
    ("departamento venta desde UF 3.000", "min_price_uf", 3000),
    ("departamento venta hasta 6.000 UF", "max_price_uf", 6000),
    ("casa venta hasta $150 millones", "max_price_clp", 150000000),
])
def test_chilean_budget_currency_prefix_and_suffix(query, key, value):
    profile, parsed = build_profile(query, {}, facets())
    assert parsed[key] == value
    assert profile[key] == value


def test_optional_parking_is_not_a_hard_minimum():
    profile, _ = build_profile("departamento venta, idealmente con estacionamiento", {}, facets())
    assert "parking" not in profile["minimum_attributes"]
    assert profile["preferred_features"] == ["estacionamiento"]


def test_parser_handles_shorthand_surface_and_millions():
    profile, _ = build_profile("dpto venta 2D 2B, desde 70 m2 utiles, hasta 150 MM", {}, facets())
    assert profile["property_types"] == ["DEPARTAMENTO"]
    assert profile["minimum_attributes"] == {"bedrooms": 2, "bathrooms": 2, "usable_surface_m2": 70}
    assert profile["max_price_clp"] == 150_000_000


def test_parser_does_not_confuse_surface_and_price():
    profile, _ = build_profile("casa venta hasta 80 m2 utiles", {}, facets())
    assert profile["maximum_attributes"] == {"usable_surface_m2": 80}
    assert profile["max_price_clp"] == 100_000_000_000


def test_parser_explicit_maximum_and_exact_counts():
    profile, _ = build_profile("casa venta hasta 3 dormitorios, exactamente 2 baños", {}, facets())
    assert profile["minimum_attributes"] == {"bathrooms": 2}
    assert profile["maximum_attributes"] == {"bedrooms": 3, "bathrooms": 2}


def test_parser_aliases_and_negation_scope():
    parsed = parse_natural_query("casa venta sin piscina y con terrazas y cocina integrada", facets())
    assert parsed["excluded_features"] == ["piscina"]
    assert set(parsed["required_features"]) == {"terraza", "cocina americana"}


def test_parser_preference_scope_does_not_leak_across_clauses():
    parsed = parse_natural_query("casa venta idealmente terraza, con patio", facets())
    assert parsed["preferred_features"] == ["terraza"]
    assert parsed["required_features"] == ["patio"]


@pytest.mark.parametrize(("query", "budget"), [
    ("casa venta hasta 3 dormitorios, hasta 150 MM", 150_000_000),
    ("casa venta hasta 80 m2 utiles, hasta 120 millones", 120_000_000),
    ("casa venta 97 MM", 97_000_000),
    ("casa venta hasta 150 millones, tope 120 millones", 120_000_000),
])
def test_budget_is_not_lost_after_attribute_bounds(query, budget):
    profile, _ = build_profile(query, {}, facets())
    assert profile["max_price_clp"] == budget


def test_uf_range_must_be_consistent():
    with pytest.raises(ValueError):
        build_profile("casa venta desde UF 6000 hasta UF 5000", {}, facets())


def test_match_breakdown_separates_preferences():
    profile, _ = build_profile("departamento venta Las Condes, idealmente con terraza", {}, facets())
    sample = {**ROWS["listing-1"], "features": {"terraza": False}}
    metrics = request_match_metrics(profile, sample, include_breakdown=True)
    assert metrics["match_required_confirmed"] == metrics["match_required_total"]
    assert metrics["match_preferred_total"] == 1
    assert metrics["match_preferred_confirmed"] == 0
    assert metrics["match_percent"] < 100


@pytest.mark.parametrize(("query", "expected"), [
    ("casa venta cerca del metro y del mall, con sol de mañana", ["cercanía al metro", "cercanía a mall", "sol de mañana"]),
    ("casa venta cerca de colegios y centros comerciales, que haya silencio", ["cercanía a colegio", "cercanía a mall", "sector tranquilo"]),
    ("departamento venta vista al mar", ["vista al mar/playa"]),
    ("casa venta con jardín soleado", ["jardín soleado"]),
])
def test_semantic_request_examples_are_explicitly_retained(query, expected):
    parsed = parse_natural_query(query, facets())
    assert set(expected) <= set(parsed.get("required_features", []))


def test_operational_catalog_requires_recent_successful_sync():
    from chatbot.local_property_search_web import _catalog_snapshot_freshness
    now = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
    engine = FakeEngine()
    engine.args.operational_search = True
    engine.catalog_report = {"last_successful_sync_at": (now - timedelta(hours=96.7)).isoformat()}
    result = _catalog_snapshot_freshness(engine, now)
    assert result["enforced"] is True
    assert result["state"] == "STALE"
    assert result["age_hours"] == pytest.approx(96.7)
    engine.catalog_report["last_successful_sync_at"] = (now - timedelta(hours=1)).isoformat()
    assert _catalog_snapshot_freshness(engine, now)["state"] == "FRESH"
    for invalid in (None, "invalid", "2026-12-01T14:00:00", (now + timedelta(hours=1)).isoformat()):
        engine.catalog_report["last_successful_sync_at"] = invalid
        assert _catalog_snapshot_freshness(engine, now)["state"] == "UNKNOWN"


@pytest.mark.parametrize("status,age,expected", [
    ("CURRENT", 1, True), ("LINK_MODIFIED", 2, True),
    ("CURRENT", 25, False), ("CURRENT", -1, False),
    ("BLOCKED", 1, False), ("CONNECTION_ERROR", 1, False),
    ("REMOVED", 1, False),
])
def test_external_verification_cannot_promote_stale_or_failed_check(status, age, expected):
    from chatbot.local_property_search_web import _current_external_verification, _commercially_verified
    now = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
    original = {"status": status, "identity_verified": True, "price_status": "PRICE_MATCH",
                "checked_at": (now - timedelta(hours=age)).isoformat()}
    checked = _current_external_verification(original, now=now, ttl_hours=24)
    assert checked["verification_fresh"] is expected
    assert checked["identity_verified"] is expected
    assert original["identity_verified"] is True
    assert _commercially_verified({"source_type": "EXTERNAL",
                                   "review_reasons": ["EXTERNAL_HUMAN_VERIFICATION"]},
                                  checked, True, True) is expected


def test_stale_internal_catalog_never_offered_even_if_prop360_marked_available():
    from chatbot.local_property_search_web import _commercially_verified
    candidate = {"source_type": "PROCASA", "internal_available": True,
                 "internal_availability_state": "AVAILABLE_PER_PROP360",
                 "source_update_fresh": False, "review_reasons": ["CATALOG_SNAPSHOT_STALE"]}
    verification = {"status": "CURRENT", "identity_verified": True}
    assert _commercially_verified(candidate, verification, True, True) is False
    assert "no ofrecer" in classify_result(candidate, False)["estado"]


@pytest.mark.parametrize("age,expected", [(1, "compatible"), (96.7, "review"), (None, "review")])
def test_web_search_downgrades_stale_procasa_catalog_without_changing_match(age, expected, tmp_path, monkeypatch):
    from chatbot.local_property_search_web import SearchRuntime
    from chatbot.local_property_verifier import LocalAnnouncementVerifier
    now = datetime.now(timezone.utc)
    row = {**ROWS["listing-1"], "source_type": "PROCASA", "source_portal": "PROCASA",
           "procasa_office": "Sucre", "price_currency": "CLP", "price_uf": None,
           "price_valid": True, "internal_available": True, "source_update_fresh": True,
           "internal_availability_state": "AVAILABLE_PER_PROP360", "operational_state": "ACTIVE"}
    engine = FakeEngine()
    engine.rows = {row["listing_key"]: row}
    engine.args.operational_search = True
    engine.catalog_report = {"last_successful_sync_at": (now - timedelta(hours=age)).isoformat() if age is not None else None}
    def search_many(profiles, limit):
        raw = LocalPropertyIndex([row]).search(profiles[0], limit=limit)
        return [{**raw, "results": result_rows(raw, engine.rows), "elapsed_ms": 1,
                 "catalog_sha256": "fixture", "as_of": now.isoformat()}]
    engine.search_many = search_many
    monkeypatch.setattr(LocalAnnouncementVerifier, "cached_status", lambda self, row: {
        "status": "BLOCKED", "source_portal": "PROCASA", "detail": "fixture: portal público bloqueado"})
    runtime = SearchRuntime(engine, tmp_path / "history.sqlite")
    runtime.status["ready"] = True
    profile = {"query": "departamento venta Las Condes", "operation": "venta",
               "comunas": ["Las Condes"], "property_types": ["DEPARTAMENTO"],
               "max_price_clp": 300_000_000}
    try:
        result = runtime._search(profile, 5, lambda *args: None)
        assert len(result["results"]) == 1
        card = result["results"][0]
        assert card["grupo"] == expected
        assert card["commercially_verified"] is (expected == "compatible")
        assert card["availability_basis"] == "PROP360"
        assert card["ad_status"] == "BLOCKED"
        if expected == "review":
            assert any(reason.startswith("CATALOG_SNAPSHOT_") for reason in card["review_reasons"])
            assert card["source_update_fresh"] is False
    finally:
        runtime.executor.shutdown(wait=True)


def test_application_start_accepts_existing_project_uri(tmp_path, monkeypatch):
    from chatbot import local_procasa_catalog
    monkeypatch.delenv("MONGODB_READONLY_URI", raising=False)
    monkeypatch.setenv("MONGO_URI", "mongodb://existing-project-placeholder")
    monkeypatch.setenv("PROCASA_MONGO_ENV_FILE", str(tmp_path / "missing.env"))
    calls = []
    def sync(path, **kwargs):
        calls.append(path)
        return {"read_count": 1}
    monkeypatch.setattr(local_procasa_catalog, "sync_from_mongo", sync)
    engine = FakeEngine()
    engine.args.catalog = tmp_path / "catalog_operativo.db"
    engine.args.procasa_sync_on_start = True
    app = create_app(engine, tmp_path / "history-existing.sqlite", testing=True)
    app.state.runtime._gpu_status = lambda: None
    with TestClient(app) as client:
        status, _ = _wait_for_startup(client, app.state.runtime)
        assert status["catalog_sync_state"] == "SYNCED"
        assert calls == [engine.args.catalog]
