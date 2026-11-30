from datetime import datetime, timezone
import pytest
from chatbot.local_property_search import LocalPropertyIndex, normalized_price_clp, property_text

NOW = datetime(2026, 11, 26, tzinfo=timezone.utc)
PROFILE = {"operation": "VENTA", "comunas": ["Maipú"], "property_types": ["CASA"], "max_price_clp": 100_000_000, "query": "patio amplio", "minimum_attributes": {"bedrooms": 3}}

def row(key, **kwargs):
    return dict({"listing_key": key, "source_type": "PROCASA", "operation": "VENTA",
        "commune": "Maipu", "property_type": "CASA", "price_clp": 95_000_000,
        "price_valid": True, "published": True, "operational_state": "ACTIVE",
        "internal_available": True, "internal_availability_state": "AVAILABLE_PER_PROP360",
        "source_update_fresh": True, "source_updated_at": NOW.isoformat(),
        "last_price_verified_at": NOW, "last_availability_verified_at": NOW,
        "attributes": {"bedrooms": 3}, "description": "casa"}, **kwargs)

def test_full_catalog_not_cheapest_hundred():
    rows = [row(str(i), price_clp=80_000_000) for i in range(150)]
    rows.append(row("best", description="patio amplio"))
    result = LocalPropertyIndex(rows).search(PROFILE, limit=1, now=NOW)
    assert result["scanned"] == 151
    assert result["compatible"][0]["listing_key"] == "best"

def test_hard_filters_and_unknowns():
    rows = [row("expensive", price_clp=101_000_000, description="patio amplio"),
            row("small", attributes={"bedrooms": 2}), row("unknown", attributes={}),
            row("external", source_type="EXTERNAL"), row("broker", classification_state="CORREDOR_SEGURO"),
            row("good")]
    r = LocalPropertyIndex(rows).search(PROFILE, now=NOW)
    assert r["compatible_count"] == 2
    assert r["review_count"] == 2
    assert r["excluded"] == {"OVER_BUDGET": 1, "MINIMUM_BEDROOMS": 1}


def test_external_with_unknown_publication_stays_in_review():
    external = row("external", source_type="EXTERNAL", published=None, operational_state="UNKNOWN")
    result = LocalPropertyIndex([external]).search(PROFILE, now=NOW)
    assert result["compatible_count"] == 0
    assert result["review_count"] == 1
    assert result["excluded"] == {}
    assert "PUBLICATION_STATUS_UNKNOWN" in result["review"][0]["review_reasons"]
    assert "EXTERNAL_HUMAN_VERIFICATION" in result["review"][0]["review_reasons"]


def test_missing_commune_stays_in_review_without_inventing_location():
    result = LocalPropertyIndex([row("no-commune", commune="")]).search(PROFILE, now=NOW)
    assert result["compatible_count"] == 0
    assert result["review_count"] == 1
    assert result["review"][0]["listing_key"] == "no-commune"
    assert "COMMUNE_UNKNOWN" in result["review"][0]["review_reasons"]
    assert result["excluded"] == {}


def test_known_over_budget_price_is_excluded_even_when_unverified_or_stale():
    unverified = row("unverified", price_clp=200_000_000, price_valid=False,
                     last_price_verified_at=None)
    stale = row("stale", price_clp=200_000_000,
                last_price_verified_at=NOW.replace(day=23))
    result = LocalPropertyIndex([unverified, stale]).search(PROFILE, now=NOW)
    assert result["compatible_count"] == 0
    assert result["review_count"] == 0
    assert result["excluded"] == {"OVER_BUDGET": 2}


def test_structured_features_and_negations_are_hard_requirements():
    profile = {**PROFILE, "required_features": ["patio"], "excluded_features": ["piscina"]}
    rows = [row("match", description="patio amplio y sin piscina"),
            row("pool", description="patio amplio con piscina temperada"),
            row("unknown", description="terraza y vista despejada")]
    result = LocalPropertyIndex(rows).search(profile, now=NOW)
    assert result["compatible_count"] == 1
    assert result["compatible"][0]["listing_key"] == "match"
    assert result["review_count"] == 1
    assert result["review"][0]["listing_key"] == "unknown"
    assert result["excluded"] == {"FORBIDDEN_FEATURE_PISCINA": 1}


