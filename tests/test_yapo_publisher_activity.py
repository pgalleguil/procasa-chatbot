from copy import deepcopy
from datetime import datetime, timezone

import pytest

from captacion_assignment_eligibility import (
    apply_assignment_eligibility_fields, calculate_assignment_eligibility, can_assign_property,
)
from captacion_distribution_dynamic.captacion_yapo_bridge import DistributionBridge
from yapo_publisher_activity import ACTIVITY_BLOCK_REASON, detect_yapo_publisher_activity


def candidate(state="INCIERTO"):
    return {
        "origen": "yapo", "listing_id": "12345678", "title": "Departamento 3D 2B",
        "descripcion": "Departamento en arriendo. Contacto por whapp de corredora:",
        "comuna_slug": "nunoa", "pipeline_complete": True, "processing_state": "CLASSIFIED",
        "pipeline_state": "CLASSIFIED", "availability_status": "ACTIVO",
        "availability_checked_at": datetime.now(timezone.utc),
        "filter_status": "PASA", "html_validation_status": "OK",
        "seller_profile_id": "", "contact_name": "Persona Ejemplo",
        "seller_jsonld_name": "Persona Ejemplo",
        "publisher_field_provenance": {
            "contact_name": {"status": "confirmed", "relationship": "publisher",
                             "source": "jsonld_offer_seller_relation"}
        },
        "publisher_more_ads": {
            "status": "extracted", "publisher_name": "Persona Ejemplo",
            "publisher_profile_id": "", "heading_text": "Más anuncios de Persona Ejemplo",
            "source": "yapo_detail_html:more_ads_heading_nearest_listing_scope",
            "real_estate_listing_ids": ["87654321"], "real_estate_listing_count": 1,
            "real_estate_listing_cards": [{
                "listing_id": "87654321", "title": "$ 600.000 Ñuñoa 2 2 65 m²",
                "url": "https://www.yapo.cl/bienes-raices-alquiler-apartamentos/departamento-2d/87654321"
            }],
        },
        "classification": {
            "state": state, "source": "rules", "reason": "Resultado anterior",
            "assignment_ready": True, "pipeline_complete": True,
            "owner_probability": {"DUEÑO_PROBABLE": .8, "DUEÑO_SEGURO": .95}.get(state, .6),
            "property_activity_audit": {"distinct": [], "duplicates": [], "unknown": [],
                                        "rail_identity_verified": False, "rail_heading_verified": True},
        },
    }


@pytest.mark.parametrize("state", ["INCIERTO", "DUEÑO_PROBABLE", "DUEÑO_SEGURO"])
def test_original_incident_missing_profile_id_is_blocked(state):
    doc = candidate(state)
    evidence = detect_yapo_publisher_activity(doc)
    assert evidence["additional_listing_ids"] == ["87654321"]
    assert evidence["attribution"] == "same_detail_publisher_and_heading"
    decision = can_assign_property(doc)
    assert decision["assignment_ready"] is False
    assert decision["effective_state"] == "CORREDOR_PROBABLE"
    assert ACTIVITY_BLOCK_REASON in decision["assignment_block_reasons"]
    assert calculate_assignment_eligibility(doc)["assignment_ready"] is False
    apply_assignment_eligibility_fields(doc)
    assert doc["classification"]["state"] == state
    assert doc["classification"]["yapo_publisher_activity_audit"] == evidence


def test_proven_duplicate_same_property_is_not_broker_evidence():
    doc = candidate()
    doc["classification"]["property_activity_audit"]["duplicates"] = [
        {"listing_id": "87654321", "reason": "near_identical_substantive_description"}
    ]
    assert detect_yapo_publisher_activity(doc) is None
    assert can_assign_property(doc)["assignment_ready"] is True


def test_distinct_duplicate_conflict_stays_blocked():
    doc = candidate()
    audit = doc["classification"]["property_activity_audit"]
    audit["duplicates"] = audit["distinct"] = [{"listing_id": "87654321"}]
    assert not can_assign_property(doc)["assignment_ready"]


@pytest.mark.parametrize("failure", ["different_publisher", "different_heading",
    "bad_source", "unproven_name", "wrong_profile", "current_listing", "count_only",
    "non_property", "other_portal", "mismatched_url"])
