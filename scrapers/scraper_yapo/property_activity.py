"""V18 deterministic property-level publisher activity.

Different listing IDs do not establish different properties. Unknown facts
remain unknown. Never merge publishers based on a fuzzy name or a common
address. Evidence is limited to attributable real-estate ads.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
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
    return {"title": title, "location": loc, "address": address,
            "category": _category(row), "prices": prices,
            "description": _description(row)}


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
        if a["address"] == b["address"]:
            return "SAME", "same_explicit_address"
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
        return "SAME", "same_specific_title_commune_price"
    da, db = a["description"], b["description"]
    if same_loc and len(da) >= 80 and len(db) >= 80 and (da in db or db in da):
        return "SAME", "same_substantive_description"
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
        if len(differences) >= 2 and not same_title:
            return "DISTINCT", "different_comparable_facts:" + ",".join(differences)
    return "UNKNOWN", "insufficient_distinct_property_evidence"


def _eligible(row):
    return (str(row.get("html_validation_status") or "").upper() not in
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
    if ev:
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
                  "sources": sorted(set(item["sources"]))}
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
                      str(rail.get("status") or "").lower() in {"blocked","invalid","error","identity_mismatch","unavailable"})
    return {"distinct": distinct, "duplicates": duplicates, "unknown": unknown,
            "attributed_count": len(candidates), "unresolved": unresolved,
            "profile_enumeration_complete": bool(profile and profile.get("profile_enumeration_complete")),
            "policy": "distinct_properties_not_listing_ids"}
