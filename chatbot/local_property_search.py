"""Offline property retrieval. No CRM writes, conversation reads or network by default.

Input: canonical catalog rows and manually supplied structured search profiles.
Optional multilingual embeddings are loaded only by the explicit local CLI.
"""
from __future__ import annotations

from collections import Counter
import math
import re
import unicodedata
from datetime import datetime, timezone

ATTRIBUTES = ("bedrooms", "bathrooms", "parking", "usable_surface_m2", "total_surface_m2", "storage")
SOURCE_PRIORITY_ORDER = (
    "procasa_sucre", "procasa_other", "procasa_unknown_office",
    "private_owner", "other_broker", "unclassified",
)
SOURCE_GROUP_LABELS = {
    "procasa_sucre": "PROCASA Sucre",
    "procasa_other": "Otras oficinas PROCASA",
    "procasa_unknown_office": "Oficina PROCASA no identificada",
    "private_owner": "Propietarios particulares",
    "other_broker": "Otras corredoras",
    "unclassified": "Anunciantes sin clasificación",
}
_EMAIL = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
_CHILEAN_PHONE = re.compile(
    r"(?<!\d)(?:\+?56[\s().-]*)?(?:9[\s().-]*\d{4}[\s().-]?\d{4}|"
    r"2[\s().-]*\d{4}[\s().-]?\d{4})(?!\d)"
)
_PRIVATE_FIELD = re.compile(r"(?:owner|contact|email|e-mail|mail|phone|telephone|telefono|teléfono|whatsapp|conversation|lead|crm|agent_name)", re.I)

_SPATIAL_TARGETS = (
    ("cercanía al metro", r"(?:estacion(?:es)?(?:\s+(?:de|del))?\s+)?metro", {"near_metro", "near metro", "metro proximity", "cerca del metro", "cercania_al_metro"}),
    ("cercanía a colegio", r"(?:colegios?|escuelas?|liceos?|jardines?\s+infantiles?)", {"near_school", "school nearby", "colegio_cerca", "cerca_colegio"}),
    ("cercanía a universidad", r"(?:universidades?|campus)", {"near_university", "university nearby"}),
    ("cercanía a plaza", r"plazas?", {"near_plaza", "plaza cercana"}),
    ("cercanía a parque", r"(?:parques?|areas?\s+verdes?)", {"near_park", "near_green_area", "park nearby"}),
    ("cercanía a mall", r"(?:malls?|centros?\s+comerciales?)", {"near_mall", "near_shopping_center"}),
    ("cercanía a supermercado", r"supermercados?", {"near_supermarket", "supermarket nearby"}),
    ("cercanía a servicios de salud", r"(?:hospitales?|clinicas?|consultorios?|farmacias?|centros?\s+medicos?)", {"near_health_service", "near_hospital", "near_pharmacy"}),
    ("cercanía a discotecas", r"(?:discotecas?|clubs?\s+nocturnos?|pubs?|bares?)", {"near_nightlife", "near_discotheque", "nightlife nearby"}),
    ("cercanía a barrio rojo", r"(?:barrios?\s+rojos?|zonas?\s+rojas?|zonas?\s+de\s+prostitucion)", {"near_red_light_district"}),
)
_SPATIAL_LIST_ITEMS = tuple(pattern for _label, pattern, _aliases in _SPATIAL_TARGETS) + (
    r"comercios?", r"restaurantes?", r"cafeter[ií]as?", r"servicios?",
    r"tiendas?", r"centros?\s+comerciales?", r"almacenes?",
)
_SPATIAL_NEAR = r"(?:cerca|cercan[oa]s?|proxim[oa]s?|a\s+pasos|a\s+pocos?\s+pasos|a\s+(?:una|dos|tres|cuatro|cinco|\d+)\s+cuadras?|a\s+pocas?\s+cuadras?|a\s+corta\s+distancia|a\s+(?:uno|dos|tres|cuatro|cinco|\d+)\s+minutos?\s+(?:a\s+pie|caminando)|al\s+lado|frente\s+a)"
_SPATIAL_FAR = r"(?:lejos|alejad[oa]s?|distante[s]?|apartad[oa]s?)"
_SPATIAL_CONNECTORS = r"(?:(?:de|del|a|al|la|el|los|las|un|una|unos|unas)\s+){0,3}"
_SPATIAL_SOFT = re.compile(r"\b(?:ideal(?:mente)?|ojala|ojal[aá]|preferible|deseable|si\s+tiene|de\s+preferencia)\b")
_VIEW_FEATURE = "vista al mar/playa"
_VIEW_ALIASES = {
    "vista al mar/playa", "vista al mar", "vista a la playa", "vista playa", "vista al oceano",
    "sea view", "ocean view", "beach view", "sea_view", "ocean_view", "beach_view",
}
_VIEW_CLAIM = re.compile(
    r"(?:\b(?:vista|vistas|visual|visuales)"
    r"(?:\s+(?:despejada|panoramica|privilegiada|directa|frontal|parcial|amplia|abierta)){0,3}"
    r"\s+(?:(?:al|a\s+la|a|del|de\s+la|de|hacia\s+el|hacia\s+la|hacia)\s+)?"
    r"(?:mar|oceano|playa|costa|litoral)\b|"
    r"\b(?:se\s+)?(?:puede\s+)?(?:ve|observa|aprecia|divisa)\s+"
    r"(?:(?:el|la)\s+)?(?:mar|oceano|playa|costa|litoral)\b)"
)


def fold(value):
    return "".join(c for c in unicodedata.normalize("NFKD", str(value or "").casefold())
                   if not unicodedata.combining(c)).strip()

def public_text(value):
    """Remove direct contact details before indexing or returning public text."""
    text = str(value or "")
    text = _EMAIL.sub(" ", text)
    text = _CHILEAN_PHONE.sub(" ", text)
    return " ".join(text.split())


def public_url(value):
    if not isinstance(value, str) or _EMAIL.search(value) or _CHILEAN_PHONE.search(value):
        return None
    return value


def public_value(value):
    """Sanitize nested feature values before they are exposed to local output."""
    if isinstance(value, str):
        return public_text(value)
    if isinstance(value, dict):
        return {public_text(key): public_value(item) for key, item in value.items()
                if not _PRIVATE_FIELD.search(str(key))}
    if isinstance(value, (list, tuple, set)):
        return [public_value(item) for item in value]
    return value


