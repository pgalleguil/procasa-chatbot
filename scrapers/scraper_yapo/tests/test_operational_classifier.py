import pytest
import json
import re
from pathlib import Path
from scrapers.scraper_yapo.operational_classifier import classify_operational_batch, IDENTITY, MULTIPLE, TEXT, TextAdjudicator

def ad(**kwargs):
    return {"listing_id":"33236076","seller_profile_id":"13723213","title":"Departamento en Santiago",
            "description":"Departamento de un dormitorio.", "html_validation_status":"OK",
            "filter_status":"PASA", "publicador_visible":"Vivaqui Propiedades",
            "publisher_field_provenance":{"publicador_visible":{"status":"confirmed","relationship":"publisher","source":"listing"}},
            **kwargs}

def test_vivaqui_identity_wins_and_no_api():
    row=ad(publisher_more_ads={"status":"extracted","publisher_name":"Vivaqui Propiedades",
                              "listing_ids":["33236077"],"real_estate_listing_ids":["33236077"]})
    result=classify_operational_batch([row],adjudicator=lambda _:pytest.fail("IA forbidden for identity match"))[0]
    assert result["state"]=="CORREDOR_SEGURO"
    assert result["classification_filter"]==IDENTITY
    assert result["source"]=="catalog_match"
    assert not result["deepseek_call_executed"]

def test_name_terms_only_in_confirmed_identity():
    row=ad(publicador_visible="Casa Urbana")
    result=classify_operational_batch([row])[0]
    assert result["classification_filter"]==TEXT
    assert result["state"]!="CORREDOR_SEGURO"
    row=ad(publicador_visible="María Pérez", title="Casa con jardín")
    assert classify_operational_batch([row])[0]["classification_filter"]==TEXT
    row=ad(publicador_visible="Casa Urbana",publisher_field_provenance={})
    assert classify_operational_batch([row])[0]["classification_filter"]==TEXT


def test_registered_brand_mention_without_publisher_signature_is_not_broker():
    row=ad(publicador_visible="María Pérez", broker_registry_match={
        "available":True,"matched":False,"conflict":False,
            "text_brand_candidates":[{"alias":"acme propiedades","registry_identity_id":"registry-1"}],
    }, description="Departamento en venta, a pasos de Acme Propiedades y del metro.")
    result=classify_operational_batch([row])[0]
    assert result["state"]=="INCIERTO"
    assert not result["state"].startswith("CORREDOR")
    assert any(item.get("attribution") in {"mention_only", "third_party_or_negated"}
               for item in result["text_brand_mentions"])


def test_explicit_direct_owner_is_not_blocked_by_negated_broker_words():
    row=ad(publicador_visible="María Pérez", listing_advertiser_type="Propietario",
           listing_advertiser_type_source="yapo_listing_attribute_tipo_anunciante",
           broker_registry_match={"available":True,"matched":False,"conflict":False},
           description="Vendo mi departamento en Santiago. Vende su dueña, sin corredores ni comisión.")
    result=classify_operational_batch([row],adjudicator=lambda _:pytest.fail("IA forbidden"))[0]
    assert result["state"]=="DUEÑO_PROBABLE"
    assert not result["contradictions"]
    assert not any(item["rule_id"]=="TEXT_AMBIGUOUS_COMMERCIAL_CLAUSE" for item in result["text_weak_evidence"])

def test_attributed_id_without_property_facts_requires_review():
    row=ad(publicador_visible="María Pérez",publisher_more_ads={"status":"extracted","publisher_name":"María Pérez",
              "listing_ids":["33236077"],"real_estate_listing_ids":["33236077"]})
    result=classify_operational_batch([row],adjudicator=lambda _:pytest.fail("IA forbidden for multi-ad rule"))[0]
    assert result["classification_filter"]==TEXT
    assert result["state"]=="INCIERTO"
    assert result["distinct_property_metadata_incomplete"]
    assert result["requires_review"]

