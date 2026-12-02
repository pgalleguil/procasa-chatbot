"""Controlled 20-stratum Yapo pilot and independent-review sampling helpers."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

try:
    from .classifier_rules import classify_yapo_batch
    from .config import AppConfig
    from .pilot import _audit_coverage, _quality_gate_summary, _reclassify_batch_by_exact_profile, _save_search_outputs, run_search
    from .proxy_manager import ProxyManager
    from .publisher_profile import enrich_batch_publisher_profiles
    from .search_config import SearchConfig
    from .uf_rate import chile_today
except ImportError:  # direct script execution
    from scrapers.scraper_yapo.classifier_rules import classify_yapo_batch
    from scrapers.scraper_yapo.config import AppConfig
    from scrapers.scraper_yapo.pilot import _audit_coverage, _quality_gate_summary, _reclassify_batch_by_exact_profile, _save_search_outputs, run_search
    from scrapers.scraper_yapo.proxy_manager import ProxyManager
    from scrapers.scraper_yapo.publisher_profile import enrich_batch_publisher_profiles
    from scrapers.scraper_yapo.search_config import SearchConfig
    from scrapers.scraper_yapo.uf_rate import chile_today


COMMUNES = ("Maipú", "Pudahuel", "Cerrillos", "Estación Central", "Lo Prado")
PROPERTY_TYPES = ("casa", "departamento")
OPERATIONS = ("venta", "arriendo")
DEFAULT_CANDIDATE_POOL_SIZE = 160
PREDICTED_CLASSES = ("DUEÑO", "CORREDOR_SEGURO", "CORREDOR_PROBABLE", "INCIERTO", "AD_REMOVED")


def _predicted_class(state: Any) -> str:
    value = str(state or "").upper()
    if value.startswith("DUEÑO"):
        return "DUEÑO"
    if value == "CORREDOR_SEGURO":
        return "CORREDOR_SEGURO"
    if value.startswith("CORREDOR"):
        return "CORREDOR_PROBABLE"
    if value == "AD_REMOVED":
        return "AD_REMOVED"
    return "INCIERTO"


def _stratum_key(record: dict[str, Any]) -> tuple[str, str, str]:
    commune = str(record.get("search_commune") or record.get("comuna_slug") or record.get("comuna") or "").casefold()
    operation = str(record.get("search_operation") or record.get("operation") or record.get("operacion") or "").casefold()
    property_type = str(record.get("search_property_type") or record.get("property_type") or record.get("tipo_propiedad") or "").casefold()
    return commune, operation, property_type


def _stable_order(items: Iterable[dict[str, Any]], seed: int, suffix: str = "") -> list[dict[str, Any]]:
    return sorted(
        items,
        key=lambda row: hashlib.sha256(
            f"{seed}:{suffix}:{row.get('listing_id') or row.get('url') or ''}".encode("utf-8")
        ).hexdigest(),
    )


def _load_completed_stratum(
    summary_path: Path, target: int, minimum_candidate_pool_size: int = 0,
    require_page_depth_balanced: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """Load a fully completed stratum for safe continuation after a portal pause."""
    if not summary_path.is_file():
        return None
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        records_path = Path(str(
            summary.get("records_json")
            or (summary.get("files") or {}).get("records_json")
            or ""
        ))
        if (
            summary.get("controlled_sample_complete") is not True
            or int(summary.get("controlled_sample_processed") or 0) != target
            or int(summary.get("candidate_pool_size") or 0) < minimum_candidate_pool_size
            or (require_page_depth_balanced and summary.get("page_depth_balanced") is not True)
            or not records_path.is_file()
        ):
            return None
        records = json.loads(records_path.read_text(encoding="utf-8"))
        return (summary, records) if isinstance(records, list) and len(records) == target else None
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _effective_candidate_pool_size(requested: int, max_pages: int) -> int:
    """Keep enough candidates to reach deep-page listings when at least 6 pages are allowed."""
    return max(requested, max_pages * 20 if max_pages >= 6 else requested)


def build_human_review_sample(
    records: list[dict[str, Any]],
    *,
    sample_size: int = 60,
    seed: int = 220,
) -> list[dict[str, Any]]:
    """Build a repeatable sample balanced across commune/type/operation and predicted state."""
    eligible = [row for row in records if _predicted_class((row.get("classification") or {}).get("state")) != "AD_REMOVED"]
    if not eligible or sample_size <= 0:
        return []
    target = min(sample_size, len(eligible))
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in eligible:
        groups[_stratum_key(row)].append(row)
    group_keys = sorted(groups)
    base_quota, remainder = divmod(target, len(group_keys))
    selected: list[dict[str, Any]] = []
    selected_ids: set[str] = set()

    for group_index, key in enumerate(group_keys):
        quota = base_quota + (1 if group_index < remainder else 0)
        group = groups[key]
        buckets = {
            label: _stable_order(
                [row for row in group if _predicted_class((row.get("classification") or {}).get("state")) == label],
                seed,
                f"{key}:{label}",
            )
            for label in PREDICTED_CLASSES
        }
        picked: list[dict[str, Any]] = []
        while len(picked) < quota and any(buckets.values()):
            for label in PREDICTED_CLASSES:
                if buckets[label] and len(picked) < quota:
                    picked.append(buckets[label].pop(0))
        for row in picked:
            key_id = str(row.get("listing_id") or row.get("url") or "")
            if key_id and key_id not in selected_ids:
                selected.append(row)
                selected_ids.add(key_id)

    if len(selected) < target:
        remaining = [
            row for row in _stable_order(eligible, seed, "fill")
            if str(row.get("listing_id") or row.get("url") or "") not in selected_ids
        ]
        selected.extend(remaining[:target - len(selected)])
    return selected[:target]


def calculate_confusion_matrix(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Calculate owner/broker/uncertain confusion metrics after independent labels are supplied."""
    labels = ("DUEÑO", "CORREDOR", "INCIERTO")
    matrix = {pred: {actual: 0 for actual in labels} for pred in labels}
    count = 0
    ignored = 0
    aliases = {
        "OWNER": "DUEÑO", "OWNER_PROBABLE": "DUEÑO", "DUEÑO_PROBABLE": "DUEÑO", "DUEÑO_SEGURO": "DUEÑO",
        "BROKER": "CORREDOR", "CORREDOR_PROBABLE": "CORREDOR", "CORREDOR_SEGURO": "CORREDOR",
        "UNCERTAIN": "INCIERTO", "INCIERTO": "INCIERTO",
    }
    for row in records:
        raw_label = str(row.get("human_label") or row.get("adjudicated_class") or "").strip().upper()
        actual = aliases.get(raw_label, raw_label)
        if actual not in labels:
            ignored += 1
            continue
        predicted = _predicted_class((row.get("classification") or {}).get("state") or row.get("predicted_state"))
        if predicted == "AD_REMOVED":
            ignored += 1
            continue
        predicted_bucket = "CORREDOR" if predicted.startswith("CORREDOR") else predicted
        matrix[predicted_bucket][actual] += 1
        count += 1
    correct = sum(matrix[label][label] for label in labels)
    precision = {}
    recall = {}
    for label in labels:
        predicted_total = sum(matrix[label].values())
        actual_total = sum(matrix[pred][label] for pred in labels)
        precision[label] = round(matrix[label][label] / predicted_total, 4) if predicted_total else None
        recall[label] = round(matrix[label][label] / actual_total, 4) if actual_total else None
    return {
        "status": "CALCULATED" if count else "AWAITING_HUMAN_LABELS",
        "n_labeled": count,
        "ignored_or_unlabeled": ignored,
        "labels": list(labels),
        "matrix_predicted_rows_human_columns": matrix,
        "accuracy": round(correct / count, 4) if count else None,
        "precision_by_predicted_class": precision,
        "recall_by_human_class": recall,
    }


