"""Loopback-only FastAPI interface for the local PROCASA property search engine."""
from __future__ import annotations

import csv
from contextlib import asynccontextmanager, contextmanager
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from statistics import median
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from chatbot.local_property_search import (ATTRIBUTES, SOURCE_GROUP_LABELS, SOURCE_PRIORITY_ORDER, fold,
    _automatic_image_feature_support, _feature_evidence, _image_caption_view_evidence,
    normalized_price_clp, number, parse_spatial_query_features,
    _listing_view_evidence, _view_feature_evidence, price_in_profile_range,
    property_source_group, public_text, validate_profile)
from chatbot.local_property_verifier import LocalAnnouncementVerifier
from chatbot.local_property_multimodal import (LocalPropertyMediaStore, MediaLimits,
    SQLiteVisualRetriever)
from owner_portal.property_media import fetch_verified_property_gallery_local
from chatbot.demand_sourcing_local import (DemandStore, YapoScraperAdapter, YapoSearchContract,
    evaluate_requirements, fold as _demand_fold)
from scripts.local_property_search_app import DesktopEngine, classify_result, result_rows, safe_url

UI_DIR = Path(__file__).with_name("local_search_web_ui")
MAX_BUDGET_CLP = 100_000_000_000
KNOWN_FEATURES = {
    "piscina", "patio", "terraza", "balcon", "bodega", "estacionamiento",
    "gimnasio", "amoblado", "aire acondicionado", "condominio", "mascotas",
    "jardin", "parrilla", "ascensor", "seguridad", "lavanderia",
}
PRIVATE_QUERY_PATTERN = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b|(?<!\d)(?:\+?56[\s().-]*)?(?:9[\s().-]*\d{4}[\s().-]?\d{4}|2[\s().-]*\d{4}[\s().-]?\d{4})(?!\d)")


class SearchRequest(BaseModel):
    query: str = Field(default="", max_length=1200)
    filters: dict[str, Any] = Field(default_factory=dict)
    limit: int = Field(default=10, ge=1, le=50)


class VerificationRefreshRequest(BaseModel):
    limit: int = Field(default=50, ge=1, le=200)


class ExportRequest(BaseModel):
    search_id: str = Field(min_length=1, max_length=80)
    listing_keys: list[str] = Field(min_length=1, max_length=200)


class DemandConfirmRequest(BaseModel):
    filters: dict[str, Any] = Field(default_factory=dict)
    limit: int = Field(default=10, ge=1, le=50)


class DemandStateRequest(BaseModel):
    state: str = Field(min_length=1, max_length=20)


class MediaReviewRequest(BaseModel):
    decision: Literal["confirm", "reject", "indeterminate"]


class MediaJobControlRequest(BaseModel):
    action: Literal["pause", "resume", "cancel"]


def _clean_query(value: str) -> str:
    value = PRIVATE_QUERY_PATTERN.sub(" ", value)
    return public_text(value)[:1200]


def _verified_geo(row: dict[str, Any]) -> dict[str, Any] | None:
    geo = row.get("geo")
    if not isinstance(geo, dict) or geo.get("verified") is not True:
        return None
    lat, lon = geo.get("latitude"), geo.get("longitude")
    if (any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
            for v in (lat, lon)) or not -90 <= lat <= 90 or not -180 <= lon <= 180):
        return None
    return {"latitude": float(lat), "longitude": float(lon), "verified": True}


def _photo_urls(row: dict[str, Any]) -> list[str]:
    values: list[Any] = []
    for key in ("photos", "image_urls", "photo_urls", "images"):
        value = row.get(key)
        if isinstance(value, (list, tuple)):
            values.extend(value)
        elif value:
            values.append(value)
    for key in ("photo_url", "image_url"):
        if row.get(key):
            values.append(row[key])
    urls: list[str] = []
    for value in values:
        if isinstance(value, dict):
            value = value.get("url") or value.get("src")
        value = safe_url(value)
        if value and value.startswith("https://") and value not in urls:
            urls.append(value)
        if len(urls) == 6:
            break
    return urls


def _resolved_review_reasons(candidate: dict, verification: dict, price_verified: bool) -> list[str]:
    """Clear only evidence gaps that the live portal check actually resolves."""
    reasons = list(candidate.get("review_reasons") or [])
    clear = set()
    if verification.get("identity_verified") and verification.get("status") in {"CURRENT", "LINK_MODIFIED"}:
        clear.update({"EXTERNAL_HUMAN_VERIFICATION", "PUBLICATION_STATUS_UNKNOWN", "AVAILABILITY_UNKNOWN"})
    if price_verified:
        clear.update({"PRICE_UNKNOWN", "PRICE_UNVERIFIED", "PRICE_STALE"})
    return [reason for reason in reasons if reason not in clear]


def _commercially_verified(candidate: dict, verification: dict, price_verified: bool, budget_ok: bool) -> bool:
    if str(candidate.get("source_type") or "").casefold() == "procasa":
        # Internal recommendations rely on the independent Prop360 availability
        # and price evidence. The public page check is informational for PROCASA.
        return bool(candidate.get("internal_available") is True
                    and candidate.get("internal_availability_state") == "AVAILABLE_PER_PROP360"
                    and candidate.get("source_update_fresh") is True
                    and price_verified and budget_ok is True
                    and not _resolved_review_reasons(candidate, verification, price_verified))
    return bool(verification.get("identity_verified") and price_verified and budget_ok
                and not _resolved_review_reasons(candidate, verification, price_verified))


