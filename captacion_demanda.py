"""Interés observado por comuna, tipo y operación. Sin persistir mensajes ni contactos."""
import json
import re
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from comuna_utils import normalize_commune_canonical

CHILE = ZoneInfo("America/Santiago")
WINDOWS = (30, 60, 90, 120)
LABELS = {"alta": "Alta", "media": "Media", "normal": "Normal",
          "insuficiente": "Por confirmar", "sin_senal": "Sin consultas", "sin_datos": "Sin datos"}
KINDS = {"depto": "departamento", "local comercial": "local_comercial",
         "local": "local_comercial", "sitio": "terreno"}
_lock = threading.Lock()
_cache = {}


def segment(area, kind, operation):
    slug = normalize_commune_canonical(str(area or ""))
    kind = str(kind or "").strip().lower()
    op = str(operation or "").strip().lower()
    return ("santiago-centro" if slug == "santiago" else slug, KINDS.get(kind, kind),
            {"a": "arriendo", "v": "venta"}.get(op, op))


def doc_segment(doc):
    g = doc.get("gestion") or {}
    details = doc.get("details") or {}
    return segment(g.get("asignacion_comuna_slug") or doc.get("comuna_slug") or doc.get("comuna") or details.get("comuna") or details.get("comuna_norm"),
                   doc.get("tipo_propiedad") or details.get("tipo_propiedad") or doc.get("property_type") or details.get("tipo"),
                   doc.get("operacion") or doc.get("tipo_operacion") or doc.get("operation") or details.get("operacion") or details.get("tipo_operacion"))


@lru_cache(maxsize=1)
def communes():
    geo = Path(__file__).parent / "static/geo/chile-comunas.geojson"
    return {segment(f["properties"]["Comuna"], "", "")[0] for f in
            json.loads(geo.read_text(encoding="utf8"))["features"] if f["properties"].get("codregion")}


@lru_cache(maxsize=1)
def area_pattern():
    names = sorted(communes(), key=len, reverse=True)
    return re.compile(r"\b(?:" + "|".join(re.escape(n.replace("-", " ")) for n in names) + r")\b")


def request_segment(text):
    # Require a positive search, one explicit location, one kind and one operation.
    if not isinstance(text, str) or len(text) > 600 or "http" in text.lower():
        return
    s = (normalize_commune_canonical(re.sub(r"[,;:/]", " ", text)) or "").replace("-", " ")
    if not re.search(r"\b(busco|buscando|necesito|quiero|me interesa|tienen|quisiera)\b", s):
        return
    if re.search(r"\b(no|sin interes|ya encontre|ya compre|ya arrende|deje de buscar|corredor|corredora|excepto|menos|vendo|vender|ofrezco|propietario|publicar|tasar|arrendar mi|mi casa|mi departamento)\b", s):
        return
    areas = set(area_pattern().findall(s))
    kinds = {k for k, pat in (("departamento", r"\b(deptos?|dptos?|departamentos?)\b"),
                               ("casa", r"\bcasas?\b"), ("oficina", r"\boficinas?\b"),
                               ("terreno", r"\bterrenos?\b")) if re.search(pat, s)}
    ops = {k for k, pat in (("venta", r"\b(comprar|compra|venta)\b"),
                            ("arriendo", r"\b(arrendar|arriendo|alquilar)\b")) if re.search(pat, s)}
    if len(areas) == len(kinds) == len(ops) == 1:
        return segment(areas.pop(), kinds.pop(), ops.pop())


@lru_cache(maxsize=1)
def metro():
    geo = Path(__file__).parent / "static/geo/chile-comunas.geojson"
    return {segment(f["properties"]["Comuna"], "", "")[0] for f in
            json.loads(geo.read_text(encoding="utf8"))["features"] if str(f["properties"].get("codregion")) == "13"}


def coverage(db):
    return metro() & {segment(area, "", "")[0] for u in db.usuarios.find(
        {"is_active": True, "rol": "agente"}, {"comunas_interes_norm": 1})
        for area in (u.get("comunas_interes_norm") or []) if isinstance(area, str)}


def priority(n, stock, days=30, *, weeks=0, before=0):
    # Conservative operational gates, not market estimates. Exits never count as sales.
    if not n:
        return "sin_senal"
    minimum, sustained = (8, 3) if days == 30 else (12, 5)
    if n < minimum or weeks < sustained:
        return "insuficiente"
    if n >= 2 * max(1, stock) and n >= before:
        return "alta"
    if n >= stock and n >= before * 0.8:
        return "media"
    return "normal"


def valid(z):
    return z[0] in communes() and z[1] in {"departamento", "casa", "oficina", "terreno",
          "local_comercial", "bodega", "parcela", "estacionamiento"} and z[2] in ("arriendo", "venta")


