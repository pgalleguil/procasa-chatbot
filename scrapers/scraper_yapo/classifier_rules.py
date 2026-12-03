from __future__ import annotations

import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from html import unescape
from functools import lru_cache
from typing import Any, Iterable

try:
    from .config import DATA_DIR
except ImportError:  # direct script execution
    from config import DATA_DIR


STRONG_PUBLISHER_FIELDS = (
    "publicador_visible",
    "contact_name",
    "contact_logo_alt",
    "seller_jsonld_name",
    "listing_advertiser",
    "contact_badges_text",
)
IDENTITY_FIELDS = frozenset({
    "publicador_visible", "contact_name", "contact_logo_alt",
    "listing_advertiser", "seller_jsonld_name",
})
_RULE_LOAD_ERRORS: dict[str, str] = {}
_GENERIC_SINGLE_TERM_ALIASES = frozenset({
    "nueva", "nuevo", "propiedad", "propiedades", "inmobiliaria", "inmobiliario",
    "corredora", "corredor", "corredores", "gestiones", "gestion", "inversiones",
    "servicios", "asesoria", "chile", "group", "grupo", "real", "property",
})

WEAK_CONTEXT_FIELDS = (
    "title",
    "description",
    "descripcion",
    "seller_text",
    "body_text",
    "seller_type",
)


@lru_cache(maxsize=1)
def load_rule_sets() -> dict[str, Any]:
    rule_files = {
        "known_broker_brands": ("known_broker_brands.json", "brands"),
        "hard_broker_terms": ("hard_broker_terms.json", "hard_broker_terms"),
        "company_shape_terms": ("company_shape_terms.json", "company_shape_terms"),
        "listing_removed_patterns": ("listing_removed_patterns.json", "patterns"),
        "search_terms": ("search_terms.json", "search_terms"),
        "owner_keywords": ("owner_keywords.json", "owner_terms"),
        "contextual_classification": ("contextual_classification.json", "rules"),
    }
    sets: dict[str, Any] = {}
    _RULE_LOAD_ERRORS.clear()
    for name, (filename, key) in rule_files.items():
        path = DATA_DIR / filename
        if not path.exists():
            sets[name] = []
            if name in {"known_broker_brands", "hard_broker_terms", "company_shape_terms", "contextual_classification"}:
                _RULE_LOAD_ERRORS[name] = "missing_file"
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            sets[name] = []
            if name in {"known_broker_brands", "hard_broker_terms", "company_shape_terms", "contextual_classification"}:
                _RULE_LOAD_ERRORS[name] = f"invalid_json:{type(exc).__name__}"
            continue
        if isinstance(data, dict):
            values = data.get(key, [])
            if name == "known_broker_brands":
                aliases = data.get("brand_aliases", {})
                sets["known_broker_brand_aliases"] = aliases if isinstance(aliases, dict) else {}
            if name == "contextual_classification":
                sets[name] = values if isinstance(values, dict) else {}
                if not sets[name]:
                    _RULE_LOAD_ERRORS[name] = "empty_rule_set"
                continue
        elif isinstance(data, list):
            values = data
        else:
            values = []
        if not isinstance(values, list):
            values = []
        sets[name] = [str(item) for item in values if str(item).strip()]
        if name in {"known_broker_brands", "hard_broker_terms", "company_shape_terms"} and not sets[name]:
            _RULE_LOAD_ERRORS[name] = "empty_rule_set"
        if name == "contextual_classification" and not sets.get(name):
            _RULE_LOAD_ERRORS[name] = "empty_rule_set"
    return sets


def validate_classification_rules(*, raise_on_error: bool = False) -> list[str]:
    """Checks the broker-detection rule sets actually loaded non-empty.

    Returns the list of critical sets that came back empty (or [] if OK).
    Previously a UTF-8 BOM in the JSON made every rule set load as [] silently,
    so brokers like RE/MAX were classified INCIERTO and could be assigned to the
    team. Every classification run must refuse to proceed when these are empty.
    """
    rs = load_rule_sets()
    issues = list(dict.fromkeys(
        [f"{name}:{reason}" for name, reason in _RULE_LOAD_ERRORS.items()]
        + [name for name in ("known_broker_brands", "hard_broker_terms", "company_shape_terms", "contextual_classification") if not rs.get(name)]
    ))
    if issues and raise_on_error:
        raise RuntimeError("Invalid broker classification rule sets: " + ", ".join(issues))
    return issues


@lru_cache(maxsize=4096)
def normalize_text(text: str) -> str:
    raw = str(text or "").strip().lower()
    raw = unicodedata.normalize("NFKD", raw)
    raw = "".join(ch for ch in raw if not unicodedata.combining(ch))
    raw = raw.replace("/", " ").replace("-", " ").replace("_", " ")
    raw = re.sub(r"[^a-z0-9+ ]+", " ", raw)
    raw = re.sub(r"\s+", " ", raw).strip()
    return raw


@lru_cache(maxsize=4096)
def _matchable(text: str) -> str:
    normalized = normalize_text(text)
    normalized = re.sub(r"\s+", "", normalized)
    return normalized


