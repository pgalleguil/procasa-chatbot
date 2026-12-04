from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from chatbot.local_procasa_catalog import (
    _require_read_only_role,
    normalize_procasa_document,
    search_rows,
    sync_documents,
)
from chatbot.local_property_search import filter_property
from chatbot.local_property_verifier import LocalAnnouncementVerifier
from chatbot.local_property_search_uf import load_or_refresh_sii_uf, parse_sii_uf_page
from chatbot.local_property_search_web import _commercially_verified
from scripts.local_property_search_app import DesktopEngine


def _procasa_doc(*, published=False, updated="2026-11-20T12:00:00+00:00"):
    return {
        "_id": "fixture-id",
        "codigo": "991001",
        "oficina_id": 7,
        "disponible_prop360": True,
        "ultima_version_at": updated,
        "estado": {"estado_prop360": "Activa", "disponible_prop360": True,
                   "ultima_actualizacion": "2026-11-21T10:00:00+00:00"},
        "tipo_operacion": {
            "venta": True,
            "precio_venta": {"moneda_publicada": "UF", "precio_uf": 1000},
        },
        "ubicacion": {"region": "Metropolitana", "comuna": "Providencia", "sector": "Centro"},
        "metadata": {"tipo_propiedad": "DEPARTAMENTO", "fecha_scraping": "2026-10-30T12:00:00+00:00"},
        "caracteristicas": {"dormitorios": 3, "banos": 2, "estacionamientos": 1},
        "observaciones": {"titulo": "Departamento de prueba", "descripcion": "Ficha de cartera"},
        "publicaciones": {"procasa": {"publicaciones": {"V": {
            "url": "https://www.procasa.cl/991001", "publicada": published,
        }}}},
    }


def test_prop360_availability_is_separate_from_external_publication():
    prop, operations = normalize_procasa_document(_procasa_doc(published=False))
    operation = operations[0]
    assert prop["internal_availability_state"] == "AVAILABLE_PER_PROP360"
    assert prop["internal_available"] is True
    assert prop["published"] is None
    assert operation["available_from_source"] is True
    assert operation["publication_state"] == "NOT_PUBLISHED"
    assert operation["published_operation"] is False
    assert operation["availability_state"] == "AVAILABLE_PER_PROP360"
    assert prop["source_updated_at"] == "2026-11-21T10:00:00+00:00"
    assert prop["source_update_field"] == "estado.ultima_actualizacion"


def test_legacy_snapshot_does_not_reuse_property_availability_as_publication(tmp_path):
    import json
    import sqlite3
    catalog = tmp_path / "catalog.sqlite"
    sync_documents(catalog, [_procasa_doc(published=False)], expected_count=1,
                   observed_at="2026-11-27T12:00:00+00:00")
    with sqlite3.connect(catalog) as db:
        prop_raw, op_raw = db.execute("SELECT property_json,operation_json FROM procasa_properties JOIN procasa_operations USING(property_code)").fetchone()
        prop, operation = json.loads(prop_raw), json.loads(op_raw)
        prop["published"] = True  # Legacy snapshots stored internal availability here.
        operation.pop("publication_state", None)
        operation["published_operation"] = False
        db.execute("UPDATE procasa_properties SET property_json=?", (json.dumps(prop),))
        db.execute("UPDATE procasa_operations SET operation_json=?", (json.dumps(operation),))
    row = search_rows(catalog)[0]
    assert row["published"] is False
    assert row["publication_state"] == "NOT_PUBLISHED"


def test_procasa_internal_listing_remains_recommendable_when_public_check_is_blocked():
    candidate = {
        "source_type": "PROCASA", "internal_available": True,
        "internal_availability_state": "AVAILABLE_PER_PROP360",
        "source_update_fresh": True, "review_reasons": [],
    }
    blocked_public_page = {"status": "BLOCKED", "identity_verified": False}
    assert _commercially_verified(candidate, blocked_public_page, True, True) is True
    candidate["source_update_fresh"] = False
    assert _commercially_verified(candidate, blocked_public_page, True, True) is False


