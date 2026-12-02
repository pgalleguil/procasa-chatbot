from types import SimpleNamespace

import pytest

from scrapers.scraper_yapo import run_operational_search as operational
from scrapers.scraper_yapo.publication_date import normalize_publication_date
from scrapers.scraper_yapo.search_config import SearchConfig


def test_publication_dates_validate_and_never_invent():
    result = normalize_publication_date([{"raw": "30/11/2024", "source": "listing_attribute"}])
    assert result["fecha_publicacion"] == "2024-11-30"
    assert result["fecha_publicacion_status"] == "EXACTA"
    for value in ("31/02/2024", "hace 3 días"):
        assert not normalize_publication_date([{"raw": value, "source": "listing_attribute"}])["fecha_publicacion"]
    assert normalize_publication_date([])["fecha_publicacion_status"] == "NO_DISPONIBLE"
    assert normalize_publication_date([
        {"raw": "2024-11-30T12:00:00Z", "source": "metadata"},
        {"raw": "29/11/2024", "source": "label"},
    ])["fecha_publicacion_status"] == "CONFLICTO"


def _search(tmp_path, **kwargs):
    return SearchConfig(region="Región Metropolitana", communes=("Maipú",),
                        operation="venta", property_type="casa",
                        price_min=3000, price_max=6000, price_currency="UF",
                        live=True, output_dir=str(tmp_path), batch_id="test_full", **kwargs)


def test_operational_refuses_caps_and_wrong_collection(tmp_path):
    config = SimpleNamespace(mongo_uri="configured", mongo_db="yapo", mongo_collection="propiedades_captacion")
    with pytest.raises(ValueError):
        operational.run_operational_search(_search(tmp_path, max_pages=1), config)
    with pytest.raises(RuntimeError, match="Destino incorrecto"):
        operational.run_operational_search(_search(tmp_path), config)


@pytest.mark.parametrize("dry_run", [False, True])
def test_operational_persists_final_records_including_brokers(monkeypatch, tmp_path, dry_run):
    from scrapers.scraper_yapo import proxy_manager
    config = SimpleNamespace(mongo_uri="configured", mongo_db="URLS", mongo_collection="propiedades_captacion")
    monkeypatch.setattr(proxy_manager.ProxyManager, "from_config", lambda config: SimpleNamespace(
        provider="flashproxy", has_proxies=lambda: True))
    writes = []
    validated = []
    class Store:
        def __init__(self, config):
            pass
        def upsert_listing(self, payload):
            writes.append(payload)
            return {"upserted_id": "new", "matched_count": 0, "modified_count": 0}
        def _sanitize_payload(self, payload):
            validated.append(payload)
        def _yapo_identity_query(self, payload):
            return {}
    monkeypatch.setattr(operational, "MongoStore", Store)
    def fake_search(search, config, **kwargs):
        assert search.max_pages is None and search.max_listings is None
        assert kwargs["include_existing"] and kwargs["fresh_detail_only"]
        for state in ("CORREDOR_SEGURO", "INCIERTO", "DUEÑO_PROBABLE"):
            row = {"listing_id": state, "html_validation_status": "OK",
                   "classification": {"state": state}, "filter_status": "PASA"}
            kwargs["record_callback"](row, "preliminary")
            kwargs["record_callback"](row, "final")
        return {"pagination_complete": True, "listing_selection_complete": True,
                "search_filters_verified": True, "mongo_dedup_verified": True,
                "detail_processing_complete": True, "records_selected_for_processing": 3,
                "ads_discovered_unique": 3}
    monkeypatch.setattr(operational, "run_search", fake_search)
    result = operational.run_operational_search(_search(tmp_path), config, dry_run=dry_run)
    assert result["operational_complete"]
    assert result["mongo_writes"] == (0 if dry_run else 3)
    assert len(writes) == (0 if dry_run else 3)
    assert len(validated) == (3 if dry_run else 0)
    assert all(row["manual_review_required"] for row in writes + validated)


def test_yapo_operational_hold_cannot_be_bypassed_by_incierto_state():
    from captacion_assignment_eligibility import calculate_assignment_eligibility, apply_assignment_eligibility_fields
    doc = {"source_portal": "yapo", "listing_id": "12345678", "title": "Casa",
           "comuna": "Maipú", "classification": {"state": "INCIERTO"},
           "operational_collection_hold": True, "pipeline_complete": True}
    decision = calculate_assignment_eligibility(doc)
    assert not decision["assignment_ready"]
    assert "yapo_operational_collection_hold" in decision["assignment_block_reasons"]
    apply_assignment_eligibility_fields(doc)
    assert doc["classification"]["exclude_from_assignment"] is True


def test_confirmed_removed_yapo_never_assignable():
    from captacion_assignment_eligibility import calculate_assignment_eligibility
    doc = {"source_portal": "yapo", "listing_id": "12345678", "title": "Casa",
           "comuna": "Maipú", "classification": {"state": "INCIERTO"},
           "availability_status": "DESACTIVADO", "pipeline_complete": True}
    assert "yapo_listing_deactivated" in calculate_assignment_eligibility(doc)["assignment_block_reasons"]


def test_publication_date_explicit_label_and_not_updated():
    from bs4 import BeautifulSoup
    from scrapers.scraper_yapo.publication_date import publication_candidates
    soup = BeautifulSoup('<dl><dt>Publicado</dt><dd>28/11/2024</dd><dt>Actualizado</dt><dd>30/11/2024</dd></dl>', 'html.parser')
    result = normalize_publication_date(publication_candidates(soup, {"dateModified": "2024-11-30"}))
    assert result["fecha_publicacion"] == "2024-11-28"
