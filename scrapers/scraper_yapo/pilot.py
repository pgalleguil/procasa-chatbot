"""Read-only search runner shared by Maipú and all configured Yapo searches."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

_SCRAPER_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_SCRAPER_DIR.parent.parent))
sys.path.insert(0, str(_SCRAPER_DIR.parent))

try:
    from .classifier_rules import classify_yapo_batch, classify_yapo_listing
    from .config import AppConfig
    from .discovery import discover_listing_urls, normalize_yapo_url
    from .download_concurrency import DEFAULT_DOWNLOAD_WORKERS, OrderedDownloadPrefetcher, normalize_download_workers
    from .downloader import assess_yapo_availability, check_yapo_availability_live, download_html, find_valid_cached_html_path, html_path_for_url, validate_html
    from .enrich import _enrich_property_fields
    from .extractor import extract_listing_fields
    from .mongo_store import MongoStore
    from .proxy_manager import ProxyManager
    from .request_control import ProxyRequestController
    from .publisher_profile import enrich_batch_publisher_profiles
    from .quality import calculate_quality_score
    from .uf_rate import OfficialUFRetrievalError, chile_today, refresh_config_uf
    from .search_config import (
        FILTER_EVIDENCE,
        PROPERTY_CATEGORIES,
        SearchConfig,
        SearchConfigurationError,
        normalize_region_slug,
        search_path_matches_config,
        search_config_from_url,
        verify_search_page,
    )
except ImportError:  # direct script execution
    from scrapers.scraper_yapo.classifier_rules import classify_yapo_batch, classify_yapo_listing
    from scrapers.scraper_yapo.config import AppConfig
    from scrapers.scraper_yapo.discovery import discover_listing_urls, normalize_yapo_url
    from scrapers.scraper_yapo.download_concurrency import DEFAULT_DOWNLOAD_WORKERS, OrderedDownloadPrefetcher, normalize_download_workers
    from scrapers.scraper_yapo.downloader import assess_yapo_availability, check_yapo_availability_live, download_html, find_valid_cached_html_path, html_path_for_url, validate_html
    from scrapers.scraper_yapo.enrich import _enrich_property_fields
    from scrapers.scraper_yapo.extractor import extract_listing_fields
    from scrapers.scraper_yapo.mongo_store import MongoStore
    from scrapers.scraper_yapo.proxy_manager import ProxyManager
    from scrapers.scraper_yapo.request_control import ProxyRequestController
    from scrapers.scraper_yapo.publisher_profile import enrich_batch_publisher_profiles
    from scrapers.scraper_yapo.quality import calculate_quality_score
    from scrapers.scraper_yapo.uf_rate import OfficialUFRetrievalError, chile_today, refresh_config_uf
    from scrapers.scraper_yapo.search_config import (
        FILTER_EVIDENCE,
        PROPERTY_CATEGORIES,
        SearchConfig,
        SearchConfigurationError,
        normalize_region_slug,
        search_path_matches_config,
        search_config_from_url,
        verify_search_page,
    )


def _listing_id(url: str) -> str:
    match = re.search(r"/(\d{6,})/?$", urlparse(url).path)
    return match.group(1) if match else ""


@dataclass(slots=True)
class _PrefetchedDetail:
    downloaded: Any
    validation: dict[str, Any]
    parsed_fields: Future[Any] | None


def _portal_block_reason(evidence: Any) -> str:
    """Reduce a portal-block exception to a safe status label for batch metrics."""
    text = str(evidence or "").upper()
    if "HTTP_200_CHALLENGE" in text or "CF_MITIGATED_CHALLENGE" in text:
        return "HTTP_200_CHALLENGE"
    match = re.search(r"\b(?:HTTP(?:_STATUS)?\s*[:=]?\s*)?(401|403|407|429|503|520|521|522|523)\b", text)
    return f"HTTP_{match.group(1)}" if match else "YAPO_BLOCKED_STATUS_UNKNOWN"


def _page_depth_bucket(record: dict[str, Any]) -> str:
    try:
        page = int(record.get("page_number") or 0)
    except (TypeError, ValueError):
        page = 0
    if page <= 0:
        return "unknown"
    if page <= 2:
        return "first_pages"
    if page <= 5:
        return "intermediate_pages"
    return "deep_pages"


def _select_page_depth_balanced(
    records: list[dict[str, Any]], target: int, *, seed: str = "yapo-depth-sample",
) -> list[dict[str, Any]]:
    """Select deterministically across shallow, intermediate, and deep pages."""
    if target <= 0 or not records:
        return []
    groups = {key: [] for key in ("first_pages", "intermediate_pages", "deep_pages", "unknown")}
    for row in records:
        groups[_page_depth_bucket(row)].append(row)

    bucket_order = ("first_pages", "intermediate_pages", "deep_pages")

    def stable_order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(items, key=lambda row: hashlib.sha256(
            f"{seed}:{row.get('listing_id') or row.get('url') or ''}".encode("utf-8")
        ).hexdigest())

    base, remainder = divmod(min(target, len(records)), len(bucket_order))
    quotas = {key: base + int(index < remainder) for index, key in enumerate(bucket_order)}
    selected: list[dict[str, Any]] = []
    selected_ids: set[str] = set()

    def take(items: list[dict[str, Any]], count: int) -> None:
        for row in stable_order(items):
            identity = str(row.get("listing_id") or row.get("url") or "")
            if identity and identity in selected_ids:
                continue
            if count <= 0:
                break
            selected.append(row)
            if identity:
                selected_ids.add(identity)
            count -= 1

    for key in bucket_order:
        take(groups[key], quotas[key])
    remaining = min(target, len(records)) - len(selected)
    if remaining:
        unused = [row for key in bucket_order for row in groups[key]
                  if str(row.get("listing_id") or row.get("url") or "") not in selected_ids]
        unused.extend(row for row in groups["unknown"]
                      if str(row.get("listing_id") or row.get("url") or "") not in selected_ids)
        take(unused, remaining)
    return selected


def _selected_page_depth_counts(records: list[dict[str, Any]]) -> dict[str, int]:
    counts = Counter(_page_depth_bucket(row) for row in records)
    return {key: counts[key] for key in ("first_pages", "intermediate_pages", "deep_pages", "unknown") if counts[key]}


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def _numeric(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    raw = str(value).strip()
    if not raw:
        return None
    match = re.search(r"(?<!\d)(\d[\d.,]*)(?!\d)", raw)
    if not match:
        return None
    text = match.group(1)
    if "," in text and "." in text:
        # Chilean prices normally use dots for thousands and a comma for decimals.
        text = text.replace(".", "").replace(",", ".")
    elif "," in text:
        text = text.replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", text):
        text = text.replace(".", "")
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _price_value(extracted: dict[str, Any]) -> tuple[Decimal | None, str]:
    currency = str(extracted.get("price_currency") or "").strip().upper()
    if currency == "CLF":
        currency = "UF"
    value = _numeric(extracted.get("price_value"))
    if value is None:
        raw = str(extracted.get("price") or "")
        value = _numeric(raw)
        if not currency:
            if re.search(r"\b(?:UF|CLF)\b", raw, re.I):
                currency = "UF"
            elif "$" in raw or "CLP" in raw.upper():
                currency = "CLP"
    if currency not in {"UF", "CLP"}:
        currency = ""
    return value, currency


def _price_in_uf(raw: str) -> float | None:
    """Compatibility parser: return a price only when the source labels it UF."""
    value, currency = _price_value({"price": raw})
    return float(value) if value is not None and currency == "UF" else None


def classify_with_rules(fields: dict[str, Any]) -> dict[str, Any] | None:
    """Compatibility name for the deterministic Yapo classifier."""
    return classify_yapo_listing(fields)


def _scope_url_is_valid(url: str) -> tuple[bool, str]:
    """Compatibility validator backed by the general URL parser, without a fixed commune scope."""
    try:
        search = search_config_from_url(url)
    except SearchConfigurationError as exc:
        return False, str(exc)
    expected = {item[0] for item in search.start_urls()}
    parsed = urlparse(url)
    if parsed.path.rstrip("/") != urlparse(next(iter(expected))).path.rstrip("/"):
        return False, "requested_route_does_not_match_parsed_search"
    return True, "configured_yapo_search_route_and_filters"


def _normalize_location_piece(value: str) -> str:
    try:
        from comuna_utils import normalize_commune_slug
    except ImportError:  # direct script execution
        from ..comuna_utils import normalize_commune_slug  # type: ignore
    return normalize_commune_slug(value) or ""


def _commune_matches(value: str, target: str, region_slug: str) -> bool:
    target_slug = _normalize_location_piece(target)
    if not target_slug:
        return False
    region_names = {region_slug, region_slug.removeprefix("region-")}
    region_names.update({f"{name}-de-santiago" for name in list(region_names) if name == "metropolitana"})
    region_names = {_normalize_location_piece(name) for name in region_names if name}
    text = str(value or "").strip()
    if not text:
        return False
    pieces = [_normalize_location_piece(piece) for piece in re.split(r"[,|/]", text)]
    pieces = [piece for piece in pieces if piece]
    commune_pieces = [piece for piece in pieces if piece not in region_names and not piece.startswith("region-")]
    # A comma-separated address may include municipality, region and a second
    # commune. Accept it only when exactly one commune-like component remains.
    if len(commune_pieces) == 1 and commune_pieces[0] == target_slug:
        return True
    if len(commune_pieces) > 1:
        return False
    whole = _normalize_location_piece(text)
    return whole == target_slug or any(
        whole == f"{target_slug}-{region}" or whole == f"{region}-{target_slug}"
        for region in region_names
    )


def _commune_validation(
    detail_value: str,
    card_value: str,
    target: str,
    region_slug: str,
    detail_status: str = "",
) -> tuple[str, str]:
    detail = str(detail_value or "").strip()
    card = str(card_value or "").strip()
    if detail_status == "pending_ambiguous":
        return "pending_conflicting_location_evidence", "detail_extractor_found_conflicting_locations"
    if detail and detail_status and detail_status not in {"confirmed_detail", "confirmed"}:
        return "pending", "detail_commune_evidence_not_confirmed"
    # A matching search card is useful provenance, but cannot replace the
    # property detail's location when deciding whether the individual listing
    # passes the requested commune filter.
    if not detail:
        if card and not _commune_matches(card, target, region_slug):
            normalized_card = _normalize_location_piece(card)
            if normalized_card and not any(char in card for char in ",|/"):
                return "confirmed_other_commune", "card_commune_is_different"
        return "pending", "detail_commune_not_confirmed"
    if detail and _commune_matches(detail, target, region_slug):
        if card and not _commune_matches(card, target, region_slug):
            return "pending_conflicting_location_evidence", "detail_and_card_commune_disagree"
        return "confirmed_detail", "exact_commune_in_detail"
    if detail:
        normalized = _normalize_location_piece(detail)
        if any(char in detail for char in ",|/"):
            pieces = [_normalize_location_piece(part) for part in re.split(r"[,|/]", detail)]
            commune_pieces = [piece for piece in pieces if piece and not piece.startswith("region-")]
            if len(commune_pieces) == 1:
                return "confirmed_other_commune", "detail_commune_is_different"
            return "pending_conflicting_location_evidence", "detail_commune_contains_multiple_location_components"
        if normalized and not any(char in detail for char in ",|/"):
            return "confirmed_other_commune", "detail_commune_is_different"
    if card:
        normalized = _normalize_location_piece(card)
        if normalized and not any(char in card for char in ",|/"):
            return "confirmed_other_commune", "card_commune_is_different"
    return "pending", "commune_not_explicitly_confirmed"


def _detail_region_value(extracted: dict[str, Any]) -> str:
    region = str(extracted.get("region") or extracted.get("region_original") or "").strip()
    if region:
        return region
    evidence = extracted.get("comuna_evidence")
    header = str(evidence.get("header_location") or "").strip() if isinstance(evidence, dict) else ""
    pieces = [piece.strip() for piece in header.split(",") if piece.strip()]
    if len(pieces) >= 2 and ("region" in _normalize_location_piece(pieces[0]) or _normalize_location_piece(pieces[0]) in {"rm", "metropolitana"}):
        return pieces[0]
    return ""


def _region_validation(extracted: dict[str, Any], search: SearchConfig) -> tuple[str, str, str]:
    observed = _detail_region_value(extracted)
    if not observed:
        return "confirmed_by_search_scope", "verified_search_route_and_exact_commune", ""
    try:
        observed_slug = normalize_region_slug(observed)
    except SearchConfigurationError:
        return "pending", "detail_region_value_not_normalizable", observed
    if observed_slug == search.region_slug:
        return "confirmed_detail", "exact_region_in_detail_header", observed
    return "confirmed_other_region", "detail_region_is_different", observed


def _lookup_numeric(extracted: dict[str, Any], keys: tuple[str, ...]) -> Decimal | None:
    for key in keys:
        value = _numeric(extracted.get(key))
        if value is not None:
            return value
    attrs = extracted.get("attributes")
    if isinstance(attrs, dict):
        normalized = {re.sub(r"[^a-z0-9]+", "", str(key).lower()): value for key, value in attrs.items()}
        for key in keys:
            probe = re.sub(r"[^a-z0-9]+", "", key.lower())
            value = _numeric(normalized.get(probe))
            if value is not None:
                return value
    return None


def _fresh_uf_rate(rate: Any, rate_date: str, *, today: date | None = None) -> bool:
    value = _numeric(rate)
    if value is None or value <= 0:
        return False
    try:
        parsed = date.fromisoformat(str(rate_date))
    except (TypeError, ValueError):
        return False
    current = today or datetime.now(timezone.utc).date()
    age_days = (current - parsed).days
    return 0 <= age_days <= 7


def _within_range(value: Decimal, minimum: Decimal | None, maximum: Decimal | None) -> bool:
    return (minimum is None or value >= minimum) and (maximum is None or value <= maximum)


def validate_listing_filters(
    search: SearchConfig,
    listing: dict[str, Any],
    extracted: dict[str, Any],
    *,
    uf_value_clp: Any = None,
    uf_date: str = "",
    today: date | None = None,
) -> dict[str, Any]:
    """Recheck every requested filter against detail/card evidence, fail closed."""
    reasons: list[str] = []
    checks: dict[str, dict[str, Any]] = {}
    url_path = urlparse(str(listing.get("url") or "")).path.lower()
    category_prefix = f"/{search.category_slug}/"
    if url_path.startswith(category_prefix):
        checks["operation_and_category"] = {"status": "pasa", "source": "yapo_detail_category_path"}
    else:
        checks["operation_and_category"] = {
            "status": "fuera_de_filtro", "observed_path": url_path,
            "expected_category": search.category_slug,
        }
        reasons.append("detail_category_or_operation_mismatch")

    commune_status, commune_reason = _commune_validation(
        str(extracted.get("comuna") or ""),
        str(listing.get("discovery_comuna") or ""),
        str(listing.get("search_commune") or ""),
        str(listing.get("region_slug") or ""),
        str((extracted.get("comuna_evidence") or {}).get("status") or ""),
    )
    if commune_status in {"confirmed_detail", "confirmed_card"}:
        checks["commune"] = {"status": "pasa", "evidence": commune_reason,
                              "detail": extracted.get("comuna"), "card": listing.get("discovery_comuna")}
    elif commune_status == "confirmed_other_commune":
        checks["commune"] = {"status": "fuera_de_filtro", "evidence": commune_reason,
                              "detail": extracted.get("comuna"), "card": listing.get("discovery_comuna")}
        reasons.append("commune_mismatch")
    else:
        checks["commune"] = {"status": "pendiente", "evidence": commune_reason,
                              "detail": extracted.get("comuna"), "card": listing.get("discovery_comuna")}
        reasons.append("commune_not_confirmed")

    region_status, region_reason, region_value = _region_validation(extracted, search)
    if region_status in {"confirmed_detail", "confirmed_by_search_scope"}:
        checks["region"] = {
            "status": "pasa", "evidence": region_reason,
            "observed": region_value or None, "search_scope": search.region_slug,
        }
    elif region_status == "confirmed_other_region":
        checks["region"] = {
            "status": "fuera_de_filtro", "evidence": region_reason,
            "observed": region_value, "expected": search.region_slug,
        }
        reasons.append("region_mismatch")
    else:
        checks["region"] = {
            "status": "pendiente", "evidence": region_reason,
            "observed": region_value or None, "expected": search.region_slug,
        }
        reasons.append("region_not_confirmed")

    # Yapo's shared lots category contains both terrains and parcels. Keep the
    # narrower request pending unless the listing itself names the requested type.
    if search.property_type in {"terreno", "parcela"}:
        type_text = " ".join(str(extracted.get(key) or "") for key in ("title", "description"))
        attrs = extracted.get("attributes") if isinstance(extracted.get("attributes"), dict) else {}
        type_text += " " + " ".join(str(value) for value in attrs.values())
        normalized_type_text = _normalize_location_piece(type_text)
        if search.property_type == "parcela":
            is_parcel = bool(re.search(r"\bparcelas?\b", normalized_type_text.replace("-", " ")))
            is_explicit_other = bool(re.search(r"\b(?:sitio|terreno urbano)\b", normalized_type_text.replace("-", " ")))
            if is_parcel:
                checks["property_subtype"] = {"status": "pasa", "evidence": "explicit_parcela_text"}
            elif is_explicit_other:
                checks["property_subtype"] = {"status": "fuera_de_filtro", "evidence": "explicit_non_parcela_text"}
                reasons.append("property_subtype_mismatch")
            else:
                checks["property_subtype"] = {"status": "pendiente", "evidence": "shared_lots_category_needs_detail_subtype"}
                reasons.append("property_subtype_not_confirmed")
        else:
            checks["property_subtype"] = {"status": "pasa", "evidence": "yapo_lots_and_terrains_category"}

    price_value, source_currency = _price_value(extracted)
    requested_currency = search.price_currency
    price_min = search.price_min
    price_max = search.price_max
    if search.price_min is not None or search.price_max is not None or requested_currency:
        normalized_price = price_value
        conversion = "native"
        if price_value is None or not source_currency:
            checks["price"] = {"status": "pendiente", "evidence": "detail_price_or_currency_missing",
                               "price_raw": extracted.get("price")}
            reasons.append("price_not_confirmed")
        elif requested_currency and source_currency != requested_currency:
            if not _fresh_uf_rate(uf_value_clp, uf_date, today=today):
                checks["price"] = {
                    "status": "pendiente", "evidence": "uf_conversion_rate_missing_or_stale",
                    "price_value": str(price_value), "price_currency": source_currency,
                    "uf_value_clp": str(uf_value_clp or ""), "uf_date": uf_date,
                }
                reasons.append("price_conversion_unverified")
                normalized_price = None
            else:
                rate = _numeric(uf_value_clp)
                assert rate is not None
                normalized_price = price_value / rate if requested_currency == "UF" else price_value * rate
                conversion = f"{source_currency}_to_{requested_currency}_using_uf_{rate}_on_{uf_date}"
        if normalized_price is not None:
            range_pass = _within_range(normalized_price, price_min, price_max)
            if not range_pass:
                checks["price"] = {
                    "status": "fuera_de_filtro", "value_in_requested_currency": str(normalized_price),
                    "requested_currency": requested_currency or source_currency,
                    "minimum": str(price_min) if price_min is not None else None,
                    "maximum": str(price_max) if price_max is not None else None,
                    "conversion": conversion,
                }
                reasons.append("price_out_of_range")
            else:
                checks["price"] = {
                    "status": "pasa", "value_in_requested_currency": str(normalized_price),
                    "requested_currency": requested_currency or source_currency,
                    "conversion": conversion,
                }

    for name, minimum, maximum, keys in (
        ("bedrooms", search.bedrooms_min, search.bedrooms_max, ("dormitorios", "rooms", "bedrooms")),
        ("bathrooms", search.bathrooms_min, search.bathrooms_max, ("banos", "baños", "bathrooms")),
        ("surface_m2", search.surface_min_m2, search.surface_max_m2,
         ("superficie_total", "m2_totales", "superficie_util", "m2_construidos", "m2")),
    ):
        if minimum is None and maximum is None:
            continue
        observed = _lookup_numeric(extracted, keys)
        if observed is None:
            checks[name] = {"status": "pendiente", "evidence": "requested_detail_value_missing"}
            reasons.append(f"{name}_not_confirmed")
        elif _within_range(observed, minimum, maximum):
            checks[name] = {"status": "pasa", "observed": str(observed), "source_fields": list(keys)}
        else:
            checks[name] = {
                "status": "fuera_de_filtro", "observed": str(observed),
                "minimum": str(minimum) if minimum is not None else None,
                "maximum": str(maximum) if maximum is not None else None,
            }
            reasons.append(f"{name}_out_of_range")

    try:
        from .detail_filters import check_detail_filters
    except ImportError:
        from detail_filters import check_detail_filters
    extra = check_detail_filters(getattr(search, "detail_filters", {}), extracted, _lookup_numeric)
    checks.update(extra)
    reasons.extend(key + "_" + value["status"] for key, value in extra.items() if value["status"] != "pasa")
    statuses = {item["status"] for item in checks.values()}
    if "fuera_de_filtro" in statuses:
        result = "FUERA_DE_FILTRO"
    elif "pendiente" in statuses:
        result = "PENDIENTE_VALIDACION"
    else:
        result = "PASA"
    return {"status": result, "checks": checks, "reasons": reasons}


def _extraction_issues(extracted: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    description = str(extracted.get("description") or extracted.get("descripcion") or "")
    if not extracted.get("title"):
        issues.append("title_missing")
    if not description and extracted.get("description_summary"):
        issues.append("full_description_missing;meta_summary_separate")
    elif not description:
        issues.append("full_description_missing")
    if extracted.get("descripcion_is_truncated"):
        issues.append("description_marked_truncated")
    if not extracted.get("price"):
        issues.append("price_missing")
    commune_evidence = extracted.get("comuna_evidence") if isinstance(extracted.get("comuna_evidence"), dict) else {}
    if not extracted.get("comuna") or commune_evidence.get("status") != "confirmed_detail":
        issues.append("detail_commune_not_confirmed")
    issues.extend(extracted.get("surface_validation_issues") or [])
    return issues


def _audit_coverage(records: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(records)
    measures = {
        "region": lambda row: bool(str(row.get("region") or "").strip()) and str(row.get("region") or "").strip().upper() != "N/A",
        "property_type": lambda row: bool(row.get("tipo_propiedad") or row.get("property_type")),
        "price_and_currency": lambda row: bool(row.get("price_value") and row.get("price_currency")),
        "address": lambda row: bool(row.get("direccion_exacta") or any(
            re.search(r"direccion|dirección|calle|avenida|pasaje", str(key), re.I)
            and str(value).strip() for key, value in (row.get("attributes") or {}).items()
        )),
        "commune_confirmed_in_detail": lambda row: (
            (row.get("details") or {}).get("comuna_evidence", {}).get("status") == "confirmed_detail"
            if isinstance((row.get("details") or {}).get("comuna_evidence"), dict) else False
        ),
        "surface": lambda row: bool(
            row.get("m2_totales") or row.get("m2_construidos") or row.get("superficie_total") or row.get("superficie_util")
            or any(re.search(r"superficie|m2|m²|metros", str(key), re.I) and str(value).strip()
                   for key, value in (row.get("attributes") or {}).items())
        ),
        "description": lambda row: bool(str(row.get("description") or "").strip()),
        "photographs": lambda row: bool(row.get("images") or row.get("image_urls")),
        "contact_identity": lambda row: bool(row.get("contact_name") or row.get("publicador_visible")),
        "contact_button_available": lambda row: bool(row.get("contact_button_available")),
        "contact_available": lambda row: bool(row.get("contact_available")),
        "contact_data_available": lambda row: bool(row.get("contact_data_available")),
        "contact_phone_available": lambda row: bool(row.get("contact_phone_available") or row.get("contact_phone")),
        "contact_email_available": lambda row: bool(row.get("contact_email_available") or row.get("contact_email")),
        "contact_form_available": lambda row: bool(row.get("contact_form_available")),
        "contact_whatsapp_available": lambda row: bool(row.get("contact_whatsapp_available")),
        "link": lambda row: bool(normalize_yapo_url(str(row.get("canonical_url") or row.get("url") or ""))),
        "classification_reason": lambda row: bool(
            (row.get("classification") or {}).get("reason")
            or (row.get("classification") or {}).get("classification_reason")
        ),
        "classification_evidence": lambda row: bool(row.get("classification_evidence") or (row.get("classification") or {}).get("evidence")),
    }
    fields = {}
    for name, predicate in measures.items():
        count = sum(bool(predicate(row)) for row in records)
        fields[name] = {
            "present": count,
            "missing": max(0, total - count),
            "coverage_percent": round(100 * count / total, 2) if total else None,
        }
    return {"records": total, "fields": fields}


def _quality_gate_summary(records: list[dict[str, Any]], errors: list[str]) -> dict[str, Any]:
    """Evaluate documented Stage 5 thresholds over scored, extractable records."""
    total = len(records)
    coverage = _audit_coverage(records)
    fields = coverage["fields"]
    reason_count = sum(bool(
        (row.get("classification") or {}).get("reason")
        or (row.get("classification") or {}).get("classification_reason")
    ) for row in records)
    evidence_count = sum(bool(
        row.get("classification_evidence") or (row.get("classification") or {}).get("evidence")
    ) for row in records)
    unclassified = sum(not bool((row.get("classification") or {}).get("state")) for row in records)
    critical_errors = sum(
        not (str(error).startswith("listing_invalid_or_removed:") and str(error).endswith(":LISTING_REMOVED"))
        for error in errors
    )
    scores = [
        value for row in records
        if (value := _numeric(row.get("quality_score"))) is not None
    ]
    score_average = sum(scores) / len(scores) if scores else None

    def check(name: str, observed: Any, passed: bool | None, target: Any) -> dict[str, Any]:
        return {
            "observed": observed,
            "target": target,
            "status": "NOT_MEASURED" if passed is None else ("PASSED" if passed else "FAILED"),
        }

    checks = {
        "classification_reason_100_percent": check(
            "classification_reason", round(100 * reason_count / total, 2) if total else 0,
            bool(total and reason_count == total), 100,
        ),
        "classification_evidence_100_percent": check(
            "classification_evidence", round(100 * evidence_count / total, 2) if total else 0,
            bool(total and evidence_count == total), 100,
        ),
        "description_at_least_90_percent": check(
            "description", fields["description"]["coverage_percent"],
            fields["description"]["coverage_percent"] is not None and fields["description"]["coverage_percent"] >= 90, 90,
        ),
        "region_at_least_95_percent": check(
            "region", fields["region"]["coverage_percent"],
            fields["region"]["coverage_percent"] is not None and fields["region"]["coverage_percent"] >= 95, 95,
        ),
        "property_type_at_least_95_percent": check(
            "property_type", fields["property_type"]["coverage_percent"],
            fields["property_type"]["coverage_percent"] is not None and fields["property_type"]["coverage_percent"] >= 95, 95,
        ),
        "quality_score_average_at_least_75": check(
            "quality_score", round(float(score_average), 2) if score_average is not None else None,
            round(float(score_average), 2) >= 75 if score_average is not None else None, 75,
        ),
        "documents_without_classification_zero": check(
            "unclassified", unclassified, unclassified == 0, 0,
        ),
        "critical_errors_zero": check(
            "critical_errors", critical_errors, critical_errors == 0, 0,
        ),
    }
    return {
        "qa_checks": checks,
        "qa_verdict": "PASSED_QA" if all(item["status"] == "PASSED" for item in checks.values()) else "FAILED_QA",
        "quality_score_average": round(float(score_average), 2) if score_average is not None else None,
        "quality_score_records": len(scores),
        "quality_score_excluded_records": sum(
            (row.get("quality_score") is None)
            for row in records
        ),
        "classification_reason_coverage_count": reason_count,
        "classification_evidence_coverage_count": evidence_count,
        "critical_errors_count": critical_errors,
        "unclassified_documents_count": unclassified,
        "qa_verdict_note": (
            "quality_score no está medido en fichas extraíbles del lote."
            if not scores else "quality_score v1 suma integridad (30), identidad documentada (20), disponibilidad FlashProxy reciente (20) y extracción (30, incluidos datos de contacto utilizables); no representa probabilidad de propietario."
        ),
    }


def _classification_audit_metrics(records: list[dict[str, Any]]) -> dict[str, Any]:
    states: dict[str, int] = {}
    classified = []
    broker_states = {"CORREDOR_SEGURO", "CORREDOR_PROBABLE"}
    owner_states = {"DUEÑO_SEGURO", "DUEÑO_PROBABLE"}
    for row in records:
        classification = row.get("classification") if isinstance(row.get("classification"), dict) else {}
        state = str(classification.get("state") or "unavailable")
        states[state] = states.get(state, 0) + 1
        if state not in {"unavailable", "AD_REMOVED"}:
            classified.append((state, classification))
    broker = [item for state, item in classified if state in broker_states]
    owner = [item for state, item in classified if state in owner_states]
    evidence_present = lambda item: bool(item.get("broker_evidence") or item.get("owner_evidence") or item.get("evidence"))
    broker_supported = sum(bool(item.get("broker_evidence") or item.get("evidence")) for item in broker)
    owner_supported = sum(bool(item.get("owner_evidence") or item.get("evidence")) for item in owner)
    return {
        "classification_state_counts": states,
        "classified_records": len(classified),
        "records_with_any_classifier_evidence": sum(evidence_present(item) for _, item in classified),
        "broker_predictions": len(broker),
        "broker_predictions_with_evidence": broker_supported,
        "broker_evidence_coverage_percent": round(100 * broker_supported / len(broker), 2) if broker else None,
        "owner_predictions": len(owner),
        "owner_predictions_with_evidence": owner_supported,
        "owner_evidence_coverage_percent": round(100 * owner_supported / len(owner), 2) if owner else None,
        "manual_review_required": sum(bool(item.get("requires_review")) for _, item in classified),
        "contradiction_rows": sum(bool(item.get("contradictions")) for _, item in classified),
        "human_adjudicated_records": 0,
        "human_adjudicated_precision_percent": None,
        "precision_note": "Evidence coverage is not precision; precision requires independent human labels.",
    }


def _duplicate_resolved_url_count(records: list[dict[str, Any]]) -> int:
    """Count duplicate listing URLs without treating missing canonicals as the homepage."""
    resolved_urls = []
    for record in records:
        raw_url = str(
            record.get("canonical_url") or record.get("resolved_url") or record.get("url") or ""
        ).strip()
        if not raw_url:
            continue
        normalized = normalize_yapo_url(raw_url)
        if normalized and urlparse(normalized).path not in {"", "/"}:
            resolved_urls.append(normalized)
    return len(resolved_urls) - len(set(resolved_urls))


def _add_uncertain_information_gap_evidence(classification: dict[str, Any]) -> list[Any]:
    """Make an evidence-free INCIERTO decision auditable without inventing a seller signal."""
    evidence = classification.get("evidence")
    if evidence:
        return list(evidence)
    if str(classification.get("state") or "").upper() != "INCIERTO":
        return []
    missing = [str(value).strip() for value in classification.get("missing_information") or [] if str(value).strip()]
    detail = ", ".join(missing) or "tipo_de_anunciante_y_perfil"
    evidence = [f"Sin señal concluyente de propietario o corredor; falta información: {detail}."]
    classification["evidence"] = evidence
    classification["classification_rule_ids"] = sorted(set([
        *(classification.get("classification_rule_ids") or []),
        "CLASSIFICATION_INSUFFICIENT_SELLER_EVIDENCE",
    ]))
    return evidence


def _removed_listing_classification(validation: dict[str, Any]) -> dict[str, Any]:
    reason = str(validation.get("reason") or "listing_removed_text")
    evidence = [{
        "rule_id": "HTML_VALIDATION_LISTING_REMOVED",
        "family": "listing_status",
        "field": "html_validation_status",
        "fragment": reason,
        "strength": "ALTA",
        "provenance": "html_validator",
    }]
    return {
        "state": "AD_REMOVED",
        "classification_state": "AD_REMOVED",
        "reason": "Anuncio eliminado confirmado por html_validator.",
        "classification_reason": "Anuncio eliminado confirmado por html_validator.",
        "source": "html_validation",
        "evidence_strength": "ALTA",
        "confidence_type": "not_calibrated_probability",
        "evidence": evidence,
        "owner_evidence": [],
        "broker_evidence": [],
        "requires_review": False,
        "assignment_ready": False,
        "exclude_from_assignment": True,
        "assignment_block_reasons": ["ad_removed"],
    }


def _apply_schema_price_fields(extracted: dict[str, Any], config: AppConfig) -> None:
    """Keep native price values and derive the other currency only from a fresh UF rate."""
    amount, currency = _price_value(extracted)
    if amount is None or currency not in {"UF", "CLP"}:
        extracted.setdefault("precio_raw", str(extracted.get("price") or ""))
        extracted.setdefault("precio_moneda_original", "UNKNOWN")
        extracted.setdefault("precio_original_num", None)
        extracted.setdefault("precio_uf", None)
        extracted.setdefault("precio_clp", None)
        extracted["precio_conversion_source"] = "native_currency_unconfirmed"
        return

    number = float(amount)
    fresh = _fresh_uf_rate(config.uf_valor_clp, config.uf_fecha)
    rate = _numeric(config.uf_valor_clp) if fresh else None
    extracted["precio_raw"] = str(extracted.get("price") or "")
    extracted["precio_moneda_original"] = currency
    extracted["precio_original_num"] = number
    extracted["precio_uf"] = number if currency == "UF" else (round(number / float(rate), 2) if rate else None)
    extracted["precio_clp"] = int(round(number * float(rate))) if currency == "UF" and rate else (
        int(number) if currency == "CLP" else None
    )
    extracted["precio_uf_normalizado"] = extracted["precio_uf"]
    extracted["precio_clp_normalizado"] = extracted["precio_clp"]
    extracted["uf_valor_usado"] = float(rate) if rate else None
    extracted["uf_fecha"] = str(config.uf_fecha) if rate else ""
    extracted["uf_source"] = str(getattr(config, "uf_source", "") or "") if rate else ""
    extracted["precio_conversion_source"] = "documented_fresh_uf_rate" if rate else "native_currency_only"
    extracted["precio_conversion_fuente"] = str(getattr(config, "uf_source", "") or "") if rate else ""


def _page_validator(search: SearchConfig):
    def validate_page(url: str, html: str) -> dict[str, Any]:
        path = urlparse(url).path.rstrip("/")
        for commune in search.communes:
            if search_path_matches_config(path, search, commune):
                result = verify_search_page(url, html, search, commune)
                result["commune"] = commune
                return result
        return {"verified": False, "reason": "pagination_left_configured_search_route"}
    return validate_page


def _detail_property_type(search: SearchConfig, record: dict[str, Any], extracted: dict[str, Any]) -> str:
    path = urlparse(str(record.get("url") or "")).path.lower()
    for property_type, operations in PROPERTY_CATEGORIES.items():
        if operations.get(search.operation) and path.startswith(f"/{operations[search.operation]}/"):
            return property_type
    # Parcels and general terrain listings share Yapo's category. The subtype
    # filter below uses detail text and retains uncertainty instead of guessing.
    return ""


def _save_search_outputs(summary: dict[str, Any], records: list[dict[str, Any]], output_dir: Path) -> dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    batch = str(summary["batch_id"])
    summary_path = output_dir / f"yapo_search_{batch}_summary.json"
    records_path = output_dir / f"yapo_search_{batch}_records.json"
    csv_path = output_dir / f"yapo_search_{batch}_records.csv"
    fields = (
        "schema_version", "origen", "source_portal", "source", "run_id", "batch_id",
        "listing_id", "url", "canonical_url", "source_search_url", "page_number",
        "resolved_url", "url_changed_after_fetch", "availability_url_changed",
        "availability_http_status", "availability_html_validation_status", "current_resolved_url",
        "current_canonical_url", "historic_html_snapshot_used", "extraction_fetch_source",
        "mongo_existing_match", "sample_selection_role", "search_presence_status",
        "region", "region_original", "region_search_scope", "region_source", "region_evidence",
        "comuna", "comuna_original",
        "comuna_slug", "operation", "operacion", "property_type", "tipo_propiedad",
        "price_raw", "precio_raw", "price_value", "price_currency", "precio_moneda_original",
        "precio_original_num", "precio_uf", "precio_clp", "uf_value_clp", "uf_date", "uf_source",
        "filter_status", "filter_validation",
        "title", "description", "publicador_visible", "publicador", "seller_name",
        "contact_name", "contact_identity_available", "contact_phone", "contact_email", "contact_available",
        "contact_button_available", "contact_data_available", "contact_phone_button_available",
        "contact_email_button_available", "contact_form_button_available", "contact_whatsapp_button_available",
        "contact_phone_data_available", "contact_email_data_available", "contact_whatsapp_data_available",
        "contact_whatsapp_url",
        "contact_phone_available", "contact_email_available", "contact_form_available",
        "contact_whatsapp_available",
        "image_urls", "enlaces_fotos",
        "dormitorios", "banos", "estacionamientos", "m2_construidos", "m2_totales",
        "superficie_total", "superficie_util", "direccion_exacta", "attributes", "raw_attributes",
        "fecha_publicacion", "fecha_publicacion_raw", "fecha_publicacion_source", "fecha_publicacion_status",
        "fecha_publicacion_evidence", "fecha_actualizacion", "fecha_actualizacion_raw",
        "fecha_actualizacion_source", "fecha_actualizacion_status", "fecha_actualizacion_evidence",
        "fecha_extraccion", "fecha_extraccion_at", "details", "publisher_profile_context", "publisher_field_provenance",
        "publisher_identity_candidates", "seller_type", "seller_profile_id", "seller_profile_url",
        "listing_advertiser", "listing_advertiser_type", "classification", "classification_evidence",
        "classification_state", "classification_reason", "classification_evidence_strength",
        "classification_filter", "commercial_route", "review_priority", "publisher_history",
        "classification_requires_review", "classification_contradictions",
        "availability_status", "availability_checked_at", "availability_source",
        "availability_evidence", "availability_transport_error", "availability_check_blocked",
        "quality_score", "quality_score_status", "quality_score_version", "quality_score_components",
        "quality_score_weights", "quality_score_note",
        "assignment_ready", "exclude_from_assignment", "assignment_block_reasons",
        "classification_debug", "gestion", "pipeline_state",
        "pipeline_complete", "scrape_stage", "needs_rescrape", "html_validation_status",
        "processed_at", "updated_at", "fecha_scraping",
        "extraction_issues",
    )
    _write_json(records_path, records)
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for record in records:
            row = dict(record)
            classification = record.get("classification") or {}
            row["classification_state"] = classification.get("state") or ""
            row["classification_reason"] = classification.get("reason") or ""
            row["classification_filter"] = classification.get("classification_filter") or ""
            row["commercial_route"] = classification.get("commercial_route") or ""
            row["review_priority"] = classification.get("review_priority") or ""
            row["classification_evidence_strength"] = classification.get("evidence_strength") or ""
            row["classification_requires_review"] = bool(classification.get("requires_review"))
            row["classification_contradictions"] = classification.get("contradictions") or []
            for field in (
                "filter_validation", "classification", "classification_evidence", "extraction_issues",
                "classification_contradictions", "assignment_block_reasons",
                "gestion", "image_urls", "enlaces_fotos", "attributes", "raw_attributes", "details",
                "publisher_profile_context", "publisher_field_provenance", "publisher_identity_candidates", "publisher_history",
                "classification_debug", "region_evidence", "fecha_publicacion_evidence",
                "fecha_actualizacion_evidence",
                "availability_evidence", "quality_score_components", "quality_score_weights",
            ):
                row[field] = json.dumps(row.get(field), ensure_ascii=False, separators=(",", ":"))
            writer.writerow(row)
    summary["records_json"] = str(records_path)
    summary["records_csv"] = str(csv_path)
    summary["summary_report"] = str(summary_path)
    _write_json(summary_path, summary)
    return {"summary": str(summary_path), "records_json": str(records_path), "records_csv": str(csv_path)}


def _apply_yapo_availability_hold(record: dict[str, Any]) -> None:
    """Require a current explicit availability signal before assignment can be ready."""
    status = str(record.get("availability_status") or "NO_VERIFICADO").upper()
    record.setdefault("availability_status", status)
    record.setdefault("availability_checked_at", "")
    record.setdefault("availability_source", "not_observed")
    record.setdefault("availability_evidence", ["no_current_availability_check"])
    classification = dict(record.get("classification") or {})
    if record.get("scrape_stage") == "needs_rescrape" and not classification:
        reasons = list(record.get("assignment_block_reasons") or ["needs_rescrape"])
        record["assignment_ready"] = False
        record["exclude_from_assignment"] = True
        record["assignment_block_reasons"] = reasons
        return
    if str(classification.get("state") or "").upper() == "AD_REMOVED":
        reasons = sorted(set([*(classification.get("assignment_block_reasons") or []), "ad_removed"]))
        classification.update({
            "requires_review": False,
            "manual_review_required": False,
            "assignment_ready": False,
            "exclude_from_assignment": True,
            "assignment_block_reasons": reasons,
        })
        record["classification"] = classification
        record["assignment_ready"] = False
        record["exclude_from_assignment"] = True
        record["assignment_block_reasons"] = reasons
        return
    if status == "ACTIVO":
        return
    reason = (
        "yapo_listing_deactivated"
        if status == "DESACTIVADO"
        else "yapo_availability_not_confirmed"
    )
    reasons = list(classification.get("assignment_block_reasons") or [])
    classification.update({
        "manual_review_required": True,
        "manual_review_reason": reason,
        "assignment_ready": False,
        "exclude_from_assignment": True,
        "assignment_block_reasons": sorted(set([*reasons, reason])),
    })
    record["classification"] = classification
    record["assignment_ready"] = False
    record["exclude_from_assignment"] = True
    record["assignment_block_reasons"] = classification["assignment_block_reasons"]


def _reclassify_batch_by_exact_profile(records_out: list[dict[str, Any]], *, operational_priority=False, adjudicator=None) -> None:
    """Apply exact-profile evidence after every listing in the search batch is parsed."""
    indexes: list[int] = []
    classifier_inputs: list[dict[str, Any]] = []
    passthrough_fields = (
        "listing_id", "url", "seller_profile_id", "seller_profile_url", "seller_type",
        "listing_advertiser", "listing_advertiser_type", "listing_advertiser_type_source",
        "publicador_visible", "publicador", "seller_name", "contact_name", "contact_logo_alt",
        "seller_jsonld_name", "contact_badges_text", "publisher_field_provenance",
        "publisher_profile_context", "publisher_history", "title", "description", "descripcion", "images", "image_urls",
        "broker_registry_match",
        "comuna", "comuna_slug", "direccion_exacta", "operation", "property_type",
        "filter_status", "html_validation_status", "availability_status",
    )
    for index, record in enumerate(records_out):
        details = record.get("details")
        if not isinstance(details, dict) or str(record.get("html_validation_status") or "").upper() != "OK":
            _apply_yapo_availability_hold(record)
            continue
        extracted = dict(details)
        for field in passthrough_fields:
            value = record.get(field)
            if value not in (None, "", [], {}):
                extracted[field] = value
        indexes.append(index)
        classifier_inputs.append(extracted)

    if operational_priority:
        from .operational_classifier import classify_operational_batch
        batch_results = classify_operational_batch(classifier_inputs, adjudicator=adjudicator)
    else:
        batch_results = classify_yapo_batch(classifier_inputs) if classifier_inputs else []
    for index, result in zip(indexes, batch_results):
        record = records_out[index]
        if isinstance(result, dict):
            record["classification"] = result
            record["commercial_route"] = result.get("commercial_route") or ""
            record["classification_filter"] = result.get("classification_filter") or ""
            if str(result.get("state") or "").startswith("CORREDOR"):
                record["assignment_ready"] = False
                record["exclude_from_assignment"] = True
            record["classification_evidence"] = _add_uncertain_information_gap_evidence(result)
            record["classification_debug"] = {
                "evidence_strength": result.get("evidence_strength"),
                "contradictions": result.get("contradictions") or [],
                "requires_review": result.get("requires_review"),
                "profile_corroboration": result.get("profile_corroboration"),
                "deepseek_enabled": adjudicator is not None,
                "deepseek_call_executed": bool(result.get("deepseek_call_executed")),
            }
            if operational_priority:
                record["deepseek_call_executed"] = bool(result.get("deepseek_call_executed"))
                record["deepseek_status"] = result.get("deepseek_status")
            record["pipeline_complete"] = bool(
                not result.get("deepseek_required") and not record.get("extraction_issues")
                and result.get("state") in {
                    "CORREDOR_SEGURO", "CORREDOR_PROBABLE", "DUEÑO_SEGURO", "DUEÑO_PROBABLE",
                }
            )
            record["pipeline_state"] = "CLASSIFIED" if record["pipeline_complete"] else "UNCERTAIN_PENDING_REVIEW"
        _apply_yapo_availability_hold(record)


def run_search(
    search: SearchConfig,
    config: AppConfig | None = None,
    *,
    additional_existing_ids: set[str] | None = None,
    additional_existing_urls: set[str] | None = None,
    record_callback: Callable[[dict[str, Any], str], None] | None = None,
    discovery_callback: Callable[[dict[str, Any]], None] | None = None,
    include_existing: bool = False,
    prioritize_new_with_control: bool = False,
    historical_control_limit: int = 0,
    balance_page_depth: bool = False,
    verify_current_availability: bool = False,
    fresh_detail_only: bool = False,
    resume_records: dict[str, dict[str, Any]] | None = None,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    operational_priority: bool = False,
    adjudicator=None,
    download_workers: int = DEFAULT_DOWNLOAD_WORKERS,
    request_controller: ProxyRequestController | None = None,
    discovery_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the shared read-only search engine; offline simulation is the default."""
    started_monotonic = time.perf_counter()
    if not isinstance(search, SearchConfig):
        raise TypeError("run_search requiere SearchConfig validado.")
    download_workers = normalize_download_workers(download_workers)
    if search.live and download_workers != 1:
        raise ValueError("La búsqueda live está fijada temporalmente en un trabajador de descarga.")
    config = config or AppConfig()
    if search.live:
        config.yapo_profile_lookup_enabled = False
        config.yapo_profile_max_profiles = 0
    config.ensure_layout()
    uf_refresh_error = str(getattr(config, "uf_refresh_error", "") or "")
    uf_retrieved_at = str(getattr(config, "uf_retrieved_at", "") or "")
    uf_auto_refresh = bool(getattr(config, "uf_auto_refresh_on_live", False))
    if search.live and uf_auto_refresh and str(getattr(config, "uf_refresh_attempt_date", "") or "") != chile_today().isoformat():
        try:
            rate = refresh_config_uf(config)
            uf_retrieved_at = rate.retrieved_at
        except OfficialUFRetrievalError as exc:
            # A stale environment default must never be used silently for a
            # live search or a cross-currency filter.
            config.uf_valor_clp = 0.0
            config.uf_fecha = ""
            config.uf_source = ""
            config.uf_retrieved_at = ""
            uf_retrieved_at = ""
            uf_refresh_error = f"uf_rate_unverified:{type(exc).__name__}"
            config.uf_refresh_attempt_date = chile_today().isoformat()
            config.uf_refresh_status = "FAILED"
            config.uf_refresh_error = uf_refresh_error
    elif search.live and uf_auto_refresh and str(getattr(config, "uf_refresh_attempt_date", "") or "") == chile_today().isoformat():
        uf_refresh_error = str(getattr(config, "uf_refresh_error", "") or "")
    batch_id = search.batch_id or config.generate_batch_id()
    timestamp = datetime.now(timezone.utc).isoformat()
    scopes = search.start_urls()
    output_dir = Path(search.output_dir).expanduser() if search.output_dir else config.reports_dir / "general_search"
    summary: dict[str, Any] = {
        "engine": "scrapers.scraper_yapo.pilot.run_search",
        "generated_at": timestamp,
        "scope": search.to_dict(),
        "batch_id": batch_id,
        "start_urls": [{"url": url, "commune": commune} for url, commune in scopes],
        "mode": "live_read_only" if search.live else "offline_simulation",
        "pages_visited": 0, "pagination_complete": False,
        "pagination_cause": "offline_simulation_no_requests" if not search.live else "not_started",
        "listing_selection_complete": True, "selection_truncated": False,
        "selection_dropped_count": 0,
        "search_filters_verified": False, "page_log": [], "errors_or_blocks": [],
        "ads_discovered": 0, "batch_duplicates": 0, "mongo_existing": 0,
        "new_ads": 0, "mongo_dedup_verified": False,
        "records_selected_for_processing": 0,
        "include_existing_for_audit": bool(include_existing),
        "mongo_existing_processed_for_audit": 0,
        "controlled_sample_target": search.max_listings,
        "controlled_sample_processed": 0, "controlled_sample_complete": False,
        "selection_policy": (
            "page_depth_balanced_new_first_with_historical_control"
            if prioritize_new_with_control and balance_page_depth else
            "new_first_with_historical_control" if prioritize_new_with_control else
            "new_only_unless_audit_enabled"
        ),
        "page_depth_balanced": bool(balance_page_depth),
        "historical_control_limit": historical_control_limit,
        "candidate_pool_size": search.candidate_pool_size or search.max_listings,
        "candidate_page_depth_by_role": {},
        "new_priority_selected": 0, "historical_control_selected": 0,
        "new_candidates_in_pool": 0, "historical_candidates_in_pool": 0,
        "mongo_dedup_status": "not_attempted", "filter_matches": 0,
        "staging_existing": 0, "staging_upsert_callbacks": 0,
        "excluded_out_of_filter": 0, "pending_filter_validation": 0,
        "commercial_candidate_count": 0, "broker_excluded_count": 0,
        "preliminary_classification_counts": {}, "extraction_error_counts": {},
        "proxy_requests": 0, "request_attempts": 0, "successful_downloads": 0,
        "discovery_reused_from_checkpoint": False,
        "pages_reused_from_checkpoint": 0,
        "recorded_pagination_request_events_not_replayed": 0,
        "detail_download_workers": download_workers,
        "cache_responses": 0, "invalid_or_removed_ads": 0,
        "availability_checks": 0, "availability_live_confirmed": 0,
        "availability_not_verified": 0, "availability_blocked_count": 0,
        "availability_transport_errors": 0, "availability_url_change_count": 0,
        "availability_from_fresh_detail_download": 0,
        "portal_blocked_count": 0,
        "portal_block_reason": "",
        "skipped_after_portal_block": 0,
        "stopped_on_portal_block": False,
        "stopped_by_user": False,
        "deepseek_calls": 0, "deepseek_enabled": False, "mongo_writes": 0,
        "assignment_runs": 0, "distribution_runs": 0, "notifications": 0,
        "uf_value_clp": config.uf_valor_clp, "uf_date": config.uf_fecha,
        "uf_source": str(getattr(config, "uf_source", "") or ""),
        "uf_retrieved_at": uf_retrieved_at,
        "uf_refresh_status": str(getattr(config, "uf_refresh_status", "") or ("FAILED" if uf_refresh_error else ("SII_OFFICIAL" if uf_retrieved_at else ("not_refreshed" if search.live else "offline_config")))),
        "uf_conversion_fresh": _fresh_uf_rate(config.uf_valor_clp, config.uf_fecha),
        "filter_evidence": FILTER_EVIDENCE,
        "all_region_communes_supported": False,
        "commercial_result_available": False,
        "elapsed_seconds": 0.0, "elapsed_minutes": 0.0,
    }
    records_out: list[dict[str, Any]] = []
    active_request_controller = request_controller

    def notify_progress(event: dict[str, Any]) -> None:
        if progress_callback is None:
            return
        try:
            progress_callback(event)
        except Exception:
            # Progress reporting is observability only and cannot fail a run.
            pass

    def emit_staging_checkpoint(record: dict[str, Any], phase: str) -> None:
        if record_callback is None:
            return
        try:
            record_callback(record, phase)
            summary["staging_upsert_callbacks"] += 1
            if phase == "preliminary":
                if active_request_controller is not None:
                    controller_snapshot = active_request_controller.snapshot()
                    summary["proxy_request_telemetry"] = controller_snapshot
                    summary["proxy_requests"] = controller_snapshot["metrics"]["responses_received"]
                    summary["request_attempts"] = controller_snapshot["metrics"]["request_attempts"]
                notify_progress({
                    "phase": "processing",
                    "stage": "details",
                    "pages_visited": summary.get("pages_visited", 0),
                    "pages": summary.get("pages_visited", 0),
                    "properties_discovered": summary.get("ads_discovered_unique", 0),
                    "found": summary.get("ads_discovered_unique", 0),
                    "processed": len(records_out),
                    "done": len(records_out),
                    "total": summary.get("records_selected_for_processing", 0),
                    "proxy_requests": summary.get("proxy_requests", 0),
                    "errors": len(summary.get("errors_or_blocks") or []),
                })
        except Exception as exc:
            listing_id = str(record.get("listing_id") or "unknown")
            raise RuntimeError(f"yapo_staging_checkpoint_failed:{listing_id}:{type(exc).__name__}") from None

    if not search.live:
        summary["pagination_cause"] = "offline_simulation_no_requests"
        summary["elapsed_seconds"] = round(time.perf_counter() - started_monotonic, 3)
        summary["elapsed_minutes"] = round(summary["elapsed_seconds"] / 60, 3)
        summary["files"] = _save_search_outputs(summary, records_out, output_dir)
        return summary

    proxy_manager = ProxyManager.from_config(config)
    if not proxy_manager.has_proxies():
        summary["pagination_cause"] = "proxy_unavailable"
        summary["errors_or_blocks"].append("FlashProxy no está configurado; se bloqueó cualquier conexión directa.")
        summary["elapsed_seconds"] = round(time.perf_counter() - started_monotonic, 3)
        summary["elapsed_minutes"] = round(summary["elapsed_seconds"] / 60, 3)
        summary["files"] = _save_search_outputs(summary, records_out, output_dir)
        return summary
    if verify_current_availability and getattr(proxy_manager, "provider", "flashproxy") != "flashproxy":
        summary["pagination_cause"] = "flashproxy_required"
        summary["errors_or_blocks"].append("FlashProxy no está seleccionado; se bloqueó la conexión con otro proxy.")
        summary["elapsed_seconds"] = round(time.perf_counter() - started_monotonic, 3)
        summary["elapsed_minutes"] = round(summary["elapsed_seconds"] / 60, 3)
        summary["files"] = _save_search_outputs(summary, records_out, output_dir)
        return summary

    event_stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    safe_batch_id = re.sub(r"[^A-Za-z0-9_-]+", "_", str(batch_id))[:100]
    if active_request_controller is None:
        active_request_controller = ProxyRequestController(
            min_interval_seconds=float(getattr(config, "yapo_proxy_min_interval_seconds", 5.0)),
            max_in_flight=int(getattr(config, "yapo_proxy_max_in_flight", 1)),
            event_log_path=config.reports_dir / f"yapo_proxy_events_{safe_batch_id}_{event_stamp}.jsonl",
        )
    summary["proxy_request_events_path"] = str(active_request_controller.event_log_path or "")
    summary["proxy_request_policy"] = {
        "min_interval_seconds": active_request_controller.min_interval_seconds,
        "max_in_flight": active_request_controller.max_in_flight,
        "download_workers": download_workers,
        "local_parse_workers": max(1, min(8, int(getattr(config, "yapo_local_parse_workers", 4)))),
    }

    discovery_report: dict[str, Any] = {}
    if discovery_snapshot is not None:
        try:
            from .local_recovery import scope_key
        except ImportError:  # pragma: no cover - direct script execution
            from local_recovery import scope_key
        if not search.live:
            raise ValueError("checkpoint_discovery_reuse_requires_live_search")
        if discovery_snapshot.get("scope") != scope_key(search):
            raise ValueError("checkpoint_discovery_scope_mismatch")
        if discovery_snapshot.get("pagination_complete") is not True:
            raise ValueError("checkpoint_discovery_not_complete")
        recovered_records = discovery_snapshot.get("records")
        recovered_pages = discovery_snapshot.get("page_log")
        if not isinstance(recovered_records, list) or not isinstance(recovered_pages, list):
            raise ValueError("checkpoint_discovery_payload_invalid")
        discovered = [dict(row) for row in recovered_records if isinstance(row, dict)]
        if len(discovered) != len(recovered_records) or not discovered:
            raise ValueError("checkpoint_discovery_records_invalid")
        if discovery_callback is not None:
            for row in discovered:
                discovery_callback(row)
        discovery_report.update({
            "pages": list(recovered_pages),
            "pagination_complete": True,
            "pagination_cause": "reused_complete_local_checkpoint",
            "errors": [],
            "proxy_requests": 0,
            "request_attempts": 0,
            "successful_downloads": 0,
            "cache_responses": 0,
            "playwright_internal_events": 0,
            "reused_from_checkpoint": True,
        })
        summary["discovery_reused_from_checkpoint"] = True
        summary["pages_reused_from_checkpoint"] = len(recovered_pages)
        summary["recorded_pagination_request_events_not_replayed"] = sum(
            len(page.get("pagination_request_urls") or []) for page in recovered_pages
            if isinstance(page, dict)
        )
    else:
        try:
            discovered = discover_listing_urls(
                [url for url, _ in scopes],
                max_pages=search.max_pages,
                max_urls=search.candidate_pool_size or search.max_listings,
                until_end=True,
                batch_id=batch_id,
                target_communes=list(search.communes),
                report=discovery_report,
                config=config,
                proxy_manager=proxy_manager,
                request_controller=active_request_controller,
                page_filter_validator=_page_validator(search),
                progress_callback=progress_callback,
                discovery_callback=discovery_callback,
                should_stop=should_stop,
            )
        except Exception as exc:
            discovered = []
            discovery_report.update({
                "pages": [], "pagination_complete": False,
                "pagination_cause": "discovery_exception",
                "errors": [f"{type(exc).__name__}: {exc}"],
            })

    pages = discovery_report.get("pages") or []
    summary.update({
        "pages_visited": 0 if discovery_report.get("reused_from_checkpoint") else len(pages),
        "pages_restored_from_checkpoint": len(pages) if discovery_report.get("reused_from_checkpoint") else 0,
        "pagination_complete": bool(discovery_report.get("pagination_complete")),
        "pagination_cause": discovery_report.get("pagination_cause") or "unknown",
        "listing_selection_complete": not bool(discovery_report.get("selection_truncated")),
        "selection_truncated": bool(discovery_report.get("selection_truncated")),
        "selection_dropped_count": int(discovery_report.get("selection_dropped_count") or 0),
        "page_log": pages,
        "errors_or_blocks": list(discovery_report.get("errors") or []),
        "proxy_requests": int(discovery_report.get("proxy_requests") or 0),
        "request_attempts": int(discovery_report.get("request_attempts") or 0),
        "successful_downloads": int(discovery_report.get("successful_downloads") or 0),
        "cache_responses": int(discovery_report.get("cache_responses") or 0),
        "stopped_by_user": bool(discovery_report.get("stopped_by_user")),
        "playwright_internal_events": int(discovery_report.get("playwright_internal_events") or 0),
    })
    summary["proxy_request_telemetry"] = active_request_controller.snapshot()
    summary["proxy_requests"] = summary["proxy_request_telemetry"]["metrics"]["responses_received"]
    summary["request_attempts"] = summary["proxy_request_telemetry"]["metrics"]["request_attempts"]
    notify_progress({
        "phase": "discovery_complete",
        "pages_visited": summary["pages_visited"],
        "properties_discovered": len(discovered),
        "processed": 0,
        "total": 0,
        "errors": len(summary["errors_or_blocks"]),
    })
    discovery_was_blocked = any(
        str(page.get("status") or "").casefold() == "blocked" for page in pages
    ) or summary["pagination_cause"] in {
        "html_blocked", "proxy_blocked", "blocked_or_download_error",
    } or any("yapo_blocked" in str(error).casefold() for error in summary["errors_or_blocks"])
    discovery_was_blocked = discovery_was_blocked or active_request_controller.stopped
    if discovery_was_blocked:
        active_request_controller.close_http_sessions()
        summary["portal_blocked_count"] += 1
        discovery_block_evidence = [
            *(discovery_report.get("errors") or []),
            *(str(page.get("error") or page.get("status") or "") for page in pages
              if str(page.get("status") or "").casefold() == "blocked"),
            summary.get("pagination_cause") or "",
        ]
        summary["portal_block_reason"] = _portal_block_reason(" ".join(map(str, discovery_block_evidence)))
        summary["stopped_on_portal_block"] = True
        summary["search_filters_verified"] = False
        summary["errors_or_blocks"].append("search_stopped_after_portal_block")
        summary["elapsed_seconds"] = round(time.perf_counter() - started_monotonic, 3)
        summary["elapsed_minutes"] = round(summary["elapsed_seconds"] / 60, 3)
        summary["proxy_request_telemetry"] = active_request_controller.snapshot()
        summary["files"] = _save_search_outputs(summary, records_out, output_dir)
        return summary
    if uf_refresh_error:
        summary["errors_or_blocks"].append(uf_refresh_error)
    summary["search_filters_verified"] = bool(pages) and all(
        bool((page.get("filter_validation") or {}).get("verified"))
        for page in pages
    )
    parsed_pages = [page for page in pages if page.get("status") in {"complete", "empty"}]
    summary["pages_complete"] = len(parsed_pages)
    summary["pages_not_verified"] = len(pages) - len(parsed_pages)
    summary["ads_discovered"] = sum(int(page.get("listing_count") or 0) for page in parsed_pages)
    summary["batch_duplicates"] = sum(int(page.get("duplicate_count") or 0) for page in parsed_pages)

    # Repeated commune searches can return the same ad. Deduplicate in memory
    # before the read-only Mongo identity lookup.
    unique: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    for row in discovered:
        normalized_url = normalize_yapo_url(str(row.get("url") or ""))
        listing_id = str(row.get("listing_id") or _listing_id(normalized_url))
        if not normalized_url or not listing_id:
            summary["errors_or_blocks"].append("discovered_listing_missing_identity")
            continue
        if normalized_url in seen_urls or listing_id in seen_ids:
            summary["batch_duplicates"] += 1
            continue
        seen_urls.add(normalized_url)
        seen_ids.add(listing_id)
        source_url = str(row.get("source_search_url") or "")
        commune = next((slug for url, slug in scopes if url == source_url), "")
        unique.append({
            **row, "url": normalized_url, "listing_id": listing_id,
            "source_search_url": source_url,
            "search_commune": commune,
            "search_operation": str(getattr(search, "operation", "") or ""),
            "search_property_type": str(getattr(search, "property_type", "") or ""),
            "search_region": str(getattr(search, "region", "") or ""),
            "region_slug": str(getattr(search, "region_slug")),
        })

    summary["ads_discovered_unique"] = len(unique)
    new_candidates: list[dict[str, Any]] = []
    historical_candidates: list[dict[str, Any]] = []
    if not unique:
        summary["mongo_dedup_verified"] = True
        summary["mongo_dedup_status"] = "not_required_no_ads"
        new_records: list[dict[str, Any]] = []
    elif not config.mongo_uri:
        summary["mongo_dedup_verified"] = False
        summary["mongo_dedup_status"] = "unverified_missing_mongo_uri"
        summary["errors_or_blocks"].append("MONGO_URI ausente; no se pueden marcar anuncios como nuevos.")
        new_records = []
    else:
        try:
            store = MongoStore(config)
            ids = [row["listing_id"] for row in unique]
            urls = [str(value) for row in unique for value in (row.get("url"), row.get("canonical_url")) if value]
            mongo_ids = {str(value) for value in store.existing_listing_ids(ids) if str(value)}
            mongo_urls = {
                normalize_yapo_url(str(value))
                for value in store.existing_listing_urls(urls)
                if normalize_yapo_url(str(value))
            }
            staging_ids = {str(value) for value in (additional_existing_ids or set()) if str(value)}
            staging_urls = {
                normalize_yapo_url(str(value))
                for value in (additional_existing_urls or set())
                if normalize_yapo_url(str(value))
            }
            summary["staging_existing"] = sum(
                row["listing_id"] in staging_ids or normalize_yapo_url(row["url"]) in staging_urls
                for row in unique
            )
            summary["mongo_dedup_verified"] = True
            summary["mongo_dedup_status"] = (
                "verified_read_only_main_and_staging"
                if staging_ids or staging_urls else "verified_read_only"
            )
            summary["mongo_existing"] = sum(
                row["listing_id"] in mongo_ids or normalize_yapo_url(row["url"]) in mongo_urls
                for row in unique
            )
            staged_records = [
                row for row in unique
                if row["listing_id"] in staging_ids or normalize_yapo_url(row["url"]) in staging_urls
            ]
            eligible_rows = [row for row in unique if row not in staged_records]
            new_candidates = [
                row for row in eligible_rows
                if row["listing_id"] not in mongo_ids and normalize_yapo_url(row["url"]) not in mongo_urls
            ]
            historical_candidates = [row for row in eligible_rows if row not in new_candidates]
            summary["new_candidates_in_pool"] = len(new_candidates)
            summary["historical_candidates_in_pool"] = len(historical_candidates)
            if prioritize_new_with_control:
                target = search.max_listings or 0
                control_count = min(max(0, historical_control_limit), target, len(historical_candidates))
                control_candidates = sorted(
                    historical_candidates,
                    key=lambda item: hashlib.sha256(
                        f"{batch_id}:{item['listing_id']}:historical-control".encode("utf-8")
                    ).hexdigest(),
                )
                if balance_page_depth:
                    chosen_new = _select_page_depth_balanced(
                        new_candidates, min(len(new_candidates), max(0, target - control_count)),
                        seed=f"{batch_id}:new",
                    )
                    chosen_history = _select_page_depth_balanced(
                        control_candidates, control_count, seed=f"{batch_id}:history",
                    )
                else:
                    chosen_new = new_candidates[:max(0, target - control_count)]
                    chosen_history = control_candidates[:control_count]
                remaining = max(0, target - len(chosen_new) - len(chosen_history))
                if remaining:
                    selected_new_ids = {str(item.get("listing_id") or "") for item in chosen_new}
                    extra_new = [item for item in new_candidates
                                 if str(item.get("listing_id") or "") not in selected_new_ids][:remaining]
                    chosen_new.extend(extra_new)
                    remaining -= len(extra_new)
                if remaining:
                    selected_history_ids = {str(item.get("listing_id") or "") for item in chosen_history}
                    extra_history = [row for row in control_candidates
                                     if str(row.get("listing_id") or "") not in selected_history_ids][:remaining]
                    chosen_history.extend(extra_history)
                new_records = [
                    {**row, "mongo_existing_match": False, "sample_selection_role": "NEW_PRIORITY"}
                    for row in chosen_new
                ] + [
                    {**row, "mongo_existing_match": True, "sample_selection_role": "HISTORICAL_CONTROL"}
                    for row in chosen_history
                ]
                summary["new_priority_selected"] = len(chosen_new)
                summary["historical_control_selected"] = len(chosen_history)
                summary["mongo_existing_processed_for_audit"] = len(chosen_history)
            else:
                new_records = [
                    {**row, "mongo_existing_match": False, "sample_selection_role": "NEW_PRIORITY"}
                    for row in new_candidates
                ]
            if include_existing:
                new_records = [
                    {
                        **row,
                        "mongo_existing_match": row["listing_id"] in mongo_ids or normalize_yapo_url(row["url"]) in mongo_urls,
                        "sample_selection_role": "HISTORICAL_CONTROL"
                        if row["listing_id"] in mongo_ids or normalize_yapo_url(row["url"]) in mongo_urls
                        else "NEW_PRIORITY",
                    }
                    for row in unique
                ]
                summary["mongo_existing_processed_for_audit"] = summary["mongo_existing"]
        except Exception as exc:
            summary["mongo_dedup_verified"] = False
            summary["mongo_dedup_status"] = "unverified_unavailable"
            summary["errors_or_blocks"].append(f"mongo_dedup_unverified:{type(exc).__name__}")
            new_records = []
    summary["selected_page_depth_counts"] = _selected_page_depth_counts(new_records)
    summary["selected_page_depth_by_role"] = {
        role: _selected_page_depth_counts([row for row in new_records if row.get("sample_selection_role") == role])
        for role in ("NEW_PRIORITY", "HISTORICAL_CONTROL")
    }
    summary["candidate_page_depth_by_role"] = {
        "NEW_PRIORITY": _selected_page_depth_counts(new_candidates),
        "HISTORICAL_CONTROL": _selected_page_depth_counts(historical_candidates),
    }
    summary["new_ads"] = max(0, len(unique) - summary["mongo_existing"]) if summary["mongo_dedup_verified"] else None
    summary["records_selected_for_processing"] = len(new_records)
    notify_progress({
        "phase": "selected",
        "stage": "details",
        "pages_visited": summary.get("pages_visited", 0),
        "pages": summary.get("pages_visited", 0),
        "properties_discovered": len(unique),
        "found": len(unique),
        "processed": 0,
        "done": 0,
        "total": len(new_records),
        "proxy_requests": summary.get("proxy_requests", 0),
        "errors": len(summary.get("errors_or_blocks") or []),
    })

    availability_stop_due_to_block = False
    summary["reused_verified_details"] = 0
    if summary["search_filters_verified"] and summary["mongo_dedup_verified"]:
        reused_records: dict[str, dict[str, Any]] = {}
        if resume_records:
            from .local_recovery import reuse_verified_record
            for candidate in new_records:
                candidate_id = str(candidate.get("listing_id") or "")
                saved = resume_records.get(candidate_id)
                reused = reuse_verified_record(candidate, saved, search, config) if saved else None
                if reused is not None:
                    reused_records[candidate_id] = reused
        download_rows = [
            candidate for candidate in new_records
            if str(candidate.get("listing_id") or "") not in reused_records
        ]
        network_request_expected = {
            str(candidate.get("listing_id") or ""): bool(
                fresh_detail_only
                or find_valid_cached_html_path(candidate["url"], config, batch_id=batch_id) is None
            )
            for candidate in download_rows
        }

        parse_workers = max(1, min(8, int(getattr(config, "yapo_local_parse_workers", 4))))
        parse_executor = ThreadPoolExecutor(
            max_workers=parse_workers, thread_name_prefix="yapo-local-html"
        )

        def schedule_local_parse(downloaded, source_url: str) -> _PrefetchedDetail:
            validation = validate_html(downloaded.html)
            parsed_future = None
            if validation.get("status") == "OK":
                parsed_future = parse_executor.submit(
                    extract_listing_fields, downloaded.html, source_url=source_url
                )
            return _PrefetchedDetail(downloaded, validation, parsed_future)

        def fetch_detail(candidate):
            if fresh_detail_only:
                downloaded = download_html(
                    candidate["url"], config, proxy_manager,
                    batch_id=batch_id, force_refresh=True,
                    request_controller=active_request_controller,
                )
            else:
                downloaded = download_html(
                    candidate["url"], config, proxy_manager,
                    batch_id=batch_id, request_controller=active_request_controller,
                )
            return schedule_local_parse(downloaded, candidate["url"])

        detail_prefetcher = OrderedDownloadPrefetcher(
            download_rows, fetch_detail, workers=download_workers,
        )
        for row in new_records:
            if should_stop is not None and should_stop():
                summary["stopped_by_user"] = True
                summary["pagination_complete"] = False
                summary["pagination_cause"] = "stopped_by_user"
                detail_prefetcher.cancel()
                break
            reused = reused_records.get(str(row.get("listing_id") or ""))
            if reused is not None and not availability_stop_due_to_block:
                records_out.append(reused)
                summary["reused_verified_details"] += 1
                summary["availability_checks"] += 1
                summary["filter_matches" if reused["filter_status"] == "PASA" else "excluded_out_of_filter"] += 1
                emit_staging_checkpoint(reused, "preliminary")
                continue
            if availability_stop_due_to_block:
                detail_prefetcher.cancel()
                summary["skipped_after_portal_block"] += 1
                records_out.append({
                    **row, "filter_status": "PENDIENTE_VALIDACION",
                    "filter_validation": {"status": "PENDIENTE_VALIDACION", "reasons": ["batch_stopped_after_portal_block"]},
                    "classification": {}, "classification_evidence": [],
                    "extraction_issues": ["not_requested_after_portal_block"],
                    "html_validation_status": "NOT_CHECKED_AFTER_PORTAL_BLOCK",
                    "availability_status": "NO_VERIFICADO",
                    "availability_check_blocked": True,
                    "availability_transport_error": "batch_stopped_after_portal_block",
                    "scrape_stage": "needs_rescrape", "needs_rescrape": True,
                    "pipeline_state": "NEEDS_RESCRAPE", "pipeline_complete": False,
                    "assignment_ready": False, "exclude_from_assignment": True,
                    "mongo_write_executed": False,
                })
                records_out[-1].update(calculate_quality_score(records_out[-1]))
                continue
            summary["request_attempts"] += int(network_request_expected.get(str(row.get("listing_id") or ""), False))
            try:
                detail_prefetcher.refill()
                prefetched = detail_prefetcher.get(str(row.get("listing_id") or row.get("url") or ""))
                if isinstance(prefetched, _PrefetchedDetail):
                    downloaded = prefetched.downloaded
                    validation = prefetched.validation
                    parsed_fields_future = prefetched.parsed_fields
                else:  # compatibility for injected test fetchers
                    downloaded = prefetched
                    validation = validate_html(downloaded.html)
                    parsed_fields_future = None
                if downloaded.fetch_source == "cache":
                    summary["cache_responses"] += 1
                elif downloaded.fetch_source == "requests_proxy":
                    summary["successful_downloads"] += 1
                # A historical tombstone is not conclusive for an ad discovered live.
                # Refresh this conflict once; never promote a cached removal to AD_REMOVED.
                if downloaded.fetch_source == "cache" and validation["status"] == "LISTING_REMOVED":
                    summary["cached_removal_rechecks"] = summary.get("cached_removal_rechecks", 0) + 1
                    summary["request_attempts"] += 1
                    downloaded = download_html(
                        row["url"], config, proxy_manager, batch_id=batch_id,
                        force_refresh=True, request_controller=active_request_controller,
                    )
                    if downloaded.fetch_source == "requests_proxy":
                        summary["successful_downloads"] += 1
                    validation = validate_html(downloaded.html)
                    parsed_fields_future = None
                    if validation.get("status") == "OK":
                        parsed_fields_future = parse_executor.submit(
                            extract_listing_fields, downloaded.html, source_url=row["url"]
                        )
                availability = assess_yapo_availability(
                    downloaded.html,
                    fetch_source=str(getattr(downloaded, "fetch_source", "unknown") or "unknown"),
                    validation_status=str(validation.get("status") or ""),
                    status_code=getattr(downloaded, "status_code", None),
                    flashproxy_verified=str(getattr(downloaded, "proxy_provider", "")) == "flashproxy",
                    detail_page=bool(_listing_id(row["url"])),
                )
                availability_extra: dict[str, Any] = {}
                if verify_current_availability:
                    summary["availability_checks"] += 1
                    if downloaded.fetch_source == "cache":
                        if availability_stop_due_to_block:
                            availability_extra = {
                                "availability_transport_error": "batch_stopped_after_proxy_block",
                                "availability_check_blocked": True,
                            }
                        else:
                            live_availability = check_yapo_availability_live(
                                row["url"], config, proxy_manager,
                                request_controller=active_request_controller,
                            )
                            availability = {
                                key: value for key, value in live_availability.items()
                                if key.startswith("availability_")
                            }
                            availability_extra = {
                                key: value for key, value in live_availability.items()
                                if key in {"current_resolved_url", "current_canonical_url"}
                            }
                            if live_availability.get("availability_check_blocked"):
                                availability_stop_due_to_block = True
                                summary["availability_blocked_count"] += 1
                                summary["portal_blocked_count"] += 1
                                summary["portal_block_reason"] = summary["portal_block_reason"] or _portal_block_reason(
                                    live_availability.get("availability_http_status")
                                    or live_availability.get("availability_transport_error")
                                    or live_availability.get("availability_evidence")
                                )
                            if live_availability.get("availability_transport_error"):
                                summary["availability_transport_errors"] += 1
                            if live_availability.get("availability_url_changed"):
                                summary["availability_url_change_count"] += 1
                    else:
                        summary["availability_from_fresh_detail_download"] += 1
                        availability_extra = {
                            "current_resolved_url": str(getattr(downloaded, "resolved_url", "") or row["url"]),
                            "current_canonical_url": "",
                        }
                    if availability.get("availability_status") in {"ACTIVO", "DESACTIVADO"}:
                        summary["availability_live_confirmed"] += 1
                    else:
                        summary["availability_not_verified"] += 1
                if downloaded.blocked or validation["status"] == "BLOCKED":
                    availability_stop_due_to_block = True
                    summary["portal_blocked_count"] += 1
                    summary["portal_block_reason"] = summary["portal_block_reason"] or _portal_block_reason(
                        getattr(downloaded, "status_code", None) or validation.get("reason")
                    )
                    summary["errors_or_blocks"].append(f"listing_blocked:{row['listing_id']}")
                    records_out.append({
                        **row, "filter_status": "PENDIENTE_VALIDACION",
                        "filter_validation": {"status": "PENDIENTE_VALIDACION", "reasons": ["detail_html_blocked"]},
                        "classification": {}, "classification_evidence": [],
                        "extraction_issues": ["listing_blocked"], "detail_error": "blocked",
                        "html_validation_status": validation.get("status") or "BLOCKED",
                        "scrape_stage": "needs_rescrape", "needs_rescrape": True,
                        "pipeline_state": "NEEDS_RESCRAPE", "pipeline_complete": False,
                        **availability,
                        **availability_extra,
                    })
                    records_out[-1].update(calculate_quality_score(records_out[-1]))
                    emit_staging_checkpoint(records_out[-1], "preliminary")
                    continue
                if validation["status"] in {"INVALID", "LISTING_REMOVED"}:
                    summary["invalid_or_removed_ads"] += 1
                    summary["errors_or_blocks"].append(f"listing_invalid_or_removed:{row['listing_id']}:{validation['status']}")
                    removed = (
                        validation["status"] == "LISTING_REMOVED"
                        and downloaded.fetch_source != "cache"
                        and availability.get("availability_status") == "DESACTIVADO"
                    )
                    if validation["status"] == "LISTING_REMOVED" and not removed:
                        summary["errors_or_blocks"][-1] = f"listing_removed_unverified:{row['listing_id']}"
                    removed_classification = _removed_listing_classification(validation) if removed else {}
                    records_out.append({
                        **row, "filter_status": "PENDIENTE_VALIDACION",
                        "filter_validation": {"status": "PENDIENTE_VALIDACION", "reasons": [validation["status"]]},
                        "classification": removed_classification,
                        "classification_evidence": removed_classification.get("evidence") or [],
                        "extraction_issues": [f"html_{validation['status'].lower()}"],
                        "html_validation_status": validation["status"],
                        "scrape_stage": "ad_removed" if removed else "needs_rescrape",
                        "needs_rescrape": not removed,
                        "pipeline_state": "AD_REMOVED" if removed else "NEEDS_RESCRAPE",
                        "pipeline_complete": removed,
                        "assignment_ready": False,
                        "exclude_from_assignment": True,
                        "assignment_block_reasons": ["ad_removed"] if removed else ["html_invalid_needs_rescrape"],
                        **availability,
                        **availability_extra,
                    })
                    records_out[-1].update(calculate_quality_score(records_out[-1]))
                    emit_staging_checkpoint(records_out[-1], "preliminary")
                    continue
                extracted = (
                    parsed_fields_future.result()
                    if parsed_fields_future is not None
                    else extract_listing_fields(downloaded.html, source_url=row["url"])
                )
                if verify_current_availability and downloaded.fetch_source != "cache":
                    availability_extra["current_canonical_url"] = str(extracted.get("canonical_url") or "")
                    current_url = normalize_yapo_url(str(
                        availability_extra.get("current_canonical_url")
                        or availability_extra.get("current_resolved_url")
                        or row["url"]
                    ))
                    if current_url != normalize_yapo_url(row["url"]):
                        summary["availability_url_change_count"] += 1
                    availability_extra["availability_url_changed"] = current_url != normalize_yapo_url(row["url"])
                detail_commune_source = str(extracted.get("comuna") or "")
                detail_commune_evidence = extracted.get("comuna_evidence") if isinstance(extracted.get("comuna_evidence"), dict) else {}
                detail_commune_provenance = str(extracted.get("comuna_source") or "")
                extracted["discovery_comuna"] = row.get("discovery_comuna", "")
                extracted = _enrich_property_fields(extracted, row["url"], config.uf_valor_clp, config.uf_fecha)
                # The shared enrichment adapter historically fills a missing
                # detail commune from the search card. Preserve the detail
                # extractor's own value and provenance so a card-only location
                # cannot become confirmed identity.
                extracted["comuna"] = detail_commune_source
                extracted["comuna_source"] = detail_commune_provenance
                extracted["comuna_evidence"] = detail_commune_evidence
                _apply_schema_price_fields(extracted, config)
                filter_validation = validate_listing_filters(
                    search, row, extracted,
                    uf_value_clp=config.uf_valor_clp,
                    uf_date=config.uf_fecha,
                )
                state_from_path = _detail_property_type(search, row, extracted)
                classification = classify_with_rules(extracted) or {
                    "state": "INCIERTO", "reason": "Clasificación determinista no disponible.",
                    "evidence": [], "source": "technical_validation",
                }
                evidence = _add_uncertain_information_gap_evidence(classification)
                detail_evidence = extracted.get("comuna_evidence") if isinstance(extracted.get("comuna_evidence"), dict) else {}
                detail_commune = str(extracted.get("comuna") or "") if detail_evidence.get("status") == "confirmed_detail" else ""
                detail_region = _detail_region_value(extracted)
                region_status, region_reason, _ = _region_validation(extracted, search)
                record_region = detail_region
                region_source = "detail_header" if detail_region else ""
                if not record_region and region_status == "confirmed_by_search_scope":
                    record_region = search.region
                    region_source = "verified_search_scope"
                description = str(extracted.get("description") or extracted.get("descripcion") or "")
                images = list(extracted.get("images") or extracted.get("image_urls") or [])
                schema_property_type = state_from_path or str(extracted.get("tipo_propiedad") or "")
                if search.property_type in {"terreno", "parcela"}:
                    subtype = (filter_validation.get("checks") or {}).get("property_subtype", {}).get("status")
                    schema_property_type = search.property_type if subtype == "pasa" else ""
                extraction_issues = _extraction_issues(extracted)
                classification_state = str(classification.get("state") or "")
                schema_pipeline_complete = (
                    not extraction_issues
                    and classification_state in {"CORREDOR_SEGURO", "CORREDOR_PROBABLE", "DUEÑO_SEGURO", "DUEÑO_PROBABLE"}
                )
                pipeline_state = "CLASSIFIED" if schema_pipeline_complete else (
                    "UNCERTAIN_PENDING_REVIEW" if classification_state == "INCIERTO" else "EXTRACTOR_DEGRADED"
                )
                resolved_url = normalize_yapo_url(str(getattr(downloaded, "resolved_url", "") or row["url"])) or row["url"]
                resolved_url = normalize_yapo_url(str(extracted.get("canonical_url") or resolved_url)) or resolved_url
                result = {
                    **row,
                    "schema_version": "yapo_propiedades_v1",
                    "origen": "yapo",
                    "source_portal": "yapo",
                    "source": "owner_hunt",
                    "run_id": batch_id,
                    "batch_id": batch_id,
                    "canonical_url": resolved_url,
                    "resolved_url": resolved_url,
                    "url_changed_after_fetch": resolved_url != normalize_yapo_url(row["url"]),
                    "search_presence_status": "PRESENTE_EN_BUSQUEDA_LIVE",
                    "html_validation_status": validation["status"],
                    "needs_rescrape": False,
                    "region": record_region,
                    "region_original": record_region,
                    "region_search_scope": search.region,
                    "region_source": region_source,
                    "region_evidence": {
                        "status": region_status,
                        "evidence": region_reason,
                        "value": record_region,
                    },
                    "comuna": detail_commune,
                    "comuna_original": detail_commune,
                    "comuna_slug": _normalize_location_piece(detail_commune) if detail_commune else "",
                    "operation": search.operation,
                    "operacion": search.operation,
                    "property_type": search.property_type,
                    "tipo_propiedad": schema_property_type,
                    "detail_property_type_from_category": state_from_path,
                    "price_raw": str(extracted.get("price") or ""),
                    "price": str(extracted.get("price") or ""),
                    "precio_raw": str(extracted.get("price") or ""),
                    "price_value": str(extracted.get("price_value") or ""),
                    "price_currency": extracted.get("price_currency") or "",
                    "precio_moneda_original": extracted.get("precio_moneda_original") or "UNKNOWN",
                    "precio_original_num": extracted.get("precio_original_num"),
                    "precio_uf": extracted.get("precio_uf"),
                    "precio_clp": extracted.get("precio_clp"),
                    "precio_uf_normalizado": extracted.get("precio_uf_normalizado"),
                    "precio_clp_normalizado": extracted.get("precio_clp_normalizado"),
                    "uf_valor_usado": extracted.get("uf_valor_usado"),
                    "uf_fecha": extracted.get("uf_fecha") or "",
                    "uf_value_clp": extracted.get("uf_valor_usado"),
                    "uf_date": extracted.get("uf_fecha") or "",
                    "uf_source": extracted.get("uf_source") or "",
                    "precio_conversion_source": extracted.get("precio_conversion_source") or "",
                    "precio_conversion_fuente": extracted.get("precio_conversion_fuente") or "",
                    "filter_status": filter_validation["status"],
                    "filter_validation": filter_validation,
                    "title": extracted.get("title") or "",
                    # Preserve the full description returned by the extractor.
                    "description": description,
                    "descripcion": description,
                    "body_text": description,
                    "body_text_excerpt": description[:600],
                    "body_text_len": len(description),
                    "descripcion_len": len(description),
                    "descripcion_is_truncated": bool(extracted.get("descripcion_is_truncated")),
                    "descripcion_source": extracted.get("descripcion_source") or extracted.get("description_source") or "",
                    "description_truncation_reason": extracted.get("description_truncation_reason") or "",
                    "listing_advertiser_type_source": extracted.get("listing_advertiser_type_source") or "",
                    "description_available": bool(description.strip()),
                    "publicador_visible": extracted.get("publicador_visible") or "",
                    "publicador": extracted.get("publicador_visible") or extracted.get("contact_name") or "",
                    "seller_name": extracted.get("seller_name") or extracted.get("publicador_visible") or "",
                    "seller_type": extracted.get("seller_type") or "",
                    "seller_profile_id": extracted.get("seller_profile_id") or "",
                    "seller_profile_url": extracted.get("seller_profile_url") or "",
                    "seller_jsonld_name": extracted.get("seller_jsonld_name") or "",
                    "listing_advertiser": extracted.get("listing_advertiser") or "",
                    "listing_advertiser_type": extracted.get("listing_advertiser_type") or "",
                    "contact_logo_alt": extracted.get("contact_logo_alt") or "",
                    "contact_badges_text": extracted.get("contact_badges_text") or "",
                    "seller_text": extracted.get("seller_text") or "",
                    "seller_avatar_alt": extracted.get("seller_avatar_alt") or "",
                    "contact_name": extracted.get("contact_name") or "",
                    "contact_phone": extracted.get("contact_phone") or "",
                    "contact_email": extracted.get("contact_email") or "",
                    "contact_available": bool(extracted.get("contact_available")),
                    "contact_identity_available": bool(extracted.get("contact_identity_available") or extracted.get("contact_name")),
                    "contact_button_available": bool(extracted.get("contact_button_available")),
                    "contact_phone_button_available": bool(extracted.get("contact_phone_button_available")),
                    "contact_email_button_available": bool(extracted.get("contact_email_button_available")),
                    "contact_form_button_available": bool(extracted.get("contact_form_button_available") or extracted.get("contact_form_available")),
                    "contact_whatsapp_button_available": bool(extracted.get("contact_whatsapp_button_available")),
                    "contact_data_available": bool(extracted.get("contact_data_available")),
                    "contact_phone_available": bool(extracted.get("contact_phone_available") or extracted.get("contact_phone")),
                    "contact_email_available": bool(extracted.get("contact_email_available") or extracted.get("contact_email")),
                    "contact_form_available": bool(extracted.get("contact_form_available")),
                    "contact_whatsapp_available": bool(extracted.get("contact_whatsapp_available")),
                    "contact_phone_data_available": bool(extracted.get("contact_phone_data_available") or extracted.get("contact_phone")),
                    "contact_email_data_available": bool(extracted.get("contact_email_data_available") or extracted.get("contact_email")),
                    "contact_whatsapp_data_available": bool(extracted.get("contact_whatsapp_data_available") or extracted.get("contact_whatsapp_url")),
                    "contact_whatsapp_url": str(extracted.get("contact_whatsapp_url") or ""),
                    "images": images,
                    "image_urls": images,
                    "enlaces_fotos": images,
                    "image_urls_count": len(images),
                    "main_image_url": str(extracted.get("main_image_url") or next(iter(images), "")),
                    "attributes": extracted.get("attributes") or {},
                    "raw_attributes": extracted.get("attributes") or {},
                    "dormitorios": extracted.get("dormitorios"),
                    "banos": extracted.get("banos"),
                    "estacionamientos": extracted.get("estacionamientos"),
                    "m2_construidos": extracted.get("m2_construidos"),
                    "m2_totales": extracted.get("m2_totales"),
                    "superficie_total": extracted.get("superficie_total") or extracted.get("m2_totales"),
                    "superficie_util": extracted.get("superficie_util"),
                    "surface_evidence": extracted.get("surface_evidence") or {},
                    "surface_validation_issues": extracted.get("surface_validation_issues") or [],
                    "direccion_exacta": extracted.get("direccion_exacta"),
                    "fecha_publicacion": extracted.get("fecha_publicacion") or "",
                    "fecha_publicacion_raw": extracted.get("fecha_publicacion_raw") or "",
                    "fecha_publicacion_source": extracted.get("fecha_publicacion_source") or "",
                    "fecha_publicacion_status": extracted.get("fecha_publicacion_status") or "NO_DISPONIBLE",
                    "fecha_publicacion_evidence": extracted.get("fecha_publicacion_evidence") or [],
                    "fecha_actualizacion": extracted.get("fecha_actualizacion") or "",
                    "fecha_actualizacion_raw": extracted.get("fecha_actualizacion_raw") or "",
                    "fecha_actualizacion_source": extracted.get("fecha_actualizacion_source") or "",
                    "fecha_actualizacion_status": extracted.get("fecha_actualizacion_status") or "NO_DISPONIBLE",
                    "fecha_actualizacion_evidence": extracted.get("fecha_actualizacion_evidence") or [],
                    "publisher_profile_context": extracted.get("publisher_profile_context") or {},
                    "publisher_field_provenance": extracted.get("publisher_field_provenance") or {},
                    "publisher_identity_candidates": extracted.get("publisher_identity_candidates") or [],
                    "details": extracted,
                    "classification": classification,
                    "classification_evidence": evidence,
                    **availability,
                    **availability_extra,
                    "extraction_issues": extraction_issues,
                    "html_validation_status": validation["status"],
                    "html_validation_reason": validation["reason"],
                    "html_path": str(downloaded.html_path),
                    "html_source_path": str(downloaded.html_path),
                    "fetch_source": downloaded.fetch_source,
                    "extraction_fetch_source": downloaded.fetch_source,
                    "historic_html_snapshot_used": downloaded.fetch_source == "cache",
                    "scrape_stage": "processed",
                    "pipeline_state": pipeline_state,
                    "pipeline_complete": schema_pipeline_complete,
                    "classification_debug": {
                        "evidence_strength": classification.get("evidence_strength"),
                        "contradictions": classification.get("contradictions") or [],
                        "requires_review": classification.get("requires_review"),
                        "deepseek_enabled": False, "deepseek_call_executed": False,
                    },
                    "processed_at": timestamp,
                    "updated_at": timestamp,
                    "fecha_extraccion": timestamp[:10],
                    "fecha_extraccion_at": timestamp,
                    "fecha_scraping": timestamp,
                    "gestion": {
                        "estado": "NUEVO", "estado_captacion": "NUEVO",
                        "ejecutivo_id": None, "ejecutivo_asignado": None,
                        "intent_count": 0, "notas": [], "actividades": [],
                    },
                    "deepseek_call_executed": False,
                    "mongo_write_executed": False,
                }
                # A successful parse supersedes any stale error carried by the input row.
                result.pop("detail_error", None)
                result.update(calculate_quality_score(result))
                records_out.append(result)
                emit_staging_checkpoint(result, "preliminary")
                if filter_validation["status"] == "PASA":
                    summary["filter_matches"] += 1
                elif filter_validation["status"] == "FUERA_DE_FILTRO":
                    summary["excluded_out_of_filter"] += 1
                else:
                    summary["pending_filter_validation"] += 1
            except RuntimeError as exc:
                if str(exc).startswith("yapo_staging_checkpoint_failed:"):
                    detail_prefetcher.cancel()
                    parse_executor.shutdown(wait=True, cancel_futures=True)
                    active_request_controller.close_http_sessions()
                    raise
                if active_request_controller.stopped or "YAPO_BLOCKED" in str(exc).upper() or "YAPO_PROXY_STOPPED" in str(exc).upper():
                    summary["portal_blocked_count"] += 1
                    availability_stop_due_to_block = True
                    summary["portal_block_reason"] = (
                        summary["portal_block_reason"]
                        or active_request_controller.stop_reason
                        or _portal_block_reason(exc)
                    )
                    detail_prefetcher.cancel()
                summary["errors_or_blocks"].append(f"detail_error:{row['listing_id']}:{type(exc).__name__}")
                records_out.append({
                    **row, "filter_status": "PENDIENTE_VALIDACION",
                    "filter_validation": {"status": "PENDIENTE_VALIDACION", "reasons": ["detail_extraction_error"]},
                    "classification": {}, "classification_evidence": [],
                    "extraction_issues": [f"detail_error:{type(exc).__name__}"],
                    "scrape_stage": "needs_rescrape", "needs_rescrape": True,
                    "pipeline_state": "NEEDS_RESCRAPE", "pipeline_complete": False,
                    "detail_error": f"{type(exc).__name__}: {exc}",
                })
                emit_staging_checkpoint(records_out[-1], "preliminary")
            except Exception as exc:
                if active_request_controller.stopped or "YAPO_BLOCKED" in str(exc).upper() or "YAPO_PROXY_STOPPED" in str(exc).upper():
                    summary["portal_blocked_count"] += 1
                    availability_stop_due_to_block = True
                    summary["portal_block_reason"] = (
                        summary["portal_block_reason"]
                        or active_request_controller.stop_reason
                        or _portal_block_reason(exc)
                    )
                    detail_prefetcher.cancel()
                summary["errors_or_blocks"].append(f"detail_error:{row['listing_id']}:{type(exc).__name__}")
                records_out.append({
                    **row, "filter_status": "PENDIENTE_VALIDACION",
                    "filter_validation": {"status": "PENDIENTE_VALIDACION", "reasons": ["detail_extraction_error"]},
                    "classification": {}, "classification_evidence": [],
                    "extraction_issues": [f"detail_error:{type(exc).__name__}"],
                    "scrape_stage": "needs_rescrape", "needs_rescrape": True,
                    "pipeline_state": "NEEDS_RESCRAPE", "pipeline_complete": False,
                    "detail_error": f"{type(exc).__name__}: {exc}",
                })
                emit_staging_checkpoint(records_out[-1], "preliminary")
        detail_prefetcher.close()
        parse_executor.shutdown(wait=True, cancel_futures=availability_stop_due_to_block)
        active_request_controller.close_http_sessions()

    commercial_states = {"DUEÑO_SEGURO", "DUEÑO_PROBABLE", "INCIERTO"}
    owner_states = {"DUEÑO_SEGURO", "DUEÑO_PROBABLE"}
    summary["publisher_history_metrics"] = {"status": "not_requested", "profiles": 0, "matched_profiles": 0}
    if progress_callback:
        progress_callback({"stage": "profiles", "proxy_requests": summary["proxy_requests"]})
    profile_ids = sorted({str(row.get("seller_profile_id") or "") for row in records_out
                          if str(row.get("seller_profile_id") or "").isdigit()
                          and row.get("html_validation_status") == "OK"})
    if search.live and config.mongo_uri and profile_ids:
        try:
            history = MongoStore(config).publisher_history_batch(profile_ids)
            summary["publisher_history_metrics"] = {
                "status": "read_only", "profiles": len(profile_ids),
                "matched_profiles": sum(bool(value) for value in history.values()),
            }
            for item in records_out:
                rows = history.get(str(item.get("seller_profile_id") or ""), [])
                item["publisher_history"] = rows
                if isinstance(item.get("details"), dict):
                    item["details"]["publisher_history"] = rows
        except Exception as exc:
            summary["publisher_history_metrics"] = {"status": "unverified", "profiles": len(profile_ids), "error_type": type(exc).__name__}
    if operational_priority:
        # The offline and live paths must use the same confirmed identity registry.
        # Run this before spending proxy requests or deciding that IA is needed.
        from scrapers.scraper_yapo.reprocess_operational_batch_offline import read_only_registry_matches
        active_rows = [item for item in records_out
                       if item.get("html_validation_status") == "OK"
                       and item.get("availability_status") == "ACTIVO"]
        registry_inputs = [
            {**(item.get("details") or {}),
             **{k: v for k, v in item.items() if k != "details" and v not in (None, "", [], {})}}
            for item in active_rows
        ]
        matches, registry_metrics = read_only_registry_matches(registry_inputs, config)
        summary["broker_registry_metrics"] = registry_metrics
        for item, match in zip(active_rows, matches):
            item["broker_registry_match"] = match
            if isinstance(item.get("details"), dict):
                item["details"]["broker_registry_match"] = match
    if availability_stop_due_to_block or summary.get("stopped_by_user"):
        summary["publisher_profile_metrics"] = {
            "mode": "skipped_after_portal_block" if availability_stop_due_to_block else "skipped_after_user_stop",
            "profile_requests_attempted": 0,
            "profile_requests_failed": 0,
        }
        summary["stopped_on_portal_block"] = True
    else:
        summary["publisher_profile_metrics"] = enrich_batch_publisher_profiles(
            records_out,
            config,
            batch_id=batch_id,
            **({"skip_known_identity": True} if operational_priority else {}),
        )
    profile_metrics = summary.get("publisher_profile_metrics") or {}
    if profile_metrics.get("stopped_on_profile_block"):
        summary["portal_blocked_count"] += 1
        summary["stopped_on_portal_block"] = True
    if progress_callback:
        progress_callback({"stage": "classification", "classification_total": len(records_out), "classification_done": 0})
    _reclassify_batch_by_exact_profile(records_out, operational_priority=operational_priority, adjudicator=adjudicator)
    for item in records_out:
        emit_staging_checkpoint(item, "final")
    class_counts: dict[str, int] = {}
    availability_counts: dict[str, int] = {}
    class_counts_by_filter: dict[str, dict[str, int]] = {}
    filter_counts: Counter[str] = Counter()
    class_counts_by_page_depth: dict[str, dict[str, int]] = {}
    summary["commercial_candidates"] = []
    summary["canje_potential_candidates"] = []
    summary["owner_probable_candidates"] = []
    summary["manual_review_candidates"] = []
    summary["assignment_ready_candidates"] = []
    for item in records_out:
        classification = item.get("classification") or {}
        state = str(classification.get("state") or "unavailable")
        class_counts[state] = class_counts.get(state, 0) + 1
        classification_filter = str(classification.get("classification_filter") or "FILTER_NO_APLICABLE")
        filter_counts[classification_filter] += 1
        class_counts_by_filter.setdefault(classification_filter, {})
        class_counts_by_filter[classification_filter][state] = class_counts_by_filter[classification_filter].get(state, 0) + 1
        depth_bucket = _page_depth_bucket(item)
        class_counts_by_page_depth.setdefault(depth_bucket, {})
        class_counts_by_page_depth[depth_bucket][state] = class_counts_by_page_depth[depth_bucket].get(state, 0) + 1
        availability_state = str(item.get("availability_status") or "NO_VERIFICADO")
        availability_counts[availability_state] = availability_counts.get(availability_state, 0) + 1
        if item.get("filter_status") != "PASA":
            continue
        if state in {"CORREDOR_SEGURO", "CORREDOR_PROBABLE"} and availability_state == "ACTIVO":
            summary["canje_potential_candidates"].append(item["listing_id"])
        if state in commercial_states:
            # Historical key: this is a REVIEW pool, not an assignment queue.
            summary["commercial_candidates"].append(item["listing_id"])
        if state in owner_states:
            summary["owner_probable_candidates"].append(item["listing_id"])
        if state == "INCIERTO" or classification.get("requires_review"):
            summary["manual_review_candidates"].append(item["listing_id"])
        if (
            state in owner_states and availability_state == "ACTIVO"
            and classification.get("assignment_ready") is True
            and not classification.get("exclude_from_assignment")
            and item.get("assignment_ready") is True
            and not item.get("exclude_from_assignment")
        ):
            summary["assignment_ready_candidates"].append(item["listing_id"])
    summary["preliminary_classification_counts"] = class_counts
    summary["classification_counts_by_filter"] = class_counts_by_filter
    summary["classification_filter_counts"] = dict(filter_counts)
    summary["classification_counts_by_page_depth"] = class_counts_by_page_depth
    summary["availability_status_counts"] = availability_counts
    summary["commercial_candidate_count"] = len(summary["commercial_candidates"])
    summary["canje_potential_count"] = len(summary["canje_potential_candidates"])
    summary["canje_candidate_semantics"] = "broker_records_retained_for_review_not_contact_or_assignment"
    summary["commercial_candidate_semantics"] = "owner_or_uncertain_for_review_not_assignment"
    summary["owner_probable_count"] = len(summary["owner_probable_candidates"])
    summary["manual_review_count"] = len(summary["manual_review_candidates"])
    summary["assignment_ready_count"] = len(summary["assignment_ready_candidates"])
    summary["broker_excluded_count"] = sum(
        str((item.get("classification") or {}).get("state") or "").startswith("CORREDOR")
        for item in records_out
    )
    summary["detail_processing_complete"] = len(records_out) == len(new_records) and not any(
        "detail_error:" in error or "listing_blocked:" in error for error in summary["errors_or_blocks"]
    )
    summary["controlled_sample_processed"] = len(records_out)
    summary["controlled_sample_complete"] = bool(
        (include_existing or prioritize_new_with_control) and search.max_listings is not None
        and len(records_out) == search.max_listings
        and summary["search_filters_verified"] and summary["mongo_dedup_verified"]
        and summary["detail_processing_complete"]
    )
    summary["controlled_sample_candidate_pool_exhausted"] = bool(
        prioritize_new_with_control
        and len(new_records) < int(search.max_listings or 0)
    )
    summary["search_presence_count"] = len(unique)
    summary["resolved_url_change_count"] = sum(bool(item.get("url_changed_after_fetch")) for item in records_out)
    summary["availability_url_change_count"] = max(
        summary["availability_url_change_count"],
        sum(bool(item.get("availability_url_changed")) for item in records_out),
    )
    summary["publication_date_counts"] = dict(Counter(str(item.get("fecha_publicacion_status") or "NO_DISPONIBLE") for item in records_out))
    summary["publication_date_exact_count"] = summary["publication_date_counts"].get("EXACTA", 0)
    summary["publication_date_coverage_percent"] = round(
        100 * summary["publication_date_exact_count"] / len(records_out), 2
    ) if records_out else None
    summary["update_date_counts"] = dict(Counter(str(item.get("fecha_actualizacion_status") or "NO_DISPONIBLE") for item in records_out))
    summary["data_quality_coverage"] = _audit_coverage(records_out)
    summary["classification_audit_metrics"] = _classification_audit_metrics(records_out)
    summary.update(_quality_gate_summary(records_out, summary["errors_or_blocks"]))
    summary["ad_removed_no_rescrape_count"] = sum(
        item.get("scrape_stage") == "ad_removed" and not item.get("needs_rescrape")
        for item in records_out
    )
    summary["needs_rescrape_count"] = sum(
        item.get("scrape_stage") == "needs_rescrape" or item.get("needs_rescrape") is True
        for item in records_out
    )
    active_request_controller.close_http_sessions()
    summary["proxy_request_telemetry"] = active_request_controller.snapshot()
    request_metrics = summary["proxy_request_telemetry"]["metrics"]
    summary["proxy_requests"] = request_metrics["responses_received"]
    summary["request_attempts"] = request_metrics["request_attempts"]
    summary["requests_rejected_after_stop"] = request_metrics["requests_rejected_after_stop"]
    summary["requests_with_http_response"] = request_metrics["responses_received"]
    summary["proxy_transport_failures"] = request_metrics["transport_failures"]
    summary["proxy_blocked_responses"] = request_metrics["blocked_responses"]
    summary["resources_blocked_locally"] = request_metrics["locally_blocked_resources"]
    summary["playwright_internal_events"] = request_metrics["playwright_internal_events"]
    summary["response_bytes_reported"] = request_metrics["response_bytes_reported"]
    summary["request_bytes_reported"] = request_metrics["request_bytes_reported"]
    summary["peak_proxy_requests_in_flight"] = request_metrics["peak_in_flight"]
    summary["duplicate_listing_id_after_resolution_count"] = len(records_out) - len({
        str(item.get("listing_id") or "") for item in records_out if item.get("listing_id")
    })
    summary["duplicate_canonical_url_after_resolution_count"] = _duplicate_resolved_url_count(records_out)
    summary["commercial_result_available"] = bool(
        summary["pagination_complete"] and summary["listing_selection_complete"]
        and summary["search_filters_verified"]
        and summary["mongo_dedup_verified"] and summary["detail_processing_complete"]
    )
    summary["elapsed_seconds"] = round(time.perf_counter() - started_monotonic, 3)
    summary["elapsed_minutes"] = round(summary["elapsed_seconds"] / 60, 3)
    notify_progress({
        "phase": "classification",
        "pages_visited": summary.get("pages_visited", 0),
        "properties_discovered": len(unique),
        "processed": len(records_out),
        "total": len(new_records),
        "classification_counts": class_counts,
        "errors": len(summary.get("errors_or_blocks") or []),
        "stopped_by_user": bool(summary.get("stopped_by_user")),
    })
    summary["files"] = _save_search_outputs(summary, records_out, output_dir)
    return summary


def run_pilot(start_url: str | SearchConfig, config: AppConfig | None = None,
              *, batch_id: str | None = None) -> dict[str, Any]:
    """Compatibility adapter; all work runs through the general search engine."""
    config = config or AppConfig()
    if isinstance(start_url, SearchConfig):
        search = start_url
    else:
        search = search_config_from_url(
            start_url,
            output_dir=str(config.reports_dir / "general_search"),
            batch_id=batch_id or "",
            live=True,
        )
    return run_search(search, config)