def test_internal_search_uses_only_cached_public_status(tmp_path, monkeypatch):
    verifier = LocalAnnouncementVerifier(tmp_path / "verification.sqlite")
    monkeypatch.setattr(verifier, "verify", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("network verification called")))
    result = verifier.cached_status({"listing_key": "procasa:991001", "source_type": "PROCASA",
                                    "canonical_url": "https://www.procasa.cl/991001"})
    assert result["status"] == "PENDING"
    assert result["checked_at"] is None
    assert result["detail"] == "PUBLIC_PAGE_NOT_CHECKED_DURING_INTERNAL_SEARCH"


def test_normalizer_reuses_persisted_verified_media_metadata():
    document = _procasa_doc()
    document["property_media"] = {
        "verified_property_code": "991001",
        "image_source": "PROCASA_PUBLIC_PROPERTY",
        "public_page_url": "https://www.procasa.cl/991001",
        "hero_image_url": "https://img.prop360.cl/991001_main.jpg",
    }
    prop, _ = normalize_procasa_document(document)
    assert prop["photos"] == ["https://img.prop360.cl/991001_main.jpg"]
    assert prop["property_media_source"] == "PROCASA_PUBLIC_PROPERTY"


def test_prop360_boolean_features_are_normalized_and_false_flags_hidden():
    document = _procasa_doc()
    document["caracteristicas"]["extra"] = {
        "rbHAS_PATIO0": "0", "rbbodega1": "1", "rbbanoVisita1": "1",
        "contact_email": "private@example.cl",
    }
    prop, _ = normalize_procasa_document(document)
    assert prop["features"] == {"has_patio": False, "bodega": True, "bano_visita": True}
    from scripts.local_property_search_app import display_features
    visible = display_features(prop["features"])
    assert "Patio" not in visible
    assert "Bodega: Sí" in visible and "Baño de visitas: Sí" in visible


def test_legacy_sqlite_feature_flags_normalize_on_search_materialization(tmp_path):
    import json
    import sqlite3
    document = _procasa_doc()
    raw_flags = {"rbHAS_PATIO0": "0", "rbbodega1": "1"}
    document["caracteristicas"]["extra"] = raw_flags
    catalog = tmp_path / "catalog.sqlite"
    sync_documents(catalog, [document], expected_count=1,
                   observed_at="2026-11-27T12:00:00+00:00")
    # Model a catalog made before the current feature normalization.
    with sqlite3.connect(catalog) as db:
        raw = db.execute("SELECT property_json FROM procasa_properties").fetchone()[0]
        prop = json.loads(raw)
        prop["features"] = raw_flags
        db.execute("UPDATE procasa_properties SET property_json=?", (json.dumps(prop),))
    rows = search_rows(catalog, now=datetime(2026, 11, 27, 12, tzinfo=timezone.utc))
    assert rows[0]["features"] == {"has_patio": False, "bodega": True}


def test_sii_rate_applies_to_both_currency_directions_in_local_rows(tmp_path):
    catalog = tmp_path / "catalog_operativo.db"
    sync_documents(catalog, [_procasa_doc()], expected_count=1,
                   observed_at="2026-11-27T12:00:00+00:00")
    rows = search_rows(catalog, uf_conversion={"rate": 41419.22, "date": "2026-11-27", "source": "SII"},
                       now=datetime(2026, 11, 27, 12, tzinfo=timezone.utc))
    row = rows[0]
    assert row["operational_state"] == "ACTIVE"
    assert row["source_update_fresh"] is True
    assert row["price_conversion_source"] == "SII"
    assert row["price_conversion_date"] == "2026-11-27"
    assert row["price_clp"] == 41_419_220
    assert row["price_uf"] == 1000


def test_old_prop360_snapshot_stays_review_only(tmp_path):
    catalog = tmp_path / "catalog_operativo.db"
    stale = _procasa_doc(updated="2026-02-01T12:00:00+00:00")
    stale["estado"]["ultima_actualizacion"] = "2026-02-01T12:00:00+00:00"
    stale["metadata"]["fecha_scraping"] = "2026-02-01T12:00:00+00:00"
    sync_documents(catalog, [stale], expected_count=1,
                   observed_at="2026-11-27T12:00:00+00:00")
    row = search_rows(catalog, now=datetime(2026, 11, 27, 12, tzinfo=timezone.utc))[0]
    assert row["internal_availability_state"] == "AVAILABLE_PER_PROP360"
    assert row["source_update_fresh"] is False
    assert row["operational_state"] == "PENDING"