def _field_values(extracted: dict[str, Any], fields: Iterable[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for field in fields:
        value = extracted.get(field, "")
        if value is None:
            value = ""
        if isinstance(value, list):
            value = " ".join(str(item) for item in value)
        elif isinstance(value, dict):
            value = " ".join(f"{k} {v}" for k, v in value.items())
        values[field] = str(value)
    return values


def _all_text(extracted: dict[str, Any]) -> str:
    values = _field_values(extracted, STRONG_PUBLISHER_FIELDS + WEAK_CONTEXT_FIELDS)
    return normalize_text(" ".join(values.values()))


def _search_terms(text: str, terms: Iterable[str]) -> list[str]:
    hits: list[str] = []
    for term in terms:
        norm = normalize_text(term)
        if norm and norm in text:
            hits.append(term)
    return hits


def _evidence_from_fields(extracted: dict[str, Any], fields: Iterable[str], terms: Iterable[str]) -> list[str]:
    values = _field_values(extracted, fields)
    evidence: list[str] = []
    for field, value in values.items():
        text = _matchable(value)
        if not text:
            continue
        for term in terms:
            norm = _matchable(term)
            if not norm:
                continue
            if norm in text:
                evidence.append(f"{field}:{term}")
    return evidence


def _publisher_field_is_confirmed(extracted: dict[str, Any], field: str) -> bool:
    provenance = extracted.get("publisher_field_provenance") or {}
    item = provenance.get(field) if isinstance(provenance, dict) else None
    return bool(
        isinstance(item, dict)
        and item.get("status") == "confirmed"
        and item.get("relationship") == "publisher"
    )


def _publisher_field_source(extracted: dict[str, Any], field: str) -> str:
    provenance = extracted.get("publisher_field_provenance") or {}
    item = provenance.get(field) if isinstance(provenance, dict) else None
    return str(item.get("source") or "") if isinstance(item, dict) else ""


def _confirmed_identity_values(extracted: dict[str, Any]) -> dict[str, str]:
    return {
        field: value
        for field, value in _field_values(extracted, IDENTITY_FIELDS).items()
        if value.strip() and _publisher_field_is_confirmed(extracted, field)
    }


def _unverified_identity_values(extracted: dict[str, Any]) -> dict[str, str]:
    """Raw imported identity fields are candidates, never extraction-confirmed facts."""
    stored = extracted.get("unverified_publisher_fields") or {}
    if isinstance(stored, dict) and stored:
        return {str(k): str(v) for k, v in stored.items() if str(v or "").strip()}
    return {
        field: value for field, value in _field_values(extracted, IDENTITY_FIELDS).items()
        if value.strip() and not _publisher_field_is_confirmed(extracted, field)
    }


def _phrase_matches(value: str, phrase: str) -> bool:
    """Match complete normalized tokens, allowing spacing/punctuation variants."""
    value_text = normalize_text(value)
    phrase_tokens = normalize_text(phrase).split()
    if not value_text or not phrase_tokens:
        return False
    pattern = _flexible_phrase_pattern(phrase)
    return bool(pattern and pattern.search(value_text))


@lru_cache(maxsize=8192)
def _flexible_phrase_pattern(phrase: str) -> re.Pattern[str] | None:
    """Compile a case/accent-insensitive phrase matcher tolerant of spaces.

    Normalization already lowercases text and removes accents/punctuation.
    Optional whitespace between letters also catches logos such as
    ``I N M O B I L A N D`` without permitting the brand inside a longer word.
    """
    tokens = normalize_text(phrase).split()
    if not tokens:
        return None
    body = r"\s*".join(r"\s*".join(re.escape(char) for char in token) for token in tokens)
    return re.compile(r"(?<![a-z0-9])" + body + r"(?![a-z0-9])")


def _confirmed_identity_evidence(extracted: dict[str, Any], terms: Iterable[str]) -> list[str]:
    evidence = []
    for field, value in _confirmed_identity_values(extracted).items():
        for term in terms:
            if _phrase_matches(value, term):
                evidence.append(f"{field}:{term}")
    return evidence


def _surface_contains(value: str, phrase: str) -> bool:
    """Prefer an alias's visible spelling when recording match evidence."""
    source = unicodedata.normalize("NFKC", str(value or "")).casefold()
    target = unicodedata.normalize("NFKC", str(phrase or "")).casefold().strip()
    if not source or not target:
        return False
    body = r"\s+".join(re.escape(token) for token in re.split(r"\s+", target))
    return bool(re.search(r"(?<![a-z0-9])" + body + r"(?![a-z0-9])", source))


def is_removed_listing(extracted: dict[str, Any]) -> dict[str, Any] | None:
    status = str(extracted.get("html_validation_status", "") or extracted.get("validation_status", "")).upper()
    if status == "LISTING_REMOVED":
        return {
            "state": "AD_REMOVED",
            "confidence": 1.0,
            "reason": "HTML validation detected removed listing.",
            "evidence": [str(extracted.get("html_validation_reason", "listing_removed"))],
            "source": "html_validation",
        }
    return None


def known_broker_brand_in_strong_fields(extracted: dict[str, Any]) -> dict[str, Any] | None:
    validate_classification_rules(raise_on_error=True)
    rules = load_rule_sets()
    brands = rules["known_broker_brands"]
    aliases = rules.get("known_broker_brand_aliases") or {}
    evidence: list[str] = []
    confirmed = _confirmed_identity_values(extracted)
    for field, value in confirmed.items():
        compact_value = "".join(normalize_text(value).split())
        for brand in brands:
            variants = [brand, *(aliases.get(brand) or [])]
            # Avoid compiling/testing a regex for every one of the 1,200+
            # catalog entries on every listing. Compact containment is a fast
            # prefilter; the boundary-aware matcher remains the final check.
            possible = [
                variant for variant in variants
                if (compact_term := "".join(normalize_text(str(variant)).split()))
                and compact_term in compact_value
                and (
                    len(normalize_text(str(variant)).split()) > 1
                    or normalize_text(str(variant)) not in _GENERIC_SINGLE_TERM_ALIASES
                    and (normalize_text(value) == normalize_text(str(variant)) or len(compact_term) >= 4)
                )
            ]
            if not possible:
                continue
            surface_matches = [variant for variant in possible if _surface_contains(value, str(variant))]
            if surface_matches:
                possible = surface_matches
            for variant in possible:
                if _phrase_matches(value, str(variant)):
                    evidence.append(f"{field}:{brand}|matched_variant:{variant}")
    if not evidence:
        # Saved pilot exports contain names but no extraction provenance. A
        # catalog match is useful evidence, but cannot confirm the publisher.
        for field, value in _unverified_identity_values(extracted).items():
            compact_value = "".join(normalize_text(value).split())
            for brand in brands:
                for variant in [brand, *(aliases.get(brand) or [])]:
                    compact_term = "".join(normalize_text(str(variant)).split())
                    if compact_term and compact_term in compact_value and _phrase_matches(value, str(variant)):
                        evidence.append(f"{field}:{brand}|matched_variant:{variant}|unverified_saved_identity")
        if not evidence:
            return None
        return {
            "state": "CORREDOR_PROBABLE", "confidence": 0.82,
            "reason": "Nombre coincidente con el catálogo, pero la exportación guardada no acredita su extracción como identidad del publicador.",
            "evidence": evidence[:8], "source": "catalog_unverified_identity",
        }
    return {
        "state": "CORREDOR_SEGURO",
        "confidence": 0.99,
        "reason": "Known broker brand found in strong publisher fields.",
        "evidence": evidence[:8],
        "source": "rules_json",
    }


@lru_cache(maxsize=1)
def _verified_broker_candidate_profiles() -> dict[str, dict[str, Any]]:
    """Load manually verified profile evidence without promoting brands to the confirmed catalog."""
    path = DATA_DIR / "verified_broker_candidate_profiles.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    profiles = payload.get("profiles", []) if isinstance(payload, dict) else []
    return {
        str(item.get("seller_profile_id")): item
        for item in profiles if isinstance(item, dict) and item.get("seller_profile_id")
    }


def verified_broker_candidate_profile(extracted: dict[str, Any]) -> dict[str, Any] | None:
    """Classify only reviewed profile IDs as probable; confirmed brand catalog remains unchanged."""
    profile_id = str(extracted.get("seller_profile_id") or "").strip()
    candidate = _verified_broker_candidate_profiles().get(profile_id)
    if not candidate:
        return None
    if not _publisher_field_is_confirmed(extracted, "publicador_visible"):
        return None
    actual_name = normalize_text(str(extracted.get("publicador_visible") or ""))
    expected_name = normalize_text(str(candidate.get("display_name") or ""))
    if not actual_name or actual_name != expected_name:
        return None
    if not _publisher_field_is_confirmed(extracted, "seller_type") or normalize_text(str(extracted.get("seller_type") or "")) != "profesional":
        return None
    return {
        "state": "CORREDOR_PROBABLE", "confidence": 0.88,
        "reason": "Perfil comercial verificado por fuente externa y coincidente con identidad profesional extraída; marca pendiente de incorporación al catálogo confirmado.",
        "evidence": [
            f"verified_profile_id:{profile_id}",
            f"confirmed_publisher_identity:{candidate['display_name']}",
            "seller_type:PROFESIONAL",
            f"external_business_evidence:{candidate.get('evidence_source', '')}",
        ],
        "source": "verified_candidate_profile_not_confirmed_brand",
    }


def hard_broker_terms_in_strong_fields(extracted: dict[str, Any]) -> dict[str, Any] | None:
    validate_classification_rules(raise_on_error=True)
    terms = load_rule_sets()["hard_broker_terms"]
    evidence = _confirmed_identity_evidence(extracted, terms)
    if not evidence:
        evidence = [
            f"{field}:{term}|unverified_saved_identity"
            for field, value in _unverified_identity_values(extracted).items()
            for term in terms if _phrase_matches(value, term)
        ]
    for field, value in _field_values(extracted, STRONG_PUBLISHER_FIELDS).items():
        if re.match(r"^\s*corredor\s*[-–—:]\s*", value, re.I):
            suffix = "" if _publisher_field_is_confirmed(extracted, field) else "|unverified_saved_identity"
            evidence.append(f"{field}:publisher_role_prefix:corredor{suffix}")
    if not evidence:
        return None
    return {
        "state": "CORREDOR_PROBABLE",
        "confidence": 0.9,
        "reason": "Hard broker terms found in strong publisher fields.",
        "evidence": evidence[:8],
        "source": "rules_json" if _confirmed_identity_values(extracted) else "unverified_saved_identity",
    }


def detect_owner_signals(extracted: dict[str, Any]) -> list[str]:
    language = analyze_owner_language(extracted)
    return [
        str(item["fragment"])
        for item in language["owner_declarations"]
        if item.get("attribution") == "advertiser_declaration_candidate"
    ]


def _context_text(extracted: dict[str, Any]) -> str:
    # Yapo descriptions can contain HTML separators/entities in saved CSVs and
    # cached runs. Strip markup without shortening the source text so phrases
    # split by <br> remain visible to the contextual rules.
    values = []
    for key in ("title", "description", "descripcion"):
        value = unescape(str(extracted.get(key) or ""))
        values.append(re.sub(r"<[^>]*>", " ", value))
    return normalize_text(" ".join(values))


def _plain_text_with_offsets(value: Any) -> tuple[str, list[int]]:
    """Normalize markup/case/accents while retaining offsets into the full source text."""
    plain = re.sub(r"<[^>]*>", " ", unescape(str(value or "")))
    chars: list[str] = []
    offsets: list[int] = []
    for index, source_char in enumerate(plain):
        expanded = unicodedata.normalize("NFKD", source_char).casefold()
        for char in expanded:
            if unicodedata.combining(char):
                continue
            if char.isalnum():
                chars.append(char)
                offsets.append(index)
            elif chars and chars[-1] != " ":
                chars.append(" ")
                offsets.append(index)
    while chars and chars[-1] == " ":
        chars.pop()
        offsets.pop()
    return "".join(chars), offsets


_OWNER_DECLARATION_RULES = (
    ("OWNER_SUBJECT_SELLS", "owner_explicit", "ALTA", r"\b(?:(?:el|la|los|las|su|sus)\s+)?(?:propio\s+)?(?:dueno|duena|duenos|duenas|propietario|propietaria|propietarios|propietarias|titular|titulares)\s+(?:vende|venden|vendemos)\b"),
    ("OWNER_SALE_BY_OWNER", "owner_explicit", "ALTA", r"\b(?:vende|venden|vendemos|venta|se vende|vta)\s+(?:(?:directamente|directa|por|de|del|su|sus|el|la|los|las|legitimo|legitima|legitimos|legitimas)\s+){0,4}(?:propio\s+)?(?:dueno|duena|duenos|duenas|propietario|propietaria|propietarios|propietarias|titular|titulares)\b|\bpropiedad\s+(?:vendida|en venta)\s+(?:por|de)\s+(?:(?:su|el|la|sus|los|las)\s+)?(?:dueno|duena|propietario|propietaria|propietarios|duenos)\b|\b(?:casa|departamento|propiedad|vivienda|inmueble)\s+en venta\s+por\s+(?:(?:sus|su|el|la|los|las)\s+)?(?:duenos|dueno|duena|propietario|propietaria|propietarios)\b"),
    ("OWNER_SUBJECT_SELLS", "owner_explicit", "ALTA", r"\b(?:(?:el|la|los|las|su|sus)\s+)?(?:propio\s+)?(?:dueno|duena|duenos|duenas|propietario|propietaria|propietarios|propietarias|titular|titulares)\s+(?:directamente\s+)?(?:vende|venden|vendemos)\b"),
    ("OWNER_DIRECT_IDENTITY", "owner_explicit", "ALTA", r"\b(?:dueno|duena|duenos|duenas|propietario|propietaria|propietarios|propietarias)\s+directo(?:s)?\b|\bdirecto\s+(?:el\s+|la\s+|su\s+)?(?:dueno|duena|propietario|propietaria)\b"),
    ("OWNER_FIRST_PERSON_RENTS_OWN_HOME", "owner_first_person", "ALTA", r"\b(?:arriendo|arrendamos|alquilo|alquilamos|estoy arrendando|estamos arrendando|pongo en arriendo)\s+(?:mi|mis|nuestro|nuestra|nuestros|nuestras)\s+(?:propio\s+|propia\s+)?(?:casa|casas|departamento|departamentos|propiedad|propiedades|vivienda|viviendas|inmueble|inmuebles|terreno|terrenos)\b"),
    ("OWNER_FIRST_PERSON_IDENTITY", "owner_first_person", "ALTA", r"\b(?:soy|somos)\s+(?:(?:el|la|los|las)\s+)?(?:dueno|duena|duenos|duenas|propietario|propietaria|propietarios|propietarias|titular|copropietario|copropietaria)\b(?:\s+de\s+(?:(?:la|el|mi|esta|este|su)\s+)?(?:propiedad|casa|departamento|vivienda|inmueble|hogar|terreno|bien raiz))?"),
    ("OWNER_FIRST_PERSON_SELLS_OWN_HOME", "owner_first_person", "ALTA", r"\b(?:vendo|vendemos|estoy vendiendo|estamos vendiendo|me encuentro vendiendo|pongo en venta|pongo a la venta|ofrezco en venta)\s+(?:(?:mi|mis|nuestro|nuestra|nuestros|nuestras)\s+)(?:propio\s+|propia\s+)?(?:casa|casas|departamento|departamentos|propiedad|propiedades|vivienda|viviendas|inmueble|inmuebles|hogar|hogares|terreno|terrenos|bien raiz|bienes raices)\b"),
    ("OWNER_FIRST_PERSON_SELLS_OWN_HOME", "owner_first_person", "ALTA", r"\b(?:ofrezco|ofrecemos)\s+(?:(?:mi|mis|nuestro|nuestra|nuestros|nuestras)\s+)(?:propio\s+|propia\s+)?(?:casa|casas|departamento|departamentos|propiedad|propiedades|vivienda|viviendas|inmueble|inmuebles|hogar|hogares|terreno|terrenos)\s+en venta\b"),
    ("OWNER_FIRST_PERSON_SELF_REASON", "owner_first_person", "ALTA", r"\b(?:vendo|vendemos|estoy vendiendo|estamos vendiendo)\b.{0,70}\b(?:porque soy|por ser|al ser|x ser)\s+(?:(?:el|la)\s+)?(?:dueno|duena|propietario|propietaria)\b"),
    ("OWNER_ABBREVIATED_DIRECT_SALE", "owner_explicit", "ALTA", r"\b(?:vta|venta)\s+directa?\s+(?:por\s+)?(?:(?:el|la|su|sus)\s+)?(?:dueno|duena|duenos|duenas|propietario|propietaria|propietarios|propietarias)\b|\bvta\s+particular\b|\bventa\s+particular\s+sin\s+intermediarios\b|\btrato\s+dir\.?\s*(?:con\s+)?(?:el\s+|la\s+|su\s+)?(?:dueno|duena|propietario|propietaria)\b"),
    ("OWNER_HOME_IS_FOR_SALE", "owner_first_person", "ALTA", r"\b(?:mi|nuestra|nuestro)\s+(?:casa|propiedad|departamento|vivienda|inmueble|hogar)\s+(?:esta|se encuentra)\s+en venta\b"),
    ("OWNER_SIGNOFF_ATTESTS_OWNERSHIP", "owner_explicit", "ALTA", r"\b(?:atte\.?|atentamente)\s*(?:,|:|-)?\s*(?:su\s+)?(?:dueno|duena|propietario|propietaria)\b"),
    ("OWNER_SALE_BY_OWNER", "owner_explicit", "ALTA", r"\b(?:vende|venden|vendemos)\s+(?:(?:sus|los|las)\s+)?(?:propios?|propias?)\s+(?:duenos|duenas|propietarios|propietarias)\b"),
    ("OWNER_SALE_AS_PARTICULAR", "private_party_sale", "MEDIA", r"\b(?:venta|vta)\s+(?:de|por)\s+(?:(?:un|una)\s+)?particular\b|\bparticular\s+vende\b|\b(?:vende|venden|vendemos)\s+(?:directamente\s+)?(?:un\s+)?particular\b|\bsoy particular\b"),
)

_OWNER_SUPPORT_RULES = (
    ("NO_INTERMEDIARY", "no_intermediary", "MEDIA", r"\b(?:sin\s+(?:corredor(?:a|es)?|intermediarios?|intermediacion(?:\s+inmobiliaria)?|agentes inmobiliarios?|corretaje)|venta\s+sin\s+(?:corretaje|intermediacion(?:\s+inmobiliaria)?)|no\s+(?:hay|interviene|trabajo con|trabajamos con|acepto|aceptamos)\s+(?:corredor(?:a|es)?|intermediarios?)|corredores?\s+abstenerse|corredoras?\s+abstenerse|agencias?\s+abstenerse|inmobiliarias?\s+abstenerse|solo\s+particulares|solo\s+compradores directos|s\s*[/ ]\s*intermediarios?)\b"),
    ("NO_COMMISSION", "no_commission", "BAJA", r"\b(?:sin\s+comision(?:es)?(?:\s+(?:de|para)\s+(?:el\s+)?(?:comprador|corretaje|corredor(?:a)?|intermediacion|inmobiliaria))?|sin\s+honorarios(?:\s+de corretaje|\s+de intermediacion)?|no\s+(?:se\s+)?(?:paga|pagan|pagamos|cobramos|hay|existe|se cobran)\s+(?:la\s+)?comision(?:es)?|libre\s+de\s+comision(?:es)?|comision\s+cero|0\s*por\s*ciento\s+de comision|0\s*%\s+de comision)\b|\bs\s*[/ ]\s*comision(?:es)?\b"),
    ("DIRECT_DEAL_NEUTRAL", "direct_deal", "BAJA", r"\b(?:trato directo|venta directa|compra directa|directamente con el propietario|sin intermediacion de terceros)\b"),
    ("DIRECT_OWNER_CONTACT", "direct_deal", "MEDIA", r"\b(?:trato|contacto|negociacion|venta)\s+direct(?:o|a)(?:mente)?\s+(?:con\s+)?(?:(?:el|la|su|sus)\s+)?(?:dueno|duena|propietario|propietaria|propietarios|duenos)\b|\b(?:directamente|directo)\s+(?:con\s+)?(?:el\s+|la\s+|su\s+)?(?:dueno|duena|propietario|propietaria)\b"),
)

_OWNER_FAMILY_RULES = (
    # Treat only explicit agency/representation as an identity conflict.
    # Marketing copy such as "casa familiar" or "ideal para una familia"
    # says who the property suits, not who owns or publishes it.
    ("EXPLICIT_FAMILY_REPRESENTATION", "family_or_representative", "MEDIA", r"\b(?:represento\s+(?:a\s+|al\s+)?(?:mi\s+)?(?:madre|padre|padres|familiar|propietario|dueno)|representamos\s+(?:a\s+|a\s+los\s+|a\s+las\s+|a\s+el\s+|al\s+|a\s+la\s+)?(?:propietarios|duenos|padres|dueno|duena|propietario|propietaria)|(?:soy|somos|actuo|actuamos)\s+(?:el\s+)?representante\s+(?:de|legal\s+de)|en\s+representacion\s+de|por\s+encargo\s+de|como\s+(?:apoderado|apoderada|mandatario|mandataria)\s+de)\b|\b(?:vendo|vendemos|estoy\s+vendiendo|estamos\s+vendiendo)\s+(?:la\s+)?(?:casa|propiedad|vivienda|inmueble)\s+de\s+(?:mis\s+padres|mi\s+(?:madre|padre)|los\s+padres)\b|\b(?:copropietario|copropietaria|copropietarios|copropietarias)\s+(?:de|junto\s+a)\b"),
)

_OWNER_NEGATION_RULES = (
    ("OWNER_IDENTITY_NEGATED", r"\b(?:no soy|no somos|no es|no era|no fue)\s+(?:(?:el|la|un|una|los|las)\s+)?(?:dueno|duena|duenos|duenas|propietario|propietaria|propietarios|propietarias|titular|titulares)\b"),
    ("OWNER_LOOKUP_NOT_SELLER", r"\b(?:busco|buscamos|se busca|solo)\s+(?:un\s+)?(?:dueno|duena|propietario|propietaria|propietarios)\b|\bbusco\s+(?:una\s+)?casa\s+de\s+(?:un\s+)?propietario\b|\bsolo propietarios?\s*,?\s*contactar\b"),
    ("OWNER_DOES_NOT_SELL_DIRECTLY", r"\b(?:el|la|su)?\s*(?:dueno|duena|propietario|propietaria)\s+no\s+vende\s+directamente\b"),
)

_OWNER_THIRD_PARTY_RULES = (
    ("OWNER_MENTION_THIRD_PARTY", r"\b(?:el|la|su|sus|nuestro|nuestros|mi|mis)\s+(?:dueno|duena|propietario|propietaria)\s+(?:acepta ofertas|autoriza|entrega|paga|acepta corredores?)\b"),
    ("BROKER_REPRESENTS_OWNER", r"\b(?:nuestro cliente es|gestionamos la venta para|representamos al?|asesoramos al?|tramitamos venta directa con|contactamos al?|trabajamos con|propiedad captada directamente del?|tenemos mandato del?|comision a cargo del?|vende por cuenta del?)\s+(?:el\s+|la\s+)?(?:dueno|duena|propietario|propietaria)\b"),
    ("BROKER_SELLS_OWNER_PROPERTY", r"\b(?:corredora|corredor|inmobiliaria|agencia)\s+encargada\s+de\s+vender\b|\bvendemos\s+(?:la\s+)?(?:casa|propiedad)\s+de\s+(?:un\s+)?(?:propietario|dueno)\b|\bagendamos visitas?\s+directamente con\s+(?:los\s+)?(?:duenos|propietarios)\b"),
)


def _find_language_evidence(extracted: dict[str, Any], rules: Iterable[tuple[str, str, str, str]]) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    seen_sources: set[tuple[str, str]] = set()
    for field in ("title", "description", "descripcion"):
        raw = extracted.get(field)
        if not raw:
            continue
        source_identity = (field if field == "title" else "description", str(raw))
        if source_identity in seen_sources:
            continue
        seen_sources.add(source_identity)
        plain = re.sub(r"<[^>]*>", " ", unescape(str(raw)))
        normalized, offsets = _plain_text_with_offsets(raw)
        for rule_id, family, strength, pattern in rules:
            for match in re.finditer(pattern, normalized):
                if not offsets or match.start() >= len(offsets) or match.end() <= 0:
                    continue
                start, end = offsets[match.start()], offsets[match.end() - 1] + 1
                sentence_start = max((plain.rfind(mark, 0, start) + 1 for mark in (".", "!", "?", ";", "\n", "\r")), default=0)
                sentence_ends = [plain.find(mark, end) for mark in (".", "!", "?", ";", "\n", "\r")]
                sentence_end = min((pos for pos in sentence_ends if pos >= 0), default=len(plain))
                context = plain[sentence_start:sentence_end]
                evidence.append({
                    "rule_id": rule_id, "family": family, "field": field,
                    "fragment": plain[start:end].strip(), "strength": strength,
                    "position_start": start, "position_end": end,
                    "context": context.strip(),
                })
    dedup: dict[tuple[Any, ...], dict[str, Any]] = {}
    for item in evidence:
        dedup[(item["rule_id"], item["field"], item["position_start"], item["fragment"].casefold())] = item
    return list(dedup.values())


def analyze_owner_language(extracted: dict[str, Any]) -> dict[str, Any]:
    declarations = _find_language_evidence(extracted, _OWNER_DECLARATION_RULES)
    support = _find_language_evidence(extracted, _OWNER_SUPPORT_RULES)
    family = _find_language_evidence(extracted, _OWNER_FAMILY_RULES)
    negations = _find_language_evidence(extracted, tuple((rule, "owner_negation", "MEDIA", pattern) for rule, pattern in _OWNER_NEGATION_RULES))
    third_party = _find_language_evidence(extracted, tuple((rule, "third_party_reference", "MEDIA", pattern) for rule, pattern in _OWNER_THIRD_PARTY_RULES))
    for item in declarations:
        normalized_context = normalize_text(item["context"])
        if any(normalize_text(other["context"]) == normalized_context for other in (*negations, *third_party)):
            item["attribution"] = "negated_or_third_party"
            item["related_rule_ids"] = [other["rule_id"] for other in (*negations, *third_party) if normalize_text(other["context"]) == normalized_context]
        else:
            item["attribution"] = "advertiser_declaration_candidate"
            item["related_rule_ids"] = []
    return {
        "owner_declarations": declarations,
        "owner_support_signals": support,
        "family_or_representative_signals": family,
        "owner_negations": negations,
        "owner_third_party_mentions": third_party,
    }


def _description_business_signature(extracted: dict[str, Any]) -> list[str]:
    """Find an advertiser identifying its real-estate business in the ad text.

    A broker can publish under an individual's account name while signing the
    description with a company brand. Require both a business designation and
    a first-party business verb, plus an explicit service/commercial cue; a
    passing mention of an agency or a nearby property is not enough.
    """
    segments = []
    for key in ("title", "description", "descripcion"):
        source_text = unescape(str(extracted.get(key) or ""))
        source_text = re.sub(r"<[^>]*>", " ", source_text)
        segments.extend(re.split(r"(?<=[.!?;])\s+|[\r\n]+", source_text))
    company_statement = re.compile(
        r"\b(?P<identity>(?:[a-z0-9&+]+\s+){0,3}"
        r"(?:propiedades|inmobiliaria|inmobiliario|corredora|corretaje))\s+"
        r"(?P<verb>actua|actuamos|ofrece|ofrecemos|brinda|brindamos|"
        r"asesora|asesoramos|trabaja|trabajamos)\b"
    )
    service_cue = re.compile(
        r"\b(profesionalismo|etica|asesoria|asesoramiento|corretaje|"
        r"honorarios|servicio(?:s)? de calidad|operacion(?:es)? inmobiliaria(?:s)?|"
        r"para la venta|en venta|comercializacion inmobiliaria)\b"
    )
    business_verb = re.compile(
        r"^(?:actua|actuamos|ofrece|ofrecemos|brinda|brindamos|asesora|"
        r"asesoramos|gestiona|gestionamos|administra|administramos|"
        r"entrega|entregamos|presta|prestamos)$"
    )
    known_brands = _known_brand_compact_index()
    evidence = []
    for segment in segments:
        text = normalize_text(segment)
        for match in company_statement.finditer(text):
            # Signatures and listing headers identify the advertiser near the
            # start of a sentence. Later mentions can describe a third party.
            if len(text[:match.start()].split()) > 4:
                continue
            cue = service_cue.search(text[match.start():match.start() + 260])
            if cue:
                evidence.append(
                    f"description_business_signature:{match.group('identity')} "
                    f"{match.group('verb')}|{cue.group(1)}"
                )
        tokens = text.split()
        for start in range(min(5, len(tokens))):
            for end in range(start + 1, min(len(tokens), start + 13) + 1):
                canonical = known_brands.get("".join(tokens[start:end]))
                if not canonical:
                    continue
                verb_index = end
                while verb_index < len(tokens) and tokens[verb_index] in {
                    "chile", "propiedades", "inmobiliaria", "corretaje", "servicios"
                } and verb_index < end + 3:
                    verb_index += 1
                if verb_index >= len(tokens) or not business_verb.fullmatch(tokens[verb_index]):
                    continue
                cue = service_cue.search(" ".join(tokens[verb_index:verb_index + 35]))
                if cue:
                    evidence.append(
                        f"description_known_brand_signature:{canonical}|"
                        f"{tokens[verb_index]}|{cue.group(1)}"
                    )
    for item in _description_commercial_closing_signatures(extracted):
        evidence.append(
            "description_commercial_closing_signature:"
            f"{item['brand']}|{item['contact']}|{item['channel']}|"
            f"publisher_field={item['matched_publisher_field']}"
        )
    return list(dict.fromkeys(evidence))[:8]


def _publisher_name_matches(publisher_candidate: str, confirmed_name: str) -> bool:
    """Match a short Yapo account name to the named contact in a signature."""
    candidate = normalize_text(publisher_candidate).split()
    confirmed = normalize_text(confirmed_name).split()
    if len(candidate) < 2 or len(confirmed) < 2:
        return False
    candidate_set = set(candidate)
    confirmed_set = set(confirmed)
    if candidate_set <= confirmed_set or confirmed_set <= candidate_set:
        return True
    # Yapo account names sometimes omit middle names. First + last is enough
    # only when both are distinctive tokens and the match comes from a field
    # whose provenance already ties it to the publisher.
    return candidate[0] == confirmed[0] and candidate[-1] == confirmed[-1]


def _confirmed_publisher_name_match(extracted: dict[str, Any], name: str) -> str:
    # Only personal/account-name fields can attribute the signature's contact.
    # A logo alt or advertiser label may itself be a brand and is not a named person.
    for field in ("publicador_visible", "contact_name", "seller_jsonld_name"):
        value = str(extracted.get(field) or "").strip()
        if value and _publisher_field_is_confirmed(extracted, field) and _publisher_name_matches(name, value):
            return field
    return ""


def _description_commercial_closing_signatures(extracted: dict[str, Any]) -> list[dict[str, str]]:
    """Recognize a first-party commercial footer linked to the confirmed Yapo publisher.

    The three-segment pattern is intentionally narrow: a named real-estate
    business, a person matching the extracted publisher identity, and a
    contact channel at the end of the full description.
    """
    raw_description = max(
        (str(extracted.get(key) or "") for key in ("description", "descripcion")),
        key=len,
        default="",
    )
    if not raw_description.strip():
        return []
    raw_description = unescape(raw_description)
    raw_description = re.sub(r"<\s*br\s*/?\s*>", "\n", raw_description, flags=re.I)
    raw_description = re.sub(r"</\s*(?:p|div|li|section)\s*>", "\n", raw_description, flags=re.I)
    raw_description = re.sub(r"<[^>]*>", " ", raw_description)
    raw_description = re.sub(r"[\t\f\v ]+", " ", raw_description).strip()

    separators = re.compile(r"(?:\r?\n+|[·•●▪∙⋅|]|\s+[—–]\s+|\s+-\s+|\s+\.\s+)")
    parts = [re.sub(r"^[\s.,;:!?]+|[\s.,;:!?]+$", "", part).strip() for part in separators.split(raw_description)]
    parts = [part for part in parts if part]
    if len(parts) < 3:
        return []
    first_segment, second_segment, channel = parts[-3:]
    marker_pattern = re.compile(r"\b(?:propiedades|inmobiliaria|inmobiliario|corredoras?|corretaje|bienes\s+raices|real\s+estate)\b")
    first_marker = marker_pattern.search(normalize_text(first_segment))
    second_marker = marker_pattern.search(normalize_text(second_segment))
    if first_marker:
        brand, contact_segment = first_segment, second_segment
        fragment_segments = (first_segment, second_segment, channel)
    elif second_marker:
        # Some agents sign in the reverse order: "Alejandro Silva · Buena
        # Gestión Propiedades · WhatsApp". A short contact instruction can
        # precede the name in the same final segment, so match only its suffix.
        brand, contact_segment = second_segment, first_segment
        fragment_segments = (first_segment, second_segment, channel)
    else:
        return []

    brand_norm = normalize_text(brand)
    tokens = brand_norm.split()
    marker = marker_pattern.search(brand_norm)
    if not marker:
        return []
    brand_name_tokens = brand_norm[:marker.start()].split()
    if not any(len(token) >= 2 and token not in {"de", "del", "la", "las", "los", "y", "el"} for token in brand_name_tokens):
        # A bare "Propiedades" or a personal name followed by that generic
        # word is not a commercial brand signature.
        return []
    if not tokens or not re.search(r"\b(?:whatsapp(?:\s+business)?|telefono|celular|fono|email|correo|instagram|llamar)\b", normalize_text(channel)):
        return []
    raw_name_tokens = re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ][A-Za-zÁÉÍÓÚÜÑáéíóúüñ'-]*", contact_segment)
    contact = ""
    matched_field = ""
    for length in range(2, min(6, len(raw_name_tokens)) + 1):
        candidate = " ".join(raw_name_tokens[-length:])
        field = _confirmed_publisher_name_match(extracted, candidate)
        if field:
            contact, matched_field = candidate, field
            break
    if not contact or not matched_field:
        return []
    return [{
        "brand": brand,
        "contact": contact,
        "channel": channel,
        "matched_publisher_field": matched_field,
        "fragment": " · ".join(fragment_segments),
    }]


def _publisher_more_ads_evidence(extracted: dict[str, Any]) -> list[dict[str, Any]]:
    """Return corroborating activity only for a carousel linked to this publisher."""
    section = extracted.get("publisher_more_ads") or {}
    if not isinstance(section, dict) or section.get("status") != "extracted":
        return []
    publisher_name = str(section.get("publisher_name") or "").strip()
    # A seller rail is a first-party, explicitly named page section.
    # The personal-signature matcher requires at least two words and
    # incorrectly rejects exact single-token brands and account names.
    # Match the whole normalized value, not a substring or fuzzy surname.
    # Keep the stricter signature rule unchanged for description evidence.
    matched_field = ""
    rail_name = normalize_text(publisher_name).strip()
    if rail_name:
        for field in ("publicador_visible", "contact_name", "seller_jsonld_name", "seller_name"):
            value = str(extracted.get(field) or "").strip()
            if not value or not _publisher_field_is_confirmed(extracted, field):
                continue
            if normalize_text(value).strip() == rail_name:
                matched_field = field
                break
    if not matched_field:
        return []
    profile_id = str(section.get("publisher_profile_id") or "").strip()
    current_profile_id = str(extracted.get("seller_profile_id") or "").strip()
    if profile_id and current_profile_id and profile_id != current_profile_id:
        return []
    current_listing_id = str(extracted.get("listing_id") or "").strip()
    ids = list(dict.fromkeys(
        str(value).strip() for value in section.get("listing_ids", [])
        if str(value).strip().isdigit() and str(value).strip() != current_listing_id
    ))
    if not ids:
        return []
    return [{
        "evidence_id": "PUBLISHER_MORE_ADS_ACTIVITY:publisher_more_ads",
        "rule_id": "PUBLISHER_MORE_ADS_ACTIVITY",
        "family": "publisher_linked_listing_activity",
        "field": "publisher_more_ads",
        "fragment": (
            f"Más anuncios de {publisher_name}; {len(ids)} IDs distintos: "
            + ", ".join(ids[:12])
        ),
        "strength": "MEDIA",
        "position_start": None,
        "position_end": None,
        "provenance": str(section.get("source") or "yapo_detail_html:more_ads_heading"),
        "matched_publisher_field": matched_field,
        "publisher_profile_id": profile_id or current_profile_id,
        "listing_ids": ids,
    }]


def _fresh_exact_profile_context(extracted: dict[str, Any]) -> dict[str, Any] | None:
    profile = extracted.get("publisher_profile_context") or {}
    profile_id = str(extracted.get("seller_profile_id") or "").strip()
    if (not isinstance(profile, dict) or not profile_id
            or str(profile.get("seller_profile_id") or "") != profile_id
            or profile.get("status") != "OBSERVED"
            or profile.get("enumeration_scope") != "exact_seller_profile_page"):
        return None
    observed_at = str(profile.get("profile_observed_at") or "").strip()
    try:
        observed = datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
        if observed.tzinfo is None:
            observed = observed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    now = datetime.now(timezone.utc)
    observed = observed.astimezone(timezone.utc)
    if observed > now + timedelta(minutes=5) or observed < now - timedelta(days=30):
        return None
    return profile


def _profile_listing_facts(extracted: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], list[list[str]]]:
    """Normalize exact-profile cards and collapse only conservative exact duplicates."""
    profile = _fresh_exact_profile_context(extracted)
    current_id = str(extracted.get("listing_id") or "").strip()
    if profile is None or not current_id:
        return {}, []
    by_id: dict[str, dict[str, Any]] = {}
    for item in profile.get("observed_listings") or []:
        if not isinstance(item, dict):
            continue
        ad_id = str(item.get("listing_id") or "").strip()
        title = normalize_text(str(item.get("title") or "")).strip()
        location = normalize_text(str(item.get("comuna") or "")).strip()
        if ad_id.isdigit() and title and location:
            by_id.setdefault(ad_id, {
                "listing_id": ad_id,
                "title": title,
                "comuna": location,
                "operation": normalize_text(str(item.get("operation") or "")).strip(),
                "property_type": normalize_text(str(item.get("property_type") or "")).strip(),
                "commercial_text_cues": sorted({normalize_text(str(cue)) for cue in item.get("commercial_text_cues") or [] if cue}),
                "owner_declaration_cues": sorted({str(cue) for cue in item.get("owner_declaration_cues") or [] if cue}),
            })
    if current_id not in by_id:
        return {}, []

    grouped: dict[tuple[str, str, str, str], list[str]] = {}
    for ad_id, item in by_id.items():
        fingerprint = (
            item["title"], item["comuna"], item["operation"], item["property_type"],
        )
        grouped.setdefault(fingerprint, []).append(ad_id)
    duplicate_groups = [sorted(ids) for ids in grouped.values() if len(set(ids)) > 1]
    return by_id, duplicate_groups


def _diverse_profile_property_evidence(extracted: dict[str, Any]) -> list[dict[str, Any]]:
    """Corroborate probable brokerage from diverse cards on the exact seller profile.

    Raw ad count is not property count. Exact same-title cards at the same
    location, operation and type are collapsed before diversity is measured.
    The signal remains medium strength, requires review, and never proves a
    brokerage identity or live availability by itself.
    """
    profile = _fresh_exact_profile_context(extracted)
    if profile is None:
        return []
    by_id, duplicate_groups = _profile_listing_facts(extracted)
    if not by_id:
        return []
    unique_cards: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for item in by_id.values():
        key = (item["title"], item["comuna"], item["operation"], item["property_type"])
        unique_cards.setdefault(key, item)
    cards = list(unique_cards.values())
    titles = {item["title"] for item in cards}
    locations = {item["comuna"] for item in cards}
    operations = {item["operation"] for item in cards if item["operation"]}
    property_types = {item["property_type"] for item in cards if item["property_type"] and item["property_type"] != "desconocido"}
    if len(cards) < 3 or len(titles) < 3 or len(locations) < 2:
        return []
    profile_id = str(extracted.get("seller_profile_id") or "").strip()
    return [{
        "evidence_id": f"PROFILE_DIVERSE_PROPERTY_ADS:{profile_id}",
        "rule_id": "PROFILE_DIVERSE_PROPERTY_ADS",
        "family": "publisher_linked_listing_activity",
        "field": "publisher_profile_context",
        "fragment": (
            f"Perfil Yapo exacto: {len(by_id)} anuncios observados, "
            f"{len(cards)} publicaciones distintas tras colapsar {sum(len(group) - 1 for group in duplicate_groups)} "
            f"duplicados exactos, {len(locations)} comunas, {len(operations)} operaciones y "
            f"{len(property_types)} tipos de inmueble; no acredita cartera profesional ni disponibilidad actual."
        ),
        "strength": "MEDIA",
        "position_start": None, "position_end": None,
        "provenance": "exact_seller_profile_page",
        "publisher_profile_id": profile_id,
        "listing_ids": sorted(by_id),
        "distinct_property_candidate_count": len(cards),
        "potential_exact_duplicate_groups": duplicate_groups,
        "observed_communes": sorted(locations),
        "observed_operations": sorted(operations),
        "observed_property_types": sorted(property_types),
        "profile_enumeration_complete": bool(profile.get("profile_enumeration_complete")),
    }]


def _profile_repeated_brokerage_cue_evidence(extracted: dict[str, Any]) -> list[dict[str, Any]]:
    """Use brokerage text in multiple exact-profile ads as probable-only evidence."""
    by_id, duplicate_groups = _profile_listing_facts(extracted)
    if not by_id:
        return []
    duplicate_ids = {listing_id for group in duplicate_groups for listing_id in group}
    seen_cards: set[tuple[str, str, str, str]] = set()
    attributed_cards: list[dict[str, Any]] = []
    strong_terms = {"corretaje", "corredor", "corredora", "inmobiliaria"}
    all_cues: set[str] = set()
    for ad_id, item in by_id.items():
        key = (item["title"], item["comuna"], item["operation"], item["property_type"])
        if key in seen_cards:
            continue
        seen_cards.add(key)
        cues = {normalize_text(cue) for cue in item.get("commercial_text_cues") or []}
        all_cues.update(cues)
        if cues & strong_terms:
            attributed_cards.append(item)
    # Exact duplicate cards do not count as independent corroboration.
    independent_cue_ids = {item["listing_id"] for item in attributed_cards if item["listing_id"] not in duplicate_ids}
    if len(independent_cue_ids) < 2:
        return []
    profile_id = str(extracted.get("seller_profile_id") or "").strip()
    return [{
        "evidence_id": f"PROFILE_REPEATED_BROKERAGE_CUES:{profile_id}",
        "rule_id": "PROFILE_REPEATED_BROKERAGE_CUES",
        "family": "publisher_linked_commercial_activity",
        "field": "publisher_profile_context",
        "fragment": f"En al menos dos publicaciones distintas del perfil exacto aparecen señales inmobiliarias: {', '.join(sorted(all_cues & strong_terms))}.",
        "strength": "MEDIA",
        "position_start": None,
        "position_end": None,
        "provenance": "exact_seller_profile_page_listing_cards",
        "publisher_profile_id": profile_id,
        "listing_ids": sorted(independent_cue_ids),
        "profile_enumeration_complete": bool((_fresh_exact_profile_context(extracted) or {}).get("profile_enumeration_complete")),
    }]


def _charged_brokerage_fee_evidence(extracted: dict[str, Any]) -> list[dict[str, Any]]:
    """Find positive brokerage-fee language without treating fee-free ads as fees."""
    patterns = (
        ("BROKERAGE_FEE_CHARGED", "commercial_activity", "MEDIA", r"\b(?:(?:comision(?:es)?|honorarios?)\b.{0,55}\b(?:corretaje|corredor(?:a)?|intermediacion)\b|(?:corretaje|corredor(?:a)?|intermediacion)\b.{0,55}\b(?:comision(?:es)?|honorarios?)\b|(?:comision(?:es)?|honorarios?)\b.{0,30}\b\d+(?:[.,]\d+)?\s*%|\d+(?:[.,]\d+)?\s*%\s*(?:\+\s*iva\s*)?(?:mas\s+iva\s*)?(?:de\s+)?(?:comision(?:es)?|honorarios?)(?:\s+de\s+(?:corretaje|corredor(?:a)?))?)\b"),
        ("BROKERAGE_FEE_AFFECTS_SALE", "commercial_activity", "MEDIA", r"\b(?:venta|operacion)\s+(?:esta\s+)?afecta\s+a\s+(?:una\s+)?comision\s+(?:del?\s+)?\d+(?:[.,]\d+)?\s*%\b"),
    )
    found = _find_language_evidence(extracted, patterns)
    positive: list[dict[str, Any]] = []
    for item in found:
        context = normalize_text(str(item.get("context") or ""))
        if re.search(r"\b(?:sin|no|libre de|exento de)\b.{0,35}\b(?:comision|honorarios)\b", context):
            continue
        positive.append(item)
    return positive


def _brokerage_fee_attribution(item: dict[str, Any]) -> str:
    """Attribute a real-estate fee without assigning a third party's role to the seller."""
    context = normalize_text(str(item.get("context") or item.get("fragment") or ""))
    if not re.search(r"\b(?:corretaje|corredor(?:a)?|intermediacion inmobiliaria)\b", context):
        return "not_brokerage_specific"
    if re.search(
        r"\b(?:corredor(?:a)?|corredor(?:a)? externo|corredor(?:a)? del comprador)\b"
        r".{0,45}\b(?:cobra|cobrara|recibe|recibira)\b|"
        r"\b(?:paga|pagara|se paga|se debe pagar|pagar)\b.{0,45}\b"
        r"(?:al|a la|a los|a las)\s+(?:corredor(?:a)?|inmobiliaria)\b|"
        r"\b(?:comision|honorarios)\b.{0,40}\b(?:de un tercero|del corredor externo)\b",
        context,
    ):
        return "third_party_charges"
    if re.search(
        r"\b(?:cobro|cobramos|cobrar[eé]mos|nuestros honorarios|mis honorarios|"
        r"nuestra comision|mi comision|cobramos la comision)\b",
        context,
    ):
        return "advertiser_charges"
    return "unattributed_charge"


def _owner_review_priority_signals(
    extracted: dict[str, Any], owner_language: dict[str, Any],
) -> list[dict[str, Any]]:
    """Expose weak owner-priority cues without changing the commercial state."""
    signals: list[dict[str, Any]] = []
    description = unescape(str(extracted.get("description") or extracted.get("descripcion") or ""))
    plain_description = re.sub(r"<[^>]*>", " ", description)
    if plain_description.strip() and len(plain_description.strip()) <= 350:
        signals.append({
            "signal_id": "SHORT_DESCRIPTION",
            "strength": "weak",
            "evidence": f"description_char_count:{len(plain_description.strip())}",
            "classification_effect": False,
        })

    image_values = next((extracted.get(key) for key in ("images", "image_urls", "enlaces_fotos") if isinstance(extracted.get(key), list)), None)
    if image_values is not None:
        image_count = len({str(item).strip() for item in image_values if str(item).strip()})
        if 1 <= image_count <= 3:
            signals.append({
                "signal_id": "FEW_LISTING_PHOTOS",
                "strength": "weak",
                "evidence": f"distinct_photo_count:{image_count}",
                "classification_effect": False,
            })

    normalized = normalize_text(plain_description)
    if re.search(r"\b(?:mi|mis|nuestro|nuestra|nuestros|nuestras)\s+(?:casa|casas|propiedad|propiedades|vivienda|viviendas|inmueble|inmuebles)\b", normalized):
        signals.append({
            "signal_id": "FIRST_PERSON_PROPERTY_REFERENCE",
            "strength": "weak",
            "evidence": "first_person_property_reference",
            "classification_effect": False,
        })

    for item in owner_language.get("owner_support_signals") or []:
        signal_id = {
            "NO_COMMISSION": "NO_COMMISSION_CLAIM",
            "DIRECT_DEAL_NEUTRAL": "DIRECT_DEAL_CLAIM",
            "DIRECT_OWNER_CONTACT": "DIRECT_OWNER_CONTACT_CLAIM",
        }.get(str(item.get("rule_id") or ""))
        if signal_id:
            signals.append({
                "signal_id": signal_id,
                "strength": "weak",
                "evidence": str(item.get("fragment") or ""),
                "classification_effect": False,
            })

    profile = extracted.get("publisher_profile_context") or {}
    profile_count = profile.get("distinct_listing_count") if isinstance(profile, dict) else None
    profile_complete = isinstance(profile, dict) and (
        profile.get("enumeration_complete") is True
        or profile.get("profile_enumeration_complete") is True
    )
    if profile_complete and isinstance(profile_count, int) and profile_count <= 2:
        signals.append({
            "signal_id": "FEW_DISTINCT_PROFILE_PROPERTIES",
            "strength": "weak",
            "evidence": f"complete_profile_listing_count:{profile_count}",
            "classification_effect": False,
        })
    return signals


def _description_broker_role_signature(extracted: dict[str, Any]) -> list[str]:
    """Tie an explicit broker role in the description to the extracted publisher."""
    source_fields = [
        (field, unescape(str(extracted.get(field) or "")))
        for field in ("title", "description", "descripcion")
        if extracted.get(field)
    ]
    identities = _confirmed_identity_values(extracted)
    identity_tokens: list[tuple[str, set[str]]] = []
    generic = {"propiedades", "inmobiliaria", "inmobiliario", "corredora", "corredor", "contacto", "consulta", "visitas"}
    for field, value in identities.items():
        tokens = {token for token in normalize_text(value).split() if len(token) > 1 and token not in generic}
        if len(tokens) >= 2:
            identity_tokens.append((field, tokens))

    evidence: list[str] = []
    role_pattern = re.compile(
        r"\bcorredor(?:a)?(?:\s+(?:de\s+(?:propiedades|bienes raices|inmobiliaria)|inmobiliari[oa]))?\b"
    )
    for field, raw in source_fields:
        plain = re.sub(r"<[^>]*>", " ", raw)
        normalized = normalize_text(plain)
        for match in role_pattern.finditer(normalized):
            context = normalized[max(0, match.start() - 90):min(len(normalized), match.end() + 90)]
            context_tokens = set(context.split())
            matched_identity = None
            for identity_field, tokens in identity_tokens:
                threshold = min(2, len(tokens))
                if len(tokens & context_tokens) >= threshold:
                    matched_identity = identity_field
                    break
            if matched_identity:
                evidence.append(
                    f"description_publisher_role_signature:{field}:{match.group(0)}|identity_field:{matched_identity}"
                )

        # First-person plural plus "nuestra corredora" identifies the publisher's
        # own brokerage even when the account uses an individual's name.
        for match in re.finditer(r"\ben nuestra corredora\b", normalized):
            context = normalized[match.start():min(len(normalized), match.start() + 190)]
            if re.search(r"\b(?:estamos|somos|asesoramos|guiamos|atendemos)\b", context):
                evidence.append(f"description_first_person_brokerage_signature:{field}:{context[:160]}")
    return list(dict.fromkeys(evidence))[:5]


def _description_company_fee_signature(extracted: dict[str, Any], fee_evidence: list[dict[str, Any]]) -> list[str]:
    """Treat a named business plus a charged brokerage fee as probable evidence."""
    if not fee_evidence:
        return []
    source = " ".join(
        re.sub(r"<[^>]*>", " ", unescape(str(extracted.get(key) or "")))
        for key in ("title", "description", "descripcion")
    )
    text = normalize_text(source)
    patterns = (
        re.compile(r"\b(?P<name>(?:[a-z0-9&+]+\s+){0,2}(?:propiedades|inmobiliaria|corredora))\s+(?P<verb>vende|venden|actua|ofrece|ofrecemos|somos|estamos)\b"),
        re.compile(r"\b(?P<name>(?:[a-z0-9&+]+\s+){1,2}(?:propiedades|inmobiliaria|corredora))\b"),
    )
    for pattern in patterns:
        for match in pattern.finditer(text):
            name = match.group("name").strip()
            before = text[max(0, match.start() - 55):match.start()]
            after = text[match.end():min(len(text), match.end() + 90)]
            near_end = match.end() >= int(len(text) * 0.70)
            signature_position = near_end and bool(re.search(r"\b(?:contactar|contacto|interesados|propiedades)\b", before + " " + after))
            starts_as_vendor = bool(match.groupdict().get("verb"))
            if starts_as_vendor or signature_position:
                clean_name = " ".join(name.split()[-2:])
                return [f"description_company_fee_signature:{clean_name}|positive_brokerage_fee"]

    # A company name at the closing contact signature plus a charged brokerage
    # fee identifies a commercial publisher even if the account uses a personal
    # name. Restrict the match to the final text block to avoid passing mentions.
    tail_start = int(len(text) * 0.70)
    tail = text[tail_start:]
    tail_match = re.search(r"\b(?P<name>(?:[a-z0-9&+]+\s+){1,2}(?:propiedades|inmobiliaria|corredora))\b", tail)
    if tail_match and re.search(r"\b(?:contactar|contacto|interesados)\b", tail[max(0, tail_match.start() - 100):tail_match.start()]):
        clean_name = " ".join(tail_match.group("name").split()[-2:])
        return [f"description_company_fee_signature:{clean_name}|positive_brokerage_fee"]
    return []


def _unknown_business_signature(extracted: dict[str, Any]) -> list[str]:
    """Find an unknown publisher identity paired with explicit brokerage cues.

    This deliberately returns probable evidence only: a new company-like name
    must be reviewed before it can enter the confirmed brand catalog.
    """
    rules = load_rule_sets()
    known = _known_brand_compact_index()
    shape_terms = rules.get("company_shape_terms", [])
    identity_values = _confirmed_identity_values(extracted)
    if not identity_values:
        # Some saved pilot records predate publisher provenance. The visible
        # publisher is still usable as a candidate, never as confirmed proof.
        identity_values = {
            key: str(extracted.get(key) or "")
            for key in ("publicador_visible", "contact_name", "contact_logo_alt", "listing_advertiser")
            if extracted.get(key)
        }
    business_cue = re.compile(
        r"\b(corretaje|comision(?:es)?|honorarios|"
        r"gestion inmobiliaria|servicios inmobiliarios|asesoria inmobiliaria|"
        r"administracion de propiedades|intermediacion inmobiliaria)\b"
    )
    full_text = _context_text(extracted)
    business_matches = list(business_cue.finditer(full_text))
    has_brokerage_service = any(
        not re.search(r"\b(?:sin|no|libre de)(?:\s+(?:cobro|pago|comision))?\s*$", full_text[max(0, match.start() - 30):match.start()])
        for match in business_matches
    )
    specific_broker_shapes = {
        "corredora", "corredores", "corretaje", "inmobiliaria", "inmobiliario",
        "gestion inmobiliaria", "asesoria inmobiliaria", "servicios inmobiliarios",
    }
    profile = extracted.get("publisher_profile_context") or {}
    repeat_count = int(profile.get("distinct_listing_count") or 0) if isinstance(profile, dict) else 0
    logo_identity = normalize_text(str(extracted.get("contact_logo_alt") or ""))
    repeated_associates = (
        repeat_count >= 2
        and "asociados" in normalize_text(" ".join(identity_values.values()))
        and logo_identity
        and "asociados" in logo_identity
    )
    result: list[str] = []
    for field, value in identity_values.items():
        value = re.sub(r"^\s*(?:foto|imagen|logo)\s+de\s+perfil\s+de\s+", "", value, flags=re.I)
        normalized = normalize_text(value)
        compact = "".join(normalized.split())
        if not compact or any(compact in brand or brand in compact for brand in known):
            continue
        shape_hits = [term for term in shape_terms if _phrase_matches(value, str(term))]
        # Avoid interpreting isolated legal abbreviations or short personal
        # names as a business identity.
        if shape_hits and len(normalized.split()) >= 2:
            normalized_shapes = {normalize_text(term) for term in shape_hits}
            strong_name = bool(normalized_shapes & specific_broker_shapes)
            strength = "probable" if (strong_name or has_brokerage_service or (repeat_count >= 2 and shape_hits)) else "review_candidate"
            result.append(
                f"unknown_business_identity:{field}:{value.strip()}|shape:{shape_hits[0]}|"
                f"repeat_listings:{repeat_count}|strength:{strength}"
            )
        elif repeated_associates:
            result.append(
                f"unknown_business_identity:{field}:{value.strip()}|shape:repeated_associates|"
                f"repeat_listings:{repeat_count}|strength:probable"
            )
    return result[:4]


@lru_cache(maxsize=1)
def _known_brand_compact_index() -> dict[str, str]:
    """Index brand and alias spellings for efficient description checks."""
    rules = load_rule_sets()
    aliases = rules.get("known_broker_brand_aliases") or {}
    result: dict[str, str] = {}
    for brand in rules.get("known_broker_brands") or []:
        for variant in (brand, *(aliases.get(brand) or [])):
            compact = "".join(normalize_text(str(variant)).split())
            normalized_variant = normalize_text(str(variant))
            if normalized_variant not in _GENERIC_SINGLE_TERM_ALIASES and (
                len(compact) >= 4 and (len(normalized_variant.split()) > 1 or len(compact) >= 4)
            ):
                result.setdefault(compact, str(brand))
    return result


def _context_term_hits(text: str, terms: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(str(term) for term in terms if _phrase_matches(text, str(term))))


def analyze_contextual_signals(extracted: dict[str, Any]) -> dict[str, Any]:
    """Extract contextual broker/owner candidates without confirming owner state."""
    rules = load_rule_sets().get("contextual_classification") or {}
    text = _context_text(extracted)
    if not isinstance(rules, dict):
        rules = {}
    self_declaration_matches = _find_language_evidence(extracted, (
        ("BROKER_FIRST_PERSON_IDENTITY", "broker_self_declaration", "ALTA", r"\b(?:soy|somos)\s+(?:un\s+|una\s+|el\s+|la\s+)?(?:corredor(?:a)?(?:\s+de\s+propiedades)?|agente inmobiliario|asesor inmobiliario)\b"),
        ("BROKER_SELF_SERVICE_OFFER", "broker_self_declaration", "ALTA", r"\b(?:corredor(?:a)?|inmobiliaria|agencia de propiedades)\s+(?:ofrece|ofrecemos|ofrecen|asesora|asesoramos|gestionamos)\b"),
    ))
    self_declarations = list(dict.fromkeys(
        [*_context_term_hits(text, rules.get("broker_self_declarations", [])), *(item["fragment"] for item in self_declaration_matches)]
    ))
    third_party_mentions = _context_term_hits(text, rules.get("broker_third_party_mentions", []))
    negations = _context_term_hits(text, rules.get("broker_negations", []))
    owner_language = analyze_owner_language(extracted)
    owner_priority_signals = _owner_review_priority_signals(extracted, owner_language)
    attributed_owner_declarations = [
        item for item in owner_language["owner_declarations"]
        if item.get("attribution") == "advertiser_declaration_candidate"
    ]
    owner_candidates = list(dict.fromkeys(item["fragment"] for item in attributed_owner_declarations))
    business_signature_evidence = _description_business_signature(extracted)
    publisher_more_ads_evidence = _publisher_more_ads_evidence(extracted)
    broker_role_signature_evidence = _description_broker_role_signature(extracted)
    fee_evidence = _charged_brokerage_fee_evidence(extracted)
    fee_attributions = []
    for item in fee_evidence:
        attributed = {**item, "attribution": _brokerage_fee_attribution(item)}
        attributed["brokerage_specific"] = attributed["attribution"] != "not_brokerage_specific"
        fee_attributions.append(attributed)
    company_fee_signature_evidence = _description_company_fee_signature(extracted, fee_evidence)
    unknown_business_evidence = _unknown_business_signature(extracted)
    trato_directo = [
        item["fragment"] for item in owner_language["owner_support_signals"]
        if item.get("family") == "direct_deal"
    ]
    commercial_contradictions = _context_term_hits(text, rules.get("commercial_contradiction_signals", []))
    commercial_contradictions.extend(
        item["fragment"] for item in _find_language_evidence(extracted, (
            ("BROKERAGE_COMMISSION_CHARGED", "commercial_activity", "MEDIA", r"\b(?:se\s+)?(?:cobra|cobran|cobramos|cobro)\s+(?:una\s+)?comision(?:es)?\s+(?:de\s+)?(?:corretaje|intermediacion|corredor(?:a)?)\b"),
            ("BROKERAGE_SERVICE_OFFER", "commercial_activity", "MEDIA", r"\b(?:ofrecemos|ofrezco|brindamos|prestamos)\s+(?:servicios?\s+)?(?:de\s+)?(?:corretaje|intermediacion inmobiliaria|gestion inmobiliaria)\b"),
        ))
    )
    commercial_contradictions.extend(item["fragment"] for item in fee_evidence)
    commercial_contradictions = list(dict.fromkeys(commercial_contradictions))
    # A phrase such as "se acepta corredor" or "trabajamos con corredor" refers
    # to another party and must not be read as the publisher identifying itself.
    self_declaration_confirmed = bool(self_declarations) and not negations and not any(
        term in text for term in ("busco corredor", "se acepta corredor", "con corredor", "trabajamos con corredor")
    )
    direct_deal = bool(trato_directo)
    contradiction = bool(owner_candidates or trato_directo) and bool(self_declarations or commercial_contradictions or third_party_mentions)
    trato_directo_contradiction = bool(trato_directo) and bool(
        self_declarations or commercial_contradictions or third_party_mentions
    )
    return {
        "broker_self_declarations": self_declarations,
        "broker_self_declaration_evidence": self_declaration_matches,
        "broker_third_party_mentions": third_party_mentions,
        "broker_negations": negations,
        "broker_business_signature_evidence": business_signature_evidence,
        "publisher_more_ads_evidence": publisher_more_ads_evidence,
        "publisher_more_ads_count": sum(len(item.get("listing_ids") or []) for item in publisher_more_ads_evidence),
        "broker_role_signature_evidence": broker_role_signature_evidence,
        "brokerage_fee_evidence": fee_attributions,
        "brokerage_fee_attribution": [item["attribution"] for item in fee_attributions],
        "publisher_fee_signal": any(
            item["brokerage_specific"] and item["attribution"] in {"advertiser_charges", "unattributed_charge"}
            for item in fee_attributions
        ),
        "company_fee_signature_evidence": company_fee_signature_evidence,
        "unknown_business_identity_evidence": unknown_business_evidence,
        "owner_signal_candidates": list(dict.fromkeys([*owner_candidates, *trato_directo, *( ["trato directo"] if trato_directo else [] )])),
        "owner_declarations": owner_language["owner_declarations"],
        "owner_support_signals": owner_language["owner_support_signals"],
        "owner_review_priority_signals": owner_priority_signals,
        "owner_negations": owner_language["owner_negations"],
        "owner_third_party_mentions": owner_language["owner_third_party_mentions"],
        "family_or_representative_signals": owner_language["family_or_representative_signals"],
        "commercial_contradiction_signals": commercial_contradictions,
        "broker_self_declaration_confirmed": self_declaration_confirmed,
        "direct_deal_candidate": direct_deal,
        "direct_deal_with_commercial_contradictions": contradiction,
        "identity_and_owner_signal_conflict": bool(owner_candidates or trato_directo) and bool(classify_obvious_broker(extracted)),
        "trato_directo_candidate": bool(trato_directo),
        "trato_directo_with_commercial_contradictions": trato_directo_contradiction,
        "owner_classification_confirmed": False,
    }


def company_shape_in_publisher_fields(extracted: dict[str, Any]) -> dict[str, Any]:
    terms = load_rule_sets()["company_shape_terms"]
    # Yapo profile names commonly concatenate a specific real-estate marker
    # with the brand (for example, "CastroPropiedades"). Accept only these
    # explicit brokerage descriptors in compact form; legal abbreviations
    # such as S.A. remain boundary-sensitive to avoid personal-name matches.
    compact_business_terms = {"propiedades", "inmobiliaria", "corredora", "corredores", "corretaje", "bienes raices", "real estate"}
    values = _field_values(extracted, STRONG_PUBLISHER_FIELDS)
    evidence: list[str] = []
    for field, value in values.items():
        compact_value = "".join(_matchable(value).split())
        for term in terms:
            norm = _matchable(term)
            if not norm:
                continue
            compact_term = "".join(norm.split())
            if _phrase_matches(value, term) or (
                norm in compact_business_terms and compact_term in compact_value
            ):
                evidence.append(f"{field}:{term}")
                break
    return {
        "company_like_suspected": bool(evidence),
        "company_like_evidence": evidence[:8],
    }


def _all_evidence_context(extracted: dict[str, Any]) -> dict[str, Any]:
    brand = known_broker_brand_in_strong_fields(extracted)
    hard = hard_broker_terms_in_strong_fields(extracted)
    company = company_shape_in_publisher_fields(extracted)
    owner = detect_owner_signals(extracted)
    removed = is_removed_listing(extracted)
    return {
        "removed": removed,
        "known_brand_evidence": brand["evidence"] if brand else [],
        "hard_broker_evidence": hard["evidence"] if hard else [],
        "owner_signal_evidence": owner,
        "weak_broker_evidence": [],
        **company,
    }


def _explicit_seller_contact_mismatch(
    extracted: dict[str, Any], *, ignore_contacts: set[str] | None = None,
) -> dict[str, str] | None:
    """Find an explicitly named contact who differs from the publisher identity."""
    publisher = str(extracted.get("publicador_visible") or extracted.get("contact_name") or "").strip()
    publisher_words = normalize_text(publisher).split()
    if not publisher or "@" in publisher or len(publisher_words) < 2:
        return None
    description = re.sub(r"<[^>]+>", " ", str(extracted.get("description") or extracted.get("descripcion") or ""))
    pattern = re.compile(
        r"\b(?:contactar\b(?:\s+al)?|contacto\b|comunicarse\b\s+con)\s*(?:a|con)?\s*:?\s*"
        r"([A-ZÁÉÍÓÚÜÑ][A-ZÁÉÍÓÚÜÑa-záéíóúüñ'-]+(?:\s+[A-ZÁÉÍÓÚÜÑ][A-ZÁÉÍÓÚÜÑa-záéíóúüñ'-]+){1,3})",
        re.IGNORECASE,
    )
    publisher_norm = " ".join(publisher_words)
    for match in pattern.finditer(description):
        contact = re.sub(r"[.,;:!?]+$", "", match.group(1)).strip()
        contact_words = normalize_text(contact).split()
        contact_norm = " ".join(contact_words)
        if contact_norm in (ignore_contacts or set()):
            continue
        non_name_tokens = {
            "via", "whatsapp", "telefono", "celular", "fono", "correo", "email", "mail",
            "numero", "número", "contactar", "contacto", "al", "por", "favor", "llamar",
            "llame", "informacion", "información", "interesados", "reales", "solo",
        }
        if any(token in non_name_tokens for token in contact_words):
            continue
        if len(contact_words) >= 2 and contact_norm not in publisher_norm and publisher_norm not in contact_norm:
            return {"publisher": publisher, "named_contact": contact, "fragment": match.group(0)}
    return None


def classify_obvious_broker(extracted: dict[str, Any]) -> dict[str, Any] | None:
    removed = is_removed_listing(extracted)
    if removed:
        return removed

    validate_classification_rules(raise_on_error=True)
    seller_type = normalize_text(str(extracted.get("seller_type") or ""))
    badges = normalize_text(str(extracted.get("contact_badges_text") or ""))
    professional_type = (
        seller_type in {"profesional", "empresa", "agente", "corredor"}
        and _publisher_field_is_confirmed(extracted, "seller_type")
    )
    professional_badge = (
        "profesional" in badges
        and _publisher_field_is_confirmed(extracted, "contact_badges_text")
    )
    # A Yapo PROFESSIONAL label and its profile badge are structural account
    # metadata, not independent proof of brokerage. Keep them observable, but
    # require commercial identity, brokerage services, a known brand, or a
    # confirmed profile correlation before classifying the publisher as broker.
    confirmed_company = company_shape_in_publisher_fields(extracted)
    confirmed_company_profile = professional_type and confirmed_company["company_like_suspected"] and any(
        _publisher_field_is_confirmed(extracted, evidence.split(":", 1)[0])
        for evidence in confirmed_company["company_like_evidence"]
    )
    if confirmed_company_profile:
        return {
            "state": "CORREDOR_SEGURO", "confidence": 0.99,
            "reason": "El nombre comercial asociado al anuncio y la etiqueta profesional del perfil identifican al publicador como corredor.",
            "evidence": [*confirmed_company["company_like_evidence"], f"seller_type:{seller_type}"],
            "source": "confirmed_publisher_company_and_profile",
        }
    # A confirmed broker brand in the publisher's own identity is decisive
    # before examining a commercial signature in the ad description.
    brand = known_broker_brand_in_strong_fields(extracted)
    if brand and brand.get("state") == "CORREDOR_SEGURO":
        return brand
    closing_signatures = _description_commercial_closing_signatures(extracted)
    if closing_signatures:
        more_ads = _publisher_more_ads_evidence(extracted)
        evidence = [
            "description_commercial_closing_signature:"
            f"{item['brand']} · {item['contact']} · {item['channel']}"
            f"|publisher_field={item['matched_publisher_field']}"
            for item in closing_signatures
        ]
        if professional_type:
            evidence.append(f"seller_type:{seller_type}")
        corroborated = bool(professional_type and more_ads and more_ads[0].get("listing_ids"))
        return {
            "state": "CORREDOR_SEGURO", "confidence": 0.99,
            "reason": (
                "Una firma comercial inmobiliaria de cierre coincide con el publicador; "
                "la cuenta profesional y los anuncios adicionales del mismo publicador la corroboran."
                if corroborated else
                "Una firma comercial inmobiliaria de cierre atribuye la marca y el contacto al publicador confirmado."
            ),
            "evidence": evidence,
            "source": "publisher_linked_commercial_closing_signature",
        }
    if brand:
        return brand
    # Do not let an isolated PROFESSIONAL account tag create a broker state.

    hard = hard_broker_terms_in_strong_fields(extracted)
    if hard:
        return hard

    reviewed_profile = verified_broker_candidate_profile(extracted)
    if reviewed_profile:
        return reviewed_profile

    profile = extracted.get("publisher_profile_context") or {}
    if profile.get("commercial_identity_confirmed") and profile.get("confirmed_broker_count", 0) > 0:
        return {
            "state": "CORREDOR_SEGURO", "confidence": 1.0,
            "reason": "Perfil Yapo correlacionado con identidad comercial y avisos confirmados como corredor.",
            "evidence": list(profile.get("evidence") or []), "source": "profile_correlation",
            "publisher_profile_context": profile,
        }

    return None


def build_deepseek_context(extracted: dict[str, Any]) -> dict[str, Any]:
    context = _all_evidence_context(extracted)
    contextual = analyze_contextual_signals(extracted)
    return {
        "publicador_visible": extracted.get("publicador_visible", ""),
        "contact_name": extracted.get("contact_name", ""),
        "contact_logo_alt": extracted.get("contact_logo_alt", ""),
        "seller_type": extracted.get("seller_type", ""),
        "listing_advertiser": extracted.get("listing_advertiser", ""),
        "seller_jsonld_name": extracted.get("seller_jsonld_name", ""),
        "contact_badges_text": extracted.get("contact_badges_text", ""),
        "company_like_suspected": context["company_like_suspected"],
        "company_like_evidence": context["company_like_evidence"],
        "known_brand_evidence": context["known_brand_evidence"],
        "hard_broker_evidence": context["hard_broker_evidence"],
        "owner_signal_evidence": contextual["owner_signal_candidates"],
        "owner_signal_candidates": contextual["owner_signal_candidates"],
        "contextual_analysis": contextual,
        "weak_broker_evidence": context["weak_broker_evidence"],
        "publisher_profile_context": extracted.get("publisher_profile_context") or {},
        "descripcion": extracted.get("descripcion", extracted.get("description", "")),
    }


def build_rule_context(extracted: dict[str, Any]) -> dict[str, Any]:
    context = _all_evidence_context(extracted)
    return {
        **build_deepseek_context(extracted),
        "html_validation_status": extracted.get("html_validation_status", ""),
        "html_validation_reason": extracted.get("html_validation_reason", ""),
        "removed_listing": bool(context["removed"]),
    }


def classify_with_rules(extracted: dict[str, Any]) -> dict[str, Any] | None:
    """Compatibility name for the single deterministic Yapo classification path."""
    return classify_yapo_listing(extracted)


def _same_property_candidate(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Conservative duplicate detection: exact location and address or title."""
    def norm(row, *keys):
        return next((normalize_text(str(row.get(key) or "")).strip() for key in keys if row.get(key)), "")
    location_left = norm(left, "comuna_slug", "comuna")
    location_right = norm(right, "comuna_slug", "comuna")
    if not location_left or location_left != location_right:
        return False
    address_left = norm(left, "direccion_exacta")
    address_right = norm(right, "direccion_exacta")
    if address_left and address_right:
        return address_left == address_right
    title_left = norm(left, "title", "titulo")
    title_right = norm(right, "title", "titulo")
    return bool(title_left and title_left == title_right)


def _confirmed_distinct_property(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Unknown is not distinct. Require comparable location and title/address."""
    def value(row, *keys):
        return next((normalize_text(str(row.get(key) or "")).strip() for key in keys if row.get(key)), "")
    l_loc, r_loc = value(left, "comuna_slug", "comuna"), value(right, "comuna_slug", "comuna")
    l_title, r_title = value(left, "title", "titulo"), value(right, "title", "titulo")
    l_address, r_address = value(left, "direccion_exacta"), value(right, "direccion_exacta")
    if not l_loc or not r_loc:
        return False
    if _same_property_candidate(left, right):
        return False
    if l_address and r_address and l_address != r_address:
        return True
    if l_title and r_title:
        return l_loc != r_loc or l_title != r_title
    return False


def _history_distinct_ads(extracted: dict[str, Any]) -> list[str]:
    profile = str(extracted.get("seller_profile_id") or "")
    current = str(extracted.get("listing_id") or "")
    if not profile.isdigit() or not current.isdigit():
        return []
    # A historical observation is not evidence of current availability.
    # Require comparable property metadata before using older ads.
    title = str(extracted.get("title") or "")
    comuna = str(extracted.get("comuna_slug") or extracted.get("comuna") or "")
    if not title or not comuna:
        return []
    ids = [current]
    now = datetime.now(timezone.utc)
    for row in extracted.get("publisher_history") or []:
        if not isinstance(row, dict) or str(row.get("seller_profile_id") or "") != profile:
            continue
        ad_id = str(row.get("listing_id") or "")
        if not ad_id.isdigit() or ad_id in ids or not row.get("title") or not row.get("comuna"):
            continue
        try:
            stamp = datetime.fromisoformat(str(row.get("observed_at") or "").replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                continue
            if not now - timedelta(days=90) <= stamp <= now + timedelta(minutes=5):
                continue
        except (ValueError, TypeError):
            continue
        if _confirmed_distinct_property(extracted, row):
            ids.append(ad_id)
    return ids if len(ids) > 1 else []


def _multiple_publisher_ads(extracted: dict[str, Any]) -> tuple[list[str], str]:
    """Operational rule: one additional real-estate ad by the same publisher.

    Missing/blocked profile data never means the publisher has only one ad.
    Count real-estate IDs, not generic suggestions or repeated links.
    """
    current = str(extracted.get("listing_id") or "").strip()
    if not current.isdigit():
        return [], ""
    rail = extracted.get("publisher_more_ads") or {}
    if isinstance(rail, dict) and _publisher_more_ads_evidence(extracted):
        attributed_ids = set(_publisher_more_ads_evidence(extracted)[0]["listing_ids"])
        ids = sorted({
            str(value).strip() for value in rail.get("real_estate_listing_ids") or []
            if str(value).strip().isdigit() and str(value).strip() != current
            and str(value).strip() in attributed_ids
        })
        cards_by_id = {
            str(item.get("listing_id") or ""): item for item in rail.get("real_estate_listing_cards") or []
            if isinstance(item, dict)
        }
        ids = [ad_id for ad_id in ids if _confirmed_distinct_property(extracted, cards_by_id.get(ad_id, {}))]
        if ids:
            return [current, *ids], "publisher_more_ads"
    profile = _fresh_exact_profile_context(extracted)
    if profile is None:
        history = _history_distinct_ads(extracted)
        return (history, "exact_profile_mongo_history_90d") if history else ([], "")
    cards = {
        str(item.get("listing_id") or "").strip(): item
        for item in profile.get("observed_listings") or [] if isinstance(item, dict)
        and str(item.get("listing_id") or "").strip().isdigit()
    }
    others = sorted(ad_id for ad_id, item in cards.items()
                    if ad_id != current and current in cards
                    and _confirmed_distinct_property(cards[current], item))
    if others:
        return [current, *others], "exact_seller_profile"
    history = _history_distinct_ads(extracted)
    return (history, "exact_profile_mongo_history_90d") if history else ([], "")


def _apply_multiple_ads_policy(result: dict[str, Any], ids: list[str], provenance: str) -> dict[str, Any]:
    """Use publisher activity as a probable signal, never as broker proof."""
    if not ids or len(set(ids)) < 2:
        return result
    rule_id = "OPERATIONAL_BROKER_MULTIPLE_ADS"
    fragment = f"Mismo anunciante: {len(set(ids))} IDs inmobiliarios observados ({provenance})."
    previous_state = str(result.get("state") or "INCIERTO")
    result.setdefault("underlying_evidence_state", previous_state)
    result.setdefault("underlying_evidence_source", result.get("source"))
    result["classification_filter"] = "1_MULTIPLE_PUBLISHER_ADS"
    has_owner_or_conflicting_signal = bool(result.get("owner_evidence") or result.get("contradictions"))
    if previous_state == "CORREDOR_SEGURO":
        # Keep a safe label only when the base classifier had independent
        # first-party broker identity evidence before the activity rule ran.
        result["commercial_route"] = "CANJE_POTENCIAL"
    elif previous_state.startswith("DUEÑO"):
        # Listing volume cannot erase a direct owner declaration or attribute.
        result["commercial_route"] = "CAPTACION_POTENCIAL"
    elif has_owner_or_conflicting_signal:
        # Preserve conflicts for independent review rather than resolving them
        # in favor of brokerage based on ad count.
        result["commercial_route"] = "REVISION"
    else:
        result["state"] = result["classification_state"] = "CORREDOR_PROBABLE"
        result["source"] = "operational_multiple_publisher_ads"
        result["reason"] = result["classification_reason"] = (
            "El anunciante publica más de un inmueble comparable; la multiplicidad es un indicio de corretaje, "
            "no acredita que ejerza como corredor. Requiere revisión."
        )
        result["confidence"] = None
        result["confidence_type"] = "operational_activity_signal_not_calibrated_probability"
        result["evidence_strength"] = "MEDIA"
        result["commercial_route"] = "CANJE_POTENCIAL"
    result["assignment_ready"] = False
    result["exclude_from_assignment"] = True
    result["requires_review"] = True
    result["review_reason"] = " ".join(filter(None, [
        str(result.get("review_reason") or ""),
        "La cantidad de anuncios es solo un indicio; puede corresponder a cartera propia o republicaciones.",
    ]))
    if not any(item.get("rule_id") == rule_id for item in result.get("broker_evidence", [])):
        result.setdefault("broker_evidence", []).append({
            "evidence_id": rule_id, "rule_id": rule_id,
            "family": "operational_publisher_activity",
            "field": provenance, "fragment": fragment, "strength": "MEDIA",
            "position_start": None, "position_end": None, "listing_ids": list(dict.fromkeys(ids)),
        })
    result["evidence"] = list(dict.fromkeys([*(result.get("evidence") or []), fragment]))
    result["classification_rule_ids"] = list(dict.fromkeys([*(result.get("classification_rule_ids") or []), rule_id]))
    result["observed_publisher_listing_ids"] = list(dict.fromkeys(ids))
    return result


def classify_yapo_listing(extracted: dict[str, Any]) -> dict[str, Any] | None:
    # Evidence is still collected for audit, even when filter 1 decides routing.
    result = _classify_yapo_listing_evidence(extracted)
    if result is None or result.get("state") == "AD_REMOVED":
        return result
    ids, provenance = _multiple_publisher_ads(extracted)
    if ids:
        return _apply_multiple_ads_policy(result, ids, provenance)
    identity_sources = {
        "rules_json", "catalog_unverified_identity", "unverified_saved_identity",
        "confirmed_publisher_company_and_profile", "verified_candidate_profile_not_confirmed_brand",
        "profile_correlation", "unknown_business_context",
    }
    result["classification_filter"] = (
        "2_PUBLISHER_IDENTITY" if result.get("source") in identity_sources
        else "3_TITLE_DESCRIPTION_AND_CONTEXT"
    )
    state = str(result.get("state") or "")
    result["commercial_route"] = (
        "CANJE_POTENCIAL" if state.startswith("CORREDOR") else
        "CAPTACION_POTENCIAL" if state.startswith("DUEÑO") else "REVISION"
    )
    if state == "INCIERTO":
        support = (result.get("contextual_analysis") or {}).get("owner_support_signals") or []
        owner_indications = bool(result.get("owner_evidence") or any(
            item.get("family") in {"no_intermediary", "no_commission", "direct_deal"} for item in support
        ))
        broker_indications = bool(result.get("broker_evidence"))
        result["review_priority"] = (
            "CONFLICTO_IDENTIDAD" if result.get("contradictions") or (owner_indications and broker_indications) else
            "TENDENCIA_PROPIETARIO" if owner_indications else
            "TENDENCIA_CORREDOR" if broker_indications else "INFORMACION_INSUFICIENTE"
        )
    return result


def _classify_yapo_listing_evidence(extracted: dict[str, Any]) -> dict[str, Any] | None:
    """Classify seller identity while retaining owner, broker, and conflict evidence."""
    technical_status = str(extracted.get("html_validation_status") or extracted.get("validation_status") or "").upper()
    if technical_status in {"BLOCKED", "INVALID"}:
        # Technical fetch/validation failures are not commercial classifications.
        return None
    removed = is_removed_listing(extracted)
    if removed:
        return removed

    contextual = analyze_contextual_signals(extracted)
    owner_evidence = [
        {**item, "evidence_id": f"{item['rule_id']}:{item['field']}:{item['position_start']}"}
        for item in contextual["owner_declarations"]
        if item.get("attribution") == "advertiser_declaration_candidate"
    ]
    listing_advertiser = normalize_text(str(extracted.get("listing_advertiser_type") or ""))
    if listing_advertiser in {"propietario", "dueno", "particular"}:
        owner_evidence.append({
            "evidence_id": "LISTING_ADVERTISER_OWNER_TYPE:listing_advertiser_type",
            "rule_id": "LISTING_ADVERTISER_OWNER_TYPE", "family": "portal_listing_attribute",
            "field": "listing_advertiser_type", "fragment": str(extracted.get("listing_advertiser_type")),
            "strength": "MEDIA", "position_start": None, "position_end": None,
            "attribution": "portal_listing_attribute",
        })

    broker_identity = classify_obvious_broker(extracted)
    if broker_identity and broker_identity.get("state") == "AD_REMOVED":
        return broker_identity
    company = company_shape_in_publisher_fields(extracted)
    broker_evidence: list[dict[str, Any]] = []
    broker_rule_ids: list[str] = []
    if broker_identity:
        for evidence in broker_identity.get("evidence") or []:
            field, _, detail = str(evidence).partition(":")
            evidence_strength = (
                "MEDIA" if field in {"seller_type", "publisher_more_ads", "seller_profile_id"}
                else "ALTA" if broker_identity.get("state") == "CORREDOR_SEGURO"
                else "MEDIA"
            )
            broker_evidence.append({
                "evidence_id": f"BROKER_IDENTITY:{field}:{len(broker_evidence)}",
                "rule_id": f"BROKER_IDENTITY_{str(broker_identity.get('source') or 'RULE').upper()}",
                "family": "publisher_identity", "field": field or "publisher_identity",
                "fragment": detail or str(evidence), "strength": evidence_strength,
                "position_start": None, "position_end": None,
                "provenance": (
                    "yapo_detail_html:more_ads_heading" if field == "publisher_more_ads"
                    else _publisher_field_source(extracted, field) if field else ""
                ),
            })
            broker_rule_ids.append(broker_evidence[-1]["rule_id"])
    listing_agent_type = listing_advertiser in {"agente", "agente inmobiliario"}
    if listing_agent_type:
        broker_evidence.append({
            "evidence_id": "LISTING_ADVERTISER_AGENT_TYPE:listing_advertiser_type",
            "rule_id": "LISTING_ADVERTISER_AGENT_TYPE", "family": "portal_listing_attribute",
            "field": "listing_advertiser_type", "fragment": str(extracted.get("listing_advertiser_type")),
            "strength": "MEDIA", "position_start": None, "position_end": None,
            "provenance": str(extracted.get("listing_advertiser_type_source") or "yapo_listing_attribute_tipo_anunciante"),
        })
        broker_rule_ids.append("LISTING_ADVERTISER_AGENT_TYPE")
    if company["company_like_suspected"]:
        for evidence in company["company_like_evidence"]:
            field, _, fragment = evidence.partition(":")
            broker_evidence.append({
                "evidence_id": f"PUBLISHER_COMPANY_SHAPE:{field}:{len(broker_evidence)}",
                "rule_id": "PUBLISHER_IDENTITY_COMPANY_SHAPE",
                "family": "publisher_company_identity", "field": field,
                "fragment": fragment, "strength": "MEDIA" if _publisher_field_is_confirmed(extracted, field) else "BAJA",
                "position_start": None, "position_end": None,
                "provenance": _publisher_field_source(extracted, field),
            })
            if _publisher_field_is_confirmed(extracted, field):
                broker_rule_ids.append("PUBLISHER_IDENTITY_COMPANY_SHAPE")
    for item in contextual["broker_self_declaration_evidence"]:
        broker_evidence.append({
            **item, "evidence_id": f"{item['rule_id']}:{item['field']}:{item['position_start']}",
        })
        broker_rule_ids.append(item["rule_id"])
    for item in contextual["broker_business_signature_evidence"]:
        broker_evidence.append({
            "evidence_id": f"BROKER_DESCRIPTION_SIGNATURE:{len(broker_evidence)}",
            "rule_id": "BROKER_DESCRIPTION_BUSINESS_SIGNATURE", "family": "first_party_business_signature",
            "field": "description", "fragment": item, "strength": "ALTA",
            "position_start": None, "position_end": None,
        })
        broker_rule_ids.append("BROKER_DESCRIPTION_BUSINESS_SIGNATURE")
    for item in contextual["publisher_more_ads_evidence"]:
        broker_evidence.append(item)
        broker_rule_ids.append(item["rule_id"])
    diverse_profile_evidence = _diverse_profile_property_evidence(extracted)
    # A professional label is not proof on its own. Use it only with
    # multiple explicitly attributed real-estate links in the seller rail.
    more_ads = extracted.get("publisher_more_ads") or {}
    professional_type = normalize_text(str(extracted.get("seller_type") or ""))
    if isinstance(more_ads, dict) and contextual["publisher_more_ads_evidence"] and professional_type in {"profesional", "professional"}:
        rail_ids = sorted({
            str(value) for value in more_ads.get("real_estate_listing_ids", [])
            if str(value).isdigit() and str(value) != str(extracted.get("listing_id") or "")
        })
        if len(rail_ids) >= 2:
            diverse_profile_evidence.append({
                "evidence_id": "PROFESSIONAL_WITH_MORE_PROPERTY_ADS:publisher_more_ads",
                "rule_id": "PROFESSIONAL_WITH_MORE_PROPERTY_ADS",
                "family": "publisher_linked_listing_activity",
                "field": "publisher_more_ads",
                "fragment": f"Cuenta profesional y {len(rail_ids)} avisos inmobiliarios adicionales atribuidos al publicador; requiere revisión.",
                "strength": "MEDIA", "position_start": None, "position_end": None,
                "provenance": "yapo_detail_html:more_ads_heading",
                "listing_ids": rail_ids,
            })
    for item in diverse_profile_evidence:
        broker_evidence.append(item)
        broker_rule_ids.append(item["rule_id"])
    profile_commercial_evidence = _profile_repeated_brokerage_cue_evidence(extracted)
    for item in profile_commercial_evidence:
        broker_evidence.append(item)
        broker_rule_ids.append(item["rule_id"])
    for item in contextual["broker_role_signature_evidence"]:
        broker_evidence.append({
            "evidence_id": f"BROKER_DESCRIPTION_ROLE_SIGNATURE:{len(broker_evidence)}",
            "rule_id": "BROKER_DESCRIPTION_EXPLICIT_ROLE_SIGNATURE", "family": "publisher_broker_role_signature",
            "field": "description", "fragment": item, "strength": "MEDIA",
            "position_start": None, "position_end": None,
        })
        broker_rule_ids.append("BROKER_DESCRIPTION_EXPLICIT_ROLE_SIGNATURE")
    for item in contextual["company_fee_signature_evidence"]:
        broker_evidence.append({
            "evidence_id": f"BROKER_DESCRIPTION_COMPANY_FEE_SIGNATURE:{len(broker_evidence)}",
            "rule_id": "BROKER_DESCRIPTION_COMPANY_FEE_SIGNATURE", "family": "publisher_business_and_fee",
            "field": "description", "fragment": item, "strength": "MEDIA",
            "position_start": None, "position_end": None,
        })
        broker_rule_ids.append("BROKER_DESCRIPTION_COMPANY_FEE_SIGNATURE")
    for item in contextual["brokerage_fee_evidence"]:
        attribution = str(item.get("attribution") or "unattributed_charge")
        fee_rule = (
            "BROKERAGE_FEE_THIRD_PARTY_NOT_PUBLISHER"
            if attribution == "third_party_charges"
            else "BROKERAGE_FEE_PUBLISHER_CHARGES_OR_UNATTRIBUTED"
            if item.get("brokerage_specific")
            else "BROKERAGE_FEE_NOT_SPECIFIC_TO_REAL_ESTATE"
        )
        broker_evidence.append({
            **item,
            "evidence_id": f"{item['rule_id']}:{item['field']}:{item['position_start']}",
            "attribution_rule_id": fee_rule,
        })
    for item in contextual["unknown_business_identity_evidence"]:
        probable = "|strength:probable" in item
        broker_evidence.append({
            "evidence_id": f"UNKNOWN_BUSINESS_IDENTITY:{len(broker_evidence)}",
            "rule_id": "UNKNOWN_BUSINESS_IDENTITY_REPEATED_OR_SERVICE_CUE",
            "family": "unknown_commercial_identity", "field": item.split(":", 2)[1] if ":" in item else "publisher_identity",
            "fragment": item, "strength": "MEDIA" if probable else "BAJA",
            "position_start": None, "position_end": None,
        })
        if probable:
            broker_rule_ids.append("UNKNOWN_BUSINESS_IDENTITY_REPEATED_OR_SERVICE_CUE")

    strong_owner = any(item.get("strength") == "ALTA" for item in owner_evidence)
    explicit_owner_declaration = any(item.get("family") != "portal_listing_attribute" for item in owner_evidence)
    private_party_declaration = any(item.get("family") == "private_party_sale" for item in owner_evidence)
    strong_broker_identity = bool(broker_identity and broker_identity.get("state") == "CORREDOR_SEGURO") or bool(
        contextual["broker_business_signature_evidence"]
    )
    probable_broker = bool(broker_identity and broker_identity.get("state") == "CORREDOR_PROBABLE") or contextual["broker_self_declaration_confirmed"] or any(
        "|strength:probable" in item for item in contextual["unknown_business_identity_evidence"]
    ) or listing_agent_type or bool(contextual["broker_role_signature_evidence"]) or bool(
        contextual["company_fee_signature_evidence"]
    ) or bool(contextual["broker_business_signature_evidence"]) or bool(diverse_profile_evidence) or bool(profile_commercial_evidence)
    confirmed_company_identity = bool(
        company["company_like_suspected"]
        and any(
            _publisher_field_is_confirmed(extracted, item.split(":", 1)[0])
            for item in company["company_like_evidence"]
        )
    )
    # A brokerage fee can be paid by a third party and can appear in ordinary
    # sale terms. Only first-party role/service evidence conflicts with an
    # owner's declaration; fee text remains visible as audit evidence.
    commercial_conflict = bool(
        contextual["broker_self_declaration_confirmed"]
        or contextual["broker_business_signature_evidence"]
        or contextual["broker_role_signature_evidence"]
        or contextual["company_fee_signature_evidence"]
    )
    contradictions: list[dict[str, Any]] = []
    if owner_evidence and (strong_broker_identity or probable_broker or commercial_conflict or confirmed_company_identity):
        contradictions.append({
            "rule_id": "CONFLICT_OWNER_AND_BROKER_SIGNALS",
            "reason": "Coexisten una declaración/atributo de propietario y señales profesionales, comerciales o de identidad empresarial.",
            "owner_evidence_ids": [item["evidence_id"] for item in owner_evidence],
            "broker_rule_ids": list(dict.fromkeys(broker_rule_ids)) or ["COMMERCIAL_TEXT_SIGNAL"],
        })
    if contextual["owner_third_party_mentions"]:
        contradictions.append({
            "rule_id": "OWNER_MENTION_IS_THIRD_PARTY",
            "reason": "El texto menciona a un propietario tercero; no se atribuye esa identidad al anunciante.",
            "evidence_ids": [f"{item['rule_id']}:{item['field']}:{item['position_start']}" for item in contextual["owner_third_party_mentions"]],
        })
    seller_contact_mismatch = _explicit_seller_contact_mismatch(extracted)
    if owner_evidence and seller_contact_mismatch:
        contradictions.append({
            "rule_id": "OWNER_DECLARATION_CONTACT_IDENTITY_MISMATCH",
            "reason": "La declaración de venta propia nombra un contacto distinto del publicador; requiere verificar si es representante o tercero.",
            "publisher": seller_contact_mismatch["publisher"],
            "named_contact": seller_contact_mismatch["named_contact"],
            "evidence": seller_contact_mismatch["fragment"],
        })
    if owner_evidence and contextual["owner_negations"]:
        contradictions.append({
            "rule_id": "OWNER_DECLARATION_WITH_NEGATION",
            "reason": "Coexisten una declaración de venta privada y una negación de titularidad; verificar quién publica.",
            "evidence_ids": [f"{item['rule_id']}:{item['field']}:{item['position_start']}" for item in contextual["owner_negations"]],
        })
    if owner_evidence and contextual["family_or_representative_signals"]:
        contradictions.append({
            "rule_id": "OWNER_DECLARATION_WITH_REPRESENTATION",
            "reason": "La publicación declara representación de otra persona; la identidad del dueño anunciante requiere revisión.",
            "evidence_ids": [f"{item['rule_id']}:{item['field']}:{item['position_start']}" for item in contextual["family_or_representative_signals"]],
        })
    owner_attribution_conflict = bool(
        seller_contact_mismatch
        or contextual["owner_negations"]
        or contextual["owner_third_party_mentions"]
        or contextual["family_or_representative_signals"]
    )

    if strong_broker_identity and not owner_evidence:
        state = "CORREDOR_SEGURO"
        reason = broker_identity.get("reason") if broker_identity else "La descripción identifica al anunciante con una firma y servicios inmobiliarios de primera parte."
        source = broker_identity.get("source") if broker_identity else "description_business_signature"
    elif strong_broker_identity and owner_evidence:
        state = "INCIERTO"
        reason = "La identidad profesional del publicador contradice el atributo o declaración de propietario del aviso; requiere revisión."
        source = "contradictory_context"
    elif explicit_owner_declaration and probable_broker:
        state = "INCIERTO"
        reason = "Una declaración atribuible de propietario coexiste con una señal de corretaje; requiere revisión de la contradicción."
        source = "contradictory_context"
    elif owner_evidence and probable_broker:
        state = "INCIERTO"
        reason = "El atributo de propietario del aviso contradice señales de corretaje probables; requiere revisión manual."
        source = "contradictory_context"
    elif probable_broker and not strong_owner:
        state = "CORREDOR_PROBABLE"
        reason = broker_identity.get("reason") if broker_identity else "Hay señales comerciales suficientes para marcar al anunciante como corredor probable."
        source = broker_identity.get("source") if broker_identity else (
            "unknown_business_context" if contextual["unknown_business_identity_evidence"] else "contextual_rules"
        )
        if diverse_profile_evidence and not broker_identity:
            reason = "La actividad inmobiliaria atribuida al publicador aporta un indicio de corretaje; requiere revisión."
            source = "diverse_profile_activity"
    elif strong_owner and not (
        strong_broker_identity or probable_broker or commercial_conflict
        or confirmed_company_identity or owner_attribution_conflict
    ):
        state = "DUEÑO_PROBABLE"
        reason = "Una declaración atribuible indica que vende su propia propiedad; no verifica titularidad legal."
        source = "owner_declaration_grammar"
    elif private_party_declaration and not (
        strong_broker_identity or probable_broker or commercial_conflict
        or confirmed_company_identity or owner_attribution_conflict
    ):
        state = "DUEÑO_PROBABLE"
        reason = "El anunciante se identifica como particular; es un indicio de venta privada, no acredita titularidad legal."
        source = "private_party_declaration"
    elif explicit_owner_declaration and (probable_broker or confirmed_company_identity):
        state = "INCIERTO"
        reason = "La declaración de propietario coexiste con una señal profesional o comercial no corroborada; requiere revisión."
        source = "contradictory_context"
    else:
        state = "INCIERTO"
        reason = "No hay evidencia suficiente para atribuir esta publicación a un propietario o corredor."
        source = "contextual_rules"

    missing_information = []
    if not any(str(extracted.get(key) or "").strip() for key in ("publicador_visible", "contact_name", "seller_jsonld_name")):
        missing_information.append("nombre_publicador")
    if not str(extracted.get("seller_profile_id") or "").strip():
        missing_information.append("id_perfil_yapo")
    if not str(extracted.get("seller_type") or extracted.get("listing_advertiser_type") or "").strip():
        missing_information.append("tipo_de_anunciante_y_perfil")
    if extracted.get("html_source_missing"):
        missing_information.append("html_local_no_disponible")

    requires_review = bool(
        contradictions or contextual["family_or_representative_signals"]
        or missing_information or state == "INCIERTO"
        or (state == "CORREDOR_PROBABLE" and bool(diverse_profile_evidence or profile_commercial_evidence))
    )
    review_reasons = []
    if state == "CORREDOR_PROBABLE" and (diverse_profile_evidence or profile_commercial_evidence):
        review_reasons.append("Confirmar actividad de corretaje del perfil y descartar anuncios duplicados o cartera propia.")
    if contradictions:
        review_reasons.extend(item["reason"] for item in contradictions)
    if contextual["family_or_representative_signals"]:
        review_reasons.append("Se detectó una declaración explícita de representación; requiere verificar quién publica.")
    if missing_information:
        review_reasons.append("Falta información del publicador: " + ", ".join(missing_information) + ".")
    if state == "INCIERTO" and not review_reasons:
        review_reasons.append("Revisión manual: no se detectó una señal concluyente de propietario o corredor.")

    if strong_broker_identity or (
        strong_owner and not owner_attribution_conflict and not commercial_conflict
    ):
        evidence_strength = "ALTA"
    elif probable_broker or owner_evidence or contextual["family_or_representative_signals"]:
        evidence_strength = "MEDIA"
    elif contextual["owner_support_signals"] or company["company_like_suspected"]:
        evidence_strength = "BAJA"
    else:
        evidence_strength = "INSUFICIENTE"

    all_evidence = [
        f"{item['rule_id']}:{item['field']}:{item['fragment']}" for item in owner_evidence
    ] + [str(item.get("fragment") or "") for item in broker_evidence]
    all_evidence += [f"owner_support:{item['rule_id']}:{item['fragment']}" for item in contextual["owner_support_signals"]]
    rule_ids = list(dict.fromkeys(
        [item["rule_id"] for item in owner_evidence]
        + broker_rule_ids
        + [item["rule_id"] for item in contextual["owner_support_signals"]]
        + [item["rule_id"] for item in contextual["owner_negations"]]
        + [item["rule_id"] for item in contextual["owner_third_party_mentions"]]
        + [item["rule_id"] for item in contextual["family_or_representative_signals"]]
        + [item["rule_id"] for item in contradictions]
    ))
    profile_identity_signal = bool(
        strong_broker_identity or confirmed_company_identity
        or contextual["broker_role_signature_evidence"]
        or contextual["company_fee_signature_evidence"]
        or contextual["broker_business_signature_evidence"]
        or any(
            item.get("attribution") == "advertiser_charges"
            for item in contextual["brokerage_fee_evidence"]
        )
    )
    return {
        **(broker_identity or {}),
        "state": state,
        "classification_state": state,
        "confidence": None,
        "confidence_type": "not_calibrated_probability",
        "evidence_strength": evidence_strength,
        "reason": reason,
        "classification_reason": reason,
        "source": source,
        "evidence": list(dict.fromkeys(item for item in all_evidence if item)),
        "owner_evidence": owner_evidence,
        "broker_evidence": broker_evidence,
        "contradictions": contradictions,
        "missing_information": missing_information,
        "requires_review": requires_review,
        "review_reason": " ".join(dict.fromkeys(review_reasons)),
        "classification_rule_ids": rule_ids,
        "profile_identity_signal": profile_identity_signal,
        "owner_signal_candidates": contextual["owner_signal_candidates"],
        "owner_review_priority_signals": contextual["owner_review_priority_signals"],
        "owner_signal_evidence": owner_evidence,
        "owner_classification_confirmed": False,
        "family_or_representative_signals": contextual["family_or_representative_signals"],
        "direct_deal_with_commercial_contradictions": bool(
            contradictions or contextual["direct_deal_with_commercial_contradictions"]
        ),
        "company_like_suspected": company["company_like_suspected"],
        "company_like_evidence": company["company_like_evidence"],
        "contextual_analysis": contextual,
    }


def classify_yapo_batch(extracted_records: Iterable[dict[str, Any]]) -> list[dict[str, Any] | None]:
    """Classify saved listings and correlate direct broker evidence by exact Yapo profile ID.

    Only first-party business signatures, explicit broker-role statements, a
    company-plus-fee signature, or a confirmed publisher identity can inform a
    sibling listing. Yapo's listing-level ``Agente`` type is not propagated.
    Portal owner tags and direct owner declarations on the target listing block
    cross-listing promotion and remain visible for manual review.
    """
    records = [dict(item) for item in extracted_records]
    results = [classify_yapo_listing(item) for item in records]
    profile_groups: dict[str, list[int]] = {}
    for index, record in enumerate(records):
        profile_id = str(record.get("seller_profile_id") or "").strip()
        if profile_id:
            profile_groups.setdefault(profile_id, []).append(index)

    for profile_id, indexes in profile_groups.items():
        # Exact IDs in this batch can prove additional ads even when the
        # public profile page was unavailable. Never infer from names alone.
        eligible = [index for index in indexes if isinstance(results[index], dict)
                    and results[index].get("state") != "AD_REMOVED"
                    and str(records[index].get("listing_id") or "").isdigit()]
        if profile_id.isdigit():
            for index in eligible:
                result = results[index]
                if result.get("classification_filter") == "1_MULTIPLE_PUBLISHER_ADS":
                    continue
                current_id = str(records[index]["listing_id"])
                ids = sorted({str(records[other]["listing_id"]) for other in eligible
                              if other != index and str(records[other]["listing_id"]) != current_id
                              and _confirmed_distinct_property(records[index], records[other])})
                if ids:
                    _apply_multiple_ads_policy(result, [current_id, *ids], "exact_profile_current_batch")
        evidence_sources = []
        for index in indexes:
            result = results[index]
            if (not isinstance(result, dict) or not result.get("profile_identity_signal")
                    or result.get("state") not in {"CORREDOR_SEGURO", "CORREDOR_PROBABLE"}
                    or result.get("contradictions") or result.get("owner_evidence")):
                continue
            # A contradictory owner badge on the source ad cannot establish the
            # account-wide business identity for sibling listings.
            if any(item.get("family") == "portal_listing_attribute" for item in result.get("owner_evidence", [])):
                continue
            direct_rules = [
                item.get("rule_id") for item in result.get("broker_evidence", [])
                if item.get("rule_id") in {
                    "BROKER_DESCRIPTION_BUSINESS_SIGNATURE",
                    "BROKER_DESCRIPTION_EXPLICIT_ROLE_SIGNATURE",
                    "BROKER_DESCRIPTION_COMPANY_FEE_SIGNATURE",
                    "BROKER_IDENTITY_CONFIRMED_PUBLISHER_COMPANY_AND_PROFILE",
                    "BROKER_IDENTITY_KNOWN_BROKER_BRAND",
                    "BROKER_IDENTITY_RULES_JSON",
                    "PUBLISHER_IDENTITY_COMPANY_SHAPE",
                }
            ]
            if direct_rules:
                evidence_sources.append((index, direct_rules[0]))
        if not evidence_sources:
            continue
        evidence_sources.sort(key=lambda pair: str(records[pair[0]].get("listing_id") or ""))
        source_index, source_rule = evidence_sources[0]
        source_id = str(records[source_index].get("listing_id") or "unknown")
        for index in indexes:
            result = results[index]
            if not isinstance(result, dict) or result.get("state") != "INCIERTO":
                continue
            if result.get("owner_evidence") or result.get("contradictions"):
                continue
            if str(records[index].get("listing_id") or "") == source_id:
                continue
            sibling_advertiser = normalize_text(str(records[index].get("listing_advertiser_type") or ""))
            if sibling_advertiser in {"propietario", "dueno", "particular"}:
                continue
            fragment = f"seller_profile_id:{profile_id};source_listing_id:{source_id};source_rule:{source_rule}"
            result["state"] = result["classification_state"] = "CORREDOR_PROBABLE"
            result["source"] = "same_yapo_profile_correlation"
            result["reason"] = result["classification_reason"] = (
                "Otro anuncio del mismo ID de perfil Yapo contiene evidencia directa de actividad de corretaje; "
                "se propone corredor probable y se conserva para confirmación humana."
            )
            result.setdefault("broker_evidence", []).append({
                "evidence_id": f"SAME_PROFILE_BROKER_EVIDENCE:{profile_id}:{source_id}",
                "rule_id": "SAME_PROFILE_CORROBORATED_BROKER_IDENTITY",
                "family": "exact_yapo_profile_correlation", "field": "seller_profile_id",
                "fragment": fragment, "strength": "MEDIA", "position_start": None,
                "position_end": None, "source_listing_id": source_id, "source_rule_id": source_rule,
            })
            result["evidence"] = list(dict.fromkeys([*(result.get("evidence") or []), fragment]))
            result["classification_rule_ids"] = list(dict.fromkeys([
                *(result.get("classification_rule_ids") or []), "SAME_PROFILE_CORROBORATED_BROKER_IDENTITY"
            ]))
            result["evidence_strength"] = "MEDIA"
            result["requires_review"] = True
            result["review_reason"] = (
                f"Confirmar que la señal comercial del anuncio {source_id} corresponde al mismo publicador "
                f"del perfil Yapo {profile_id}."
            )
            result["profile_corroboration"] = {
                "seller_profile_id": profile_id,
                "source_listing_id": source_id,
                "source_rule_id": source_rule,
                "method": "exact_seller_profile_id",
            }
    return results