FEATURE_TERMS = {
    "patio": ("patio", "patios", "has_patio"),
    "terraza": ("terraza", "terrazas", "has_terrace"),
    "balcon": ("balcon", "balcones", "has_balcony"),
    "jardin": ("jardin", "jardines", "jardinformado"),
    "parrilla": ("parrilla", "parrillas", "has_grill"),
    "aire acondicionado": ("aire acondicionado", "has_air_conditioning"),
    "ascensor": ("ascensor", "ascensores"),
    "estacionamiento": ("estacionamiento", "estacionamientos", "parking"),
    "bodega": ("bodega", "bodegas", "storage"),
    "piscina": ("piscina", "piscinas"),
    "cocina americana": ("cocina americana", "cocina integrada", "cocina abierta"),
    "cocina cerrada": ("cocina cerrada", "cocina independiente", "cocina separada"),
    "home office": ("home office", "espacio de trabajo", "espacio para teletrabajo"),
    "logia": ("logia", "logias"),
    "quincho": ("quincho", "quinchos"),
    "pieza de servicio": ("pieza de servicio", "dormitorio de servicio", "habitacion de servicio"),
    "walk in closet": ("walk in closet", "walk-in closet", "walkincloset"),
    "sol de mañana": ("sol de mañana", "sol en la mañana", "sol por la mañana", "sol matinal", "sol de la mañana", "sol de manana", "sol en la manana", "sol por la manana", "sol de la manana"),
    "sol de tarde": ("sol de tarde", "sol en la tarde", "sol por la tarde", "sol de la tarde", "sol vespertino"),
    "buena iluminación natural": ("buena iluminación natural", "mucha luz natural", "luminoso", "luminosa", "muy iluminado", "muy iluminada", "iluminacion natural"),
    "jardín soleado": ("jardín soleado", "jardín con sol", "sol en el jardín", "sol en jardín", "jardín recibe sol", "jardin soleado"),
    "vista despejada": ("vista despejada", "vistas despejadas", "vista sin obstrucciones"),
}

def _feature_aliases(term):
    normalized = fold(term).replace("_", " ")
    for aliases in FEATURE_TERMS.values():
        if normalized in {fold(x).replace("_", " ") for x in aliases}:
            return aliases
    return (fold(term),)

def feature_pattern(term):
    return r"(?<!\w)(?:" + "|".join(
        re.escape(fold(x)) for x in sorted(set(_feature_aliases(term)), key=lambda x: (-len(x), x))) + r")(?!\w)"

def tokens(text):
    return re.findall(r"[a-z0-9]+", fold(public_text(text)))

def lexical_tokens(text):
    """Normalize explicit aliases for BM25; preserve embedding documents."""
    normalized = fold(public_text(text))
    for canonical in FEATURE_TERMS:
        normalized = re.sub(feature_pattern(canonical), canonical, normalized)
    normalized = re.sub(r"\b(?:depto|dpto|departamentos|deptos|dptos)\b", "departamento", normalized)
    normalized = re.sub(r"\b(?:dorms?|dormitorio|habitaciones?|bedrooms)\b", "dormitorios", normalized)
    normalized = re.sub(r"\b(?:banos?|bathrooms)\b", "banos", normalized)
    return tokens(normalized)

def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) and value >= 0 else None

def normalized_price_clp(row):
    """Return an explicit CLP value or a snapshot-rate UF conversion."""
    currency = str(row.get("price_currency") or "").strip().upper()
    if currency == "UF":
        uf = number(row.get("price_uf"))
        rate = number(row.get("price_conversion_uf_clp"))
        if uf and rate and row.get("price_conversion_date"):
            return int(round(uf * rate))
        return None
    clp = number(row.get("price_clp"))
    if clp is not None and clp > 0:
        return int(round(clp))
    return None


def price_in_profile_range(row, profile):
    """Compare in the request's stated currency, using only dated explicit FX."""
    max_uf = number(profile.get("max_price_uf"))
    min_uf = number(profile.get("min_price_uf"))
    if max_uf or min_uf:
        currency = str(row.get("price_currency") or "").upper()
        if currency == "UF":
            value = number(row.get("price_uf"))
        elif currency == "CLP":
            clp = number(row.get("price_clp"))
            rate = number(row.get("price_conversion_uf_clp"))
            value = clp / rate if clp and rate and row.get("price_conversion_date") else None
        else:
            value = None
        if value is None:
            return None, "PRICE_CURRENCY_COMPARISON_UNKNOWN"
        if max_uf and value > max_uf:
            return False, "OVER_BUDGET"
        if min_uf and value < min_uf:
            return False, "UNDER_MINIMUM_PRICE"
        return True, None
    max_clp = number(profile.get("max_price_clp"))
    min_clp = number(profile.get("min_price_clp"))
    if not max_clp and not min_clp:
        return True, None
    price = normalized_price_clp(row)
    if price is None:
        return None, "PRICE_UNKNOWN"
    if max_clp and price > max_clp:
        return False, "OVER_BUDGET"
    if min_clp and price < min_clp:
        return False, "UNDER_MINIMUM_PRICE"
    return True, None


def property_source_group(row):
    """Classify only from explicit office or advertiser metadata."""
    source_type = fold(row.get("source_type"))
    portal = fold(row.get("source_portal"))
    office = fold(row.get("procasa_office") or row.get("office") or row.get("branch"))
    if source_type == "procasa" or portal == "procasa":
        if office and "sucre" in office:
            return "procasa_sucre"
        if office:
            return "procasa_other"
        # Keep internal stock distinct from third-party ads with no seller class.
        return "procasa_unknown_office"
    advertiser = fold(row.get("advertiser_type") or row.get("publisher_type") or row.get("seller_type"))
    if advertiser in {"owner", "private_owner", "particular", "particular_owner", "propietario", "dueno", "duena"}:
        return "private_owner"
    if advertiser in {"broker", "agency", "real_estate_agency", "corredora", "corredor", "inmobiliaria"}:
        return "other_broker"
    # Toctoc uses explicit "particular" route families for owner publications.
    url = str(row.get("canonical_url") or "").casefold()
    if portal == "toctoc" and "particular" in url:
        return "private_owner"
    return "unclassified"


def _catalog_identity(row):
    """Stable listing identity; a generic search/category URL is not an ID."""
    from urllib.parse import parse_qs, unquote, urlsplit
    code = str(row.get("property_code") or "").strip()
    if code and fold(row.get("source_type")) == "procasa":
        # One Prop360 code can publish both a sale and a rental listing. Keep
        # the operation in the identity so deduplication cannot drop either.
        operation = fold(row.get("operation"))
        return ("procasa", code, operation) if operation else ("procasa", code)
    try:
        parsed = urlsplit(str(row.get("canonical_url") or ""))
    except ValueError:
        return None
    host = (parsed.hostname or "").casefold()
    path = unquote(parsed.path).rstrip("/")
    source = fold(row.get("source_portal"))
    identity = None
    if source == "yapo" or host.endswith("yapo.cl"):
        match = re.search(r"/([0-9]{5,})$", path)
        identity, source = (match.group(1) if match else None), "yapo"
    elif source == "chilepropiedades" or host.endswith("chilepropiedades.cl"):
        match = re.search(r"/([0-9]{5,})$", path)
        identity, source = (match.group(1) if match else None), "chilepropiedades"
    elif source == "toctoc" or host.endswith("toctoc.com"):
        match = re.search(r"/(?:b_)?([a-f0-9]{32,64})$", path, re.I)
        identity, source = (match.group(1).casefold() if match else None), "toctoc"
    elif source == "economicos" or host.endswith("economicos.cl"):
        match = re.search(r"cod([A-Z0-9-]{6,})", path, re.I)
        identity, source = (match.group(1).upper() if match else None), "economicos"
    elif host.endswith("procasa.prop360.cl"):
        values = parse_qs(parsed.query).get("i", [])
        identity, source = (values[0] if len(values) == 1 else None), "procasa_internal"
    return (source, identity) if identity else None