def test_unrelated_ads_do_not_count():
    row=ad(publicador_visible="María Pérez",publisher_more_ads={"status":"extracted","publisher_name":"Otra persona",
              "listing_ids":["33236077"],"real_estate_listing_ids":["33236077"]})
    result=classify_operational_batch([row])[0]
    assert result["classification_filter"]==TEXT
    assert result["state"]=="INCIERTO" and not result["deepseek_required"]

def test_legacy_adjudicator_is_never_called_in_rules_only_mode():
    calls=[]
    def adjudicate(row):
        calls.append(row["listing_id"])
        return {"status":"ERROR","executed":True}
    rows=[ad(),ad(listing_id="33236078",seller_profile_id="99999",publicador_visible="María Pérez", description="Vendo mi departamento.")]
    results=classify_operational_batch(rows,adjudicator=adjudicate)
    assert calls==[]
    assert results[1]["state"]=="INCIERTO" and not results[1]["deepseek_required"]

def test_ia_not_called_for_outside_filter():
    row=ad(publicador_visible="María Pérez",filter_status="FUERA_DE_FILTRO")
    result=classify_operational_batch([row],adjudicator=lambda _:pytest.fail("unnecessary IA"))[0]
    assert result["classification_filter"]==TEXT
    assert result["state"]=="INCIERTO"


def test_family_marketing_is_not_owner_identity_evidence():
    row=ad(publicador_visible="María Pérez", description="Casa familiar, ideal para una familia.")
    result=classify_operational_batch([row])[0]
    assert result["classification_filter"]==TEXT
    assert result["state"]=="INCIERTO"
    assert not result.get("owner_evidence")


def test_only_active_nonconflicting_registry_identity_is_decisive():
    row=ad(publicador_visible="María Pérez", broker_registry_match={
        "available":True,"matched":True,"conflict":False,"entity_type":"BROKER","active":True,
        "match_type":"EXACT_PROFILE_ID"})
    result=classify_operational_batch([row])[0]
    assert result["state"]=="CORREDOR_SEGURO"
    assert result["classification_filter"]==IDENTITY
    assert result["source"]=="broker_identity_registry"

    row=ad(publicador_visible="María Pérez", broker_registry_match={
        "available":True,"matched":True,"conflict":True,"entity_type":"BROKER","active":True})
    result=classify_operational_batch([row])[0]
    assert result["classification_filter"]==TEXT
    assert result["state"]=="INCIERTO"


def test_registry_exact_name_collision_is_review_not_broker_identity():
    row=ad(publicador_visible="María Pérez", broker_registry_match={
        "available":True,"matched":True,"conflict":False,"entity_type":"BROKER","active":True,
        "match_type":"EXACT_NAME","registry_collection":"broker_identities",
        "registry_identity_id":"registry-1"})
    result=classify_operational_batch([row])[0]
    assert result["state"]=="INCIERTO"
    assert result["classification_filter"]==TEXT
    assert result["requires_review"]
    assert "REGISTRY_EXACT_NAME_ONLY_REVIEW" in result["classification_rule_ids"]
    assert not result["state"].startswith("CORREDOR")
    assert result["exclude_from_assignment"] is True


def test_legacy_registry_match_without_method_is_review_not_decisive():
    row=ad(publicador_visible="María Pérez", broker_registry_match={
        "available":True,"matched":True,"conflict":False,"entity_type":"BROKER","active":True,
        "registry_collection":"broker_identities","registry_identity_id":"legacy-registry-1"})
    result=classify_operational_batch([row])[0]
    assert result["state"]=="INCIERTO"
    assert result["classification_filter"]==TEXT
    assert result["requires_review"]
    assert "REGISTRY_MATCH_PROVENANCE_REVIEW" in result["classification_rule_ids"]


def test_peak_uncached_flash_cost_uses_reported_token_usage():
    assert TextAdjudicator._peak_uncached_cost({"prompt_tokens":1000,"completion_tokens":500}) == (1000,500,0.0009)


