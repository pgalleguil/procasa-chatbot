"""Read-only profile audit of an existing Yapo pilot. No Mongo writes or contact actions."""
from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scrapers.scraper_yapo.classifier_rules import classify_yapo_batch
from scrapers.scraper_yapo.config import AppConfig
from scrapers.scraper_yapo.downloader import validate_html
from scrapers.scraper_yapo.extractor import extract_yapo_publisher_more_ads
from scrapers.scraper_yapo.mongo_store import MongoStore
from scrapers.scraper_yapo.publisher_profile import enrich_batch_publisher_profiles, parse_publisher_profile_page


def _state(row: dict[str, Any]) -> str:
    return str((row.get("classification") or {}).get("state") or "UNAVAILABLE")


def _classification_counts_by_filter(
    rows: list[dict[str, Any]], state_field: str, filter_field: str,
    missing_filter_name: str = "FILTER_NO_APLICABLE",
) -> dict[str, dict[str, int]]:
    counts: dict[str, Counter] = {}
    for row in rows:
        filter_name = str(row.get(filter_field) or missing_filter_name)
        state = str(row.get(state_field) or "UNAVAILABLE")
        counts.setdefault(filter_name, Counter())[state] += 1
    return {name: dict(sorted(counter.items())) for name, counter in sorted(counts.items())}


def _result_state(result: dict[str, Any] | None) -> str:
    return str((result or {}).get("state") or (result or {}).get("classification_state") or "UNAVAILABLE")


def _profile_priority(row: dict[str, Any], result: dict[str, Any] | None) -> int:
    """Only fetch exact profiles when offline evidence leaves a real identity question."""
    state = _result_state(result)
    owner_evidence = bool((result or {}).get("owner_evidence"))
    broker_evidence = bool((result or {}).get("broker_evidence"))
    contradictions = bool((result or {}).get("contradictions"))
    detail = row.get("details") or {}
    advertiser_type = str(row.get("listing_advertiser_type") or detail.get("listing_advertiser_type") or "").strip().casefold()
    if state == "INCIERTO":
        if owner_evidence or contradictions or advertiser_type in {"propietario", "dueño", "dueno", "particular"}:
            return 5
        if (result or {}).get("owner_review_priority_signals"):
            return 4
        return 3
    if state in {"CORREDOR_SEGURO", "CORREDOR_PROBABLE"} and (
        owner_evidence or contradictions
        or advertiser_type in {"propietario", "dueño", "dueno", "particular"}
    ):
        return 2
    if state in {"DUEÑO_PROBABLE", "DUEÑO_SEGURO"} and (broker_evidence or contradictions):
        return 2
    return 0


def _is_recent_timestamp(value: Any) -> bool:
    try:
        observed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
        observed = observed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return False
    now = datetime.now(timezone.utc)
    return now - timedelta(days=30) <= observed <= now + timedelta(minutes=5)


def _cached_profile_context(profile_id: str, batch_id: str) -> dict[str, Any]:
    """Recover an already fetched profile page for review without a portal request."""
    if not profile_id or not batch_id:
        return {}
    directory = Path(AppConfig().html_dumps_dir) / f"profile_{profile_id}_{batch_id}"
    for html_path in sorted(directory.glob("*.html")):
        try:
            html = html_path.read_text(encoding="utf-8", errors="replace")
            if validate_html(html).get("status") != "OK":
                continue
            parsed = parse_publisher_profile_page(
                html, seller_profile_id=profile_id,
                profile_url=f"https://www.yapo.cl/user/profile/id/{profile_id}",
            )
            return {
                **parsed,
                "status": "OBSERVED" if parsed.get("observed_listing_count") else "NO_VERIFICADO",
                "reason": "cached_live_profile_page",
                "profile_source": "cached_flashproxy_response",
                "profile_observed_at": datetime.fromtimestamp(html_path.stat().st_mtime, timezone.utc).isoformat(),
            }
        except (OSError, ValueError):
            continue
    return {}


