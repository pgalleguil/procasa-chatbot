"""V13 rules-only classification: no network, no external IA, synthetic rows."""
import pytest
from scrapers.scraper_yapo.national_registry import build_text_brand_index
from scrapers.scraper_yapo.text_rules import brand_candidates, classify_text
from scrapers.scraper_yapo.operational_classifier import classify_operational_batch, TEXT


def ad(description, title="Casa de tres dormitorios"):
    return {"listing_id": "900000001", "title": title, "description": description,
            "html_validation_status": "OK", "filter_status": "PASA",
            "publicador_visible": "Nombre Ejemplo", "seller_profile_id": "999900",
            "publisher_field_provenance": {"publicador_visible":
                {"status": "confirmed", "relationship": "publisher", "source": "listing"}}}


def registry(name, source="OFFICIAL_BROKER_WEBSITE", ref="test-brand"):
    return {"_id": ref, "entity_type": "BROKER", "active": True,
            "canonical_name": name, "aliases": [name], "confirmation_sources": [source]}


def evaluate(description, title="Casa de tres dormitorios", *, available=True):
    row = ad(description, title)
    index = build_text_brand_index([registry("PROCASA"), registry("Houm"),
                                    registry("Ejemplo Propiedades"), registry("Persona Particular", "EXECUTIVE")])
    row["broker_registry_match"] = {"available": available, "matched": False, "conflict": False,
                                    "text_brand_candidates": brand_candidates(row, index)}
    result = classify_operational_batch([row], adjudicator=lambda _: pytest.fail("API no autorizada"))[0]
    assert result["classification_filter"] == TEXT
    assert result["deepseek_status"] == "DISABLED_RULES_ONLY"
    assert not result["deepseek_call_executed"]
    assert not result["deepseek_required"]
    assert result["exclude_from_assignment"] and not result["assignment_ready"]
    return result


@pytest.mark.parametrize("description", [
    "PROCASA - Código 53659. Vende casa en Maipú.",
    "Houm presenta esta propiedad.",
    "Hermosa casa con jardín.\nPROCASA",
    "Contactar a Ejemplo Propiedades.",
    "Hermosa casa.<br>Atte. Ejemplo Propiedades",
])
def test_registered_commercial_signature(description):
    result = evaluate(description)
    assert result["state"] == "CORREDOR_SEGURO"
    assert any(x["rule_id"] == "TEXT_REGISTERED_BRAND_SIGNATURE" for x in result["broker_evidence"])


@pytest.mark.parametrize("description", [
    "Casa cerca de las oficinas de PROCASA.",
    "No contactar a Houm.",
    "Compré a Ejemplo Propiedades hace años.",
    "Casa en condominio construido por Ejemplo Propiedades.",
    "Casa con vista a las oficinas de PROCASA.",
    "Sin comisión de corretaje.",
    "No soy corredor de propiedades.",
    "El corredor externo cobra honorarios de corretaje.",
    "Corredores abstenerse.",
    "Ideal para una familia.",
    "Persona Particular presenta esta propiedad.",
    "La palabra PROCASAX no identifica la marca.",
])
def test_no_automatic_broker_from_neutral_or_third_party_text(description):
    result = evaluate(description)
    assert result["state"] == "INCIERTO"
    assert not result["broker_evidence"]


@pytest.mark.parametrize("description", [
    "Honorarios de corretaje: 2% más impuestos.",
    "Comisión 2% + IVA.",
    "Vende Zeta Propiedades.",
])
def test_positive_commercial_signals_are_probable(description):
    result = evaluate(description)
    assert result["state"] == "CORREDOR_PROBABLE"
    assert result["broker_evidence"]


def test_explicit_owner_needs_positive_declaration_and_registry_available():
    assert evaluate("Vendo mi casa. Corredores abstenerse.")["state"] == "DUEÑO_PROBABLE"
    assert evaluate("Venta sin comisión.")["state"] == "INCIERTO"
    assert evaluate("Vendo mi casa.", available=False)["state"] == "INCIERTO"


def test_conflicting_owner_and_broker_evidence_remains_uncertain():
    result = evaluate("Soy el dueño de la casa. Honorarios de corretaje: 2%.")
    assert result["state"] == "INCIERTO"
    assert result["contradictions"]


def test_first_person_role_is_secure():
    assert evaluate("Soy corredora de propiedades.")["state"] == "CORREDOR_SEGURO"


def test_representation_is_not_ownership():
    assert evaluate("Vendo la casa de mis padres.")["state"] == "INCIERTO"


def test_title_can_identify_a_registered_broker():
    assert evaluate("Casa con patio.", "PROCASA - Casa en venta")["state"] == "CORREDOR_SEGURO"


def test_proper_boundary_not_substring_and_no_team_name_text_lookup():
    index = build_text_brand_index([registry("Houm"), registry("Persona Particular", "EXECUTIVE")])
    assert brand_candidates(ad("Houmer. Persona Particular."), index) == []


def test_first_gate_wins_even_with_conflicting_text():
    row = ad("Vendo mi casa.")
    row["broker_registry_match"] = {"available": True, "matched": True, "conflict": False,
                                   "active": True, "entity_type": "BROKER"}
    result = classify_operational_batch([row], adjudicator=lambda _: pytest.fail("IA"))[0]
    assert result["classification_filter"] == "1_PUBLISHER_IDENTITY"
    assert result["state"] == "CORREDOR_SEGURO"
