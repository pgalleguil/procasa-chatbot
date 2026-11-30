"""Complete an underfilled commune quota with live, deduplicated Yapo results."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import os
from pathlib import Path
import sys
import time
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scrapers.scraper_yapo.classifier_rules import classify_yapo_batch
from scrapers.scraper_yapo.config import AppConfig
from scrapers.scraper_yapo.pilot import _audit_coverage, _quality_gate_summary, _reclassify_batch_by_exact_profile, run_search
from scrapers.scraper_yapo.proxy_manager import ProxyManager
from scrapers.scraper_yapo.search_config import SearchConfig
from scrapers.scraper_yapo.stratified_pilot import (
    _predicted_class,
    _stratum_key,
    calculate_confusion_matrix,
    write_human_review_sample,
)
from scrapers.scraper_yapo.quality import calculate_quality_score


# Five genuine additional candidates rebalance the commune totals to 60 each.
# Lo Prado casa/arriendo returned only 10 active search results after 16 pages;
# the other three Lo Prado cells still had unselected current candidates.
TOP_UP_PLAN = (
    ("Lo Prado", "venta", "casa", 2),
    ("Lo Prado", "venta", "departamento", 2),
    ("Lo Prado", "arriendo", "departamento", 1),
)
COMMUNE_DISPLAY = {
    "maipu": "Maipú", "pudahuel": "Pudahuel", "cerrillos": "Cerrillos",
    "estacion-central": "Estación Central", "lo-prado": "Lo Prado",
}


def _fill_search_stratum_metadata(record: dict[str, Any]) -> None:
    """Recover query-stratum labels for old removal stubs that lack detail fields."""
    source_url = str(record.get("source_search_url") or record.get("url") or "").casefold()
    path = urlparse(source_url).path
    if not record.get("search_operation"):
        if "alquiler" in path or "arriendo" in path:
            record["search_operation"] = "arriendo"
        elif "venta" in path:
            record["search_operation"] = "venta"
    if not record.get("search_property_type"):
        if "casas" in path or "propiedades-casas" in path or "/casa" in path:
            record["search_property_type"] = "casa"
        elif "apartamentos" in path or "departamentos" in path or "/depto" in path:
            record["search_property_type"] = "departamento"


def top_up_yapo_pilot(
    input_json: Path,
    output_dir: Path,
    config: AppConfig,
    *,
    html_cache_dir: Path | None = None,
    max_pages: int = 8,
    reuse_existing_topups: bool = False,
) -> dict[str, Any]:
    started = time.perf_counter()
    records = json.loads(input_json.read_text(encoding="utf-8"))
    if not isinstance(records, list) or len(records) != 295:
        raise ValueError("El top-up está diseñado para el piloto base actual de 295 registros.")
    if html_cache_dir is not None:
        config.html_dumps_dir = html_cache_dir
    config.ensure_layout()
    proxy = ProxyManager.from_config(config)
    if not proxy.has_proxies() or proxy.provider != "flashproxy":
        raise RuntimeError("El top-up requiere FlashProxy y se detuvo antes de abrir conexiones.")
    if not config.mongo_uri:
        raise RuntimeError("MONGO_URI ausente: no se pueden deduplicar los candidatos en modo de solo lectura.")

    output_dir.mkdir(parents=True, exist_ok=True)
    used_ids = {str(row.get("listing_id") or "") for row in records if row.get("listing_id")}
    used_urls = {str(row.get("canonical_url") or row.get("url") or "") for row in records}
    top_up_rows: list[dict[str, Any]] = []
    top_up_reports: list[dict[str, Any]] = []
    for commune, operation, property_type, quantity in TOP_UP_PLAN:
        suffix = f"{commune}_{operation}_{property_type}".replace(" ", "_").casefold()
        batch = f"yapo_pilot_300_20261130_topup_{suffix}"
        search = SearchConfig(
            region="Región Metropolitana", communes=(commune,), operation=operation,
            property_type=property_type, max_pages=max_pages, max_listings=quantity,
            candidate_pool_size=max(50, quantity * 20), output_dir=str(output_dir / "strata"),
            batch_id=batch, live=True,
        )
        if reuse_existing_topups:
            saved_summary_path = output_dir / "strata" / f"yapo_search_{batch}_summary.json"
            if not saved_summary_path.is_file():
                raise FileNotFoundError(f"Falta resumen guardado de top-up: {saved_summary_path.name}")
            result = json.loads(saved_summary_path.read_text(encoding="utf-8"))
        else:
            result = run_search(
                search,
                config,
                additional_existing_ids=used_ids,
                additional_existing_urls=used_urls,
                prioritize_new_with_control=True,
                historical_control_limit=0,
                verify_current_availability=True,
            )
        paths = result.get("files") or {}
        records_path = Path(result.get("records_json") or paths.get("records_json") or "")
        rows = json.loads(records_path.read_text(encoding="utf-8")) if records_path.is_file() else []
        top_up_rows.extend(rows)
        for row in rows:
            if row.get("listing_id"):
                used_ids.add(str(row["listing_id"]))
            if row.get("url") or row.get("canonical_url"):
                used_urls.add(str(row.get("canonical_url") or row.get("url")))
        top_up_reports.append({
            "commune": commune, "operation": operation, "property_type": property_type,
            "planned": quantity, "processed": len(rows),
            "new_selected": int(result.get("new_priority_selected") or 0),
            "historical_control_selected": int(result.get("historical_control_selected") or 0),
            "availability_counts": result.get("availability_status_counts") or {},
            "quality_score_average": result.get("quality_score_average"),
            "error_count": len(result.get("errors_or_blocks") or []),
            "batch_id": batch,
        })

    all_records = [*records, *top_up_rows]
    for row in all_records:
        _fill_search_stratum_metadata(row)
    classifiable = [
        row for row in all_records
        if str(row.get("html_validation_status") or "").upper() not in {"BLOCKED", "INVALID", "LISTING_REMOVED"}
    ]
    classifications = classify_yapo_batch([row.get("details") or row for row in classifiable])
    for row, classification in zip(classifiable, classifications):
        row["classification"] = classification or {
            "state": "INCIERTO", "reason": "Clasificación determinista no disponible.", "evidence": [],
        }
        row["classification_evidence"] = row["classification"].get("evidence") or []
    _reclassify_batch_by_exact_profile(all_records)
    for row in all_records:
        row.update(calculate_quality_score(row))

    commune_counts = Counter(
        COMMUNE_DISPLAY.get(
            str(row.get("search_commune") or row.get("comuna_slug") or row.get("comuna") or "").casefold(),
            str(row.get("search_commune") or row.get("comuna") or ""),
        )
        for row in all_records
    )
    cell_counts = Counter(_stratum_key(row) for row in all_records)
    id_counts = Counter(str(row.get("listing_id") or "") for row in all_records)
    url_counts = Counter(str(row.get("canonical_url") or row.get("url") or "") for row in all_records)
    states = Counter(str((row.get("classification") or {}).get("state") or "unavailable") for row in all_records)
    availability = Counter(str(row.get("availability_status") or "NO_VERIFICADO") for row in all_records)
    scores = [float(row["quality_score"]) for row in all_records if isinstance(row.get("quality_score"), (int, float))]
    score_components = {
        key: {
            "score": round(sum(
                float((row.get("quality_score_components") or {}).get(key, {}).get("score", 0))
                for row in all_records if row.get("quality_score_status") == "scored"
            ) / len(scores), 2) if scores else None,
            "max": maximum,
        }
        for key, maximum in {"integrity": 30, "identity": 20, "availability": 20, "extraction": 30}.items()
    }
    base_summary_path = input_json.with_name(input_json.name.replace("records.json", "summary.json"))
    base_summary = json.loads(base_summary_path.read_text(encoding="utf-8"))
    base_contact = base_summary.get("contact_metrics") or {}
    button_count = sum(bool(row.get("contact_phone_button_available")) for row in all_records)
    usable_contact_count = sum(bool(row.get("contact_data_available")) for row in all_records)
    contact_metrics = {
        **base_contact,
        "buttons_found": button_count,
        "eligible_for_reveal": button_count,
        "sample_size_target": 60,
        "sampled_for_reveal": int(base_contact.get("attempted") or 0),
        "not_sampled": max(0, button_count - int(base_contact.get("attempted") or 0)),
        "contact_data_count_all_records": usable_contact_count,
        "top_up_contact_reveals_attempted": 0,
        "messages_sent": 0,
        "forms_submitted": 0,
        "tel_links_followed": 0,
    }
    family_signal_records = sum(bool((row.get("classification") or {}).get("family_or_representative_signals")) for row in all_records)
    broker_records = [row for row in all_records if str((row.get("classification") or {}).get("state") or "").startswith("CORREDOR")]
    broker_with_evidence = sum(bool((row.get("classification") or {}).get("broker_evidence") or (row.get("classification") or {}).get("evidence")) for row in broker_records)
    contradictions = sum(bool((row.get("classification") or {}).get("contradictions")) for row in all_records)
    base_stratum_elapsed = sum(float(row.get("elapsed_seconds") or 0) for row in base_summary.get("strata") or [])
    output_review = output_dir / "yapo_pilot_300_20261130_rebalanced_human_review_sample.csv"
    review = write_human_review_sample(all_records, output_review, sample_size=60, seed=220)
    quality_qa = _quality_gate_summary(all_records, [])
    cell_quota_met = all(value == 15 for value in cell_counts.values()) and len(cell_counts) == 20
    commune_quota_met = len(all_records) == 300 and all(commune_counts.get(name, 0) == 60 for name in (
        "Maipú", "Pudahuel", "Cerrillos", "Estación Central", "Lo Prado",
    ))
    unique_records = len(all_records) == len({str(row.get("listing_id") or "") for row in all_records})
    no_duplicate_urls = len(all_records) == len({str(row.get("canonical_url") or row.get("url") or "") for row in all_records})
    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mode": "live_read_only_commune_rebalanced",
        "base_input": str(input_json),
        "target_total": 300,
        "processed_total": len(all_records),
        "sample_complete": commune_quota_met and unique_records and no_duplicate_urls,
        "exact_15_per_cell": cell_quota_met,
        "commune_balanced_60_each": commune_quota_met,
        "commune_counts": dict(commune_counts),
        "cell_counts": {
            " | ".join((COMMUNE_DISPLAY.get(key[0], key[0]), key[1], key[2])): value
            for key, value in sorted(cell_counts.items())
        },
        "rebalancing_reason": "Lo Prado casa/arriendo solo tuvo 10 resultados tras 16 páginas; cinco resultados nuevos se buscaron en tres celdas restantes de Lo Prado para conservar 60 por comuna.",
        "top_up_plan": top_up_reports,
        "new_selected_total": int(base_summary.get("new_selected_total") or 0)
        + sum(row["new_selected"] for row in top_up_reports),
        "historical_control_selected_total": int(base_summary.get("historical_control_selected_total") or 0)
        + sum(row["historical_control_selected"] for row in top_up_reports),
        "availability_status_counts": dict(availability),
        "classification_state_counts": dict(states),
        "classification_audit_metrics": {"human_labels": 0, "precision": None, "recall": None},
        "confusion_matrix": calculate_confusion_matrix(all_records),
        "human_review_sample": review,
        "contact_metrics": contact_metrics,
        "contact_button_count": button_count,
        "usable_contact_data_count": usable_contact_count,
        "family_or_representative_signal_record_count": family_signal_records,
        "broker_prediction_count": len(broker_records),
        "broker_predictions_with_evidence": broker_with_evidence,
        "broker_evidence_coverage_percent": round(100 * broker_with_evidence / len(broker_records), 2) if broker_records else None,
        "records_with_classifier_contradictions": contradictions,
        "data_quality_coverage": _audit_coverage(all_records),
        "quality_score_average": round(sum(scores) / len(scores), 2) if scores else None,
        "quality_score_components": score_components,
        "quality_score_records": len(scores),
        "quality_score_excluded_records": sum(row.get("quality_score_status") != "scored" for row in all_records),
        "quality_score_formula_version": "yapo-quality-v1",
        "duplicate_listing_id_count": sum(count - 1 for key, count in id_counts.items() if key and count > 1),
        "duplicate_canonical_url_count": sum(count - 1 for key, count in url_counts.items() if key and count > 1),
        "current_url_change_count": sum(bool(row.get("availability_url_changed")) for row in all_records),
        "resolved_url_change_count": sum(bool(row.get("url_changed_after_fetch")) for row in all_records),
        "mongo_writes": 0, "assignment_runs": 0, "distribution_runs": 0,
        "notifications": 0, "deepseek_calls": 0,
        "quality_qa": quality_qa,
        "sampling_qa": "PASSED_COMMUNE_BALANCED" if commune_quota_met else "FAILED_TARGET_OR_COMMUNE_QUOTA",
        "quality_score_note": "Documental; no es probabilidad de propietario.",
        "contact_reveal_note": "Revelación del botón de llamada limitada a la muestra balanceada de 60 del piloto base; los cinco top-ups mantienen botones y datos utilizables por separado.",
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "base_stratum_scrape_elapsed_seconds_sum": round(base_stratum_elapsed, 3),
        "base_finalization_elapsed_seconds": base_summary.get("elapsed_seconds"),
        "files": {
            "records_json": str(output_dir / "yapo_pilot_300_20261130_rebalanced_records.json"),
            "summary_json": str(output_dir / "yapo_pilot_300_20261130_rebalanced_summary.json"),
            "human_review_csv": str(output_review),
        },
    }
    summary["mongo_reads_only"] = True
    summary["sample_size_new_priority"] = summary["new_selected_total"]
    summary_path = Path(summary["files"]["summary_json"])
    records_path = Path(summary["files"]["records_json"])
    records_path.write_text(json.dumps(all_records, ensure_ascii=False, indent=2), encoding="utf-8")
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Top-up de 5 anuncios reales de Lo Prado para equilibrar 60 por comuna.")
    parser.add_argument("input_json", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--html-cache-dir", type=Path, default=None)
    parser.add_argument("--reuse-existing-topups", action="store_true", help="Recalcula el agregado desde top-ups guardados sin consultar Yapo.")
    args = parser.parse_args(argv)
    result = top_up_yapo_pilot(
        args.input_json, args.output_dir, AppConfig(), html_cache_dir=args.html_cache_dir,
        reuse_existing_topups=args.reuse_existing_topups,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("sample_complete") and result.get("quality_qa", {}).get("qa_verdict") == "PASSED_QA" else 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