@pytest.mark.parametrize(("description", "expected"), [
    ("Departamento a pasos del metro", "compatible"),
    ("Cercano a la estación de metro", "compatible"),
    ("Metro a pocos pasos", "compatible"),
    ("A una cuadra del metro", "compatible"),
    ("A 5 minutos caminando de la estación de metro", "compatible"),
    ("Tiene estación de metro en el sector", "review"),
    ("Cerca de supermercados; estación Metro Los Leones", "review"),
    ("Lejos del metro", "excluded"),
    ("No está cerca del metro", "excluded"),
    ("Sin metro cerca", "excluded"),
])
def test_metro_proximity_requires_explicit_positive_evidence(description, expected):
    profile = {**PROFILE, "required_features": ["cercanía al metro"]}
    result = LocalPropertyIndex([row("candidate", description=description)]).search(profile, now=NOW)
    assert len(result["compatible"]) == (expected == "compatible")
    assert len(result["review"]) == (expected == "review")
    assert sum(result["excluded"].values()) == (expected == "excluded")
    if expected == "review":
        assert "UNKNOWN_REQUIRED_FEATURE_CERCANIA_AL_METRO" in result["review"][0]["review_reasons"]


@pytest.mark.parametrize(("features", "expected"), [
    ({"near_metro": True}, "compatible"),
    ({"near_metro": "yes"}, "compatible"),
    ({"near_metro": 0}, "excluded"),
    ({"cercania_al_metro": False}, "excluded"),
    ({"metro": True}, "review"),
    (["near_metro"], "compatible"),
])
def test_metro_proximity_uses_only_explicit_structured_keys(features, expected):
    profile = {**PROFILE, "required_features": ["cercanía al metro"]}
    result = LocalPropertyIndex([row("candidate", features=features)]).search(profile, now=NOW)
    assert len(result["compatible"]) == (expected == "compatible")
    assert len(result["review"]) == (expected == "review")
    assert sum(result["excluded"].values()) == (expected == "excluded")


def test_generic_metro_feature_does_not_accept_a_bare_station_mention():
    profile = {**PROFILE, "required_features": ["metro"]}
    result = LocalPropertyIndex([row("candidate", description="Metro Los Leones en el sector")]).search(profile, now=NOW)
    assert result["compatible_count"] == 0
    assert result["review_count"] == 1
    assert "UNKNOWN_REQUIRED_FEATURE_METRO" in result["review"][0]["review_reasons"]


def test_hybrid_semantic_ranking_cannot_turn_unknown_metro_proximity_into_a_match():
    class Vector:
        def __matmul__(self, other):
            return 0.99

    class Embedder:
        def encode(self, texts):
            return [Vector() for _ in texts]

    class Reranker:
        def score(self, query, texts):
            assert all("fuera de presupuesto" not in text for text in texts)
            return [1000 if "metro no mencionado" in text else -1000 for text in texts]

    profile = {**PROFILE, "query": "departamento venta Ñuñoa cerca del metro", "required_features": ["cercanía al metro"]}
    rows = [row("claimed", description="A pasos del metro"),
            row("unknown", title="Metro no mencionado", description="Departamento luminoso"),
            row("far", description="Lejos del metro"),
            row("expensive", description="A pasos del metro", price_clp=200_000_000)]
    result = LocalPropertyIndex(rows, Embedder(), reranker=Reranker()).search(profile, now=NOW)
    assert result["mode"] == "hybrid" and result["reranked"] is True
    assert [item["listing_key"] for item in result["compatible"]] == ["claimed"]
    assert [item["listing_key"] for item in result["review"]] == ["unknown"]
    assert result["excluded"] == {
        "REQUIRED_FEATURE_CERCANIA_AL_METRO": 1,
        "OVER_BUDGET": 1,
    }


