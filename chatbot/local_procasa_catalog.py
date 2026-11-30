"""Read-only Prop360 ingestion into a local, operation-aware SQLite catalog.

This module never writes to MongoDB. Online sync accepts only the dedicated
``MONGODB_READONLY_URI`` setting and checks its authenticated roles before it
reads the official URLS collection. Local history is additive: missing source
rows and operations are marked, never deleted.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sqlite3
from functools import lru_cache
from typing import Any, Iterable
from urllib.parse import urlsplit
import uuid

from chatbot.local_property_search import public_text, public_value


DATABASE = "URLS"
COLLECTION = "universo_cartera_prop360"
MAX_MEDIA_REFERENCES_PER_PROPERTY = 500
SUCRE_OFFICE_ID = 7
OFFICES = {
    1: "PROCASA CARLOS HURTADO",
    2: "PROCASA FRANCISCO VIAL",
    3: "PROCASA GRUPO ORIENTE",
    4: "OFICINA 4",
    5: "PROCASA LA GLORIA",
    6: "PROCASA MAURICIO PINO",
    7: "PROCASA SUCRE",
    8: "PROCASA VILLARRICA",
}
OFFICE_ALIASES = {
    "INMOBILIARIA SUCRE SPA": "PROCASA SUCRE",
    "INMOBILIARIA CARLOS HURTADO SPA": "PROCASA CARLOS HURTADO",
}
OP_FIELDS = {
    "VENTA": ("venta", "precio_venta", "V"),
    "ARRIENDO": ("arriendo", "precio_arriendo", "A"),
}
DEFAULT_SOURCE_MAX_AGE_DAYS = 180

# Projection intentionally excludes datos_propietario, executive identities,
# internal observations, CRM activity, history arrays and Mongo vectors.
SOURCE_PROJECTION = {
    "codigo": 1, "codigo_internacional": 1, "oficina_id": 1, "oficina_nombre": 1,
    "disponible_prop360": 1, "ultima_version_at": 1,
    "estado.oficina": 1, "estado.estado_prop360": 1,
    "estado.disponible_prop360": 1, "estado.ultima_actualizacion": 1,
    "tipo_operacion.venta": 1, "tipo_operacion.arriendo": 1,
    "tipo_operacion.tipo": 1, "tipo_operacion.gastos_comunes": 1,
    "tipo_operacion.precio_venta": 1, "tipo_operacion.precio_arriendo": 1,
    "resumen.oficina": 1, "resumen.moneda_publicacion": 1,
    "resumen.monto_publicacion": 1, "resumen.precio_clp": 1,
    "resumen.precio_uf": 1, "resumen.snapshot_listado.operacion": 1,
    "resumen.snapshot_listado.precio": 1,
    "resumen.snapshot_listado.comuna": 1,
    "resumen.snapshot_listado.region": 1,
    "resumen.snapshot_listado.tipo": 1,
    "metadata.fecha_scraping": 1, "metadata.tipo_propiedad": 1,
    "ubicacion.region": 1, "ubicacion.comuna": 1, "ubicacion.sector": 1,
    "caracteristicas.dormitorios": 1, "caracteristicas.banos": 1,
    "caracteristicas.estacionamientos": 1,
    "caracteristicas.estacionamientos_cubiertos": 1,
    "caracteristicas.estacionamientos_descubiertos": 1,
    "caracteristicas.bodegas": 1, "caracteristicas.superficie_util": 1,
    "caracteristicas.superficie_total": 1,
    "caracteristicas.superficie_construida": 1,
    "caracteristicas.superficie_terreno": 1,
    "caracteristicas.extra": 1,
    "observaciones.titulo": 1, "observaciones.descripcion": 1,
    "publicaciones.procasa.url_procasa": 1,
    "publicaciones.procasa.url_procasa_arriendo": 1,
    "publicaciones.procasa.publicaciones.V.url": 1,
    "publicaciones.procasa.publicaciones.V.title": 1,
    "publicaciones.procasa.publicaciones.V.publicada": 1,
    "publicaciones.procasa.publicaciones.A.url": 1,
    "publicaciones.procasa.publicaciones.A.title": 1,
    "publicaciones.procasa.publicaciones.A.publicada": 1,
    "main_image_url": 1, "image_url": 1, "photo_url": 1,
    "foto_principal": 1, "imagen_principal": 1,
    "image_urls": 1, "images": 1, "photos": 1, "fotos": 1,
    "imagenes": 1,
    "property_media.verified_property_code": 1, "property_media.image_source": 1,
    "property_media.public_page_url": 1, "property_media.hero_image_url": 1,
    "campaign_snapshot.property_media.verified_property_code": 1,
    "campaign_snapshot.property_media.image_source": 1,
    "campaign_snapshot.property_media.public_page_url": 1,
    "campaign_snapshot.property_media.hero_image_url": 1,
}

_EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
_PHONE = re.compile(r"(?<!\d)(?:\+?56[\s().-]*)?(?:9[\s().-]*\d{4}[\s().-]?\d{4}|2[\s().-]*\d{4}[\s().-]?\d{4})(?!\d)")
_MONEY = re.compile(r"(?P<currency>UF|CLP|CLF|\$)\s*(?P<amount>[0-9][0-9., ]*)", re.I)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get(document: dict, path: str, default=None):
    value: Any = document
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return default
        value = value[part]
    return value


def _fold(value: Any) -> str:
    return " ".join(str(value or "").strip().upper().split())


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return None
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc).isoformat()
    return None


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            result = Decimal(str(value))
        except InvalidOperation:
            return None
        return result if result.is_finite() and result > 0 else None
    if not isinstance(value, str) or not value.strip():
        return None
    match = _MONEY.search(value)
    text = match.group("amount") if match else value.strip()
    text = re.sub(r"[^0-9.,]", "", text)
    if not text:
        return None
    if "." in text and "," in text:
        # Chilean publication convention: dots group thousands, comma is decimal.
        text = text.replace(".", "").replace(",", ".")
    elif "," in text:
        pieces = text.split(",")
        if len(pieces) > 2 or (len(pieces) == 2 and len(pieces[1]) == 3 and len(pieces[0]) <= 3):
            # One comma with three trailing digits is ambiguous without a source
            # currency/locale declaration; do not guess.
            return None
        text = text.replace(",", ".")
    elif text.count(".") > 1:
        text = text.replace(".", "")
    elif "." in text and len(text.rsplit(".", 1)[1]) == 3:
        text = text.replace(".", "")
    try:
        result = Decimal(text)
    except InvalidOperation:
        return None
    return result if result.is_finite() and result > 0 else None


def _money_text(value: Any) -> tuple[str | None, Decimal | None]:
    if not isinstance(value, str):
        return None, None
    match = _MONEY.search(value)
    if not match:
        return None, None
    token = match.group("currency").upper()
    currency = "UF" if token == "UF" else "CLP" if token in {"CLP", "CLF", "$"} else None
    return currency, _decimal(match.group("amount"))


def _office(document: dict) -> dict:
    raw_id = document.get("oficina_id")
    office_id = int(raw_id) if isinstance(raw_id, int) and not isinstance(raw_id, bool) else None
    labels = [
        document.get("oficina_nombre"),
        _get(document, "resumen.oficina"),
        _get(document, "estado.oficina"),
    ]
    normalized = []
    for item in labels:
        label = _fold(item)
        if label:
            normalized.append(OFFICE_ALIASES.get(label, label))
    mapped = OFFICES.get(office_id) if office_id is not None else None
    if mapped:
        if any(label != mapped for label in normalized):
            return {"office_id": office_id, "office": None,
                    "group": "procasa_unknown_office", "evidence": "office_id_label_conflict",
                    "conflict": True}
        return {"office_id": office_id, "office": mapped,
                "group": "procasa_sucre" if office_id == SUCRE_OFFICE_ID else "procasa_other",
                "evidence": "prop360_office_id", "conflict": False}
    # A legacy fallback is accepted only when two explicit Prop360 office fields
    # agree with the stable ID-to-name registry. Free text, executive, commune and
    # URL fields are never considered.
    if len(normalized) >= 2 and len(set(normalized)) == 1:
        name = normalized[0]
        known_id = next((key for key, value in OFFICES.items() if value == name), None)
        if known_id is not None:
            return {"office_id": None, "office": name,
                    "group": "procasa_sucre" if known_id == SUCRE_OFFICE_ID else "procasa_other",
                    "evidence": "legacy_office_fields_agree_with_registry", "conflict": False}
    return {"office_id": office_id, "office": None,
            "group": "procasa_unknown_office", "evidence": "office_not_identified",
            "conflict": office_id is not None}


def _safe_url(value: Any, *, procasa_only: bool = False) -> str | None:
    if not isinstance(value, str) or _EMAIL.search(value) or _PHONE.search(value):
        return None
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return None
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme != "https" or not host or parsed.username or parsed.password:
        return None
    if procasa_only and not (host == "procasa.cl" or host.endswith(".procasa.cl")):
        return None
    if "prop360" in host or "backoffice" in parsed.path.lower():
        return None
    return value.strip()


@lru_cache(maxsize=1)
def _property_media_helpers():
    """Load standalone media helpers without importing the owner portal app."""
    module_path = Path(__file__).resolve().parents[1] / "owner_portal" / "property_media.py"
    spec = importlib.util.spec_from_file_location("procasa_local_property_media", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"No se pudo cargar el verificador de fotografías: {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (module.verified_media_from_property_record, module.verified_media_for_property,
            module._valid_image_url)


def _property_type(document: dict) -> str:
    candidates = (
        _get(document, "metadata.tipo_propiedad"),
        _get(document, "resumen.snapshot_listado.tipo"),
        _get(document, "tipo_operacion.tipo"),
    )
    for value in candidates:
        text = public_text(value).strip()
        if text:
            return text[:80]
    return "DESCONOCIDO"


def _normalize_feature_map(extra: Any) -> dict:
    if not isinstance(extra, dict):
        return {}
    # Prop360 stores many boolean features as keys such as rbHAS_PATIO0 or
    # rbbodega1 with a string 0/1 value. Normalize only that explicit pattern;
    # preserve other source fields and remove contact-like keys.
    safe_extra = public_value(extra)
    result = {}
    for source_key, value in safe_extra.items():
        key = str(source_key)
        match = re.fullmatch(r"rb(.+?)[01]", key, flags=re.IGNORECASE)
        if not match:
            result[key] = value
            continue
        feature = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", match.group(1))
        feature = re.sub(r"[^A-Za-z0-9]+", "_", feature).strip("_").casefold()
        flag = str(value).strip().casefold()
        if isinstance(value, bool):
            normalized_value = value
        elif isinstance(value, (int, float)) and not isinstance(value, bool) and value in {0, 1}:
            normalized_value = bool(value)
        elif flag in {"0", "false", "no", "n"}:
            normalized_value = False
        elif flag in {"1", "true", "yes", "si", "sí"}:
            normalized_value = True
        else:
            normalized_value = value
        if feature:
            result[feature] = normalized_value
    return result


def _features(document: dict) -> dict:
    return _normalize_feature_map(_get(document, "caracteristicas.extra", {}))


def _attributes(document: dict) -> dict:
    char = _get(document, "caracteristicas", {})
    if not isinstance(char, dict):
        return {}
    result = {}
    for target, source in (
        ("bedrooms", "dormitorios"), ("bathrooms", "banos"),
        ("storage", "bodegas"), ("usable_surface_m2", "superficie_util"),
        ("total_surface_m2", "superficie_total"),
    ):
        value = _decimal(char.get(source))
        if value is not None:
            result[target] = float(value) if value % 1 else int(value)
    parking = _decimal(char.get("estacionamientos"))
    if parking is None:
        covered = _decimal(char.get("estacionamientos_cubiertos"))
        uncovered = _decimal(char.get("estacionamientos_descubiertos"))
        if covered is not None or uncovered is not None:
            parking = (covered or Decimal(0)) + (uncovered or Decimal(0))
    if parking is not None:
        result["parking"] = float(parking) if parking % 1 else int(parking)
    return result


def _operation_price(document: dict, operation: str) -> dict:
    _, field, publication_key = OP_FIELDS[operation]
    source = _get(document, f"tipo_operacion.{field}", {})
    source = source if isinstance(source, dict) else {}
    summary = _get(document, "resumen", {})
    summary = summary if isinstance(summary, dict) else {}
    op_flags = _get(document, "tipo_operacion", {})
    dual = isinstance(op_flags, dict) and op_flags.get("venta") is True and op_flags.get("arriendo") is True

    currency = _fold(source.get("moneda_publicada"))
    if currency not in {"UF", "CLP"}:
        currency = None
    summary_currency = _fold(summary.get("moneda_publicacion"))
    if summary_currency not in {"UF", "CLP"}:
        summary_currency = None
    if currency and summary_currency and currency != summary_currency:
        # Summary currency is property-wide; only conflict when this operation
        # is the sole active operation. A dual listing needs op-specific evidence.
        if not dual:
            return {"currency": None, "amount": None, "price_clp": None,
                    "price_uf": None, "valid": False, "price_status": "PRICE_CURRENCY_CONFLICT",
                    "source": "prop360_currency_fields"}
    if currency is None and not dual:
        currency = summary_currency

    amount_value = source.get("precio_publicado")
    amount_currency, amount_from_text = _money_text(amount_value)
    amount = _decimal(amount_value)
    if amount_currency and currency and amount_currency != currency:
        return {"currency": None, "amount": None, "price_clp": None,
                "price_uf": None, "valid": False, "price_status": "PRICE_CURRENCY_CONFLICT",
                "source": "published_amount_currency_conflict"}
    if amount is None and amount_from_text is not None:
        amount = amount_from_text
    if amount is None and currency:
        amount = _decimal(source.get("precio_uf" if currency == "UF" else "precio_clp"))
    if amount is None and currency and not dual and summary.get("monto_publicacion") is not None:
        amount = _decimal(summary.get("monto_publicacion"))
    snapshot = _get(document, "resumen.snapshot_listado", {})
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    snapshot_operation = _fold(snapshot.get("operacion"))
    expected_snapshot_tokens = {"VENTA"} if operation == "VENTA" else {"ARRIENDO", "ARRIENDO TEMPORAL", "ARR. TEMP.", "ARR TEMP"}
    if amount is None and snapshot_operation in expected_snapshot_tokens:
        detected_currency, detected_amount = _money_text(snapshot.get("precio"))
        if currency is None:
            currency = detected_currency
        if detected_currency and currency and detected_currency != currency:
            return {"currency": None, "amount": None, "price_clp": None,
                    "price_uf": None, "valid": False, "price_status": "PRICE_CURRENCY_CONFLICT",
                    "source": "snapshot_currency_conflict"}
        amount = detected_amount
    if currency is None:
        clp = _decimal(source.get("precio_clp"))
        uf = _decimal(source.get("precio_uf"))
        if (clp is None) != (uf is None):
            currency = "CLP" if clp is not None else "UF"
            amount = clp or uf
            status = "CURRENCY_FROM_UNIT_FIELD"
        else:
            status = "PRICE_CURRENCY_UNKNOWN" if clp or uf else "PRICE_MISSING"
            return {"currency": None, "amount": None, "price_clp": None,
                    "price_uf": None, "valid": False, "price_status": status,
                    "source": "prop360_price_fields"}
    if amount is None:
        return {"currency": currency, "amount": None, "price_clp": None,
                "price_uf": None, "valid": False, "price_status": "PRICE_AMOUNT_MISSING",
                "source": "prop360_published_amount"}
    status = "CURRENCY_FROM_UNIT_FIELD" if locals().get("status") == "CURRENCY_FROM_UNIT_FIELD" else "VALID_EXPLICIT_CURRENCY"
    return {"currency": currency, "amount": float(amount),
            "price_clp": int(amount) if currency == "CLP" else None,
            "price_uf": float(amount) if currency == "UF" else None,
            "valid": True, "price_status": status,
            "source": "prop360_operation_price"}


def _availability(document: dict) -> tuple[str, bool | None, str]:
    root = document.get("disponible_prop360")
    nested = _get(document, "estado.disponible_prop360")
    state = _fold(_get(document, "estado.estado_prop360"))
    if root is True and nested is True and state == "ACTIVA":
        return "AVAILABLE_PER_PROP360", True, "active_and_both_availability_flags_true"
    if root is False and nested is False and state == "PASIVA":
        return "NOT_AVAILABLE", False, "passive_and_both_availability_flags_false"
    if root is False and nested is False and state == "ACTIVA":
        return "CONFLICT_ACTIVE_BUT_UNAVAILABLE", None, "active_state_conflicts_with_availability_flags"
    if root is True or nested is True:
        return "CONFLICT_AVAILABILITY_FLAGS", None, "availability_flags_disagree_or_state_missing"
    return "PENDING_CONFIRMATION", None, "availability_evidence_incomplete"


def _source_update(document: dict) -> tuple[str | None, str | None]:
    """Use the newest explicit Prop360 update timestamp and preserve its field."""
    candidates = (
        ("ultima_version_at", _iso(document.get("ultima_version_at"))),
        ("estado.ultima_actualizacion", _iso(_get(document, "estado.ultima_actualizacion"))),
        ("metadata.fecha_scraping", _iso(_get(document, "metadata.fecha_scraping"))),
    )
    valid = [(label, value) for label, value in candidates if value]
    if not valid:
        return None, None
    label, value = max(valid, key=lambda item: item[1])
    return value, label


def normalize_procasa_document(document: dict, *, observed_at: str | None = None,
                               uf_conversion: dict | None = None) -> tuple[dict, list[dict]]:
    """Normalize one official Prop360 document without personal/commercial CRM fields."""
    code = str(document.get("codigo") or "").strip()
    if not code:
        raise ValueError("Prop360 source row is missing codigo")
    office = _office(document)
    availability, internal_available, availability_reason = _availability(document)
    source_updated, source_update_field = _source_update(document)
    source_scraped = _iso(_get(document, "metadata.fecha_scraping"))
    location = _get(document, "ubicacion", {})
    location = location if isinstance(location, dict) else {}
    publications = _get(document, "publicaciones.procasa.publicaciones", {})
    publications = publications if isinstance(publications, dict) else {}
    links = []
    photos = []
    for value in (
        _get(document, "publicaciones.procasa.url_procasa"),
        _get(document, "publicaciones.procasa.url_procasa_arriendo"),
        _get(document, "publicaciones.procasa.publicaciones.V.url"),
        _get(document, "publicaciones.procasa.publicaciones.A.url"),
    ):
        safe = _safe_url(value, procasa_only=True)
        if safe and safe not in links:
            links.append(safe)
    verify_record_media, verified_existing_media, valid_image_url = _property_media_helpers()
    for key in ("main_image_url", "image_url", "photo_url", "foto_principal", "imagen_principal",
                "image_urls", "images", "photos", "fotos", "imagenes"):
        value = document.get(key)
        candidates = value if isinstance(value, (list, tuple)) else [value]
        for candidate in candidates:
            if isinstance(candidate, dict):
                candidate = candidate.get("url") or candidate.get("src")
            safe = candidate.strip() if isinstance(candidate, str) and valid_image_url(candidate) else None
            if safe and safe not in photos and len(photos) < MAX_MEDIA_REFERENCES_PER_PROPERTY:
                photos.append(safe)
            if len(photos) >= MAX_MEDIA_REFERENCES_PER_PROPERTY:
                break
    verified_media = verify_record_media(document, code)
    if verified_media is None:
        # Reuse already persisted, same-code metadata if a trusted preparation
        # process previously recovered it. Search requests never fetch images.
        verified_media = verified_existing_media(code, row=document)
    if verified_media and verified_media.get("hero_image_url") not in photos:
        photos.insert(0, verified_media["hero_image_url"])
    title = public_text(_get(document, "observaciones.titulo") or
                        _get(document, "publicaciones.procasa.publicaciones.V.title") or
                        _get(document, "publicaciones.procasa.publicaciones.A.title"))[:180]
    description = public_text(_get(document, "observaciones.descripcion"))[:6000]
    if _EMAIL.search(description) or _PHONE.search(description):
        description = " ".join(_EMAIL.sub(" ", _PHONE.sub(" ", description)).split())
    extra = _get(document, "caracteristicas.extra", {})
    raw_features = _features(document)
    attributes = _attributes(document)
    features = dict(raw_features)
    for field, label in (("superficie_construida", "superficie_construida_m2"),
                         ("superficie_terreno", "superficie_terreno_m2")):
        value = _decimal(_get(document, f"caracteristicas.{field}"))
        if value is not None:
            features[label] = float(value) if value % 1 else int(value)
    property_row = {
        "property_code": code,
        "source_object_id": str(document.get("_id") or ""),
        "listing_identity": f"procasa:{code}",
        "source_type": "PROCASA", "source_portal": "procasa",
        "procasa_office_id": office["office_id"], "procasa_office": office["office"],
        "procasa_office_group": office["group"], "procasa_office_evidence": office["evidence"],
        "procasa_office_conflict": office["conflict"],
        "availability_state": availability, "internal_availability_state": availability,
        "internal_available": internal_available, "availability_reason": availability_reason,
        # `published` is strictly external publication metadata. Prop360's
        # internal availability flags are represented independently above.
        "published": None, "publication_state": "OPERATION_SPECIFIC",
        "source_updated_at": source_updated, "source_update_field": source_update_field,
        "source_scraped_at": source_scraped,
        "source_observed_at": observed_at or utcnow(),
        "region": public_text(location.get("region"))[:100],
        "commune": public_text(location.get("comuna") or _get(document, "resumen.snapshot_listado.comuna"))[:100],
        "sector": public_text(location.get("sector"))[:100],
        "property_type": _property_type(document), "title": title, "description": description,
        "canonical_url": links[0] if links else None, "alternate_urls": links[1:],
        "photos": photos,
        "photos_state": "AVAILABLE_IN_PROP360" if photos else "NOT_FOUND_IN_ALLOWLISTED_PROP360_FIELDS",
        "property_media_source": (verified_media or {}).get("image_source"),
        "attributes": attributes, "features": features,
        "source_operation_label": public_text(_get(document, "resumen.snapshot_listado.operacion"))[:80],
    }
    operation_doc = _get(document, "tipo_operacion", {})
    operation_doc = operation_doc if isinstance(operation_doc, dict) else {}
    operations: list[dict] = []
    for operation, (flag, _, pub_key) in OP_FIELDS.items():
        if operation_doc.get(flag) is not True:
            continue
        price = _operation_price(document, operation)
        operation_publication = publications.get(pub_key, {})
        if not isinstance(operation_publication, dict):
            operation_publication = {}
        primary_url = _safe_url(operation_publication.get("url"), procasa_only=True)
        fallback_url = _safe_url(
            _get(document, "publicaciones.procasa.url_procasa" if operation == "VENTA"
                 else "publicaciones.procasa.url_procasa_arriendo"), procasa_only=True)
        operation_urls = []
        for candidate in (primary_url, fallback_url):
            if candidate and candidate not in operation_urls:
                operation_urls.append(candidate)
        operation_availability = availability
        operation_available = internal_available is True
        operation_reason = availability_reason
        publication_flag = operation_publication.get("publicada")
        publication_state = ("PUBLISHED" if publication_flag is True else
                             "NOT_PUBLISHED" if publication_flag is False else "UNKNOWN")
        op = {
            "property_code": code, "operation": operation,
            "listing_key": f"procasa:{code}:{operation.casefold()}",
            "title": public_text(operation_publication.get("title") or title)[:180],
            "canonical_url": operation_urls[0] if operation_urls else None,
            "alternate_urls": operation_urls[1:],
            **price,
            "published_operation": publication_flag if isinstance(publication_flag, bool) else None,
            "publication_state": publication_state,
            "availability_state": operation_availability,
            "internal_availability_state": operation_availability,
            "available_from_source": operation_available,
            "availability_reason": operation_reason,
            "source_updated_at": source_updated,
            # Source scraping time is not an independent listing/price check.
            # Keep the source date separately and leave verification unknown.
            "last_price_verified_at": None,
            "last_availability_verified_at": None,
            "price_conversion_uf_clp": None,
            "price_conversion_date": None,
            "price_conversion_source": None,
        }
        if price["currency"] == "UF" and isinstance(uf_conversion, dict):
            rate = _decimal(uf_conversion.get("rate"))
            rate_date = str(uf_conversion.get("date") or "")
            rate_source = str(uf_conversion.get("source") or "").strip()
            if rate and rate_date and rate_source:
                op["price_conversion_uf_clp"] = float(rate)
                op["price_conversion_date"] = rate_date
                op["price_conversion_source"] = rate_source
                op["price_clp"] = int(round(Decimal(str(price["amount"])) * rate))
        operations.append(op)
    # A snapshot-only "Arr.Temp." publication is retained for QA but is never
    # silently converted into ordinary VENTA or ARRIENDO.
    property_row["unsupported_operation_review"] = (
        "unsupported_snapshot_operation" if not operations and property_row["source_operation_label"] else None
    )
    property_row["content_hash"] = hashlib.sha256(json.dumps(
        {**property_row, "source_object_id": None, "source_observed_at": None},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")).hexdigest()
    return property_row, operations


def initialize_catalog(path: str | Path) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(target, timeout=30) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS procasa_properties(
                property_code TEXT PRIMARY KEY, source_object_id TEXT NOT NULL DEFAULT '',
                source_present INTEGER NOT NULL DEFAULT 1, content_hash TEXT NOT NULL,
                property_json TEXT NOT NULL, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_procasa_source_present ON procasa_properties(source_present);
            CREATE TABLE IF NOT EXISTS procasa_operations(
                property_code TEXT NOT NULL, operation TEXT NOT NULL,
                source_present INTEGER NOT NULL DEFAULT 1, content_hash TEXT NOT NULL,
                operation_json TEXT NOT NULL, first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
                PRIMARY KEY(property_code,operation),
                FOREIGN KEY(property_code) REFERENCES procasa_properties(property_code)
            );
            CREATE INDEX IF NOT EXISTS idx_procasa_operation_state ON procasa_operations(operation,source_present);
            CREATE TABLE IF NOT EXISTS procasa_catalog_history(
                change_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                property_code TEXT NOT NULL, operation TEXT, changed_at TEXT NOT NULL,
                change_kind TEXT NOT NULL, before_json TEXT, after_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_procasa_history_code_time ON procasa_catalog_history(property_code,changed_at);
            CREATE TABLE IF NOT EXISTS procasa_sync_runs(
                run_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
                state TEXT NOT NULL, expected_count INTEGER, read_count INTEGER NOT NULL DEFAULT 0,
                new_properties INTEGER NOT NULL DEFAULT 0, updated_properties INTEGER NOT NULL DEFAULT 0,
                unchanged_properties INTEGER NOT NULL DEFAULT 0, removed_from_source INTEGER NOT NULL DEFAULT 0,
                conflicts INTEGER NOT NULL DEFAULT 0, new_operations INTEGER NOT NULL DEFAULT 0,
                updated_operations INTEGER NOT NULL DEFAULT 0, error_code TEXT
            );
            CREATE TABLE IF NOT EXISTS procasa_catalog_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
            INSERT OR IGNORE INTO procasa_catalog_meta(key,value) VALUES('schema_version','1');
        """)
        db.commit()
    # Additive media schema lives beside the existing catalog. It never changes
    # Prop360 rows and does not fetch images during catalog initialization.
    from chatbot.local_property_multimodal import LocalPropertyMediaStore
    LocalPropertyMediaStore(target)