def deduplicate_property_rows(rows):
    """Collapse exact listing IDs and preserve alternate links for the same code."""
    winners = {}
    unkeyed = []

    def quality(row):
        return (fold(row.get("source_type")) == "procasa", row.get("price_valid") is True,
                row.get("operational_state") == "ACTIVE", str(row.get("source_updated_at") or ""),
                bool(row.get("photos")))

    for row in rows:
        identity = _catalog_identity(row)
        if identity is None:
            unkeyed.append(dict(row))
            continue
        previous = winners.get(identity)
        if previous is None:
            winners[identity] = dict(row)
            continue
        keep, other = (dict(row), previous) if quality(row) > quality(previous) else (previous, row)
        urls = []
        for candidate in (keep.get("canonical_url"), *keep.get("alternate_urls", []),
                          other.get("canonical_url"), *other.get("alternate_urls", [])):
            if isinstance(candidate, str) and candidate and candidate not in urls:
                urls.append(candidate)
        if urls:
            keep["alternate_urls"] = urls
        winners[identity] = keep
    return unkeyed + list(winners.values())

def property_text(row):
    attrs = row.get("attributes") or {}
    features = public_value(row.get("features") or [])
    if isinstance(features, dict):
        features = " ".join(f"{k} {v}" for k, v in features.items())
    elif isinstance(features, (list, tuple, set)):
        features = " ".join(str(v) for v in features)
    image_captions = public_value(row.get("image_captions") or [])
    if isinstance(image_captions, dict):
        image_captions = " ".join(f"{key} {value}" for key, value in image_captions.items())
    elif isinstance(image_captions, (list, tuple, set)):
        image_captions = " ".join(str(value) for value in image_captions)
    return " ".join(public_text(v) for v in (
        row.get("property_type"), row.get("commune"), row.get("title"),
        row.get("description"), row.get("search_text"),
        features, " ".join(f"{k} {attrs[k]}" for k in ATTRIBUTES if k in attrs),
        "Descripción de fotografías " + str(image_captions) if image_captions else ""
    ) if v)

def profile_text(profile):
    # Hard filters already enforce commune/type; rank by actual preferences.
    return str(profile.get("query") or "").strip()

def ranking_query_text(profile):
    """Expand unambiguous abbreviations for dense retrieval and reranking.
    Existing catalog embeddings stay byte-for-byte compatible.
    """
    text = profile_text(profile)
    text = re.sub(r"\b(?:depto|dpto|deptos|dptos)\b", "departamento", text, flags=re.I)
    text = re.sub(r"\b(\d+)\s*d\b", r"\1 dormitorios", text, flags=re.I)
    text = re.sub(r"\b(\d+)\s*b\b", r"\1 baños", text, flags=re.I)
    return text

def _recent(value, hours, now):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return False
    if not isinstance(value, datetime) or value.tzinfo is None:
        return False
    age = (now - value).total_seconds()
    return 0 <= age <= hours * 3600


def _spatial_relation(text, start, end):
    """Return near/far/None for an explicit relation attached to a place."""
    before = text[max(0, start - 100):start]
    after = text[end:end + 70]
    near_before = re.search(r"\b" + _SPATIAL_NEAR + r"\s+" + _SPATIAL_CONNECTORS + r"$", before)
    far_before = re.search(r"\b" + _SPATIAL_FAR + r"\s+" + _SPATIAL_CONNECTORS + r"$", before)
    near_after = re.match(r"\s*(?:(?:esta|queda|se\s+encuentra)\s+)?" + _SPATIAL_NEAR + r"\b", after)
    far_after = re.match(r"\s*(?:(?:esta|queda|se\s+encuentra)\s+)?" + _SPATIAL_FAR + r"\b", after)
    # A directly stated relation wins over an earlier list relation, including
    # constructions such as "cerca de A, pero lejos de B".
    if far_before or far_after:
        return "far"
    relation_start = near_before.start() if near_before else None
    if near_before or near_after:
        context = before[:relation_start] if relation_start is not None else before
        if re.search(r"\b(?:no|sin|evitar|evitando|excluir|excluyendo|nunca|lejos)\b(?:\s+[\w]+){0,5}\s*$", context):
            return "far"
        return "near"

    # Proximity can scope an enumerated amenities list: "cerca de comercios,
    # restaurantes y supermercados". Only inherit across a list made of known
    # amenity terms; arbitrary intervening description remains unknown.
    joiner = re.search(r"(?:\b(?:y|e|o)\s+|,\s*)(?:(?:de|del|a|al|la|el|los|las|un|una|unos|unas)\s+)*$", before)
    inherited = None
    if joiner:
        prior = before[:joiner.start()]
        prior = re.split(r"[;.!?]|\b(?:pero|aunque|sin\s+embargo|excepto|salvo)\b", prior)[-1]
        prior = prior.replace(",", " ")
        if re.search(r"\b" + _SPATIAL_FAR + r"\s+" + _SPATIAL_CONNECTORS + r"$", prior):
            inherited = "far"
        elif re.search(r"\b" + _SPATIAL_NEAR + r"\s+" + _SPATIAL_CONNECTORS + r"$", prior):
            inherited = "near"
        else:
            for previous_target in _SPATIAL_LIST_ITEMS:
                suffix = r"(?:\s+[\w]+){0,5}\s*$"
                if re.search(r"\b" + _SPATIAL_FAR + r"\s+" + _SPATIAL_CONNECTORS + r"(?:" + previous_target + r")" + suffix, prior):
                    inherited = "far"
                    break
                if re.search(r"\b" + _SPATIAL_NEAR + r"\s+" + _SPATIAL_CONNECTORS + r"(?:" + previous_target + r")" + suffix, prior):
                    inherited = "near"
                    break
    if inherited:
        if inherited == "near" and re.search(r"\b(?:no|sin|evitar|excluir)\b(?:\s+[\w]+){0,5}\s*$", before[:joiner.start()]):
            return "far"
        return inherited
    return None


def _school_name_after(text, end):
    tail = re.split(r"[,;.!?]|\b(?:y|e|pero|ademas|hasta|con|que|en|para|por|idealmente|ojala|cerca|lejos|proximo|proxima)\b",
                    text[end:], maxsplit=1)[0]
    ignored = {"un", "una", "el", "la", "los", "las", "particular", "particulares", "privado",
               "privada", "publico", "publica", "municipal", "subvencionado", "subvencionada"}
    words = [word for word in re.findall(r"[a-z0-9]+", tail) if word not in ignored]
    if len(words) >= 2:
        return " ".join(words[:5])
    # A single unambiguous school-name prefix is not enough to identify a school.
    return None