@pytest.mark.parametrize(("description", "expected"), [
    ("Vista panorámica hacia el mar", "review"),
    ("Vista despejada a la playa", "review"),
    ("Departamento con vista despejada", "review"),
    ("A pasos de la playa", "review"),
    ("Sin vista al mar", "excluded"),
])
def test_listing_copy_alone_cannot_confirm_a_sea_view_requirement(description, expected):
    profile = {**PROFILE, "required_features": ["vista al mar/playa"],
               "query": "departamento venta vista playa"}
    result = LocalPropertyIndex([row("candidate", description=description)]).search(profile, now=NOW)
    assert len(result["compatible"]) == (expected == "compatible")
    assert len(result["review"]) == (expected == "review")
    assert sum(result["excluded"].values()) == (expected == "excluded")
    if expected == "review":
        assert "UNKNOWN_REQUIRED_FEATURE_VISTA_AL_MAR_PLAYA" in result["review"][0]["review_reasons"]


def test_legacy_image_caption_and_global_verified_flag_cannot_confirm_a_sea_view():
    profile = {**PROFILE, "required_features": ["vista al mar/playa"]}
    candidate = row("captioned", description="Departamento luminoso",
                    image_captions=["Desde la terraza se ve el mar y la playa"],
                    image_captions_verified=True)
    result = LocalPropertyIndex([candidate]).search(profile, now=NOW)
    assert result["compatible_count"] == 0
    assert result["review_count"] == 1
    assert "mar y la playa" in property_text(candidate)


def test_per_photo_automatic_caption_is_a_review_hint_not_confirmation():
    profile = {**PROFILE, "required_features": ["vista al mar/playa"]}
    candidate = row("captioned", property_code="17392", description="Departamento luminoso",
                    image_captions=[{"text": "Desde la terraza se ve el mar y la playa",
                                     "image_id": "photo-1", "image_sha256": "a" * 64,
                                     "current_sha256": "a" * 64, "current": True,
                                     "property_code": "17392", "property_identity": "procasa:17392",
                                     "review_status": "AUTOMATIC"}],
                    image_evidence=[{"feature_key": "vista_mar", "value": True,
                                     "image_id": "photo-1", "image_sha256": "a" * 64,
                                     "current_sha256": "a" * 64, "current": True,
                                     "property_code": "17392", "property_identity": "procasa:17392",
                                     "review_status": "AUTOMATIC"}])
    result = LocalPropertyIndex([candidate]).search(profile, now=NOW)
    assert result["compatible_count"] == 0
    assert result["review_count"] == 1


def test_unverified_image_caption_is_suggestive_but_not_a_confirmed_sea_view():
    profile = {**PROFILE, "required_features": ["vista al mar/playa"]}
    candidate = row("unverified-caption", description="Departamento luminoso",
                    image_captions=["Vista panorámica hacia la playa"])
    result = LocalPropertyIndex([candidate]).search(profile, now=NOW)
    assert result["compatible_count"] == 0
    assert result["review_count"] == 1


def test_caption_and_listing_contradiction_keeps_sea_view_in_review():
    profile = {**PROFILE, "required_features": ["vista al mar/playa"]}
    candidate = row("conflict", property_code="17392", description="Sin vista al mar",
                    image_captions=[{"text": "Vista panorámica hacia la playa", "image_id": "photo-1",
                                     "image_sha256": "a" * 64, "current_sha256": "a" * 64,
                                     "current": True, "property_code": "17392",
                                     "property_identity": "procasa:17392", "review_status": "AUTOMATIC"}],
                    image_evidence=[{"feature_key": "vista_mar", "value": True,
                                     "image_id": "photo-1", "image_sha256": "a" * 64,
                                     "current_sha256": "a" * 64, "current": True,
                                     "property_code": "17392", "property_identity": "procasa:17392",
                                     "review_status": "AUTOMATIC"}])
    result = LocalPropertyIndex([candidate]).search(profile, now=NOW)
    assert result["compatible_count"] == 0
    assert result["review_count"] == 1


