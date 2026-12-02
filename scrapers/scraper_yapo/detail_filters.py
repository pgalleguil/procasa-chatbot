"""Strict optional detail filters; no speculative Yapo URL tokens."""
from decimal import Decimal, InvalidOperation
import re
import unicodedata

RANGES = {
    "bedrooms": ("dormitorios", "rooms", "bedrooms"),
    "bathrooms": ("banos", "baños", "bathrooms"),
    "parking": ("estacionamientos", "parking", "garages"),
    "built_m2": ("m2_construidos", "superficie_construida"),
    "total_m2": ("m2_totales", "superficie_total"),
}
TEXT_KEYS = ("keywords", "exclude")
def fold(value):
    return " ".join(unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().lower().split())

def normalize_filters(raw):
    if not isinstance(raw, dict):
        raise ValueError("Filtros avanzados inválidos.")
    result = {}
    for key, pair in raw.items():
        if key in TEXT_KEYS:
            if not isinstance(pair, str) or len(pair) > 500:
                raise ValueError("Palabras clave inválidas.")
            terms = [fold(v) for v in pair.split(",") if fold(v)]
            if terms:
                result[key] = ", ".join(terms)
            continue
        if key not in RANGES or not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("Filtro avanzado desconocido.")
        vals = []
        for value in pair:
            if value in (None, ""):
                vals.append(None)
                continue
            try:
                n = Decimal(str(value))
                if not n.is_finite() or n < 0 or n > 100000000 or (key in {"bedrooms", "bathrooms", "parking"} and n != n.to_integral_value()):
                    raise ValueError
            except (InvalidOperation, ValueError):
                raise ValueError("Rango inválido: " + key) from None
            vals.append(format(n, "f"))
        if all(v is None for v in vals):
            continue
        if None not in vals and Decimal(vals[0]) > Decimal(vals[1]):
            raise ValueError("Mínimo superior al máximo: " + key)
        result[key] = vals
    return result

AREA_LABELS = {
    "built_m2": {"superficie construida", "area construida", "m2 construido", "m2 construidos", "m2 construida", "metros cuadrados construidos"},
    "total_m2": {"superficie total", "area total", "m2 total", "m2 totales", "superficie terreno", "superficie de terreno", "area terreno", "terreno", "metros cuadrados totales"},
}

def _area_value(key, extracted, lookup):
    # Legacy enrich.py aliases useful area to m2_construidos. Prefer the
    # explicit portal labels and never interpret useful area as built area.
    attributes = extracted.get("attributes") or extracted.get("raw_attributes") or {}
    if not isinstance(attributes, dict):
        attributes = {}
    candidates = []
    for label, raw in attributes.items():
        normalized = fold(label).replace("²", "2")
        if normalized in AREA_LABELS[key]:
            value = lookup({"area": raw}, ("area",))
            if value is not None:
                candidates.append(value)
    if candidates:
        return candidates[0] if len(set(candidates)) == 1 else None
    # A dedicated unambiguous structured field is allowed, but the legacy
    # normalized m2_construidos/m2_totales values have ambiguous provenance.
    explicit = "superficie_construida" if key == "built_m2" else "superficie_total"
    if extracted.get(explicit) is not None and not attributes:
        return lookup({explicit: extracted[explicit]}, (explicit,))
    return None

def check_detail_filters(filters, extracted, lookup):
    checks = {}
    for key, pair in filters.items():
        if key in TEXT_KEYS:
            title = extracted.get("title") or extracted.get("titulo") or ""
            description = extracted.get("description") or extracted.get("descripcion") or ""
            text = fold(str(title) + " " + str(description))
            complete = bool(description) and not extracted.get("descripcion_is_truncated")
            terms = [v.strip() for v in pair.split(",")]
            found = [v for v in terms if re.search(r"(?<!\w)" + re.escape(v) + r"(?!\w)", text)]
            if key == "keywords":
                status = "pasa" if len(found) == len(terms) else "fuera_de_filtro" if complete else "pendiente"
            else:
                status = "fuera_de_filtro" if found else "pasa" if complete else "pendiente"
            checks["detail_" + key] = {"status": status, "matched_terms": found, "source": "title_description", "text_complete": complete}
            continue
        observed = _area_value(key, extracted, lookup) if key in AREA_LABELS else lookup(extracted, RANGES[key])
        low, high = (Decimal(v) if v is not None else None for v in pair)
        status = "pendiente" if observed is None else "pasa" if (low is None or observed >= low) and (high is None or observed <= high) else "fuera_de_filtro"
        checks["detail_" + key] = {"status": status, "observed": str(observed) if observed is not None else None, "source_fields": list(RANGES[key]), "minimum": pair[0], "maximum": pair[1]}
    return checks
