from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

from chatbot.local_procasa_catalog import (
    SOURCE_PROJECTION,
    _require_read_only_role,
    catalog_stats,
    normalize_procasa_document,
    search_rows,
    sync_documents,
)


def procasa_doc(code="P-1", *, sale=True, rent=False, available=True, office_id=7,
                office="PROCASA SUCRE", price="90.000.000", currency="CLP"):
    return {
        "_id": f"object-{code}", "codigo": code, "oficina_id": office_id,
        "oficina_nombre": office, "disponible_prop360": available,
        "ultima_version_at": "2026-11-20T12:00:00+00:00",
        "estado": {"oficina": office, "estado_prop360": "Activa" if available else "Pasiva",
                   "disponible_prop360": available},
        "tipo_operacion": {
            "venta": sale, "arriendo": rent,
            "precio_venta": {"moneda_publicada": currency, "precio_publicado": price,
                             "precio_clp": 90_000_000 if currency == "CLP" else None,
                             "precio_uf": 2200 if currency == "UF" else None},
            "precio_arriendo": {"moneda_publicada": "CLP", "precio_publicado": "1.200.000",
                                "precio_clp": 1_200_000},
        },
        "resumen": {"oficina": office, "moneda_publicacion": currency,
                    "monto_publicacion": 90_000_000,
                    "snapshot_listado": {"operacion": "Venta", "precio": f"{currency} {price}",
                                         "comuna": "Las Condes", "region": "Metropolitana",
                                         "tipo": "Casa"}},
        "metadata": {"fecha_scraping": "2026-11-20T12:00:00+00:00", "tipo_propiedad": "Casa"},
        "ubicacion": {"region": "Metropolitana", "comuna": "Las Condes"},
        "caracteristicas": {"dormitorios": 3, "banos": 2, "estacionamientos": 1,
                             "superficie_total": 120, "extra": {"patio": True}},
        "observaciones": {"titulo": "Casa con patio", "descripcion": "Casa familiar"},
        "publicaciones": {"procasa": {"url_procasa": "https://www.procasa.cl/propiedad/123",
            "publicaciones": {"V": {"url": "https://www.procasa.cl/venta/123", "publicada": True},
                              "A": {"url": "https://www.procasa.cl/arriendo/123", "publicada": True}}}},
        # Must not enter local normalized records or the source projection.
        "datos_propietario": {"email": "private@example.cl"},
        "ejecutivo_nombre": "Executive Name",
    }


def test_projection_omits_commercial_and_personal_fields():
    assert "datos_propietario" not in SOURCE_PROJECTION
    assert "ejecutivo_nombre" not in SOURCE_PROJECTION
    assert not any(key.startswith("crm") or "vector" in key for key in SOURCE_PROJECTION)


def test_online_sync_role_guard_rejects_any_write_capability():
    class FakeAdmin:
        def __init__(self, privileges):
            self.privileges = privileges
            self.admin = self

        def command(self, command):
            assert command == {"connectionStatus": 1, "showPrivileges": True}
            return {"authInfo": {"authenticatedUserPrivileges": self.privileges}}

    _require_read_only_role(FakeAdmin([{"resource": {"db": "URLS", "collection": "universo_cartera_prop360"},
                                       "actions": ["find"]}]))
    with pytest.raises(PermissionError):
        _require_read_only_role(FakeAdmin([{"resource": {"db": "URLS", "collection": ""},
                                           "actions": ["find"]}]))
    with pytest.raises(PermissionError):
        _require_read_only_role(FakeAdmin([{"resource": {"db": "URLS", "collection": "universo_cartera_prop360"},
                                           "actions": ["find", "update"]}]))