def test_only_exact_current_photo_evidence_reviewed_for_this_operation_can_confirm_a_view():
    profile = {**PROFILE, "required_features": ["vista al mar/playa"]}
    photo_evidence = {"feature_key": "vista_mar", "value": True,
                      "evidence_id": "manual-review-1", "image_id": "photo-1",
                      "image_sha256": "a" * 64, "current_sha256": "a" * 64,
                      "current": True, "property_code": "17392",
                      "property_identity": "procasa:17392", "listing_key": "sale-key",
                      "review_status": "CONFIRMED"}
    confirmed = row("sale-key", property_code="17392", description="Departamento luminoso",
                    image_evidence=[photo_evidence], visual_features_verified=False)
    result = LocalPropertyIndex([confirmed]).search(profile, now=NOW)
    assert result["compatible_count"] == 1

    stale = {**photo_evidence, "current_sha256": "b" * 64}
    wrong_operation = {**photo_evidence, "listing_key": "procasa:17392:arriendo"}
    for item in (stale, wrong_operation):
        candidate = {**confirmed, "listing_key": "sale-key", "image_evidence": [item]}
        pending = LocalPropertyIndex([candidate]).search(profile, now=NOW)
        assert pending["compatible_count"] == 0
        assert pending["review_count"] == 1


def test_architecture_variants_keep_mandatory_filters_in_front_of_visual_ranking():
    class Embedder:
        def encode(self, texts):
            import numpy as np
            return np.array([[1.0, 0.0] for _ in texts])

    class VisualRetriever:
        def rank(self, query, eligible_rows):
            assert "over-budget" not in {item["listing_key"] for item in eligible_rows}
            return {"visual-match": {"score": 0.99, "image_ids": ["photo-1"]},
                    "over-budget": {"score": 1.0, "image_ids": ["wrong-photo"]}}

    profile = {**PROFILE, "required_features": ["vista al mar/playa"], "query": "vista al mar"}
    rows = [row("visual-match", description="Departamento luminoso",
                image_captions=[{"text": "Vista panorámica al mar", "image_id": "photo-1",
                                 "image_sha256": "a" * 64, "current_sha256": "a" * 64,
                                 "current": True, "property_code": "17392",
                                 "property_identity": "procasa:17392", "review_status": "AUTOMATIC"}],
                property_code="17392", listing_identity="procasa:17392:VENTA"),
            row("over-budget", price_clp=101_000_000, description="Departamento luminoso")]
    variants = {
        "A": LocalPropertyIndex(rows, Embedder(), visual_text=False),
        "B": LocalPropertyIndex(rows, Embedder(), visual_text=True),
        "C": LocalPropertyIndex(rows, Embedder(), visual_retriever=VisualRetriever(), visual_text=False),
        "D": LocalPropertyIndex(rows, Embedder(), visual_retriever=VisualRetriever(), visual_text=True),
    }
    for label, index in variants.items():
        result = index.search(profile, now=NOW)
        keys = {item["listing_key"] for group in ("compatible", "review") for item in result[group]}
        assert "over-budget" not in keys, label
        assert result["excluded"]["OVER_BUDGET"] == 1
        assert result["review_count"] == 1
        assert result["mode"] == ("multimodal" if label in {"C", "D"} else "hybrid")


@pytest.mark.parametrize(("term", "description", "expected"), [
    ("cercanía a colegio", "A pasos del Colegio San Ignacio", "compatible"),
    ("cercanía a colegio", "Colegio en el sector", "review"),
    ("cercanía a colegio: san ignacio", "A pasos del Colegio San Ignacio", "compatible"),
    ("cercanía a colegio: san ignacio", "Cerca del Colegio San Pablo", "review"),
    ("cercanía a colegio: san ignacio", "A pasos del colegio, nombre no informado", "review"),
    ("cercanía a plaza", "A una cuadra de la plaza", "compatible"),
    ("cercanía a plaza", "Hay una plaza en la comuna", "review"),
    ("cercanía a plaza", "Lejos de la plaza", "excluded"),
    ("cercanía a parque", "Parque a pocos pasos", "compatible"),
    ("cercanía a supermercado", "Cerca del supermercado", "compatible"),
    ("cercanía a supermercado", "Cerca de farmacias, colegios y supermercados", "compatible"),
    ("cercanía a supermercado", "Cercano a comercios, restaurantes, supermercados", "compatible"),
    ("cercanía a supermercado", "Cerca de farmacias, pero lejos de supermercados", "excluded"),
    ("cercanía a supermercado", "Cerca de farmacias; supermercados en la comuna", "review"),
    ("cercanía a servicios de salud", "A pasos de una farmacia", "compatible"),
    ("sector tranquilo", "Barrio tranquilo y silencioso", "compatible"),
    ("sector tranquilo", "Sector no ruidoso", "compatible"),
    ("sector tranquilo", "Zona muy ruidosa", "excluded"),
    ("sector tranquilo", "Barrio residencial", "review"),
    ("cercanía a discotecas", "A pasos de una discoteca", "excluded"),
    ("cercanía a discotecas", "Lejos de discotecas", "compatible"),
    ("cercanía a barrio rojo", "Lejos del barrio rojo", "compatible"),
])
def test_common_location_and_neighborhood_requirements_need_explicit_evidence(term, description, expected):
    required = [] if term in {"cercanía a discotecas", "cercanía a barrio rojo"} else [term]
    excluded = [term] if term in {"cercanía a discotecas", "cercanía a barrio rojo"} else []
    result = LocalPropertyIndex([row("candidate", description=description)]).search(
        {**PROFILE, "required_features": required, "excluded_features": excluded}, now=NOW)
    assert len(result["compatible"]) == (expected == "compatible")
    assert len(result["review"]) == (expected == "review")
    assert sum(result["excluded"].values()) == (expected == "excluded")


