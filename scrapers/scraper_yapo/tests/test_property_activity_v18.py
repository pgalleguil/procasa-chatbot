"""Property-level F2 regression tests; no external services or private data."""
import json
import pytest
from scrapers.scraper_yapo.operational_classifier import classify_operational_batch, MULTIPLE, TEXT, IDENTITY
from scrapers.scraper_yapo.property_activity import compare_properties, assess_activity
from scrapers.scraper_yapo.enrich import reconcile_surfaces
from datetime import datetime, timezone
from scrapers.scraper_yapo.mongo_store import compact_yapo_payload


def ad(id="90000001", **kw):
    row = {"listing_id": id, "seller_profile_id": "90000000", "title": "Dueño vende casa en Condominio Ciudad satélite",
           "description": "Casa de 104 m2 en condominio cerrado. Vendo mi casa. No llamar corredores.",
           "comuna": "Maipú", "property_type": "casa", "precio_uf": 5780, "dormitorios": 3,
           "banos": 3, "html_validation_status": "OK", "availability_status": "ACTIVO", "filter_status": "PASA",
           "publicador_visible": "Persona Ejemplo", "publisher_field_provenance": {"publicador_visible":
           {"status": "confirmed", "relationship": "publisher", "source": "listing"}},
           "listing_advertiser_type": "Propietario",
           "listing_advertiser_type_source": "yapo_listing_attribute_tipo_anunciante",
           "broker_registry_match": {"available": True, "matched": False, "conflict": False}}
    row.update(kw)
    return row


def rail(row, *cards):
    ids = [str(x["listing_id"]) for x in cards]
    row["publisher_more_ads"] = {"status": "extracted", "publisher_name": row["publicador_visible"],
         "publisher_profile_id": row["seller_profile_id"], "heading_text": "Más anuncios de " + row["publicador_visible"],
         "listing_ids": ids, "real_estate_listing_ids": ids, "real_estate_listing_count": len(ids),
         "real_estate_listing_cards": list(cards), "source": "yapo_detail_html:more_ads_heading_nearest_listing_scope"}
    return row


def run(rows):
    return classify_operational_batch(rows, adjudicator=lambda _: pytest.fail("IA prohibida"))


def test_republication_from_full_batch_details_never_triggers_f2():
    a = rail(ad(), {"listing_id": "90000002", "title": "UF 5.780 Región Metropolitana, Maipú 3 3 230 m²"})
    b = rail(ad("90000002", title="Dueño vende casa en Condominio Ciudad satelite",
                description="Casa de 104 m2. Vendo mi casa. No llamar corredores."),
             {"listing_id": "90000001", "title": "UF 5.780 Región Metropolitana, Maipú 3 3 230 m²"})
    for result in run([a, b]):
        assert result["classification_filter"] == TEXT
        assert not result["state"].startswith("CORREDOR")
        assert result["property_activity_audit"]["duplicates"]
        assert not result["property_activity_audit"]["distinct"]
        assert not result["property_activity_audit"]["unresolved"]


def test_duplicate_plus_genuinely_different_property_still_excludes():
    a = rail(ad(), {"listing_id": "90000002", "title": "UF 5.780 Región Metropolitana, Maipú 3 3 230 m²"},
             {"listing_id": "90000003", "title": "$ 90.000.000 Región Metropolitana, Pudahuel 3 2 75 m²"})
    b = ad("90000002")
    result = run([a,b])[0]
    assert result["classification_filter"] == MULTIPLE
    assert result["state"] == "CORREDOR_SEGURO"
    assert "al menos 2 inmuebles distintos" in result["reason"]
    assert result["decisive_listing_ids"] == ["90000001","90000003"]
    assert result["property_activity_audit"]["duplicates"][0]["listing_id"] == "90000002"


@pytest.mark.parametrize("title", ["$ 140.000.000 Región Metropolitana, Puente Alto 4 2 180 m²",
                                  "$ 70.000.000 Maule, Talca 2 1 60 m²"])
def test_explicit_location_in_legacy_card_recovers_distinct_property(title):
    row = rail(ad(), {"listing_id": "90000002", "title": title, "comuna": ""})
    result = run([row])[0]
    assert result["classification_filter"] == MULTIPLE
    assert result["state"] == "CORREDOR_SEGURO"


def test_same_location_unknown_card_is_not_distinct():
    row = rail(ad(), {"listing_id": "90000002", "title": "UF 5.780 Región Metropolitana, Maipú 3 3 230 m²"})
    result = run([row])[0]
    assert result["classification_filter"] == TEXT
    assert result["state"] == "INCIERTO"
    assert result["property_activity_audit"]["unknown"]


def test_id_only_is_uncertain_not_broker_or_owner():
    row = rail(ad(), {"listing_id": "90000002"})
    result = run([row])[0]
    assert result["classification_filter"] == TEXT
    assert result["state"] == "INCIERTO"
    assert result["property_activity_audit"]["unresolved"]