def parse_spatial_query_features(query):
    """Extract explicit proximity/ambience requirements without inferring facts.

    The returned terms are shared with the catalog evidence evaluator. Distance
    language in the request is interpreted as a filter, never as catalog evidence.
    """
    text = fold(query)
    required, excluded, preferred = [], [], []
    def soft_at(position):
        clause = re.split(r"[;.!?]|\b(?:pero|sin embargo|aunque)\b", text[:position])[-1]
        return bool(_SPATIAL_SOFT.search(clause))
    for base, target_pattern, _aliases in _SPATIAL_TARGETS:
        for match in re.finditer(r"(?<!\w)(?:" + target_pattern + r")(?!\w)", text):
            relation = _spatial_relation(text, match.start(), match.end())
            if relation is None:
                continue
            term = base
            if base == "cercanía a colegio":
                name = _school_name_after(text, match.end())
                if name:
                    term = base + ": " + name
            if relation == "far":
                target = excluded
            elif soft_at(match.start()):
                target = preferred
            else:
                target = required
            if term not in target:
                target.append(term)
    quiet_patterns = (
        r"\b(?:tranquil[oa]s?|silencios[oa]s?|calmad[oa]s?)\b",
        r"\b(?:sin|lejos\s+del?)\s+ruido\b",
        r"\bsin\s+(?:fiestas?|bulla)\b",
        r"\b(?:mucho\s+silencio|haya\s+silencio|con\s+silencio|poco\s+ruido|que\s+no\s+haya\s+ruido|no\s+sea\s+ruidos[oa])\b",
    )
    quiet_match = next((match for pattern in quiet_patterns if (match := re.search(pattern, text))), None)
    if quiet_match:
        prefix = re.split(r"[,;.!?]|\bpero\b", text[:quiet_match.start()])[-1]
        target = excluded if re.search(r"\b(?:no|sin)\s+(?:es\s+|sea\s+)?$", prefix) else preferred if soft_at(quiet_match.start()) else required
        if "sector tranquilo" not in target:
            target.append("sector tranquilo")
    view_match = _VIEW_CLAIM.search(text)
    if view_match:
        prefix = text[max(0, view_match.start() - 45):view_match.start()]
        if re.search(r"\b(?:sin|no|evitar|evitando|excluir|excluyendo)\b(?:\s+[\w]+){0,3}\s*$", prefix):
            target = excluded
        elif soft_at(view_match.start()):
            target = preferred
        else:
            target = required
        if _VIEW_FEATURE not in target:
            target.append(_VIEW_FEATURE)
    return {key: values for key, values in (("required_features", required),
                                            ("excluded_features", excluded),
                                            ("preferred_features", preferred)) if values}


def _feature_text_evidence(text, term):
    """Interpret explicit mentions conservatively, including nearby negation."""
    phrase = fold(term)
    if not phrase:
        return None
    pattern = re.compile(feature_pattern(phrase))
    positive = negative = False
    negation = re.compile(
        r"(?:\bno\b|\bsin\b|\bningun[oa]?\b|\bcarece de\b|"
        r"\bno (?:tiene|incluye|posee|cuenta con)\b|\bsin acceso a\b)"
        r"(?:\s+[\w]+){0,3}\s*$"
    )
    normalized_text = fold(text)
    for match in pattern.finditer(normalized_text):
        prefix = normalized_text[max(0, match.start() - 70):match.start()]
        prefix = re.split(r"[,;.!?]|\bpero\b|\by\s+con\b", prefix)[-1]
        if re.search(r"\b(?:cerca|cercan[oa]s?|proxim[oa]s?|a pasos|frente)\s+(?:de|del|a|al)\s+(?:(?:una?|la|el)\s+)?$", prefix):
            continue
        if negation.search(prefix):
            negative = True
        else:
            positive = True
    if positive and negative:
        return None
    if positive:
        return True
    if negative:
        return False
    return None


def _structured_feature(row, term):
    """Return a known boolean feature value, or None when evidence is absent."""
    wanted = fold(term)
    aliases = {fold(alias).replace("_", " ") for alias in _feature_aliases(term)}
    false_values = {"0", "false", "no", "ninguno", "ninguna", "sin", "no tiene", "no incluye"}
    true_values = {"1", "true", "si", "yes", "tiene", "incluye", "incluido", "incluida"}
    for source in (row.get("attributes") or {}, public_value(row.get("features") or {})):
        if isinstance(source, dict):
            for key, value in source.items():
                if fold(key).replace("_", " ") not in aliases:
                    continue
                if isinstance(value, bool):
                    return value
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    if math.isfinite(value):
                        return value > 0
                normalized = fold(value)
                if normalized in false_values:
                    return False
                if normalized in true_values:
                    return True
                if value is not None and normalized:
                    return _feature_text_evidence(normalized, wanted)
        elif isinstance(source, (list, tuple, set)):
            for item in source:
                normalized = fold(item)
                if normalized.replace("_", " ") in aliases:
                    return True
                if normalized:
                    status = _feature_text_evidence(normalized, wanted)
                    if status is not None:
                        return status
    return None


def _spatial_spec(term):
    normalized = fold(term).replace("_", " ")
    if normalized in {"sector tranquilo", "barrio tranquilo", "zona tranquila", "quiet area", "quiet neighborhood"}:
        return {"kind": "quiet", "aliases": {"quiet_area", "quiet neighborhood", "sector_tranquilo", "barrio_tranquilo"}}
    for base, target_pattern, aliases in _SPATIAL_TARGETS:
        base_folded = fold(base)
        entity = None
        if normalized.startswith(base_folded + ":"):
            entity = normalized.split(":", 1)[1].strip()
        elif normalized != base_folded and normalized not in {fold(x).replace("_", " ") for x in aliases}:
            continue
        spec = {"kind": "near", "target_pattern": target_pattern, "aliases": set(aliases) | {base_folded}, "label": base}
        if entity:
            spec["entity"] = entity
            if base == "cercanía a colegio":
                spec["target_pattern"] = r"(?:colegios?|escuelas?|liceos?|jardines?\s+infantiles?)\s+" + r"\s+".join(re.escape(x) for x in entity.split())
        return spec
    return None


def _view_text_evidence(text):
    normalized = fold(text)
    positive = negative = False
    negation = re.compile(r"\b(?:sin|no|evitar|evitando|excluir|excluyendo)\b(?:\s+[\w]+){0,3}\s*$")
    for match in _VIEW_CLAIM.finditer(normalized):
        prefix = normalized[max(0, match.start() - 45):match.start()]
        if negation.search(prefix):
            negative = True
        else:
            positive = True
    if positive == negative:
        return None
    return positive


def _listing_view_evidence(row):
    listing = dict(row)
    listing.pop("image_captions", None)
    listing.pop("visual_features", None)
    return _view_text_evidence(property_text(listing))


def _image_caption_view_evidence(row):
    captions = row.get("image_captions") or []
    if isinstance(captions, str):
        captions = [captions]
    elif isinstance(captions, dict):
        captions = [" ".join(f"{key} {value}" for key, value in captions.items())]
    values = [evidence for caption in captions if isinstance(caption, str)
              if (evidence := _view_text_evidence(caption)) is not None]
    known = set(values)
    return next(iter(known)) if len(known) == 1 else None


