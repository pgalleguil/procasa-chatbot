from decimal import Decimal
import json
from pathlib import Path
import pytest

from scrapers.scraper_yapo.detail_filters import normalize_filters, check_detail_filters
from scrapers.scraper_yapo.pilot import _lookup_numeric
from scrapers.scraper_yapo.web_local import parse_request, build_command
from scrapers.scraper_yapo.local_recovery import scope_key


def test_legacy_launcher_delegates_to_local_web_ui(monkeypatch):
    from scrapers.scraper_yapo import launch_local, web_local

    calls = []
    monkeypatch.setattr(web_local, "main", lambda argv=None: calls.append(argv) or 17)

    assert launch_local.main(["--no-browser"]) == 17
    assert calls == [["--no-browser"]]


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
    search, batch, resume, dry, use_ai, ai_max_calls, ai_max_budget_usd, workers = parse_request(request())
    cmd = build_command(search, batch, resume, dry, tmp_path / "stop", use_ai=use_ai,
                        ai_max_calls=ai_max_calls, ai_max_budget_usd=ai_max_budget_usd, workers=workers)
    assert cmd.count("--comuna") == 2
    assert "--dry-run" in cmd and "--progress-json" in cmd
    assert "--max-pages" not in cmd and "--max-listings" not in cmd
    assert json.loads(cmd[cmd.index("--detail-filters-json")+1]) == {"bathrooms": ["2", None]}
    assert scope_key(search)["detail_filters"] == {"bathrooms": ["2", None]}
    assert not resume
    assert workers == 1 and cmd[cmd.index("--workers") + 1] == "1"


def test_web_ai_requires_explicit_bounded_budget(tmp_path):
    body = request(use_ai=True, ai_max_calls=187, ai_max_budget_usd=3.74)
    search, batch, resume, dry, use_ai, calls, budget, workers = parse_request(body)
    cmd = build_command(search, batch, resume, dry, tmp_path / "stop", use_ai=use_ai,
                        ai_max_calls=calls, ai_max_budget_usd=budget, workers=workers)
    assert "--use-ai" in cmd and cmd[cmd.index("--ai-max-calls") + 1] == "187"
    assert cmd[cmd.index("--ai-max-budget-usd") + 1] == "3.74"
    for bad in (request(use_ai=True, ai_max_calls=0, ai_max_budget_usd=0),
                request(use_ai=True, ai_max_calls=188, ai_max_budget_usd=3.74),
                request(use_ai=True, ai_max_calls=1, ai_max_budget_usd=3.75),
                request(use_ai=True, ai_max_calls=1, ai_max_budget_usd=True)):
        with pytest.raises(ValueError):
            parse_request(bad)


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
    assert 'id="workers"' in html and "workers:Number" in (ui / "app.js").read_text(encoding="utf-8")
    assert '<option value="1" selected>1 · Conservador</option>' in html
    assert 'workers:Number($("workers").value||1)' in (ui / "app.js").read_text(encoding="utf-8")
    assert '$("workers").value="1"' in (ui / "app.js").read_text(encoding="utf-8")
    assert "https://" not in html and (ui / "app.css").is_file()


def test_web_keeps_single_download_worker_by_default_and_in_command(tmp_path):
    workers = 1
    search, batch, resume, dry, use_ai, calls, budget, parsed_workers = parse_request(request(workers=workers))
    assert parsed_workers == workers
    cmd = build_command(search, batch, resume, dry, tmp_path / "stop", workers=parsed_workers)
    assert cmd[cmd.index("--workers") + 1] == str(workers)


@pytest.mark.parametrize("workers", [2, 3, 4])
def test_web_rejects_increased_download_workers_until_limits_are_verified(workers):
    with pytest.raises(ValueError, match="fijada temporalmente"):
        parse_request(request(workers=workers))


@pytest.mark.parametrize("workers", [0, 5, -1, 1.0, True, "2"])
def test_web_rejects_invalid_worker_limits(workers):
    with pytest.raises(ValueError):
        parse_request(request(workers=workers))