def test_broker_classification_does_not_veto_quality_candidate():
    profile = {"query": "casa venta Providencia", "operation": "venta", "comunas": ["Providencia"],
               "property_types": ["CASA"], "max_price_clp": 200_000_000,
               "source_groups": ["other_broker"], "minimum_attributes": {}}
    row = {"listing_key": "yapo:1", "source_type": "YAPO", "source_portal": "yapo",
           "classification_state": "CORREDOR_SEGURO", "advertiser_type": "broker",
           "published": True, "operational_state": "ACTIVE", "operation": "VENTA",
           "property_type": "CASA", "commune": "Providencia", "price_currency": "CLP",
           "price_clp": 100_000_000, "price_valid": True,
           "last_price_verified_at": "2026-11-27T12:00:00+00:00"}
    state, reasons = filter_property(profile, row, datetime(2026, 11, 27, 12, tzinfo=timezone.utc))
    assert state == "review"
    assert "COMMERCIAL_VETO" not in reasons
    assert "EXTERNAL_HUMAN_VERIFICATION" in reasons


def test_custom_mongodb_role_must_be_collection_scoped_find_only():
    class Client:
        def __init__(self, privilege):
            self.admin = self
            self.privilege = privilege

        def command(self, payload):
            assert payload == {"connectionStatus": 1, "showPrivileges": True}
            return {"authInfo": {"authenticatedUserPrivileges": [self.privilege]}}

    _require_read_only_role(Client({"resource": {"db": "URLS", "collection": "universo_cartera_prop360"},
                                    "actions": ["find"]}))
    with pytest.raises(PermissionError, match="permiso más amplio"):
        _require_read_only_role(Client({"resource": {"db": "URLS", "collection": ""},
                                        "actions": ["find"]}))
    with pytest.raises(PermissionError, match="permiso más amplio"):
        _require_read_only_role(Client({"resource": {"db": "URLS", "collection": "universo_cartera_prop360"},
                                        "actions": ["find", "update"]}))


def test_sii_annual_table_parser_and_same_day_cache(tmp_path):
    months = "ENE FEB MAR ABR MAY JUN JUL AGO SEP OCT NOV DIC".split()
    heading = "<tr><th>Día</th>" + "".join(f"<th>{month}</th>" for month in months) + "</tr>"
    values = ["39.000,00"] * 12
    values[10] = "41.419,22"
    row = "<tr><td>27</td>" + "".join(f"<td>{value}</td>" for value in values) + "</tr>"
    quote = parse_sii_uf_page(f"<table>{heading}{row}</table>", date(2026, 11, 27))
    assert quote == {"rate": 41419.22, "date": "2026-11-27", "source": "SII",
                     "source_url": "https://www.sii.cl/valores_y_fechas/uf/uf2026.htm"}
    db = tmp_path / "history.sqlite"
    cached = load_or_refresh_sii_uf(db, on_date=date(2026, 11, 27), fetcher=lambda _: quote)
    assert cached["rate"] == 41419.22 and cached["source"] == "SII"
    offline_same_day = load_or_refresh_sii_uf(db, on_date=date(2026, 11, 27), fetcher=lambda _: None)
    assert offline_same_day == cached
    assert load_or_refresh_sii_uf(db, on_date=date(2026, 11, 28), fetcher=lambda _: None) is None


def test_operational_engine_rejects_json_without_fallback(tmp_path):
    old_json = tmp_path / "catalog_desktop.json"
    old_json.write_text("[]", encoding="utf-8")
    engine = DesktopEngine(SimpleNamespace(catalog=old_json, operational_search=True))
    with pytest.raises(ValueError, match="No se usará automáticamente el JSON histórico"):
        engine.reload()