def test_uaf_catalog_uses_latest_public_release_without_rut_values():
    catalog_path=Path(__file__).resolve().parents[1]/"data"/"known_broker_brands.json"
    catalog=json.loads(catalog_path.read_text(encoding="utf-8"))
    metadata=catalog["catalog_metadata"]
    assert metadata["uaf_latest_register_as_of"]=="2026-06-30"
    assert "al_30.06.2026.xlsx" in metadata["sources"]["uaf"]
    assert metadata["uaf_business_names_added"]==197
    assert not any(re.search(r"\b\d{7,}-[\dkK]\b", str(name)) for name in catalog["brands"])


@pytest.mark.parametrize("rail_at_root", [True, False])
def test_attributed_seven_ads_with_empty_communes_survive_flattening(rail_at_root):
    # Regression for a real failure shape, with synthetic identifiers and name.
    # The existing card titles include location text but structured comuna is empty.
    current_id = "90000000"
    ids = [str(90000000 + i) for i in range(1, 8)]
    rail = {"status": "extracted", "publisher_name": "Persona de Prueba",
            "publisher_profile_id": "90000001", "heading_text": "Más anuncios de Persona de Prueba",
            "listing_ids": ids, "real_estate_listing_ids": ids,
            "source": "yapo_detail_html:more_ads_heading_nearest_listing_scope",
            "real_estate_listing_cards": [{"listing_id": i, "title": "$ 80.000.000 Región Metropolitana, Santiago 2 1 65 m²", "comuna": ""} for i in ids]}
    row = ad(listing_id=current_id, seller_profile_id="90000001",
             publicador_visible="Persona de Prueba", comuna="Maipú",
             description="Honorarios de corretaje: 2% más impuestos.")
    row["details"] = {"publisher_more_ads": rail}
    if rail_at_root:
        row["publisher_more_ads"] = rail
    else:
        row["publisher_more_ads"] = {"status": "extracted", "real_estate_listing_count": 7}
    result = classify_operational_batch([row], adjudicator=lambda _: pytest.fail("IA forbidden for attributed ads"))[0]
    assert result["state"] == "CORREDOR_SEGURO"
    assert result["classification_filter"] == MULTIPLE
    assert result["deepseek_call_executed"] is False
    assert result["distinct_property_metadata_incomplete"] is False


def test_explicit_consultora_signature_survives_different_named_contact():
    row = ad(publicador_visible="María Pérez", description=(
        "Consultora Inmobiliaria Ofrece para la Venta. Casa en Maipú. "
        "Contacto: María Eugenia Pérez y Cristian Cid Pereira. Consultores inmobiliarios."
    ))
    result = classify_operational_batch([row], adjudicator=lambda _: pytest.fail("IA forbidden"))[0]
    assert result["state"] == "CORREDOR_SEGURO"
    assert result["classification_filter"] == TEXT
    assert any(item["rule_id"] == "TEXT_NAMED_CONTACT_MISMATCH" for item in result["text_weak_evidence"])
    assert not any(item["rule_id"] == "TEXT_OWNER_ATTRIBUTION_CONFLICT" for item in result["contradictions"])


def test_single_named_contact_after_phone_blocks_owner_promotion():
    row = ad(publicador_visible="therreyma", listing_advertiser_type="Propietario",
             description="Casa en Maipú, 3 dormitorios y 2 baños Contactar al 63402348 Roberto")
    result = classify_operational_batch([row], adjudicator=lambda _: pytest.fail("IA forbidden"))[0]
    assert result["state"] == "INCIERTO"
    assert result["classification_filter"] == TEXT
    assert any(item["rule_id"] == "TEXT_NAMED_CONTACT_MISMATCH" for item in result["text_weak_evidence"])


@pytest.mark.parametrize("name", ["ZetaPruebaPropiedades", "ZetaPropiedadesyAbogados", "InmobiliariaZetaPrueba"])
def test_compound_publisher_identity_is_decisive(name):
    row = ad(publicador_visible=name)
    result = classify_operational_batch([row], adjudicator=lambda _: pytest.fail("IA forbidden for commercial identity"))[0]
    assert result["classification_filter"] == IDENTITY
    assert result["state"] == "CORREDOR_SEGURO"