def test_same_profile_different_explicit_street_addresses_distinct():
    a = ad(direccion_exacta="Calle Ejemplo 123")
    b = ad("90000002", direccion_exacta="Calle Otra 456", title="Casa amplia")
    assert compare_properties(a,b)[0] == "DISTINCT"
    assert run([a,b])[0]["classification_filter"] == MULTIPLE


def test_generic_title_and_price_not_proof_of_duplicate_or_distinct():
    a = ad(title="Casa en Maipú", description="")
    b = ad("90000002", title="Casa en Maipú", description="")
    assert compare_properties(a,b)[0] == "UNKNOWN"
    assert run([a,b])[0]["classification_filter"] == TEXT


def test_related_rail_or_conflicting_profile_does_not_trigger_f2():
    a = rail(ad(), {"listing_id": "90000002", "title": "UF 3500 Región Metropolitana, Puente Alto 3 2 80 m²"})
    b = ad("90000002", seller_profile_id="99999999", comuna="Puente Alto")
    result = run([a,b])[0]
    assert result["classification_filter"] == TEXT
    assert result["state"] == "INCIERTO"
    assert result["property_activity_audit"]["unresolved"]
    a["publisher_more_ads"]["publisher_name"] = "Otro publicador"
    assert run([a])[0]["classification_filter"] == TEXT


def test_identity_stays_first():
    a = rail(ad(broker_registry_match={"available": True,"matched":True,"active":True,
                                        "entity_type":"BROKER","conflict":False,
                                        "match_type":"EXACT_PROFILE"}), {"listing_id":"90000002"})
    assert run([a])[0]["classification_filter"] == IDENTITY


def test_compaction_preserves_new_card_fields():
    a = rail(ad(), {"listing_id":"90000002", "title":"Casa distinta", "card_text":"$ 50.000.000 Región Metropolitana, Puente Alto 3 2 80 m²",
                   "url":"https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/casa-distinta/90000002"})
    compact = compact_yapo_payload(a)
    assert compact["publisher_more_ads"]["real_estate_listing_cards"][0]["card_text"]
    assert run([a])[0]["classification_filter"] == run([compact])[0]["classification_filter"] == MULTIPLE


def test_explicit_title_price_and_one_feature_are_not_enough_to_merge_distinct_units():
    a = ad(title="Casa moderna en Maipú", description="", m2_construidos=None, dormitorios=3, banos=2)
    b = ad("90000002", title="Casa moderna en Maipú", description="", m2_construidos=None,
           dormitorios=3, banos=2, precio_uf=5900)
    assert compare_properties(a, b)[0] == "UNKNOWN"


def test_price_and_title_changes_alone_do_not_establish_distinct_properties():
    a = ad(title="Casa confortable", description="", m2_construidos=None, dormitorios=None, banos=None)
    b = ad("90000002", title="Oportunidad casa", description="", m2_construidos=None,
           dormitorios=None, banos=None, precio_uf=6100)
    assert compare_properties(a, b)[0] == "UNKNOWN"


def test_same_unit_offered_for_sale_and_rent_is_same_property():
    a = ad(property_type="departamento", direccion_exacta="Av. Mapocho 10 Depto 401",
           operation="venta")
    b = ad("90000002", property_type="departamento", direccion_exacta="Av. Mapocho 10 Depto 401",
           operation="arriendo", precio_uf=18, title="Arriendo departamento amoblado")
    assert compare_properties(a, b) == ("SAME", "same_explicit_address_and_unit")


def test_different_units_in_same_building_are_distinct():
    a = ad(property_type="departamento", direccion_exacta="Av. Mapocho 10 Depto 401")
    b = ad("90000002", property_type="departamento", direccion_exacta="Av. Mapocho 10 Depto 402")
    assert compare_properties(a, b) == ("DISTINCT", "different_explicit_unit")


def test_same_display_name_with_different_profile_id_is_not_attributed():
    row = rail(ad(seller_profile_id="90000000"), {
        "listing_id": "90000002", "title": "UF 8000 Región Metropolitana, Puente Alto 4 2 180 m²",
    })
    row["publisher_more_ads"]["publisher_profile_id"] = "90000009"
    result = run([row])[0]
    assert result["classification_filter"] == TEXT
    assert result["state"] == "INCIERTO"
    assert result["property_activity_audit"]["rail_identity_verified"] is False
    assert result["property_activity_audit"]["unresolved"] is True


