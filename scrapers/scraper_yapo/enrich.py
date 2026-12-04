import re
import unicodedata
from typing import Any
from urllib.parse import urlparse

# Surface values have a different contract from prices. In particular 130.000
# may be a portal decimal representation; do not blindly multiply by 1000.
def _area_number(value):
    match = re.search(r"(?<![\d.,])\d+(?:[.,]\d+)*", str(value or ""))
    if not match:
        return None
    token = match.group()
    if "," in token and "." in token:
        decimal = "," if token.rfind(",") > token.rfind(".") else "."
        token = token.replace("." if decimal == "," else ",", "").replace(decimal, ".")
    elif token.count(".") > 1 or token.count(",") > 1:
        token = token.replace(".", "").replace(",", "")
    elif re.fullmatch(r"\d{1,3}[.,]\d{3}", token):
        # Chilean area listings commonly use 1.500 m² for one thousand five
        # hundred square metres. A single three-digit group is a thousands
        # separator in this domain; decimal areas remain supported otherwise.
        token = token.replace(".", "").replace(",", "")
    else:
        token = token.replace(",", ".")
    try:
        value = float(token)
        return value if value > 0 else None
    except ValueError:
        return None


def reconcile_surfaces(parsed):
    """Keep explicitly labelled built/land areas separate, and preserve conflicts."""
    from html import unescape
    attrs = parsed.get("attributes") or {}
    def norm(value):
        value = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode().lower()
        return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", value)).strip()
    aliases = {
        "built": {"superficie construida", "superficie construida util", "area construida", "m2 construido", "m2 construidos", "superficie de construccion"},
        "total": {"superficie total", "area total", "superficie terreno", "superficie del terreno", "area del terreno", "terreno", "m2 total", "m2 totales"},
        "usable": {"superficie util", "area util", "util"},
    }
    evidence = {"built": [], "total": [], "usable": []}
    for label, value in attrs.items():
        for kind, names in aliases.items():
            if norm(label) in names:
                number = _area_number(value)
                if number is not None:
                    evidence[kind].append({"value": number, "source": "listing_attribute:" + norm(label)})
    raw = unescape(str(parsed.get("description") or parsed.get("descripcion") or ""))
    text = unicodedata.normalize("NFKD", re.sub(r"<[^>]*>", " ", raw)).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z0-9.,]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    units = r"(?:m2|mt2|mts2|m\s*2|metros cuadrados)"
    number = r"(\d+(?:[.,]\d+)*)"
    labels = {"built": r"(?:(?:superficie|area)\s+construida(?:\s*(?:\([^)]*\)|util|habitable))?|construccion|construidos?|construidas?)",
              "total": r"(?:(?:superficie|area)\s+total(?:\s+del?\s+terreno)?|superficie\s+(?:del?|de)\s+terreno|terreno(?:\s+total)?|totales)",
              "usable": r"(?:(?:superficie|area)\s+util|utiles)"}
    # m2 -> explicit label, or label -> m2. No unlabelled m2 guesses.
    for kind, label in labels.items():
        for pattern in (
            rf"(?<![\d.,]){number}\s*{units}\s+(?:de\s+)?{label}\b",
            rf"\b{label}\s*(?:de|:)?\s*{number}\s*{units}\b",
        ):
            for m in re.finditer(pattern, text):
                value = _area_number(m.group(1))
                item = {"value": value, "source": "description_explicit_area"}
                if value is not None and item not in evidence[kind]:
                    evidence[kind].append(item)
    issues = []
    def resolve(kind):
        candidates = evidence[kind]
        stated = {x["value"] for x in candidates if x["source"] == "description_explicit_area"}
        structured = {x["value"] for x in candidates if x["source"].startswith("listing_attribute:")}
        if len(stated) == 1 and len(structured) == 1:
            stated_value, structured_value = next(iter(stated)), next(iter(structured))
            if abs(stated_value - structured_value) <= max(stated_value, structured_value) * .015:
                return stated_value
        # A single explicit value can clarify a mislabeled portal attribute,
        # but a conflicting value is held for review, not silently overwritten.
        if len(stated) > 1 or len(structured) > 1 or (stated and structured and stated != structured):
            issues.append("surface_" + kind + "_conflict")
            return None
        values = stated or structured
        return next(iter(values)) if len(values) == 1 else None
    built, total, usable = resolve("built"), resolve("total"), resolve("usable")
    explicit_built = {x["value"] for x in evidence["built"] if x["source"] == "description_explicit_area"}
    explicit_total = {x["value"] for x in evidence["total"] if x["source"] == "description_explicit_area"}
    structured_built = {x["value"] for x in evidence["built"] if x["source"].startswith("listing_attribute:")}
    # Some Yapo cards copy the land area into the built-area attribute. When
    # the complete description labels both surfaces and the portal's built
    # value exactly equals the stated land area, trust the two explicit labels
    # while preserving a traceable mismatch flag.
    if len(explicit_built) == len(explicit_total) == len(structured_built) == 1:
        stated_built, stated_total, portal_built = next(iter(explicit_built)), next(iter(explicit_total)), next(iter(structured_built))
        if stated_built != stated_total and portal_built == stated_total:
            built, total = stated_built, stated_total
            issues.append("surface_built_portal_value_matches_explicit_total")
    parsed.update(m2_construidos=built, m2_totales=total,
                  superficie_total=total, superficie_util=usable,
                  surface_evidence=evidence, surface_validation_issues=issues)
    # For an ordinary house, flag a huge value rather than assuming it is
    # a decimal error. Large plots are allowed; no global land-area ceiling.
    if parsed.get("tipo_propiedad") == "casa" and built is not None and built > 10000:
        parsed["m2_construidos"] = None
        issues.append("house_built_area_implausible")
    return parsed