def write_human_review_sample(
    records: list[dict[str, Any]],
    output_path: Path,
    *,
    sample_size: int = 60,
    seed: int = 220,
) -> dict[str, Any]:
    sample = build_human_review_sample(records, sample_size=sample_size, seed=seed)
    fields = (
        "listing_id", "url", "current_canonical_url", "search_commune", "operation", "property_type",
        "sample_selection_role", "mongo_existing_match", "title", "description", "publicador_visible",
        "seller_type", "listing_advertiser_type", "predicted_state", "prediction_reason",
        "classification_evidence", "family_or_representative_signals", "contradictions",
        "contact_button_available", "contact_data_available", "contact_phone_data_available",
        "contact_email_data_available", "contact_whatsapp_data_available", "availability_status",
        "availability_source", "availability_checked_at", "human_label", "human_availability_label",
        "reviewer_id", "reviewed_at", "review_notes",
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for record in sample:
            classification = record.get("classification") or {}
            writer.writerow({
                **record,
                "predicted_state": classification.get("state") or "",
                "prediction_reason": classification.get("reason") or classification.get("classification_reason") or "",
                "classification_evidence": json.dumps(record.get("classification_evidence") or classification.get("evidence") or [], ensure_ascii=False),
                "family_or_representative_signals": json.dumps(classification.get("family_or_representative_signals") or [], ensure_ascii=False),
                "contradictions": json.dumps(classification.get("contradictions") or [], ensure_ascii=False),
                "human_label": "",
                "human_availability_label": "",
                "reviewer_id": "",
                "reviewed_at": "",
                "review_notes": "",
            })
    return {
        "path": str(output_path),
        "sample_size": len(sample),
        "seed": seed,
        "strata_count": len({_stratum_key(row) for row in sample}),
        "predicted_class_counts": dict(Counter(_predicted_class((row.get("classification") or {}).get("state")) for row in sample)),
        "human_labels_complete": False,
    }


def _apply_revealed_phone(record: dict[str, Any], revealed: dict[str, Any]) -> None:
    if not revealed.get("success") or not revealed.get("phone"):
        return
    phone = str(revealed["phone"])
    normalized = str(revealed.get("normalized") or "")
    record.update({
        "contact_phone": phone,
        "contact_phone_normalized": normalized,
        "contact_phone_available": True,
        "contact_phone_data_available": True,
        "contact_data_available": True,
        "contact_available": True,
        "contact_phone_source": str(revealed.get("source") or "portal_show_phone"),
        "contact_phone_obtained_at": datetime.now(timezone.utc).isoformat(),
    })
    details = record.get("details") if isinstance(record.get("details"), dict) else {}
    details.update({
        "contact_phone": phone,
        "contact_phone_normalized": normalized,
        "contact_phone_available": True,
        "contact_phone_data_available": True,
        "contact_data_available": True,
    })
    record["details"] = details


def _select_contact_reveal_sample(
    records: list[dict[str, Any]], *, sample_size: int = 60, seed: int = 220,
) -> list[dict[str, Any]]:
    """Choose a deterministic, balanced phone-reveal subset across all pilot strata."""
    candidates = [row for row in records if row.get("contact_phone_button_available")]
    if sample_size <= 0 or not candidates:
        return []
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in candidates:
        groups[_stratum_key(row)].append(row)
    keys = sorted(groups)
    target = min(sample_size, len(candidates))
    base_quota, remainder = divmod(target, len(keys))
    selected: list[dict[str, Any]] = []
    selected_keys: set[str] = set()
    leftovers: list[dict[str, Any]] = []
    for index, key in enumerate(keys):
        quota = base_quota + (1 if index < remainder else 0)
        ordered = _stable_order(groups[key], seed, f"contact-reveal:{key}")
        picked = ordered[:quota]
        selected.extend(picked)
        selected_keys.update(str(row.get("listing_id") or row.get("url") or "") for row in picked)
        leftovers.extend(ordered[quota:])
    if len(selected) < target:
        selected.extend(
            row for row in _stable_order(leftovers, seed, "contact-reveal:fill")
            if str(row.get("listing_id") or row.get("url") or "") not in selected_keys
        )
        selected = selected[:target]
    return selected


def _reveal_contact_phones(
    records: list[dict[str, Any]], config: AppConfig, *, sample_size: int = 60, seed: int = 220,
) -> dict[str, Any]:
    eligible = [row for row in records if row.get("contact_phone_button_available")]
    candidates = _select_contact_reveal_sample(records, sample_size=sample_size, seed=seed)
    result = {
        "buttons_found": len(eligible), "eligible_for_reveal": len(eligible),
        "sample_size_target": sample_size, "sampled_for_reveal": len(candidates),
        "not_sampled": max(0, len(eligible) - len(candidates)), "sample_seed": seed,
        "attempted": 0, "phones_obtained": 0,
        "not_obtained": 0, "skipped_after_block": 0, "stopped_after_block": False,
        "errors": {}, "method": "Yapo show-phone button via Playwright/FlashProxy",
        "sampling": "deterministic_equal_quota_per_commune_operation_property_type",
        "messages_sent": 0, "forms_submitted": 0, "tel_links_followed": 0,
    }
    proxy_manager = ProxyManager.from_config(config)
    if not candidates:
        return result
    if not proxy_manager.has_proxies() or proxy_manager.provider != "flashproxy":
        result["errors"]["flashproxy_unavailable"] = len(candidates)
        result["not_obtained"] = len(candidates)
        return result
    try:
        from .extract_yapo_contact_phone import YapoShowPhoneRevealer
    except ImportError:
        from scrapers.scraper_yapo.extract_yapo_contact_phone import YapoShowPhoneRevealer

    proxy = proxy_manager.next_proxy()
    try:
        if proxy is None:
            raise RuntimeError("FLASHPROXY_REQUIRED")
        with YapoShowPhoneRevealer(proxy.url) as revealer:
            for index, record in enumerate(candidates):
                result["attempted"] += 1
                reveal = revealer.reveal(str(record.get("url") or ""))
                if reveal.get("success"):
                    _apply_revealed_phone(record, reveal)
                    result["phones_obtained"] += 1
                else:
                    result["not_obtained"] += 1
                    error = str(reveal.get("error") or "unknown")
                    result["errors"][error] = result["errors"].get(error, 0) + 1
                    if reveal.get("blocked"):
                        result["stopped_after_block"] = True
                        break
                if index + 1 < len(candidates):
                    time.sleep(0.6)
    except Exception as exc:
        error = type(exc).__name__
        result["errors"][error] = result["errors"].get(error, 0) + max(0, len(candidates) - result["attempted"])
        result["not_obtained"] += max(0, len(candidates) - result["attempted"])
    result["skipped_after_block"] = max(0, len(candidates) - result["attempted"]) if result["stopped_after_block"] else 0
    return result


def run_stratified_pilot(
    config: AppConfig,
    output_dir: str | Path,
    *,
    target_per_stratum: int = 15,
    candidate_pool_size: int = DEFAULT_CANDIDATE_POOL_SIZE,
    historical_control_per_stratum: int = 3,
    max_pages: int = 8,
    inter_stratum_delay_seconds: float = 30.0,
    batch_id: str = "yapo-pilot-300",
    reveal_contact_data: bool = True,
    human_review_size: int = 60,
    human_review_seed: int = 220,
) -> dict[str, Any]:
    """Run the five-commune, house/apartment, sale/rent sample with RO Mongo reads."""
    if target_per_stratum < 1 or candidate_pool_size < target_per_stratum:
        raise ValueError("El pool debe ser mayor o igual al objetivo de cada estrato.")
    if historical_control_per_stratum < 0 or max_pages < 1 or not 0 <= inter_stratum_delay_seconds <= 300:
        raise ValueError("Controles históricos y páginas fuera de rango.")
    candidate_pool_size_requested = candidate_pool_size
    candidate_pool_size = _effective_candidate_pool_size(candidate_pool_size, max_pages)
    proxy_manager = ProxyManager.from_config(config)
    if not proxy_manager.has_proxies() or proxy_manager.provider != "flashproxy":
        raise ValueError("El piloto estratificado exige FlashProxy configurado; se bloqueó antes de abrir conexiones.")
    if not config.mongo_uri:
        raise ValueError("El piloto estratificado requiere MONGO_URI para priorizar nuevos avisos con lecturas de deduplicación.")
    out = Path(output_dir).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    per_stratum_profile_limit = int(getattr(config, "yapo_profile_max_profiles", 12) or 0)
    config.yapo_profile_max_profiles = 0
    used_ids: set[str] = set()
    used_urls: set[str] = set()
    records: list[dict[str, Any]] = []
    strata: list[dict[str, Any]] = []
    failures: list[str] = []
    total_target = len(COMMUNES) * len(PROPERTY_TYPES) * len(OPERATIONS) * target_per_stratum
    resumed_strata = 0
    stopped_on_portal_block = False

    for commune in COMMUNES:
        for property_type in PROPERTY_TYPES:
            for operation in OPERATIONS:
                suffix = re.sub(r"[^a-z0-9]+", "_", f"{commune}_{property_type}_{operation}".casefold()).strip("_")
                stratum_batch_id = f"{batch_id}_{suffix}"
                saved_summary_path = out / "strata" / f"yapo_search_{stratum_batch_id}_summary.json"
                saved = _load_completed_stratum(
                    saved_summary_path, target_per_stratum,
                    minimum_candidate_pool_size=candidate_pool_size,
                    require_page_depth_balanced=True,
                )
                if saved:
                    saved_summary, batch_records = saved
                    for record in batch_records:
                        listing_id = str(record.get("listing_id") or "")
                        url = str(record.get("url") or record.get("canonical_url") or "")
                        if listing_id:
                            used_ids.add(listing_id)
                        if url:
                            used_urls.add(url)
                    records.extend(batch_records)
                    strata.append({
                        "commune": commune, "operation": operation, "property_type": property_type,
                        "target": target_per_stratum, "processed": len(batch_records),
                        "new_selected": int(saved_summary.get("new_priority_selected") or 0),
                        "historical_control_selected": int(saved_summary.get("historical_control_selected") or 0),
                        "new_candidates_in_pool": int(saved_summary.get("new_candidates_in_pool") or 0),
                        "historical_candidates_in_pool": int(saved_summary.get("historical_candidates_in_pool") or 0),
                        "sample_complete": True,
                        "availability_counts": saved_summary.get("availability_status_counts") or {},
                        "quality_score_average": saved_summary.get("quality_score_average"),
                        "qa_verdict": saved_summary.get("qa_verdict"),
                        "elapsed_seconds": saved_summary.get("elapsed_seconds"),
                        "error_count": len(saved_summary.get("errors_or_blocks") or []),
                        "selected_page_depth_counts": saved_summary.get("selected_page_depth_counts") or {},
                        "selected_page_depth_by_role": saved_summary.get("selected_page_depth_by_role") or {},
                        "candidate_page_depth_by_role": saved_summary.get("candidate_page_depth_by_role") or {},
                        "mongo_dedup_status": saved_summary.get("mongo_dedup_status"),
                        "mongo_writes": int(saved_summary.get("mongo_writes") or 0),
                        "assignment_runs": int(saved_summary.get("assignment_runs") or 0),
                        "distribution_runs": int(saved_summary.get("distribution_runs") or 0),
                        "notifications": int(saved_summary.get("notifications") or 0),
                    })
                    resumed_strata += 1
                    print(f"[yapo-pilot] {len(strata)}/20 {commune} · {operation} · {property_type}: reanudado {len(batch_records)}/{target_per_stratum}", flush=True)
                    continue

                search = SearchConfig(
                    region="Región Metropolitana",
                    communes=(commune,),
                    operation=operation,
                    property_type=property_type,
                    max_pages=max_pages,
                    max_listings=target_per_stratum,
                    candidate_pool_size=candidate_pool_size,
                    output_dir=str(out / "strata"),
                    batch_id=stratum_batch_id,
                    live=True,
                )
                summary = run_search(
                    search,
                    config,
                    additional_existing_ids=used_ids,
                    additional_existing_urls=used_urls,
                    prioritize_new_with_control=True,
                    historical_control_limit=historical_control_per_stratum,
                    balance_page_depth=True,
                    verify_current_availability=True,
                )
                paths = summary.get("files") or {}
                records_path = Path(paths.get("records_json") or summary.get("records_json") or "")
                batch_records: list[dict[str, Any]] = []
                if records_path.is_file():
                    batch_records = json.loads(records_path.read_text(encoding="utf-8"))
                for record in batch_records:
                    listing_id = str(record.get("listing_id") or "")
                    url = str(record.get("url") or record.get("canonical_url") or "")
                    if listing_id:
                        used_ids.add(listing_id)
                    if url:
                        used_urls.add(url)
                records.extend(batch_records)
                row = {
                    "commune": commune,
                    "operation": operation,
                    "property_type": property_type,
                    "target": target_per_stratum,
                    "processed": len(batch_records),
                    "new_selected": int(summary.get("new_priority_selected") or 0),
                    "historical_control_selected": int(summary.get("historical_control_selected") or 0),
                    "new_candidates_in_pool": int(summary.get("new_candidates_in_pool") or 0),
                    "historical_candidates_in_pool": int(summary.get("historical_candidates_in_pool") or 0),
                    "sample_complete": bool(summary.get("controlled_sample_complete")),
                    "availability_counts": summary.get("availability_status_counts") or {},
                    "quality_score_average": summary.get("quality_score_average"),
                    "qa_verdict": summary.get("qa_verdict"),
                    "elapsed_seconds": summary.get("elapsed_seconds"),
                    "error_count": len(summary.get("errors_or_blocks") or []),
                    "selected_page_depth_counts": summary.get("selected_page_depth_counts") or {},
                    "selected_page_depth_by_role": summary.get("selected_page_depth_by_role") or {},
                    "candidate_page_depth_by_role": summary.get("candidate_page_depth_by_role") or {},
                    "mongo_dedup_status": summary.get("mongo_dedup_status"),
                    "mongo_writes": int(summary.get("mongo_writes") or 0),
                    "assignment_runs": int(summary.get("assignment_runs") or 0),
                    "distribution_runs": int(summary.get("distribution_runs") or 0),
                    "notifications": int(summary.get("notifications") or 0),
                }
                strata.append(row)
                print(
                    f"[yapo-pilot] {len(strata)}/20 {commune} · {operation} · {property_type}: "
                    f"{len(batch_records)}/{target_per_stratum} avis, {row['error_count']} errores",
                    flush=True,
                )
                if not row["sample_complete"]:
                    failures.append(f"{commune}:{operation}:{property_type}:{len(batch_records)}/{target_per_stratum}")
                page_blocked = any(str(page.get("status") or "").casefold() == "blocked" for page in summary.get("page_log") or [])
                portal_blocked = bool(
                    page_blocked or int(summary.get("portal_blocked_count") or 0)
                    or int(summary.get("availability_blocked_count") or 0)
                    or summary.get("pagination_cause") in {"html_blocked", "proxy_blocked", "blocked_or_download_error"}
                )
                if portal_blocked:
                    failures.append(f"portal_blocked:{commune}:{operation}:{property_type}")
                    stopped_on_portal_block = True
                    break
                if row["sample_complete"] and inter_stratum_delay_seconds:
                    time.sleep(inter_stratum_delay_seconds)
            if stopped_on_portal_block:
                break
        if stopped_on_portal_block:
            break

    config.yapo_profile_max_profiles = per_stratum_profile_limit
    if stopped_on_portal_block:
        profile_metrics = {
            "distinct_seller_profile_ids": len({str(row.get("seller_profile_id") or "") for row in records if row.get("seller_profile_id")}),
            "profile_requests_attempted": 0, "profile_requests_failed": 0,
            "skipped_after_search_block": True,
        }
    else:
        profile_metrics = enrich_batch_publisher_profiles(records, config, batch_id=batch_id)
        if profile_metrics.get("stopped_on_profile_block"):
            stopped_on_portal_block = True
            failures.append("portal_blocked:profile_enrichment")
    classifiable = [row for row in records if str(row.get("html_validation_status") or "").upper() not in {"BLOCKED", "INVALID", "LISTING_REMOVED"}]
    classifications = classify_yapo_batch([row.get("details") or row for row in classifiable])
    for row, classification in zip(classifiable, classifications):
        row["classification"] = classification or {
            "state": "INCIERTO", "reason": "Clasificación determinista no disponible.", "evidence": [],
        }
        row["classification_evidence"] = row["classification"].get("evidence") or []
    _reclassify_batch_by_exact_profile(records)

    contact_metrics = _reveal_contact_phones(records, config) if reveal_contact_data and not stopped_on_portal_block else {
        "buttons_found": sum(bool(row.get("contact_phone_button_available")) for row in records),
        "eligible_for_reveal": sum(bool(row.get("contact_phone_button_available")) for row in records),
        "sample_size_target": 60, "sampled_for_reveal": 0,
        "not_sampled": sum(bool(row.get("contact_phone_button_available")) for row in records),
        "sample_seed": human_review_seed,
        "sampling": "deterministic_equal_quota_per_commune_operation_property_type",
        "attempted": 0, "phones_obtained": 0, "not_obtained": 0,
        "skipped_after_block": 0, "stopped_after_block": False, "errors": {},
        "method": "not_run", "messages_sent": 0, "forms_submitted": 0, "tel_links_followed": 0,
    }
    if stopped_on_portal_block and reveal_contact_data:
        contact_metrics["skipped_after_portal_block"] = contact_metrics["buttons_found"]
    for record in records:
        from .quality import calculate_quality_score
        record.update(calculate_quality_score(record))

    class_counts = Counter(str((row.get("classification") or {}).get("state") or "unavailable") for row in records)
    classification_by_filter: dict[str, Counter[str]] = defaultdict(Counter)
    commercial_route_counts: Counter[str] = Counter()
    page_depth_counts: Counter[str] = Counter()
    page_depth_available_by_role: dict[str, Counter[str]] = {
        "NEW_PRIORITY": Counter(), "HISTORICAL_CONTROL": Counter(),
    }
    for stratum in strata:
        for role, counts in (stratum.get("candidate_page_depth_by_role") or {}).items():
            if role in page_depth_available_by_role:
                page_depth_available_by_role[role].update(counts)
    for record in records:
        classification = record.get("classification") or {}
        state = str(classification.get("state") or "unavailable")
        classification_filter = str(classification.get("classification_filter") or "FILTER_NO_APLICABLE")
        classification_by_filter[classification_filter][state] += 1
        commercial_route_counts[str(classification.get("commercial_route") or "REVISION")] += 1
        try:
            page_number = int(record.get("page_number") or 0)
        except (TypeError, ValueError):
            page_number = 0
        page_depth_counts[
            "unknown" if page_number <= 0 else
            "first_pages" if page_number <= 2 else
            "intermediate_pages" if page_number <= 5 else "deep_pages"
        ] += 1
    availability_counts = Counter(str(row.get("availability_status") or "NO_VERIFICADO") for row in records)
    scores = [float(row["quality_score"]) for row in records if isinstance(row.get("quality_score"), (int, float))]
    id_counts = Counter(str(row.get("listing_id") or "").strip() for row in records)
    url_counts = Counter(str(row.get("canonical_url") or row.get("url") or "").strip() for row in records)
    duplicate_ids = sum(count - 1 for value, count in id_counts.items() if value and count > 1)
    duplicate_urls = sum(count - 1 for value, count in url_counts.items() if value and count > 1)
    summary: dict[str, Any] = {
        "engine": "scrapers.scraper_yapo.stratified_pilot.run_stratified_pilot",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "batch_id": batch_id,
        "mode": "live_read_only",
        "scope": {"communes": list(COMMUNES), "property_types": list(PROPERTY_TYPES), "operations": list(OPERATIONS)},
        "strata_count": len(strata),
        "strata": strata,
        "target_total": total_target,
        "candidate_pool_size_requested": candidate_pool_size_requested,
        "candidate_pool_size_effective": candidate_pool_size,
        "processed_total": len(records),
        "new_selected_total": sum(int(row.get("new_selected") or 0) for row in strata),
        "historical_control_selected_total": sum(int(row.get("historical_control_selected") or 0) for row in strata),
        "sample_complete": len(records) == total_target and not failures,
        "resumed_strata_count": resumed_strata,
        "stopped_on_portal_block": stopped_on_portal_block,
        "classification_refreshed_after_profile_correlation": True,
        "incomplete_strata": failures,
        "preliminary_classification_counts": dict(class_counts),
        "classification_counts_by_filter": {
            filter_name: dict(states) for filter_name, states in sorted(classification_by_filter.items())
        },
        "commercial_route_counts": dict(commercial_route_counts),
        "selected_page_depth_counts": dict(page_depth_counts),
        "candidate_page_depth_available_by_role": {
            role: dict(counts) for role, counts in page_depth_available_by_role.items()
        },
        "page_depth_definition": {"first_pages": "1-2", "intermediate_pages": "3-5", "deep_pages": "6+"},
        "availability_status_counts": dict(availability_counts),
        "contact_metrics": contact_metrics,
        "publisher_profile_metrics": profile_metrics,
        "contact_button_count": sum(bool(row.get("contact_button_available")) for row in records),
        "contact_data_count": sum(bool(row.get("contact_data_available")) for row in records),
        "contact_phone_button_count": sum(bool(row.get("contact_phone_button_available")) for row in records),
        "contact_phone_data_count": sum(bool(row.get("contact_phone_data_available")) for row in records),
        "contact_email_data_count": sum(bool(row.get("contact_email_data_available")) for row in records),
        "contact_whatsapp_data_count": sum(bool(row.get("contact_whatsapp_data_available")) for row in records),
        "data_quality_coverage": _audit_coverage(records),
        "quality_score_average": round(sum(scores) / len(scores), 2) if scores else None,
        "quality_score_records": len(scores),
        "quality_score_formula_version": "yapo-quality-v2",
        "quality_score_components": {
            key: {"score": round(sum((row.get("quality_score_components") or {}).get(key, {}).get("score", 0) for row in records if row.get("quality_score_status") == "scored") / len(scores), 2) if scores else None,
                  "max": value}
            for key, value in {"integrity": 30, "identity": 20, "availability": 20, "extraction": 30}.items()
        },
        "classification_audit_metrics": {"state_counts": dict(class_counts), "human_labels": 0, "precision": None, "recall": None},
        "confusion_matrix": calculate_confusion_matrix(records),
        "human_review_seed": human_review_seed,
        "duplicate_listing_id_count": duplicate_ids,
        "duplicate_canonical_url_count": duplicate_urls,
        "current_url_change_count": sum(bool(row.get("availability_url_changed")) for row in records),
        "resolved_url_change_count": sum(bool(row.get("url_changed_after_fetch")) for row in records),
        "mongo_dedup_read_only": True,
        "mongo_writes": sum(int(row.get("mongo_writes") or 0) for row in strata),
        "assignment_runs": sum(int(row.get("assignment_runs") or 0) for row in strata),
        "distribution_runs": sum(int(row.get("distribution_runs") or 0) for row in strata),
        "notifications": sum(int(row.get("notifications") or 0) for row in strata),
        "deepseek_calls": 0,
        "elapsed_seconds": round(time.perf_counter() - started, 3),
        "uf_date": str(getattr(config, "uf_fecha", "") or ""),
        "uf_value_clp": getattr(config, "uf_valor_clp", None),
        "uf_source": str(getattr(config, "uf_source", "") or ""),
        "uf_retrieved_at": str(getattr(config, "uf_retrieved_at", "") or ""),
    }
    summary.update(_quality_gate_summary(records, failures))
    review_path = out / f"{batch_id}_human_review_sample.csv"
    summary["human_review_sample"] = write_human_review_sample(
        records, review_path, sample_size=human_review_size, seed=human_review_seed,
    )
    summary["human_review_sample"]["confusion_matrix_after_adjudication"] = "Recalcular importando human_label en el CSV; no hay etiquetas independientes todavía."
    summary["mongo_writes"] = 0
    summary["assignment_runs"] = 0
    summary["distribution_runs"] = 0
    summary["notifications"] = 0
    summary["files"] = _save_search_outputs(summary, records, out)
    return summary