def describe(snapshot, zone):
    if snapshot is None or not valid(zone):
        return {"key": "sin_datos", "label": LABELS["sin_datos"], "reason": "Datos incompletos o consulta no disponible"}
    r = snapshot["rows"].get(zone, {})
    n, stock = r.get("leads", 0), r.get("stock", 0)
    days = 30 if zone[2] == "arriendo" else 90
    weeks, before, fresh = r.get("weeks", 0), r.get("before", 0), r.get("fresh", 0)
    short, minimum = (7, 3) if days == 30 else (14, 5)
    key = priority(n, stock, days, weeks=weeks, before=before)
    recent_signal = key == "insuficiente" and fresh >= max(minimum, stock)
    if recent_signal:
        key = "media"
    def contacts(count):
        return "1 interesado" if count == 1 else f"{count} interesados"
    summary = f"{contacts(fresh)} en {short} días" if recent_signal else f"{contacts(n)} en {days} días"
    why = {
        "alta": "Interés sostenido y creciente." if n > before else "Interés sostenido y estable.",
        "media": "Interés reciente." if recent_signal else "Interés sostenido frente a la oferta.",
        "normal": "Más oferta que interesados." if stock > n else "Las consultas bajaron más del 20 %.",
        "insuficiente": "Falta confirmar si el interés se mantiene.",
        "sin_senal": "Sin consultas registradas en este período.",
    }[key]
    return {"key": key, "label": LABELS[key], "summary": summary, "reason": why,
            "days": days, "leads": n, "stock": stock, "weeks": weeks, "before": before,
            "fresh": fresh, "other_exits": r.get("other_exits", 0)}