@pytest.mark.parametrize("extra", [
    {"availability_status": "AD_REMOVED"},
    {"html_validation_status": "BLOCKED"},
    {"url": "https://www.yapo.cl/autos/auto-de-prueba/90000002"},
])
def test_removed_blocked_or_nonrealestate_ads_do_not_count_as_distinct(extra):
    row = rail(ad(), {"listing_id": "90000002",
                      "title": "$ 120.000.000 Región Metropolitana, Pudahuel 3 2 90 m²", **extra})
    result = run([row])[0]
    assert result["classification_filter"] == TEXT
    assert result["property_activity_audit"]["distinct"] == []
    assert result["property_activity_audit"]["unresolved"] is True


def test_historical_distinct_ad_without_live_observation_stays_unknown():
    old = ad("90000002", comuna="Pudahuel", availability_status="ACTIVO",
             observed_at=datetime.now(timezone.utc).isoformat())
    row = ad(publisher_history=[old])
    result = run([row])[0]
    assert result["classification_filter"] == TEXT
    assert result["property_activity_audit"]["unknown"][0]["reason"] == "historical_distinct_property_not_currently_observed"
    assert result["property_activity_audit"]["unresolved"] is True


def test_recommendation_carousel_is_not_seller_activity_evidence():
    row = rail(ad(), {"listing_id": "90000002",
                      "title": "$ 120.000.000 Región Metropolitana, Pudahuel 3 2 90 m²"})
    row["publisher_more_ads"]["heading_text"] = "Anuncios similares a esta publicación"
    result = run([row])[0]
    assert result["classification_filter"] == TEXT
    assert result["property_activity_audit"]["distinct"] == []


def test_incomplete_profile_with_only_an_id_does_not_prove_brokerage():
    row = rail(ad(), {"listing_id": "90000002", "title": ""})
    row["publisher_profile_context"] = {"status": "blocked", "profile_enumeration_complete": False}
    result = run([row])[0]
    assert result["classification_filter"] == TEXT
    assert result["state"] == "INCIERTO"
    assert result["property_activity_audit"]["unresolved"] is True


def test_v18_audit_retains_structured_facts_and_exact_evidence_sources():
    row = rail(ad(), {"listing_id": "90000002", "card_text": "$ 140.000.000 Región Metropolitana, Puente Alto 4 2 180 m²",
                      "url": "https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/otra/90000002"})
    result = run([row])[0]
    item = result["property_activity_audit"]["distinct"][0]
    assert item["sources"] == ["attributed_seller_rail"]
    assert item["property_facts"]["location"] == "puente alto"
    assert item["property_facts"]["bedrooms"] == 4
    assert item["property_facts"]["bathrooms"] == 2
    assert item["property_facts"]["card_area_m2"] == 180
    assert item["property_facts"]["url"].endswith("90000002")


def test_explicit_description_commune_mismatch_blocks_owner_promotion():
    row = ad(comuna="Maipú", search_commune="maipu",
             description="Vendo mi casa ubicada en Loncoche, cerca de Villarrica.")
    result = run([row])[0]
    assert result["state"] == "INCIERTO"
    assert result["geographic_conflict"]["description_commune_label"] == "Loncoche"
    assert not result["assignment_ready"]
    assert result["exclude_from_assignment"]


def test_parenthetical_usable_built_area_and_mislabeled_portal_surface_are_reconciled():
    parsed = {"tipo_propiedad": "casa", "attributes": {"Superficie construida (útil)": "216 m²"},
              "description": "Superficie construida (útil) 75,29 m2. Superficie total del terreno 216 m2."}
    reconcile_surfaces(parsed)
    assert parsed["m2_construidos"] == 75.29
    assert parsed["m2_totales"] == 216
    assert "surface_built_portal_value_matches_explicit_total" in parsed["surface_validation_issues"]


def test_cached_reclassification_has_no_external_io(tmp_path):
    from scrapers.scraper_yapo.reprocess_operational_batch_offline import reclassify_cached_records
    row = ad(description="Vendo mi casa ubicada en Loncoche, cerca de Villarrica.", comuna="Maipú")
    row["classification_previous"] = {"state": "DUEÑO_PROBABLE", "classification_filter": "3_TITLE_DESCRIPTION_RULES"}
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    records_path = source_dir / "operational_reprocessed_records.json"
    records_path.write_text(json.dumps([row], ensure_ascii=False), encoding="utf-8")
    (source_dir / "operational_reprocess_summary.json").write_text(json.dumps({
        "batch_id": "cached-test", "elapsed_seconds": 12.0, "html_reparsed": 1, "scope_active": 1,
        "deepseek": {"enabled": False, "calls": 0}, "external_io": {"mongo_writes": 0},
    }), encoding="utf-8")
    result = reclassify_cached_records(records_path, tmp_path / "final")
    assert result["classification_after"]["INCIERTO"] == 1
    assert result["classification_refresh"]["mongo_reads"] == 0
    assert result["classification_refresh"]["mongo_writes"] == 0
    assert result["classification_refresh"]["yapo_requests"] == 0
    assert result["classification_refresh"]["deepseek_requests"] == 0
