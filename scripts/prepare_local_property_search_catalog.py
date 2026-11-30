"""Create a sanitized local candidate snapshot from a property-only JSON export."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
from urllib.parse import urlsplit

from owner_portal.property_media import _valid_image_url

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chatbot.local_property_search import ATTRIBUTES, number, public_text, public_url, public_value
from scripts.validate_local_property_search_catalog import SAFE_FIELDS

TEXT_FIELDS = {"source_portal", "operation", "property_type", "commune", "region", "sector",
               "neighborhood", "neighbourhood", "locality", "title", "description", "search_text"}
PHOTO_SOURCE_FIELDS = ("main_image_url", "image_url", "photo_url", "foto_principal", "imagen_principal",
                       "image_urls", "images", "photos", "fotos", "imagenes")
MAX_PHOTO_REFERENCES = 500
ADVERTISER_TYPE_FIELDS = ("advertiser_type", "publisher_type", "seller_type", "tipo_anunciante",
                           "tipo_publicador", "tipo_vendedor")


def _office_value(row):
    state = row.get("estado") if isinstance(row.get("estado"), dict) else {}
    value = row.get("procasa_office") or row.get("office") or row.get("branch") or row.get("oficina") or state.get("oficina")
    value = public_text(value).strip()
    return value[:80] if value and value.casefold().startswith("procasa ") else None


def _advertiser_category(row):
    value = next((row.get(key) for key in ADVERTISER_TYPE_FIELDS if row.get(key)), None)
    if value is None:
        return None
    normalized = public_text(value).casefold().strip()
    if normalized in {"owner", "private_owner", "particular", "particular_owner", "propietario", "dueño", "dueña"}:
        return "private_owner"
    if normalized in {"broker", "agency", "real_estate_agency", "corredora", "corredor", "inmobiliaria"}:
        return "other_broker"
    return None


def prepare_catalog(source: Path, target: Path):
    if source.resolve() == target.resolve():
        raise ValueError("source and output must be different files")
    rows = json.loads(source.read_text(encoding="utf-8-sig"))
    if not isinstance(rows, list) or not rows:
        raise ValueError("input must be a non-empty JSON array")
    clean = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("every catalog item must be an object")
        location = row.get("ubicacion") if isinstance(row.get("ubicacion"), dict) else {}
        item = {}
        for key in SAFE_FIELDS:
            if key == "procasa_office":
                value = _office_value(row)
                if value:
                    item[key] = value
                continue
            if key == "advertiser_type":
                value = _advertiser_category(row)
                if value:
                    item[key] = value
                continue
            if key == "alternate_urls":
                raw_urls = row.get(key) if isinstance(row.get(key), (list, tuple)) else []
                urls = [public_url(value) for value in raw_urls]
                clean_urls = [value for value in urls if value and value.startswith("https://")]
                if clean_urls:
                    item[key] = list(dict.fromkeys(clean_urls))[:8]
                continue
            has_location_alias = bool(
                (key == "commune" and (location.get("comuna") or row.get("comuna")))
                or (key == "region" and location.get("region"))
                or (key == "sector" and location.get("sector"))
            )
            has_photo_alias = key == "photos" and any(source in row for source in PHOTO_SOURCE_FIELDS)
            if key not in row and not has_location_alias and not has_photo_alias:
                continue
            value = row.get(key)
            if key == "commune" and not value:
                value = location.get("comuna") or row.get("comuna")
            elif key == "region" and not value:
                value = location.get("region")
            elif key == "sector" and not value:
                value = location.get("sector")
            if key in TEXT_FIELDS:
                value = public_text(value)
            elif key == "canonical_url":
                value = public_url(value)
            elif key == "attributes":
                source_attributes = value
                value = {name: number(attribute) for name, attribute in source_attributes.items()
                         if name in ATTRIBUTES and number(attribute) is not None} if isinstance(source_attributes, dict) else {}
            elif key == "features":
                value = public_value(value)
            elif key == "geo":
                value = {name: part for name, part in value.items()
                         if name in {"latitude", "longitude", "radius_m", "verified"}
                         and (isinstance(part, bool) if name == "verified" else
                              isinstance(part, (int, float)) and not isinstance(part, bool) and math.isfinite(part))} if isinstance(value, dict) else {}
            elif key == "photos":
                candidates = []
                for source_key in PHOTO_SOURCE_FIELDS:
                    source_value = row.get(source_key)
                    if isinstance(source_value, (list, tuple)):
                        candidates.extend(source_value)
                    elif source_value:
                        candidates.append(source_value)
                clean_photos = []
                for candidate in candidates:
                    if isinstance(candidate, dict):
                        candidate = candidate.get("url") or candidate.get("src")
                    if not isinstance(candidate, str) or not _valid_image_url(candidate) or not public_url(candidate):
                        continue
                    try:
                        parsed = urlsplit(candidate)
                    except ValueError:
                        continue
                    if not parsed.hostname or parsed.username or parsed.password or "@" in parsed.path:
                        continue
                    if candidate not in clean_photos:
                        clean_photos.append(candidate)
                    if len(clean_photos) == MAX_PHOTO_REFERENCES:
                        break
                value = clean_photos
            if value is not None and value != "" and value != {}:
                item[key] = value
        clean.append(item)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(clean, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    return len(clean)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path,
                        help="property-only JSON export; never pass a full MongoDB document dump")
    parser.add_argument("--output", required=True, type=Path,
                        help="new candidate path; existing files are never overwritten")
    args = parser.parse_args()
    print(f"candidate_rows={prepare_catalog(args.input, args.output)} output={args.output}")


if __name__ == "__main__":
    main()
