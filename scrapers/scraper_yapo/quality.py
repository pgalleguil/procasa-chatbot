"""Transparent record quality score; deliberately independent of owner probability."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse


QUALITY_SCORE_VERSION = "yapo-quality-v2"
QUALITY_SCORE_WEIGHTS = {"integrity": 30, "identity": 20, "availability": 20, "extraction": 30}


def _present(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict, tuple, set)):
        return bool(value)
    return True


def _positive_number(*values: Any) -> bool:
    for value in values:
        try:
            if float(str(value).replace(",", ".")) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _fresh_flashproxy_availability(record: dict[str, Any], now: datetime) -> bool:
    if str(record.get("availability_status") or "").upper() not in {"ACTIVO", "DESACTIVADO"}:
        return False
    if str(record.get("availability_source") or "").casefold() != "flashproxy":
        return False
    raw = str(record.get("availability_checked_at") or "").strip()
    if not raw:
        return False
    try:
        checked = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=timezone.utc)
    age_seconds = (now - checked.astimezone(timezone.utc)).total_seconds()
    return 0 <= age_seconds <= 48 * 60 * 60


def calculate_quality_score(record: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Return score, fixed category weights, and field evidence for one extracted record.

    The identity component measures captured publisher identity and evidence
    provenance. It never reads classifier state, confidence, or owner probability.
    """
    current = now or datetime.now(timezone.utc)
    classification = record.get("classification") if isinstance(record.get("classification"), dict) else {}
    if str(classification.get("state") or "").upper() == "AD_REMOVED":
        return {
            "quality_score": None,
            "quality_score_status": "excluded_ad_removed",
            "quality_score_version": QUALITY_SCORE_VERSION,
            "quality_score_components": {},
            "quality_score_weights": dict(QUALITY_SCORE_WEIGHTS),
            "quality_score_note": "Anuncio eliminado: no se puntúa calidad de ficha extraíble.",
        }
    if str(record.get("html_validation_status") or "").upper() in {"BLOCKED", "INVALID"} or record.get("needs_rescrape") is True:
        return {
            "quality_score": None,
            "quality_score_status": "excluded_technical_fetch_failure",
            "quality_score_version": QUALITY_SCORE_VERSION,
            "quality_score_components": {},
            "quality_score_weights": dict(QUALITY_SCORE_WEIGHTS),
            "quality_score_note": "Fallo técnico o HTML pendiente de reintento: no se puntúa como ficha extraída.",
        }

    url = str(record.get("canonical_url") or record.get("url") or "").strip()
    url_host = (urlparse(url).hostname or "").casefold()
    url_valid = url_host == "yapo.cl" or url_host.endswith(".yapo.cl")
    price_valid = _positive_number(record.get("price_value"), record.get("precio_original_num"), record.get("precio_clp")) and str(
        record.get("price_currency") or record.get("precio_moneda_original") or ""
    ).upper() in {"CLP", "UF", "CLF"}
    commune_evidence = record.get("details", {}).get("comuna_evidence") if isinstance(record.get("details"), dict) else {}
    commune_confirmed = isinstance(commune_evidence, dict) and commune_evidence.get("status") == "confirmed_detail"
    integrity_checks = {
        "listing_id": (4, _present(record.get("listing_id"))),
        "valid_yapo_link": (4, url_valid),
        "valid_price_and_currency": (8, price_valid),
        "property_type": (5, _present(record.get("tipo_propiedad") or record.get("property_type"))),
        "region": (4, _present(record.get("region")) and str(record.get("region")).upper() != "N/A"),
        "commune_confirmed_in_detail": (5, commune_confirmed),
    }

    description = str(record.get("description") or record.get("descripcion") or "").strip()
    images = record.get("images") or record.get("image_urls") or record.get("enlaces_fotos") or []
    surface_present = _positive_number(
        record.get("m2_totales"), record.get("m2_construidos"),
        record.get("superficie_total"), record.get("superficie_util"),
    )
    extraction_checks = {
        "title": (3, _present(record.get("title"))),
        "description": (6, bool(description)),
        "description_complete": (2, bool(description) and not bool(record.get("descripcion_is_truncated"))),
        "surface": (5, surface_present),
        "photographs": (4, bool(images)),
        "exact_address": (2, _present(record.get("direccion_exacta"))),
        "exact_publication_date": (5, bool(
            str(record.get("fecha_publicacion_status") or "").upper() == "EXACTA"
            and _present(record.get("fecha_publicacion"))
            and _present(record.get("fecha_publicacion_source"))
        )),
        "usable_contact_data": (3, bool(
            record.get("contact_data_available") or record.get("contact_phone_data_available")
            or record.get("contact_email_data_available") or record.get("contact_whatsapp_data_available")
            or record.get("contact_phone") or record.get("contact_email") or record.get("contact_whatsapp_url")
        )),
    }

    identity_present = any(_present(record.get(key)) for key in ("publicador_visible", "contact_name", "seller_jsonld_name"))
    details = record.get("details") if isinstance(record.get("details"), dict) else {}
    provenance = record.get("publisher_field_provenance") or details.get("publisher_field_provenance", {})
    identity_provenance = bool(provenance)
    identity_checks = {
        "publisher_identity_captured": (8, identity_present),
        "publisher_identity_has_provenance": (6, identity_provenance),
        "classification_reason_and_evidence": (6, bool(
            (classification.get("reason") or classification.get("classification_reason"))
            and (record.get("classification_evidence") or classification.get("evidence"))
        )),
    }
    availability_check = _fresh_flashproxy_availability(record, current)

    def component(checks: dict[str, tuple[int, bool]], maximum: int) -> dict[str, Any]:
        return {
            "score": sum(points for points, passed in checks.values() if passed),
            "max": maximum,
            "checks": {name: {"points": points, "passed": passed} for name, (points, passed) in checks.items()},
        }

    components = {
        "integrity": component(integrity_checks, QUALITY_SCORE_WEIGHTS["integrity"]),
        "identity": component(identity_checks, QUALITY_SCORE_WEIGHTS["identity"]),
        "availability": {
            "score": QUALITY_SCORE_WEIGHTS["availability"] if availability_check else 0,
            "max": QUALITY_SCORE_WEIGHTS["availability"],
            "checks": {
                "fresh_flashproxy_status": {
                    "points": QUALITY_SCORE_WEIGHTS["availability"],
                    "passed": availability_check,
                    "observed_status": record.get("availability_status") or "NO_VERIFICADO",
                    "source": record.get("availability_source") or "",
                    "checked_at": record.get("availability_checked_at") or "",
                }
            },
        },
        "extraction": component(extraction_checks, QUALITY_SCORE_WEIGHTS["extraction"]),
    }
    score = sum(int(value["score"]) for value in components.values())
    return {
        "quality_score": score,
        "quality_score_status": "scored",
        "quality_score_version": QUALITY_SCORE_VERSION,
        "quality_score_components": components,
        "quality_score_weights": dict(QUALITY_SCORE_WEIGHTS),
        "quality_score_note": "Puntaje documental v2: incluye fecha exacta de publicación dentro de extracción; no es probabilidad de propietario.",
    }
