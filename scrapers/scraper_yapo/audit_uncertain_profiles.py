"""Read-only profile audit of an existing Yapo pilot. No Mongo writes or contact actions."""
from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from copy import deepcopy
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scrapers.scraper_yapo.classifier_rules import classify_yapo_batch
from scrapers.scraper_yapo.config import AppConfig
from scrapers.scraper_yapo.extractor import extract_yapo_publisher_more_ads
from scrapers.scraper_yapo.publisher_profile import enrich_batch_publisher_profiles


def _state(row: dict[str, Any]) -> str:
    return str((row.get("classification") or {}).get("state") or "UNAVAILABLE")


def audit_profiles(
    records: list[dict[str, Any]], *, config: Any = None,
    live_profiles: bool = False, batch_id: str = "uncertain-profile-audit",
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    # Keep the original pilot classifications and availability untouched.
    usable = [deepcopy(row) for row in records
              if str(row.get("html_validation_status") or "").upper() == "OK"]
    ids = [str(row.get("listing_id") or "") for row in usable]
    if any(not value for value in ids) or len(set(ids)) != len(ids):
        raise ValueError("El lote debe contener IDs de anuncio únicos y no vacíos.")
    original = {listing_id: _state(row) for listing_id, row in zip(ids, usable)}
    targets = [row for row in usable if _state(row) == "INCIERTO"]
    parsed_count = 0
    for row in usable:
        detail = dict(row.get("details") or row)
        for field in ("listing_id", "seller_profile_id", "seller_profile_url",
                      "publicador_visible", "seller_type", "listing_advertiser_type",
                      "publisher_profile_context", "publisher_more_ads"):
            if row.get(field) not in (None, "", {}, []):
                detail[field] = row[field]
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

    profile_metrics = {"mode": "offline", "profile_requests_attempted": 0}
    if live_profiles:
        if config is None:
            raise ValueError("Live profile checks require explicit configuration.")
        profile_metrics = enrich_batch_publisher_profiles(targets, config, batch_id=batch_id)
        profile_metrics["mode"] = "bounded_live_profiles"
        # Apply a newly observed snapshot to other exact-profile siblings only.
        contexts = {
            str(row.get("seller_profile_id")): row.get("publisher_profile_context")
            for row in targets if row.get("seller_profile_id")
            and (row.get("publisher_profile_context") or {}).get("status") == "OBSERVED"
        }
        for row in usable:
            profile_id = str(row.get("seller_profile_id") or "")
            if profile_id in contexts:
                row["details"]["publisher_profile_context"] = deepcopy(contexts[profile_id])
                row["publisher_profile_context"] = deepcopy(contexts[profile_id])

    results = classify_yapo_batch([row["details"] for row in usable])
    target_ids = {str(row.get("listing_id") or "") for row in targets}
    transitions: Counter = Counter()
    rows: list[dict[str, Any]] = []
    for row, classification in zip(usable, results):
        listing_id = str(row.get("listing_id") or "")
        if listing_id not in target_ids:
            continue
        result = classification or {}
        detail = row["details"]
        profile = detail.get("publisher_profile_context") or {}
        rail = detail.get("publisher_more_ads") or {}
        new_state = str(result.get("state") or "UNAVAILABLE")
        transitions[(original.get(listing_id, "UNAVAILABLE"), new_state)] += 1
        rows.append({
            "listing_id": listing_id,
            "url": str(row.get("url") or ""),
            "seller_profile_id": str(detail.get("seller_profile_id") or ""),
            "before": original.get(listing_id, "UNAVAILABLE"),
            "after": new_state,
            "profile_status": str(profile.get("status") or "NO_VERIFICADO"),
            "profile_reason": str(profile.get("reason") or profile.get("profile_reason") or ""),
            "profile_observed_listing_count": profile.get("observed_listing_count"),
            "profile_enumeration_complete": bool(profile.get("profile_enumeration_complete")),
            "profile_observed_at": str(profile.get("profile_observed_at") or ""),
            "rail_property_count": len(rail.get("real_estate_listing_ids") or []),
            "local_batch_count": profile.get("local_batch_distinct_listing_count"),
            "classification_reason": str(result.get("reason") or ""),
            "owner_evidence_count": len(result.get("owner_evidence") or []),
            "owner_review_priority_signals": result.get("owner_review_priority_signals") or [],
            "contradictions": result.get("contradictions") or [],
            "rule_ids": result.get("classification_rule_ids") or [],
            "requires_review": bool(result.get("requires_review")),
            "evidence": result.get("evidence") or [],
            "human_label": "",
        })
    # Prioritize potential owners with actual owner evidence, then weak
    # owner support, rather than assuming that a missing profile implies owner.
    rows.sort(key=lambda item: (
        0 if item["after"] in {"DUEÑO_PROBABLE", "DUEÑO_SEGURO"} else
        1 if item["after"] == "INCIERTO" and item["owner_evidence_count"] else
        2 if item["after"] == "INCIERTO" and item["owner_review_priority_signals"] else 3,
        item["listing_id"],
    ))
    summary = {
        "input_records": len(records),
        "classifiable_records": len(usable),
        "uncertain_records": len(targets),
        "reparsed_local_html": parsed_count,
        "targets_with_profile_id": sum(bool(row["seller_profile_id"]) for row in rows),
        "targets_with_observed_profile": sum(row["profile_status"] == "OBSERVED" for row in rows),
        "targets_with_real_estate_rail": sum(row["rail_property_count"] > 0 for row in rows),
        "unique_target_profiles": len({row["seller_profile_id"] for row in rows if row["seller_profile_id"]}),
        "profile_status_counts": dict(Counter(row["profile_status"] for row in rows)),
        "remaining_uncertain_with_owner_evidence": sum(
            row["after"] == "INCIERTO" and row["owner_evidence_count"] > 0 for row in rows
        ),
        "transitions": [{"before": a, "after": b, "count": n} for (a, b), n in sorted(transitions.items())],
        "profile_metrics": profile_metrics,
        "precision_status": "NOT_MEASURED_NO_INDEPENDENT_LABELS",
        "mongo_writes": 0,
        "contact_actions": 0,
    }
    return summary, rows


def main() -> int:
    parser = argparse.ArgumentParser(description="Audita INCIERTO desde un lote guardado, sin re-scraping de búsquedas ni MongoDB.")
    parser.add_argument("records_json", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--live-profiles", action="store_true", help="Consultar sólo perfiles de los inciertos, con acceso autorizado y presupuesto limitado.")
    parser.add_argument("--max-profiles", type=int, default=12)
    parser.add_argument("--batch-id", default="uncertain-profile-audit")
    args = parser.parse_args()
    if not 1 <= args.max_profiles <= 50:
        parser.error("--max-profiles debe estar entre 1 y 50")
    records = json.loads(args.records_json.read_text(encoding="utf-8-sig"))
    if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
        parser.error("Se requiere un arreglo de registros del piloto.")
    cfg = AppConfig() if args.live_profiles else None
    if cfg is not None:
        cfg.yapo_profile_max_profiles = args.max_profiles
        if not str(getattr(cfg, "flashproxy_proxy_url", "") or "").strip():
            parser.error("No hay configuración autorizada de acceso a perfiles.")
    summary, rows = audit_profiles(records, config=cfg, live_profiles=args.live_profiles, batch_id=args.batch_id)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "profile_audit_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (args.output_dir / "profile_audit_records.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    if rows:
        with (args.output_dir / "profile_audit_review.csv").open("w", newline="", encoding="utf-8-sig") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows({k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v for k, v in row.items()} for row in rows)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