def _view_feature_evidence(row):
    """Require image-derived evidence for positive sea/beach-view matches.

    Listing copy can advertise a view that the property photos do not show. A
    positive text claim is therefore surfaced for review, but it does not make
    this hard visual requirement compatible by itself.
    """
    aliases = {fold(value).replace("_", " ") for value in _VIEW_ALIASES}
    values = []
    true_values = {"true", "yes", "si", "incluida", "incluido", "tiene", "visible"}
    false_values = {"false", "no", "sin", "no tiene", "no incluye", "no visible"}
    visual_verified = (row.get("image_captions_verified") is True
                       or row.get("visual_features_verified") is True)
    caption_evidence = _image_caption_view_evidence(row)
    listing_evidence = _listing_view_evidence(row)
    if not visual_verified and caption_evidence is not None:
        # A machine caption that conflicts with listing copy is unresolved, not
        # enough to either confirm or reject the requested view.
        if listing_evidence is not None and listing_evidence != caption_evidence:
            return None
    for source in ((row.get("visual_features") or {},) if visual_verified else ()):
        if isinstance(source, dict):
            for key, value in source.items():
                if fold(key).replace("_", " ") not in aliases:
                    continue
                if isinstance(value, bool):
                    values.append(value)
                elif isinstance(value, (int, float)) and not isinstance(value, bool) and value in (0, 1):
                    values.append(bool(value))
                elif isinstance(value, str):
                    normalized = fold(value)
                    if normalized in true_values:
                        values.append(True)
                    elif normalized in false_values:
                        values.append(False)
                    else:
                        evidence = _view_text_evidence(value)
                        if evidence is not None:
                            values.append(evidence)
        elif isinstance(source, (list, tuple, set)):
            for item in source:
                normalized = fold(item).replace("_", " ")
                if normalized in aliases:
                    values.append(True)
                else:
                    evidence = _view_text_evidence(item)
                    if evidence is not None:
                        values.append(evidence)
    if visual_verified:
        if caption_evidence is not None:
            values.append(caption_evidence)
    # An explicit denial in listing data is useful negative evidence. A positive
    # listing claim alone remains unknown until imagery supplies corroboration.
    if listing_evidence is False:
        values.append(False)
    known = set(values)
    return next(iter(known)) if len(known) == 1 else None


def _spatial_text_evidence(text, spec):
    normalized = fold(text)
    if spec["kind"] == "quiet":
        positive = bool(re.search(r"\b(?:sector|barrio|zona|entorno|calle|ambiente)\s+(?:muy\s+)?(?:tranquil[oa]s?|silencios[oa]s?|calmad[oa]s?)\b|\b(?:sin\s+ruido|no\s+hay\s+ruido|no\s+(?:es\s+)?ruidos[oa]|poco\s+ruido|aislacion\s+acustica)\b", normalized))
        # An acoustic insulation claim is not proof that the neighborhood is quiet.
        if re.search(r"\baislacion\s+acustica\b", normalized) and not re.search(r"\b(?:tranquil[oa]s?|silencios[oa]s?|sin\s+ruido|poco\s+ruido)\b", normalized):
            positive = False
        negative = False
        for match in re.finditer(r"\b(?:ruidos[oa]s?|bullicios[oa]s?|ruido\s+constante|mucho\s+ruido|con\s+ruido|con\s+bulla)\b", normalized):
            prefix = normalized[max(0, match.start() - 25):match.start()]
            if not re.search(r"\bno\s+(?:es\s+)?$", prefix):
                negative = True
        if re.search(r"\bno\s+(?:es|parece|resulta)\s+(?:un\s+)?(?:sector\s+|barrio\s+|zona\s+)?tranquil[oa]\b", normalized):
            negative = True
        if positive == negative:
            return None
        return positive
    target_pattern = spec["target_pattern"]
    positive = negative = False
    for match in re.finditer(r"(?<!\w)(?:" + target_pattern + r")(?!\w)", normalized):
        relation = _spatial_relation(normalized, match.start(), match.end())
        positive = positive or relation == "near"
        negative = negative or relation == "far"
    if positive == negative:
        return None
    return positive


def _spatial_feature_evidence(row, spec):
    values = []
    aliases = {fold(value).replace("_", " ") for value in spec["aliases"]}
    entity = spec.get("entity")
    for source in (row.get("attributes") or {}, public_value(row.get("features") or {})):
        if isinstance(source, dict):
            for key, value in source.items():
                normalized_key = fold(key).replace("_", " ")
                if normalized_key not in aliases and not (entity and entity in normalized_key and "school" in normalized_key):
                    continue
                if entity and normalized_key in aliases:
                    # A generic near-school flag does not identify the requested school.
                    if not isinstance(value, str) or entity not in fold(value):
                        continue
                if isinstance(value, bool):
                    values.append(value)
                elif isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value in (0, 1):
                    values.append(bool(value))
                elif isinstance(value, str):
                    normalized_value = fold(value)
                    if normalized_value in {"true", "yes", "si", "cerca", "cercano", "proximo"}:
                        values.append(True)
                    elif normalized_value in {"false", "no", "lejos", "distante"}:
                        values.append(False)
                    else:
                        evidence = _spatial_text_evidence(value, spec)
                        if evidence is not None:
                            values.append(evidence)
        elif isinstance(source, (list, tuple, set)):
            for item in source:
                if fold(item).replace("_", " ") in aliases and not entity:
                    values.append(True)
                else:
                    evidence = _spatial_text_evidence(item, spec)
                    if evidence is not None:
                        values.append(evidence)
    text = " ".join(public_text(row.get(key)) for key in ("title", "description", "search_text"))
    text_evidence = _spatial_text_evidence(text, spec)
    if text_evidence is not None:
        values.append(text_evidence)
    known = set(values)
    return next(iter(known)) if len(known) == 1 else None


def _feature_evidence(row, term):
    normalized_term = fold(term).replace("_", " ")
    if normalized_term in {fold(value).replace("_", " ") for value in _VIEW_ALIASES}:
        return _view_feature_evidence(row)
    if normalized_term in {"metro", "estacion de metro", "estacion del metro",
                           "cercania al metro", "cerca del metro", "near metro",
                           "metro proximity", "cerca de metro", "cerca de la estacion de metro"}:
        return _near_metro_evidence(row)
    spatial = _spatial_spec(term)
    if spatial:
        return _spatial_feature_evidence(row, spatial)
    # A dedicated parking/storage count is stronger than a bare mention in ad copy.
    count_key = {"estacionamiento": "parking", "estacionamientos": "parking",
                 "parking": "parking", "bodega": "storage", "bodegas": "storage"}.get(normalized_term)
    if count_key:
        raw_count = (row.get("attributes") or {}).get(count_key)
        count = number(raw_count)
        if not isinstance(raw_count, bool) and count is not None and count >= 0:
            return count > 0
    known = _structured_feature(row, term)
    if known is not None:
        return known
    # Unknown structured fields and unverified captions are not positive claims.
    text = " ".join(public_text(row.get(key)) for key in ("title", "description", "search_text"))
    return _feature_text_evidence(text, term)


