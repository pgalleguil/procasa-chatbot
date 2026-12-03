"""Regression cases derived from audit; synthetic data only."""
import pytest
from bs4 import BeautifulSoup
from scrapers.scraper_yapo.extractor import _description_from_soup
from scrapers.scraper_yapo.enrich import reconcile_surfaces
from scrapers.scraper_yapo.mongo_store import compact_yapo_payload
from scrapers.scraper_yapo.text_rules import classify_text


def test_all_paragraphs_and_line_breaks_are_preserved_without_length_limit():
    first = "Casa espaciosa con patio. " * 1000
    tail = "Vende Z&M corredores"
    soup = BeautifulSoup("<main><section><h2>Descripción</h2><p>" + first +
                         "</p><p>Contacto:<br>" + tail +
                         "</p><h2>Otros anuncios</h2><p>Marca ajena</p></section></main>", "html.parser")
    body, source, summary, _ = _description_from_soup(soup)
    assert source == "yapo_detail_section_description"
    assert len(body) > 20000
    assert body.startswith(first.strip())
    assert body.endswith("Contacto:\n" + tail)
    assert "Marca ajena" not in body
    assert not summary


def test_meta_summary_never_substitutes_for_complete_description():
    soup = BeautifulSoup('<meta property="og:description" content="Resumen breve"><article>Otros anuncios</article>', "html.parser")
    body, source, summary, _ = _description_from_soup(soup)
    assert not body
    assert source == "missing_full_description"
    assert summary == "Resumen breve"


def row(description, **extra):
    return {"title": "Casa en venta", "description": description, "descripcion": description,
            "descripcion_len": len(description), "html_validation_status": "OK", "filter_status": "PASA",
            "listing_id": "900000001", "seller_profile_id": "900000002", "publicador_visible": "Persona Ejemplo",
            "publisher_field_provenance": {"publicador_visible":
                {"status": "confirmed", "relationship": "publisher", "source": "listing"}},
            "listing_advertiser_type": "Propietario",
            "listing_advertiser_type_source": "yapo_listing_attribute_tipo_anunciante",
            "broker_registry_match": {"available": True, "matched": False, "conflict": False},
            "publisher_more_ads": {"status": "not_found", "real_estate_listing_count": 0},
            **extra}


def test_broker_signature_at_end_of_long_description_is_analyzed():
    description = "Casa amplia con patio y cocina independiente. " * 1000 + "\nVende Z&M corredores"
    result = classify_text(row(description))
    assert result["state"] == "CORREDOR_SEGURO"
    assert result["deepseek_call_executed"] is False


@pytest.mark.parametrize("change", [{"descripcion_is_truncated": True}, {"descripcion_len": 99999},
                                    {"descripcion_source": "missing_full_description"}])
def test_incomplete_description_never_promotes_owner_even_with_explicit_claim(change):
    item = row("Vendo mi casa.")
    item.update(change)
    result = classify_text(item)
    assert result["state"] == "INCIERTO"
    assert result["owner_corroboration"]["description_complete"] is False


def test_compaction_retains_longest_full_description_and_marks_mismatch():
    full = "Casa con patio. " * 1000 + "Vende Z&M corredores"
    item = compact_yapo_payload({"source_portal": "yapo", "description": "Casa con patio.",
                                 "details": {"description": full}})
    assert item["description"] == item["descripcion"] == full
    assert item["descripcion_len"] == len(full)
    assert item["descripcion_is_truncated"] is True


def test_separate_area_values_from_explicit_text():
    item = reconcile_surfaces({"description": "122 m² de terreno y 100 m² construidos.",
                               "tipo_propiedad": "casa", "attributes": {}})
    assert item["m2_construidos"] == 100
    assert item["m2_totales"] == 122


def test_portal_built_area_equal_to_explicit_land_area_is_corrected_from_description():
    item = reconcile_surfaces({"description": "122 m² de terreno y 100 m² construidos.",
                               "tipo_propiedad": "casa", "attributes": {"superficie construida": "122 m²"}})
    assert item["m2_construidos"] == 100
    assert item["m2_totales"] == 122
    assert "surface_built_portal_value_matches_explicit_total" in item["surface_validation_issues"]


def test_unexplained_structured_surface_conflict_remains_unresolved():
    item = reconcile_surfaces({"description": "122 m² de terreno y 100 m² construidos.",
                               "tipo_propiedad": "casa", "attributes": {"superficie construida": "130 m²"}})
    assert item["m2_construidos"] is None
    assert item["m2_totales"] == 122
    assert "surface_built_conflict" in item["surface_validation_issues"]


def test_usable_area_is_not_automatically_built_area():
    item = reconcile_surfaces({"attributes": {"superficie útil": "74,28 m²"}})
    assert item["superficie_util"] == pytest.approx(74.28)
    assert item["m2_construidos"] is None