def test_explicit_required_feature_evidence_ranks_ahead_of_unknown_within_same_source_group():
    class ReverseReranker:
        def score(self, query, texts):
            return [10.0 if "luminoso" in text else 0.0 for text in texts]

    profile = {**PROFILE, "query": "departamento venta Ñuñoa cerca supermercado",
               "comunas": ["Ñuñoa"], "property_types": ["DEPARTAMENTO"],
               "minimum_attributes": {}, "required_features": ["cercanía a supermercado"]}
    unknown = row("unknown", commune="Ñuñoa", property_type="DEPARTAMENTO",
                  description="Departamento luminoso; supermercados en la comuna",
                  source_update_fresh=False)
    explicit = row("explicit", commune="Ñuñoa", property_type="DEPARTAMENTO",
                   description="Cerca de farmacias, colegios y supermercados",
                   source_update_fresh=False)
    result = LocalPropertyIndex([unknown, explicit], reranker=ReverseReranker()).search(
        profile, limit=2, now=NOW)
    assert result["compatible_count"] == 0
    assert [item["listing_key"] for item in result["review"]] == ["explicit", "unknown"]
    assert result["review"][0]["feature_evidence_count"] == 1
    assert result["review"][1]["feature_evidence_count"] == 0


def test_named_school_structured_nearby_flag_does_not_prove_the_requested_school():
    result = LocalPropertyIndex([row("candidate", attributes={"near_school": True}, description="A pasos de un colegio")]).search(
        {**PROFILE, "required_features": ["cercanía a colegio: san ignacio"]}, now=NOW)
    assert result["compatible_count"] == 0
    assert result["review_count"] == 1


def test_high_semantic_and_reranker_scores_cannot_promote_unknown_place_or_ambience_evidence():
    class Vector:
        def __matmul__(self, other):
            return 0.99

    class Embedder:
        def encode(self, texts):
            return [Vector() for _ in texts]

    class Reranker:
        def score(self, query, texts):
            return [100_000 for _ in texts]

    profile = {**PROFILE, "query": "casa venta Maipú cerca de colegio y en sector tranquilo",
               "required_features": ["cercanía a colegio", "sector tranquilo"]}
    rows = [row("claimed", description="A pasos del Colegio San Ignacio, barrio tranquilo"),
            row("missing-school", description="Barrio tranquilo y silencioso"),
            row("missing-quiet", description="Cerca del Colegio San Ignacio"),
            row("wrong", description="Colegio del sector, ambiente ruidoso")]
    result = LocalPropertyIndex(rows, Embedder(), reranker=Reranker()).search(profile, now=NOW)
    assert result["mode"] == "hybrid" and result["reranked"] is True
    assert [item["listing_key"] for item in result["compatible"]] == ["claimed"]
    assert {item["listing_key"] for item in result["review"]} == {"missing-school", "missing-quiet"}
    assert result["excluded"] == {"REQUIRED_FEATURE_SECTOR_TRANQUILO": 1}


