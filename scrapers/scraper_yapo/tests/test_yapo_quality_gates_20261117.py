"""Regressions for false publisher attribution and owner/broker safety gates."""
from __future__ import annotations

import csv
import json

import pytest

from scrapers.scraper_yapo.classifier_rules import classify_yapo_listing
from scrapers.scraper_yapo.extractor import extract_listing_fields
from scrapers.scraper_yapo.enrich import _enrich_property_fields
from scrapers.scraper_yapo.pilot import _save_search_outputs
from scrapers.scraper_yapo.stratified_pilot import _load_completed_stratum, _select_contact_reveal_sample
from scrapers.scraper_yapo.recheck_removed_ads import recheck_removed_ads
from scrapers.scraper_yapo.top_up_yapo_pilot import TOP_UP_PLAN, _fill_search_stratum_metadata


def _listing_html(publisher_profile: bool = True) -> str:
    own_profile = (
        '<a href="/user/profile/id/12345678">Ver perfil</a>'
        if publisher_profile else ""
    )
    return (
        '<html><body><main>'
        '<section class="related">'
        '<div class="profile"><a href="/user/profile/id/99999999">'
        '<span class="seller-name">RE/MAX Tercero</span>'
        '</a><span class="badge">Profesional</span>'
        '<img alt="Logo RE/MAX Tercero" src="/users/logo/unrelated.jpg"></div>'
        '</section>'
        '<h1>Casa en Maipú</h1>'
        '<div class="d3-property-about__text">Vendo mi propia casa.</div>'
        '<div class="publisher-card"><h3>Publicado por</h3><div>'
        '<h4>Paula Particular</h4>' + own_profile +
        '</div></div>'
        '</main></body></html>'
    )


def test_completed_stratum_resume_reads_run_search_top_level_records_path(tmp_path):
    records_path = tmp_path / "records.json"
    records = [{"listing_id": "123", "url": "https://www.yapo.cl/listing/123"}]
    records_path.write_text(json.dumps(records), encoding="utf-8")
    summary_path = tmp_path / "summary.json"
    summary_path.write_text(json.dumps({
        "controlled_sample_complete": True,
        "controlled_sample_processed": 1,
        "records_json": str(records_path),
    }), encoding="utf-8")

    resumed = _load_completed_stratum(summary_path, target=1)

    assert resumed == (json.loads(summary_path.read_text(encoding="utf-8")), records)


def test_incomplete_stratum_is_not_resumed(tmp_path):
    summary_path = tmp_path / "summary.json"
    summary_path.write_text(json.dumps({
        "controlled_sample_complete": False,
        "controlled_sample_processed": 0,
        "records_json": str(tmp_path / "records.json"),
    }), encoding="utf-8")

    assert _load_completed_stratum(summary_path, target=1) is None


def test_contact_reveal_sample_is_equal_and_deterministic_across_20_strata():
    records = [
        {
            "listing_id": f"{commune}-{operation}-{property_type}-{index}",
            "search_commune": commune,
            "operation": operation,
            "property_type": property_type,
            "contact_phone_button_available": True,
        }
        for commune in ("Maipú", "Pudahuel", "Cerrillos", "Estación Central", "Lo Prado")
        for operation in ("venta", "arriendo")
        for property_type in ("casa", "departamento")
        for index in range(4)
    ]

    first = _select_contact_reveal_sample(records, sample_size=60, seed=220)
    second = _select_contact_reveal_sample(records, sample_size=60, seed=220)

    assert [row["listing_id"] for row in first] == [row["listing_id"] for row in second]
    assert len(first) == 60
    assert len({_stratum for _stratum in (
        (row["search_commune"], row["operation"], row["property_type"]) for row in first
    )}) == 20
    assert all(sum(
        (row["search_commune"], row["operation"], row["property_type"]) == key for row in first
    ) == 3 for key in {
        (row["search_commune"], row["operation"], row["property_type"]) for row in records
    })