def catalog_facets(rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
    facet_variants: dict[str, dict[str, int]] = {"communes": {}, "property_types": {}, "sources": {}}
    source_group_counts = {key: 0 for key in SOURCE_PRIORITY_ORDER}
    prices: list[int] = []
    for row in rows.values():
        source_group_counts[property_source_group(row)] += 1
        for key, target_name in (("commune", "communes"), ("property_type", "property_types")):
            value = public_text(row.get(key))
            if value:
                variants = facet_variants[target_name]
                variants[value] = variants.get(value, 0) + 1
        source = public_text(row.get("source_portal") or row.get("source_type")) or "Fuente sin nombre"
        source_variants = facet_variants["sources"]
        source_variants[source] = source_variants.get(source, 0) + 1
        price = normalized_price_clp(row)
        if price:
            prices.append(price)
    # Keep the permitted external source selectable before its first demand run.
    facet_variants["sources"].setdefault("yapo", 0)
    def folded_facets(variants):
        grouped: dict[str, dict[str, int]] = {}
        for name, count in variants.items():
            key = fold(name)
            grouped.setdefault(key, {})[name] = count
        output = []
        for choices in grouped.values():
            label, _ = max(choices.items(), key=lambda item: (item[1], item[0] == item[0].title(), item[0]))
            output.append((label, sum(choices.values())))
        output.sort(key=lambda pair: (-pair[1], fold(pair[0])))
        return [{"name": name, "count": count} for name, count in output]
    return {
        "communes": folded_facets(facet_variants["communes"]),
        "property_types": folded_facets(facet_variants["property_types"]),
        "sources": folded_facets(facet_variants["sources"]),
        "source_groups": [{"key": key, "name": SOURCE_GROUP_LABELS[key], "count": source_group_counts[key]}
                          for key in SOURCE_PRIORITY_ORDER],
        "price_min_clp": min(prices) if prices else None,
        "price_max_clp": max(prices) if prices else None,
        "uf_to_clp_reference": None,
        "rows": len(rows),
        "photo_rows": sum(bool(_photo_urls(row)) for row in rows.values()),
        "verified_geo_rows": sum(_verified_geo(row) is not None for row in rows.values()),
    }


def _parse_number(text: str) -> float | None:
    raw = text.strip().lower().replace("$", "").replace(" ", "")
    multiplier = 1
    if raw.endswith("millones"):
        multiplier, raw = 1_000_000, raw[:-8]
    elif raw.endswith("millón"):
        multiplier, raw = 1_000_000, raw[:-6]
    elif raw.endswith("millon"):
        multiplier, raw = 1_000_000, raw[:-6]
    elif raw.endswith("mil"):
        multiplier, raw = 1_000, raw[:-3]
    elif raw.endswith("m"):
        multiplier, raw = 1_000_000, raw[:-1]
    # Chilean thousands separator; decimal comma/dot is accepted only when not
    # grouped in threes. Currency amounts in the catalog are integer CLP.
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", raw):
        raw = raw.replace(".", "")
    elif re.fullmatch(r"\d{1,3}(?:,\d{3})+", raw):
        raw = raw.replace(",", "")
    else:
        raw = raw.replace(",", ".")
    try:
        value = float(raw) * multiplier
        return value if math.isfinite(value) and value > 0 else None
    except ValueError:
        return None


def parse_natural_query(query: str, facets: dict[str, Any]) -> dict[str, Any]:
    text = fold(query)
    spatial_features = parse_spatial_query_features(query)
    if re.search(r"\b(arriendo|arrendar|arrienda|alquiler|alquilar)\b", text):
        operation = "arriendo"
    elif re.search(r"\b(venta|vender|comprar|compra)\b", text):
        operation = "venta"
    else:
        operation = None
    result: dict[str, Any] = {"operation": operation}
    if re.search(r"\b(region metropolitana|metropolitana|rm|region metropolitana de santiago)\b", text):
        result["region"] = "Región Metropolitana"
    communes = [item["name"] for item in facets.get("communes", [])]
    named_school_spans = []
    for feature in spatial_features.get("required_features", []) + spatial_features.get("preferred_features", []):
        if feature.startswith("cercanía a colegio:"):
            entity = fold(feature.split(":", 1)[1].strip())
            pattern = r"(?<!\w)(?:colegio|escuela|liceo)\s+" + r"\s+".join(re.escape(x) for x in entity.split()) + r"(?!\w)"
            named_school_spans.extend(match.span() for match in re.finditer(pattern, text))
    matched = []
    for name in communes:
        occurrences = list(re.finditer(r"(?<!\w)" + re.escape(fold(name)) + r"(?!\w)", text))
        if occurrences and not all(any(start <= hit.start() and hit.end() <= end for start, end in named_school_spans)
                                   for hit in occurrences):
            matched.append(name)
    if matched:
        result["comunas"] = sorted(matched, key=len, reverse=True)
    types = [item["name"] for item in facets.get("property_types", [])]
    synonyms = (("departamento", ("departamento", "depto", "departamentos")),
                ("casa", ("casa", "casas")), ("oficina", ("oficina", "oficinas")),
                ("terreno", ("terreno", "sitio")), ("parcela", ("parcela", "parcela")),
                ("local", ("local comercial", "local")), ("bodega", ("bodega",)))
    for label, variants in synonyms:
        if any(re.search(r"(?<!\w)" + re.escape(fold(v)) + r"(?!\w)", text) for v in variants):
            found = [name for name in types if fold(name) == label]
            if not found:
                candidates = [name for name in types if label in fold(name)]
                if candidates:
                    found = [min(candidates, key=lambda name: (fold(name).count("/"), len(fold(name)), fold(name)))]
            if found:
                result["property_types"] = found
                break
    minima: dict[str, float] = {}
    spanish_counts = {"uno": 1, "una": 1, "un": 1, "dos": 2, "tres": 3, "cuatro": 4,
                      "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10}
    attribute_patterns = {
        "bedrooms": r"(\d+|uno|una|un|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez)\s*(?:dormitorios?|dorms?|habitaciones?)",
        "bathrooms": r"(\d+|uno|una|un|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez)\s*(?:banos?|banos? completos?)",
        "parking": r"(\d+|uno|una|un|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez)\s*(?:estacionamientos?|parking)",
        "storage": r"(\d+|uno|una|un|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez)\s*(?:bodegas?)",
    }
    for key, pattern in attribute_patterns.items():
        found = re.search(pattern, text)
        if found:
            raw_count = found.group(1)
            minima[key] = int(raw_count) if raw_count.isdigit() else spanish_counts[raw_count]
    parking_is_excluded = re.search(
        r"\b(?:sin|no|evitar|excluir)\s+(?:tener\s+|con\s+)?(?:\w+\s+){0,2}(?:estacionamiento|parking)\b",
        text,
    )
    if "parking" not in minima and not parking_is_excluded and re.search(r"\b(?:con\s+)?(?:estacionamiento|parking)\b", text):
        minima["parking"] = 1
    if minima:
        result["minimum_attributes"] = minima
    required, excluded, preferred = [], [], []
    soft_language = re.search(r"\b(ideal(?:mente)?|ojala|ojal[aá]|preferible|deseable|si tiene|de preferencia)\b", text)
    for feature in sorted(KNOWN_FEATURES):
        term = r"(?<!\w)" + re.escape(feature) + r"(?!\w)"
        if not re.search(term, text):
            continue
        if feature == "estacionamiento" and minima.get("parking"):
            # A numeric parking requirement is already checked against the
            # structured parking count; do not also require a boolean feature.
            continue
        if feature == "bodega" and minima.get("storage"):
            continue
        if re.search(r"\b(?:sin|no|evitar|excluir)\s+(?:tener\s+|con\s+)?(?:\w+\s+){0,2}" + term, text):
            excluded.append(feature)
        elif soft_language and soft_language.start() <= text.find(feature):
            preferred.append(feature)
        else:
            required.append(feature)
    for key, values in spatial_features.items():
        for value in values:
            target = required if key == "required_features" else excluded if key == "excluded_features" else preferred
            if value not in target:
                target.append(value)
    if required:
        result["required_features"] = required
    if excluded:
        result["excluded_features"] = excluded
    if preferred:
        result["preferred_features"] = preferred
    price_match = re.search(
        r"(?:hasta|maximo|maxima|presupuesto(?: de)?|tope(?: de)?|menos de|no mas de)\s*(\$?\s*[\d.,]+\s*(?:millones?|millon|mil|m)?\s*(?:uf)?)",
        text)
    if price_match:
        raw = price_match.group(1).strip().rstrip(".,").strip()
        explicit_currency = raw.startswith("$")
        raw_number = raw.lstrip("$").strip()
        is_uf = raw.endswith("uf")
        scaled = bool(re.search(r"(?:millon(?:es)?|mil|m)$", raw_number))
        raw_number = re.sub(r"\s*uf$", "", raw_number)
        amount = _parse_number(raw_number)
        if amount and is_uf:
            result["budget_note"] = {"source_unit": "UF", "conversion_rate": None, "conversion_date": None}
            result["max_price_uf"] = int(round(amount))
        elif amount and (amount >= 10_000 or explicit_currency or scaled):
            result["max_price_clp"] = int(round(amount))
    min_match = re.search(r"(?:desde|minimo|minima|sobre)\s*(\$?\s*[\d.,]+\s*(?:millones?|millon|mil|m)?\s*(?:uf)?)", text)
    if min_match:
        raw = min_match.group(1).strip().rstrip(".,").strip()
        explicit_currency = raw.startswith("$")
        raw_number = raw.lstrip("$").strip()
        is_uf = raw.endswith("uf")
        scaled = bool(re.search(r"(?:millon(?:es)?|mil|m)$", raw_number))
        raw_number = re.sub(r"\s*uf$", "", raw_number)
        amount = _parse_number(raw_number)
        if amount and is_uf:
            result["minimum_budget_note"] = {"source_unit": "UF", "conversion_rate": None, "conversion_date": None}
            result["min_price_uf"] = int(round(amount))
        elif amount and (amount >= 10_000 or explicit_currency or scaled):
            result["min_price_clp"] = int(round(amount))
    return result


def build_profile(query: str, filters: dict[str, Any], facets: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    parsed = parse_natural_query(query, facets)
    if not isinstance(filters, dict):
        raise ValueError("Los filtros deben ser un objeto.")
    allowed = {"operation", "communes", "property_types", "source_portals", "source_portals_filter_enabled",
               "source_groups", "source_order", "region",
               "min_price_clp", "max_price_clp", "min_price_uf", "max_price_uf",
               "minimum_attributes", "maximum_attributes", "required_features", "excluded_features", "preferred_features"}
    unknown = set(filters) - allowed
    if unknown:
        raise ValueError("Hay filtros no reconocidos.")
    known_communes = {fold(x["name"]): x["name"] for x in facets["communes"]}
    known_types = {fold(x["name"]): x["name"] for x in facets["property_types"]}
    def selected_values(key: str, fallback_key: str, known: dict[str, str]) -> list[str]:
        explicit = filters.get(key)
        if explicit:
            if not isinstance(explicit, list) or len(explicit) > 100:
                raise ValueError("Selección inválida: " + key)
            values = []
            for value in explicit:
                canonical = known.get(fold(value)) if isinstance(value, str) else None
                if not canonical:
                    raise ValueError("Valor no disponible en el catálogo: " + key)
                if canonical not in values:
                    values.append(canonical)
            return values
        inferred = parsed.get(fallback_key)
        return list(inferred) if inferred else list(known.values())
    communes = selected_values("communes", "comunas", known_communes)
    property_types = selected_values("property_types", "property_types", known_types)
    sources_all = {fold(x["name"]): x["name"] for x in facets["sources"]}
    selected_sources = filters.get("source_portals")
    if selected_sources is None:
        selected_sources = []
    if not isinstance(selected_sources, list) or len(selected_sources) > 100:
        raise ValueError("Selección de fuentes inválida.")
    source_portals = []
    for source in selected_sources:
        canonical = sources_all.get(fold(source)) if isinstance(source, str) else None
        if not canonical:
            raise ValueError("Fuente no disponible en el catálogo.")
        if canonical not in source_portals:
            source_portals.append(canonical)
    selected_groups = filters.get("source_groups", list(SOURCE_PRIORITY_ORDER))
    source_order = filters.get("source_order", list(SOURCE_PRIORITY_ORDER))
    if (not isinstance(selected_groups, list) or len(selected_groups) > len(SOURCE_PRIORITY_ORDER)
            or len(selected_groups) != len(set(selected_groups))
            or any(group not in SOURCE_PRIORITY_ORDER for group in selected_groups)):
        raise ValueError("Selección de prioridades de fuente inválida.")
    if (not isinstance(source_order, list) or len(source_order) != len(SOURCE_PRIORITY_ORDER)
            or set(source_order) != set(SOURCE_PRIORITY_ORDER)):
        raise ValueError("El orden de fuentes debe incluir las cinco categorías.")
    operation = filters.get("operation") or parsed.get("operation")
    if not operation:
        raise ValueError("Confirma si la solicitud es para venta o arriendo antes de buscar.")
    operation = fold(operation)
    if operation not in {"venta", "arriendo"}:
        raise ValueError("Operación inválida.")
    minimum_attributes = dict(parsed.get("minimum_attributes", {}))
    maximum_attributes: dict[str, float] = {}
    for field, target in (("minimum_attributes", minimum_attributes), ("maximum_attributes", maximum_attributes)):
        explicit = filters.get(field) or {}
        if not isinstance(explicit, dict) or set(explicit) - set(ATTRIBUTES):
            raise ValueError("Atributos inmobiliarios inválidos.")
        for key, value in explicit.items():
            if value in (None, ""):
                continue
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                raise ValueError("Valor inválido para " + key)
            if not math.isfinite(numeric) or numeric < 0 or numeric > 100_000:
                raise ValueError("Valor fuera de rango para " + key)
            target[key] = int(numeric) if numeric.is_integer() else numeric
    def price_filter(key: str, parsed_key: str) -> int | None:
        value = filters.get(key)
        if value in (None, ""):
            value = parsed.get(parsed_key)
        if value in (None, ""):
            return None
        try:
            numeric = int(value)
        except (TypeError, ValueError):
            raise ValueError("Monto CLP inválido.")
        if numeric <= 0 or numeric > MAX_BUDGET_CLP:
            raise ValueError("Monto CLP fuera de rango.")
        return numeric
    explicit_uf_budget = any(filters.get(key) not in (None, "") for key in ("max_price_uf", "min_price_uf"))
    max_price = MAX_BUDGET_CLP if explicit_uf_budget else (price_filter("max_price_clp", "max_price_clp") or MAX_BUDGET_CLP)
    min_price = None if explicit_uf_budget else price_filter("min_price_clp", "min_price_clp")
    if min_price is not None and min_price > max_price:
        raise ValueError("El mínimo de precio supera el máximo.")
    features = {}
    for key in ("required_features", "excluded_features", "preferred_features"):
        values = filters.get(key)
        if values is None:
            values = parsed.get(key, [])
        if isinstance(values, str):
            values = [part.strip() for part in values.split(",") if part.strip()]
        if not isinstance(values, list) or len(values) > 20 or not all(isinstance(v, str) and v.strip() for v in values):
            raise ValueError("Lista de características inválida.")
        features[key] = [public_text(v)[:80] for v in values]
    profile = {
        "profile_id": "local-web",
        "query": _clean_query(query),
        "operation": operation,
        "region": public_text(filters.get("region") or parsed.get("region"))[:100],
        "comunas": communes,
        "property_types": property_types,
        "source_portals": source_portals,
        "source_portals_filter_enabled": bool(filters.get("source_portals_filter_enabled", "source_portals" in filters)),
        "source_groups": selected_groups,
        "source_order": source_order,
        "max_price_clp": max_price,
        "minimum_attributes": minimum_attributes,
        "maximum_attributes": maximum_attributes,
        **features,
    }
    profile["match_scope"] = {
        "operation": True,
        "region": bool(filters.get("region") or parsed.get("region")),
        "commune": bool(parsed.get("comunas") or
                        ("communes" in filters and len(communes) < len(known_communes))),
        "property_type": bool(parsed.get("property_types") or
                             ("property_types" in filters and len(property_types) < len(known_types))),
        "source_portal": bool(profile["source_portals_filter_enabled"] and source_portals
                              and len(source_portals) < len(sources_all)),
        "source_group": len(selected_groups) < len(SOURCE_PRIORITY_ORDER),
    }
    if min_price is not None:
        profile["min_price_clp"] = min_price
    explicit_clp_budget = any(filters.get(key) not in (None, "") for key in ("max_price_clp", "min_price_clp"))
    for key in ("max_price_uf", "min_price_uf"):
        value = filters.get(key)
        if value in (None, "") and not explicit_clp_budget:
            value = parsed.get(key)
        if value not in (None, ""):
            try: value = int(value)
            except (TypeError, ValueError): raise ValueError("Monto UF inválido.")
            if value <= 0 or value > 100_000_000:
                raise ValueError("Monto UF fuera de rango.")
            profile[key] = value
    validate_profile(profile)
    return profile, parsed


def explain_cards(result: dict[str, Any], rows: dict[str, dict[str, Any]], profile: dict[str, Any]) -> dict[str, Any]:
    cards = result["results"] if "results" in result else result_rows(result, rows)
    for card in cards:
        original = rows[card["listing_key"]]
        card["photos"] = _photo_urls(original)
        card["property_code"] = original.get("property_code")
        card["photo_gallery_status"] = original.get("photo_gallery_status", "NOT_FETCHED")
        card["photo_gallery_completeness"] = original.get("photo_gallery_completeness", "UNKNOWN")
        card["photo_gallery_checked_at"] = original.get("photo_gallery_checked_at")
        card["image_captions"] = list(original.get("image_captions") or [])[:12]
        card["image_evidence"] = list(original.get("image_evidence") or [])[:50]
        property_images = list(original.get("property_images") or [])
        visual_image_ids = set(card.get("visual_images") or [])
        card["photo_count_total"] = len({str(value) for value in
                                          [*(original.get("photos") or []),
                                           *(image.get("url") for image in property_images)] if value})
        card["photo_relevance"] = [image for image in property_images
                                   if image.get("image_id") in visual_image_ids][:6]
        card["geo"] = _verified_geo(original)
        metrics = request_match_metrics(profile, original)
        card.update(metrics)
        matched = ["Operación: " + str(card.get("operation") or "")]
        if card.get("commune"):
            matched.append("Comuna: " + card["commune"])
        if card.get("property_type"):
            matched.append("Tipo: " + card["property_type"])
        price = normalized_price_clp(original)
        if price is not None:
            if (original.get("price_valid") is True
                    and (original.get("last_price_verified_at")
                         or str(original.get("source_type") or "").casefold() == "procasa"
                         and original.get("source_update_fresh") is True)):
                matched.append("Precio registrado dentro del rango")
            else:
                matched.append("Precio publicado; validación pendiente")
        for key, minimum in profile.get("minimum_attributes", {}).items():
            actual = number((original.get("attributes") or {}).get(key))
            if actual is not None and actual >= minimum:
                matched.append(f"{key}: {actual} (mín. {minimum})")
        for feature in profile.get("required_features", []):
            if _feature_evidence(original, feature) is True:
                if fold(feature) == "vista al mar/playa":
                    matched.append("Una fotografía de esta propiedad fue revisada y confirma vista al mar/playa")
                elif _spatial_claim(feature):
                    claim, is_distance = _spatial_claim(feature)
                    matched.append((f"La ficha declara {claim}; distancia no validada por coordenadas"
                                    if is_distance else f"La ficha describe {claim}; no hay verificación independiente del entorno"))
            elif fold(feature) == "vista al mar/playa" and _listing_view_evidence(original) is True:
                matched.append("El anuncio declara vista al mar o playa, pero falta evidencia visual (fotografía o descripción de imagen) en el catálogo")
            elif _automatic_image_feature_support(original, feature):
                matched.append(f"El análisis automático de fotografía sugiere {feature}; pendiente de revisión humana")
        for feature in profile.get("excluded_features", []):
            if _feature_evidence(original, feature) is False and _spatial_claim(feature):
                matched.append(f"La ficha declara {_spatial_distance_claim(feature)}; distancia no validada por coordenadas")
        card["coincidencias"] = matched
    output = {
        "compatible": [card for card in cards if card["grupo"] == "compatible"],
        "review": [card for card in cards if card["grupo"] == "review"],
        "results": cards,
        "compatible_count": result["compatible_count"],
        "review_count": result["review_count"],
        "excluded": result["excluded"],
        "mode": result["mode"],
        "reranked": result["reranked"],
        "elapsed_ms": result["elapsed_ms"],
        "catalog_sha256": result["catalog_sha256"],
        "as_of": result["as_of"],
    }
    for key, value in result.items():
        if key.startswith("verification_") or key in {"candidates_checked", "candidate_pool", "candidate_pool_exhausted",
                                                       "review_candidates_count", "results_truncated",
                                                       "removed_count", "blocked_count", "connection_error_count",
                                                       "portal_error_count", "price_rejected_count", "link_modified_count"}:
            output[key] = value
    return output


def request_match_metrics(profile: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    """Count evidence-backed request criteria; this is not a model probability."""
    checks: list[tuple[str, bool | None]] = []
    scope = profile.get("match_scope") or {}
    query = fold(profile.get("query"))

    def requested(name: str, fallback: bool) -> bool:
        return bool(scope[name]) if name in scope else fallback

    def add(label: str, value: bool | None):
        checks.append((label, value if isinstance(value, bool) else None))

    add("Operación", fold(row.get("operation")) == fold(profile.get("operation")))
    selected_communes = {fold(value) for value in profile.get("comunas", [])}
    query_mentions_commune = any(re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", query)
                                 for value in selected_communes)
    if requested("commune", query_mentions_commune):
        commune = fold(row.get("commune"))
        add("Comuna", (commune in selected_communes) if commune else None)
    selected_types = {fold(value) for value in profile.get("property_types", [])}
    query_mentions_type = any(re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", query)
                              for value in selected_types)
    if requested("property_type", query_mentions_type):
        property_type = fold(row.get("property_type"))
        add("Tipo", (property_type in selected_types) if property_type else None)

    requested_region = fold(profile.get("region"))
    if requested("region", bool(requested_region)):
        row_region = fold(row.get("region"))
        add("Región", (row_region == requested_region) if row_region else None)

    if requested("source_portal", False):
        selected_sources = {fold(value) for value in profile.get("source_portals", [])}
        source = fold(row.get("source_portal") or row.get("source_type"))
        add("Fuente", source in selected_sources)
    selected_groups = set(profile.get("source_groups", SOURCE_PRIORITY_ORDER))
    if requested("source_group", selected_groups != set(SOURCE_PRIORITY_ORDER)):
        add("Origen", property_source_group(row) in selected_groups)

    has_budget = (profile.get("max_price_clp") not in (None, MAX_BUDGET_CLP)
                  or profile.get("min_price_clp") is not None
                  or profile.get("max_price_uf") is not None
                  or profile.get("min_price_uf") is not None)
    if has_budget:
        within_budget, _reason = price_in_profile_range(row, profile)
        add("Presupuesto", within_budget)

    attributes = row.get("attributes") or {}
    for key, minimum in (profile.get("minimum_attributes") or {}).items():
        actual = number(attributes.get(key))
        add(f"{key}: mínimo {minimum}", (actual >= minimum) if actual is not None else None)
    for key, maximum in (profile.get("maximum_attributes") or {}).items():
        actual = number(attributes.get(key))
        add(f"{key}: máximo {maximum}", (actual <= maximum) if actual is not None else None)

    for feature in profile.get("required_features", []):
        evidence = _feature_evidence(row, feature)
        add(feature, (evidence is True) if evidence is not None else None)
    for feature in profile.get("excluded_features", []):
        evidence = _feature_evidence(row, feature)
        add(f"Lejos de {feature}", (evidence is False) if evidence is not None else None)
    for feature in profile.get("preferred_features", []):
        evidence = _feature_evidence(row, feature)
        add(feature, (evidence is True) if evidence is not None else None)

    target = profile.get("verified_location") or {}
    if target:
        point = _verified_geo({"geo": target})
        geo = _verified_geo(row)
        radius = number(target.get("radius_m"))
        if point and geo and radius:
            lat1, lon1, lat2, lon2 = map(math.radians, (point["latitude"], point["longitude"],
                                                       geo["latitude"], geo["longitude"]))
            h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
            distance = 6_371_000 * 2 * math.asin(math.sqrt(min(1, max(0, h))))
            add("Radio de ubicación", distance <= radius)
        else:
            add("Radio de ubicación", None)
    elif profile.get("location_targets"):
        for location in profile["location_targets"]:
            add(f"Ubicación: {public_text(location)}", None)

    total = len(checks)
    confirmed = sum(value is True for _label, value in checks)
    unknown = [label for label, value in checks if value is None]
    automated = [label for label, value in checks if value is None
                 if any(label == feature or label.startswith(feature + ":")
                        for feature in profile.get("required_features", []) + profile.get("preferred_features", []))
                 and _automatic_image_feature_support(row, label.split(": mínimo", 1)[0]
                                                       .split(": máximo", 1)[0])]
    return {"match_percent": round(100 * confirmed / total) if total else None,
            "match_confirmed": confirmed, "match_total": total,
            "match_unknown": unknown, "match_automated": automated}


def _spatial_claim(feature: str) -> tuple[str, bool] | None:
    normalized = fold(feature)
    labels = {
        "cercanía al metro": "cercanía al metro",
        "cercanía a colegio": "cercanía a un colegio",
        "cercanía a universidad": "cercanía a una universidad",
        "cercanía a plaza": "cercanía a una plaza",
        "cercanía a parque": "cercanía a un parque o área verde",
        "cercanía a supermercado": "cercanía a un supermercado",
        "cercanía a servicios de salud": "cercanía a servicios de salud",
        "cercanía a discotecas": "cercanía a lugares de vida nocturna",
        "cercanía a barrio rojo": "cercanía a un barrio/zona roja",
    }
    if normalized == "sector tranquilo":
        return "el entorno tranquilo indicado en el anuncio", False
    if normalized.startswith("cercania a colegio:"):
        name = normalized.split(":", 1)[1].strip()
        if name:
            return "cercanía al colegio " + name, True
    for key, label in labels.items():
        if normalized == fold(key):
            return label, True
    return None


def _spatial_distance_claim(feature: str) -> str:
    normalized = fold(feature)
    if normalized == "cercania al metro":
        return "que está lejos del metro"
    if normalized.startswith("cercania a colegio:"):
        return "que está lejos del colegio indicado"
    targets = {
        "cercania a colegio": "un colegio",
        "cercania a universidad": "una universidad",
        "cercania a plaza": "una plaza",
        "cercania a parque": "un parque o área verde",
        "cercania a supermercado": "un supermercado",
        "cercania a servicios de salud": "servicios de salud",
        "cercania a discotecas": "lugares de vida nocturna",
        "cercania a barrio rojo": "un barrio/zona roja",
    }
    for key, label in targets.items():
        if normalized == key:
            return f"que está lejos de {label}"
    return "que está lejos del elemento indicado"


def _csv_cell(value: Any) -> Any:
    if isinstance(value, str) and value.lstrip(" \t\r\n\ufeff").startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


class SearchRuntime:
    def __init__(self, engine: DesktopEngine, history_path: Path, verification_path: Path | None = None,
                 demand_path: Path | None = None):
        self.engine = engine
        self.history_path = history_path.resolve()
        catalog_path = getattr(getattr(engine, "args", None), "catalog", None)
        self.media_store = None
        self.vision_provider = getattr(engine, "local_vision_provider", None)
        if catalog_path and Path(catalog_path).suffix.casefold() in {".db", ".sqlite", ".sqlite3"}:
            self.media_store = LocalPropertyMediaStore(Path(catalog_path))
            self.media_store.recover_interrupted_jobs(max_attempts=2)
        self.media_limits = MediaLimits()
        self._media_controls: dict[str, dict[str, threading.Event]] = {}
        self.verifier = LocalAnnouncementVerifier(verification_path or (self.history_path.parent / "announcement_verifications.sqlite"),
            current_ttl_hours=getattr(engine.args, "reverify_hours", 24))
        self.demand = DemandStore(demand_path or getattr(engine.args, "demand_path", None)
                                  or (self.history_path.parent / "demand.sqlite"),
                                  coverage_ttl_hours=getattr(engine.args, "coverage_ttl_hours", 24),
                                  reverify_hours=getattr(engine.args, "reverify_hours", 24))
        script_path = getattr(engine.args, "yapo_script", None)
        certification_path = getattr(engine.args, "yapo_certification", None)
        self.yapo_adapter = (YapoScraperAdapter(script_path, certification_path=certification_path)
                             if script_path and certification_path else None)
        self.yapo_enabled = bool(getattr(engine.args, "yapo_enabled", False))
        self.yapo_max_results = max(1, min(30, int(getattr(engine.args, "yapo_max_results", 30))))
        self.yapo_max_pages = max(1, min(2, int(getattr(engine.args, "yapo_max_pages", 2))))
        self.yapo_max_seconds = max(1, min(1800, int(getattr(engine.args, "yapo_max_seconds", 600))))
        self.yapo_max_attempts = max(1, min(5, int(getattr(engine.args, "yapo_max_attempts", 2))))
        self.uf_conversion = getattr(engine.args, "uf_conversion", None)
        self.archive_path = getattr(engine.args, "archive_path", None)
        self.minimum_alternatives = max(1, min(20, int(getattr(engine.args, "minimum_alternatives", 5))))
        self.procasa_sync_on_start = bool(getattr(engine.args, "procasa_sync_on_start", False))
        self._yapo_cancel: dict[str, threading.Event] = {}
        self.demand.recover_interrupted_jobs()
        self.lock = threading.RLock()
        self.status: dict[str, Any] = {
            "phase": "starting", "percent": 0, "message": "Preparando el buscador local…",
            "ready": False, "rows": 0, "device": getattr(engine.args, "device", "cuda"),
            "gpu": "Pendiente de comprobación", "error": None,
            "catalog_sync_state": "PENDING", "catalog_sync_warning": None,
            "catalog_sync_attempted_at": None, "catalog_sync_report": None,
        }
        self.jobs: dict[str, dict[str, Any]] = {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-property-search")
        self.media_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-property-media")
        self._db_init()

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.history_path, timeout=20)
        db.execute("PRAGMA busy_timeout=20000")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _db_init(self):
        self.history_path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as db:
            db.execute("CREATE TABLE IF NOT EXISTS search_history (search_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, query TEXT NOT NULL, profile_json TEXT NOT NULL, result_json TEXT NOT NULL, compatible_count INTEGER NOT NULL, review_count INTEGER NOT NULL, elapsed_ms INTEGER NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS idx_search_history_created ON search_history(created_at DESC)")

    def _progress(self, phase: str, done: int, total: int, cached_or_encoded: int):
        percent = 4
        message = "Leyendo catálogo y preparando el motor…"
        if phase == "cache":
            percent = 5 + int(45 * done / max(1, total))
            message = f"Revisando caché de embeddings: {done:,} / {total:,} textos"
        elif phase == "embedding":
            percent = 50 + int(35 * done / max(1, total))
            message = f"Calculando embeddings nuevos: {done:,} / {total:,} textos"
        elif phase == "ready":
            percent, message = 100, "Catálogo y modelos listos"
        with self.lock:
            self.status.update({"phase": phase, "percent": percent, "message": message,
                                "vectors_ready": cached_or_encoded})

    def _load_catalog(self):
        with self.lock:
            self.status.update({"phase": "loading", "percent": 2, "ready": False,
                                "message": "Cargando BGE-M3, Cross-Encoder y catálogo local…", "error": None})
        try:
            rows, signature, unchanged = self.engine.reload(progress=self._progress)
            if self.media_store and self.vision_provider and getattr(self.engine, "index", None):
                namespace = str(getattr(self.vision_provider, "visual_embedding_namespace",
                                        getattr(self.vision_provider, "model_revision", ""))).strip()
                if namespace:
                    self.engine.index.visual_retriever = SQLiteVisualRetriever(
                        self.media_store, self.vision_provider, namespace)
            catalog_report = getattr(self.engine, "catalog_report", {}) or {}
            engine_args = getattr(self.engine, "args", None)
            with self.lock:
                self.status.update({"phase": "ready", "percent": 100, "ready": True,
                                    "rows": rows, "signature": signature, "unchanged": unchanged,
                                    "catalog_source": catalog_report.get("source"),
                                    "catalog_last_successful_sync_at": catalog_report.get("last_successful_sync_at"),
                                    "catalog_source_max_age_days": getattr(engine_args, "procasa_source_max_age_days", 180),
                                    "message": "Buscador listo · BGE-M3 + Cross-Encoder + BM25",
                                    "error": None})
            self._gpu_status()
            return {"rows": rows, "signature": signature, "unchanged": unchanged}
        except Exception as exc:
            with self.lock:
                self.status.update({"phase": "error", "ready": False, "error": str(exc),
                                    "message": "No se pudo cargar el catálogo o los modelos."})
            raise

    def _gpu_status(self):
        try:
            import torch
            gpu = torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CUDA no disponible"
            with self.lock:
                self.status["gpu"] = gpu
        except Exception as exc:
            with self.lock:
                self.status["gpu"] = "No se pudo consultar CUDA: " + str(exc)

    def start(self):
        if self.status["phase"] in {"starting", "error"}:
            return self._queue_job("load", self._startup_load)
        return None

    def _startup_load(self):
        """Refresh Prop360 on launch with the verified read-only role, then load SQLite."""
        attempted_at = datetime.now(timezone.utc).isoformat()
        sync_state, sync_warning, sync_report = "DISABLED", None, None
        if self.procasa_sync_on_start:
            catalog_path = Path(getattr(self.engine.args, "catalog", ""))
            if catalog_path.suffix.casefold() not in {".db", ".sqlite", ".sqlite3"}:
                sync_state = "SKIPPED_UNSUPPORTED_CATALOG"
                sync_warning = "La sincronización al iniciar requiere el catálogo SQLite operativo."
            elif not os.environ.get("MONGODB_READONLY_URI"):
                sync_state = "NOT_CONFIGURED"
                sync_warning = ("MONGODB_READONLY_URI no está configurada; no se consultó MongoDB ni se usó MONGO_URI. "
                                "Se cargará la última copia local SQLite.")
            else:
                with self.lock:
                    self.status.update({"phase": "syncing_catalog", "percent": 0, "ready": False,
                                        "message": "Actualizando la cartera desde Prop360 con acceso de solo lectura…",
                                        "catalog_sync_attempted_at": attempted_at})
                try:
                    from chatbot.local_procasa_catalog import sync_from_mongo
                    sync_report = sync_from_mongo(catalog_path, uf_conversion=self.uf_conversion)
                    sync_state = "SYNCED"
                except Exception as exc:
                    sync_state = "FAILED"
                    safe_error = re.sub(r"(mongodb(?:\+srv)?://)[^/\s@]+@", r"\1***@", str(exc), flags=re.I)
                    sync_warning = ("No se pudo sincronizar Prop360 en modo de solo lectura: "
                                    + public_text(safe_error)[:500]
                                    + ". Se cargará la última copia local SQLite.")
                    with self.lock:
                        self.status.update({"phase": "loading", "percent": 1, "ready": False,
                                            "message": sync_warning})
            with self.lock:
                self.status.update({"catalog_sync_state": sync_state,
                                    "catalog_sync_warning": sync_warning,
                                    "catalog_sync_attempted_at": attempted_at,
                                    "catalog_sync_report": sync_report})
        else:
            sync_state = "DISABLED"
            sync_warning = ("La sincronización automática al iniciar está desactivada en la configuración; "
                            "se usa la copia local SQLite.")
            with self.lock:
                self.status.update({"catalog_sync_state": sync_state,
                                    "catalog_sync_warning": sync_warning,
                                    "catalog_sync_attempted_at": attempted_at})

        loaded = self._load_catalog()
        self._resume_pending_media_jobs()
        with self.lock:
            if sync_state == "SYNCED":
                self.status["message"] = "Cartera Prop360 sincronizada · buscador local listo"
            elif sync_warning:
                self.status["message"] = "Buscador listo con la última copia local; actualización de cartera pendiente."
        return {"catalog_sync_state": sync_state, "catalog_sync_warning": sync_warning,
                "catalog_sync_report": sync_report, "catalog": loaded}

    def _submit_media_job(self, job_id: str):
        if not self.media_store:
            raise RuntimeError("El catálogo operativo SQLite no tiene almacenamiento multimedia configurado.")
        with self.lock:
            existing = self.jobs.get(job_id)
            if existing and existing.get("status") in {"queued", "running"}:
                return job_id
            self.jobs[job_id] = {"job_id": job_id, "kind": "media_gallery", "status": "queued",
                                 "created_at": datetime.now(timezone.utc).isoformat(),
                                 "progress": 0, "message": "Galería en cola"}
            self._media_controls[job_id] = {"pause": threading.Event(), "cancel": threading.Event()}
        self.media_executor.submit(self._run_media_job, job_id)
        return job_id

    def _resume_pending_media_jobs(self):
        if not self.media_store:
            return
        for job in self.media_store.pending_jobs(limit=20):
            self._submit_media_job(job["job_id"])

    def queue_media_refresh(self, property_code: str) -> dict[str, Any]:
        if not self.media_store:
            raise RuntimeError("Se requiere un catálogo SQLite operativo para guardar galerías.")
        code = str(property_code or "").strip()
        matches = [row for row in self.engine.rows.values()
                   if str(row.get("source_type") or "").casefold() == "procasa"
                   and str(row.get("property_code") or "") == code
                   and str(row.get("listing_identity") or "").startswith(f"procasa:{code}:")]
        if not code.isdigit() or not matches:
            raise KeyError("property code is not present in the local PROCASA catalog")
        result = self.media_store.enqueue_refresh(property_code)
        if result.get("status") == "PENDING":
            self._submit_media_job(result["job_id"])
        return result

    def media_for_property(self, property_code: str, listing_key: str | None = None) -> dict[str, Any]:
        if not self.media_store:
            raise RuntimeError("Se requiere un catálogo SQLite operativo para leer galerías.")
        code = str(property_code or "").strip()
        matches = [row for row in self.engine.rows.values()
                   if str(row.get("source_type") or "").casefold() == "procasa"
                   and str(row.get("property_code") or "") == code
                   and str(row.get("listing_identity") or "").startswith(f"procasa:{code}:")]
        if not code.isdigit() or not matches:
            raise KeyError("property code is not present in the local PROCASA catalog")
        if listing_key and listing_key not in {str(row.get("listing_key") or "") for row in matches}:
            raise KeyError("listing identity does not belong to this PROCASA property")
        return self.media_store.property_media(code, listing_key=listing_key or matches[0].get("listing_key"))

    def _run_media_job(self, job_id: str):
        store = self.media_store
        if not store:
            return
        control = self._media_controls.setdefault(job_id, {"pause": threading.Event(), "cancel": threading.Event()})
        saved = store.media_job(job_id) or {}
        if saved.get("status") not in {"PENDING", "RUNNING"}:
            with self.lock:
                if job_id in self.jobs:
                    self.jobs[job_id].update(status="done", progress=100,
                                             message=f"Trabajo {saved.get('status', 'CANCELLED')}")
                self._media_controls.pop(job_id, None)
            return
        checkpoint = dict(saved.get("checkpoint") or {})
        result = {}

        class _Control(Exception):
            def __init__(self, state):
                self.state = state

        def check_control(done=0, total=0, detail=""):
            if control["cancel"].is_set():
                raise _Control("CANCELLED")
            if control["pause"].is_set():
                raise _Control("PAUSED")
            with self.lock:
                job = self.jobs.get(job_id)
                if job:
                    job.update(status="running", progress=min(95, 8 + int(82 * done / max(1, total))),
                               message=f"{done}/{total} referencias · {detail or 'procesando'}")

        def request_guard(kind):
            check_control()
            store.reserve_request_budget(1, daily_limit=self.media_limits.max_requests_per_run)
            checkpoint["last_request_kind"] = kind
            checkpoint["request_budget_units"] = int(checkpoint.get("request_budget_units", 0)) + 1
            store.update_job(job_id, status="RUNNING", checkpoint=checkpoint)

        try:
            store.update_job(job_id, status="RUNNING", checkpoint=checkpoint)
            code = str(saved.get("property_code") or "")
            result = fetch_verified_property_gallery_local(
                code, verifier=self.verifier,
                max_images=self.media_limits.max_image_downloads_per_property,
                max_image_bytes=self.media_limits.max_image_bytes,
                max_batch_bytes=self.media_limits.max_batch_bytes,
                max_requests=self.media_limits.max_requests_per_run,
                retries=self.media_limits.max_retries,
                request_guard=request_guard, progress=check_control)
            check_control(len(result.get("gallery_images", [])),
                          max(1, result.get("gallery_reference_count", 0)), result.get("status", ""))
            page_url = result.get("public_page_url") or f"https://www.procasa.cl/{code}"
            gallery_status = result.get("status") or "PENDING"
            if gallery_status not in {"COMPLETE", "PARTIAL", "EMPTY", "BLOCKED", "ERROR", "IDENTITY_MISMATCH", "PENDING"}:
                gallery_status = "PARTIAL"
            image_rows = []
            image_stats = Counter()
            for image in result.get("gallery_images", []):
                state = image.get("validation_status", "FETCH_PENDING")
                image_stats[state] += 1
                image_rows.append({key: value for key, value in image.items() if key != "image_bytes"})
            if result.get("downloaded_bytes"):
                store.record_downloaded_bytes(int(result["downloaded_bytes"]),
                                              daily_limit=self.media_limits.max_batch_bytes)
            persisted = store.record_gallery(
                code, page_url=page_url, final_url=result.get("final_url"),
                status=gallery_status, gallery_completeness=result.get("gallery_completeness", "UNKNOWN"),
                gallery_images=image_rows, page_sha256=result.get("page_sha256"),
                details={"page_status": result.get("page_status") or result.get("status"),
                         "page_http_status": result.get("http_status"),
                         "reference_count": result.get("gallery_reference_count", 0),
                         "downloaded_images": result.get("downloaded_images", 0),
                         "downloaded_bytes": result.get("downloaded_bytes", 0),
                         "image_states": dict(image_stats),
                         "gallery_completeness": result.get("gallery_completeness", "UNKNOWN")})
            if self.vision_provider and result.get("downloaded_images"):
                with store.connect() as db:
                    image_ids = {row[1]: row[0] for row in db.execute(
                        "SELECT image_id,image_sha256 FROM procasa_property_images "
                        "WHERE property_code=? AND is_current=1 AND image_sha256 IS NOT NULL", (code,))}
                operation_keys = sorted({str(row.get("listing_key")) for row in self.engine.rows.values()
                                         if str(row.get("source_type") or "").casefold() == "procasa"
                                         and str(row.get("property_code") or "") == code
                                         and str(row.get("listing_identity") or "").startswith(f"procasa:{code}:")})
                namespace = str(getattr(self.vision_provider, "visual_embedding_namespace",
                                        getattr(self.vision_provider, "model_revision", ""))).strip()
                for image in result.get("gallery_images", []):
                    image_bytes = image.get("image_bytes")
                    image_id = image_ids.get(hashlib.sha256(image_bytes).hexdigest()) if image_bytes else None
                    if not image_id:
                        continue
                    for listing_key in operation_keys:
                        store.analyze_image(image_id, image_bytes, self.vision_provider,
                                            listing_key=listing_key)
                    if namespace:
                        store.cache_visual_embedding(image_id, image_bytes, self.vision_provider, namespace)
                # Captions are part of the BGE/BM25 property text; the existing
                # incremental text cache decides which changed vectors to encode.
                self._load_catalog()
            incomplete_states = {"BLOCKED", "ERROR", "FETCH_PENDING"}
            status = ("COMPLETED" if result.get("page_status") in {"CURRENT", "LINK_MODIFIED"}
                      and not any(image.get("validation_status") in incomplete_states
                                  for image in result.get("gallery_images", [])) else "PARTIAL")
            result_summary = {**persisted, "page_status": result.get("page_status") or result.get("status"),
                              "http_status": result.get("http_status"),
                              "downloaded_images": result.get("downloaded_images", 0),
                              "downloaded_bytes": result.get("downloaded_bytes", 0),
                              "image_states": dict(image_stats),
                              "visual_provider": "NOT_CONFIGURED"}
            store.update_job(job_id, status=status, checkpoint=checkpoint, result=result_summary)
            with self.lock:
                self.jobs[job_id].update(status="done", progress=100, message="Galería procesada", result=result_summary)
        except _Control as exc:
            store.update_job(job_id, status=exc.state, checkpoint=checkpoint,
                             result={"checkpoint_preserved": True})
            with self.lock:
                self.jobs[job_id].update(status="done", progress=100, message=exc.state, result={"status": exc.state})
        except Exception as exc:
            safe_error = public_text(str(exc))[:300]
            store.update_job(job_id, status="FAILED", checkpoint=checkpoint,
                             result={}, error_code=type(exc).__name__)
            with self.lock:
                self.jobs[job_id].update(status="error", progress=100,
                                         message="Error al recuperar la galería: " + safe_error,
                                         error=safe_error)
        finally:
            self._media_controls.pop(job_id, None)

    def control_media_job(self, job_id: str, action: str) -> dict[str, Any]:
        if not self.media_store:
            raise KeyError("media store unavailable")
        job = self.media_store.media_job(job_id)
        if not job:
            raise KeyError("media job not found")
        if action == "resume":
            if job["status"] not in {"PAUSED", "PENDING", "PARTIAL", "FAILED"}:
                raise ValueError("only paused or retryable media jobs can be resumed")
            self.media_store.update_job(job_id, status="PENDING", checkpoint=job.get("checkpoint"),
                                        result={"resumed": True})
            self._submit_media_job(job_id)
        elif action in {"pause", "cancel"}:
            if job["status"] == "RUNNING":
                control = self._media_controls.get(job_id)
                if control:
                    control[action].set()
            elif job["status"] in {"PENDING", "PAUSED"}:
                state = "PAUSED" if action == "pause" else "CANCELLED"
                self.media_store.update_job(job_id, status=state, checkpoint=job.get("checkpoint"))
            else:
                raise ValueError("completed media job cannot be changed")
        else:
            raise ValueError("invalid media job control")
        return self.media_store.media_job(job_id) or {}

    def _queue_job(self, kind: str, function, *args):
        job_id = uuid.uuid4().hex
        job = {"job_id": job_id, "kind": kind, "status": "queued", "created_at": datetime.now(timezone.utc).isoformat(),
               "progress": 0, "message": "En cola"}
        with self.lock:
            self.jobs[job_id] = job
        self.executor.submit(self._run_job, job_id, function, *args)
        return job_id

    def _run_job(self, job_id: str, function, *args):
        with self.lock:
            job = self.jobs[job_id]
            job.update(status="running", progress=5, message="Procesando en este equipo…")
        try:
            value = function(*args)
            with self.lock:
                self.jobs[job_id].update(status="done", progress=100, message="Listo", result=value)
        except Exception as exc:
            with self.lock:
                self.jobs[job_id].update(status="error", progress=100, message=str(exc), error=str(exc))

    def queue_search(self, profile: dict[str, Any], limit: int):
        job_id = uuid.uuid4().hex
        job = {"job_id": job_id, "kind": "search", "status": "queued",
               "created_at": datetime.now(timezone.utc).isoformat(), "progress": 0, "message": "En cola"}
        with self.lock:
            self.jobs[job_id] = job
        self.executor.submit(self._run_job, job_id, self._search, profile, limit,
                             self._job_progress(job_id, "Verificando anuncios actuales"))
        return job_id

    def queue_demand_search(self, request_id: str, profile: dict[str, Any], limit: int, *, force_yapo=False):
        job_id = uuid.uuid4().hex
        job = {"job_id": job_id, "kind": "demand_search", "status": "queued",
               "created_at": datetime.now(timezone.utc).isoformat(), "progress": 0, "message": "En cola"}
        with self.lock:
            self.jobs[job_id] = job
        self.executor.submit(self._run_job, job_id, self._demand_search, request_id, profile, limit,
                             self._job_progress(job_id, "Buscando en cartera local y catálogo operativo"), force_yapo)
        return job_id

    def _job_progress(self, job_id: str, message: str):
        def update(done: int, total: int, detail: str):
            with self.lock:
                job = self.jobs.get(job_id)
                if job:
                    job.update(progress=min(95, 8 + int(85 * done / max(1, total))),
                               message=f"{message}: {done:,}/{total:,} · {detail}")
        return update

    def _search(self, profile: dict[str, Any], limit: int, progress):
        if not self.status["ready"]:
            raise ValueError("El buscador todavía está cargando.")
        candidate_pool = min(500, max(50, limit * 5))
        engine_result = self.engine.search_many([profile], candidate_pool)[0]
        candidates = engine_result["results"]
        progress(0, max(1, len(candidates)), "Candidatos ordenados por fuente y relevancia")
        active, pending = [], []
        checked = 0
        counts = Counter()
        display_rows = dict(self.engine.rows)
        verification_by_key = {}
        verification_started = time.perf_counter()
        for candidate in candidates:
            key = candidate["listing_key"]
            original = self.engine.rows[key]
            is_procasa = str(original.get("source_type") or "").casefold() == "procasa"
            # Internal availability is backed by Prop360. A public portal check
            # is informational and must not delay or gate PROCASA recommendations.
            verification = (self.verifier.cached_status(original) if is_procasa
                            else self.verifier.verify(original))
            verification_by_key[key] = verification
            checked += 1
            counts[verification["status"]] += 1
            detail = verification.get("detail") or verification["status"]
            progress(checked, max(1, len(candidates)), f"{verification.get('source_portal')} · {detail}")
            if verification["status"] in {"REMOVED", "EXPIRED"} and not is_procasa:
                continue
            candidate["ad_status"] = verification["status"]
            candidate["public_listing_status"] = verification["status"]
            candidate["public_listing_checked_at"] = verification.get("checked_at")
            candidate["publication_state"] = original.get("publication_state", "UNKNOWN")
            candidate["internal_availability_state"] = original.get(
                "internal_availability_state", original.get("availability_state"))
            candidate["internal_available"] = original.get("internal_available") is True
            candidate["source_updated_at"] = original.get("source_updated_at")
            candidate["source_update_field"] = original.get("source_update_field")
            candidate["source_update_fresh"] = original.get("source_update_fresh")
            candidate["last_verified_at"] = verification.get("checked_at")
            candidate["verification_detail"] = detail
            candidate["verification_http_status"] = verification.get("http_status")
            candidate["price_status"] = verification.get("price_status")
            candidate["current_price_value"] = verification.get("price_value")
            candidate["current_price_currency"] = verification.get("price_currency")
            row_for_display = dict(original)
            if verification.get("identity_verified") and not is_procasa:
                candidate["url"] = verification.get("final_url") or candidate.get("url")
                candidate["photos"] = verification.get("photos") or []
                if verification.get("price_status") in {"PRICE_MATCH", "PRICE_CHANGED"}:
                    amount = float(verification["price_value"])
                    currency = verification["price_currency"]
                    row_for_display["price_currency"] = currency
                    row_for_display["price_valid"] = True
                    row_for_display["last_price_verified_at"] = verification["checked_at"]
                    if currency == "UF":
                        row_for_display["price_uf"] = amount
                        row_for_display["price_clp"] = None
                    elif currency == "CLP":
                        row_for_display["price_clp"] = amount
                        row_for_display["price_uf"] = None
                    row_for_display["live_price_verified"] = True
            display_rows[key] = row_for_display
            live_clp = normalized_price_clp(row_for_display)
            budget_ok, budget_reason = price_in_profile_range(row_for_display, profile)
            if is_procasa:
                price_verified = (original.get("price_valid") is True
                                  and original.get("source_update_fresh") is True
                                  and budget_ok is True)
                candidate["price_status"] = ("PRICE_VALID_PER_PROP360" if price_verified
                                              else original.get("price_status") or "PRICE_PENDING")
                candidate["price_verified"] = price_verified
                candidate["price_conversion_date"] = original.get("price_conversion_date")
                candidate["price_conversion_source"] = original.get("price_conversion_source")
            else:
                price_verified = (verification.get("price_status") in {"PRICE_MATCH", "PRICE_CHANGED"}
                                  and verification.get("price_value") is not None
                                  and verification.get("price_currency") in {"CLP", "UF"})
            if price_verified and budget_ok is False:
                counts["PRICE_OUT_OF_RANGE"] += 1
                continue
            candidate["price_clp"] = live_clp or candidate.get("price_clp")
            candidate["price_uf"] = row_for_display.get("price_uf")
            candidate["price_currency"] = row_for_display.get("price_currency")
            candidate["price_verified"] = price_verified
            if budget_reason == "PRICE_CURRENCY_COMPARISON_UNKNOWN":
                candidate["review_reasons"] = list(candidate.get("review_reasons") or []) + [budget_reason]
            candidate["photos"] = candidate.get("photos") or verification.get("photos") or _photo_urls(original)
            candidate["review_reasons"] = _resolved_review_reasons(candidate, verification, price_verified)
            candidate["commercially_verified"] = _commercially_verified(
                candidate, verification, price_verified, budget_ok)
            candidate["grupo"] = "compatible" if candidate["commercially_verified"] else "review"
            candidate.update(classify_result(candidate, candidate["commercially_verified"]))
            if candidate["commercially_verified"]:
                active.append(candidate)
            else:
                pending.append(candidate)
            if len(active) >= limit:
                break
        visible_results = active[:limit] + pending[:max(0, limit - len(active))]
        result = {**engine_result, "results": visible_results,
                  "compatible_count": len(active), "review_count": min(len(pending), max(0, limit - len(active))),
                  "review_candidates_count": len(pending),
                  "results_truncated": (len(active) + len(pending) > len(visible_results)
                                        or checked < len(candidates)),
                  "removed_count": counts["REMOVED"], "blocked_count": counts["BLOCKED"],
                  "connection_error_count": counts["CONNECTION_ERROR"], "portal_error_count": counts["PORTAL_ERROR"],
                  "price_rejected_count": counts["PRICE_OUT_OF_RANGE"],
                  "link_modified_count": counts["LINK_MODIFIED"], "candidates_checked": checked,
                  "candidate_pool": len(candidates), "candidate_pool_exhausted": checked >= len(candidates),
                  "verification_current_count": sum(1 for value in verification_by_key.values()
                      if value.get("status") in {"CURRENT", "LINK_MODIFIED"} and value.get("identity_verified")),
                  "verification_pending_count": len(pending), "verification_outcomes": dict(counts)}
        result["elapsed_ms"] = engine_result["elapsed_ms"] + round((time.perf_counter() - verification_started) * 1000)
        safe_result = explain_cards(result, display_rows, profile)
        for card in safe_result["results"]:
            verification = verification_by_key.get(card["listing_key"], {})
            card["ad_status"] = verification.get("status", "PENDING")
            card["public_listing_status"] = verification.get("status", "PENDING")
            card["public_listing_checked_at"] = verification.get("checked_at")
            card["last_verified_at"] = verification.get("checked_at")
            card["verification_detail"] = verification.get("detail")
            card["verification_http_status"] = verification.get("http_status")
            if str(card.get("source_type") or "").casefold() != "procasa":
                card["price_status"] = verification.get("price_status", "PRICE_PENDING")
                card["price_verified"] = verification.get("price_status") in {"PRICE_MATCH", "PRICE_CHANGED"}
            card["commercially_verified"] = bool(card.get("commercially_verified"))
            if verification.get("photos"):
                card["photos"] = verification["photos"]
            if (str(card.get("source_type") or "").casefold() != "procasa"
                    and verification.get("identity_verified") and verification.get("final_url")):
                card["url"] = verification["final_url"]
        safe_result["verification_elapsed_ms"] = round((time.perf_counter() - verification_started) * 1000)
        search_id = uuid.uuid4().hex
        created = datetime.now(timezone.utc).isoformat()
        with self._db() as db:
            db.execute("INSERT INTO search_history(search_id,created_at,query,profile_json,result_json,compatible_count,review_count,elapsed_ms) VALUES(?,?,?,?,?,?,?,?)",
                       (search_id, created, profile["query"], json.dumps(profile, ensure_ascii=False),
                        json.dumps(safe_result, ensure_ascii=False, allow_nan=False), safe_result["compatible_count"],
                        safe_result["review_count"], safe_result["elapsed_ms"]))
        return {"search_id": search_id, "created_at": created, "profile": profile, **safe_result}

    def _demand_search(self, request_id: str, profile: dict[str, Any], limit: int, progress, force_yapo=False):
        request = self.demand.request(request_id)
        if not request or request["state"] not in {"ACTIVE", "PAUSED"}:
            raise ValueError("La solicitud inmobiliaria ya no está activa.")
        self.demand.update_request_profile(request_id, profile, result_limit=limit)
        result = self._search(profile, limit, progress)
        result["result_limit"] = limit
        result["minimum_alternatives"] = self.minimum_alternatives
        self.demand.record_search(request_id, result)
        selected = set(profile.get("source_groups", SOURCE_PRIORITY_ORDER))
        external_selected = bool(selected & {"private_owner", "other_broker", "unclassified"})
        needs_external = result["compatible_count"] < self.minimum_alternatives
        result["coverage_reused"] = False
        result["yapo_job"] = None
        if not external_selected or not needs_external:
            return result
        coverage = None if force_yapo else self.demand.reusable_coverage(profile)
        if coverage:
            result["coverage_reused"] = True
            result["coverage_segment_id"] = coverage["segment_id"]
            result["yapo_message"] = "Se reutilizó cobertura Yapo reciente; no se repitió la extracción."
            return result
        contract, plan = self._yapo_contract(request_id, profile, limit, force=force_yapo)
        if self.yapo_adapter is None or not plan.get("supported"):
            result["yapo_message"] = plan.get("reason", "No existe una ruta Yapo comprobada para esta solicitud.")
            result["yapo_plan"] = plan
            return result
        segment_id = self.demand.create_segment(request_id, {
            "region": contract.region, "communes": contract.communes, "operation": contract.operation,
            "property_types": contract.property_types, "min_price_clp": contract.minimum_price,
            "max_price_clp": contract.maximum_price, "currency": contract.currency,
        }, plan["direct_filters"], plan["post_filters"])
        scope_key = hashlib.sha256(json.dumps({"scope": plan["seed_url"], "operation": contract.operation,
            "property_types": contract.property_types, "region": contract.region}, sort_keys=True).encode()).hexdigest()
        idempotency = request_id + ":" + scope_key if not force_yapo else request_id + ":force:" + uuid.uuid4().hex
        contract = YapoSearchContract(**{**asdict(contract), "scrape_job_id": ""})
        scrape_job_id, created = self.demand.enqueue_job(request_id, contract, idempotency_key=idempotency,
                                                         max_attempts=self.yapo_max_attempts)
        certification = self.yapo_adapter.certification()
        if not self.yapo_enabled or not certification.get("certified"):
            reason = "Extracción en espera: " + (certification.get("reason") or "habilitación local desactivada")
            self.demand.update_job(scrape_job_id, "PENDING", reason, checkpoint={"segment_id": segment_id,
                "direct_filters": plan["direct_filters"], "post_filters": plan["post_filters"]}, error_code="YAPO_SCRAPER_NOT_CERTIFIED",
                error_detail=reason)
            self.demand.complete_segment(segment_id, state="PARTIAL", pages=0, found=0, new=0, updated=0,
                duplicates=0, removed=0, blocked=0, errors=0, complete=False, detail={"reason": reason})
            result["yapo_job"] = {"job_id": scrape_job_id, "state": "PENDING", "reason": reason,
                                   "created": created, "plan": plan}
            result["yapo_message"] = reason
            return result
        return self._execute_yapo_job(result, request_id, scrape_job_id, segment_id, contract, plan, progress)

    def _yapo_contract(self, request_id: str, profile: dict, limit: int, *, force=False):
        if self.yapo_adapter is None:
            return None, {"supported": False, "reason": "Adaptador del scraper Yapo no configurado."}
        communes = profile.get("comunas", [])
        relevant = [row for row in self.engine.rows.values() if _demand_fold(row.get("commune")) in {_demand_fold(x) for x in communes}]
        regions = {public_text(row.get("region")) for row in relevant if public_text(row.get("region"))}
        region = profile.get("region") or (next(iter(regions)) if len(regions) == 1 else None)
        profile_types = profile.get("property_types", [])
        contract = YapoSearchContract(request_id=request_id, region=region, communes=communes,
            operation=profile["operation"], property_types=profile_types,
            minimum_price=profile.get("min_price_uf") or profile.get("min_price_clp"),
            maximum_price=profile.get("max_price_uf") or (profile.get("max_price_clp") if profile.get("max_price_clp") != MAX_BUDGET_CLP else None),
            currency="UF" if profile.get("max_price_uf") or profile.get("min_price_uf") else "CLP",
            bedrooms=(profile.get("minimum_attributes") or {}).get("bedrooms"),
            bathrooms=(profile.get("minimum_attributes") or {}).get("bathrooms"),
            parking=(profile.get("minimum_attributes") or {}).get("parking"),
            minimum_surface_m2=(profile.get("minimum_attributes") or {}).get("usable_surface_m2"),
            maximum_results=min(self.yapo_max_results, max(1, limit * 3)), maximum_pages=self.yapo_max_pages,
            maximum_seconds=self.yapo_max_seconds,
            scrape_job_id="", force=force)
        try:
            plan = self.yapo_adapter.plan(contract)
        except (ValueError, ImportError) as exc:
            return contract, {"supported": False, "reason": str(exc)}
        # No regional inference: the current observed seed only covers RM.
        if not region or _demand_fold(region) not in {"metropolitana", "region metropolitana", "region metropolitana de santiago"}:
            plan.update(supported=False, reason="La región de la solicitud no está verificada como Región Metropolitana.")
        return contract, plan

    def _execute_yapo_job(self, result, request_id, job_id, segment_id, contract, plan, progress):
        output = self.demand.path.parent / "yapo_snapshots" / f"{job_id}.json"
        cancel = threading.Event()
        self._yapo_cancel[job_id] = cancel
        self.demand.update_job(job_id, "RUNNING", "Consultando páginas Yapo dentro de límites locales", progress=None,
                               checkpoint={"segment_id": segment_id, "pages_total": None})
        try:
            scrape = self.yapo_adapter.run(contract, output, cancel_event=cancel)
            snapshot = json.loads(Path(scrape["output_path"]).read_text(encoding="utf-8"))
            counts = self.demand.ingest_snapshot(request_id, job_id, snapshot)
            self.demand.update_job(job_id, "RUNNING", "Anuncios capturados; validando identidad, vigencia y precio",
                                   checkpoint={"snapshot": str(output), "counts": counts}, counts=counts)
            imported = self.demand.pending_rows_for_job(job_id)
            for row in imported:
                if row.get("source_portal") != "yapo" or row.get("operational_state") != "PENDING_VERIFICATION":
                    continue
                # Only validate candidates relevant to the active request. A scrape page can still
                # contain other records; those remain pending for future demand without being promoted.
                hard, _ = evaluate_requirements(row, result["profile"])
                if any(reason in hard["failures"] for reason in ("OPERATION", "COMMUNE", "TYPE", "OVER_BUDGET", "UNDER_MINIMUM_PRICE")):
                    continue
                checked = self.verifier.verify(row)
                self.demand.record_verification(row["listing_key"], checked,
                    prior_management_state=self._prior_local_management_reference(row["property_code"]),
                    uf_conversion=self.uf_conversion)
            self.demand.complete_segment(segment_id, state="PARTIAL", pages=0, found=sum(counts.values()),
                new=counts.get("new", 0), updated=counts.get("updated", 0), duplicates=counts.get("duplicates", 0),
                removed=0, blocked=0, errors=counts.get("rejected", 0), complete=False,
                detail={"coverage_complete": False, "reason": "El snapshot del scraper no informa paginación completa ni cobertura auditada."})
            self.demand.update_job(job_id, "PARTIAL", "Anuncios almacenados; cobertura parcial hasta que el scraper informe paginación y filtros verificados",
                checkpoint={"snapshot": str(output), "counts": counts, "pagination_complete": False}, counts=counts)
            self.engine.reload()
            result.update(self._search(result["profile"], int(result.get("result_limit", 10)), progress))
            result["yapo_job"] = {"job_id": job_id, "state": "PARTIAL", "counts": counts, "plan": plan}
            result["yapo_message"] = ("La extracción terminó, pero no se reutilizará como cobertura completa: "
                                      "el scraper aún no entrega evidencia de paginación.")
            self.demand.record_search(request_id, result)
            return result
        except Exception as exc:
            state = "CANCELLED" if cancel.is_set() or "YAPO_JOB_CANCELLED" in str(exc) else "FAILED"
            self.demand.update_job(job_id, state, "Extracción Yapo interrumpida o fallida", error_code="YAPO_JOB_ERROR",
                                   error_detail=public_text(exc)[:1000])
            self.demand.complete_segment(segment_id, state="PARTIAL" if state != "CANCELLED" else "CANCELLED",
                pages=0, found=0, new=0, updated=0, duplicates=0, removed=0, blocked=0, errors=1,
                complete=False, detail={"error": public_text(exc)[:500]})
            result["yapo_job"] = {"job_id": job_id, "state": state, "error": public_text(exc)[:300]}
            result["yapo_message"] = "Yapo no completó la consulta; no se registró cobertura completa."
            return result
        finally:
            self._yapo_cancel.pop(job_id, None)

    def _prior_local_management_reference(self, portal_listing_id: str) -> str:
        """Read a local reference marker only; commercial details remain in MongoDB."""
        if not self.archive_path:
            return "UNKNOWN"
        path = Path(self.archive_path).resolve()
        if not path.is_file():
            return "UNKNOWN"
        try:
            uri = "file:" + quote(str(path).replace("\\", "/"), safe=":/") + "?mode=ro"
            with sqlite3.connect(uri, uri=True, timeout=2) as db:
                row = db.execute("SELECT 1 FROM commercial_references WHERE lower(source_portal)='yapo' AND portal_listing_id=? LIMIT 1",
                                 (str(portal_listing_id),)).fetchone()
            return "LOCAL_MANAGED_REFERENCE" if row else "NO_LOCAL_REFERENCE_FOUND"
        except sqlite3.Error:
            return "UNKNOWN"

    def archive_rows(self) -> dict[str, dict[str, Any]]:
        """Read a strictly allowlisted set of historical public fields from SQLite."""
        if not self.archive_path or not Path(self.archive_path).is_file():
            raise FileNotFoundError("El catálogo histórico SQLite no está disponible en este equipo.")
        path = Path(self.archive_path).resolve()
        uri = "file:" + quote(str(path).replace("\\", "/"), safe=":/") + "?mode=ro"
        allowed = {"property_code", "canonical_url", "alternate_urls", "operation", "property_type",
                   "commune", "region", "sector", "title", "description", "price_clp", "price_uf",
                   "price_currency", "price_valid", "price_conversion_uf_clp", "price_conversion_date",
                   "attributes", "features", "photos", "image_urls", "source_updated_at", "published_at",
                   "last_availability_verified_at", "last_price_verified_at", "classification_state",
                   "advertiser_type", "classification_evidence"}
        rows = {}
        with sqlite3.connect(uri, uri=True, timeout=5) as db:
            records = db.execute("""SELECT c.listing_key,c.source_portal,c.operation,p.payload_json,
                    EXISTS(SELECT 1 FROM commercial_references r WHERE r.listing_key=c.listing_key)
                FROM property_current c JOIN property_payloads p ON p.payload_sha256=c.payload_sha256
                WHERE lower(c.catalog_partition)='historical'
                  AND lower(coalesce(c.source_portal,'')) IN ('yapo','procasa')
                ORDER BY c.source_portal,c.listing_key""").fetchall()
        for key, portal, operation, raw, has_management_reference in records:
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            row = {name: payload[name] for name in allowed if name in payload}
            row.update(listing_key=key, source_type="EXTERNAL", source_portal=portal or "unknown",
                       operation=operation or payload.get("operation"), published=None,
                       operational_state="HISTORICAL", historical=True,
                       prior_management_reference=bool(has_management_reference))
            rows[key] = row
        return rows

    def search_archive(self, profile: dict[str, Any], limit: int) -> dict[str, Any]:
        """Run an opt-in BM25-only query; historical rows stay visibly unverified."""
        from chatbot.local_property_search import LocalPropertyIndex
        archive = self.archive_rows()
        engine = LocalPropertyIndex(list(archive.values()))
        raw = engine.search(profile, limit)
        cards = result_rows({**raw, "compatible": [], "review": raw["compatible"] + raw["review"]}, archive)
        for card in cards:
            card["prior_management_reference"] = archive[card["listing_key"]]["prior_management_reference"]
            card["historical"] = True
            card["ad_status"] = "HISTORICAL"
            card["commercially_verified"] = False
            card["grupo"] = "review"
            card["estado"] = "Ficha histórica · requiere verificación actual"
            card["motivos"] = ["Registro histórico; no representa disponibilidad actual.",
                                *card.get("motivos", [])]
            if card.get("prior_management_reference"):
                card["motivos"].append("Existe una referencia comercial local; revisar la gestión en el sistema autorizado.")
        search_id = uuid.uuid4().hex
        created = datetime.now(timezone.utc).isoformat()
        result = {"search_id": search_id, "created_at": created, "profile": profile,
                  "results": cards[:limit], "compatible": [], "review": cards[:limit],
                  "compatible_count": 0, "review_count": min(len(cards), limit),
                  "excluded": raw["excluded"], "mode": "lexical", "reranked": False,
                  "elapsed_ms": raw.get("elapsed_ms", 0), "catalog_sha256": "historical-sqlite",
                  "as_of": created, "archive_only": True,
                  "candidate_pool": raw.get("scanned", len(archive)),
                  "candidate_pool_exhausted": True}
        with self._db() as db:
            db.execute("INSERT INTO search_history(search_id,created_at,query,profile_json,result_json,compatible_count,review_count,elapsed_ms) VALUES(?,?,?,?,?,?,?,?)",
                       (search_id, created, profile.get("query", "") + " [archivo histórico]",
                        json.dumps(profile, ensure_ascii=False), json.dumps(result, ensure_ascii=False, allow_nan=False),
                        0, result["review_count"], result["elapsed_ms"]))
        return result

    def queue_reload(self):
        return self._queue_job("catalog_reload", self._load_catalog)

    def queue_verification_refresh(self, limit: int):
        job_id = uuid.uuid4().hex
        job = {"job_id": job_id, "kind": "verification_refresh", "status": "queued",
               "created_at": datetime.now(timezone.utc).isoformat(), "progress": 0, "message": "En cola"}
        with self.lock:
            self.jobs[job_id] = job
        self.executor.submit(self._run_job, job_id, self._refresh_verifications, limit,
                             self._job_progress(job_id, "Actualizando vigencia progresivamente"))
        return job_id

    def _refresh_verifications(self, limit: int, progress):
        if not self.status["ready"]:
            raise ValueError("El buscador todavía está cargando.")
        return self.verifier.refresh_progressively(self.engine.rows, limit=limit,
            progress=lambda done, total, result: progress(done, total, f"{result['source_portal']} · {result['status']}"))

    def job(self, job_id: str):
        with self.lock:
            value = self.jobs.get(job_id)
            return dict(value) if value else None

    def facets(self):
        with self.lock:
            if not self.status["ready"]:
                return None
            return catalog_facets(self.engine.rows)

    def history(self, limit: int = 30):
        with self._db() as db:
            rows = db.execute("SELECT search_id,created_at,query,profile_json,compatible_count,review_count,elapsed_ms FROM search_history ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [{"search_id": row[0], "created_at": row[1], "query": row[2],
                 "profile": json.loads(row[3]), "compatible_count": row[4],
                 "review_count": row[5], "elapsed_ms": row[6]} for row in rows]

    def profile_by_id(self, search_id: str):
        with self._db() as db:
            row = db.execute("SELECT profile_json FROM search_history WHERE search_id=?", (search_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def result_by_id(self, search_id: str):
        with self._db() as db:
            row = db.execute("SELECT result_json FROM search_history WHERE search_id=?", (search_id,)).fetchone()
        return json.loads(row[0]) if row else None


def create_app(engine: DesktopEngine, history_path: Path, *, testing: bool = False) -> FastAPI:
    verification_path = getattr(engine.args, "verification", None)
    runtime = SearchRuntime(engine, history_path, verification_path)
    runtime.procasa_sync_on_start = bool(getattr(engine.args, "procasa_sync_on_start", not testing))
    @asynccontextmanager
    async def lifespan(_app):
        runtime.start()
        try:
            yield
        finally:
            runtime.executor.shutdown(wait=True, cancel_futures=True)
            runtime.media_executor.shutdown(wait=True, cancel_futures=True)
    app = FastAPI(title="PROCASA · Buscador inmobiliario local", docs_url=None, redoc_url=None,
                  lifespan=lifespan)
    allowed_hosts = ["127.0.0.1", "localhost", "[::1]"] + (["testserver"] if testing else [])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    app.state.runtime = runtime
    app.state.testing = testing

    @app.middleware("http")
    async def local_origin_only(request: Request, call_next):
        origin = request.headers.get("origin")
        if origin:
            try:
                host = urlsplit(origin).hostname
            except ValueError:
                host = None
            allowed = {"127.0.0.1", "localhost", "::1"} | ({"testserver"} if testing else set())
            if host not in allowed:
                return Response("Origen no permitido", status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' https:; style-src 'self'; script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'; object-src 'none'"
        return response

    @app.get("/")
    async def index():
        return FileResponse(UI_DIR / "index.html", media_type="text/html; charset=utf-8")

    @app.get("/assets/{filename}")
    async def asset(filename: str):
        if filename not in {"app.css", "app.js"}:
            raise HTTPException(404, "Recurso no encontrado")
        path = UI_DIR / filename
        return FileResponse(path, media_type="text/css" if filename.endswith(".css") else "text/javascript")

    @app.get("/api/status")
    async def status():
        catalog_report = getattr(runtime.engine, "catalog_report", {}) or {}
        engine_args = getattr(runtime.engine, "args", None)
        catalog_sync = catalog_report.get("last_successful_sync_at")
        catalog_age_hours = None
        if catalog_sync:
            try:
                parsed_sync = datetime.fromisoformat(str(catalog_sync).replace("Z", "+00:00"))
                if parsed_sync.tzinfo is not None:
                    catalog_age_hours = round(max(0, (datetime.now(timezone.utc) - parsed_sync.astimezone(timezone.utc)).total_seconds()) / 3600, 1)
            except ValueError:
                pass
        with runtime.lock:
            return {**runtime.status,
                    "active_jobs": sum(j["status"] in {"queued", "running"} for j in runtime.jobs.values()),
                    "models_loaded": bool(runtime.engine.embedder is not None and runtime.engine.reranker is not None),
                    "model_component_loads": getattr(runtime.engine, "model_component_loads", 0),
                    "index_build_count": getattr(runtime.engine, "index_build_count", 0),
                    "deduplicated_rows": getattr(runtime.engine, "duplicate_rows_removed", 0),
                    "demand_store": runtime.demand.stats(),
                    "minimum_alternatives": runtime.minimum_alternatives,
                    "yapo_enabled": runtime.yapo_enabled,
                    "procasa_sync_on_start": runtime.procasa_sync_on_start,
                    "procasa_readonly_sync_configured": bool(os.environ.get("MONGODB_READONLY_URI")),
                    "catalog": {"path": str(Path(engine_args.catalog).resolve()) if engine_args and getattr(engine_args, "catalog", None) else None,
                                "source": catalog_report.get("source"),
                                "properties": catalog_report.get("properties"),
                                "last_successful_sync_at": catalog_sync,
                                "age_hours": catalog_age_hours,
                                "source_max_age_days": getattr(engine_args, "procasa_source_max_age_days", 180)},
                    "uf_conversion": runtime.uf_conversion,
                    "yapo_certification": (runtime.yapo_adapter.certification() if runtime.yapo_adapter else {"certified": False, "reason": "Adaptador no configurado"}),
                    "media": runtime.media_store.stats() if runtime.media_store else {"configured": False},
                    "offline_mode": True, "portal_verification": "HTTP público de solo lectura",
                    "mongo": "sin conexión"}

    @app.get("/api/facets")
    async def facets():
        data = runtime.facets()
        if data is None:
            raise HTTPException(503, "El catálogo todavía se está cargando.")
        return data

    @app.get("/api/verification/stats")
    async def verification_stats():
        if not runtime.status["ready"]:
            raise HTTPException(503, "El catálogo todavía se está cargando.")
        return {"by_portal": runtime.verifier.stats(runtime.engine.rows),
                "checked_at": datetime.now(timezone.utc).isoformat()}

    @app.get("/api/media/stats")
    async def media_stats():
        if not runtime.media_store:
            raise HTTPException(503, "El catálogo multimedia requiere SQLite operativo.")
        return runtime.media_store.stats()

    @app.get("/api/media/properties/{property_code}")
    async def media_for_property(property_code: str, listing_key: str | None = None):
        if not runtime.status["ready"]:
            raise HTTPException(503, "El catálogo todavía se está cargando.")
        try:
            return runtime.media_for_property(property_code, listing_key)
        except RuntimeError as exc:
            raise HTTPException(503, str(exc))
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'"))

    @app.post("/api/media/properties/{property_code}/refresh", status_code=202)
    async def refresh_property_media(property_code: str):
        if not runtime.status["ready"]:
            raise HTTPException(503, "El catálogo todavía se está cargando.")
        try:
            return runtime.queue_media_refresh(property_code)
        except RuntimeError as exc:
            message = str(exc)
            status_code = 429 if "limit reached" in message else 503
            raise HTTPException(status_code, message)
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'"))

    @app.get("/api/media/jobs/{job_id}")
    async def get_media_job(job_id: str):
        if not runtime.media_store:
            raise HTTPException(503, "El catálogo multimedia requiere SQLite operativo.")
        job = runtime.media_store.media_job(job_id)
        if not job:
            raise HTTPException(404, "Trabajo multimedia no encontrado")
        with runtime.lock:
            transient = runtime.jobs.get(job_id, {})
        return {**job, "progress": transient.get("progress"),
                "message": transient.get("message"), "runtime_status": transient.get("status")}

    @app.post("/api/media/jobs/{job_id}/control")
    async def control_media_job(job_id: str, body: MediaJobControlRequest):
        try:
            return runtime.control_media_job(job_id, body.action)
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'"))
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.post("/api/media/evidence/{evidence_id}/review")
    async def review_media_evidence(evidence_id: str, body: MediaReviewRequest):
        if not runtime.media_store:
            raise HTTPException(503, "El catálogo multimedia requiere SQLite operativo.")
        try:
            return runtime.media_store.review_evidence(evidence_id, body.decision)
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'"))
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.post("/api/search", status_code=202)
    async def search(body: SearchRequest):
        if not runtime.status["ready"]:
            raise HTTPException(503, "El buscador todavía está cargando.")
        try:
            profile, parsed = build_profile(body.query, body.filters, runtime.facets())
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, str(exc))
        profile["_result_limit"] = body.limit
        job_id = runtime.queue_search(profile, body.limit)
        return {"job_id": job_id, "parsed": parsed, "profile": profile}

    @app.post("/api/demand/interpret", status_code=201)
    async def interpret_demand(body: SearchRequest):
        """Save an editable request draft without searching or contacting a portal."""
        if not runtime.status["ready"]:
            raise HTTPException(503, "El catálogo todavía se está cargando.")
        query = _clean_query(body.query)
        parsed = parse_natural_query(query, runtime.facets())
        request_id = uuid.uuid4().hex
        review = {"operation_required": not parsed.get("operation"),
                  "cross_currency_results_pending": bool(parsed.get("budget_note", {}).get("source_unit") == "UF"),
                  "mandatory_fields": ["operation", "commune", "property_type", "budget", "minimum_attributes"],
                  "preferences": parsed.get("preferred_features", [])}
        runtime.demand.create_request(request_id, query, parsed, body.limit)
        return {"request_id": request_id, "query": query, "parsed": parsed, "review": review,
                "minimum_alternatives": runtime.minimum_alternatives, "searched": False}

    @app.post("/api/demand/{request_id}/search", status_code=202)
    async def search_demand(request_id: str, body: DemandConfirmRequest):
        if not runtime.status["ready"]:
            raise HTTPException(503, "El catálogo todavía se está cargando.")
        demand = runtime.demand.request(request_id)
        if not demand:
            raise HTTPException(404, "Solicitud inmobiliaria no encontrada")
        try:
            profile, parsed = build_profile(demand["query_text"], body.filters, runtime.facets())
            source_portals = {_demand_fold(source) for source in profile.get("source_portals", [])}
            if source_portals - {"procasa", "yapo"}:
                raise ValueError("Esta etapa solo permite cartera PROCASA y Yapo.cl.")
            region = body.filters.get("region") or parsed.get("region")
            if region:
                profile["region"] = public_text(region)[:100]
            profile["preferred_features"] = list(parsed.get("preferred_features", []))
            profile["_result_limit"] = body.limit
            runtime.demand.update_request_profile(request_id, profile, result_limit=body.limit)
        except (ValueError, TypeError) as exc:
            raise HTTPException(422, str(exc))
        job_id = runtime.queue_demand_search(request_id, profile, body.limit)
        return {"job_id": job_id, "request_id": request_id, "parsed": parsed, "profile": profile,
                "minimum_alternatives": runtime.minimum_alternatives, "filters_reviewed": True}

    @app.get("/api/demand/requests")
    async def demand_requests():
        return runtime.demand.list_requests()

    @app.get("/api/demand/coverage")
    async def demand_coverage():
        return runtime.demand.coverage()

    @app.get("/api/demand/opportunities")
    async def demand_opportunities():
        return runtime.demand.opportunities()

    @app.get("/api/demand/stats")
    async def demand_stats():
        return runtime.demand.stats()

    @app.post("/api/demand/{request_id}/archive-search")
    async def search_historical_archive(request_id: str):
        demand = runtime.demand.request(request_id)
        if not demand:
            raise HTTPException(404, "Solicitud inmobiliaria no encontrada")
        if not demand.get("profile"):
            raise HTTPException(409, "Primero revisa y confirma los filtros de la solicitud")
        if demand.get("state") not in {"ACTIVE", "PAUSED"}:
            raise HTTPException(409, "La solicitud no está activa")
        try:
            return runtime.search_archive(demand["profile"], int(demand["result_limit"]))
        except FileNotFoundError as exc:
            raise HTTPException(503, str(exc))

    @app.post("/api/demand/{request_id}/force-yapo", status_code=202)
    async def force_yapo(request_id: str):
        demand = runtime.demand.request(request_id)
        if not demand:
            raise HTTPException(404, "Solicitud inmobiliaria no encontrada")
        if not demand.get("profile"):
            raise HTTPException(409, "Primero interpreta y confirma los filtros de la solicitud")
        certification = runtime.yapo_adapter.certification() if runtime.yapo_adapter else {"certified": False, "reason": "Adaptador del scraper no configurado"}
        if not runtime.yapo_enabled or not certification.get("certified"):
            reason = certification.get("reason") or "la habilitación local está desactivada"
            raise HTTPException(409, f"La búsqueda Yapo está bloqueada hasta certificar el scraper: {reason}")
        job_id = runtime.queue_demand_search(request_id, demand["profile"], int(demand["result_limit"]), force_yapo=True)
        return {"job_id": job_id, "request_id": request_id, "force_yapo": True}

    @app.post("/api/demand/{request_id}/state")
    async def demand_state(request_id: str, body: DemandStateRequest):
        try:
            runtime.demand.set_request_state(request_id, body.state.upper())
        except KeyError as exc:
            raise HTTPException(404, str(exc))
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        return {"request_id": request_id, "state": body.state.upper()}

    @app.get("/api/yapo/jobs/{job_id}")
    async def yapo_job(job_id: str):
        result = runtime.demand.job(job_id)
        if not result:
            raise HTTPException(404, "Trabajo Yapo no encontrado")
        return result

    @app.post("/api/yapo/jobs/{job_id}/cancel")
    async def cancel_yapo_job(job_id: str):
        job = runtime.demand.job(job_id)
        if not job:
            raise HTTPException(404, "Trabajo Yapo no encontrado")
        if job["state"] in {"PENDING", "PAUSED"}:
            runtime.demand.update_job(job_id, "CANCELLED", "Trabajo cancelado desde la interfaz")
        elif job["state"] == "RUNNING" and job_id in runtime._yapo_cancel:
            runtime._yapo_cancel[job_id].set()
        else:
            raise HTTPException(409, "El trabajo ya finalizó y no se puede cancelar")
        return {"job_id": job_id, "state": "CANCELLED"}

    @app.post("/api/yapo/jobs/{job_id}/pause")
    async def pause_yapo_job(job_id: str):
        job = runtime.demand.job(job_id)
        if not job:
            raise HTTPException(404, "Trabajo Yapo no encontrado")
        if job["state"] != "PENDING":
            raise HTTPException(409, "Solo se pueden pausar trabajos aún pendientes")
        runtime.demand.update_job(job_id, "PAUSED", "Trabajo pausado")
        return {"job_id": job_id, "state": "PAUSED"}

    @app.post("/api/yapo/jobs/{job_id}/resume")
    async def resume_yapo_job(job_id: str):
        job = runtime.demand.job(job_id)
        if not job:
            raise HTTPException(404, "Trabajo Yapo no encontrado")
        if job["state"] not in {"PAUSED", "PARTIAL", "FAILED"}:
            raise HTTPException(409, "El trabajo no se encuentra pausado, parcial o fallido")
        if int(job["attempt_count"]) >= int(job["max_attempts"]):
            raise HTTPException(409, "Se alcanzó el máximo de reintentos configurado")
        raise HTTPException(409, "El scraper Yapo no está certificado; el trabajo permanece guardado localmente")

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: str):
        value = runtime.job(job_id)
        if not value:
            raise HTTPException(404, "Trabajo no encontrado")
        return value

    @app.post("/api/catalog/reload", status_code=202)
    async def reload_catalog():
        with runtime.lock:
            if any(j["status"] in {"queued", "running"} for j in runtime.jobs.values()):
                raise HTTPException(409, "El motor ya está procesando una tarea.")
        job_id = runtime.queue_reload()
        return {"job_id": job_id}

    @app.post("/api/catalog/procasa-sync", status_code=202)
    async def sync_procasa_catalog():
        """Read Prop360 with a role-checked read-only URI, then refresh local search."""
        catalog_path = Path(runtime.engine.args.catalog)
        if catalog_path.suffix.casefold() not in {".db", ".sqlite", ".sqlite3"}:
            raise HTTPException(409, "La sincronización PROCASA requiere --catalog apuntando a catalog_operativo.db.")
        if not os.environ.get("MONGODB_READONLY_URI"):
            raise HTTPException(409, "Configura MONGODB_READONLY_URI con un rol personalizado que permita solo find en URLS.universo_cartera_prop360.")
        with runtime.lock:
            if any(j["status"] in {"queued", "running"} for j in runtime.jobs.values()):
                raise HTTPException(409, "El motor ya está procesando una tarea.")

        def sync_and_reload():
            from chatbot.local_procasa_catalog import sync_from_mongo
            try:
                report = sync_from_mongo(catalog_path, uf_conversion=runtime.uf_conversion)
            except Exception as exc:
                safe_error = re.sub(r"(mongodb(?:\+srv)?://)[^/\s@]+@", r"\1***@", str(exc), flags=re.I)
                with runtime.lock:
                    runtime.status.update({"catalog_sync_state": "FAILED",
                                           "catalog_sync_warning": "Falló la actualización manual de Prop360: "
                                           + public_text(safe_error)[:500],
                                           "catalog_sync_attempted_at": datetime.now(timezone.utc).isoformat()})
                raise
            with runtime.lock:
                runtime.status.update({"catalog_sync_state": "SYNCED", "catalog_sync_warning": None,
                                       "catalog_sync_attempted_at": datetime.now(timezone.utc).isoformat(),
                                       "catalog_sync_report": report})
            loaded = runtime._load_catalog()
            return {"sync": report, "reload": loaded}

        job_id = runtime._queue_job("procasa_catalog_sync", sync_and_reload)
        return {"job_id": job_id, "source": "Prop360 URLS (MongoDB solo lectura)"}

    @app.post("/api/verification/refresh", status_code=202)
    async def refresh_verification(body: VerificationRefreshRequest):
        with runtime.lock:
            if any(j["status"] in {"queued", "running"} for j in runtime.jobs.values()):
                raise HTTPException(409, "El motor está procesando otra tarea.")
        return {"job_id": runtime.queue_verification_refresh(body.limit)}

    @app.get("/api/history")
    async def history():
        return runtime.history()

    @app.post("/api/history/{search_id}/run", status_code=202)
    async def rerun_history(search_id: str):
        profile = runtime.profile_by_id(search_id)
        if not profile:
            raise HTTPException(404, "Búsqueda histórica no encontrada")
        if not runtime.status["ready"]:
            raise HTTPException(503, "El buscador todavía está cargando.")
        return {"job_id": runtime.queue_search(profile, int(profile.get("_result_limit", 10)))}

    @app.post("/api/export")
    async def export_selected(body: ExportRequest):
        result = runtime.result_by_id(body.search_id)
        if not result:
            raise HTTPException(404, "Búsqueda no encontrada en el historial")
        wanted = set(body.listing_keys)
        if len(wanted) != len(body.listing_keys):
            raise HTTPException(422, "Hay propiedades duplicadas en la selección")
        rows = [row for row in result["results"] if row["listing_key"] in wanted]
        if len(rows) != len(wanted):
            raise HTTPException(422, "La selección incluye propiedades que no pertenecen a esta búsqueda")
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=["title", "operation", "property_type", "commune", "sector",
            "source_group_label", "source_portal", "ad_status", "last_verified_at", "price_status",
            "price_verified", "price_clp", "price_uf", "price_currency", "attributes_display",
            "features_display", "ajuste", "estado", "historical", "prior_management_reference",
            "motivos", "url", "alternate_urls", "description"], extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: _csv_cell("; ".join(row.get("motivos") or []) if key == "motivos"
                             else "; ".join(row.get("alternate_urls") or []) if key == "alternate_urls" else row.get(key))
                             for key in writer.fieldnames})
        content = "\ufeff" + output.getvalue()
        filename = "alternativas_procasa_" + datetime.now().strftime("%Y%m%d_%H%M") + ".csv"
        return Response(content, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.post("/api/shutdown")
    async def shutdown():
        server = getattr(app.state, "uvicorn_server", None)
        if server is None:
            raise HTTPException(503, "El servidor no expone cierre remoto en esta instancia.")
        server.should_exit = True
        return {"stopping": True, "message": "El buscador se está cerrando de forma segura."}

    return app


def create_default_app(args) -> FastAPI:
    engine = DesktopEngine(args)
    app = create_app(engine, args.history)
    app.state.catalog_path = args.catalog
    return app