def sync_documents(path: str | Path, documents: Iterable[dict], *,
                   expected_count: int | None = None, observed_at: str | None = None,
                   uf_conversion: dict | None = None) -> dict:
    """Apply a complete, unique source snapshot atomically to local SQLite."""
    rows = list(documents)
    codes = [str(x.get("codigo") or "").strip() for x in rows if isinstance(x, dict)]
    if len(codes) != len(rows) or any(not code for code in codes):
        raise ValueError("snapshot contains a missing code or non-document row")
    if len(codes) != len(set(codes)):
        raise ValueError("snapshot contains duplicate Prop360 property codes")
    if expected_count is not None and len(rows) != expected_count:
        raise ValueError("incomplete source snapshot; no catalog changes applied")
    full_scan = expected_count is not None
    now = observed_at or utcnow()
    normalized = [normalize_procasa_document(row, observed_at=now, uf_conversion=uf_conversion)
                  for row in rows]
    run_id = uuid.uuid4().hex
    target = Path(path)
    initialize_catalog(target)
    report = {"run_id": run_id, "state": "COMPLETED" if full_scan else "PARTIAL_RECONCILIATION",
              "read_count": len(rows),
              "new_properties": 0, "updated_properties": 0, "unchanged_properties": 0,
              "removed_from_source": 0, "conflicts": 0, "office_conflicts": 0,
              "availability_conflicts": 0, "price_conflicts": 0, "new_operations": 0,
              "updated_operations": 0, "operation_counts": {}, "availability_counts": {},
              "price_status_counts": {}, "office_counts": {}}
    with sqlite3.connect(target, timeout=30) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        existing = {x["property_code"]: dict(x) for x in db.execute(
            "SELECT property_code,source_present,content_hash,property_json FROM procasa_properties")}
        incoming_codes = set(codes)
        try:
            for prop, ops in normalized:
                code = prop["property_code"]
                old = existing.get(code)
                property_json = json.dumps(prop, ensure_ascii=False, sort_keys=True, allow_nan=False)
                if old is None:
                    report["new_properties"] += 1
                    db.execute("INSERT INTO procasa_properties(property_code,source_object_id,source_present,content_hash,property_json,first_seen_at,last_seen_at) VALUES(?,?,1,?,?,?,?)",
                               (code, prop["source_object_id"], prop["content_hash"], property_json, now, now))
                    db.execute("INSERT INTO procasa_catalog_history(run_id,property_code,changed_at,change_kind,after_json) VALUES(?,?,?,?,?)",
                               (run_id, code, now, "PROPERTY_ADDED", property_json))
                elif old["content_hash"] == prop["content_hash"] and old["source_present"] == 1:
                    report["unchanged_properties"] += 1
                    db.execute("UPDATE procasa_properties SET source_object_id=?,last_seen_at=?,source_present=1 WHERE property_code=?",
                               (prop["source_object_id"], now, code))
                else:
                    report["updated_properties"] += 1
                    db.execute("UPDATE procasa_properties SET source_object_id=?,source_present=1,content_hash=?,property_json=?,last_seen_at=? WHERE property_code=?",
                               (prop["source_object_id"], prop["content_hash"], property_json, now, code))
                    db.execute("INSERT INTO procasa_catalog_history(run_id,property_code,changed_at,change_kind,before_json,after_json) VALUES(?,?,?,?,?,?)",
                               (run_id, code, now, "PROPERTY_UPDATED", old["property_json"], property_json))
                if prop["procasa_office_conflict"]:
                    report["office_conflicts"] += 1
                if prop["availability_state"].startswith("CONFLICT"):
                    report["availability_conflicts"] += 1
                old_ops = {x["operation"]: dict(x) for x in db.execute(
                    "SELECT operation,source_present,content_hash,operation_json FROM procasa_operations WHERE property_code=?",
                    (code,))}
                new_operations = {item["operation"] for item in ops}
                for operation, old_op in old_ops.items():
                    if operation not in new_operations and old_op["source_present"]:
                        tombstone = {"operation": operation, "state": "NO_LONGER_IN_SOURCE",
                                     "observed_at": now, "history_preserved": True}
                        encoded = json.dumps(tombstone, sort_keys=True)
                        db.execute("UPDATE procasa_operations SET source_present=0,content_hash=?,operation_json=?,last_seen_at=? WHERE property_code=? AND operation=?",
                                   (hashlib.sha256(encoded.encode()).hexdigest(), encoded, now, code, operation))
                        db.execute("INSERT INTO procasa_catalog_history(run_id,property_code,operation,changed_at,change_kind,before_json,after_json) VALUES(?,?,?,?,?,?,?)",
                                   (run_id, code, operation, now, "OPERATION_REMOVED", old_op["operation_json"], encoded))
                for op in ops:
                    operation = op["operation"]
                    if op["price_status"] == "PRICE_CURRENCY_CONFLICT":
                        report["price_conflicts"] += 1
                    encoded = json.dumps(op, ensure_ascii=False, sort_keys=True, allow_nan=False)
                    digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
                    old_op = old_ops.get(operation)
                    if old_op is None:
                        report["new_operations"] += 1
                        db.execute("INSERT INTO procasa_operations(property_code,operation,source_present,content_hash,operation_json,first_seen_at,last_seen_at) VALUES(?,?,1,?,?,?,?)",
                                   (code, operation, digest, encoded, now, now))
                        db.execute("INSERT INTO procasa_catalog_history(run_id,property_code,operation,changed_at,change_kind,after_json) VALUES(?,?,?,?,?,?)",
                                   (run_id, code, operation, now, "OPERATION_ADDED", encoded))
                    elif old_op["content_hash"] == digest and old_op["source_present"] == 1:
                        db.execute("UPDATE procasa_operations SET last_seen_at=?,source_present=1 WHERE property_code=? AND operation=?",
                                   (now, code, operation))
                    else:
                        report["updated_operations"] += 1
                        db.execute("UPDATE procasa_operations SET source_present=1,content_hash=?,operation_json=?,last_seen_at=? WHERE property_code=? AND operation=?",
                                   (digest, encoded, now, code, operation))
                        db.execute("INSERT INTO procasa_catalog_history(run_id,property_code,operation,changed_at,change_kind,before_json,after_json) VALUES(?,?,?,?,?,?,?)",
                                   (run_id, code, operation, now, "OPERATION_UPDATED", old_op["operation_json"], encoded))
            # A source row is retired only after an exact, complete full scan.
            for code, old in existing.items():
                if full_scan and code not in incoming_codes and old["source_present"]:
                    prop = json.loads(old["property_json"])
                    prop["availability_state"] = "SOURCE_MISSING"
                    prop["availability_reason"] = "missing_after_complete_full_source_scan"
                    prop["published"] = False
                    encoded = json.dumps(prop, ensure_ascii=False, sort_keys=True, allow_nan=False)
                    db.execute("UPDATE procasa_properties SET source_present=0,property_json=?,last_seen_at=? WHERE property_code=?",
                               (encoded, now, code))
                    db.execute("UPDATE procasa_operations SET source_present=0 WHERE property_code=?", (code,))
                    db.execute("INSERT INTO procasa_catalog_history(run_id,property_code,changed_at,change_kind,before_json,after_json) VALUES(?,?,?,?,?,?)",
                               (run_id, code, now, "PROPERTY_MISSING_FROM_SOURCE", old["property_json"], encoded))
                    report["removed_from_source"] += 1
            report["conflicts"] = (report["office_conflicts"] + report["availability_conflicts"]
                                   + report["price_conflicts"])
            db.execute("INSERT INTO procasa_sync_runs(run_id,started_at,finished_at,state,expected_count,read_count,new_properties,updated_properties,unchanged_properties,removed_from_source,conflicts,new_operations,updated_operations) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (run_id, now, now, report["state"], expected_count,
                        report["read_count"], report["new_properties"], report["updated_properties"],
                        report["unchanged_properties"], report["removed_from_source"], report["conflicts"],
                        report["new_operations"], report["updated_operations"]))
            if full_scan:
                db.execute("INSERT OR REPLACE INTO procasa_catalog_meta(key,value) VALUES('last_successful_sync_at',?)", (now,))
                db.execute("INSERT OR REPLACE INTO procasa_catalog_meta(key,value) VALUES('last_successful_run_id',?)", (run_id,))
            db.execute("INSERT OR REPLACE INTO procasa_catalog_meta(key,value) VALUES('source',?)", (f"{DATABASE}.{COLLECTION}",))
            db.commit()
        except Exception:
            db.rollback()
            raise
        for row in db.execute("SELECT property_json FROM procasa_properties WHERE source_present=1"):
            prop = json.loads(row[0])
            report["availability_counts"][prop["availability_state"]] = report["availability_counts"].get(prop["availability_state"], 0) + 1
            report["office_counts"][prop["procasa_office_group"]] = report["office_counts"].get(prop["procasa_office_group"], 0) + 1
        for row in db.execute("SELECT operation_json FROM procasa_operations WHERE source_present=1"):
            op = json.loads(row[0])
            report["operation_counts"][op["operation"]] = report["operation_counts"].get(op["operation"], 0) + 1
            report["price_status_counts"][op["price_status"]] = report["price_status_counts"].get(op["price_status"], 0) + 1
        report["integrity_check"] = db.execute("PRAGMA integrity_check").fetchone()[0]
    return report