def audit_profiles(
    records: list[dict[str, Any]], *, config: Any = None,
    live_profiles: bool = False, batch_id: str = "uncertain-profile-audit",
    merged_live_rows: list[dict[str, Any]] | None = None,
    merged_live_summary: dict[str, Any] | None = None,
    merged_live_batch_id: str = "",
    publisher_history_by_profile: dict[str, list[dict[str, Any]]] | None = None,
    publisher_history_metrics: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    # Work on copies. This audit does not mutate the pilot, MongoDB, or availability.
    usable = [deepcopy(row) for row in records
              if str(row.get("html_validation_status") or "").upper() == "OK"]
    ids = [str(row.get("listing_id") or "") for row in usable]
    record_ids = [str(row.get("listing_id") or "") for row in records]
    if any(not value for value in record_ids) or len(set(record_ids)) != len(record_ids):
        raise ValueError("El lote debe contener IDs de anuncio únicos y no vacíos.")
    original = {str(row.get("listing_id") or ""): _state(row) for row in records}
    original_classifications = {
        str(row.get("listing_id") or ""): deepcopy(row.get("classification") or {})
        for row in records
    }
    original_uncertain_ids = {listing_id for listing_id, state in original.items() if state == "INCIERTO"}
    parsed_count = 0
    for row in usable:
        detail = dict(row.get("details") or row)
        for field in ("listing_id", "seller_profile_id", "seller_profile_url",
                      "publicador_visible", "seller_type", "listing_advertiser_type",
                      "publisher_profile_context", "publisher_more_ads", "publisher_history",
                      "title", "comuna", "comuna_slug", "direccion_exacta", "operation", "property_type"):
            if row.get(field) not in (None, "", {}, []):
                detail[field] = row[field]
        if publisher_history_by_profile is not None:
            profile_id = str(detail.get("seller_profile_id") or "").strip()
            detail["publisher_history"] = deepcopy(publisher_history_by_profile.get(profile_id, []))
        html_path = Path(str(row.get("html_path") or row.get("html_source_path") or ""))
        if html_path.is_file():
            try:
                html = html_path.read_text(encoding="utf-8", errors="replace")
                rail = extract_yapo_publisher_more_ads(
                    html, str(detail.get("publicador_visible") or ""),
                    str(detail.get("listing_id") or ""),
                    str(detail.get("seller_profile_id") or ""),
                )
                detail["publisher_more_ads"] = rail
                row["publisher_more_ads"] = rail
                parsed_count += 1
            except OSError:
                pass
        row["details"] = detail
        for field in ("seller_profile_id", "seller_profile_url", "publisher_profile_context"):
            if detail.get(field):
                row[field] = detail[field]

    offline_results = classify_yapo_batch([row["details"] for row in usable])
    for row, classification in zip(usable, offline_results):
        row["_audit_offline_classification"] = classification or {
            "state": "INCIERTO", "reason": "Clasificación offline no disponible.", "evidence": [],
        }
        row["classification"] = row["_audit_offline_classification"]

    for row in usable:
        row["_profile_audit_priority"] = _profile_priority(row, row.get("_audit_offline_classification"))
    profile_candidates = [
        row for row in usable
        if row["_profile_audit_priority"] > 0
        and str(row.get("seller_profile_id") or "").strip()
    ]
    candidate_profiles = {str(row.get("seller_profile_id") or "") for row in profile_candidates}
    profile_metrics = {"mode": "offline", "profile_requests_attempted": 0}
    if merged_live_summary and not live_profiles:
        profile_metrics = deepcopy(merged_live_summary.get("profile_metrics") or profile_metrics)
        profile_metrics["mode"] = "merged_prior_live_audit"
    if live_profiles:
        if config is None:
            raise ValueError("Live profile checks require explicit configuration.")
        if profile_candidates:
            profile_metrics = enrich_batch_publisher_profiles(profile_candidates, config, batch_id=batch_id)
        profile_metrics["mode"] = "bounded_live_profiles"
        # Apply the exact-ID lookup result (including a failed refresh) to its
        # siblings so stale commercial context cannot survive a failed check.
        contexts = {
            str(row.get("seller_profile_id")): deepcopy(row.get("publisher_profile_context") or {})
            for row in profile_candidates if row.get("seller_profile_id")
        }
        for row in usable:
            profile_id = str(row.get("seller_profile_id") or "")
            if profile_id in contexts:
                row["details"]["publisher_profile_context"] = deepcopy(contexts[profile_id])
                row["publisher_profile_context"] = deepcopy(contexts[profile_id])

    results = classify_yapo_batch([row["details"] for row in usable])
    merged_by_id = {
        str(row.get("listing_id") or ""): row for row in (merged_live_rows or [])
        if str(row.get("listing_id") or "")
    }
    merged_contexts: dict[str, dict[str, Any]] = {}
    for live_row in merged_by_id.values():
        profile_id = str(live_row.get("seller_profile_id") or "").strip()
        if profile_id and live_row.get("profile_status") == "OBSERVED" and profile_id not in merged_contexts:
            merged_contexts[profile_id] = _cached_profile_context(profile_id, merged_live_batch_id)
    transitions: Counter = Counter()
    offline_transitions: Counter = Counter()
    uncertain_transitions: Counter = Counter()
    before_counts: Counter = Counter(original.values())
    offline_counts: Counter = Counter()
    after_counts: Counter = Counter()
    rows: list[dict[str, Any]] = []
    merged_live_ids_applied: set[str] = set()
    for row, classification in zip(usable, results):
        listing_id = str(row.get("listing_id") or "")
        result = classification or {}
        offline_result = row.get("_audit_offline_classification") or {}
        detail = row["details"]
        profile = detail.get("publisher_profile_context") or {}
        rail = detail.get("publisher_more_ads") or {}
        before_state = original.get(listing_id, "UNAVAILABLE")
        offline_state = _result_state(offline_result)
        final_state = _result_state(result)
        merged_live = merged_by_id.get(listing_id)
        live_evidence_used = False
        if (not live_profiles and merged_live
                and merged_live.get("before") == before_state
                and merged_live.get("profile_status") == "OBSERVED"):
            # Reuse only completed live evidence from the explicitly supplied
            # prior audit. No portal request is made in this merge mode.
            operational_priority = result.get("classification_filter") == "1_MULTIPLE_PUBLISHER_ADS"
            if not operational_priority:
                final_state = str(merged_live.get("after") or final_state)
            merged_live_ids_applied.add(listing_id)
            live_evidence_used = True
            result = result if operational_priority else {
                **result,
                "state": final_state,
                "classification_state": final_state,
                "reason": str(merged_live.get("classification_reason") or result.get("reason") or ""),
                "classification_reason": str(merged_live.get("classification_reason") or result.get("classification_reason") or ""),
                "classification_rule_ids": merged_live.get("rule_ids") or result.get("classification_rule_ids") or [],
                "evidence": merged_live.get("evidence") or result.get("evidence") or [],
                "contradictions": merged_live.get("contradictions") or result.get("contradictions") or [],
                "requires_review": bool(merged_live.get("requires_review", result.get("requires_review"))),
            }
            profile = {
                **merged_contexts.get(str(merged_live.get("seller_profile_id") or ""), {}),
                **profile,
                "status": str(merged_live.get("profile_status") or "NO_VERIFICADO"),
                "reason": str(merged_live.get("profile_reason") or ""),
                "observed_listing_count": merged_live.get("profile_observed_listing_count"),
                "profile_enumeration_complete": bool(merged_live.get("profile_enumeration_complete")),
                "profile_observed_at": str(merged_live.get("profile_observed_at") or ""),
            }
        profile_raw_status = str(profile.get("status") or "NO_VERIFICADO")
        profile_timestamp = str(profile.get("profile_observed_at") or "")
        live_profile_verified = bool(
            live_evidence_used
            or (live_profiles and profile_raw_status == "OBSERVED" and _is_recent_timestamp(profile_timestamp))
        )
        if live_profile_verified and profile_raw_status == "OBSERVED":
            profile_status = "OBSERVED"
        elif profile_raw_status == "OBSERVED":
            profile_status = "CACHED_FRESH" if _is_recent_timestamp(profile_timestamp) else "STALE"
        else:
            profile_status = profile_raw_status
        offline_counts[offline_state] += 1
        after_counts[final_state] += 1
        transitions[(before_state, final_state)] += 1
        offline_transitions[(before_state, offline_state)] += 1
        if listing_id in original_uncertain_ids:
            uncertain_transitions[(before_state, final_state)] += 1
        rows.append({
            "listing_id": listing_id,
            "url": str(row.get("url") or ""),
            "seller_profile_id": str(detail.get("seller_profile_id") or ""),
            "before": before_state,
            "before_classification_filter": str((original_classifications.get(listing_id) or {}).get("classification_filter") or ""),
            "offline_after": offline_state,
            "after": final_state,
            "profile_status": profile_status,
            "profile_reported_status": profile_raw_status,
            "profile_live_evidence_used": live_profile_verified,
            "profile_timestamp_validity": (
                "MISSING" if not profile_timestamp else
                "RECENT" if _is_recent_timestamp(profile_timestamp) else "STALE_OR_FUTURE"
            ),
            "profile_reason": str(profile.get("reason") or profile.get("profile_reason") or ""),
            "profile_observed_listing_count": profile.get("observed_listing_count"),
            "profile_enumeration_complete": bool(profile.get("profile_enumeration_complete")),
            "profile_observed_at": profile_timestamp,
            "rail_property_count": len(rail.get("real_estate_listing_ids") or []),
            "local_batch_count": profile.get("local_batch_distinct_listing_count"),
            "profile_observed_communes": profile.get("observed_communes") or [],
            "profile_observed_operations": profile.get("observed_operations") or [],
            "profile_observed_property_types": profile.get("observed_property_types") or [],
            "profile_commercial_text_cues": profile.get("profile_commercial_text_cues") or profile.get("commercial_text_cues") or [],
            "profile_owner_declaration_cues": profile.get("profile_owner_declaration_cues") or [],
            "profile_owner_declaration_listing_count": profile.get("profile_owner_declaration_listing_count"),
            "profile_observed_listing_ids": profile.get("observed_listing_ids") or [],
            "profile_observed_listings": profile.get("listings") or profile.get("observed_listings") or [],
            "potential_exact_duplicate_groups": profile.get("potential_exact_duplicate_groups") or [],
            "search_seller_type": str(detail.get("seller_type") or ""),
            "listing_advertiser_type": str(detail.get("listing_advertiser_type") or ""),
            "classification_reason": str(result.get("reason") or ""),
            "classification_filter": str(result.get("classification_filter") or ""),
            "commercial_route": str(result.get("commercial_route") or ""),
            "review_priority": str(result.get("review_priority") or ""),
            "offline_classification_reason": str(offline_result.get("reason") or ""),
            "owner_evidence_count": len(result.get("owner_evidence") or []),
            "broker_evidence_count": len(result.get("broker_evidence") or []),
            "owner_review_priority_signals": result.get("owner_review_priority_signals") or [],
            "contradictions": result.get("contradictions") or [],
            "rule_ids": result.get("classification_rule_ids") or [],
            "offline_rule_ids": offline_result.get("classification_rule_ids") or [],
            "requires_review": bool(result.get("requires_review")),
            "owner_evidence": result.get("owner_evidence") or [],
            "broker_evidence": result.get("broker_evidence") or [],
            "evidence": result.get("evidence") or [],
            "offline_evidence": offline_result.get("evidence") or [],
            "merged_live_evidence": merged_live.get("evidence") or [] if live_evidence_used else [],
            "change_reason": (
                str(result.get("reason") or "") if before_state != final_state else ""
            ),
            "human_label": "",
        })

    # Preserve removed and otherwise unclassifiable rows in the same-300 comparison.
    usable_ids = {str(row.get("listing_id") or "") for row in usable}
    for record in records:
        listing_id = str(record.get("listing_id") or "")
        if listing_id in usable_ids:
            continue
        state = original.get(listing_id, "UNAVAILABLE")
        before_counts.setdefault(state, 0)
        offline_counts[state] += 1
        after_counts[state] += 1
        transitions[(state, state)] += 1
        if listing_id in original_uncertain_ids:
            uncertain_transitions[(state, state)] += 1
        rows.append({
            "listing_id": listing_id, "url": str(record.get("url") or ""),
            "seller_profile_id": str(record.get("seller_profile_id") or ""),
            "before": state, "offline_after": state, "after": state,
            "before_classification_filter": str((record.get("classification") or {}).get("classification_filter") or ""),
            "profile_status": "NOT_APPLICABLE", "profile_reported_status": "NOT_APPLICABLE",
            "profile_live_evidence_used": False, "profile_timestamp_validity": "MISSING",
            "profile_reason": "HTML no clasificable en este análisis.",
            "profile_observed_listing_count": None, "profile_enumeration_complete": False,
            "profile_observed_at": "", "rail_property_count": 0, "local_batch_count": None,
            "profile_observed_communes": [], "profile_observed_operations": [],
            "profile_observed_property_types": [], "profile_commercial_text_cues": [],
            "profile_owner_declaration_cues": [], "profile_owner_declaration_listing_count": None,
            "profile_observed_listing_ids": [], "potential_exact_duplicate_groups": [],
            "profile_observed_listings": [],
            "search_seller_type": str(record.get("seller_type") or ""),
            "listing_advertiser_type": str(record.get("listing_advertiser_type") or ""),
            "classification_reason": str((record.get("classification") or {}).get("reason") or ""),
            "classification_filter": str((record.get("classification") or {}).get("classification_filter") or ""),
            "commercial_route": str((record.get("classification") or {}).get("commercial_route") or ""),
            "owner_evidence_count": 0, "broker_evidence_count": 0,
            "owner_review_priority_signals": [], "contradictions": [], "rule_ids": [],
            "requires_review": False, "owner_evidence": [], "broker_evidence": [],
            "evidence": [], "change_reason": "", "human_label": "",
        })

    # Prioritize probable owners and explicit contradictions for independent review.
    rows.sort(key=lambda item: (
        0 if item["after"] in {"DUEÑO_PROBABLE", "DUEÑO_SEGURO"} else
        1 if item["after"] == "INCIERTO" and (item["owner_evidence_count"] or item["contradictions"]) else
        2 if item["after"] == "INCIERTO" and item["owner_review_priority_signals"] else
        3 if item["before"].startswith("CORREDOR") and item["after"] != item["before"] else 4,
        item["listing_id"],
    ))

    def _state_counts(counter: Counter) -> dict[str, int]:
        labels = ("CORREDOR_SEGURO", "CORREDOR_PROBABLE", "DUEÑO_PROBABLE", "DUEÑO_SEGURO", "INCIERTO", "AD_REMOVED")
        return {label: int(counter.get(label, 0)) for label in labels}

    original_uncertain_rows = [row for row in rows if row["before"] == "INCIERTO"]
    target_profile_status = Counter(row["profile_status"] for row in original_uncertain_rows)
    changed = [row for row in rows if row["before"] != row["after"]]
    prior_brokers = [row for row in rows if row["before"] in {"CORREDOR_SEGURO", "CORREDOR_PROBABLE"}]
    observed_profile_ids = {
        row["seller_profile_id"] for row in rows
        if row.get("profile_live_evidence_used") and row["profile_status"] == "OBSERVED" and row["seller_profile_id"]
    }
    merged_profile_ids = {
        str(row.get("seller_profile_id") or "") for row in (merged_live_rows or [])
        if str(row.get("seller_profile_id") or "")
    }
    summary = {
        "input_records": len(records),
        "classifiable_records": len(usable),
        "uncertain_records": len(original_uncertain_ids),
        "reparsed_local_html": parsed_count,
        "classification_counts_before": _state_counts(before_counts),
        "classification_counts_offline": _state_counts(offline_counts),
        "classification_counts_after": _state_counts(after_counts),
        "classification_counts_by_filter_before": _classification_counts_by_filter(
            rows, "before", "before_classification_filter", "NO_PERSISTIDO_EN_BASELINE",
        ),
        "classification_counts_by_filter_after": _classification_counts_by_filter(
            rows, "after", "classification_filter", "FILTER_NO_APLICABLE",
        ),
        "commercial_route_counts_after": dict(Counter(row.get("commercial_route") or "REVISION" for row in rows)),
        "changed_record_count": len(changed),
        "changed_transitions": [{"before": a, "after": b, "count": n} for (a, b), n in sorted(transitions.items()) if a != b],
        "offline_transitions": [{"before": a, "after": b, "count": n} for (a, b), n in sorted(offline_transitions.items())],
        "uncertain_transitions": [{"before": a, "after": b, "count": n} for (a, b), n in sorted(uncertain_transitions.items())],
        "previous_broker_records_reviewed_offline": len(prior_brokers),
        "previous_broker_records_with_owner_or_conflict_evidence": sum(bool(row["owner_evidence_count"] or row["contradictions"]) for row in rows if row["before"].startswith("CORREDOR")),
        "previous_broker_records_changed": sum(row["before"].startswith("CORREDOR") and row["before"] != row["after"] for row in rows),
        "previous_brokers_changed_to_owner_candidate": sum(row["before"].startswith("CORREDOR") and row["after"] in {"DUEÑO_PROBABLE", "DUEÑO_SEGURO"} for row in rows),
        "profiles_requiring_additional_info": len(candidate_profiles),
        "profiles_currently_without_live_verification": max(0, len(candidate_profiles) - len(observed_profile_ids)),
        "current_candidate_profiles_covered_by_prior_live_audit": len(candidate_profiles & merged_profile_ids),
        "current_candidate_profiles_not_in_prior_live_audit": len(candidate_profiles - merged_profile_ids),
        "profile_candidate_records": len(profile_candidates),
        "profile_candidate_records_without_profile_id": sum(
            _profile_priority(row, row.get("_audit_offline_classification")) > 0
            and not str(row.get("seller_profile_id") or "").strip() for row in usable
        ),
        "targets_with_profile_id": sum(bool(row.get("seller_profile_id")) for row in rows if row["before"] == "INCIERTO"),
        "targets_with_observed_profile": sum(row["profile_status"] == "OBSERVED" for row in original_uncertain_rows),
        "verified_unique_profiles": len(observed_profile_ids),
        "targets_with_real_estate_rail": sum(row["rail_property_count"] > 0 for row in original_uncertain_rows),
        "unique_target_profiles": len({row["seller_profile_id"] for row in original_uncertain_rows if row["seller_profile_id"]}),
        "profile_status_counts": dict(target_profile_status),
        "profile_snapshot_status_counts": dict(Counter(row["profile_status"] for row in rows)),
        "remaining_uncertain_with_owner_evidence": sum(
            row["after"] == "INCIERTO" and row["owner_evidence_count"] > 0 for row in rows
        ),
        "transitions": [{"before": a, "after": b, "count": n} for (a, b), n in sorted(transitions.items())],
        "profile_metrics": profile_metrics,
        "publisher_history_metrics": publisher_history_metrics or {"status": "not_requested", "profiles": 0, "matched_profiles": 0},
        "merge_live_evidence_rows": len(merged_live_ids_applied),
        "precision_status": "NOT_MEASURED_NO_INDEPENDENT_LABELS",
        "mongo_writes": 0,
        "contact_actions": 0,
    }
    return summary, rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Reclasifica un lote guardado sin repetir búsquedas; admite historial MongoDB de solo lectura.")
    parser.add_argument("records_json", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--live-profiles", action="store_true", help="Consultar sólo perfiles de los inciertos, con acceso autorizado y presupuesto limitado.")
    parser.add_argument("--max-profiles", type=int, default=12)
    parser.add_argument("--batch-id", default="uncertain-profile-audit")
    parser.add_argument("--merge-live-results", type=Path, help="Combina resultados perfil-verificados de una ejecución previa, sin nuevas solicitudes.")
    parser.add_argument("--merge-live-summary", type=Path, help="Combina métricas de consultas de una auditoría viva previa.")
    parser.add_argument("--merge-live-batch-id", default="", help="ID de lote usado por la consulta viva previa, para recuperar sólo su HTML local ya descargado.")
    parser.add_argument("--mongo-history-readonly", action="store_true", help="Adjunta historial Yapo acotado de MongoDB usando exclusivamente consultas find.")
    args = parser.parse_args()
    if not 1 <= args.max_profiles <= 50:
        parser.error("--max-profiles debe estar entre 1 y 50")
    records = json.loads(args.records_json.read_text(encoding="utf-8-sig"))
    if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
        parser.error("Se requiere un arreglo de registros del piloto.")
    cfg = AppConfig() if args.live_profiles or args.mongo_history_readonly else None
    if cfg is not None:
        if args.live_profiles:
            cfg.yapo_profile_max_profiles = args.max_profiles
        if args.live_profiles and not str(getattr(cfg, "flashproxy_proxy_url", "") or "").strip():
            parser.error("No hay configuración autorizada de acceso a perfiles.")
    publisher_history_by_profile = None
    publisher_history_metrics: dict[str, Any] | None = None
    if args.mongo_history_readonly:
        if cfg is None or not cfg.mongo_uri:
            parser.error("MONGO_URI ausente; no se puede leer historial de anunciantes.")
        profile_ids = sorted({
            str(row.get("seller_profile_id") or (row.get("details") or {}).get("seller_profile_id") or "").strip()
            for row in records
            if str(row.get("seller_profile_id") or (row.get("details") or {}).get("seller_profile_id") or "").strip().isdigit()
        })
        store = MongoStore(cfg)
        try:
            publisher_history_by_profile = store.publisher_history_batch(profile_ids)
        except Exception as exc:
            parser.error(f"No se pudo leer historial MongoDB de forma segura ({type(exc).__name__}).")
        finally:
            if store.client is not None:
                store.client.close()
        publisher_history_metrics = {
            "status": "completed_read_only_find",
            "profiles": len(profile_ids),
            "matched_profiles": sum(bool(value) for value in publisher_history_by_profile.values()),
            "historical_listing_observations": sum(len(value) for value in publisher_history_by_profile.values()),
            "writes": 0,
        }
    merged_live_rows = None
    if args.merge_live_results:
        merged_live_rows = json.loads(args.merge_live_results.read_text(encoding="utf-8-sig"))
        if not isinstance(merged_live_rows, list) or not all(isinstance(row, dict) for row in merged_live_rows):
            parser.error("--merge-live-results debe ser un arreglo de filas de auditoría.")
    merged_live_summary = None
    if args.merge_live_summary:
        merged_live_summary = json.loads(args.merge_live_summary.read_text(encoding="utf-8-sig"))
        if not isinstance(merged_live_summary, dict):
            parser.error("--merge-live-summary debe ser un objeto de métricas.")
    summary, rows = audit_profiles(
        records, config=cfg, live_profiles=args.live_profiles,
        batch_id=args.batch_id, merged_live_rows=merged_live_rows,
        merged_live_summary=merged_live_summary, merged_live_batch_id=args.merge_live_batch_id,
        publisher_history_by_profile=publisher_history_by_profile,
        publisher_history_metrics=publisher_history_metrics,
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "profile_audit_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.output_dir / "profile_audit_records.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    if rows:
        with (args.output_dir / "profile_audit_review.csv").open("w", newline="", encoding="utf-8-sig") as f:
            fieldnames = list(dict.fromkeys(key for row in rows for key in row))
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v for k, v in row.items()} for row in rows)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