def test_text_indexing_and_results_redact_direct_contact_details():
    from chatbot.local_property_search import property_text
    row_with_contact = row("contact", title="Casa +56 9 1234 5678", description="Visitas: ventas@example.cl")
    assert "+56 9 1234 5678" not in property_text(row_with_contact)
    assert "ventas@example.cl" not in property_text(row_with_contact)
    result = LocalPropertyIndex([row_with_contact]).search(PROFILE, now=NOW)
    assert result["compatible"][0]["title"] == "Casa"


def test_nested_result_features_are_sanitized_and_attributes_are_whitelisted():
    item = row("safe-output", features={"detalle": "Contacto +56 9 1234 5678", "mail": "ventas@example.cl"})
    item["attributes"] = {"bedrooms": 3, "owner_email": "ventas@example.cl"}
    result = LocalPropertyIndex([item]).search(PROFILE, now=NOW)["compatible"][0]
    assert result["features"] == {"detalle": "Contacto"}
    assert result["attributes"] == {"bedrooms": 3}


def test_rental_budget():
    p = {**PROFILE, "operation": "ARRIENDO", "max_price_clp": 500_000}
    assert LocalPropertyIndex([row("r", operation="ARRIENDO", price_clp=490_000)]).search(p, now=NOW)["compatible_count"] == 1

def test_source_and_minimum_budget_filters_apply_to_all_known_prices():
    profile = {**PROFILE, "source_portals": ["Yapo"], "min_price_clp": 90_000_000}
    rows = [row("included", source_portal="Yapo", price_clp=95_000_000),
            row("other-source", source_portal="TocToc", price_clp=95_000_000),
            row("below-min", source_portal="Yapo", price_clp=80_000_000),
            row("unverified", source_portal="Yapo", price_clp=80_000_000, price_valid=False,
                last_price_verified_at=None)]
    result = LocalPropertyIndex(rows).search(profile, now=NOW)
    assert result["compatible_count"] == 1
    assert result["review"] == []
    assert result["excluded"] == {"SOURCE": 1, "UNDER_MINIMUM_PRICE": 2}


def test_source_groups_use_only_explicit_metadata_and_can_be_prioritized():
    from chatbot.local_property_search import property_source_group, SOURCE_PRIORITY_ORDER
    assert property_source_group(row("sucre", procasa_office="PROCASA SUCRE")) == "procasa_sucre"
    assert property_source_group(row("branch", procasa_office="PROCASA LAS CONDES")) == "procasa_other"
    assert property_source_group(row("unknown")) == "procasa_unknown_office"
    assert property_source_group(row("owner", source_type="EXTERNAL", advertiser_type="private_owner")) == "private_owner"
    assert property_source_group(row("broker", source_type="EXTERNAL", advertiser_type="agency")) == "other_broker"
    rows = [row("sucre", source_type="PROCASA", procasa_office="PROCASA SUCRE", description="patio amplio"),
            row("branch", source_type="PROCASA", procasa_office="PROCASA LAS CONDES", description="patio amplio")]
    profile = {**PROFILE, "source_order": ["procasa_other", *[x for x in SOURCE_PRIORITY_ORDER if x != "procasa_other"]]}
    result = LocalPropertyIndex(rows).search(profile, now=NOW, limit=2)
    assert [item["listing_key"] for item in result["compatible"]] == ["branch", "sucre"]
    selected = {**profile, "source_groups": ["procasa_sucre"]}
    result = LocalPropertyIndex(rows).search(selected, now=NOW, limit=2)
    assert [item["listing_key"] for item in result["compatible"]] == ["sucre"]


def test_deduplicate_only_when_stable_listing_identity_exists():
    from chatbot.local_property_search import deduplicate_property_rows
    first = row("a", source_type="EXTERNAL", source_portal="yapo",
                canonical_url="https://www.yapo.cl/venta/123456", photos=["https://img.example/a.jpg"])
    duplicate = row("b", source_type="EXTERNAL", source_portal="yapo",
                    canonical_url="https://www.yapo.cl/venta-republicada/123456")
    generic_a = row("generic-a", source_type="EXTERNAL", source_portal="yapo",
                    canonical_url="https://www.yapo.cl/buscar/casas")
    generic_b = row("generic-b", source_type="EXTERNAL", source_portal="yapo",
                    canonical_url="https://www.yapo.cl/buscar/casas")
    deduped = deduplicate_property_rows([first, duplicate, generic_a, generic_b])
    assert len(deduped) == 3
    identified = next(item for item in deduped if item["listing_key"] == "a")
    assert "https://www.yapo.cl/venta-republicada/123456" in identified["alternate_urls"]

