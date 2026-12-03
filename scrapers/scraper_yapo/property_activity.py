"""V18 deterministic property-level publisher activity.

Different listing IDs do not establish different properties. Unknown facts
remain unknown. Never merge publishers based on a fuzzy name or a common
address. Evidence is limited to attributable real-estate ads.
"""
from __future__ import annotations

import re
import json
import hashlib
from difflib import SequenceMatcher
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit
from .classifier_rules import (
    normalize_text, _publisher_more_ads_evidence, _fresh_exact_profile_context,
    is_removed_listing,
)


def _norm(value):
    return normalize_text(str(value or "")).strip()


def _value(row, *keys):
    return next((row.get(k) for k in keys if row.get(k) not in (None, "", [], {})), "")


def _num(value):
    try:
        return float(value) if value not in (None, "") else None
    except (ValueError, TypeError):
        return None


def _card_location(text):
    # Legacy compact cards contain e.g. "$ 270.000 Región Metropolitana,
    # Santiago 1 1 37 m²". Require an explicit region/comma boundary.
    # Never interpret a place mentioned in a description as the card location.
    match = re.search(
        r"(?:Regi[oó]n\s+(?:Metropolitana(?:\s+de\s+Santiago)?|de\s+[^,]+)|"
        r"Arica y Parinacota|Tarapac[aá]|Antofagasta|Atacama|Coquimbo|"
        r"Valpara[ií]so|O['’]Higgins|Maule|Ñuble|Biob[ií]o|"
        r"Araucan[ií]a|Los R[ií]os|Los Lagos|Ays[eé]n|Magallanes)"
        r"\s*,\s*([A-Za-zÁÉÍÓÚÜÑáéíóúüñ'’ -]+?)(?=\s+\d|$)",
        str(text or ""), re.I)
    return _norm(match.group(1)) if match else ""


@lru_cache(maxsize=1)
def _commune_aliases():
    """Load the repository's 346-commune geography catalog when present."""
    path = Path(__file__).resolve().parents[2] / "static" / "geo" / "chile-comunas.geojson"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    aliases = {}
    for feature in data.get("features", []):
        name = str((feature.get("properties") or {}).get("Comuna") or "").strip()
        if name:
            aliases[_norm(name)] = name
    return aliases


def geographic_mismatch(row):
    """Find a directly stated property commune that contradicts the listing."""
    listing_commune = _norm(_value(row, "comuna", "comuna_slug", "search_commune"))
    if not listing_commune:
        return None
    description = _norm(_value(row, "description", "descripcion"))
    if not description:
        return None
    aliases = _commune_aliases()
    if not aliases:
        return None
    # A commune mention is considered only after a direct location phrase;
    # nearby places, travel references, and amenities are not location claims.
    cues = re.compile(r"\b(?:ubicad[oa]s?|situad[oa]s?|localizad[oa]s?|"
                      r"se encuentra|la propiedad esta|el inmueble esta|"
                      r"ubicacion(?: del inmueble)?|comuna de)\s+(?:en\s+)?(?:la\s+)?")
    ordered = sorted(aliases.items(), key=lambda item: len(item[0]), reverse=True)
    for cue in cues.finditer(description):
        tail = description[cue.end():]
        for key, name in ordered:
            if not re.match(rf"{re.escape(key)}\b", tail):
                continue
            if key != listing_commune:
                return {"listing_commune": listing_commune, "description_commune": key,
                        "description_commune_label": name,
                        "evidence": description[cue.start():min(len(description), cue.end()+len(key))],
                        "source": "description_explicit_property_location"}
            break
    return None


def _category(row):
    raw = str(_value(row, "property_type", "tipo_propiedad"))
    if raw and _norm(raw) not in {"desconocido", "unknown"}:
        return _norm(raw)
    path = urlsplit(str(_value(row, "url", "canonical_url"))).path.lower().split("/")
    category = next((x for x in path if x.startswith("bienes-raices-")), "")
    for marker, label in (("apartamentos", "departamento"), ("departamentos", "departamento"),
                          ("casas", "casa"), ("lotes-y-terrenos", "terreno"),
                          ("oficinas", "oficina"), ("comercios", "local comercial")):
        if marker in category:
            return label
    return ""


