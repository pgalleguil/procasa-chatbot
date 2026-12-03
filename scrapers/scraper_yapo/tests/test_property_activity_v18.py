"""Property-level F2 regression tests; no external services or private data."""
import pytest
from scrapers.scraper_yapo.operational_classifier import classify_operational_batch, MULTIPLE, TEXT, IDENTITY
from scrapers.scraper_yapo.property_activity import compare_properties, assess_activity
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
                                         "entity_type":"BROKER","conflict":False}), {"listing_id":"90000002"})
    assert run([a])[0]["classification_filter"] == IDENTITY


def test_compaction_preserves_new_card_fields():
    a = rail(ad(), {"listing_id":"90000002", "title":"Casa distinta", "card_text":"$ 50.000.000 Región Metropolitana, Puente Alto 3 2 80 m²",
                   "url":"https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/casa-distinta/90000002"})
    compact = compact_yapo_payload(a)
    assert compact["publisher_more_ads"]["real_estate_listing_cards"][0]["card_text"]
    assert run([a])[0]["classification_filter"] == run([compact])[0]["classification_filter"] == MULTIPLE