def _near_metro_evidence(row):
    """Require explicit proximity evidence; a bare mention of Metro is unknown.

    Text evidence represents what the listing claims. It does not verify distance
    from coordinates or establish that the named transit service is operating.
    """
    structured_keys = {
        "near metro", "near_metro", "metro proximity", "metro_proximity",
        "cerca del metro", "cerca_de_metro", "cerca_del_metro",
        "cercania al metro", "cercania_al_metro",
    }
    normalized_keys = {fold(x).replace("_", " ") for x in structured_keys}
    structured_values = []
    yes_values = {"1", "true", "si", "yes", "cerca", "cercano", "cercana", "proximo", "proxima"}
    no_values = {"0", "false", "no", "lejos", "alejado", "alejada", "distante"}
    for source in (row.get("attributes") or {}, public_value(row.get("features") or {})):
        if not isinstance(source, dict):
            continue
        for key, value in source.items():
            if fold(key).replace("_", " ") not in normalized_keys:
                continue
            if isinstance(value, bool):
                structured_values.append(value)
            elif isinstance(value, (int, float)) and math.isfinite(value) and value in (0, 1):
                structured_values.append(bool(value))
            elif isinstance(value, str) and value.strip():
                normalized_value = fold(value)
                if normalized_value in yes_values:
                    structured_values.append(True)
                elif normalized_value in no_values:
                    structured_values.append(False)
                else:
                    structured_values.append(_near_metro_text_evidence(value))
    parts = [row.get("title"), row.get("description"), row.get("search_text")]
    for source in (row.get("attributes") or {}, row.get("features") or {}):
        if isinstance(source, (list, tuple, set)):
            for item in source:
                if fold(item).replace("_", " ") in normalized_keys:
                    structured_values.append(True)
                else:
                    parts.append(item)
        elif isinstance(source, str):
            parts.append(source)
    known_values = {value for value in structured_values if value is not None}
    structured = next(iter(known_values)) if len(known_values) == 1 else None
    if len(known_values) > 1:
        return None
    text_evidence = _near_metro_text_evidence(" ".join(public_text(x) for x in parts if x))
    if structured is not None and text_evidence is not None and structured != text_evidence:
        return None
    return text_evidence if text_evidence is not None else structured


def _near_metro_text_evidence(text):
    """Recognize clear listing claims without inferring proximity from semantics."""
    normalized = fold(text)
    station = r"(?:estacion(?:es)?(?:\s+(?:de|del))?\s+)?metro"
    near = _SPATIAL_NEAR
    positive_patterns = (
        rf"\b{near}\s+(?:(?:de|del|al|a)\s+)?(?:la\s+)?{station}\b",
        rf"\ba\s+pocos\s+pasos\s+de\s+(?:la\s+)?{station}\b",
        rf"\b{station}\s+(?:cerca|cercan[oa]s?|proxim[oa]s?|a\s+pocos\s+pasos)\b",
    )
    negative_patterns = (
        rf"\b(?:lejos|alejad[oa]s?|distante)\s+(?:(?:de|del|al|a)\s+)?(?:la\s+)?{station}\b",
        rf"\b(?:sin|no\s+hay)\s+(?:una\s+|la\s+)?{station}\s+(?:cerca|cercan[oa])\b",
        rf"\bno\b[^.!?]{{0,60}}\b(?:cerca|cercan[oa]s?|proxim[oa]s?)\b[^.!?]{{0,40}}\b{station}\b",
        rf"\bsin\s+(?:una\s+|la\s+)?{station}\s+cerca\b",
    )
    positive = False
    negative = False
    for pattern in positive_patterns:
        for match in re.finditer(pattern, normalized):
            prefix = normalized[max(0, match.start() - 70):match.start()]
            if re.search(r"\b(?:no|sin|nunca)\b(?:\s+[\w]+){0,6}\s*$", prefix):
                negative = True
            else:
                positive = True
    negative = negative or any(re.search(pattern, normalized) for pattern in negative_patterns)
    if positive == negative:
        return None
    return positive


def _feature_reason(prefix, term):
    suffix = re.sub(r"[^A-Z0-9]+", "_", fold(term).upper()).strip("_")
    return prefix + suffix


def filter_property(profile, row, now):
    """Hard mismatches are excluded; unknown evidence stays in review only."""
    if row.get("human_veto"):
        return "excluded", ["COMMERCIAL_VETO"]
    is_procasa = fold(row.get("source_type")) == "procasa"
    if ((not is_procasa and row.get("published") is False)
            or row.get("operational_state") in {"REMOVED", "NOT_AVAILABLE"}):
        return "excluded", ["NOT_AVAILABLE"]
    if fold(row.get("operation")) != fold(profile["operation"]):
        return "excluded", ["OPERATION"]
    missing = []
    requested_region = fold(profile.get("region"))
    row_region = fold(row.get("region"))
    if requested_region and row_region and requested_region != row_region:
        return "excluded", ["REGION"]
    if requested_region and not row_region:
        missing.append("REGION_UNKNOWN")
    row_commune = fold(row.get("commune"))
    selected_communes = {fold(x) for x in profile["comunas"]}
    if row_commune and row_commune not in selected_communes:
        return "excluded", ["COMMUNE"]
    if not row_commune:
        # Keep source records with no verified commune in human review instead
        # of inventing a location or silently dropping potentially useful stock.
        missing.append("COMMUNE_UNKNOWN")
    if fold(row.get("property_type")) not in {fold(x) for x in profile["property_types"]}:
        return "excluded", ["TYPE"]
    selected_sources = {fold(x) for x in profile.get("source_portals", [])}
    if selected_sources or profile.get("source_portals_filter_enabled"):
        source = fold(row.get("source_portal") or row.get("source_type"))
        if source not in selected_sources:
            return "excluded", ["SOURCE"]
    selected_groups = set(profile.get("source_groups", SOURCE_PRIORITY_ORDER))
    if property_source_group(row) not in selected_groups:
        return "excluded", ["SOURCE_GROUP"]
    if str(row.get("property_code") or "") in {str(x) for x in profile.get("excluded_property_codes", [])}:
        return "excluded", ["BUYER_EXCLUDED"]
    in_range, price_reason = price_in_profile_range(row, profile)
    if in_range is False:
        return "excluded", [price_reason]
    if in_range is None:
        missing.append(price_reason)
    if row.get("price_currency") in {"CLP", "UF"} or number(row.get("price_clp")) or number(row.get("price_uf")):
        if row.get("price_valid") is not True:
            missing.append("PRICE_UNVERIFIED")
        elif is_procasa and row.get("source_update_fresh") is not True:
            missing.append("PRICE_STALE")
        elif not is_procasa and not _recent(row.get("last_price_verified_at"), 48, now):
            missing.append("PRICE_STALE")
    else:
        missing.append("PRICE_UNKNOWN")
    for key, minimum in (profile.get("minimum_attributes") or {}).items():
        actual = number((row.get("attributes") or {}).get(key))
        if actual is None:
            missing.append("UNKNOWN_" + key.upper())
        elif actual < minimum:
            return "excluded", ["MINIMUM_" + key.upper()]
    for key, maximum in (profile.get("maximum_attributes") or {}).items():
        actual = number((row.get("attributes") or {}).get(key))
        if actual is None:
            missing.append("UNKNOWN_" + key.upper())
        elif actual > maximum:
            return "excluded", ["MAXIMUM_" + key.upper()]
    for term in profile.get("required_features", []):
        evidence = _feature_evidence(row, term)
        if evidence is False:
            return "excluded", [_feature_reason("REQUIRED_FEATURE_", term)]
        if evidence is None:
            missing.append(_feature_reason("UNKNOWN_REQUIRED_FEATURE_", term))
    for term in profile.get("excluded_features", []):
        evidence = _feature_evidence(row, term)
        if evidence is True:
            return "excluded", [_feature_reason("FORBIDDEN_FEATURE_", term)]
        if evidence is None:
            missing.append(_feature_reason("UNKNOWN_FORBIDDEN_FEATURE_", term))
    if row.get("source_type") != "PROCASA" and row.get("published") is not True:
        missing.append("PUBLICATION_STATUS_UNKNOWN")
    if profile.get("location_targets") or profile.get("verified_location"):
        target = profile.get("verified_location") or {}
        geo = row.get("geo") or {}
        def coordinates(obj):
            lat, lon = obj.get("latitude"), obj.get("longitude")
            if (obj.get("verified") is True and all(isinstance(v, (int, float)) and
                    not isinstance(v, bool) and math.isfinite(v) for v in (lat, lon))
                    and -90 <= lat <= 90 and -180 <= lon <= 180):
                return lat, lon
            return None
        a, b = coordinates(target), coordinates(geo)
        radius = number(target.get("radius_m"))
        if not a or not b or not radius:
            missing.append("LOCATION_REVIEW_REQUIRED")
        else:
            lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
            h = math.sin((lat2-lat1)/2)**2 + math.cos(lat1)*math.cos(lat2)*math.sin((lon2-lon1)/2)**2
            distance = 6371000 * 2 * math.asin(math.sqrt(min(1, max(0, h))))
            if distance > radius:
                return "excluded", ["OUTSIDE_RADIUS"]
    if not is_procasa:
        missing.append("EXTERNAL_HUMAN_VERIFICATION")
    else:
        if (row.get("operational_state") != "ACTIVE"
                or row.get("internal_availability_state", row.get("availability_state")) != "AVAILABLE_PER_PROP360"
                or row.get("internal_available") is not True):
            missing.append("AVAILABILITY_UNKNOWN")
        if row.get("source_update_fresh") is not True:
            missing.append("AVAILABILITY_SOURCE_STALE" if row.get("source_updated_at") else "AVAILABILITY_SOURCE_DATE_UNKNOWN")
    return ("review", missing) if missing else ("compatible", [])