def test_removed_ads_recheck_forces_fresh_flashproxy_fetch_and_never_reads_mongo(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import scrapers.scraper_yapo.recheck_removed_ads as recheck_module
    from scrapers.scraper_yapo.config import AppConfig

    source_path = tmp_path / "prior.json"
    source_path.write_text(json.dumps([
        {"listing_id": str(12345670 + index),
         "url": f"https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/casa/{12345670 + index}",
         "classification": {"state": "AD_REMOVED"}}
        for index in range(4)
    ]), encoding="utf-8")
    calls = []

    def fresh_download(url, _config, _proxy, **kwargs):
        calls.append((url, kwargs.get("force_refresh")))
        return SimpleNamespace(
            html="fresh detail", status_code=200, fetch_source="requests_proxy",
            proxy_provider="flashproxy", resolved_url=url, blocked=False,
        )

    monkeypatch.setattr(recheck_module, "download_html", fresh_download)
    monkeypatch.setattr(recheck_module, "validate_html", lambda _html: {"status": "LISTING_REMOVED"})
    monkeypatch.setattr(recheck_module, "assess_yapo_availability", lambda *_args, **_kwargs: {
        "availability_status": "DESACTIVADO", "availability_source": "flashproxy",
        "availability_checked_at": "2026-11-30T12:00:00+00:00",
        "availability_evidence": ["fresh_html_validation:listing_removed"],
    })

    class FlashProxy:
        provider = "flashproxy"
        def has_proxies(self): return True

    result = recheck_removed_ads(
        source_path, tmp_path / "recheck",
        config=AppConfig(reports_dir=tmp_path, html_dumps_dir=tmp_path / "old-cache", data_dir=tmp_path / "data"),
        proxy_manager=FlashProxy(),
    )

    assert len(calls) == 4
    assert all(force_refresh is True for _, force_refresh in calls)
    assert result["removed_confirmed_live"] == 4
    assert result["historical_cache_reads"] == result["mongo_reads"] == result["mongo_writes"] == 0


def test_pilot_top_up_rebalances_only_lo_prado_without_changing_the_sample_scope():
    assert sum(quantity for *_scope, quantity in TOP_UP_PLAN) == 5
    assert {commune for commune, *_rest in TOP_UP_PLAN} == {"Lo Prado"}
    assert {operation for _commune, operation, _property_type, _quantity in TOP_UP_PLAN} == {"venta", "arriendo"}
    assert {property_type for _commune, _operation, property_type, _quantity in TOP_UP_PLAN} == {"casa", "departamento"}


def test_removed_stub_recovers_search_cell_from_verified_search_url():
    from scrapers.scraper_yapo.stratified_pilot import _stratum_key

    row = {
        "search_commune": "lo-prado",
        "source_search_url": "https://www.yapo.cl/bienes-raices-alquiler-casas/region-metropolitana-lo-prado",
    }

    _fill_search_stratum_metadata(row)

    assert _stratum_key(row) == ("lo-prado", "arriendo", "casa")


def test_current_publisher_card_excludes_recommended_seller_profile_and_logo():
    fields = extract_listing_fields(
        _listing_html(),
        source_url="https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/casa/87654321",
    )
    assert fields["publicador_visible"] == "Paula Particular"
    assert fields["contact_name"] == "Paula Particular"
    assert fields["seller_profile_id"] == "12345678"
    assert fields["contact_logo_alt"] == ""
    assert fields["contact_badges_text"] == ""
    assert fields["seller_type"] == ""
    assert fields["publisher_field_provenance"]["publicador_visible"]["relationship"] == "publisher"
    assert classify_yapo_listing(fields)["state"] == "DUEÑO_PROBABLE"


def test_unrelated_recommendation_profile_cannot_fill_missing_publisher_profile():
    fields = extract_listing_fields(
        _listing_html(publisher_profile=False),
        source_url="https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/casa/87654321",
    )
    assert fields["publicador_visible"] == "Paula Particular"
    assert fields["seller_profile_id"] == ""
    assert fields["seller_profile_url"] == ""
    assert fields["seller_type"] == ""


def test_recommendation_badge_cannot_fill_current_publisher_account_type():
    html = (
        '<html><body><main>'
        '<h1>Casa en Maipú</h1>'
        '<div class="publisher-card"><h3>Publicado por</h3><div>'
        '<h4>Paula Particular</h4>'
        '<a href="/user/profile/id/12345678">Ver perfil</a>'
        '</div></div>'
        '<section class="related"><article><a href="/user/profile/id/12345678">'
        'Ver perfil</a><span class="badge">Profesional</span></article></section>'
        '</main></body></html>'
    )
    fields = extract_listing_fields(
        html,
        source_url="https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/casa/87654321",
    )
    assert fields["seller_profile_id"] == "12345678"
    assert fields["seller_type"] == ""
    assert fields["contact_badges_text"] == ""


def test_contact_channels_are_reported_only_from_current_publisher_card():
    html = (
        '<html><body><main><h1>Casa en Maipú</h1>'
        '<div class="publisher-card"><h3>Publicado por</h3><div>'
        '<h4>Paula Particular</h4><a href="tel:+56911112222">Llamar</a>'
        '<button>Enviar mensaje</button></div></div>'
        '<section class="related"><a href="mailto:fake@example.com">Contactar</a></section>'
        '</main></body></html>'
    )
    fields = extract_listing_fields(
        html,
        source_url="https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/casa/87654321",
    )
    assert fields["contact_button_available"] is True
    assert fields["contact_available"] is True
    assert fields["contact_data_available"] is True
    assert fields["contact_status"] == "CONTACT_DATA_AVAILABLE"
    assert fields["contact_phone"] == "+56911112222"
    assert fields["contact_email"] == ""
    assert fields["contact_phone_available"] is True
    assert fields["contact_phone_data_available"] is True
    assert fields["contact_email_available"] is False
    assert fields["contact_form_available"] is True


def test_current_detail_schema_extracts_area_jsonld_address_and_contact_actions():
    html = '''
    <html><head><script type="application/ld+json">
    {"@type":"Product","offers":{"price":"4000","priceCurrency":"CLF",
      "availableAtOrFrom":{"@type":"Place","address":{"@type":"PostalAddress",
        "streetAddress":"Avenida de prueba 123","addressLocality":"Maipú"}}}}
    </script></head><body><main>
      <h1>Casa en Maipú</h1>
      <div class="ActionLeadButtons">
        <button>WhatsApp</button><button>Llamar</button><button>Contactar</button>
      </div>
      <div class="flex items-stretch gap-3">
        <p class="text-xs text-muted-foreground">Área total</p>
        <p class="text-sm font-medium">250 m²</p>
      </div>
      <div class="flex items-stretch gap-3">
        <p class="text-xs text-muted-foreground">Área construida</p>
        <p class="text-sm font-medium">120 m²</p>
      </div>
    </main></body></html>
    '''
    fields = extract_listing_fields(
        html,
        source_url="https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/casa/87654321",
    )
    enriched = _enrich_property_fields(fields, "https://www.yapo.cl/ad/87654321", 40000, "2026-11-30")
    assert enriched["direccion_exacta"] == "Avenida de prueba 123"
    assert enriched["m2_totales"] == 250
    assert enriched["m2_construidos"] == 120
    assert fields["contact_available"] is False
    assert fields["contact_data_available"] is False
    assert fields["contact_status"] == "CONTACT_BUTTON_ONLY"
    assert fields["contact_phone_button_available"] is True
    assert fields["contact_phone_available"] is False
    assert fields["contact_phone_data_available"] is False
    assert fields["contact_form_available"] is True
    assert fields["contact_whatsapp_button_available"] is True
    assert fields["contact_whatsapp_data_available"] is False


def test_unrecognized_publisher_card_structure_does_not_borrow_recommended_identity():
    html = (
        '<html><body><main>'
        '<div class="profile"><span class="seller-name">RE/MAX Relacionado</span>'
        '<a href="/user/profile/id/99999999">Ver anunciante recomendado</a></div>'
        '<h3>Publicado por</h3>'
        '<h1>Casa en Maipú</h1>'
        '<div class="d3-property-about__text">Vendo mi propia casa.</div>'
        '</main></body></html>'
    )
    fields = extract_listing_fields(
        html,
        source_url="https://www.yapo.cl/bienes-raices-venta-de-propiedades-casas/casa/87654321",
    )
    assert fields["publicador_visible"] == ""
    assert fields["seller_profile_id"] == ""
    assert fields["seller_type"] == ""
    assert fields["contact_logo_alt"] == ""


@pytest.mark.parametrize("description,expected_rule", [
    ("Venta de particular. No soy dueño de esta casa.", "OWNER_DECLARATION_WITH_NEGATION"),
    ("Venta de particular. Contactar a Carlos Pérez para coordinar.", "OWNER_DECLARATION_CONTACT_IDENTITY_MISMATCH"),
])
def test_private_party_claim_with_conflicting_attribution_remains_uncertain(description, expected_rule):
    fields = {
        "description": description,
        "publicador_visible": "María Soto",
        "seller_profile_id": "12345678",
        "listing_advertiser_type": "Particular",
    }
    result = classify_yapo_listing(fields)
    assert result["state"] == "INCIERTO"
    assert result["requires_review"] is True
    assert expected_rule in {item["rule_id"] for item in result["contradictions"]}


def test_uncontradicted_private_party_claim_is_only_probable():
    result = classify_yapo_listing({"description": "Venta de particular. Documentos al día."})
    assert result["state"] == "DUEÑO_PROBABLE"
    assert result["owner_classification_confirmed"] is False
    assert result["confidence"] is None


def test_report_has_review_and_availability_columns_instead_of_opaque_only(tmp_path):
    row = {
        "listing_id": "12345678",
        "url": "https://www.yapo.cl/ad/12345678",
        "classification": {
            "state": "INCIERTO", "reason": "Revisar quién publica",
            "evidence_strength": "INSUFICIENTE", "requires_review": True,
            "contradictions": [{"rule_id": "OWNER_DECLARATION_WITH_REPRESENTATION"}],
        },
        "filter_status": "PASA",
        "availability_status": "NO_VERIFICADO",
        "assignment_ready": False,
        "exclude_from_assignment": True,
        "assignment_block_reasons": ["yapo_availability_not_confirmed"],
    }
    summary = {"batch_id": "audit-test"}
    _save_search_outputs(summary, [row], tmp_path)
    with (tmp_path / "yapo_search_audit-test_records.csv").open(encoding="utf-8-sig", newline="") as handle:
        exported = next(csv.DictReader(handle))
    assert exported["classification_state"] == "INCIERTO"
    assert exported["classification_requires_review"] == "True"
    assert exported["classification_reason"] == "Revisar quién publica"
    assert exported["availability_status"] == "NO_VERIFICADO"
    assert exported["assignment_ready"] == "False"
    assert json.loads(exported["classification_contradictions"])[0]["rule_id"] == "OWNER_DECLARATION_WITH_REPRESENTATION"
    assert json.loads(exported["assignment_block_reasons"]) == ["yapo_availability_not_confirmed"]