def test_uf_price_uses_explicit_dated_conversion_rate_for_clp_filtering():
    converted = row("uf", price_clp=None, price_currency="UF", price_uf=2_500,
                    price_conversion_uf_clp=40_000, price_conversion_date="2026-11-26", price_valid=True)
    p = {**PROFILE, "max_price_clp": 100_000_000}
    result = LocalPropertyIndex([converted]).search(p, now=NOW)
    assert result["compatible_count"] == 1
    assert result["compatible"][0]["price_clp"] == 100_000_000
    assert normalized_price_clp({**converted, "price_currency":"UNKNOWN"}) is None

def test_invalid_budget_and_geography_review():
    index = LocalPropertyIndex([row("r")])
    with pytest.raises(ValueError):
        index.search({**PROFILE, "max_price_clp": 0}, now=NOW)
    assert index.search({**PROFILE, "location_targets": ["colegio"]}, now=NOW)["review_count"] == 1

def test_duplicate_keys_fail():
    with pytest.raises(ValueError):
        LocalPropertyIndex([row("r"), row("r")])

def test_dense_cannot_override_budget():
    class Vector:
        def __matmul__(self, other):
            return 0.9
    class Embedder:
        def encode(self, texts):
            return [Vector() for _ in texts]
    r = LocalPropertyIndex([row("good"), row("bad", price_clp=200_000_000)], Embedder()).search(PROFILE, now=NOW)
    assert r["mode"] == "hybrid"
    assert r["compatible_count"] == 1
    assert r["excluded"] == {"OVER_BUDGET": 1}


def test_reranker_cannot_promote_review_or_excluded():
    class Reranker:
        def score(self, query, texts):
            assert all("prohibido" not in t for t in texts)
            return [10 if "preferida" in t else 0 for t in texts]
    rows = [row("a", description="patio amplio"), row("b", description="preferida"),
            row("x", price_clp=200_000_000, description="prohibido"),
            row("y", source_type="EXTERNAL", description="preferida")]
    r = LocalPropertyIndex(rows, reranker=Reranker()).search(PROFILE, now=NOW)
    assert r["compatible"][0]["listing_key"] == "b"
    assert r["review"][0]["listing_key"] == "y"
    assert r["excluded"] == {"OVER_BUDGET": 1}

def test_verified_geography():
    target = {"verified": True, "latitude": -33.5, "longitude": -70.7, "radius_m": 1000}
    p = {**PROFILE, "verified_location": target}
    rows = [row("near", geo=target), row("far", geo={**target, "latitude": -34.0}), row("unknown")]
    r = LocalPropertyIndex(rows).search(p, now=NOW)
    assert r["compatible_count"] == 1
    assert r["review_count"] == 1
    assert r["excluded"] == {"OUTSIDE_RADIUS": 1}

def test_incremental_cache(tmp_path):
    np = pytest.importorskip("numpy")
    from chatbot.local_embedding_cache import EmbeddingCache
    class Encoder:
        def __init__(self):
            self.calls = []
        def encode(self, texts):
            self.calls.extend(texts)
            return np.array([[1., 0.] for _ in texts])
    e = Encoder()
    c = EmbeddingCache(tmp_path / "cache.db", "model-a")
    c.load_or_encode(["a","b"],["uno","dos"],e)
    c.load_or_encode(["b","a","c"],["dos","uno actualizado","dos"],e)
    assert e.calls == ["uno","dos","uno actualizado"]
    EmbeddingCache(tmp_path / "cache.db", "model-b").load_or_encode(["a"],["uno"],e)
    assert e.calls[-1] == "uno"