def test_sale_and_rent_are_distinct_rows_and_share_property(tmp_path):
    path = tmp_path / "operativo.sqlite"
    doc = procasa_doc(sale=True, rent=True)
    report = sync_documents(path, [doc], expected_count=1)
    rows = search_rows(path)
    assert report["new_properties"] == 1
    assert {row["operation"] for row in rows} == {"VENTA", "ARRIENDO"}
    assert len({row["listing_key"] for row in rows}) == 2
    assert all(row["price_valid"] for row in rows)
    by_operation = {row["operation"]: row for row in rows}
    assert by_operation["VENTA"]["canonical_url"] == "https://www.procasa.cl/venta/123"
    assert by_operation["ARRIENDO"]["canonical_url"] == "https://www.procasa.cl/arriendo/123"
    assert all(row["last_price_verified_at"] is None for row in rows)
    assert all(row["last_availability_verified_at"] is None for row in rows)
    assert catalog_stats(path)["properties"] == 1
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        prop_json = db.execute("SELECT property_json FROM procasa_properties").fetchone()[0]
    assert "private@example.cl" not in prop_json
    assert "Executive Name" not in prop_json


def test_legacy_office_requires_two_matching_registry_fields():
    doc = procasa_doc(office_id=None, office="PROCASA SUCRE")
    prop, _ = normalize_procasa_document(doc)
    assert prop["procasa_office_group"] == "procasa_sucre"
    assert prop["procasa_office_evidence"] == "legacy_office_fields_agree_with_registry"
    doc["estado"]["oficina"] = "PROCASA LA GLORIA"
    prop, _ = normalize_procasa_document(doc)
    assert prop["procasa_office_group"] == "procasa_unknown_office"
    assert prop["procasa_office_conflict"] is False


def test_office_id_label_conflict_is_unknown_and_visible():
    doc = procasa_doc(office_id=7, office="PROCASA LA GLORIA")
    prop, _ = normalize_procasa_document(doc)
    assert prop["procasa_office_group"] == "procasa_unknown_office"
    assert prop["procasa_office_conflict"] is True


def test_ambiguous_or_conflicting_price_is_not_valid():
    conflict = procasa_doc(price="90.000.000", currency="CLP")
    conflict["tipo_operacion"]["precio_venta"]["precio_publicado"] = "UF 2.200"
    prop, operations = normalize_procasa_document(conflict)
    sale = next(item for item in operations if item["operation"] == "VENTA")
    assert sale["valid"] is False
    assert sale["price_status"] == "PRICE_CURRENCY_CONFLICT"

    ambiguous = procasa_doc(price="90.000.000", currency="")
    ambiguous["tipo_operacion"]["precio_venta"].update(
        moneda_publicada=None, precio_clp=90_000_000, precio_uf=2_200)
    _, operations = normalize_procasa_document(ambiguous)
    sale = next(item for item in operations if item["operation"] == "VENTA")
    assert sale["valid"] is False
    assert sale["price_status"] == "PRICE_CURRENCY_UNKNOWN"


def test_uf_conversion_is_recorded_with_its_explicit_provenance():
    doc = procasa_doc(price="2.200", currency="UF")
    doc["resumen"]["moneda_publicacion"] = "UF"
    doc["tipo_operacion"]["precio_venta"]["precio_uf"] = 2200
    _, operations = normalize_procasa_document(
        doc, uf_conversion={"rate": 40_000, "date": "2026-11-26", "source": "SII"})
    sale = next(item for item in operations if item["operation"] == "VENTA")
    assert sale["price_uf"] == 2200
    assert sale["price_clp"] == 88_000_000
    assert sale["price_conversion_date"] == "2026-11-26"
    assert sale["price_conversion_source"] == "SII"


def test_incomplete_snapshot_never_retires_unseen_rows_or_claims_full_sync(tmp_path):
    path = tmp_path / "operativo.sqlite"
    sync_documents(path, [procasa_doc("A"), procasa_doc("B")], expected_count=2)
    report = sync_documents(path, [procasa_doc("A")])
    assert report["state"] == "PARTIAL_RECONCILIATION"
    assert report["removed_from_source"] == 0
    assert catalog_stats(path)["properties"] == 2
    assert catalog_stats(path)["last_successful_sync_at"] is not None