def test_no_false_broker_evidence(failure):
    doc = candidate()
    rail = doc["publisher_more_ads"]
    if failure == "different_publisher":
        rail["publisher_name"] = "Otra Persona"
        rail["heading_text"] = "Más anuncios de Otra Persona"
    elif failure == "different_heading":
        rail["heading_text"] = "Anuncios recomendados"
    elif failure == "bad_source":
        rail["source"] = "search_results"
    elif failure == "unproven_name":
        doc["publisher_field_provenance"] = {}
    elif failure == "wrong_profile":
        doc["seller_profile_id"] = "100"
        rail["publisher_profile_id"] = "200"
    elif failure == "current_listing":
        rail["real_estate_listing_ids"] = [doc["listing_id"]]
    elif failure == "count_only":
        rail["real_estate_listing_ids"] = []
    elif failure == "non_property":
        rail["real_estate_listing_cards"][0]["url"] = "https://www.yapo.cl/autos/87654321"
    elif failure == "other_portal":
        doc["origen"] = "toctoc"
    elif failure == "mismatched_url":
        rail["real_estate_listing_cards"][0]["url"] = "https://www.yapo.cl/bienes-raices/88888888"
    assert detect_yapo_publisher_activity(doc) is None
    assert ACTIVITY_BLOCK_REASON not in can_assign_property(doc)["assignment_block_reasons"]


def test_profile_id_match_is_sufficient_without_name_provenance():
    doc = candidate()
    doc["publisher_field_provenance"] = {}
    doc["seller_profile_id"] = doc["publisher_more_ads"]["publisher_profile_id"] = "123"
    assert detect_yapo_publisher_activity(doc)["attribution"] == "same_profile_id"


def test_dynamic_preview_blocks_before_distributor():
    class Coll:
        def find(self, query, projection):
            assert projection["publisher_more_ads.real_estate_listing_cards.url"] == 1
            assert projection["publisher_field_provenance.contact_name.relationship"] == 1
            return [candidate()]
    def forbidden(**kwargs):
        pytest.fail("Broker-risk record must never reach distribution")
    bridge = DistributionBridge({"propiedades_captacion": Coll()}, forbidden)
    preview = bridge.preview(["12345678"])
    assert preview["token"] is None
    assert preview["excluded"]["publicador_con_otro_anuncio_inmobiliario"] == 1


def test_legacy_card_id_without_url_still_blocks_verified_same_publisher():
    doc = candidate()
    doc["publisher_more_ads"]["real_estate_listing_cards"][0].pop("url")
    assert detect_yapo_publisher_activity(doc)["additional_listing_ids"] == ["87654321"]
    assert not can_assign_property(doc)["assignment_ready"]
    doc["yapo_batch_classification"] = {
        "property_activity_audit": {"duplicates": [{"listing_id": "87654321"}]}
    }
    assert detect_yapo_publisher_activity(doc) is None


def test_exact_profile_history_blocks_even_when_rail_absent():
    from yapo_publisher_activity import resolve_yapo_profile_peers
    doc = candidate()
    doc.pop("publisher_more_ads")
    doc["seller_profile_id"] = "123"
    class Coll:
        def find(self, query, projection):
            assert query == {"origen": "yapo", "seller_profile_id": {"$in": ["123"]}}
            return [{"seller_profile_id": "123", "listing_id": "12345678"},
                    {"seller_profile_id": "123", "listing_id": "87654321"}]
    peers = resolve_yapo_profile_peers({"propiedades_captacion": Coll()}, [doc])
    decision = can_assign_property(doc, {"yapo_profile_peers": peers})
    assert not decision["assignment_ready"]
    assert decision["effective_state"] == "CORREDOR_PROBABLE"
    assert decision["yapo_publisher_activity_audit"]["additional_listing_ids"] == ["87654321"]
    doc["classification"]["property_activity_audit"]["duplicates"] = [{"listing_id": "87654321"}]
    assert can_assign_property(doc, {"yapo_profile_peers": peers})["assignment_ready"]


def test_profile_peer_lookup_skips_name_only_documents():
    from yapo_publisher_activity import resolve_yapo_profile_peers
    doc = candidate()
    doc.pop("publisher_more_ads")
    assert resolve_yapo_profile_peers({}, [doc]) == {}
    assert can_assign_property(doc, {"yapo_profile_peers": {"other": {"87654321"}}})["assignment_ready"]


def test_dynamic_preview_checks_exact_profile_without_rail():
    doc = candidate()
    doc.pop("publisher_more_ads")
    doc["seller_profile_id"] = "123"
    class Coll:
        def find(self, query, projection):
            if "seller_profile_id" in query:
                return [{"seller_profile_id": "123", "listing_id": "12345678"},
                        {"seller_profile_id": "123", "listing_id": "87654321"}]
            return [doc]
    bridge = DistributionBridge(
        {"propiedades_captacion": Coll()},
        lambda **kw: pytest.fail("Exact same profile activity must block preview")
    )
    preview = bridge.preview(["12345678"])
    assert preview["token"] is None
    assert preview["excluded"]["publicador_con_otro_anuncio_inmobiliario"] == 1