def test_new_image_caption_is_added_to_embedding_text_incrementally(tmp_path):
    np = pytest.importorskip("numpy")
    from chatbot.local_embedding_cache import EmbeddingCache

    class Encoder:
        def __init__(self):
            self.calls = []
        def encode(self, texts):
            self.calls.extend(texts)
            return np.array([[1., 0.] for _ in texts])

    encoder = Encoder()
    cache = EmbeddingCache(tmp_path / "image-captions.sqlite", "bge-m3-test")
    first = row("caption-target", description="Departamento luminoso")
    second = row("unchanged", description="Casa con patio")
    cache.load_or_encode(["caption-target", "unchanged"],
                         [property_text(first), property_text(second)], encoder)
    first_with_caption = {**first, "image_captions": ["Vista panorámica hacia la playa"]}
    cache.load_or_encode(["caption-target", "unchanged"],
                         [property_text(first_with_caption), property_text(second)], encoder)
    assert len(encoder.calls) == 3
    assert "Vista panorámica hacia la playa" in encoder.calls[-1]


def test_rejected_or_stale_photo_captions_do_not_enter_search_text():
    current = {"text": "Cocina americana visible", "image_id": "photo-1",
               "image_sha256": "a" * 64, "current_sha256": "a" * 64,
               "current": True, "property_code": "17392", "property_identity": "procasa:17392"}
    rejected = {"feature_key": "cocina_abierta", "value": True, "image_id": "photo-1",
                "image_sha256": "a" * 64, "current_sha256": "a" * 64,
                "current": True, "review_status": "REJECTED"}
    candidate = row("caption", property_code="17392", image_captions=[current],
                    image_evidence=[rejected])
    assert "cocina americana" not in property_text(candidate)
    stale = {**current, "current_sha256": "b" * 64}
    assert "cocina americana" not in property_text({**candidate, "image_captions": [stale], "image_evidence": []})


@pytest.mark.parametrize(("feature", "feature_key"), [
    ("cocina americana", "cocina_abierta"),
    ("cocina independiente", "cocina_independiente"),
    ("patio", "patio_visible"),
    ("balcón", "balcon_visible"),
    ("ventanales amplios", "ventanales_amplios"),
    ("vista a áreas verdes", "vista_areas_verdes"),
    ("espacio de trabajo", "espacio_trabajo_visible"),
])
def test_confirmed_photo_feature_aliases_are_normalized_without_global_flags(feature, feature_key):
    profile = {**PROFILE, "required_features": [feature]}
    candidate = row("photo-match", property_code="17392",
                    image_evidence=[{"feature_key": feature_key, "value": True,
                                     "evidence_id": "human-1", "image_id": "photo-1",
                                     "image_sha256": "a" * 64, "current_sha256": "a" * 64,
                                     "current": True, "property_code": "17392",
                                     "property_identity": "procasa:17392",
                                     "listing_key": "photo-match", "review_status": "CONFIRMED"}],
                    visual_features_verified=False)
    result = LocalPropertyIndex([candidate]).search(profile, now=NOW)
    assert result["compatible_count"] == 1

def test_cache_namespace_needs_immutable_revision():
    from chatbot.local_embedding_cache import model_namespace
    with pytest.raises(ValueError):
        model_namespace("model/name","main",version="1")
    assert model_namespace("model/name","a"*40,version="1") != model_namespace("model/name","b"*40,version="1")


def test_empty_query_uses_price_order_without_dense_or_rerank():
    class Embedder:
        def encode(self, texts):
            assert all(texts)
            return [object() for _ in texts]
    class Reranker:
        def score(self, query, texts):
            raise AssertionError("empty query must not rerank")
    r = LocalPropertyIndex([row("a", price_clp=99_000_000), row("z", price_clp=80_000_000)],
                           Embedder(), reranker=Reranker()).search({**PROFILE,"query":""},now=NOW)
    assert r["compatible"][0]["listing_key"] == "z"
    assert not r["reranked"]

def test_invalid_profile_types():
    index = LocalPropertyIndex([row("r")])
    for p in ([], {**PROFILE,"query":123}, {**PROFILE,"minimum_attributes":[]}):
        with pytest.raises(ValueError):
            index.search(p, now=NOW)