def validate_profile(profile):
    if not isinstance(profile, dict):
        raise ValueError("profile must be an object")
    if not isinstance(profile.get("query", ""), str):
        raise ValueError("query must be text")
    if not isinstance(profile.get("minimum_attributes", {}), dict):
        raise ValueError("minimum_attributes must be an object")
    if not isinstance(profile.get("maximum_attributes", {}), dict):
        raise ValueError("maximum_attributes must be an object")
    if fold(profile.get("operation")) not in {"venta", "arriendo"}:
        raise ValueError("operation must be VENTA or ARRIENDO")
    for key in ("comunas", "property_types"):
        if not isinstance(profile.get(key), list) or not profile[key] or not all(isinstance(x, str) and x.strip() for x in profile[key]):
            raise ValueError("missing or invalid " + key)
    if not number(profile.get("max_price_clp")):
        raise ValueError("positive max_price_clp required")
    for key in ("min_price_uf", "max_price_uf"):
        value = profile.get(key)
        if value is not None and (not number(value) or value <= 0):
            raise ValueError(key + " must be positive when supplied")
    if profile.get("max_price_uf") and profile.get("max_price_clp") not in (None, 100_000_000_000):
        raise ValueError("No combines presupuestos CLP y UF en una misma solicitud")
    if (profile.get("max_price_uf") or profile.get("min_price_uf")) and profile.get("min_price_clp") is not None:
        raise ValueError("No combines presupuestos CLP y UF en una misma solicitud")
    if profile.get("min_price_uf") is not None and profile.get("max_price_uf") is not None and profile["min_price_uf"] > profile["max_price_uf"]:
        raise ValueError("min_price_uf exceeds max_price_uf")
    minimum_price = profile.get("min_price_clp")
    if minimum_price is not None and (not number(minimum_price) or minimum_price <= 0):
        raise ValueError("min_price_clp must be positive when supplied")
    if minimum_price is not None and minimum_price > profile["max_price_clp"]:
        raise ValueError("min_price_clp exceeds max_price_clp")
    sources = profile.get("source_portals", [])
    if not isinstance(sources, list) or not all(isinstance(x, str) and x.strip() for x in sources):
        raise ValueError("invalid source_portals")
    source_groups = profile.get("source_groups", list(SOURCE_PRIORITY_ORDER))
    source_order = profile.get("source_order", list(SOURCE_PRIORITY_ORDER))
    if (not isinstance(source_groups, list) or any(x not in SOURCE_PRIORITY_ORDER for x in source_groups)
            or len(source_groups) != len(set(source_groups))):
        raise ValueError("invalid source_groups")
    if (not isinstance(source_order, list) or len(source_order) != len(SOURCE_PRIORITY_ORDER)
            or set(source_order) != set(SOURCE_PRIORITY_ORDER)):
        raise ValueError("source_order must contain each source group exactly once")
    for key, value in (profile.get("minimum_attributes") or {}).items():
        if key not in ATTRIBUTES or number(value) is None:
            raise ValueError("invalid minimum attribute: " + key)
    for key, value in (profile.get("maximum_attributes") or {}).items():
        if key not in ATTRIBUTES or number(value) is None:
            raise ValueError("invalid maximum attribute: " + key)
    for key in ("required_features", "excluded_features", "preferred_features"):
        values = profile.get(key, [])
        if not isinstance(values, list) or not all(isinstance(x, str) and x.strip() for x in values):
            raise ValueError("invalid " + key)
    for key, minimum in (profile.get("minimum_attributes") or {}).items():
        maximum = (profile.get("maximum_attributes") or {}).get(key)
        if maximum is not None and minimum > maximum:
            raise ValueError("minimum exceeds maximum for " + key)