def test_compound_identity_does_not_use_generic_casa_substring():
    row = ad(publicador_visible="Casanova")
    assert classify_operational_batch([row])[0]["classification_filter"] == TEXT


def test_compaction_retains_attributed_listing_ids_and_same_filter_after_replay():
    from scrapers.scraper_yapo.mongo_store import compact_yapo_payload
    row = ad(publicador_visible="Persona de Prueba", listing_id="90000100", seller_profile_id="90000101", comuna="Maipú")
    rail = {"status": "extracted", "publisher_name": "Persona de Prueba",
            "publisher_profile_id": "90000101", "heading_text": "Más anuncios de Persona de Prueba",
            "source": "yapo_detail_html:more_ads_heading_nearest_listing_scope",
            "listing_ids": ["90000102"], "real_estate_listing_ids": ["90000102"],
            "real_estate_listing_cards": [{"listing_id": "90000102", "title": "$ 90.000.000 Región Metropolitana, Santiago 2 1 65 m²", "comuna": ""}]}
    row["details"] = {"publisher_more_ads": rail}
    row["publisher_more_ads"] = {"status": "extracted", "publisher_name": "Persona de Prueba", "real_estate_listing_count": 1}
    original = classify_operational_batch([row])[0]
    row["classification"] = original
    compact = compact_yapo_payload(row)
    assert compact["publisher_more_ads"]["real_estate_listing_ids"] == ["90000102"]
    assert compact_yapo_payload(compact) == compact
    result = classify_operational_batch([compact], adjudicator=lambda _: pytest.fail("IA forbidden for attributed ads"))[0]
    assert original["classification_filter"] == result["classification_filter"] == MULTIPLE
    assert result["state"] == "CORREDOR_SEGURO"


def test_legacy_count_without_attributed_ids_is_not_invented_as_proof():
    from scrapers.scraper_yapo.mongo_store import compact_yapo_payload
    row = ad(publicador_visible="Persona de Prueba",
             publisher_more_ads={"status": "extracted", "publisher_name": "Persona de Prueba", "real_estate_listing_count": 7})
    compact = compact_yapo_payload(row)
    assert compact["publisher_more_ads"]["real_estate_listing_count"] == 7
    assert not compact["publisher_more_ads"].get("real_estate_listing_ids")
    assert classify_operational_batch([compact])[0]["classification_filter"] == TEXT


@pytest.mark.parametrize("publisher", ["MarcaPrueba", "CuentaPrueba", "Daniela", "Marca Uno"])
def test_exact_seller_rail_supports_single_token_and_multi_token_names(publisher):
    row = ad(publicador_visible=publisher, listing_id="90000200", seller_profile_id="90000201", comuna="Maipú")
    row["publisher_more_ads"] = {"status": "extracted", "publisher_name": publisher,
         "publisher_profile_id": "90000201", "heading_text": "Más anuncios de " + publisher,
         "source": "yapo_detail_html:more_ads_heading_nearest_listing_scope",
         "listing_ids": ["90000202"], "real_estate_listing_ids": ["90000202"],
         "real_estate_listing_cards": [{"listing_id": "90000202", "title": "$ 90.000.000 Región Metropolitana, Santiago 2 1 65 m²", "comuna": ""}]}
    result = classify_operational_batch([row], adjudicator=lambda _: pytest.fail("IA forbidden for exact rail"))[0]
    assert result["classification_filter"] == MULTIPLE
    assert result["state"] == "CORREDOR_SEGURO"
    # A different heading or conflicting exact profile cannot be attributed.
    row["publisher_more_ads"]["publisher_name"] = "Otra Marca"
    assert classify_operational_batch([row])[0]["classification_filter"] == TEXT
    row["publisher_more_ads"]["publisher_name"] = publisher
    row["publisher_more_ads"]["publisher_profile_id"] = "99999999"
    assert classify_operational_batch([row])[0]["classification_filter"] == TEXT
