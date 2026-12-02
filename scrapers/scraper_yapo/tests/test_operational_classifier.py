import pytest
from scrapers.scraper_yapo.operational_classifier import classify_operational_batch, IDENTITY, MULTIPLE, TEXT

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
    assert classify_operational_batch([row])[0]["classification_filter"]==IDENTITY
    row=ad(publicador_visible="María Pérez", title="Casa con jardín")
    assert classify_operational_batch([row])[0]["classification_filter"]==TEXT
    row=ad(publicador_visible="Casa Urbana",publisher_field_provenance={})
    assert classify_operational_batch([row])[0]["classification_filter"]==TEXT

def test_attributed_second_ad_excludes_from_owner_capture():
    row=ad(publicador_visible="María Pérez",publisher_more_ads={"status":"extracted","publisher_name":"María Pérez",
              "listing_ids":["33236077"],"real_estate_listing_ids":["33236077"]})
    result=classify_operational_batch([row],adjudicator=lambda _:pytest.fail("IA forbidden for multi-ad rule"))[0]
    assert result["classification_filter"]==MULTIPLE
    assert result["state"]=="CORREDOR_SEGURO"
    assert result["distinct_property_metadata_incomplete"]

def test_unrelated_ads_do_not_count():
    row=ad(publicador_visible="María Pérez",publisher_more_ads={"status":"extracted","publisher_name":"Otra persona",
              "listing_ids":["33236077"],"real_estate_listing_ids":["33236077"]})
    result=classify_operational_batch([row])[0]
    assert result["classification_filter"]==TEXT
    assert result["state"]=="INCIERTO" and result["deepseek_required"]

def test_only_unresolved_text_calls_ia_and_failure_never_confirms_owner():
    calls=[]
    def adjudicate(row):
        calls.append(row["listing_id"])
        return {"status":"ERROR","executed":True}
    rows=[ad(),ad(listing_id="33236078",seller_profile_id="99999",publicador_visible="María Pérez", description="Vendo mi departamento.")]
    results=classify_operational_batch(rows,adjudicator=adjudicate)
    assert calls==["33236078"]
    assert results[1]["state"]=="INCIERTO" and results[1]["deepseek_required"]

def test_ia_not_called_for_outside_filter():
    row=ad(publicador_visible="María Pérez",filter_status="FUERA_DE_FILTRO")
    result=classify_operational_batch([row],adjudicator=lambda _:pytest.fail("unnecessary IA"))[0]
    assert result["classification_filter"]==TEXT
    assert result["state"]=="INCIERTO"