def build(db, now, *, include_coverage=True):
    today = now.astimezone(CHILE).date()
    areas = coverage(db) if include_coverage else set()
    inventory, portfolio = defaultdict(set), defaultdict(set)
    for prop in db.universo_cartera_prop360.find({}, {"codigo": 1, "ubicacion.comuna": 1,
            "tipo_operacion.tipo": 1, "tipo_operacion.venta": 1, "tipo_operacion.arriendo": 1, "disponible_prop360": 1}):
        code = str(prop.get("codigo") or "").strip()
        det = prop.get("tipo_operacion") or {}
        for op in ("venta", "arriendo"):
            if code and det.get(op) is True:
                z = segment((prop.get("ubicacion") or {}).get("comuna"), det.get("tipo"), op)
                if valid(z):
                    portfolio[code].add(z)
                    if prop.get("disponible_prop360") is True:
                        inventory[z].add(code)
    entries = defaultdict(dict)
    exits = defaultdict(dict)
    changed = set()
    history = db.universo_cartera_prop360_historial
    for event in history.find({"tipo_evento": {"$in": ["alta", "baja", "reactivacion", "cambio_operacion"]}},
                              {"codigo": 1, "fecha": 1, "tipo_evento": 1, "oficina_id": 1}):
        code = str(event.get("codigo") or "").strip()
        if len(portfolio.get(code, ())) != 1:
            continue
        z = next(iter(portfolio[code]))
        if event["tipo_evento"] == "cambio_operacion":
            changed.add(code)
            continue
        if event["tipo_evento"] == "baja" and code in inventory[z]:
            continue
        try:
            dt = datetime.fromisoformat(str(event["fecha"]).replace("Z", "+00:00"))
            if dt.tzinfo and dt <= now:
                age = (today - dt.astimezone(CHILE).date()).days
                bucket = exits if event["tipo_evento"] == "baja" else entries
                if age < bucket[z].get(code, (999,))[0]:
                    bucket[z][code] = (age, event.get("oficina_id"))
        except (ValueError, KeyError, OverflowError):
            continue
    counts = {w: defaultdict(lambda: [set(), set(), set(), set(), set()]) for w in WINDOWS}
    recent, usable = defaultdict(set), defaultdict(set)

    def record(key, raw, zone, direct=False):
        try:
            dt = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if not dt.tzinfo:
                dt = dt.replace(tzinfo=timezone.utc if isinstance(raw, datetime) else CHILE)
            age = (today - dt.astimezone(CHILE).date()).days
        except (TypeError, ValueError, OverflowError):
            return
        if dt > now or age >= 240:
            return
        for w in WINDOWS:
            if age < w:
                recent[w].add(key)
            if zone and valid(zone) and age < 2*w:
                counts[w][zone][int(age >= w)].add(key)
                if age < w:
                    usable[w].add(key)
                    counts[w][zone][3].add(age // 7)
                    if age < (7 if zone[2] == "arriendo" else 14):
                        counts[w][zone][4].add(key)
                    if direct:
                        counts[w][zone][2].add(key)

    projection = {k: 1 for k in ("prospecto.tipo", "prospecto.comuna", "prospecto.operacion", "prospecto.codigo", "tipo", "comuna", "operacion", "codigo_propiedad", "codigo",
                  "created_at", "source_events.contact_date", "source_events.property_code")}
    projection["messages"] = {"$map": {"input": {"$filter": {"input": {"$cond": [
        {"$isArray": "$messages"}, "$messages", []]}, "as": "m", "cond": {"$eq": ["$$m.role", "user"]}}},
        "as": "m", "in": {"timestamp": "$$m.timestamp", "content": "$$m.content"}}}
    for lead in db.leads.aggregate([{"$project": projection}], maxTimeMS=15000):
        base = segment(lead.get("comuna"), lead.get("tipo"), lead.get("operacion"))
        code = str(lead.get("codigo_propiedad") or lead.get("codigo") or "").strip()
        prospect = lead["prospecto"] if isinstance(lead.get("prospecto"), dict) else {}
        fallback = segment(prospect.get("comuna"), prospect.get("tipo"), prospect.get("operacion"))
        prospect_code = str(prospect.get("codigo") or "").strip()
        first = lead.get("created_at")
        # Older CRM records can lack both dates. Only use the earliest inbound
        # message for an unambiguous, matching listing. Never date by last activity.
        if not first and not lead.get("source_events") and code and code == prospect_code and valid(base) and base == fallback:
            dates = []
            for msg in lead.get("messages") or []:
                try:
                    dt = datetime.fromisoformat(str(msg.get("timestamp")).replace("Z", "+00:00"))
                    dates.append(dt if dt.tzinfo else dt.replace(tzinfo=CHILE))
                except (TypeError, ValueError, OverflowError):
                    continue
            first = min(dates, default=None)
        for event in lead.get("source_events") or [{"contact_date": first, "property_code": code}]:
            if not isinstance(event, dict):
                continue
            ref = str(event.get("property_code") or "").strip()
            zone = base if ref == code else None
            candidates = portfolio.get(ref, ())
            if (not zone or not valid(zone)) and len(candidates) == 1:
                zone = next(iter(candidates))
            if (not zone or not valid(zone)) and valid(fallback):
                # Do not attribute an unrelated listing to the latest prospect profile.
                if (ref and ref == prospect_code) or (not ref and not code):
                    zone = fallback
            record(lead["_id"], event.get("contact_date"), zone)
        for msg in lead.get("messages") or []:
            z = request_segment(msg.get("content"))
            if z:
                record(lead["_id"], msg.get("timestamp"), z, True)
    output = {}
    for w in WINDOWS:
        rows = {}
        for z in set(inventory) | set(counts[w]) | set(exits) | set(entries):
            current, prior, direct, weeks, fresh = counts[w][z]
            out = [office for code, (age, office) in exits[z].items() if age < w and code not in changed]
            # Equal observation time: recent entries without a full horizon are not failures.
            horizon = 14 if z[2] == "arriendo" else 45
            starts = {k: a for k, (a, o) in entries[z].items()
                      if a < w and k not in changed and o is not None and str(o) != "7"}
            eligible = {k: a for k, a in starts.items() if a >= horizon}
            quick = sum(1 for k, a in eligible.items() if k in exits[z]
                        and entries[z][k][1] == exits[z][k][1] and 0 < a-exits[z][k][0] <= horizon)
            rows[z] = dict(stock=len(inventory[z]), leads=len(current), before=len(prior),
                           direct=len(direct), weeks=len(weeks), fresh=len(fresh), exits=len(out),
                           other_exits=sum(str(o) != "7" and o is not None for o in out))
            if starts:
                rows[z].update(entries=len(starts), observed=len(eligible), quick=quick,
                               fast_turnover=len(eligible) >= 5 and quick * 2 >= len(eligible))
        output[w] = dict(recent=len(recent[w]), usable=len(usable[w]), rows=rows, coverage=areas)
    return output


def operational(periods):
    rows = {z: r for w in (30, 90) for z, r in periods[w]["rows"].items()
            if w == (30 if z[2] == "arriendo" else 90)}
    return {"rows": rows, "coverage": periods[30]["coverage"]}


def snapshot(db):
    key = (id(db.client), db.name)
    with _lock:
        if _cache.get("key") != key or time.monotonic() >= _cache["until"]:
            data = operational(build(db, datetime.now(timezone.utc), include_coverage=False))
            _cache.update(key=key, until=time.monotonic()+300, data=data)
        return _cache["data"]


def matching_ids(collection, query, data, key):
    # Apply to the authorized subset before the pagination facet.
    fields = ("gestion.asignacion_comuna_slug", "comuna_slug", "comuna", "details.comuna",
              "details.comuna_norm", "tipo_propiedad", "details.tipo_propiedad", "property_type",
              "details.tipo", "operacion", "tipo_operacion", "operation", "details.operacion",
              "details.tipo_operacion")
    return [d["_id"] for d in collection.find(query, dict.fromkeys(fields, 1))
            if describe(data, doc_segment(d))["key"] == key]