def _price(row):
    for key, currency in (("precio_uf", "UF"), ("precio_clp", "CLP")):
        value = _num(row.get(key))
        if value and value > 0:
            yield currency, value
    raw = str(_value(row, "price", "price_raw", "precio_raw", "card_text", "title"))
    match = re.search(r"(UF|\$)\s*(\d[\d.,]*)", raw, re.I)
    if match:
        token = match.group(2)
        try:
            value = float(token.replace(".", "").replace(",", "."))
            if value > 0:
                yield "UF" if match.group(1).upper() == "UF" else "CLP", value
        except ValueError:
            pass


def _description(row):
    return _norm(_value(row, "description", "descripcion"))


def _facts(row):
    title = _norm(_value(row, "title", "titulo"))
    raw_card = str(row.get("card_text") or row.get("title") or "")
    loc = _norm(_value(row, "comuna_slug", "comuna"))
    if loc and "," in str(_value(row, "comuna_slug", "comuna")):
        loc = _norm(str(_value(row, "comuna_slug", "comuna")).rsplit(",", 1)[-1])
    loc = loc or _card_location(raw_card)
    # A legacy card's price, region and room metrics are not its actual title.
    if _card_location(row.get("title")) and re.search(r"(?:UF|\$)\s*\d", str(row.get("title") or ""), re.I):
        title = ""
    address = _norm(row.get("direccion_exacta"))
    if address in {"", "sin direccion", "no disponible", "n a", "maipu"}:
        address = ""
    prices = {}
    for currency, value in _price(row):
        prices.setdefault(currency, value)
    card = str(row.get("card_text") or row.get("title") or "")
    metrics = _card_metrics(card)
    description = _description(row)
    bedroom = _num(_value(row, "dormitorios", "bedrooms"))
    bathroom = _num(_value(row, "banos", "bathrooms"))
    if bedroom is None:
        m = re.search(r"\b(\d+)\s+(?:dormitorios?|habitaciones?)\b", description)
        bedroom = _num(m.group(1)) if m else metrics.get("bedrooms")
    if bathroom is None:
        m = re.search(r"\b(\d+)\s+baños?\b", description)
        bathroom = _num(m.group(1)) if m else metrics.get("bathrooms")
    unit = ""
    unit_match = re.search(r"\b(?:depto(?:rtamento)?|dpto|unidad|unit)\s*(?:n[ºo.]?\s*)?([a-z0-9-]+)\b|#\s*([a-z0-9-]+)\b", address)
    if unit_match:
        unit = next((part for part in unit_match.groups() if part), "")
    address_base = re.sub(r"\b(?:depto(?:rtamento)?|dpto|unidad|unit)\s*(?:n[ºo.]?\s*)?[a-z0-9-]+\b|#\s*[a-z0-9-]+\b", " ", address)
    address_base = re.sub(r"\s+", " ", address_base).strip()
    return {"title": title, "location": loc, "address": address,
            "address_base": address_base, "unit": unit,
            "category": _category(row), "prices": prices,
            "bedrooms": bedroom, "bathrooms": bathroom,
            "built_area_m2": _num(_value(row, "m2_construidos", "built_m2")),
            "total_area_m2": _num(_value(row, "m2_totales", "superficie_total", "total_m2")),
            "operation": _norm(_value(row, "operation", "operacion")),
            "card_area_m2": metrics.get("area_m2"),
            "description": description}


