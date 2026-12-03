"""Synchronize exact, sourced commercial catalog names into the broker registry.

Dry-run by default; no portal requests, contacts, RUTs, property changes or IA.
Existing keys and identities are never overwritten. Historical sources are
identified as catalog evidence, not proof of a current license or unique entity.
"""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

from broker_registry import normalize_publisher, learn_broker_identity
from scrapers.scraper_yapo.config import AppConfig

CATALOG = Path(__file__).resolve().parent / "data" / "known_broker_brands.json"
COMMERCIAL = re.compile(r"\b(propiedades|propiedad|inmobiliaria|inmobiliarias|inmobiliario|inmobiliarios|corretaje|corretajes|corredores|corredora|corredor|realty|bienes raices|real estate|spa|limitada|ltda|eirl|sa)\b")
GENERIC = {"propiedades", "corredor de propiedades", "corredora de propiedades",
           "corredores de propiedades", "gestion inmobiliaria", "inmobiliaria",
           "agencia propiedades", "agencia inmobiliaria", "bienes raices",
           "real estate", "broker inmobiliario", "corretaje de propiedades",
           "propiedades chile", "chile propiedades", "broker", "brokers"}


def catalog_candidates(catalog):
    seen = set()
    platforms = {normalize_publisher(value) for value in catalog.get("portal_platforms", [])}
    counts = Counter()
    rows = []
    for name in catalog.get("brands", []):
        alias = normalize_publisher(name)
        url = (catalog.get("brand_source_urls") or {}).get(name)
        if not isinstance(url, str) or not url.startswith("https://") or not urlparse(url).hostname:
            counts["missing_source"] += 1
            continue
        if alias in GENERIC or alias in platforms or len(alias.split()) < 2 or not COMMERCIAL.search(alias):
            counts["needs_source_review"] += 1
            continue
        if alias in seen:
            counts["duplicate_exact_name"] += 1
            continue
        seen.add(alias)
        rows.append({"name": name, "alias": alias, "url": url})
    return rows, counts


def synchronize(db, catalog, *, apply=False):
    candidates, counts = catalog_candidates(catalog)
    existing = set()
    for item in db["broker_identities"].find({}, {"normalized_name": 1, "aliases": 1}):
        existing.update(normalize_publisher(value) for value in [item.get("normalized_name"), *(item.get("aliases") or [])] if value)
    existing.update(str(item.get("key_value")) for item in db["broker_identity_keys"].find({"key_type": "CONFIRMED_ALIAS"}, {"key_value": 1}))
    for item in candidates:
        if item["alias"] in existing:
            counts["existing"] += 1
            continue
        counts["eligible"] += 1
        if not apply:
            continue
        source = "CATALOG_UAF" if "uaf.cl" in (urlparse(item["url"]).hostname or "") else "CATALOG_PUBLIC_BUSINESS_DIRECTORY"
        result = learn_broker_identity(db, document={"publicador_visible": item["name"]},
            source=source, evidence_type="CURATED_CATALOG_COMMERCIAL_NAME", include_alias=True)
        status = str(result.get("status") or "UNKNOWN")
        counts[status] += 1
        if status in {"CREATED", "UPDATED"} and result.get("broker_identity_id"):
            db["broker_identities"].update_one({"_id": result["broker_identity_id"]}, {
                "$addToSet": {"directory_sources": {"url": item["url"], "evidence": "existing_curated_catalog",
                    "fresh_individual_verification": False}}})
            existing.add(item["alias"])
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    config = AppConfig()
    if not config.mongo_uri:
        raise SystemExit("Mongo URI is not configured.")
    from pymongo import MongoClient
    client = MongoClient(config.mongo_uri, serverSelectionTimeoutMS=15000)
    try:
        result = synchronize(client["URLS"], json.loads(CATALOG.read_text(encoding="utf-8")), apply=args.apply)
        print(json.dumps({"apply": args.apply, "counts": result}, ensure_ascii=False, indent=2))
    finally:
        client.close()


if __name__ == "__main__":
    main()