def test_complete_snapshot_retires_missing_rows_without_deleting_history(tmp_path):
    path = tmp_path / "operativo.sqlite"
    sync_documents(path, [procasa_doc("A"), procasa_doc("B")], expected_count=2)
    report = sync_documents(path, [procasa_doc("A")], expected_count=1)
    assert report["removed_from_source"] == 1
    assert catalog_stats(path)["properties"] == 1
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM procasa_catalog_history WHERE property_code='B'").fetchone()[0] == 3


def test_duplicate_source_codes_fail_before_writing(tmp_path):
    path = tmp_path / "operativo.sqlite"
    with pytest.raises(ValueError, match="duplicate"):
        sync_documents(path, [procasa_doc("A"), procasa_doc("A")], expected_count=2)
    assert not path.exists()


def test_conflicting_availability_is_not_marked_current():
    doc = procasa_doc()
    doc["estado"]["estado_prop360"] = "Activa"
    doc["disponible_prop360"] = False
    doc["estado"]["disponible_prop360"] = False
    prop, ops = normalize_procasa_document(doc)
    assert prop["availability_state"] == "CONFLICT_ACTIVE_BUT_UNAVAILABLE"
    assert prop["published"] is None
    assert all(op["available_from_source"] is False for op in ops)


def test_unpublished_operation_keeps_internal_availability_independent():
    doc = procasa_doc(sale=True, rent=True)
    doc["publicaciones"]["procasa"]["publicaciones"]["A"]["publicada"] = False
    _, ops = normalize_procasa_document(doc)
    rent = next(item for item in ops if item["operation"] == "ARRIENDO")
    assert rent["availability_state"] == "AVAILABLE_PER_PROP360"
    assert rent["available_from_source"] is True
    assert rent["publication_state"] == "NOT_PUBLISHED"
    assert rent["published_operation"] is False


def test_desktop_engine_reads_sqlite_and_keeps_loaded_index_when_rows_are_unchanged(tmp_path):
    from scripts.local_property_search_app import DesktopEngine

    class Vector:
        def __matmul__(self, other):
            return 0.5

    class Embedder:
        def encode(self, texts):
            return [Vector() for _ in texts]

    class Reranker:
        def score(self, query, texts):
            return [0.0 for _ in texts]

    path = tmp_path / "operativo.db"
    sync_documents(path, [procasa_doc("P-1"), procasa_doc("P-2")], expected_count=2)
    args = SimpleNamespace(catalog=path, operational_search=True, demand_path=None,
                           rerank_pool=20, cache=None)
    engine = DesktopEngine(args)
    engine.embedder = Embedder()
    engine.reranker = Reranker()
    first_rows, _, first_unchanged = engine.reload()
    second_rows, _, second_unchanged = engine.reload()
    assert first_rows == 2
    assert first_unchanged is False
    assert second_rows == 2
    assert second_unchanged is True
    assert engine.index_build_count == 1


