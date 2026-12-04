"""Exact first-filter tests; no MongoDB writes or real customer data."""
import pytest
from scrapers.scraper_yapo.national_registry import build_registry_index, resolve_rows, read_registry
from scrapers.scraper_yapo.operational_classifier import classify_operational_batch, IDENTITY, MULTIPLE, TEXT


def ad(name, **kw):
    return {"publicador_visible": name, "listing_id": "90000010",
            "html_validation_status": "OK", "seller_profile_id": "90000101",
            "publisher_field_provenance": {"publicador_visible":
                {"status": "confirmed", "relationship": "publisher", "source": "listing"}},
            "title": "Casa", "description": "Casa de prueba.", **kw}


def national(name, ref="national", **kw):
    return {"_id": ref, "canonical_name": name, "active": True,
            "entity_type": "BROKER", "confirmation_sources": ["PUBLIC_PORTAL_DIRECTORY"], **kw}


def test_national_exact_one_word_name_alone_requires_review():
    row = ad("MarcaPruebaNacional")
    row["broker_registry_match"] = resolve_rows([row], build_registry_index(
        [national("MarcaPruebaNacional")], []))[0]
    result = classify_operational_batch([row], adjudicator=lambda _: pytest.fail("no IA for registry"))[0]
    assert result["classification_filter"] == TEXT
    assert result["state"] == "INCIERTO"
    assert result["requires_review"]
    assert "REGISTRY_EXACT_NAME_ONLY_REVIEW" in result["classification_rule_ids"]


def test_team_exact_phone_only_when_data_available():
    team = {"_id": "team", "active": True, "nombre": "Nombre de Prueba",
            "telefono": "+56 9 1111 1111"}
    index = build_registry_index([], [team])
    row = ad("Anunciante Distinto", contact_phone="+56 9 1111 1111",
             contact_phone_data_available=False)
    assert not resolve_rows([row], index)[0]["matched"]
    row["contact_phone_data_available"] = True
    found = resolve_rows([row], index)[0]
    assert found["matched"] and found["match_type"] == "EXACT_PHONE"
    assert found["registry_collection"] == "broker_team_registry"
    row["broker_registry_match"] = found
    result = classify_operational_batch([row], adjudicator=lambda _: pytest.fail("no IA for exact phone"))[0]
    assert result["classification_filter"] == IDENTITY
    assert result["state"] == "CORREDOR_SEGURO"


def test_no_match_from_generic_name_or_unconfirmed_publisher():
    index = build_registry_index([national("Particular"), national("MarcaPruebaNacional", ref="brand")],
                                 [{"_id": "team", "active": True, "nombre": "Federico"}])
    rows = [ad("Particular"), ad("Federico"), ad("MarcaPruebaNacional", publisher_field_provenance={})]
    assert not any(x["matched"] for x in resolve_rows(rows, index))


def test_profile_is_portal_scoped_and_conflicting_names_not_decisive():
    index = build_registry_index([national("Empresa Uno", ref="a", portal_profiles=[{"portal": "toctoc", "profile_id": "90000101"}]),
                                  national("Empresa Dos", ref="b", aliases=["Empresa Uno"])], [])
    assert not resolve_rows([ad("Nombre Distinto")], index)[0]["matched"]
    result = resolve_rows([ad("Empresa Uno")], index)[0]
    assert result["conflict"] and not result["matched"]


def test_read_queries_two_collections_directly():
    requested = []
    class Collection:
        def find(self, query, projection):
            assert query == {"active": True}
            return [national("MarcaPruebaNacional")] if requested[-1] == "broker_identities" else []
    class DB:
        def __getitem__(self, name):
            requested.append(name)
            return Collection()
    found, metrics = read_registry(DB(), [ad("MarcaPruebaNacional")])
    assert requested == ["broker_identities", "broker_team_registry"]
    assert found[0]["matched"] and metrics["national_records"] == 1
