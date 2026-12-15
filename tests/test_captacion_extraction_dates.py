from datetime import datetime, timezone
from pathlib import Path

from api_captacion import extraction_date_display
from captacion_visibility import (
    _CURRENT_EXTRACTION_VERSIONS,
    captacion_extraction_datetime,
    captacion_extraction_date_expression,
    captacion_display_date_expression,
)


def _doc(**fields):
    return {
        "origen": "yapo",
        "first_seen": "2026-11-04T17:39:26+00:00",
        "updated_at": "2026-12-15T12:00:00+00:00",
        "batch_id": "operational_maipu_casa_uf3000_6000_20261202",
        "yapo_batch_classification": {
            "classifier_version": _CURRENT_EXTRACTION_VERSIONS["yapo"][0],
            "classified_at": "2026-12-02T16:00:42+00:00",
        },
        "yapo_local_processing_recovery": {"processed_at": "2026-12-14T16:00:00Z"},
        **fields,
    }


def test_new_extraction_prefers_canonical_date_over_historical_and_recovery():
    doc = _doc(fecha_extraccion_at="2026-12-02T13:06:17Z")
    assert captacion_extraction_datetime(doc) == datetime(2026, 12, 2, 13, 6, 17, tzinfo=timezone.utc)
    assert extraction_date_display(doc) == "02-12-2026"
    assert doc["first_seen"].startswith("2026-11-04")


def test_fallback_is_only_classification_and_missing_is_not_invented():
    assert extraction_date_display(_doc(fecha_extraccion_at="invalid")) == "02-12-2026"
    assert captacion_extraction_datetime(_doc(yapo_batch_classification={
        "classifier_version": _CURRENT_EXTRACTION_VERSIONS["yapo"][0]})) is None
    assert extraction_date_display(_doc(origen="toctoc", fecha_extraccion_at="2026-12-02T12:00:00Z")) == ""


def test_sort_expression_and_ui_share_the_current_provenance_contract():
    expr = captacion_extraction_date_expression()
    assert expr["$ifNull"][0]["$convert"]["input"] == "$fecha_extraccion_at"
    assert expr["$ifNull"][1]["$convert"]["input"] == "$yapo_batch_classification.classified_at"
    assert captacion_display_date_expression()["$cond"][1:] == [expr, "$captacion_sort_date"]
    root = Path(__file__).resolve().parents[1]
    source = (root / "api_captacion.py").read_text(encoding="utf-8")
    assert '"fecha_extraccion_at": 1' in source
    assert 'if "captacion_sort_date" in list_sort' in source
    assert 'fecha_ref = (captacion_extraction_datetime(doc) if is_current_extraction' in source
    template = (root / "templates/captacion_list.html").read_text(encoding="utf-8")
    assert template.count("{% if item.fecha_es_extraccion %}") == 2
