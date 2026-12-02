"""Reparse a saved Yapo pilot offline and compare classifier/data fields without MongoDB."""
from __future__ import annotations

import argparse
import json
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scrapers.scraper_yapo.classifier_rules import classify_yapo_batch
from scrapers.scraper_yapo.config import AppConfig
from scrapers.scraper_yapo.downloader import validate_html
from scrapers.scraper_yapo.enrich import _enrich_property_fields
from scrapers.scraper_yapo.extractor import extract_listing_fields
from scrapers.scraper_yapo.pilot import _apply_schema_price_fields, _audit_coverage
from scrapers.scraper_yapo.quality import calculate_quality_score
from scrapers.scraper_yapo.stratified_pilot import _predicted_class
from scrapers.scraper_yapo.uf_rate import refresh_config_uf


def _coverage(records: list[dict[str, Any]], source: str) -> dict[str, int]:
    checks = {
        "price_and_currency": lambda row: bool(row.get("price_value") and row.get("price_currency")),
        "exact_address": lambda row: bool(row.get("direccion_exacta")),
        "surface": lambda row: bool(row.get("m2_totales") or row.get("m2_construidos")),
        "description": lambda row: bool(str(row.get("description") or "").strip()),
        "photographs": lambda row: bool(row.get("images")),
        "contact_identity": lambda row: bool(row.get("publicador_visible") or row.get("contact_name")),
        "contact_buttons": lambda row: bool(row.get("contact_button_available")) if "contact_button_available" in row else bool(
            row.get("contact_phone_available") or row.get("contact_form_available") or row.get("contact_whatsapp_available")
        ),
        "usable_contact_data": lambda row: bool(row.get("contact_data_available") or row.get("contact_phone") or row.get("contact_email") or row.get("contact_whatsapp_url")),
        "usable_phone_data": lambda row: bool(row.get("contact_phone_data_available") or row.get("contact_phone")),
        "listing_link": lambda row: bool(row.get("canonical_url") or row.get("url")),
    }
    result = {}
    for name, predicate in checks.items():
        result[name] = sum(bool(predicate(row)) for row in records)
    return result


