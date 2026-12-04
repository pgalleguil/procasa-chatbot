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


def test_registered_brand_does_not_suppress_a_different_named_contact():
    result = evaluate("Contactar a Juan Pérez. PROCASA")
    assert result["state"] == "INCIERTO"
    assert any(x["rule_id"] == "TEXT_NAMED_CONTACT_MISMATCH" for x in result["text_weak_evidence"])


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
                                   "active": True, "entity_type": "BROKER", "match_type": "EXACT_PROFILE"}
    result = classify_operational_batch([row], adjudicator=lambda _: pytest.fail("IA"))[0]
    assert result["classification_filter"] == "1_PUBLISHER_IDENTITY"
    assert result["state"] == "CORREDOR_SEGURO"


def owner_row(description="Casa de tres habitaciones, patio amplio, cocina equipada y estacionamiento.", **kw):
    row = ad(description)
    row.update(listing_advertiser_type="Propietario",
               listing_advertiser_type_source="yapo_listing_attribute_tipo_anunciante",
               publisher_more_ads={"status": "not_found", "real_estate_listing_count": 0},
               broker_registry_match={"available": True, "matched": False, "conflict": False})
    row.update(kw)
    return row


def outcome(row):
    result = classify_operational_batch([row], adjudicator=lambda _: pytest.fail("IA prohibida"))[0]
    assert not result["deepseek_call_executed"]
    assert not result["assignment_ready"]
    return result


def test_v14_portal_owner_positive_attribute_without_explicit_claim():
    result = outcome(owner_row())
    assert result["state"] == "DUEÑO_PROBABLE"
    assert result["owner_corroboration"]["profile_enumeration_complete"] is False
    assert result["owner_corroboration"]["profile_scope"] == "INCOMPLETE_NOT_PROOF_OF_SINGLE_AD"
    assert not result["owner_classification_confirmed"]
    assert any(x["rule_id"] == "TEXT_PORTAL_OWNER_CORROBORATED" for x in result["owner_evidence"])


@pytest.mark.parametrize("changes", [
    {"listing_advertiser_type_source": ""},
    {"seller_profile_id": ""},
    {"publisher_field_provenance": {}},
    {"broker_registry_match": {"available": False}},
    {"publisher_more_ads": {"status": "blocked"}},
    {"publisher_more_ads": {"status": "not_found", "real_estate_listing_count": 2}},
    {"publisher_profile_context": {"status": "NO_VERIFICADO", "reason": "portal blocked"}},
    {"filter_status": "FUERA_DE_FILTRO"},
])
def test_v14_owner_attribute_does_not_overrule_missing_or_conflicting_evidence(changes):
    assert outcome(owner_row(**changes))["state"] == "INCIERTO"


def test_v14_professional_attribute_vetoes_owner():
    assert outcome(owner_row(seller_type="Profesional"))["state"] != "DUEÑO_PROBABLE"
    assert outcome(owner_row(listing_advertiser_type="Agente"))["state"] == "CORREDOR_PROBABLE"


def test_v14_owner_own_sale_feminine_and_negated_broker():
    result = outcome(owner_row("Vende su propia dueña, sin corredora."))
    # Portal owner attribute corroborates the candidate even if a negation
    # prevents the sentence-level direct ownership rule.
    assert result["state"] == "DUEÑO_PROBABLE"


@pytest.mark.parametrize("description", [
    "Agende su visita. Casa remodelada.",
    "Contáctanos para más información.",
    "Casa con patio, honorarios de corretaje: 2%.",
    "Trato directo con dueña.",
    "Vendo la casa de mis padres.",
    "Vendo mi casa. Comisión 2% + IVA.",
])
def test_v14_commercial_or_third_party_language_prevents_owner_promotion(description):
    assert outcome(owner_row(description))["state"] != "DUEÑO_PROBABLE"