def _enrich_property_fields(parsed: dict[str, Any], url: str, uf_valor_clp: float, uf_fecha: str) -> dict[str, Any]:
    # URL extraction
    parsed["listing_id"] = ""
    parsed["operacion"] = ""
    parsed["tipo_propiedad"] = ""
    
    if url:
        m = re.search(r'/(\d+)$', url)
        if m:
            parsed["listing_id"] = m.group(1)
        
        low_url = url.lower()
        if "venta" in low_url:
            parsed["operacion"] = "venta"
        elif "alquiler" in low_url or "arriendo" in low_url:
            if "temporada" in low_url:
                parsed["operacion"] = "arriendo_temporada"
            else:
                parsed["operacion"] = "arriendo"
                
        if "casa" in low_url:
            parsed["tipo_propiedad"] = "casa"
        elif "apartamento" in low_url or "departamento" in low_url:
            parsed["tipo_propiedad"] = "departamento"
        elif "lote" in low_url or "terreno" in low_url or "sitio" in low_url:
            parsed["tipo_propiedad"] = "sitio"
        elif "parcela" in low_url:
            parsed["tipo_propiedad"] = "parcela"
        elif "oficina" in low_url:
            parsed["tipo_propiedad"] = "oficina"
        elif "local" in low_url or "bodega" in low_url:
            parsed["tipo_propiedad"] = "local/bodega"
        elif "estacionamiento" in low_url:
            parsed["tipo_propiedad"] = "estacionamiento"

    # Attributes extraction
    attrs = parsed.get("attributes", {})
    
    # Comuna and region from title or body if not in attrs? Yapo usually puts it in breadcrumbs or location.
    # We will try to parse basic fields from attrs
    def get_attr(*keys) -> str:
        def norm(value: str) -> str:
            value = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii")
            return re.sub(r"\s+", " ", value.lower()).strip()
        for k in keys:
            for ak, av in attrs.items():
                if norm(k) in norm(ak):
                    return str(av)
        return ""

    # Normalization
    def parse_int(val: str) -> int | None:
        m = re.search(r'\d+', str(val))
        return int(m.group()) if m else None

    def parse_float(val: str) -> float | None:
        v = str(val).replace(".", "").replace(",", ".")
        m = re.search(r'[\d.]+', v)
        if m:
            try:
                return float(m.group())
            except ValueError:
                pass
        return None

    parsed["comuna"] = get_attr("comuna", "ubicacion", "localizacion", "ciudad") or parsed.get("discovery_comuna", "")
    parsed["region"] = get_attr("region")
    
    # Never confuse update, construction, or scraping dates with publication.
    from scrapers.scraper_yapo.publication_date import normalize_publication_date, normalize_update_date
    candidates = list(parsed.get("publication_date_candidates") or [])
    for label, value in attrs.items():
        key = unicodedata.normalize("NFKD", str(label)).encode("ascii", "ignore").decode("ascii").lower().strip()
        if key in {"publicado", "publicado el", "fecha de publicacion", "fecha publicacion", "publicacion", "fecha de publicado"}:
            candidates.append({"raw": str(value), "source": "listing_attribute:" + key})
    parsed.update(normalize_publication_date(candidates))
    update_candidates = list(parsed.get("update_date_candidates") or [])
    for label, value in attrs.items():
        key = unicodedata.normalize("NFKD", str(label)).encode("ascii", "ignore").decode("ascii").lower().strip()
        if key in {"actualizado", "actualizada", "actualizado el", "actualizada el", "fecha de actualizacion", "ultima actualizacion"}:
            update_candidates.append({"raw": str(value), "source": "listing_attribute:" + key})
    parsed.update(normalize_update_date(update_candidates))

    parsed["dormitorios"] = parse_int(get_attr("dormitorio", "habitación", "habitacion"))
    parsed["banos"] = parse_int(get_attr("baño", "bano"))
    parsed["estacionamientos"] = parse_int(get_attr("estacionamiento"))
    reconcile_surfaces(parsed)
    parsed["gastos_comunes"] = parse_int(get_attr("gasto común", "gastos comunes"))
    parsed["direccion_exacta"] = get_attr("dirección", "direccion exact")

    # Price Normalization
    price_raw = parsed.get("price", "")
    parsed["precio_raw"] = price_raw
    parsed["precio_moneda_original"] = "UNKNOWN"
    parsed["precio_original_num"] = None
    parsed["precio_uf"] = None
    parsed["precio_clp"] = None
    parsed["uf_valor_usado"] = uf_valor_clp
    parsed["uf_fecha"] = uf_fecha
    parsed["precio_validacion"] = ""
    parsed["precio_detectado_alternativo"] = ""
    parsed["precio_conversion_source"] = "ENV"

    if price_raw:
        # Check if UF
        low_price = price_raw.lower()
        if "uf" in low_price:
            parsed["precio_moneda_original"] = "UF"
        elif "$" in low_price or "clp" in low_price or "pesos" in low_price:
            parsed["precio_moneda_original"] = "CLP"

        num_val = parse_float(price_raw.replace("UF", "").replace("$", ""))
        parsed["precio_original_num"] = num_val

        if num_val is not None:
            if parsed["precio_moneda_original"] == "UF":
                parsed["precio_uf"] = num_val
                parsed["precio_clp"] = int(round(num_val * uf_valor_clp))
                
                # Validation: Plausibility
                if num_val > 100000:
                    parsed["precio_validacion"] = "sospechoso_uf_excesivo"
                    
                    # Try to find alternative price in description or body
                    body = parsed.get("body_text", "")
                    alt_m = re.search(r'(\d{1,3}(?:\.\d{3})*|\d+)\s*UF', body, re.I)
                    if not alt_m:
                        alt_m = re.search(r'UF\s*(\d{1,3}(?:\.\d{3})*|\d+)', body, re.I)
                        
                    if alt_m:
                        alt_val = parse_float(alt_m.group(1))
                        if alt_val and alt_val < 100000:
                            parsed["precio_detectado_alternativo"] = alt_m.group(0)
                            parsed["precio_validacion"] = "conflicto_precio_raw_vs_descripcion"
                            # Prefer plausible
                            parsed["precio_uf"] = alt_val
                            parsed["precio_clp"] = int(round(alt_val * uf_valor_clp))
                            parsed["precio_original_num"] = alt_val
                            
            elif parsed["precio_moneda_original"] == "CLP":
                parsed["precio_clp"] = int(num_val)
                parsed["precio_uf"] = round(num_val / uf_valor_clp, 2)

    return parsed