def search_rows(path: str | Path, *, uf_conversion: dict | None = None,
                source_max_age_days: int = DEFAULT_SOURCE_MAX_AGE_DAYS,
                now: datetime | None = None) -> list[dict]:
    """Materialize normalized rows for BGE/BM25; the source-of-truth stays SQLite."""
    if not isinstance(source_max_age_days, int) or not 1 <= source_max_age_days <= 3650:
        raise ValueError("source_max_age_days must be 1..3650")
    now = now or datetime.now(timezone.utc)
    target = Path(path)
    if not target.is_file():
        raise FileNotFoundError(target)
    with sqlite3.connect(target, timeout=30) as db:
        db.row_factory = sqlite3.Row
        tables = {record[0] for record in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        media_by_code = {}
        if {"procasa_property_images", "procasa_image_evidence"}.issubset(tables):
            image_rows = db.execute("SELECT image_id,property_code,position,original_url,final_url,source,source_attribute,"
                                    "http_status,validation_status,image_sha256,mime_type,width,height,size_bytes,analysis_status "
                                    "FROM procasa_property_images WHERE is_current=1 ORDER BY property_code,position,image_id").fetchall()
            image_by_id = {}
            for image in image_rows:
                if image[8] not in {"REFERENCE_ONLY", "FETCH_PENDING", "CONTENT_VALIDATED"}:
                    continue
                key = str(image[1])
                entry = {"image_id": image[0], "property_code": key,
                         "property_identity": f"procasa:{key}", "position": image[2],
                         "url": image[4] or image[3], "original_url": image[3],
                         "source": image[5], "source_attribute": image[6],
                         "http_status": image[7], "validation_status": image[8],
                         "image_sha256": image[9], "mime_type": image[10],
                         "width": image[11], "height": image[12], "size_bytes": image[13],
                         "analysis_status": image[14], "current": True,
                         "current_sha256": image[9]}
                media_by_code.setdefault(key, {"images": [], "captions": [], "evidence": []})["images"].append(entry)
                image_by_id[entry["image_id"]] = entry
            if "procasa_media_snapshots" in tables:
                latest_snapshots = db.execute("SELECT s.property_code,s.status,s.gallery_completeness,s.captured_at "
                                              "FROM procasa_media_snapshots s JOIN (SELECT property_code,MAX(captured_at) captured_at "
                                              "FROM procasa_media_snapshots GROUP BY property_code) x "
                                              "ON x.property_code=s.property_code AND x.captured_at=s.captured_at").fetchall()
                for code, media_state, completeness, captured_at in latest_snapshots:
                    media_by_code.setdefault(str(code), {"images": [], "captions": [], "evidence": []}).update(
                        {"gallery_status": media_state, "gallery_completeness": completeness,
                         "gallery_checked_at": captured_at})
            evidence_rows = db.execute("SELECT e.evidence_id,e.property_code,e.listing_key,e.property_identity,e.image_id,"
                                       "e.image_sha256,e.feature_key,e.value_json,e.observation,e.evidence_text,e.provenance,"
                                       "e.review_status,e.model_revision,e.prompt_version,e.schema_version,"
                                       "i.image_sha256,i.is_current FROM procasa_image_evidence e "
                                       "JOIN procasa_property_images i USING(image_id) "
                                       "WHERE i.is_current=1 AND e.image_sha256=i.image_sha256 "
                                       "ORDER BY e.property_code,e.feature_key,e.evidence_id").fetchall()
            for evidence in evidence_rows:
                code = str(evidence[1])
                media = media_by_code.setdefault(code, {"images": [], "captions": [], "evidence": []})
                if evidence[15] != evidence[5] or evidence[16] != 1:
                    continue
                if evidence[6] == "__caption__":
                    caption = {"text": evidence[8], "image_id": evidence[4],
                               "image_sha256": evidence[5], "current": True,
                               "current_sha256": evidence[15], "property_code": code,
                               "property_identity": evidence[3], "review_status": evidence[11]}
                    if evidence[8] and caption not in media["captions"]:
                        media["captions"].append(caption)
                    continue
                media["evidence"].append({"evidence_id": evidence[0], "property_code": code,
                                          "listing_key": evidence[2], "property_identity": evidence[3],
                                          "image_id": evidence[4], "image_sha256": evidence[5],
                                          "feature_key": evidence[6], "value": json.loads(evidence[7]),
                                          "observation": evidence[8], "evidence": evidence[9],
                                          "provenance": evidence[10], "review_status": evidence[11],
                                          "model_revision": evidence[12], "prompt_version": evidence[13],
                                          "schema_version": evidence[14], "current": True,
                                          "current_sha256": evidence[15]})
        output = []
        query = """SELECT p.property_json,o.operation_json
                   FROM procasa_properties p JOIN procasa_operations o USING(property_code)
                   WHERE p.source_present=1 AND o.source_present=1
                   ORDER BY p.property_code,o.operation"""
        for record in db.execute(query):
            prop, op = json.loads(record[0]), json.loads(record[1])
            source_updated = prop.get("source_updated_at") or op.get("source_updated_at")
            try:
                source_date = datetime.fromisoformat(str(source_updated).replace("Z", "+00:00"))
                if source_date.tzinfo is None:
                    source_date = None
            except (TypeError, ValueError):
                source_date = None
            source_age_days = ((now - source_date.astimezone(timezone.utc)).total_seconds() / 86400
                               if source_date else None)
            source_fresh = source_age_days is not None and 0 <= source_age_days <= source_max_age_days
            if (op["availability_state"] == "AVAILABLE_PER_PROP360"
                    and op["available_from_source"] and source_fresh):
                operational = "ACTIVE"
            elif op["availability_state"] == "NOT_AVAILABLE":
                operational = "NOT_AVAILABLE"
            else:
                operational = "PENDING"
            publication_flag = op.get("published_operation")
            publication_state = op.get("publication_state")
            if publication_state not in {"PUBLISHED", "NOT_PUBLISHED", "UNKNOWN"}:
                publication_state = ("PUBLISHED" if publication_flag is True else
                                     "NOT_PUBLISHED" if publication_flag is False else "UNKNOWN")
            item = {
                "listing_key": op["listing_key"], "property_code": prop["property_code"],
                "listing_identity": f"procasa:{prop['property_code']}:{op['operation']}",
                "source_type": "PROCASA", "source_portal": "procasa",
                "procasa_office_id": prop["procasa_office_id"],
                "procasa_office": prop["procasa_office"],
                "procasa_office_group": prop["procasa_office_group"],
                "procasa_office_evidence": prop["procasa_office_evidence"],
                "office": prop["procasa_office"],
                "operation": op["operation"], "property_type": prop["property_type"],
                "region": prop["region"], "commune": prop["commune"], "sector": prop["sector"],
                "title": op["title"] or prop["title"], "description": prop["description"],
                "canonical_url": op["canonical_url"], "alternate_urls": op["alternate_urls"],
                "photos": prop["photos"], "photos_state": prop.get("photos_state"),
                "property_media_source": prop.get("property_media_source"),
                "attributes": prop["attributes"],
                "features": _normalize_feature_map(prop["features"]), "price_currency": op["currency"],
                "price_clp": op["price_clp"], "price_uf": op["price_uf"],
                "price_valid": op["valid"], "price_status": op["price_status"],
                "price_conversion_date": op["price_conversion_date"],
                "price_conversion_uf_clp": op["price_conversion_uf_clp"],
                "price_conversion_source": op.get("price_conversion_source"),
                "published": publication_flag if isinstance(publication_flag, bool) else None,
                "publication_state": publication_state,
                "internal_availability_state": op.get("internal_availability_state", op["availability_state"]),
                "internal_available": op["available_from_source"],
                "operational_state": operational,
                "availability_state": op["availability_state"],
                "availability_reason": op["availability_reason"],
                "source_update_fresh": source_fresh,
                "source_update_age_days": round(source_age_days, 1) if source_age_days is not None else None,
                "source_max_age_days": source_max_age_days,
                "source_update_field": prop.get("source_update_field"),
                "last_price_verified_at": op["last_price_verified_at"],
                "last_availability_verified_at": op["last_availability_verified_at"],
                "source_updated_at": source_updated,
                "source_observed_at": prop["source_observed_at"],
            }
            media = media_by_code.get(str(prop["property_code"]), {})
            if media:
                known_urls = set(item["photos"] or [])
                for image in media.get("images", []):
                    image_url = image.get("url")
                    if image_url and image_url not in known_urls:
                        item["photos"].append(image_url)
                        known_urls.add(image_url)
                item["photo_gallery_status"] = media.get("gallery_status", "RECOVERED_LOCALLY")
                item["photo_gallery_completeness"] = media.get("gallery_completeness", "UNKNOWN")
                item["photo_gallery_checked_at"] = media.get("gallery_checked_at")
                item["image_captions"] = list(media.get("captions", []))
                item["image_evidence"] = [entry for entry in media.get("evidence", [])
                                           if not entry.get("listing_key")
                                           or entry.get("listing_key") in {item["listing_key"], f"procasa:{prop['property_code']}"}]
                item["property_images"] = media.get("images", [])
            if item["price_valid"] and isinstance(uf_conversion, dict):
                rate = _decimal(uf_conversion.get("rate"))
                rate_date = str(uf_conversion.get("date") or "")
                rate_source = str(uf_conversion.get("source") or "").strip()
                if rate and rate_date and rate_source:
                    item["price_conversion_uf_clp"] = float(rate)
                    item["price_conversion_date"] = rate_date
                    item["price_conversion_source"] = rate_source
                    if item["price_currency"] == "UF" and item["price_uf"] is not None:
                        item["price_clp"] = int(round(Decimal(str(item["price_uf"])) * rate))
                    elif item["price_currency"] == "CLP" and item["price_clp"] is not None:
                        item["price_uf"] = float(Decimal(str(item["price_clp"])) / rate)
            item["price_status"] = op["price_status"]
            output.append(item)
        return output


def catalog_stats(path: str | Path) -> dict:
    target = Path(path)
    if not target.is_file():
        return {"exists": False}
    with sqlite3.connect(target, timeout=30) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "procasa_properties" not in tables:
            return {"exists": True, "initialized": False}
        properties = [json.loads(row[0]) for row in db.execute("SELECT property_json FROM procasa_properties WHERE source_present=1")]
        operations = [json.loads(row[0]) for row in db.execute("SELECT operation_json FROM procasa_operations WHERE source_present=1")]
        meta = dict(db.execute("SELECT key,value FROM procasa_catalog_meta"))
        grouped = lambda items, fn: {key: sum(1 for item in items if fn(item) == key)
                                    for key in sorted({fn(item) for item in items})}
        return {
            "exists": True, "initialized": True,
            "properties": len(properties), "operation_rows": len(operations),
            "source": meta.get("source"),
            "offices": grouped(properties, lambda x: x["procasa_office_group"]),
            "availability": grouped(properties, lambda x: x["availability_state"]),
            "operations": grouped(operations, lambda x: x["operation"]),
            "prices": grouped(operations, lambda x: x["price_status"]),
            "with_region": sum(bool(x["region"]) for x in properties),
            "with_commune": sum(bool(x["commune"]) for x in properties),
            "with_sector": sum(bool(x["sector"]) for x in properties),
            "with_photos": sum(bool(x["photos"]) for x in properties),
            "catalog_image_references": (db.execute("SELECT COUNT(*) FROM procasa_property_images WHERE is_current=1").fetchone()[0]
                                         if "procasa_property_images" in tables else 0),
            "catalog_image_assets": (db.execute("SELECT COUNT(*) FROM procasa_image_assets").fetchone()[0]
                                     if "procasa_image_assets" in tables else 0),
            "image_evidence_rows": (db.execute("SELECT COUNT(*) FROM procasa_image_evidence").fetchone()[0]
                                    if "procasa_image_evidence" in tables else 0),
            "last_successful_sync_at": meta.get("last_successful_sync_at"),
            "source_update_max_age_days": DEFAULT_SOURCE_MAX_AGE_DAYS,
        }


def _require_read_only_role(client) -> None:
    status = client.admin.command({"connectionStatus": 1, "showPrivileges": True})
    privileges = status.get("authInfo", {}).get("authenticatedUserPrivileges", [])
    if not privileges:
        raise PermissionError("No se pudieron comprobar privilegios efectivos de MongoDB.")
    expected_resource = {"db": DATABASE, "collection": COLLECTION}
    has_find = False
    for privilege in privileges:
        resource = privilege.get("resource") or {}
        actions = set(privilege.get("actions") or [])
        if resource != expected_resource or not actions or not actions.issubset({"find"}):
            raise PermissionError(
                "La credencial debe tener únicamente `find` sobre "
                f"{DATABASE}.{COLLECTION}; se rechazó un permiso más amplio o de escritura."
            )
        has_find |= "find" in actions
    if not has_find:
        raise PermissionError(f"La credencial no tiene `find` en {DATABASE}.{COLLECTION}.")


def sync_from_mongo(path: str | Path, *, uri: str | None = None,
                    uf_conversion: dict | None = None) -> dict:
    """Read the complete source snapshot using a verified read-only role."""
    uri = uri if uri is not None else os.environ.get("MONGODB_READONLY_URI")
    if not uri:
        raise RuntimeError("MONGODB_READONLY_URI no está configurada; no se intentará usar MONGO_URI ni una cuenta con escritura.")
    from pymongo import MongoClient, ASCENDING
    from pymongo.read_preferences import ReadPreference
    client = MongoClient(uri, serverSelectionTimeoutMS=5000, connectTimeoutMS=5000,
                         read_preference=ReadPreference.SECONDARY_PREFERRED,
                         appname="procasa-local-search-readonly")
    try:
        client.admin.command("ping")
        _require_read_only_role(client)
        collection = client[DATABASE][COLLECTION]
        expected = collection.count_documents({})
        documents = list(collection.find({}, SOURCE_PROJECTION).sort("codigo", ASCENDING).batch_size(250))
        final_count = collection.count_documents({})
        if expected != final_count or len(documents) != expected:
            raise RuntimeError("La lectura completa cambió o quedó incompleta; SQLite no se actualizará.")
        return sync_documents(path, documents, expected_count=expected, observed_at=utcnow(),
                              uf_conversion=uf_conversion)
    finally:
        client.close()