def test_v14_portal_owner_does_not_override_registry_match():
    row = owner_row(broker_registry_match={"available": True, "matched": True,
                                           "entity_type": "BROKER", "active": True, "conflict": False,
                                           "match_type": "EXACT_PROFILE"})
    result = outcome(row)
    assert result["state"] == "CORREDOR_SEGURO"
    assert result["classification_filter"] == "1_PUBLISHER_IDENTITY"


@pytest.mark.parametrize("description", ["Casa", "Casa en venta", "Casa casa casa casa casa casa casa"])
def test_short_description_is_not_enough_for_owner_promotion(description):
    result = outcome(owner_row(description))
    assert result["state"] == "INCIERTO"
    assert not result["owner_corroboration"]["description_substantial"]


def test_explicit_contact_different_from_single_token_account():
    row = owner_row("Casa de tres dormitorios, patio grande, estacionamiento y cocina.<br />Contacto:<br /><br />Juan Ejemplo",
                    publicador_visible="Cristina")
    result = outcome(row)
    assert result["state"] == "INCIERTO"
    assert any(x["rule_id"] == "TEXT_NAMED_CONTACT_MISMATCH" for x in result["text_weak_evidence"])


def test_contact_with_matching_account_is_not_a_mismatch():
    row = owner_row("Casa de tres dormitorios, patio grande, estacionamiento y cocina.<br />Contacto:<br />Cristina Ejemplo",
                    publicador_visible="Cristina")
    result = outcome(row)
    assert result["state"] == "DUEÑO_PROBABLE"
    assert not any(x["rule_id"] == "TEXT_NAMED_CONTACT_MISMATCH" for x in result["text_weak_evidence"])


def test_missing_explicit_negative_registry_match_is_not_a_clearance():
    result = outcome(owner_row(broker_registry_match={"available": True}))
    assert result["state"] == "INCIERTO"


@pytest.mark.parametrize("description", [
    "Casa con jardín, cocina y estacionamiento.<br />Vende Z&M corredores",
    "Consultora Inmobiliaria Ofrece para la Venta:<br />Casa de tres habitaciones.",
])
def test_audit_explicit_unknown_broker_signatures_override_owner_attribute(description):
    result = outcome(owner_row(description))
    assert result["state"] == "CORREDOR_SEGURO"
    assert any(e["rule_id"] == "TEXT_EXPLICIT_BROKER_SIGNATURE" for e in result["broker_evidence"])


def test_audit_transaction_commission_without_iva():
    result = outcome(owner_row("Precio de venta - más 2% pago por comisión. Interesados contactarme."))
    assert result["state"] == "CORREDOR_PROBABLE"
    assert any(e["rule_id"] == "TEXT_BROKERAGE_FEE" for e in result["broker_evidence"])


@pytest.mark.parametrize("description", [
    "VENDEMOS NUESTRA HERMOSA CASA",
    "NO LLAMAR CORREDORES DE PROPIEDADES VENDEMOS DIRECTOS LOS DUEÑOS",
    "Vende su propietario, sin comisión.<br /> Consulte y agende su visita!",
])
def test_audit_explicit_ownership_not_blocked_by_generic_visit_or_broker_exclusion(description):
    result = outcome(owner_row(description))
    assert result["state"] == "DUEÑO_PROBABLE"
    assert result["owner_evidence"]


@pytest.mark.parametrize("description", [
    "No vendemos nuestra hermosa casa.",
    "Casa ubicada cerca de una consultora inmobiliaria.",
    "No contactar corredores. Casa de tres habitaciones.",
    "Sin comisión de venta.",
])
def test_audit_noncommercial_mentions_do_not_become_brokers(description):
    result = evaluate(description)
    assert not result["state"].startswith("CORREDOR")


def test_audit_explicit_owner_conflicting_commission_requires_review():
    result = outcome(owner_row("Vendemos nuestra hermosa casa. Más 2% pago por comisión."))
    assert result["state"] == "INCIERTO"
    assert result["contradictions"]


def test_explicit_owner_outside_search_scope_not_promoted():
    assert outcome(owner_row("Vendo mi casa.", filter_status="FUERA_DE_FILTRO"))["state"] == "INCIERTO"
