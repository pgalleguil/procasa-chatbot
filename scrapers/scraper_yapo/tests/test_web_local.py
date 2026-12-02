from decimal import Decimal
import json
from pathlib import Path
import pytest

from scrapers.scraper_yapo.detail_filters import normalize_filters, check_detail_filters
from scrapers.scraper_yapo.pilot import _lookup_numeric
from scrapers.scraper_yapo.web_local import parse_request, build_command
from scrapers.scraper_yapo.local_recovery import scope_key


def test_detail_filters_are_optional_and_ranges_strict():
    assert normalize_filters({"parking": ["", ""], "keywords": ""}) == {}
    assert normalize_filters({"parking": ["1", ""], "bedrooms": ["", 4]}) == {
        "parking": ["1", None], "bedrooms": [None, "4"]}
    for bad in ({"parking": [3, 1]}, {"bedrooms": [1.5, 4]}, {"built_m2": ["NaN", None]}, {"unknown": [1, 2]}):
        with pytest.raises(ValueError):
            normalize_filters(bad)


def test_total_built_and_useful_not_interchangeable():
    filters = normalize_filters({"built_m2": [90, 120], "total_m2": [180, 250]})
    row = {"m2_construidos": 100, "attributes": {"Superficie útil": "100 m²", "Superficie total": "200 m²"}}
    checks = check_detail_filters(filters, row, _lookup_numeric)
    assert checks["detail_built_m2"]["status"] == "pendiente"
    assert checks["detail_total_m2"]["status"] == "pasa"
    row["attributes"]["Superficie construida"] = "110 m²"
    checks = check_detail_filters(filters, row, _lookup_numeric)
    assert checks["detail_built_m2"]["status"] == "pasa"
    assert checks["detail_built_m2"]["observed"] == "110"


def test_missing_values_pending_and_exclusions_not_guessed():
    f = normalize_filters({"parking": [1, None], "bathrooms": [2, None],
                           "keywords": "jardín, piscina", "exclude": "remate"})
    row = {"title": "Casa con jardín", "description": "Amplia casa con piscina.", "banos": 2}
    checks = check_detail_filters(f, row, _lookup_numeric)
    assert checks["detail_parking"]["status"] == "pendiente"
    assert checks["detail_bathrooms"]["status"] == "pasa"
    assert checks["detail_keywords"]["status"] == "pasa"
    assert checks["detail_exclude"]["status"] == "pasa"
    row["descripcion_is_truncated"] = True
    assert check_detail_filters(f, row, _lookup_numeric)["detail_exclude"]["status"] == "pendiente"
    row["description"] = "Casa en remate"
    assert check_detail_filters(f, row, _lookup_numeric)["detail_exclude"]["status"] == "fuera_de_filtro"


def request(**updates):
    return {"region": "region-metropolitana", "communes": ["Maipú", "Pudahuel"],
            "operation": "venta", "property_type": "casa", "currency": "UF",
            "price_min": "3000", "price_max": "6000", "detail_filters": {"bathrooms": ["2", ""]},
            "dry_run": True, "authorized": True, **updates}


def test_web_builds_exact_cli_and_scope_without_arbitrary_commands(tmp_path):
    search, batch, resume, dry = parse_request(request())
    cmd = build_command(search, batch, resume, dry, tmp_path / "stop")
    assert cmd.count("--comuna") == 2
    assert "--dry-run" in cmd and "--progress-json" in cmd
    assert "--max-pages" not in cmd and "--max-listings" not in cmd
    assert json.loads(cmd[cmd.index("--detail-filters-json")+1]) == {"bathrooms": ["2", None]}
    assert scope_key(search)["detail_filters"] == {"bathrooms": ["2", None]}
    assert not resume


@pytest.mark.parametrize("bad", [
    {"authorized": False}, {"dry_run": "false"}, {"communes": []},
    {"resume": True, "batch_id": "../outside"}, {"command": "anything"},
])
def test_web_rejects_unsafe_or_unconfirmed_requests(bad):
    with pytest.raises(ValueError):
        parse_request(request(**bad))


def test_web_source_assets_exist_and_have_no_external_script():
    ui = Path(__file__).resolve().parents[1] / "web_ui"
    html = (ui / "index.html").read_text(encoding="utf-8")
    assert "__LOCAL_TOKEN__" in html and 'src="/app.js"' in html
    assert "https://" not in html and (ui / "app.css").is_file()