class LocalPropertyIndex:
    def __init__(self, rows, embedder=None, *, cache=None, reranker=None, rerank_pool=50,
                 embedding_progress=None):
        self.rows = list(rows)
        keys = [r.get("listing_key") for r in self.rows]
        if any(not isinstance(k, str) or not k for k in keys) or len(set(keys)) != len(keys):
            raise ValueError("unique listing_key required")
        self.texts = [property_text(r) for r in self.rows]
        self.counts = [Counter(lexical_tokens(t)) for t in self.texts]
        self.lengths = [sum(c.values()) for c in self.counts]
        self.avglen = max(1, sum(self.lengths) / max(1, len(self.rows)))
        self.df = Counter(word for counts in self.counts for word in counts)
        self.embedder = embedder
        self.reranker = reranker
        if not isinstance(rerank_pool, int) or not 1 <= rerank_pool <= 500:
            raise ValueError("rerank_pool must be 1..500")
        self.rerank_pool = rerank_pool
        self.text_by_key = dict(zip(keys, self.texts))
        self.vectors = None
        if embedder and self.rows:
            self.vectors = (cache.load_or_encode(keys, self.texts, embedder, progress=embedding_progress)
                            if cache else embedder.encode(self.texts))

    def _bm25(self, i, terms):
        value = 0.
        for word in terms:
            tf = self.counts[i][word]
            if tf:
                df = self.df[word]
                idf = math.log(1 + (len(self.rows) - df + .5) / (df + .5))
                value += idf * tf * 2.2 / (tf + 1.2 * (.25 + .75 * self.lengths[i] / self.avglen))
        return value

    def search(self, profile, limit=10, now=None):
        validate_profile(profile)
        if not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be 1..500")
        now = now or datetime.now(timezone.utc)
        ranking_query = ranking_query_text(profile)
        terms = set(lexical_tokens(ranking_query))
        # Complex needs can be diluted in a single vector. Retrieve on the
        # whole query plus up to four positive semantic facets in one batch.
        # These scores only order candidates already admitted by hard filters.
        facets = []
        if terms:
            for term in (profile.get("required_features", []) + profile.get("preferred_features", [])):
                if term not in facets and len(facets) < 4:
                    facets.append(term)
        query_vectors = self.embedder.encode([ranking_query, *facets]) if self.vectors is not None and terms else None
        query_vector = query_vectors[0] if query_vectors is not None else None
        eligible = []
        rejected = Counter()
        for i, row in enumerate(self.rows):
            state, reasons = filter_property(profile, row, now)
            if state == "excluded":
                rejected.update(reasons)
                continue
            lexical = self._bm25(i, terms)
            dense = None
            if query_vector is not None:
                # CLI provides unit-normalized vectors.
                dense = float(self.vectors[i] @ query_vector)
                if facets:
                    facet_scores = [float(self.vectors[i] @ vector) for vector in query_vectors[1:]]
                    if any(not math.isfinite(score) for score in facet_scores):
                        raise ValueError("nonfinite facet similarity")
                    dense = .70 * dense + .30 * (sum(facet_scores) / len(facet_scores))
                if not math.isfinite(dense):
                    raise ValueError("nonfinite embedding similarity")
            eligible.append((i, state, reasons, lexical, dense))
        # Reciprocal rank fusion: no incompatible listing can win on similarity.
        lex_rank, dense_rank = {}, {}
        for tier in ("compatible", "review"):
            tier_rows = [x for x in eligible if x[1] == tier]
            lex_order = sorted((x for x in tier_rows if x[3] > 0), key=lambda x: (-x[3], self.rows[x[0]]["listing_key"]))
            lex_rank.update({x[0]: rank for rank, x in enumerate(lex_order, 1)})
            dense_order = sorted((x for x in tier_rows if x[4] is not None), key=lambda x: (-x[4], self.rows[x[0]]["listing_key"]))
            dense_rank.update({x[0]: rank for rank, x in enumerate(dense_order, 1)})
        groups = {"compatible": [], "review": []}
        for i, state, reasons, lexical, dense in eligible:
            row = self.rows[i]
            score = (1 / (60 + lex_rank[i]) if i in lex_rank else 0) + (1 / (60 + dense_rank[i]) if i in dense_rank else 0)
            feature_evidence_count = sum(_feature_evidence(row, term) is True
                                         for term in profile.get("required_features", []))
            feature_evidence_count += sum(_feature_evidence(row, term) is False
                                          for term in profile.get("excluded_features", []))
            preferred_evidence_count = sum(_feature_evidence(row, term) is True
                                           for term in profile.get("preferred_features", []))
            # Text-only sea-view claims are discovery evidence, not verified
            # visual evidence. Prefer them to listings without such a claim.
            suggestive_count = int(state == "review" and _VIEW_FEATURE in profile.get("required_features", [])
                                   and _listing_view_evidence(row) is True)
            groups[state].append({"listing_key": row["listing_key"], "source_type": row.get("source_type"),
                "suggestive_evidence_count": suggestive_count,
                "preferred_evidence_count": preferred_evidence_count,
                "source_group": property_source_group(row),
                "feature_evidence_count": feature_evidence_count,
                "internal_availability_state": row.get("internal_availability_state", row.get("availability_state")),
                "internal_available": row.get("internal_available") is True,
                "source_update_fresh": row.get("source_update_fresh"),
                "source_update_age_days": row.get("source_update_age_days"),
                "source_updated_at": row.get("source_updated_at"),
                "source_update_field": row.get("source_update_field"),
                "publication_state": row.get("publication_state"),
                "published": row.get("published"),
                "url": public_url(row.get("canonical_url")), "price_clp": normalized_price_clp(row),
                "price_uf": row.get("price_uf"), "price_currency": row.get("price_currency"),
                "price_valid": row.get("price_valid"), "price_status": row.get("price_status"),
                "price_conversion_date": row.get("price_conversion_date"),
                "price_conversion_source": row.get("price_conversion_source"),
                "price_conversion_uf_clp": row.get("price_conversion_uf_clp"),
                "attributes": {key: number((row.get("attributes") or {}).get(key))
                               for key in ATTRIBUTES
                               if number((row.get("attributes") or {}).get(key)) is not None},
                "commune": row.get("commune"),
                "property_type": row.get("property_type"), "title": public_text(row.get("title")),
                "description_excerpt": public_text(row.get("description"))[:240],
                "features": public_value(row.get("features") or {}),
                "source_portal": public_text(row.get("source_portal")),
                "source_updated_at": row.get("source_updated_at"),
                "score": score, "bm25": lexical, "cosine": dense, "review_reasons": reasons})
        for group in groups.values():
            source_order = {key: index for index, key in enumerate(
                profile.get("source_order", SOURCE_PRIORITY_ORDER))}
            group.sort(key=lambda x: (source_order.get(x["source_group"], len(source_order)),
                                      -x["feature_evidence_count"],
                                      -x["preferred_evidence_count"], -x["suggestive_evidence_count"],
                                      -x["score"],
                                      x["price_clp"] if number(x["price_clp"]) else math.inf,
                                      x["listing_key"]))
            if self.reranker and group and terms:
                # Rerank separately within each safety tier. Never promote
                # an unverified row to compatible or reintroduce exclusions.
                # Rerank a bounded pool for every source that contributes to
                # the requested window, not just leftovers of the first source.
                visible_sources = {x["source_group"] for x in group[:limit]}
                head, source_counts = [], Counter()
                for item in group:
                    source = item["source_group"]
                    if source in visible_sources and source_counts[source] < max(limit, self.rerank_pool):
                        head.append(item)
                        source_counts[source] += 1
                scores = list(self.reranker.score(ranking_query,
                              [self.text_by_key[x["listing_key"]] for x in head]))
                if len(scores) != len(head) or any(not math.isfinite(float(s)) for s in scores):
                    raise ValueError("invalid reranker scores")
                for item, score in zip(head, scores):
                    item["reranker_score"] = float(score)
                head.sort(key=lambda x: (source_order.get(x["source_group"], len(source_order)),
                                         -x["feature_evidence_count"],
                                         -x["preferred_evidence_count"], -x["suggestive_evidence_count"],
                                         -x["reranker_score"], -x["score"], x["listing_key"]))
                reranked_keys = {item["listing_key"] for item in head}
                remaining = [item for item in group if item["listing_key"] not in reranked_keys]
                group[:] = sorted(head + remaining, key=lambda x: (
                    source_order.get(x["source_group"], len(source_order)),
                    -x["feature_evidence_count"], -x["preferred_evidence_count"], -x["suggestive_evidence_count"],
                    "reranker_score" not in x))
        return {"mode": "hybrid" if query_vector is not None else "lexical",
                "reranked": self.reranker is not None and bool(terms),
                "scanned": len(self.rows), "excluded": dict(rejected),
                "compatible_count": len(groups["compatible"]), "review_count": len(groups["review"]),
                "compatible": groups["compatible"][:limit], "review": groups["review"][:limit]}