def reprocess_saved_pilot(input_path: Path, output_dir: Path) -> dict[str, Any]:
    started = time.perf_counter()
    saved = json.loads(input_path.read_text(encoding="utf-8"))
    if not isinstance(saved, list):
        raise ValueError("El JSON del lote debe contener un arreglo de publicaciones.")
    config = AppConfig()
    rate = refresh_config_uf(config)
    parsed: list[dict[str, Any]] = []
    missing_html = 0
    removed = 0
    invalid = 0
    offline_started = time.perf_counter()
    for old in saved:
        html_path = Path(str(old.get("html_path") or old.get("html_source_path") or ""))
        if not html_path.is_file():
            if (old.get("classification") or {}).get("state") == "AD_REMOVED":
                removed += 1
                parsed.append({
                    **old,
                    "classification": old.get("classification") or {
                        "state": "AD_REMOVED", "reason": "Anuncio eliminado confirmado en el lote anterior.", "evidence": []
                    },
                    "html_validation_status": "LISTING_REMOVED",
                    "availability_status": "NO_VERIFICADO",
                    "availability_source": "cache",
                    "availability_checked_at": "",
                })
                continue
            missing_html += 1
            continue
        html = html_path.read_text(encoding="utf-8", errors="replace")
        validation = validate_html(html)
        if validation["status"] == "LISTING_REMOVED":
            removed += 1
            parsed.append({
                **old,
                "classification": {"state": "AD_REMOVED", "reason": "HTML local confirma anuncio eliminado.", "evidence": [validation["reason"]]},
                "html_validation_status": "LISTING_REMOVED",
                "availability_status": "NO_VERIFICADO",
                "availability_source": "cache",
            })
            continue
        if validation["status"] != "OK":
            invalid += 1
            continue
        details = extract_listing_fields(html, source_url=str(old.get("url") or ""))
        details["publisher_profile_context"] = (old.get("details") or {}).get("publisher_profile_context") or old.get("publisher_profile_context") or {}
        details["discovery_comuna"] = old.get("discovery_comuna") or old.get("search_commune") or ""
        details = _enrich_property_fields(details, str(old.get("url") or ""), config.uf_valor_clp, config.uf_fecha)
        _apply_schema_price_fields(details, config)
        parsed.append({
            **old,
            **details,
            "url": str(old.get("url") or details.get("source_url") or ""),
            "canonical_url": str(details.get("canonical_url") or old.get("url") or ""),
            "details": details,
            "title": details.get("title") or "",
            "description": details.get("description") or details.get("descripcion") or "",
            "price_value": details.get("price_value") or "",
            "price_currency": details.get("price_currency") or "",
            "tipo_propiedad": old.get("tipo_propiedad") or details.get("tipo_propiedad") or "",
            "property_type": old.get("property_type") or old.get("tipo_propiedad") or "",
            "operation": old.get("operation") or old.get("operacion") or "",
            "images": details.get("images") or [],
            "m2_totales": details.get("m2_totales"),
            "m2_construidos": details.get("m2_construidos"),
            "direccion_exacta": details.get("direccion_exacta"),
            "contact_data_available": bool(details.get("contact_data_available")),
            "contact_button_available": bool(details.get("contact_button_available")),
            "contact_phone_data_available": bool(details.get("contact_phone_data_available")),
            "contact_phone_button_available": bool(details.get("contact_phone_button_available")),
            "availability_status": "NO_VERIFICADO",
            "availability_source": "cache",
            "availability_checked_at": "",
            "html_validation_status": "OK",
            "historic_html_snapshot_used": True,
        })

    offline_parse_seconds = time.perf_counter() - offline_started
    classifiable = [row for row in parsed if row.get("html_validation_status") == "OK"]
    new_classifications = classify_yapo_batch([row.get("details") or row for row in classifiable])
    for row, classification in zip(classifiable, new_classifications):
        row["classification"] = classification or {"state": "INCIERTO", "reason": "Clasificación no disponible.", "evidence": []}
        row["classification_evidence"] = row["classification"].get("evidence") or []
        row["publicador_visible"] = row.get("publicador_visible") or row.get("contact_name") or ""
        row["publisher_field_provenance"] = row.get("publisher_field_provenance") or {}
        row.update(calculate_quality_score(row))

    before = [row for row in saved if (row.get("classification") or {}).get("state") != "AD_REMOVED"]
    after = [row for row in parsed if row.get("html_validation_status") == "OK"]
    before_states = Counter(str((row.get("classification") or {}).get("state") or "unavailable") for row in saved)
    after_states = Counter(str((row.get("classification") or {}).get("state") or "unavailable") for row in parsed)
    reprocessed_by_id = {str(row.get("listing_id") or ""): row for row in after}
    transitions = Counter()
    for old in before:
        fresh = reprocessed_by_id.get(str(old.get("listing_id") or ""))
        if fresh is not None:
            transitions[(
                str((old.get("classification") or {}).get("state") or "unavailable"),
                str((fresh.get("classification") or {}).get("state") or "unavailable"),
            )] += 1
    old_family_records = sum(bool((row.get("classification") or {}).get("family_or_representative_signals")) for row in before)
    new_family_records = sum(bool((row.get("classification") or {}).get("family_or_representative_signals")) for row in after)
    old_broker_secure = sum((row.get("classification") or {}).get("state") == "CORREDOR_SEGURO" for row in before)
    new_broker_secure = sum((row.get("classification") or {}).get("state") == "CORREDOR_SEGURO" for row in after)
    old_broker_probable = sum((row.get("classification") or {}).get("state") == "CORREDOR_PROBABLE" for row in before)
    new_broker_probable = sum((row.get("classification") or {}).get("state") == "CORREDOR_PROBABLE" for row in after)
    quality_scores = [float(row["quality_score"]) for row in after if isinstance(row.get("quality_score"), (int, float))]
    before_contact_records = [row for row in saved if row.get("html_validation_status") == "OK"]
    summary = {
        "input_path": str(input_path),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mongo_reads": 0, "mongo_writes": 0, "portal_requests": 0,
        "total_saved_rows": len(saved), "valid_html_reprocessed": len(after),
        "removed_html": removed, "invalid_html": invalid, "missing_html": missing_html,
        "uf_value_clp": str(rate.value_clp), "uf_date": rate.rate_date.isoformat(),
        "uf_source": rate.source_url, "uf_retrieved_at": rate.retrieved_at,
        "offline_parse_seconds": round(offline_parse_seconds, 3),
        "classification_comparison": {
            "before_state_counts": dict(before_states),
            "after_state_counts": dict(after_states),
            "transitions": {f"{old} -> {new}": count for (old, new), count in transitions.items()},
            "family_or_representative_records_before": old_family_records,
            "family_or_representative_records_after": new_family_records,
            "corridor_seguro_before": old_broker_secure,
            "corridor_seguro_after": new_broker_secure,
            "corridor_probable_before": old_broker_probable,
            "corridor_probable_after": new_broker_probable,
            "human_labeled": 0,
            "precision": None,
            "confusion_matrix": "Pending independent human adjudication.",
        },
        "field_coverage_before": _coverage(before_contact_records, "before"),
        "field_coverage_after": _coverage(after, "after"),
        "quality_score_average_offline": round(sum(quality_scores) / len(quality_scores), 2) if quality_scores else None,
        "quality_score_availability_points_offline": 0,
        "quality_score_note": "Los HTML históricos no certifican disponibilidad actual; el componente de disponibilidad queda en cero.",
        "elapsed_seconds": round(time.perf_counter() - started, 3),
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "offline_reprocess_comparison.json"
    records_path = output_dir / "offline_reprocessed_records.json"
    report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    records_path.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), encoding="utf-8")
    summary["report_path"] = str(report_path)
    summary["records_path"] = str(records_path)
    report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reprocesa HTML local sin Yapo ni MongoDB; obtiene UF actual del SII.")
    parser.add_argument("input_json", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    result = reprocess_saved_pilot(args.input_json, args.output_dir)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["valid_html_reprocessed"] else 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