def test_catalog_sync_incrementally_vectors_new_text_and_retires_unavailable_rows(tmp_path):
    np = pytest.importorskip("numpy")
    from chatbot.local_embedding_cache import EmbeddingCache
    from scripts.local_property_search_app import DesktopEngine

    class CountingEmbedder:
        def __init__(self):
            self.encoded_texts = []

        def encode(self, texts):
            self.encoded_texts.extend(texts)
            return np.asarray([[1.0, 0.0] for _ in texts], dtype=np.float32)

    def listing(code, description):
        document = procasa_doc(code)
        document["observaciones"]["descripcion"] = description
        return document

    path = tmp_path / "operativo.db"
    cache_path = tmp_path / "embeddings.db"
    sync_documents(path, [listing("A", "Casa original A"), listing("B", "Casa original B")],
                   expected_count=2)
    args = SimpleNamespace(catalog=path, operational_search=True, demand_path=None,
                           rerank_pool=20, cache=cache_path)
    engine = DesktopEngine(args)
    encoder = CountingEmbedder()
    engine.embedder = encoder
    engine.reranker = object()
    engine.cache = EmbeddingCache(cache_path, "test-bge-m3")

    assert engine.reload()[0] == 2
    first_texts = set(encoder.encoded_texts)
    assert len(first_texts) == 2

    sync_documents(path, [listing("A", "Casa actualizada A"), listing("B", "Casa original B"),
                          listing("C", "Casa nueva C")], expected_count=3)
    rows_after_update, _, unchanged_after_update = engine.reload()
    assert rows_after_update == 3
    assert unchanged_after_update is False
    # Only the changed description and the new listing need vectors; B is reused.
    assert len(encoder.encoded_texts) == 4
    assert len(set(encoder.encoded_texts)) == 4
    assert "Casa actualizada A" in " ".join(encoder.encoded_texts)
    assert "Casa nueva C" in " ".join(encoder.encoded_texts)

    sync_documents(path, [listing("A", "Casa actualizada A"), listing("C", "Casa nueva C")],
                   expected_count=2)
    rows_after_retirement, _, unchanged_after_retirement = engine.reload()
    assert rows_after_retirement == 2
    assert unchanged_after_retirement is False
    assert {row["property_code"] for row in engine.rows.values()} == {"A", "C"}
    # Removing B must not encode anything again, and its audit history remains local.
    assert len(encoder.encoded_texts) == 4
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT source_present FROM procasa_properties WHERE property_code='B'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM procasa_catalog_history WHERE property_code='B'").fetchone()[0] >= 2


def test_resolve_existing_mongo_connection_from_environment_or_project_env(tmp_path, monkeypatch):
    from chatbot.local_procasa_catalog import resolve_mongo_connection, MONGO_URI_KEYS
    for key in MONGO_URI_KEYS:
        monkeypatch.delenv(key, raising=False)
    env = tmp_path / ".env"
    env.write_text("MONGO_URI=mongodb://fixture-project\n", encoding="utf-8")
    monkeypatch.setenv("PROCASA_MONGO_ENV_FILE", str(env))
    assert resolve_mongo_connection() == ("mongodb://fixture-project", "MONGO_URI", "project_env")
    monkeypatch.setenv("MONGO_URI", "mongodb://fixture-environment")
    assert resolve_mongo_connection() == ("mongodb://fixture-environment", "MONGO_URI", "environment")
    monkeypatch.setenv("MONGODB_READONLY_URI", "mongodb://fixture-dedicated")
    assert resolve_mongo_connection()[1] == "MONGODB_READONLY_URI"


def test_reused_project_connection_executes_only_fixed_collection_reads(tmp_path, monkeypatch):
    import pymongo
    from chatbot import local_procasa_catalog as module
    events = []
    class Cursor:
        def sort(self, key, direction):
            events.append(("sort", key, direction))
            return self
        def batch_size(self, size):
            return self
        def __iter__(self):
            return iter([{"codigo": 1}])
    class Collection:
        def count_documents(self, query):
            events.append(("count", query))
            return 1
        def find(self, query, projection):
            events.append(("find", query, projection))
            return Cursor()
    class Client:
        @property
        def admin(self):
            return self
        def command(self, value):
            assert value == "ping"
            events.append(("ping",))
        def __getitem__(self, key):
            assert key == "URLS"
            return {"universo_cartera_prop360": Collection()}
        def close(self):
            events.append(("close",))
    monkeypatch.setattr(module, "resolve_mongo_connection", lambda: ("mongodb://fixture", "MONGO_URI", "environment"))
    monkeypatch.setattr(pymongo, "MongoClient", lambda *args, **kwargs: Client())
    monkeypatch.setattr(module, "sync_documents", lambda path, docs, **kwargs: {"count": len(docs)})
    assert module.sync_from_mongo(tmp_path / "catalog.db") == {"count": 1}
    assert [event[0] for event in events] == ["ping", "count", "find", "sort", "count", "close"]
    assert next(event[2] for event in events if event[0] == "find") == module.SOURCE_PROJECTION