def _card_metrics(text):
    raw = str(text or "")
    location = re.search(
        r"(?:Regi[oó]n\s+(?:Metropolitana(?:\s+de\s+Santiago)?|de\s+[^,]+)|"
        r"Arica y Parinacota|Tarapac[aá]|Antofagasta|Atacama|Coquimbo|"
        r"Valpara[ií]so|O['’]Higgins|Maule|Ñuble|Biob[ií]o|Araucan[ií]a|"
        r"Los R[ií]os|Los Lagos|Ays[eé]n|Magallanes)\s*,\s*"
        r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ'’ -]+?(?=\s+\d|$)", raw, re.I)
    if not location:
        return {}
    suffix = raw[location.end():]
    m = re.match(r"\s+(\d+)\s+(\d+)\s+([\d.,]+)\s*m(?:²|2)\b", suffix, re.I)
    if not m:
        return {}
    area = m.group(3)
    if "," in area:
        area = area.replace(".", "").replace(",", ".")
    elif area.count(".") > 1:
        area = area.replace(".", "")
    elif area.count(".") == 1 and len(area.rsplit(".", 1)[1]) == 3:
        area = area.replace(".", "")
    return {"bedrooms": _num(m.group(1)), "bathrooms": _num(m.group(2)),
            "area_m2": _num(area)}


def _auditable_facts(row):
    facts = _facts(row)
    description = facts.pop("description", "")
    facts["description_length"] = len(description)
    facts["description_sha256"] = hashlib.sha256(description.encode("utf-8")).hexdigest() if description else ""
    facts["url"] = str(_value(row, "canonical_url", "url"))
    facts["availability_observed"] = str(row.get("availability_status") or "NO_VERIFICADO")
    facts["availability_checked_at"] = str(row.get("availability_checked_at") or "")
    return facts


_GENERIC_TITLE = re.compile(r"^(?:(?:se )?vende |venta de |en venta |arriendo de )?(?:casa|departamento|propiedad|terreno|parcela)(?: en [a-z ]+| de \d+ (?:dormitorios|dorm|habitaciones))?$")


def compare_properties(left, right):
    """Return DISTINCT, SAME, or UNKNOWN with auditable positive evidence.

    SAME means a probable republication for routing, not legal identity.
    Price changes or different titles alone never establish another property.
    """
    a, b = _facts(left), _facts(right)
    if left.get("listing_id") and str(left.get("listing_id")) == str(right.get("listing_id") or ""):
        return "SAME", "same_listing_id"
    same_loc = bool(a["location"] and a["location"] == b["location"])
    if a["location"] and b["location"] and not same_loc:
        return "DISTINCT", "different_explicit_commune"
    if same_loc and a["address"] and b["address"]:
        if a["address_base"] and a["address_base"] == b["address_base"] and a["unit"] and b["unit"]:
            if a["unit"] != b["unit"]:
                return "DISTINCT", "different_explicit_unit"
            return "SAME", "same_explicit_address_and_unit"
        if a["address"] == b["address"] and a["category"] == b["category"] == "casa":
            return "SAME", "same_explicit_house_address"
        # Street number + street text, not a bare locality or building name.
        if re.search(r"\b\d{2,}\b", a["address"]) and re.search(r"\b\d{2,}\b", b["address"]):
            return "DISTINCT", "different_explicit_address"
    if same_loc and a["category"] and b["category"] and a["category"] != b["category"]:
        # A property might have a house and land listing; category alone is
        # not decisive if address or strong descriptive evidence agree.
        if not ({a["category"], b["category"]} <= {"casa", "terreno", "parcela"}):
            return "DISTINCT", "different_property_category"
    common = set(a["prices"]) & set(b["prices"])
    same_price = any(abs(a["prices"][k] - b["prices"][k]) <= max(a["prices"][k], b["prices"][k]) * .015
                     for k in common)
    same_title = bool(a["title"] and a["title"] == b["title"])
    generic = bool(same_title and _GENERIC_TITLE.fullmatch(a["title"]))
    if same_loc and same_title and same_price and not generic:
        matching_features = sum(
            a[key] is not None and a[key] == b[key]
            for key in ("bedrooms", "bathrooms", "built_area_m2", "total_area_m2", "card_area_m2")
        )
        if matching_features >= 2 and a["category"] and a["category"] == b["category"]:
            return "SAME", "same_specific_title_commune_price_and_feature"
    da, db = a["description"], b["description"]
    if same_loc and len(da) >= 100 and len(db) >= 100 and SequenceMatcher(None, da, db).ratio() >= .97:
        return "SAME", "near_identical_substantive_description"
    # Same price, generic title, or differing ad ID is not enough to decide.
    # Distinct within a commune needs an address, a category, or comparable
    # detailed facts. Keep uncertain if metadata are sparse.
    if same_loc:
        differences = []
        for keys, name, threshold in (
            (("dormitorios", "bedrooms"), "bedrooms", 1),
            (("banos", "bathrooms"), "bathrooms", 1),
            (("m2_totales", "superficie_total"), "total_area", 25),
            (("m2_construidos",), "built_area", 20),
        ):
            x, y = _num(_value(left, *keys)), _num(_value(right, *keys))
            if x is not None and y is not None and x > 0 and y > 0 and abs(x-y) >= threshold:
                if "area" not in name or abs(x-y) / max(x,y) >= .2:
                    differences.append(name)
        if len(differences) >= 2:
            return "DISTINCT", "different_comparable_facts:" + ",".join(differences)
    return "UNKNOWN", "insufficient_distinct_property_evidence"


def _eligible(row):
    url = str(_value(row, "canonical_url", "url") or "")
    path = urlsplit(url).path.lower()
    explicit_non_re = bool(path and "bienes-raices-" not in path)
    explicit_type = _norm(_value(row, "property_type", "tipo_propiedad"))
    non_re_types = {"automovil", "auto", "vehiculo", "celular", "electronica", "producto", "servicio"}
    return (not explicit_non_re and explicit_type not in non_re_types
            and str(row.get("html_validation_status") or "").upper() not in
            {"BLOCKED", "INVALID", "NOT_CHECKED_AFTER_PORTAL_BLOCK"}
            and str(row.get("availability_status") or "").upper() not in
            {"RETIRADO", "DESACTIVADO", "INACTIVO", "AD_REMOVED", "REMOVED"}
            and not is_removed_listing(row))


def assess_activity(row, peers=(), details_by_id=None):
    """Audit every attributable candidate, preferring full same-profile details."""
    current = str(row.get("listing_id") or "")
    pid = str(row.get("seller_profile_id") or "").strip()
    candidates = {}
    conflicts = set()
    def add(item, source):
        if not isinstance(item, dict):
            return
        ad_id = str(item.get("listing_id") or "")
        if not ad_id.isdigit() or ad_id == current or not _eligible(item):
            return
        item_pid = str(item.get("seller_profile_id") or "")
        if pid and item_pid and item_pid != pid:
            conflicts.add(ad_id)
            return
        existing = candidates.setdefault(ad_id, {"facts": {}, "sources": []})
        existing["sources"].append(source)
        # Only nonempty values; later full details supersede raw card text.
        existing["facts"].update({k: v for k,v in item.items() if v not in (None,"",[],{})})
        existing["facts"]["listing_id"] = ad_id
    rail = row.get("publisher_more_ads") or {}
    ev = _publisher_more_ads_evidence(row)
    rail_profile_id = str(rail.get("publisher_profile_id") or "").strip()
    rail_identity_verified = bool(pid.isdigit() and rail_profile_id.isdigit() and rail_profile_id == pid)
    publisher_name = _norm(rail.get("publisher_name"))
    heading = _norm(rail.get("heading_text"))
    heading_verified = bool(publisher_name and heading.startswith("mas anuncios de " + publisher_name))
    if not heading_verified:
        ev = None
    if ev and rail_identity_verified:
        verified = set(str(x) for x in rail.get("real_estate_listing_ids") or []) & set(ev[0]["listing_ids"])
        cards = {str(x.get("listing_id") or ""): x for x in rail.get("real_estate_listing_cards") or [] if isinstance(x,dict)}
        for ad_id in verified:
            add({"listing_id": ad_id, **cards.get(ad_id, {})}, "attributed_seller_rail")
    profile = _fresh_exact_profile_context(row)
    if profile:
        for item in profile.get("observed_listings") or []:
            add(item, "exact_seller_profile")
    now = datetime.now(timezone.utc)
    for item in row.get("publisher_history") or []:
        if not isinstance(item,dict) or not pid or str(item.get("seller_profile_id") or "") != pid:
            continue
        try:
            stamp = datetime.fromisoformat(str(item.get("observed_at") or "").replace("Z","+00:00"))
            if stamp.tzinfo is None or not now-timedelta(days=90) <= stamp <= now+timedelta(minutes=5):
                continue
        except (ValueError,TypeError):
            continue
        add(item, "exact_profile_history_90d")
    if pid.isdigit():
        for item in peers:
            if str(item.get("seller_profile_id") or "") == pid:
                add(item, "exact_profile_current_batch")
    # Cross-check card IDs against every available verified detail in the batch.
    # A conflicting profile is not evidence about this advertiser.
    for ad_id in list(candidates):
        detail = (details_by_id or {}).get(ad_id)
        if not isinstance(detail, dict):
            continue
        other_pid = str(detail.get("seller_profile_id") or "")
        if pid and other_pid and other_pid != pid:
            conflicts.add(ad_id)
        elif pid and other_pid == pid:
            if _eligible(detail):
                add(detail, "verified_detail_current_batch")
            else:
                conflicts.add(ad_id)
    distinct, duplicates, unknown = [], [], []
    for ad_id, item in sorted(candidates.items()):
        if ad_id in conflicts:
            verdict, why = "UNKNOWN", "conflicting_profile_identity"
        else:
            verdict, why = compare_properties(row, item["facts"])
            if verdict == "DISTINCT" and set(item["sources"]) == {"exact_profile_history_90d"}:
                # Historical activity cannot establish a second currently offered
                # property without an attributed rail, profile or batch observation.
                verdict, why = "UNKNOWN", "historical_distinct_property_not_currently_observed"
        record = {"listing_id": ad_id, "reason": why,
                  "sources": sorted(set(item["sources"])),
                  "property_facts": _auditable_facts(item["facts"])}
        {"DISTINCT": distinct, "SAME": duplicates, "UNKNOWN": unknown}[verdict].append(record)
    # Count-only or unverified seller rails are unresolved, not negative evidence.
    count = rail.get("real_estate_listing_count", 0) or 0
    raw_rail_ids = {str(x) for x in rail.get("real_estate_listing_ids") or [] if str(x).isdigit() and str(x) != current}
    try:
        count = int(count)
    except (ValueError,TypeError):
        count = 1
    local_count = (row.get("publisher_profile_context") or {}).get("local_batch_distinct_listing_count", 0)
    try:
        local_extra = max(0, int(local_count or 0) - 1)
    except (ValueError, TypeError):
        local_extra = 0
    unresolved = bool(unknown or conflicts or count > len(candidates) or raw_rail_ids - set(candidates) or local_extra > len(candidates) or
                      (ev and not rail_identity_verified) or
                      str(rail.get("status") or "").lower() in {"blocked","invalid","error","identity_mismatch","unavailable"})
    return {"distinct": distinct, "duplicates": duplicates, "unknown": unknown,
            "attributed_count": len(candidates), "unresolved": unresolved,
            "rail_identity_verified": rail_identity_verified,
            "rail_heading_verified": heading_verified,
            "profile_enumeration_complete": bool(profile and profile.get("profile_enumeration_complete")),
            "policy": "distinct_properties_not_listing_ids"}
