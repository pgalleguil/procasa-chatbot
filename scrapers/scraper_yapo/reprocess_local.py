"""Re-extract local detail HTML and audit the classifier without network or Mongo writes."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from copy import deepcopy

from .local_recovery import read_checkpoint
from .downloader import validate_html
from .extractor import extract_listing_fields
from .enrich import _enrich_property_fields
from .discovery import normalize_yapo_url
from .classifier_rules import classify_yapo_batch
from .publication_date import normalize_publication_date


def reprocess_records(records):
    inputs, results, errors = [], [], Counter()
    for original in records:
        row = deepcopy(original)
        if row.get("html_validation_status") != "OK":
            errors["not_verified"] += 1
            continue
        path = Path(str(row.get("html_path") or row.get("html_source_path") or ""))
        if not path.is_file():
            errors["missing_html"] += 1
            continue
        try:
            html = path.read_text(encoding="utf-8")
            if validate_html(html).get("status") != "OK":
                errors["invalid_html"] += 1
                continue
            url = str(row.get("url") or "")
            listing_id = str(row.get("listing_id") or "")
            if not listing_id.isdigit() or not normalize_yapo_url(url).rstrip("/").endswith("/" + listing_id):
                errors["invalid_identity"] += 1
                continue
            extracted = extract_listing_fields(html, source_url=url)
            canonical = normalize_yapo_url(str(extracted.get("canonical_url") or url))
            if not canonical.rstrip("/").endswith("/" + listing_id):
                errors["identity_mismatch"] += 1
                continue
            source_commune = {key: extracted.get(key) for key in ("comuna", "comuna_source", "comuna_evidence")}
            extracted = _enrich_property_fields(
                extracted, url, float(row.get("uf_value_clp") or row.get("uf_valor_usado") or 0),
                str(row.get("uf_date") or row.get("uf_fecha") or ""),
            )
            extracted.update(source_commune)
            extracted["listing_id"] = listing_id
            # Only retain profile/history context when the exact ID agrees.
            if extracted.get("seller_profile_id") and str(extracted["seller_profile_id"]) == str(row.get("seller_profile_id")):
                for key in ("publisher_profile_context", "publisher_history"):
                    extracted[key] = row.get(key) or (row.get("details") or {}).get(key) or {}
            inputs.append(extracted)
            results.append({"listing_id": listing_id, "url": url, "html_path": str(path),
                            "page_number": row.get("page_number"),
                            "before": (row.get("classification") or {}).get("state"),
                            "availability_status_at_extraction": row.get("availability_status"),
                            "availability_checked_at": row.get("availability_checked_at"),
                            "old_publication_date": row.get("fecha_publicacion"),
                            "extracted": extracted})
        except Exception as exc:
            errors[type(exc).__name__] += 1
    classifications = classify_yapo_batch(inputs)
    for row, classification in zip(results, classifications):
        row["classification"] = classification or {}
        row["after"] = row["classification"].get("state")
        row["human_label"] = ""
    summary = {
        "input_records": len(records), "reprocessed": len(results),
        "skipped": dict(errors),
        "before": dict(Counter(row["before"] or "UNCLASSIFIED" for row in results)),
        "after": dict(Counter(row["after"] or "UNCLASSIFIED" for row in results)),
        "by_filter": dict(Counter(row["classification"].get("classification_filter") or "UNCLASSIFIED" for row in results)),
        "publication_status": dict(Counter(row["extracted"].get("fecha_publicacion_status") or "NO_DISPONIBLE" for row in results)),
        "mongo_writes": 0, "portal_requests": 0,
        "note": "Historical snapshot audit only; no new availability or independently verified occupation.",
    }
    return summary, results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Local records JSON or checkpoint JSONL")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    records = read_checkpoint(args.source) if args.source.suffix == ".jsonl" else json.loads(args.source.read_text(encoding="utf-8"))
    if not isinstance(records, list):
        parser.error("Se requiere una lista de registros.")
    summary, rows = reprocess_records(records)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "yapo_offline_audit_records.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (args.output_dir / "yapo_offline_audit_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if rows else 2


if __name__ == "__main__":
    raise SystemExit(main())
