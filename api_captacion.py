from config import Config
from yapo_google import classification_states
from datetime import datetime, timezone, timedelta
import pytz
from chatbot.constants import CHILE_TZ
import logging
import uuid
import re
import unicodedata
import threading
import time as _perf_time
from captacion_kpis import (
    VISIBLE_CLASSIFICATION_STATES,
    AVAILABLE_STATES,
    MANAGEMENT_STATES,
    CAPTURED_STATES,
    DISCARDED_STATES,
    CAPTACION_TERMINAL_STATES,
)
from captacion_visibility import (
    apply_captacion_visibility,
    is_new_yapo_cohort,
    captacion_new_extraction_query,
    captacion_extraction_generation,
    captacion_extraction_datetime,
    captacion_extraction_date_expression,
    captacion_display_date_expression,
    _CURRENT_EXTRACTION_VERSIONS,
)
from bson import ObjectId
from pymongo.errors import DuplicateKeyError
from chatbot.storage import get_db, log_event
from chatbot.constants import CHILE_TZ, EventType
from owner_confidence import (
    build_owner_probability_doc,
    detect_source_price_warning,
    resolve_price_display,
)
from captacion_goals import can_manage_captacion, CAPTACION_PRIVILEGED_ROLES
from captacion_management import (
    bump_captacion_kpi_revision,
    confirm_management_attempt,
    evaluate_manual_decision,
    new_assignment_cycle,
    record_manual_management_decision,
    start_management_attempt,
)
from captacion_materialized import build_captacion_materialized_fields
from captacion_assignment_eligibility import assignment_classification_priority, can_assign_property
from yapo_publisher_activity import ACTIVITY_PROJECTION
from yapo_text_broker_veto import TEXT_PROJECTION
from broker_registry import resolve_broker_identity, resolve_broker_identity_batch
from captacion_distribution import (
    GLOBAL_PORTAL_ALIASES,
    MongoDistributionLock,
    assign_captacion_candidate_atomically,
    distribution_age_decision,
    distribution_capture_datetime,
    distribution_age_sort_key,
    STALE_FOR_AUTO_DISTRIBUTION,
    has_broker_identity,
    is_global_portal,
    is_captacion_distribution_executive,
    active_workable_backlogs,
    open_workloads,
    portal_key,
    distribution_unassigned_clause,
    is_terminal_state,
)
from captacion_contact_identity import (
    get_contact_identity_evidence,
    get_contact_identity_evidence_batch,
    normalize_phone,
    phone_learning_enabled,
    phone_learning_global_lookup_enabled,
)

logger = logging.getLogger(__name__)

# --- CONFIGURACION CENTRALIZADA ---
# CHILE_TZ is imported from chatbot.constants
MARKET_STATS_CACHE = {} # Legacy - Now using shared_cache in DB
_LOCAL_CACHE_L1 = {}

def get_captacion_collection(db):
    return Config.get_captacion_collection(db)

from comuna_utils import normalize_commune_canonical  # noqa: F401  (canonical, corrige mojibake)

def normalize_captacion_document(doc):
    """View model consistente para lista y detalle desde cualquier origen."""
    if not doc:
        return None
    details = dict(doc.get("details", {}) or {})
    
    def first(*keys):
        for k in keys:
            detail_key = k.split(".", 1)[1] if k.startswith("details.") else k
            v = doc.get(k) or details.get(detail_key)
            if v is not None and v != "" and v != "N/A" and v != "S/I":
                return v
        return None
    
    titulo = first("title", "titulo", "details.titulo")
    if not titulo:
        titulo = "Sin título"
    
    descripcion = first("description", "descripcion", "details.descripcion") or ""
    
    comuna = first("comuna", "details.comuna") or ""
    comuna_slug = first("comuna_slug", "details.comuna_norm") or normalize_commune_canonical(comuna) or ""
    
    operacion = first("operation", "operacion", "tipo_operacion", "details.operacion", "details.tipo_operacion") or ""
    tipo_propiedad = first("property_type", "tipo_propiedad", "details.tipo_propiedad", "details.tipo") or ""
    
    precio_raw = first("precio_raw", "precio", "details.precio") or ""
    precio_uf = first("precio_uf", "details.precio_uf") or 0
    precio_clp = first("precio_clp", "details.precio_clp") or 0

    dormitorios = first("dormitorios", "details.dormitorios", "dormitorios_min")
    banos = first("banos", "baños", "details.banos", "details.baños", "banos_min")
    m2_total = first(
        "m2_total", "m2_totales", "m2_construidos", "superficie_total",
        "details.m2_total", "details.m2_totales", "details.m2_construidos",
        "details.superficie_total",
    )

    # Downstream detail/scoring code consumes canonical keys from details.
    # Merge root-level scraper fields without overwriting richer nested values.
    details.setdefault("operacion", operacion)
    details.setdefault("precio_uf", precio_uf)
    details.setdefault("precio_clp", precio_clp)
    details.setdefault("dormitorios", dormitorios)
    details.setdefault("banos", banos)
    details.setdefault("m2_total", m2_total)
    
    # Los datos editados desde "Gestión del Propietario" viven en details.
    # Deben tener prioridad sobre los valores originales del scraper en la raíz
    # del documento; de lo contrario el cambio se guarda, pero la vista vuelve
    # a mostrar el valor antiguo al recargar.
    seller_name = first("details.publicador", "publicador", "details.vendedor_nombre", "seller_name") or ""
    contacto = first(
        "details.whatsapp_phone", "details.contact_phone", "details.telefono",
        "whatsapp_phone", "contact_phone", "telefono",
    ) or ""
    
    fotos = first("images", "enlaces_fotos", "details.enlaces_fotos", "image_urls") or []
    if not fotos and isinstance(doc.get("main_image_url"), str) and doc["main_image_url"]:
        fotos = [doc["main_image_url"]]
    if isinstance(fotos, list):
        fotos = [url for url in fotos if isinstance(url, str) and url.startswith(("https://", "http://"))
                 and not url.lower().startswith(("https://p.tgtag.io/", "http://p.tgtag.io/"))]
    if isinstance(fotos, int):
        fotos = []
    
    # Clasificación - buscar en múltiples lugares
    classification = doc.get("classification", {}) or {}
    classification_state = (
        classification.get("final_state") or 
        classification.get("state") or 
        doc.get("classification_state") or 
        details.get("classification_state") or 
        "N/A"
    )
    
    origen = doc.get("origen") or doc.get("source_portal") or ""
    portal_label = "Toctoc" if origen == "toctoc" else "Yapo" if origen == "yapo" else origen
    
    gestion = doc.get("gestion", {}) or {}
    
    result = {
        "id": str(doc["_id"]),
        "_id": doc["_id"],
        "listing_id": doc.get("listing_id"),
        "url": doc.get("url"),
        "titulo": titulo,
        "descripcion": descripcion,
        "comuna": comuna,
        "comuna_slug": comuna_slug,
        "operacion": operacion,
        "tipo_propiedad": tipo_propiedad,
        "precio": precio_raw,
        "precio_uf": precio_uf,
        "precio_clp": precio_clp,
        "dormitorios": dormitorios,
        "banos": banos,
        "m2_total": m2_total,
        "vendedor_nombre": seller_name,
        "vendedor_telefono": contacto,
        "vendedor_email": first("details.email", "details.vendedor_email", "email", "vendedor_email"),
        "enlaces_fotos": fotos if isinstance(fotos, list) else [],
        "classification_state": classification_state,
        "classification_source": classification.get("decision_source") or classification.get("source") or "",
        "classification_evidence": classification.get("evidence") or classification.get("reason") or "",
        "yapo_classification_indicator": build_yapo_classification_indicator(doc),
        "extraction_generation": captacion_extraction_generation(doc),
        "origen": origen,
        "portal_label": portal_label,
        "gestion": gestion,
        "score_captacion": doc.get("score_captacion", 0),
        "probabilidad": doc.get("probabilidad", "S/I"),
        "details": details,
        "classification": classification,
        "is_new_yapo_cohort": is_new_yapo_cohort(doc),
        "availability_status": str(doc.get("availability_status") or "").strip().upper(),
        "html_validation_status": str(doc.get("html_validation_status") or "").strip().upper(),
    }
    result.update(resolve_price_display(doc))
    result.update(build_owner_probability_doc(doc))
    return result


def format_captacion_portal_label(origin):
    """Nombre legible para un portal detectado desde los datos."""
    value = str(origin or "").strip()
    known_labels = {
        "toctoc": "TocToc",
        "yapo": "Yapo",
        "prop360": "Prop360",
        "portalinmobiliario": "Portal Inmobiliario",
        "mercadolibre": "MercadoLibre",
    }
    return known_labels.get(value.casefold(), value.replace("_", " ").replace("-", " ").title())


def format_captacion_classification_label(value):
    """Human-readable identity label; preserves the categorical state."""
    labels = {
        "DUEÑO_SEGURO": "Dueño seguro",
        "DUEÑO_PROBABLE": "Dueño probable",
        "INCIERTO": "Anunciante incierto",
        "CORREDOR_PROBABLE": "Corredor probable",
        "CORREDOR_SEGURO": "Corredor seguro",
    }
    state = str(value or "").strip().upper()
    return labels.get(state, "Sin información")


_YAPO_CLASSIFICATION_INDICATOR_CLASSES = {
    "DUEÑO_SEGURO": "yapo-classification-indicator--owner-safe",
    "DUEÑO_PROBABLE": "yapo-classification-indicator--owner-probable",
    "INCIERTO": "yapo-classification-indicator--uncertain",
    "CORREDOR_PROBABLE": "yapo-classification-indicator--broker-probable",
    "CORREDOR_SEGURO": "yapo-classification-indicator--broker-safe",
}
def normalize_extraction_filter(value):
    return value if value in ("nueva", "anterior", "todos") else "nueva"


def extraction_date_display(document):
    value = captacion_extraction_datetime(document)
    return value.astimezone(CHILE_TZ).strftime("%d-%m-%Y") if value else ""


def build_yapo_classification_indicator(document):
    """Return display-only YAPO classification data without changing eligibility.

    The effective CRM classification is authoritative. The batch decision is
    used only as a fallback when the effective field is absent and is exposed
    as a comparison when both are present. Cohort/quality checks remain in
    ``captacion_visibility`` and are intentionally not consulted here.
    """
    document = document if isinstance(document, dict) else {}
    origin = str(document.get("origen") or document.get("source_portal") or "").strip().casefold()
    visible = origin in {"yapo", "yapo.cl", "www.yapo.cl"}
    if not visible:
        return {"visible": False, "state": "", "label": "", "css_class": "", "title": ""}

    effective_state, batch_state = classification_states(document)
    state = effective_state or batch_state
    conflict = bool(effective_state and batch_state and effective_state != batch_state)
    label = (
        format_captacion_classification_label(state)
        if state in _YAPO_CLASSIFICATION_INDICATOR_CLASSES
        else (state.replace("_", " ").title() if state else "Sin clasificación")
    )
    comparison_label = ""
    if conflict:
        if batch_state in {"CORREDOR_SEGURO", "CORREDOR_PROBABLE"} and state in {
            "DUEÑO_SEGURO", "DUEÑO_PROBABLE", "INCIERTO",
        }:
            comparison_label = "No asignable · lote Yapo indica corredor"
        else:
            comparison_label = f"Lote YAPO: {batch_state}"
    elif not effective_state and batch_state:
        comparison_label = "Fuente: clasificación del lote YAPO"

    if effective_state and batch_state:
        comparison = (
            f"coincide con yapo_batch_classification ({batch_state})"
            if not conflict else
            f"difiere de yapo_batch_classification ({batch_state}); se muestra la clasificación efectiva"
        )
        title = f"Clasificación efectiva: {effective_state}; {comparison}."
    elif effective_state:
        title = f"Clasificación efectiva: {effective_state}."
    elif batch_state:
        title = f"Clasificación efectiva no informada; clasificación del lote YAPO: {batch_state}."
    else:
        title = "No hay una clasificación almacenada para mostrar."

    return {
        "visible": True,
        "state": state,
        "watermark": (document.get("watermark_review") or {}).get("brand"),
        "effective_state": effective_state,
        "batch_state": batch_state,
        "label": label,
        "css_class": _YAPO_CLASSIFICATION_INDICATOR_CLASSES.get(
            state, "yapo-classification-indicator--unclassified",
        ),
        "conflict": conflict,
        "comparison_label": comparison_label,
        "title": title,
    }


def normalize_captacion_property_type(value):
    """Agrupa singular/plural y abreviaturas comunes del tipo de propiedad."""
    raw_value = str(value or "").strip()
    if not raw_value:
        return ""
    normalized = unicodedata.normalize("NFKD", raw_value)
    normalized = "".join(char for char in normalized if not unicodedata.combining(char))
    normalized = re.sub(r"[_-]+", " ", normalized.casefold())
    normalized = re.sub(r"\s+", " ", normalized).strip()
    aliases = {
        "casas": "casa",
        "departamentos": "departamento",
        "depto": "departamento",
        "deptos": "departamento",
        "dpto": "departamento",
        "dptos": "departamento",
        "oficinas": "oficina",
        "locales": "local",
        "parcelas": "parcela",
        "terrenos": "terreno",
        "sitios": "sitio",
        "bodegas": "bodega",
        "estacionamientos": "estacionamiento",
        "galpones": "galpon",
    }
    if normalized in aliases:
        return aliases[normalized]
    if len(normalized) > 4 and normalized.endswith("s"):
        normalized = normalized[:-1]
    return normalized


def _captacion_property_type_pattern(value):
    """Incluye variantes históricas al filtrar por el tipo normalizado."""
    canonical = normalize_captacion_property_type(value)
    variants = {
        "casa": ("casa", "casas"),
        "departamento": ("departamento", "departamentos", "depto", "deptos", "dpto", "dptos"),
    }.get(canonical, (canonical, f"{canonical}s" if canonical else ""))
    variants = [re.escape(variant) for variant in variants if variant]
    return re.compile(r"^\s*(?:" + "|".join(variants) + r")\s*$", re.I)


def _parse_captacion_price_bound(value):
    """Normaliza un límite ingresado desde el filtro de monto."""
    if value is None or str(value).strip() == "":
        return None
    raw = str(value).strip().replace("$", "").replace("UF", "").replace("uf", "")
    raw = re.sub(r"[^0-9,.-]", "", raw)
    if not raw:
        return None
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    elif raw.count(".") > 1:
        raw = raw.replace(".", "")
    elif raw.count(".") == 1:
        left, right = raw.split(".")
        if len(right) == 3 and len(left) <= 3:
            raw = left + right
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _captacion_price_range_condition(currency, price_min=None, price_max=None):
    currency = str(currency or "").strip().upper()
    if currency not in {"UF", "CLP"}:
        return None

    lower = _parse_captacion_price_bound(price_min)
    upper = _parse_captacion_price_bound(price_max)
    if lower is None and upper is None:
        return None
    if lower is not None and upper is not None and lower > upper:
        return {"_id": {"$in": []}}

    bounds = {}
    if lower is not None:
        bounds["$gte"] = lower
    if upper is not None:
        bounds["$lte"] = upper

    suffix = currency.lower()
    normalized_field = f"precio_{suffix}_normalizado"
    source_fields = (
        f"precio_{suffix}",
        f"price_{suffix}",
        f"details.precio_{suffix}",
        f"details.price_{suffix}",
    )
    return {
        "$or": [
            {normalized_field: bounds},
            {
                "$and": [
                    {normalized_field: {"$exists": False}},
                    {"$or": [{field: bounds} for field in source_fields]},
                ]
            },
        ]
    }


def get_captacion_capture_datetime(doc, *, allow_updated_at_fallback=True):
    """Return a capture timestamp, optionally allowing the legacy update fallback."""
    candidates = [
        doc.get("first_seen"), doc.get("first_seen_at"), doc.get("created_at"),
        doc.get("fecha_captura"), doc.get("processed_at"), doc.get("scraped_at"),
    ]
    object_id = doc.get("_id")
    if isinstance(object_id, ObjectId):
        candidates.append(object_id.generation_time)
    if allow_updated_at_fallback:
        candidates.append(doc.get("updated_at"))
    for value in candidates:
        if not value:
            continue
        try:
            parsed = value
            if isinstance(parsed, str):
                parsed = datetime.fromisoformat(parsed.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = CHILE_TZ.localize(parsed)
            else:
                parsed = parsed.astimezone(CHILE_TZ)
            return parsed
        except (TypeError, ValueError):
            continue
    return None

def _invalidate_detail_cache(obj_id):
    """Elimina el cache del detalle para forzar un render fresco tras un cambio."""
    _LOCAL_CACHE_L1.pop(f"detail_full_{obj_id}", None)


def _invalidate_captacion_list_cache():
    """Descarta cualquier snapshot local del listado de Captación."""
    for key in list(_LOCAL_CACHE_L1):
        if str(key).startswith("captacion_resp_"):
            _LOCAL_CACHE_L1.pop(key, None)

def _l1_get(key):
    rec = _LOCAL_CACHE_L1.get(key)
    if not rec:
        return None
    expires_at = rec.get("expires_at")
    if not expires_at or expires_at <= datetime.now(timezone.utc):
        _LOCAL_CACHE_L1.pop(key, None)
        return None
    return rec.get("value")

def _l1_set(key, value, expire_seconds):
    _LOCAL_CACHE_L1[key] = {
        "value": value,
        "expires_at": datetime.now(timezone.utc) + timedelta(seconds=expire_seconds),
    }

def get_cached_value(key):
    """Obtiene un valor del caché persistente en MongoDB."""
    l1 = _l1_get(key)
    if l1 is not None:
        return l1
    try:
        db = get_db()
        doc = db["system_cache"].find_one({"_id": key}, {"value": 1, "expires_at": 1})
        if doc:
            expires_at = doc.get("expires_at")
            if expires_at:
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
                if expires_at > datetime.now(timezone.utc):
                    value = doc.get("value")
                    _LOCAL_CACHE_L1[key] = {"value": value, "expires_at": expires_at}
                    return value
    except Exception as e:
        logger.error(f"Error reading cache: {e}")
    return None

def set_cached_value(key, value, expire_seconds=300):
    """Guarda un valor en el caché persistente en MongoDB."""
    try:
        db = get_db()
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=expire_seconds)
        db["system_cache"].update_one(
            {"_id": key},
            {"$set": {"value": value, "expires_at": expires_at}},
            upsert=True
        )
        _l1_set(key, value, expire_seconds)
    except Exception as e:
        logger.error(f"Error writing cache: {e}")

def get_chile_now():
    """Retorna datetime actual en Chile."""
    return datetime.now(CHILE_TZ)

def format_relative_time(dt_obj):
    if not dt_obj: return "S/I"
    if isinstance(dt_obj, str):
        try: dt_obj = datetime.fromisoformat(dt_obj.replace('Z', ''))
        except: return "S/I"
    
    now = datetime.now(CHILE_TZ)
    if dt_obj.tzinfo is None:
        dt_obj = CHILE_TZ.localize(dt_obj)
        
    diff = now - dt_obj
    seconds = diff.total_seconds()
    
    if seconds < 0: return "Ahora"
    
    days = int(seconds // 86400)
    hours = int((seconds % 86400) // 3600)
    minutes = int((seconds % 3600) // 60)
    
    if days > 0: return f"Hace {days}d"
    elif hours > 0: return f"Hace {hours}h"
    elif minutes > 0: return f"Hace {minutes}m"
    else: return "Ahora"

def get_market_insights(comuna, tipo_propiedad):
    """
    Calcula estadísticas de mercado basadas en universo_cartera.
    Implementa caché de 15 min para evitar agregaciones pesadas.
    """
    cache_key = f"{comuna}_{tipo_propiedad}"
    cached_stats = get_cached_value(cache_key)
    if cached_stats:
        return cached_stats

    db = get_db()
    
    # 1. UF/M2 Promedio en la comuna para ese tipo
    pipeline = [
        {"$match": {
            "comuna": comuna, 
            "tipo": tipo_propiedad,
            "precio_uf": {"$exists": True, "$ne": None, "$gt": 0},
            "m2_total": {"$exists": True, "$ne": None, "$gt": 0}
        }},
        {"$group": {
            "_id": None,
            "avg_uf_m2": {"$avg": {"$divide": ["$precio_uf", "$m2_total"]}},
            "count": {"$sum": 1}
        }}
    ]
    
    stats = list(db[Config.COLLECTION_NAME].aggregate(pipeline))
    avg_uf_m2 = round(stats[0]["avg_uf_m2"], 1) if stats else 0
    total_market = stats[0]["count"] if stats else 0

    # 2. Popularidad (Leads vinculados en los últimos 90 días)
    res = {
        "avg_uf_m2": avg_uf_m2,
        "total_available": total_market,
        "demand_level": "Alta" if total_market > 50 else "Media" 
    }
    set_cached_value(cache_key, res, expire_seconds=3600) # 60 min: datos de mercado no cambian tan rápido
    return res

def calculate_lead_score_captacion(details, market_stats):
    price_uf = details.get("precio_uf")
    m2 = details.get("m2_total")
    description = details.get("descripcion", "") or ""
    
    # 1. Recuperación agresiva de precio si no viene normalizado
    if not price_uf or price_uf <= 0:
        price_uf = _extract_numeric(details.get("precio", ""))
    if not price_uf or price_uf <= 0:
            titulo = details.get("titulo", "")
            if isinstance(titulo, str):
                import re
                m = re.search(r'por\s+([\d\.]+)', titulo, re.IGNORECASE)
                if m:
                    try: price_uf = float(m.group(1))
                    except: pass

    # 2. Cálculo de Score base (50 pts)
    score = 50
    motivos = []
    uf_m2 = 0
    diff_pct = 0
    
    # 3. Factor Precio/M2 (El más crítico para captación)
    if price_uf and m2 and m2 > 0:
        uf_m2 = round(price_uf / m2, 1)
        if market_stats and market_stats.get("avg_uf_m2", 0) > 0:
            avg = market_stats["avg_uf_m2"]
            diff_pct = ((uf_m2 - avg) / avg) * 100
            
            if diff_pct < -5:
                score += 30
                motivos.append(f"🔥 Oportunidad: {abs(diff_pct):.0f}% BAJO mercado")
            elif diff_pct > 15:
                score += 20
                motivos.append(f"💰 Margen: {diff_pct:.0f}% SOBRE mercado (Negociable)")
            elif diff_pct > 5:
                score += 10
                motivos.append(f"Precio sano ({diff_pct:.0f}% sobre media)")
    else:
        motivos.append("Faltan datos de m2 para análisis de precio")

    # 4. Factor Tiempo (SLA de captación)
    dias = details.get("dias_en_portal")
    if dias is not None:
        if dias <= 2:
            score += 25
            motivos.append(f"⚡ Primicia: Publicado hace {dias} días")
        elif dias > 30:
            score += 15
            motivos.append("⏱️ Madurez: Más de 30 días (Dueño ansioso)")

    # 5. Factor Confianza (Dueño vs Corredor)
    conf = details.get("confianza_propietario", 0.5)
    if conf >= 0.9:
        score += 15
        motivos.append("🤝 Trato Directo: Alta certeza de dueño")

    # 6. IA DE CAPTABILIDAD (Heurísticas en descripción)
    lower_desc = description.lower()
    
    # Detectar dueño frustrado o amateur
    frustracion_keywords = ["sin comisión", "trato directo", "no llamar corredores", "no corredores", "particular", "dueño vende"]
    if any(k in lower_desc for k in frustracion_keywords):
        score += 15
        motivos.append("🧠 IA: Dueño detectado (Evita corredores / Frustrado)")
    
    # Detectar urgencia
    urgencia_keywords = ["oportunidad", "urgente", "remato", "conversable", "precio rebajado"]
    if any(k in lower_desc for k in urgencia_keywords):
        score += 10
        motivos.append("🏃 IA: Detectada Urgencia / Disposición a negociar")

    # 7. Factor Multimedia
    fotos = len(details.get("enlaces_fotos", []))
    if fotos > 10:
        score += 5
        motivos.append("📸 Buen material: Listado con muchas fotos")
        
    score = min(score, 100)
    if score >= 85: prob = "CRÍTICA"
    elif score >= 70: prob = "ALTA"
    elif score >= 50: prob = "MEDIA"
    else: prob = "BAJA"

    return score, prob, motivos, uf_m2, diff_pct

def get_next_action_recommendation(score, diff_pct, dias, publicador, comuna, price_uf, intent_count=0, matching_data=None):
    """Genera la recomendación de acción basada en IA/Lógica de Negocio con demanda real."""
    # Robustez de nombre (Mejora psicológica 5)
    name = str(publicador).strip().split()[0].capitalize() if publicador and str(publicador).lower() not in ["particular", "n/a", "no disponible"] else "Propietario"
    saludo = "Hola" if name == "Propietario" or not name else f"Hola {name}"
    
    # Preparar texto de demanda base (Mejora técnica 3)
    demanda_txt = "Actualmente estamos trabajando con clientes activos buscando propiedades en ese sector."
    if matching_data:
        exact = matching_data.get("exact", 0)
        zone = matching_data.get("zone", 0)
        if exact > 0:
            demanda_txt = f"Actualmente tenemos {exact} clientes buscando exactamente algo como tu propiedad y evaluando opciones esta misma semana."
        elif zone > 0:
            demanda_txt = f"Tenemos {zone} clientes activos buscando en tu sector y en contacto con nuestros ejecutivos ahora mismo."

    # Lógica de Abandono (intent_count >= 5)
    if intent_count >= 5:
        return {
            "title": "ARCHIVAR / SEGUIMIENTO PASIVO",
            "reason": f"Se han realizado {intent_count} intentos sin éxito.",
            "message": f"{saludo}, te escribí hace unos días. Veo que sigues con la venta. Si en el futuro necesitas apoyo profesional en Procasa, mi contacto sigue activo. ¡Éxito!",
            "action_type": "whatsapp",
            "urgency": "low",
            "icon": "archive"
        }

    # Lógica de mensajes mejorados (Basado en feedback estratégico)
    if score >= 85:
        return {
            "title": "¡LLAMADA CRÍTICA AHORA!",
            "reason": "Propiedad nueva y bajo precio. Es una captación segura.",
            "message": f"{saludo}, vi tu propiedad en {comuna} recién publicada 👀. {demanda_txt} ¿Te parece si lo vemos rápido? Podemos conectarlos directamente con tu propiedad.",
            "action_type": "call",
            "urgency": "critical",
            "icon": "fire"
        }
    elif diff_pct < -2:
        return {
            "title": "Enviar WhatsApp: Valor de Mercado",
            "reason": "El precio es competitivo. Ataca por la rapidez de cierre.",
            "message": f"{saludo}, vi tu propiedad en {comuna} 👌. El precio está muy bien posicionado y justo coincide con lo que están buscando varios de nuestros clientes activos. Podríamos ayudarte a mostrarla directamente a personas que ya están evaluando opciones.",
            "action_type": "whatsapp",
            "urgency": "high",
            "icon": "trending_down"
        }
    elif diff_pct > 15:
        return {
            "title": "WhatsApp: Estrategia de Precio",
            "reason": f"Precio {diff_pct:.0f}% sobre promedio.",
            "message": f"{saludo}, vi tu propiedad en {comuna}. Se ve muy bien, pero hoy los clientes están bastante sensibles al precio en el sector. Tenemos varios clientes activos buscando ahí, y con una estrategia correcta se puede posicionar mucho mejor. ¿Te interesa una referencia real de mercado?",
            "action_type": "whatsapp",
            "urgency": "medium",
            "icon": "calculate"
        }
    elif (dias or 0) > 30:
        return {
            "title": "WhatsApp: Rescate de Listado",
            "reason": "Lleva mucho tiempo estancada.",
            "message": f"{saludo}, ¿cómo va la venta de tu propiedad en {comuna}? 🙂 Vi que lleva un tiempo publicada. Justo ahora tenemos clientes activos buscando en ese sector, pero muchas veces no llegan a propiedades que no están bien posicionadas. ¿Te gustaría moverla más rápido?",
            "action_type": "whatsapp",
            "urgency": "medium",
            "icon": "restore"
        }
    else:
        return {
            "title": "Contacto de Cortesía",
            "reason": "Propiedad estándar.",
            "message": f"{saludo}, vi tu propiedad en {comuna} 👋. {demanda_txt} Si en algún momento necesitas apoyo para mostrarla o gestionar interesados, feliz te cuento cómo trabajamos.",
            "action_type": "whatsapp",
            "urgency": "low",
            "icon": "chat"
        }


def resolve_operacion(details: dict) -> str:
    """
    Determina VENTA o ARRIENDO priorizando datos explícitos del scraper
    antes que heurísticas de precio.
    """
    tipo_op = (details.get("tipo_operacion") or "").lower()
    if tipo_op == "venta":
        return "VENTA"
    if tipo_op == "arriendo":
        return "ARRIENDO"

    op = (details.get("operacion") or "").lower()
    if "arr" in op:
        return "ARRIENDO"
    return "VENTA"



def _captacion_commune_pattern(slug):
    # Comparación de alias históricos sin acentos, guiones ni mayúsculas.
    accents = {"a": "[aáàäâ]", "e": "[eéèëê]", "i": "[iíìïî]",
               "o": "[oóòöô]", "u": "[uúùüû]", "n": "[nñ]"}
    pattern = "".join(r"[\s_-]+" if ch == "-" else accents.get(ch, re.escape(ch)) for ch in slug)
    return re.compile(r"^\s*" + pattern + r"\s*$", re.I)


def _captacion_filter_catalogs(coll, db, query, facet_conditions, *,
                                include_all=False, include_executives=False,
                                current_status=None):
    """Return real options across the full matching population, not a page.

    The shared match keeps the visibility and access-control clauses, phone,
    price, classification and temporal restrictions. Only named user-selectable
    predicates can be omitted. One aggregation, bounded by distinct values;
    no stale global caches or transfer of individual listings.
    """
    shared = dict(query)
    removable = tuple(facet_conditions.values())
    shared["$and"] = [clause for clause in query.get("$and", [])
                      if not any(clause is own for own in removable)]
    if not shared["$and"]:
        shared.pop("$and")

    def branch(name, tail):
        others = [clause for key, clause in facet_conditions.items() if key != name]
        return ([{"$match": {"$and": others}}] if others else []) + tail

    def group_fields(*fields):
        return [{"$group": {"_id": {str(i): "$" + field for i, field in enumerate(fields)}}}]

    facets = {
        "portal": branch("portal", group_fields("origen")),
        "operation": branch("operation", group_fields("operacion", "tipo_operacion",
                                                      "operation", "details.operacion", "details.tipo_operacion")),
        "property_type": branch("property_type", group_fields("tipo_propiedad", "property_type",
                                                               "details.tipo_propiedad", "details.tipo")),
    }
    if include_all:
        facets.update({
            "commune": branch("commune", group_fields("comuna", "details.comuna", "comuna_slug", "details.comuna_norm")),
            "status": branch("status", group_fields("gestion.estado")),
            "new_extraction": branch("extraction", [{"$match": captacion_new_extraction_query()}, {"$limit": 1}, {"$project": {"_id": 1}}]),
            "old_extraction": branch("extraction", [{"$match": {"$nor": [captacion_new_extraction_query()]}}, {"$limit": 1}, {"$project": {"_id": 1}}]),
        })
        if include_executives:
            facets["executive"] = branch("executive", group_fields("gestion.ejecutivo_asignado", "gestion.ejecutivo_id"))
    rows = list(coll.aggregate([{"$match": shared}, {"$facet": facets}]))
    data = rows[0] if rows else {}

    def values(name):
        return [row.get("_id") or {} for row in data.get(name, [])]

    portal_values = sorted({row["0"] for row in values("portal") if isinstance(row.get("0"), str) and row["0"].strip()}, key=str.casefold)
    operations = {operation for row in values("operation") for raw in row.values()
                  for operation in ("venta", "arriendo") if operation in str(raw or "").casefold()}
    types = {normalize_captacion_property_type(raw) for row in values("property_type")
             for raw in row.values() if raw}
    result = {
        "portals": [{"value": value, "label": format_captacion_portal_label(value)} for value in portal_values],
        "operations": sorted(operations),
        "property_types": [{"value": value, "label": value.title()} for value in sorted(types - {""})],
    }
    if not include_all:
        return result

    communes = {}
    for row in values("commune"):
        for raw in (row.get("0"), row.get("1"), row.get("2"), row.get("3")):
            if not raw:
                continue
            slug = normalize_commune_canonical(raw)
            if not slug:
                continue
            label = str(raw).strip().replace("-", " ").replace("_", " ").title()
            # Prefer an actual label (including accents) over a bare slug.
            if slug not in communes or (communes[slug].isascii() and not label.isascii()):
                communes[slug] = label
    result["communes"] = sorted(communes.values(), key=str.casefold)

    state_values = {row.get("0") for row in values("status")}
    pending_values = set(AVAILABLE_STATES)
    options = {}
    for value in state_values:
        if value in pending_values:
            options["NUEVO"] = "Nuevos"
        elif isinstance(value, str) and value.strip():
            options[value] = {"GESTION": "En gestión (legado)"}.get(value, value)
    if current_status and current_status not in options:
        labels = {"GRUPO_TRABAJADAS": "Trabajadas", "GRUPO_GESTION": "En gestión",
                  "GRUPO_CAPTADO": "Captadas", "GRUPO_DESCARTADO": "Descartadas",
                  "NUEVO": "Nuevos", "GESTION": "En gestión (legado)"}
        options[current_status] = labels.get(current_status, current_status)
    result["statuses"] = [{"value": value, "label": label} for value, label in
                          sorted(options.items(), key=lambda pair: (pair[0] != "NUEVO", pair[1].casefold()))]
    result["extractions"] = [value for value, key in (("nueva", "new_extraction"), ("anterior", "old_extraction")) if data.get(key)]

    if include_executives:
        names = set()
        assigned_ids = set()
        for row in values("executive"):
            name, executive_id = row.get("0"), row.get("1")
            if name:
                names.add(str(name))
            elif executive_id:
                assigned_ids.add(str(executive_id))
            else:
                names.add("Sin asignar")
        if assigned_ids:
            for user in db["usuarios"].find({"rol": "agente"}, {"nombre": 1}):
                if str(user.get("_id")) in assigned_ids or user.get("nombre") in assigned_ids:
                    if user.get("nombre"):
                        names.add(user["nombre"])
        result["executives"] = sorted(names, key=str.casefold)
    return result


CAPTACION_MANAGEMENT_ORIGIN_LABELS = {
    "centralizada": "Solo centralizada",
    "ejecutivo": "Solo ejecutivo",
    "ambas": "Centralizada y ejecutivo",
    "sin_origen": "Sin origen verificado",
}


def _captacion_management_origin_parts():
    """Only current-cycle evidence. Never infer origin from state or intent count."""
    cycle={"gestion.assignment_cycle_id":{"$type":"string","$nin":[None,""]}}
    def current(field):
        return {"$expr":{"$eq":[{"$ifNull":[f"$gestion.{field}",None]},
                               {"$ifNull":["$gestion.assignment_cycle_id",""]}]}}
    def first_wa(origin):
        return {"$and":[cycle,{"gestion.primer_whatsapp_origen":origin},
                         {"gestion.primer_whatsapp_at":{"$type":"date"}},current("primer_whatsapp_cycle_id")]}
    central={"$or":[{"$and":[cycle,{"gestion.contacto_centralizado_at":{"$type":"date"}},
                                     current("contacto_centralizado_cycle_id")]},first_wa("CENTRAL_AUTOMATED")]}
    executive={"$or":[{"$and":[cycle,{"gestion.first_valid_action_at":{"$type":"date"}}]},first_wa("EXECUTIVE")]}
    return central,executive


def captacion_management_origin_query(value):
    central,executive=_captacion_management_origin_parts()
    if value=="centralizada":return {"$and":[central,{"$nor":[executive]}]}
    if value=="ejecutivo":return {"$and":[executive,{"$nor":[central]}]}
    if value=="ambas":return {"$and":[central,executive]}
    if value=="sin_origen":return {"$nor":[central,executive]}
    return None


def captacion_management_origin_label(doc):
    g=doc.get("gestion") or {}
    cycle=g.get("assignment_cycle_id")
    if not isinstance(cycle,str) or not cycle:return "sin_origen"
    first=isinstance(g.get("primer_whatsapp_at"),datetime) and g.get("primer_whatsapp_cycle_id")==cycle
    central=(isinstance(g.get("contacto_centralizado_at"),datetime) and g.get("contacto_centralizado_cycle_id")==cycle) or (
        first and g.get("primer_whatsapp_origen")=="CENTRAL_AUTOMATED")
    executive=isinstance(g.get("first_valid_action_at"),datetime) or (
        first and g.get("primer_whatsapp_origen")=="EXECUTIVE")
    return "ambas" if central and executive else "centralizada" if central else "ejecutivo" if executive else "sin_origen"


def get_captacion_list(user_role="agente", user_name="", user_id="", user_email="", page=1, limit=10, comuna_filter=None, status_filter=None, executive_filter=None, operacion_filter=None, telefono_filter=None, portal_filter=None, property_type_filter=None, classification_filter=None, price_currency=None, price_min=None, price_max=None, sort_by=None, sort_dir="desc", order_filter=None, gestion_date=None, gestion_week_start=None, perf_context=None, return_portals=False, extraction_filter=None, filter_catalogs=None, operational_cards=None, queue_filter=None, demand_filter=None, management_origin_filter=None):
    _l_start = _perf_time.perf_counter()
    db = get_db()
    coll = get_captacion_collection(db)
    
    # Base: captaciones elegibles de todos los portales soportados.
    query = apply_captacion_visibility({
        "origen": {"$exists": True, "$nin": [None, ""]},
        "classification.state": {"$in": list(VISIBLE_CLASSIFICATION_STATES)}
    })

    facet_conditions = {}

    def add_condition(condition, facet=None):
        """Combine filters; tag only removable UI filters, never RBAC."""
        query.setdefault("$and", []).append(condition)
        if facet:
            facet_conditions[facet] = condition
    
    # RBAC & Filtering
    if user_role in CAPTACION_PRIVILEGED_ROLES:
        if executive_filter and executive_filter not in ["Todos", "", None]:
            if executive_filter in ["Sin asignar", "__unassigned__"]:
                add_condition({
                    "gestion.ejecutivo_id": {"$in": [None, ""]},
                    "gestion.ejecutivo_asignado": {"$in": [None, ""]},
                }, "executive")
            else:
                executive_doc = db["usuarios"].find_one(
                    {"nombre": executive_filter}, {"email": 1}
                )
                executive_ids = [executive_filter]
                if executive_doc:
                    executive_ids.append(str(executive_doc["_id"]))
                add_condition({"$or": [
                    {"gestion.ejecutivo_asignado": executive_filter},
                    {"$and": [
                        {"gestion.ejecutivo_asignado": {"$in": [None, ""]}},
                        {"$or": [
                            {"gestion.ejecutivo_id": {"$in": executive_ids}},
                        ]},
                    ]},
                ]}, "executive")
    elif user_role == "agente":
        assignment_clauses = []
        # Canonico: matchear por ejecutivo_id
        if user_id:
            assignment_clauses.append({"gestion.ejecutivo_id": user_id})
        # Fallback: documentos legacy sin ejecutivo_id, matchear por nombre
        if user_name:
            assignment_clauses.append({"$and": [
                {"gestion.ejecutivo_id": {"$exists": False}},
                {"gestion.ejecutivo_asignado": user_name},
            ]})
        if assignment_clauses:
            add_condition({"$or": assignment_clauses})
        else:
            # Sin identificador, no devolver nada
            query["_id"] = None
    
    # The cards cover the selected extraction and executive, not transient
    # table filters. Their queues use the same RBAC/visibility base.
    if operational_cards is not None or queue_filter:
        from captacion_operational import load_operational_portfolio, QUEUE_LABELS
        scope_query = dict(query)
        scope_query["$and"] = list(query.get("$and", []))
        if extraction_filter == "nueva":
            scope_query["$and"].append(captacion_new_extraction_query())
        elif extraction_filter == "anterior":
            scope_query["$and"].append({"$nor": [captacion_new_extraction_query()]})
        summary, queues = load_operational_portfolio(db, coll, scope_query)
        if operational_cards is not None:
            operational_cards.update(summary)
        if queue_filter in QUEUE_LABELS:
            add_condition({"_id": {"$in": queues[queue_filter]}})
    
    comuna_filters = comuna_filter if isinstance(comuna_filter, (list, tuple)) else [comuna_filter]
    comuna_filters = [str(c).strip() for c in comuna_filters if c and str(c).strip()]
    if comuna_filters:
        commune_clauses = []
        for commune in comuna_filters:
            norm = normalize_commune_canonical(commune)
            if norm:
                commune_clauses.extend([
                    {"comuna_slug": norm},
                    {"comuna": _captacion_commune_pattern(norm)},
                    {"details.comuna": _captacion_commune_pattern(norm)},
                    {"details.comuna_norm": norm},
                ])
        if commune_clauses:
            add_condition({"$or": commune_clauses}, "commune")
    
    if classification_filter and classification_filter != "Todos":
        query["classification.state"] = classification_filter

    if status_filter:
        terminal_states = list(CAPTURED_STATES + DISCARDED_STATES)
        if status_filter == "GRUPO_TRABAJADAS":
            query["gestion.estado"] = {
                "$in": list(MANAGEMENT_STATES + CAPTURED_STATES + DISCARDED_STATES)
            }
        elif status_filter in ("GRUPO_GESTION", "GESTION"):
            query["gestion.estado"] = {"$in": list(MANAGEMENT_STATES)}
        elif status_filter in ("GRUPO_CAPTADO", "CAPTADO"):
            query["gestion.estado"] = {"$in": list(CAPTURED_STATES)}
        elif status_filter in ("GRUPO_DESCARTADO", "DESCARTADO"):
            query["gestion.estado"] = {"$in": terminal_states}
        elif status_filter == "NUEVO":
            query["gestion.estado"] = {"$in": list(AVAILABLE_STATES)}
        else:
            query["gestion.estado"] = status_filter
        add_condition({"gestion.estado": query.pop("gestion.estado")}, "status")

    if operacion_filter:
        op_pattern = re.compile(re.escape(operacion_filter), re.I)
        add_condition({"$or": [
            {"operacion": op_pattern},
            {"tipo_operacion": op_pattern},
            {"operation": op_pattern},
            {"details.operacion": op_pattern},
            {"details.tipo_operacion": op_pattern},
        ]}, "operation")

    if property_type_filter:
        property_type_pattern = _captacion_property_type_pattern(property_type_filter)
        add_condition({"$or": [
            {"tipo_propiedad": property_type_pattern},
            {"property_type": property_type_pattern},
            {"details.tipo_propiedad": property_type_pattern},
            {"details.tipo": property_type_pattern},
        ]}, "property_type")

    price_condition = _captacion_price_range_condition(
        price_currency, price_min=price_min, price_max=price_max
    )
    if price_condition:
        add_condition(price_condition)
    
    if telefono_filter:
        phone_digits = "".join(char for char in str(telefono_filter) if char.isdigit())
        if phone_digits:
            # El formato canónico permite usar el índice para búsquedas por
            # prefijo. El fallback se limita a documentos sin backfill, para
            # no volver a escanear toda la cartera en cada búsqueda.
            legacy_phone_pattern = re.compile(re.escape(str(telefono_filter)), re.I)
            add_condition({"$or": [
                {"telefono_normalizado": re.compile(f"^{re.escape(phone_digits)}")},
                {"telefono_normalizado": {"$exists": False}, "$or": [
                    {"contact_phone": legacy_phone_pattern},
                    {"whatsapp_phone": legacy_phone_pattern},
                    {"telefono": legacy_phone_pattern},
                    {"details.whatsapp_phone": legacy_phone_pattern},
                    {"details.contact_phone": legacy_phone_pattern},
                    {"details.telefono": legacy_phone_pattern},
                    {"details.phone": legacy_phone_pattern},
                ]},
            ]})
        else:
            tel_pattern = re.compile(re.escape(str(telefono_filter)), re.I)
            add_condition({"$or": [
                {"contact_phone": tel_pattern},
                {"whatsapp_phone": tel_pattern},
                {"telefono": tel_pattern},
                {"details.whatsapp_phone": tel_pattern},
                {"details.contact_phone": tel_pattern},
                {"details.telefono": tel_pattern},
                {"details.phone": tel_pattern},
            ]})

    # El filtro temporal usa la misma fuente de gestiones acreditadas que la
    # tarjeta de metas. Se traduce a IDs de propiedades antes de contar/listar
    # para que el contador y la paginación respeten todos los filtros actuales.
    if gestion_date or gestion_week_start:
        from captacion_goals import get_captacion_management_rows

        try:
            if gestion_date:
                temporal_start = datetime.strptime(str(gestion_date), "%Y-%m-%d").date()
                temporal_end = temporal_start
            else:
                temporal_start = datetime.strptime(str(gestion_week_start), "%Y-%m-%d").date()
                temporal_end = temporal_start + timedelta(days=6)

            temporal_rows = get_captacion_management_rows(
                db,
                period_start=temporal_start.isoformat(),
                period_end=temporal_end.isoformat(),
            )
            property_values = {
                str(row.get("property_id")).strip()
                for row in temporal_rows
                if row.get("credited", True) and row.get("property_id")
            }
            object_ids = []
            string_ids = []
            for property_value in property_values:
                try:
                    object_ids.append(ObjectId(property_value))
                except Exception:
                    string_ids.append(property_value)

            temporal_clauses = []
            if object_ids:
                temporal_clauses.append({"_id": {"$in": object_ids}})
            if string_ids:
                temporal_clauses.append({"_id": {"$in": string_ids}})
            add_condition({"$or": temporal_clauses} if temporal_clauses else {"_id": None})
        except (TypeError, ValueError):
            # Un parámetro temporal inválido nunca debe ampliar el universo.
            add_condition({"_id": None})

    # Un filtro explícito jamás se ignora aunque tenga cero coincidencias.
    if portal_filter:
        add_condition({"origen": portal_filter}, "portal")
    if extraction_filter == "nueva":
        add_condition(captacion_new_extraction_query(), "extraction")
    elif extraction_filter == "anterior":
        add_condition({"$nor": [captacion_new_extraction_query()]}, "extraction")

    from captacion_demanda import LABELS, describe, doc_segment, matching_ids, snapshot
    try:
        demand_data = snapshot(db)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("Demanda no disponible (%s)", type(exc).__name__)
        demand_data = None
    if demand_filter in LABELS:
        add_condition({"_id": {"$in": matching_ids(coll, query, demand_data, demand_filter)}})

    origin_condition=captacion_management_origin_query(management_origin_filter)
    if origin_condition:
        add_condition(origin_condition)

    # Catálogos cruzados: misma visibilidad, RBAC y filtros de la consulta;
    # cada faceta excluye exclusivamente su propio criterio.
    catalogs = _captacion_filter_catalogs(
        coll, db, query, facet_conditions,
        include_all=filter_catalogs is not None,
        include_executives=user_role in CAPTACION_PRIVILEGED_ROLES,
        current_status=status_filter,
    )
    available_ops = catalogs["operations"]
    available_portals = catalogs["portals"]
    available_property_types = catalogs["property_types"]
    if filter_catalogs is not None:
        filter_catalogs.update(catalogs)
    # Mantener la selección explícita para que se pueda quitar si ya no existe.
    if operacion_filter in ("venta", "arriendo") and operacion_filter not in available_ops:
        available_ops.append(operacion_filter)
    if portal_filter and not any(row["value"] == portal_filter for row in available_portals):
        available_portals.append({"value": portal_filter, "label": format_captacion_portal_label(portal_filter) + " (sin resultados)"})
    if property_type_filter:
        selected_type = normalize_captacion_property_type(property_type_filter)
        if selected_type and not any(row["value"] == selected_type for row in available_property_types):
            available_property_types.append({"value": selected_type, "label": selected_type.title() + " (sin resultados)"})
    _l_portal = _perf_time.perf_counter()
    _l_count = _l_portal
    _l_ops = _l_portal
    total_count = None
    if perf_context is not None:
        perf_context["portal_catalog_cache"] = "live"
        perf_context["operation_catalog_cache"] = "live"

    skip = (page - 1) * limit
    sort_fields = {
        "comuna": "captacion_comuna_sort",
        "precio": "captacion_price_sort",
        "owner_probability": "captacion_probability_sort",
        "ultima_gestion": "captacion_management_date",
    }
    allowed_orders = {"prioridad", "recientes", "probabilidad", "antiguas", "ultima_gestion"}
    order_filter = order_filter if order_filter in allowed_orders else None
    sort_keys = [s.strip() for s in str(sort_by or "").split(",") if s.strip()]
    sort_dirs = [s.strip().lower() for s in str(sort_dir or "").split(",") if s.strip()]
    sort_specs = []
    for index, key in enumerate(sort_keys):
        if key not in {*sort_fields, "antiguedad"} or key in [s[0] for s in sort_specs]:
            continue
        direction = 1 if index < len(sort_dirs) and sort_dirs[index] == "asc" else -1
        sort_specs.append((key, direction))
        # Mantener un único criterio evita resultados ambiguos al cambiar
        # de columna desde el listado.
        break
    # Proyección mínima de la vista de listado. La anterior era de exclusión
    # y seguía trayendo clasificación completa, imágenes, metadata del scrape
    # y otros payloads que la tabla no renderiza. Se conservan los alias que
    # normalize_captacion_document() y los helpers de precio/owner usan, más
    # los campos de gestión, fechas y ordenamiento.
    projection = {
        "_id": 1,
        "listing_id": 1,
        "url": 1,
        "title": 1,
        "titulo": 1,
        "comuna": 1,
        "comuna_slug": 1,
        "operation": 1,
        "operacion": 1,
        "tipo_operacion": 1,
        "property_type": 1,
        "tipo_propiedad": 1,
        "precio_raw": 1,
        "precio": 1,
        "price": 1,
        "precio_uf": 1,
        "price_uf": 1,
        "precio_clp": 1,
        "price_clp": 1,
        "contact_phone": 1,
        "whatsapp_phone": 1,
        "telefono": 1,
        "email": 1,
        "vendedor_email": 1,
        "watermark_review": 1,
        "publicador_visible": 1,
        "details.publicador_visible": 1,
        "details.seller_name": 1,
        "seller_name": 1,
        "publicador": 1,
        "origen": 1,
        "source_portal": 1,
        "score_captacion": 1,
        "probabilidad": 1,
        "first_seen": 1,
        "first_seen_at": 1,
        "created_at": 1,
        "fecha_captura": 1,
        "fecha_extraccion_at": 1,
        "processed_at": 1,
        "scraped_at": 1,
        "updated_at": 1,
        "details.comuna": 1,
        "details.comuna_norm": 1,
        "details.operacion": 1,
        "details.tipo_operacion": 1,
        "details.tipo_propiedad": 1,
        "details.tipo": 1,
        "details.precio": 1,
        "details.precio_raw": 1,
        "details.price": 1,
        "details.precio_uf": 1,
        "details.price_uf": 1,
        "details.precio_clp": 1,
        "details.price_clp": 1,
        "details.dormitorios": 1,
        "details.banos": 1,
        "details.baños": 1,
        "details.dormitorios_min": 1,
        "details.banos_min": 1,
        "details.m2_total": 1,
        "details.m2_totales": 1,
        "details.m2_construidos": 1,
        "details.superficie_total": 1,
        "details.publicador": 1,
        "details.vendedor_nombre": 1,
        "details.whatsapp_phone": 1,
        "details.contact_phone": 1,
        "details.telefono": 1,
        "details.phone": 1,
        "details.email": 1,
        "details.vendedor_email": 1,
        "gestion.estado": 1,
        "gestion.ejecutivo_asignado": 1,
        "gestion.ejecutivo_id": 1,
        "gestion.asignacion_comuna_slug": 1,
        "gestion.intent_count": 1,
        "gestion.fecha_ultima_gestion": 1,
        "gestion.assignment_cycle_id": 1,
        "gestion.first_valid_action_at": 1,
        "gestion.primer_whatsapp_origen": 1,
        "gestion.primer_whatsapp_at": 1,
        "gestion.primer_whatsapp_cycle_id": 1,
        "gestion.contacto_centralizado_at": 1,
        "gestion.contacto_centralizado_cycle_id": 1,
        "gestion.respuesta_centralizada": 1,
        "classification.state": 1,
        "classification.effective_state": 1,
        "classification.final": 1,
        "classification.final_state": 1,
        "classification.canonical_final": 1,
        "classification.owner_probability": 1,
        "classification.owner_probability_signals": 1,
        "classification.owner_probability_heuristic_score": 1,
        "classification.owner_probability_heuristic_signals": 1,
        "classification.owner_probability_heuristic_kind": 1,
        "classification.owner_probability_heuristic_calibrated": 1,
        "batch_id": 1,
        "classification_state": 1,
        "details.classification_state": 1,
        "yapo_batch_classification.state": 1,
        "yapo_batch_classification.classifier_version": 1,
        "yapo_batch_classification.classified_at": 1,
        "yapo_local_processing_recovery": 1,
        "yapo_operational_item_verified": 1,
        "filter_status": 1,
        "processing_state": 1,
        "yapo_ingestion.source_batch_id": 1,
        "availability_status": 1,
        "html_validation_status": 1,
        "scrape_stage": 1,
        "canonical_url": 1,
        "detail_error": 1,
        "scrape_error": 1,
    }
    preloaded_docs = None
    if order_filter or sort_specs:
        if order_filter == "prioridad":
            aggregate_sort = {
                "captacion_priority": 1,
                "captacion_sort_date": -1,
                "_id": -1,
            }
        elif order_filter == "recientes":
            aggregate_sort = {"captacion_sort_date": -1, "_id": -1}
        elif order_filter == "antiguas":
            aggregate_sort = {"captacion_sort_date": 1, "_id": -1}
        elif order_filter == "probabilidad":
            aggregate_sort = {"captacion_probability_sort": -1, "_id": -1}
        elif order_filter == "ultima_gestion":
            aggregate_sort = {"captacion_management_date": -1, "_id": -1}
        else:
            aggregate_sort = {}
            for key, direction in sort_specs:
                sort_key = {
                    "comuna": "captacion_comuna_sort",
                    "precio": "captacion_price_sort",
                    "owner_probability": "captacion_probability_sort",
                    # Antigüedad ASC = menos días = fecha más reciente.
                    "antiguedad": "captacion_sort_date",
                }[key]
                aggregate_sort[sort_key] = -direction if key == "antiguedad" else direction
            aggregate_sort["_id"] = -1
        # Los campos se materializan durante la ingesta/backfill, de modo que
        # Mongo puede usar un índice para ordenar antes de paginar.
        list_sort = aggregate_sort
    else:
        list_sort = {"updated_at": -1, "_id": -1}

    extraction_sort_stages = []
    if "captacion_sort_date" in list_sort and extraction_filter in ("nueva", "todos"):
        date_expression = (captacion_extraction_date_expression() if extraction_filter == "nueva"
                           else captacion_display_date_expression())
        extraction_sort_stages = [{"$addFields": {"_extraction_sort_date": date_expression}}]
        list_sort = {
            ("_extraction_sort_date" if key == "captacion_sort_date" else key): direction
            for key, direction in list_sort.items()
        }

    _facet_started = _perf_time.perf_counter()
    if preloaded_docs is not None:
        total_count = coll.count_documents(query)
        _raw_docs = preloaded_docs
    else:
        # Una sola ida a Mongo para el contador y los diez documentos visibles.
        facet_rows = list(coll.aggregate([
            {"$match": query},
            {"$facet": {
                "metadata": [{"$count": "total"}],
                "data": [
                    *extraction_sort_stages,
                    {"$sort": list_sort},
                    {"$skip": skip},
                    {"$limit": limit},
                    {"$project": projection},
                ],
            }},
        ]))
        facet_row = facet_rows[0] if facet_rows else {}
        metadata = facet_row.get("metadata") or []
        total_count = int((metadata[0] if metadata else {}).get("total") or 0)
        _raw_docs = facet_row.get("data") or []
    _facet_finished = _perf_time.perf_counter()
    _l_count = _facet_finished
    _l_cursor = _perf_time.perf_counter()
    
    items_paginated = []
    for doc in _raw_docs:
        norm = normalize_captacion_document(doc)
        gestion = norm["gestion"]
        is_new_yapo = is_new_yapo_cohort(doc)
        is_current_extraction = captacion_extraction_generation(doc) == "nueva"
        fecha_ref = (captacion_extraction_datetime(doc) if is_current_extraction
                     else get_captacion_capture_datetime(doc, allow_updated_at_fallback=not is_new_yapo))
        
        dias_portal = 0
        fecha_str = "S/I"
        if fecha_ref:
            try:
                dt_base = fecha_ref
                if isinstance(dt_base, str):
                    dt_base = datetime.fromisoformat(dt_base.replace("Z", "+00:00"))
                if dt_base.tzinfo is None:
                    dt_base = CHILE_TZ.localize(dt_base)
                elif dt_base.tzinfo != CHILE_TZ:
                    dt_base = dt_base.astimezone(CHILE_TZ)
                dias_portal = max(0, (get_chile_now().date() - dt_base.date()).days)
                fecha_str = dt_base.strftime("%d-%m-%Y")
            except Exception:
                pass
        
        # En los lotes Yapo nuevos, un dato ausente no se presenta como venta.
        op_display = "Sin información" if is_new_yapo else "VENTA"
        op_raw = norm.get("operacion", "")
        if op_raw and "arr" in str(op_raw).lower():
            op_display = "ARRIENDO"
        elif op_raw and "vent" in str(op_raw).lower():
            op_display = "VENTA"
        
        # Calcular UF/m2
        uf_m2_val = 0
        pu = norm["precio_uf"]
        doc_details = doc.get("details", {}) or {}
        m2 = doc_details.get("m2_total") or doc_details.get("m2_construidos") or 0
        if pu and m2 and float(m2) > 0:
            uf_m2_val = round(float(pu) / float(m2), 1)

        probability_display = norm["owner_probability_display"]
        if is_new_yapo and probability_display == "S/I":
            probability_display = "Probabilidad no calculada"
        availability_status = str(doc.get("availability_status") or "").strip().upper()
        availability_display = ""
        if is_new_yapo:
            if availability_status in {"", "NO_VERIFICADO"}:
                availability_display = "Disponibilidad pendiente"
            elif availability_status == "ACTIVO":
                availability_display = "Disponibilidad verificada"

        items_paginated.append({
            "id": norm["id"],
            "listing_id": doc.get("listing_id"),
            "url": norm["url"],
            "titulo": norm["titulo"],
            "comuna": norm["comuna"],
            "comuna_slug": norm["comuna_slug"],
            "operacion": op_display,
            "tipo_propiedad": (
                normalize_captacion_property_type(norm.get("tipo_propiedad"))
                or ("Sin información" if is_new_yapo else "S/I")
            ).title(),
            "precio": str(norm["precio"]).split("Ref.")[0].strip() if norm["precio"] else "S/I",
            "precio_uf": norm["precio_uf"],
            "precio_display": norm["precio_display"],
            "precio_uf_display": norm["precio_uf_display"],
            "precio_clp_display": norm["precio_clp_display"],
            "precio_raw_fallback": norm.get("precio_raw_fallback", norm.get("precio", "S/I")),
            "price_source_warning": detect_source_price_warning(
                op_display, norm["precio_uf"], norm["precio_clp"]
            ),
            "owner_probability_display": probability_display,
            "owner_probability_sort": norm["owner_probability_sort"],
            "owner_probability_title": norm["owner_probability_title"],
            "classification_state_label": format_captacion_classification_label(norm["classification_state"]),
            "yapo_classification_indicator": norm["yapo_classification_indicator"],
            "demand_priority": describe(demand_data, doc_segment(doc)),
            "extraction_generation": norm["extraction_generation"],
            "extraction_date_display": extraction_date_display(doc),
            "availability_display": availability_display,
            "is_new_yapo_cohort": is_new_yapo,
            "uf_m2": uf_m2_val,
            "estado": gestion.get("estado", "NUEVO"),
            "management_origin": captacion_management_origin_label(doc),
            "central_reply_label": (gestion.get("respuesta_centralizada") or {}).get("primary_label") if (gestion.get("respuesta_centralizada") or {}).get("assignment_cycle_id") == gestion.get("assignment_cycle_id") and gestion.get("assignment_cycle_id") else None,
            "ejecutivo": gestion.get("ejecutivo_asignado") or "Sin asignar",
            "ejecutivo_id": gestion.get("ejecutivo_id"),
            "score_captacion": norm["score_captacion"],
            "probabilidad": norm["probabilidad"],
            "classification_state": norm["classification_state"],
            "portal_label": norm["portal_label"],
            "origen": norm["origen"],
            "intentos": gestion.get("intent_count", 0),
            "fecha_detectado": format_relative_time(fecha_ref),
            "sort_date": fecha_ref or "",
            "dias_en_portal": dias_portal,
            "fecha_str": fecha_str,
            "fecha_es_captura": is_new_yapo,
            "fecha_es_extraccion": is_current_extraction,
            "fecha_disponible": fecha_ref is not None,
        })
    
    _l_enrich = _perf_time.perf_counter()
    _l_total = (_perf_time.perf_counter() - _l_start) * 1000
    if perf_context is not None:
        perf_context.update({
            "count_ms": round((_facet_finished - _facet_started) * 1000, 1),
            "portal_ms": round((_l_portal - _l_start) * 1000, 1),
            "ops_ms": round((_l_ops - _l_portal) * 1000, 1),
            "query_ms": round((_facet_finished - _facet_started) * 1000, 1),
            "enrich_ms": round((_l_enrich - _l_cursor) * 1000, 1),
            "total_ms": round(_l_total, 1),
        })
    logger.debug(
        f"[CAPTACION_LIST_PERF] count={(_l_count - _l_start)*1000:.0f} "
        f"ops={(_l_ops - _l_count)*1000:.0f} "
        f"query_sort={(_l_cursor - _l_ops)*1000:.0f} "
        f"enrich={(_l_enrich - _l_cursor)*1000:.0f} "
        f"total={_l_total:.0f}ms items={len(items_paginated)}"
    )
    
    if return_portals:
        return items_paginated, total_count, available_ops, available_portals, available_property_types
    return items_paginated, total_count, available_ops


def warm_captacion_shared_catalogs():
    """Compatibility hook: contextual catalogs cannot be warmed globally."""
    return {"portal_count": 0, "operation_count": 0, "elapsed_ms": 0.0}


def get_captacion_raw(obj_id):
    """Read the source document without running detail scoring or market queries."""
    from bson.errors import InvalidId

    db = get_db()
    coll = get_captacion_collection(db)
    try:
        query_id = ObjectId(obj_id)
    except (InvalidId, TypeError):
        query_id = str(obj_id)

    doc = coll.find_one({"_id": query_id})
    if not doc and query_id != str(obj_id):
        doc = coll.find_one({"_id": str(obj_id)})
    return doc


def get_captacion_detail(obj_id):
    _detail_cache_key = f"detail_full_{obj_id}"
    _cached = _l1_get(_detail_cache_key)
    if _cached is not None:
        return _cached

    doc = get_captacion_raw(obj_id)
    if not doc:
        return None
    
    norm = normalize_captacion_document(doc)
    details = norm["details"]
    gestion = norm["gestion"]
    
    # Antigüedad
    dias_portal = gestion.get("dias_en_portal", 0)
    try:
        dias_portal = int(dias_portal) if (dias_portal is not None and str(dias_portal) != "") else 0
    except:
        dias_portal = 0
    label_antiguedad = "Publicado"
    
    if dias_portal <= 0:
        dt_base = get_captacion_capture_datetime(doc)
        if dt_base:
            try:
                if isinstance(dt_base, str):
                    dt_base = datetime.fromisoformat(dt_base.replace("Z", "+00:00"))
                if dt_base.tzinfo is None:
                    dt_base = CHILE_TZ.localize(dt_base)
                elif dt_base.tzinfo != CHILE_TZ:
                    dt_base = dt_base.astimezone(CHILE_TZ)
                dias_portal = max(0, (get_chile_now().date() - dt_base.date()).days)
                label_antiguedad = "Captado"
            except Exception as e:
                logger.error(f"Error calculating antiquity for {obj_id}: {e}")
    
    gestion["dias_en_portal"] = dias_portal
    gestion["label_antiguedad"] = label_antiguedad
    # Keep legacy/publication age for the existing messaging context. The
    # visible extraction date is separate and never substitutes publication age.
    gestion["es_nueva_extraccion"] = captacion_extraction_generation(doc) == "nueva"
    extraction_dt = captacion_extraction_datetime(doc)
    gestion["fecha_extraccion_display"] = extraction_date_display(doc)
    gestion["dias_desde_extraccion"] = (max(0, (get_chile_now().date() - extraction_dt.astimezone(CHILE_TZ).date()).days) if extraction_dt else None)
    
    market = get_market_insights(norm["comuna"], norm["tipo_propiedad"] or "Departamento")
    score, prob, motivos, uf_m2, diff_pct = calculate_lead_score_captacion(details, market)
    
    price_uf = norm["precio_uf"]
    m2 = details.get("m2_total")
    
    # Teléfono
    raw_phone = norm.get("vendedor_telefono") or details.get("whatsapp_phone") or doc.get("whatsapp_phone") or ""
    vendedor_telefono = "".join(filter(str.isdigit, str(raw_phone)))
    if vendedor_telefono.startswith("9") and len(vendedor_telefono) == 9:
        vendedor_telefono = "56" + vendedor_telefono
    
    # Nombre: se deja vacío cuando no existe para que la plantilla muestre
    # "Propietario" como placeholder y no como un dato que pueda guardarse.
    vendedor_nombre = str(norm["vendedor_nombre"] or "").strip()
    if vendedor_nombre.casefold() in {"particular", "n/a", "no disponible", "propietario"}:
        vendedor_nombre = ""
    
    vendedor_email = norm.get("vendedor_email") or details.get("email") or details.get("vendedor_email") or ""
    notas_contacto = doc.get("notas_contacto") or ""
    
    pipeline_stages = [
        "Por contactar", "En gestión", "Contacto exitoso", "Sin respuesta", "Teléfono inválido",
        "Corredor", "Propiedad no disponible", "Publicación expirada", "No interesado",
        "Reunión agendada", "Captado", "Descartado", "Duplicado", "Sin teléfono"
    ]
    
    estado_actual = gestion.get("estado_captacion") or gestion.get("estado") or "Por contactar"
    if estado_actual in ["GESTION", "NUEVO", "DETECTADO", "INTENTO DE CONTACTO"]:
        estado_actual = "Por contactar"
    
    intent_count = gestion.get("intent_count", 0)
    
    comuna_name = norm["comuna"] or "su comuna"
    
    # Matching
    ma = {"exact": 0, "zone": 0, "broad": 0, "top_leads": [], "pitch_text": "Cargando demanda real...", "active_recent": 0, "high_match": 0}
    
    next_action = get_next_action_recommendation(
        score, diff_pct, details.get("dias_en_portal"),
        vendedor_nombre, comuna_name, price_uf, intent_count=intent_count, matching_data=ma
    )
    
    saludo = f"Hola {vendedor_nombre}" if vendedor_nombre != "Propietario" else "Hola"
    total_leads = ma.get("exact", 0) + ma.get("zone", 0)
    sales_count = market.get("sales_count", 0)
    sector_name = market.get("normalized_commune", comuna_name)
    avg_cierre = market.get("avg_uf_m2", 0)
    
    days_published = 0
    first_seen = doc.get("first_seen") or gestion.get("first_seen")
    if first_seen:
        try:
            fs_dt = first_seen
            if isinstance(fs_dt, str):
                fs_dt = datetime.fromisoformat(fs_dt.replace('Z', '+00:00'))
            days_published = (datetime.now(fs_dt.tzinfo if fs_dt.tzinfo else timezone.utc) - fs_dt).days
        except:
            pass
    
    if sales_count > 3:
        default_template = "gancho_cbr"
    elif total_leads > 3:
        default_template = "gancho_demanda"
    else:
        default_template = "gancho_suave"
    
    wa_templates = [
        {"id": "gancho_cbr", "label": "🔥 Gancho CBR", "text": f"{saludo}, ¿cómo estás? 👋\n\nEstuve revisando tu propiedad en {sector_name} y analizando ventas reales del Conservador en esa zona.\n\nHoy hay diferencias importantes entre lo que se publica y lo que realmente se está cerrando.\n\nTengo esos datos específicos de tu sector. ¿Te interesa que te los comparta?"},
        {"id": "gancho_demanda", "label": "🎯 Gancho Demanda", "text": f"{saludo}, ¿cómo estás? 👋\n\nTe escribo porque estamos trabajando con compradores activos buscando propiedades como la tuya en {sector_name}.\n\nPero no todas las propiedades están logrando conectar con esa demanda.\n\n¿Aún la tienes disponible?"},
        {"id": "gancho_suave", "label": "👋 Gancho Suave", "text": f"{saludo}, ¿cómo estás? 👋\n\nVi tu propiedad en {sector_name} y quería saber si aún la tienes disponible.\n\nTe pregunto porque el mercado en tu zona se está moviendo y puede haber una oportunidad si se trabaja bien."},
        {"id": "followup_1", "label": "🔁 Follow-up 1 (Data)", "text": f"{saludo}, te escribo de nuevo porque estuve revisando datos recientes de ventas en tu zona.\n\nHay propiedades que se están vendiendo bien cuando están correctamente posicionadas.\n\nSi aún la tienes disponible, vale la pena revisarlo con datos reales."},
        {"id": "respuesta_suave", "label": "💬 Respuesta Suave", "text": "Buenísimo 👍\n\nPara entender bien, ¿estás buscando vender ahora o solo evaluando opciones?"}
    ]
    
    # Historial: merge structured status_history + free-text notas
    historial = []
    status_log = gestion.get("status_history", [])
    if isinstance(status_log, list):
        for entry in status_log:
            ts = entry.get("timestamp")
            historial.append({
                "_sort_ts": ts,
                "fecha": format_relative_time(ts),
                "nota": f"Cambio de estado: {entry.get('from_state', '?')} → {entry.get('to_state', '?')}",
                "usuario": entry.get("user", "Sistema"),
                "canal": "estado",
                "is_status_change": True,
            })
    notas_raw = gestion.get("notas", [])
    if isinstance(notas_raw, list):
        for n in notas_raw:
            ts = n.get("timestamp")
            historial.append({
                "_sort_ts": ts,
                "fecha": format_relative_time(ts),
                "nota": n.get("content", ""),
                "usuario": n.get("usuario", "Sistema"),
                "canal": n.get("canal", "Desconocido"),
                "is_status_change": False,
            })
    historial.sort(
        key=lambda item: (item.get("_sort_ts") or datetime(2000, 1, 1)),
        reverse=True,
    )
    for item in historial:
        item.pop("_sort_ts", None)
    historial = historial[:50]
    
    _result = dict(norm)
    _result.update({
        "ma": ma,
        "m2_total": m2,
        "uf_m2": uf_m2,
        "dormitorios": details.get("dormitorios"),
        "banos": details.get("banos"),
        "score_captacion": score,
        "probabilidad": prob,
        "motivos_score": motivos,
        "wa_templates": wa_templates,
        "vendedor_nombre": vendedor_nombre,
        "vendedor_telefono": vendedor_telefono,
        "vendedor_email": vendedor_email,
        "notas_contacto": notas_contacto,
        "estado_captacion": estado_actual,
        "pipeline_stages": pipeline_stages,
        "default_template_id": default_template,
        "days_published": days_published,
        "sales_count": sales_count,
        "avg_cierre": avg_cierre,
        "sector_name": sector_name,
        "total_leads": total_leads,
        "next_action": next_action,
        "dynamic_actions": doc.get("dynamic_actions", {}),
        "market_stats": market,
        "diff_pct": diff_pct,
        "overprice_pct": diff_pct if diff_pct > 0 else 0,
        "intent_count": intent_count,
        "historial": historial,
        "seduction_context": doc.get("seduction_context", {}),
        "cluster_id": (doc.get("metadata") or {}).get("cluster_id") or doc.get("cluster_id"),
        "zone": (doc.get("metadata") or {}).get("zone") or doc.get("zone"),
        "tipo": norm["tipo_propiedad"],
        "operacion": norm["operacion"],
        "classification_state": norm["classification_state"],
        "classification_source": norm["classification_source"],
        "classification_evidence": norm["classification_evidence"],
        "portal_label": norm["portal_label"],
        "origen": norm["origen"],
        "is_incierto": norm["classification_state"] == "INCIERTO",
    })
    
    _l1_set(_detail_cache_key, _result, expire_seconds=45)
    return _result


def get_captacion_update_state(obj_id, operation_id=None):
    """Read the persisted update marker without using the detail cache."""
    db = get_db()
    coll = get_captacion_collection(db)
    try:
        query_id = ObjectId(obj_id)
    except Exception:
        query_id = str(obj_id)

    doc = coll.find_one({"_id": query_id}, {"_id": 1, "gestion": 1})
    if not doc:
        doc = coll.find_one({"_id": str(obj_id)}, {"_id": 1, "gestion": 1})
    if not doc:
        return None

    gestion = dict(doc.get("gestion") or {})
    stored_operation_id = str(gestion.get("last_update_operation_id") or "").strip() or None
    requested_operation_id = str(operation_id or "").strip() or None
    core_persisted = bool(
        requested_operation_id
        and stored_operation_id
        and requested_operation_id == stored_operation_id
    )
    return {
        "id": str(doc.get("_id") or obj_id),
        "gestion": gestion,
        "status": gestion.get("estado_captacion") or gestion.get("estado") or "NUEVO",
        "operation_id": stored_operation_id,
        "core_persisted": core_persisted,
        "persisted": core_persisted and bool(gestion.get("last_update_completed_at")),
    }

def run_captacion_secondary_effects(obj_id, old_status, status, user_name, notes):
    """Run non-blocking score and audit updates after the durable write."""
    db = get_db()
    try:
        from chatbot.metrics import update_captacion_metrics
        update_captacion_metrics(db, obj_id)
    except Exception:
        logger.exception("Error updating captacion metrics for %s", obj_id)

    try:
        log_event(str(obj_id), EventType.STAGE_CHANGE.value, user_name, {
            "old_stage": old_status,
            "new_stage": status,
            "notes": notes,
            "source": "captacion",
        })
    except Exception:
        logger.exception("Error logging captacion status change event for %s", obj_id)


def update_captacion_status(
    obj_id, status, notes=None, channel=None, outcome=None, user_name="Sistema",
    next_followup=None, user_doc=None, followup_token=None, operation_id=None,
    current_doc=None, defer_secondary_effects=False, perf_context=None,
):
    db = get_db()
    operation_id = str(operation_id or "").strip() or None
    
    now = get_chile_now() # Store as Date object, not string
    
    try:
        query_id = ObjectId(obj_id)
    except Exception:
        query_id = str(obj_id)
        
    if current_doc is None:
        current_doc = get_captacion_collection(db).find_one({"_id": query_id})
        if not current_doc:
            current_doc = get_captacion_collection(db).find_one({"_id": str(obj_id)})
            if not current_doc:
                return False

        
    current_gestion = current_doc.get("gestion", {}) or {}
    old_status = current_gestion.get("estado_captacion") or current_gestion.get("estado") or "NUEVO"
    operation_already_applied = bool(
        operation_id
        and str(current_gestion.get("last_update_operation_id") or "").strip() == operation_id
    )
    if operation_already_applied and current_gestion.get("last_update_completed_at"):
        return True
    decision_previous_status = (
        current_gestion.get("last_update_previous_status")
        if operation_already_applied
        else old_status
    ) or old_status
    manual_decision = evaluate_manual_decision(
        status=status,
        previous_status=decision_previous_status,
        notes=notes,
        outcome=outcome,
        is_automatic=not bool(user_doc),
    )
    
    # 1. Preparar campos de actualización de alto nivel
    update_fields = {
        "gestion.estado": status,
        "gestion.estado_captacion": status,
        "gestion.fecha_ultima_gestion": now,
        "captacion_priority": 0 if status in AVAILABLE_STATES else 1,
        "captacion_management_date": now,
    }
    
    followup_error = None
    if next_followup and not operation_already_applied:
        update_fields["gestion.next_followup"] = next_followup
        # Persist the task now; issue the signed URL only when the worker
        # reaches execute_at and is ready to send WhatsApp.
        try:
            from chatbot.followup_tracking import (
                TRACKING_VERSION as FOLLOWUP_TRACKING_VERSION,
                ensure_followup_indexes,
                record_followup_event,
            )

            creator_id = str((user_doc or {}).get("_id") or "").strip()
            if not creator_id:
                logger.error(
                    "[FOLLOWUP] token_issue_failed obj_id=%s reason=creator_missing",
                    obj_id,
                )
                raise ValueError("followup_creator_missing")

            # Handle formats: "2023-12-31 15:00" or ISO.
            date_str = next_followup.replace("T", " ").replace("Z", "")
            try:
                execute_at = datetime.strptime(date_str, "%Y-%m-%d %H:%M")
            except ValueError:
                execute_at = datetime.fromisoformat(date_str)
            if execute_at.tzinfo is None:
                execute_at = CHILE_TZ.localize(execute_at)

            obj_id_str = str(obj_id)
            audit_note = str(notes).strip() if notes and str(notes).strip() else None
            if any("?" in str(value or "") for value in (audit_note, old_status)):
                logger.error("Rejected captacion reminder with degraded Unicode input")
                return False
            idempotency_key = (
                f"captacion_reminder:{obj_id_str}:{execute_at.astimezone(timezone.utc).isoformat()}"
                f":{creator_id}"
            )
            ensure_followup_indexes(db)
            existing_task = db["crm_tasks"].find_one({
                "idempotency_key": idempotency_key,
                "followup_tracking_version": FOLLOWUP_TRACKING_VERSION,
            })
            if not existing_task:
                # Historical v1 tasks with the same key must not block a new
                # v2 task. Only pending tasks are superseded.
                db["crm_tasks"].update_many(
                    {"lead_type": "captacion", "obj_id": obj_id_str, "status": "pending"},
                    {"$set": {"status": "completed", "resolved_at": now, "resolution": "superseded"}}
                )
                inserted_new = True
                task = {
                    "task_id": str(uuid.uuid4()),
                    "message_domain": "captacion_reminder",
                    "message_type": "scheduled_reminder",
                    "recipient_role": "executive",
                    "created_by_user_id": creator_id,
                    "target_user_id": creator_id,
                    "recipient_user_id": creator_id,
                    "recipient_name": (user_doc or {}).get("nombre") or user_name,
                    "state_at_creation": old_status,
                    "audit_note": audit_note,
                    "idempotency_key": idempotency_key,
                    "lead_type": "captacion",
                    "followup_tracking_version": FOLLOWUP_TRACKING_VERSION,
                    "followup_token_version": 2,
                    "attribution_status": "attributed",
                    "phone": "+56900000000",
                    "obj_id": obj_id_str,
                    "target_name": user_name,
                    "type": "REMINDER_CAPTACION",
                    "status": "pending",
                    "scheduled_at": execute_at,
                    "execute_at": execute_at,
                    "attempts": 0,
                    "created_at": now,
                    "note": (
                        str(notes).strip() if notes and str(notes).strip()
                        else f"Contactar captación: {current_doc.get('title') or current_doc.get('details', {}).get('titulo', 'Sin título')} (Score: {current_doc.get('score_captacion', 0)})"
                    ),
                    "agent": user_name,
                }
                try:
                    db["crm_tasks"].insert_one(task)
                except DuplicateKeyError:
                    # A concurrent retry may win the v2 partial unique index.
                    inserted_new = False
                    task = db["crm_tasks"].find_one({
                        "idempotency_key": idempotency_key,
                        "followup_tracking_version": FOLLOWUP_TRACKING_VERSION,
                    })
                    if not task:
                        raise
                if inserted_new:
                    try:
                        record_followup_event(
                            db,
                            task=task,
                            event_type="reminder_scheduled",
                            occurred_at=now,
                            source="captacion_crm",
                            actor_user_id=creator_id,
                        )
                    except ValueError:
                        pass
        except Exception as e:
            logger.error(f"Error scheduling captacion task: {e}")
            followup_error = e

    if followup_error is not None:
        raise RuntimeError("No se pudo guardar el seguimiento programado") from followup_error

    if operation_id and not operation_already_applied:
        update_fields.update({
            "gestion.last_update_operation_id": operation_id,
            "gestion.last_update_operation_at": now,
            "gestion.last_update_previous_status": old_status,
            "gestion.last_update_completed_at": None,
        })
    
    # 2. Incrementar contador de intentos si es una acción de contacto
    inc_fields = {}
    if outcome or (notes and "Intento" in notes):
        inc_fields["gestion.intent_count"] = 1
        update_fields["gestion.last_contact"] = now
        if channel: update_fields["gestion.last_channel"] = channel

    # 3. Empujar nota estructurada solo si hay contenido
    push_fields = {}
    if notes:
        push_fields["gestion.notas"] = {
            "content": notes,
            "timestamp": now,
            "usuario": user_name,
            "canal": channel or "Manual",
            "resultado": outcome
        }
    
    # Si cambió el estado, registrar el cambio
    if old_status != status and not operation_already_applied:
        push_fields["gestion.status_history"] = {
            "timestamp": now,
            "user": user_name,
            "from_state": old_status,
            "to_state": status
        }
    
    update_params = {"$set": update_fields}
    if inc_fields and not operation_already_applied: update_params["$inc"] = inc_fields
    if push_fields and not operation_already_applied: update_params["$push"] = push_fields

    if not operation_already_applied:
        write_result = get_captacion_collection(db).update_one(
            {"_id": current_doc["_id"], **({"gestion.last_update_operation_id": {"$ne": operation_id}} if operation_id else {})},
            update_params,
        )
        matched_count = getattr(write_result, "matched_count", None)
        if operation_id and matched_count == 0:
            latest = get_captacion_collection(db).find_one(
                {"_id": current_doc["_id"]}, {"gestion.last_update_operation_id": 1}
            ) or {}
            latest_operation_id = str(
                (latest.get("gestion") or {}).get("last_update_operation_id") or ""
            ).strip()
            if latest_operation_id != operation_id:
                raise RuntimeError("La actualización no pudo confirmarse en MongoDB")
            operation_already_applied = True
    if old_status != status and not operation_already_applied:
        # La revisión vive en Mongo y permite invalidar snapshots de otros
        # workers, además de la limpieza local que ya realiza este módulo.
        bump_captacion_kpi_revision(db)
    if user_doc and manual_decision.get("eligible"):
        manual_result = record_manual_management_decision(
            db,
            property_doc=current_doc,
            actor_user=user_doc,
            status=status,
            previous_status=decision_previous_status,
            notes=notes,
            outcome=outcome,
            now=now,
            operation_id=operation_id,
        )
        if followup_token and manual_result.get("event_id"):
            try:
                from chatbot.followup_tracking import record_followup_management
                record_followup_management(
                    db,
                    token=followup_token,
                    entity_id=obj_id,
                    executive_id=str(user_doc.get("_id") or ""),
                    management_event_id=manual_result["event_id"],
                    occurred_at=now,
                    followup_cycle_id=manual_result.get("assignment_cycle_id"),
                )
            except ValueError:
                # A bad or legacy token must not invalidate a valid status
                # change; the management simply remains unattributed.
                pass
    _invalidate_detail_cache(obj_id)
    _invalidate_captacion_list_cache()
    try:
        from captacion_goals import clear_captacion_management_rows_cache
        clear_captacion_management_rows_cache()
    except Exception:
        logger.debug("No se pudo invalidar la caché de ledger de captación", exc_info=True)
    
    if not defer_secondary_effects:
        run_captacion_secondary_effects(obj_id, old_status, status, user_name, notes)

    if operation_id:
        get_captacion_collection(db).update_one(
            {"_id": current_doc["_id"], "gestion.last_update_operation_id": operation_id},
            {"$set": {"gestion.last_update_completed_at": now}},
        )

    return True

def update_contact_info(obj_id, nombre=None, telefono=None, email=None, notas=None, user_name="Sistema", user_id=None, return_details=False):
    db = get_db()
    
    try:
        query_id = ObjectId(obj_id)
    except Exception:
        query_id = str(obj_id)
        
    current_doc = get_captacion_collection(db).find_one({"_id": query_id})
    if not current_doc:
        current_doc = get_captacion_collection(db).find_one({"_id": str(obj_id)})
        if not current_doc:
            return False
        
    details = current_doc.get("details", {}) or {}
    
    update_fields = {}
    audit_changes = []
    now = get_chile_now()
    contact_identity = None
    known_broker_match = None
    
    nombre_limpio = str(nombre or "").strip()
    nombre_actual = str(details.get("publicador") or "").strip()
    if nombre_limpio and nombre_limpio.casefold() != "propietario" and nombre_limpio != nombre_actual:
        update_fields["details.publicador"] = nombre_limpio
        audit_changes.append({
            "timestamp": now,
            "user": user_name,
            "field": "nombre",
            "old_value": details.get("publicador"),
            "new_value": nombre_limpio
        })
        
    if telefono:
        clean_phone = normalize_phone(telefono)
        if not clean_phone:
            logger.warning("[CAPTACION_CONTACT] invalid_phone_rejected property_id=%s", obj_id)
            return False
        previous_phone = normalize_phone(
            current_doc.get("telefono_normalizado")
            or details.get("whatsapp_phone")
            or details.get("telefono")
        )
        if clean_phone != previous_phone:
            phone_actor = str(user_id or user_name or "Sistema")
            old_version = current_doc.get("phone_version") or 0
            try:
                next_version = int(old_version) + 1
            except (TypeError, ValueError):
                next_version = 1
            update_fields["details.whatsapp_phone"] = clean_phone
            updated_doc = dict(current_doc)
            updated_details = dict(details)
            updated_details["whatsapp_phone"] = clean_phone
            updated_doc["details"] = updated_details
            update_fields["telefono_normalizado"] = clean_phone
            update_fields["phone_normalized"] = clean_phone
            update_fields["phone_source"] = "EXECUTIVE"
            update_fields["phone_added_at"] = now
            update_fields["phone_added_by"] = phone_actor
            update_fields["phone_original_value"] = str(telefono)
            update_fields["phone_version"] = next_version
            audit_changes.append({
                "timestamp": now,
                "user": user_name,
                "field": "telefono",
                "old_value": details.get("whatsapp_phone"),
                "new_value": clean_phone,
                "phone_normalized": clean_phone,
                "phone_source": "EXECUTIVE",
                "phone_added_by": phone_actor,
                "phone_version": next_version,
            })
            
    if email and email != details.get("email"):
        update_fields["details.email"] = email
        audit_changes.append({
            "timestamp": now,
            "user": user_name,
            "field": "email",
            "old_value": details.get("email"),
            "new_value": email
        })
        
    if notas and notas != current_doc.get("notas_contacto"):
        update_fields["notas_contacto"] = notas
        # No audit for free-text notes, just update it
    
    update_params = {}
    if update_fields:
        update_params["$set"] = update_fields
    if audit_changes:
        update_params["$push"] = {"audit.contact_changes": {"$each": audit_changes}}
        
    if update_params:
        get_captacion_collection(db).update_one(
            {"_id": current_doc["_id"]},
            update_params
        )
        _invalidate_detail_cache(obj_id)
        _invalidate_captacion_list_cache()
        
        # LOG EVENT CENTRAL: Registro de Teléfono
        if telefono:
            try:
                log_event(str(obj_id), EventType.REGISTER_PHONE.value, user_name, {
                    "phone_registered": telefono,
                    "phone_normalized": normalize_phone(telefono),
                    "phone_source": "EXECUTIVE",
                    "source": "captacion"
                })
            except Exception as e:
                logger.error(f"Error logging register phone event: {e}")

    if telefono and (phone_learning_enabled() or current_doc.get("origen") == "yapo"):
        lookup_doc = dict(current_doc)
        lookup_details = dict(details)
        lookup_doc["details"] = lookup_details
        normalized_phone = normalize_phone(telefono)
        lookup_details["whatsapp_phone"] = normalized_phone
        for key in ("telefono_normalizado", "phone_normalized", "whatsapp_phone", "contact_phone", "telefono"):
            lookup_doc[key] = normalized_phone
        contact_identity = get_contact_identity_evidence(db, lookup_doc) if phone_learning_enabled() else None
        if not contact_identity and normalized_phone:
            from broker_registry import resolve_broker_identity
            broker = resolve_broker_identity(db, {"phone_normalized": normalized_phone}, include_alias=False)
            identity = broker.get("identity") or {}
            if (broker.get("match_type") == "EXACT_PHONE" and identity.get("active") is True
                    and any(e.get("source") == "EXECUTIVE" for e in broker.get("evidence", []))):
                contact_identity = {"status": "CORREDOR_CONFIRMED", "phone_normalized": normalized_phone,
                                    "executive_registry_match": True,
                                    "identity_key": "phone:" + normalized_phone, "_id": broker["broker_identity_id"]}
        if contact_identity and str(contact_identity.get("status") or "").upper() == "CORREDOR_CONFIRMED":
            from captacion_management import record_known_broker_auto_match
            known_broker_match = record_known_broker_auto_match(
                db,
                property_doc=lookup_doc,
                identity=contact_identity,
                actor_user_id=user_id,
                actor_name=user_name,
                now=now,
            )

    if return_details:
        return {
            "ok": True,
            "known_broker_auto_match": bool(known_broker_match and known_broker_match.get("matched")),
            "message": (known_broker_match or {}).get("message"),
            "identity_status": (contact_identity or {}).get("status"),
            "identity_id": str((contact_identity or {}).get("_id") or (contact_identity or {}).get("identity_key") or ""),
            "known_broker_event_id": (known_broker_match or {}).get("event_id"),
            "resulting_state": (
                "Corredor"
                if known_broker_match and known_broker_match.get("matched")
                else None
            ),
        }

    return True

def log_captacion_activity(
    obj_id,
    user_name,
    action,
    channel,
    message,
    phone,
    result,
    template_used=None,
    user_doc=None,
):
    db = get_db()
    now = get_chile_now()

    try:
        query_id = ObjectId(obj_id)
    except Exception:
        query_id = str(obj_id)
    property_doc = get_captacion_collection(db).find_one({"_id": query_id})
    if not property_doc and query_id != str(obj_id):
        property_doc = get_captacion_collection(db).find_one({"_id": str(obj_id)})
    if not property_doc:
        raise LookupError("Propiedad de captación no encontrada")
    if user_doc and not can_manage_captacion(user_doc, property_doc):
        raise PermissionError("No tienes permiso para gestionar esta captación")

    attempt = start_management_attempt(
        db,
        property_doc=property_doc,
        actor_user=user_doc or {},
        action=action,
        channel=channel,
        message=message,
        phone=phone,
        template_used=template_used,
        now=now,
    )

    activity_entry = {
        "timestamp": now,
        "user": user_name,
        "user_id": str((user_doc or {}).get("_id") or ""),
        "action": "action_initiated",
        "original_action": action,
        "channel": channel,
        "message": message,
        "phone": phone,
        "result": "pending_confirmation",
        "attempt_id": attempt["attempt_id"],
    }
    if template_used:
        activity_entry["template_used"] = template_used

    get_captacion_collection(db).update_one(
        {"_id": property_doc["_id"]},
        {"$push": {"gestion.actividades": activity_entry}}
    )
    _invalidate_detail_cache(obj_id)
    _invalidate_captacion_list_cache()

    # Auditoría de intención: abrir una app externa nunca acredita la meta.
    try:
        log_event(str(property_doc["_id"]), "captacion_action_initiated", user_name, {
            "action": action,
            "channel": channel,
            "attempt_id": attempt["attempt_id"],
            "message_summary": message[:100] if message else "",
            "phone_target": phone,
            "source": "captacion"
        })
    except Exception as e:
        logger.error(f"Error logging captacion activity event: {e}")

    return {"ok": True, "credited": False, **attempt}


def confirm_captacion_activity(attempt_id, user_doc, result, notes=None, followup_token=None, commercial_result=None):
    if not user_doc or not user_doc.get("_id"):
        raise PermissionError("Usuario sin identidad válida")
    confirmed = confirm_management_attempt(
        get_db(),
        attempt_id=attempt_id,
        actor_user=user_doc,
        result=result,
        notes=notes,
        commercial_result=commercial_result,
    )
    if followup_token and confirmed.get("event_id"):
        try:
            from chatbot.followup_tracking import record_followup_management
            record_followup_management(
                get_db(),
                token=followup_token,
                entity_id=confirmed.get("property_id") or "",
                executive_id=str(user_doc.get("_id") or ""),
                management_event_id=confirmed["event_id"],
                occurred_at=confirmed.get("occurred_at"),
                followup_cycle_id=confirmed.get("assignment_cycle_id"),
            )
        except ValueError:
            pass
    return confirmed

def normalize_commune(name):
    """
    Normalización profunda de comunas para matching.
    Maneja: acentos, minúsculas, caracteres especiales, y sinónimos comunes.
    """
    if not name: 
        return "unknown"
        
    import unicodedata
    # 1. Básicos: Lowercase y Strip
    name = str(name).lower().strip()
    
    # 2. Sinónimos Críticos
    mapping = {
        "stgo": "santiago",
        "santiago centro": "santiago",
        "nunoa": "ñuñoa",
        "vina del mar": "viña del mar",
        "pena lolen": "peñalolen",
        "penalolen": "peñalolen"
    }
    if name in mapping:
        name = mapping[name]
        
    # 3. Remover acentos y caracteres raros
    name = "".join(c for c in unicodedata.normalize('NFD', name) if unicodedata.category(c) != 'Mn')
    name = name.replace("-", " ").replace("_", " ")
    
    # 4. Limpieza final: solo letras y números
    name = re.sub(r'[^a-z0-9 ]', '', name)
    # Colapsar espacios múltiples y strip
    name = " ".join(name.split())
    
    return name if name else "unknown"

def generate_cluster_id(prop_data):
    """
    Genera un ID único de segmento para matching masivo.
    Formato: [COMUNA]-[TIPO]-[OPERACION]
    Handle de datos anidados (algunas colecciones usan 'details')
    """
    # Intentar obtener datos de la raíz, de 'metadata' o de 'details'
    metadata = prop_data.get("metadata", {})
    details = prop_data.get("details", {})
    
    # Priorizar cluster_id ya existente
    existing_cluster = prop_data.get("cluster_id") or metadata.get("cluster_id")
    if existing_cluster:
        return existing_cluster

    comuna_raw = prop_data.get("comuna") or details.get("comuna") or metadata.get("comuna") or "desconocida"
    comuna = normalize_commune(comuna_raw)
    
    tipo_raw = (prop_data.get("tipo") or prop_data.get("tipo_propiedad") or 
                details.get("tipo") or details.get("tipo_propiedad") or 
                metadata.get("tipo") or "").lower()
    
    if "depto" in tipo_raw or "departamento" in tipo_raw:
        tipo = "DEPTO"
    elif "casa" in tipo_raw:
        tipo = "CASA"
    elif "oficina" in tipo_raw:
        tipo = "OFICINA"
    elif "local" in tipo_raw:
        tipo = "LOCAL"
    elif "sitio" in tipo_raw or "terreno" in tipo_raw:
        tipo = "TERRENO"
    else:
        tipo = "OTRO"
        
    op_raw = (prop_data.get("operacion") or details.get("operacion") or 
              prop_data.get("tipo_operacion") or details.get("tipo_operacion") or 
              metadata.get("operacion") or "").lower()
              
    if "arriendo" in op_raw or "alquiler" in op_raw:
        op = "A"
    else:
        op = "V"
        
    return f"{comuna.upper()}-{tipo}-{op}"

# ============================================
# SISTEMA INTELIGENTE DE MATCHING (3 CAPAS)
# ============================================

# Macro-zonas geográficas (cada comuna en UNA sola zona)
MACRO_ZONES = {
    "RM-SUR": [
        "la florida", "san miguel", "la cisterna", "san joaquin",
        "la granja", "lo espejo", "san ramon", "la pintana",
        "el bosque", "pedro aguirre cerda", "puente alto"
    ],
    "RM-CENTRO": [
        "santiago", "santiago centro", "estacion central",
        "independencia", "recoleta", "quinta normal"
    ],
    "RM-ORIENTE": [
        "providencia", "nunoa", "ñuñoa", "las condes", "vitacura",
        "lo barnechea", "la reina", "penalolen", "peñalolen", "macul"
    ],
    "RM-PONIENTE": [
        "maipu", "cerrillos", "pudahuel", "lo prado",
        "cerro navia", "renca"
    ],
    "RM-NORTE": [
        "quilicura", "huechuraba", "conchali", "colina", "lampa"
    ],
    "COSTA-V": [
        "vina del mar", "viña del mar", "valparaiso", "concon",
        "quilpue", "villa alemana"
    ],
    "LITORAL": [
        "el tabo", "el quisco", "algarrobo", "cartagena",
        "santo domingo", "san antonio"
    ],
}

# Lookup directo: comuna_normalizada -> zona (Diseño Unívoco)
_COMUNA_TO_ZONE = {}
for zone_name, comunas in MACRO_ZONES.items():
    for c in comunas:
        c_norm = normalize_commune(c)
        # Prioridad: No sobreescribir si ya existe (evita duplicados como San Joaquín)
        if c_norm not in _COMUNA_TO_ZONE:
            _COMUNA_TO_ZONE[c_norm] = zone_name


def get_zone_for_comuna(comuna_raw):
    """Retorna la macro-zona para una comuna, o None si no está mapeada."""
    norm = normalize_commune(comuna_raw)
    return _COMUNA_TO_ZONE.get(norm)


def _normalize_tipo(tipo_raw):
    """Normaliza tipo de propiedad a código estándar."""
    if not tipo_raw:
        return "OTRO"
    t = str(tipo_raw).lower()
    if "depto" in t or "departamento" in t or "monoambiente" in t:
        return "DEPTO"
    elif "casa" in t:
        return "CASA"
    elif "oficina" in t:
        return "OFICINA"
    elif "local" in t:
        return "LOCAL"
    elif "sitio" in t or "terreno" in t or "parcela" in t:
        return "TERRENO"
    return "OTRO"


def _normalize_operacion(op_raw):
    """Normaliza operación a V o A."""
    if not op_raw:
        return "V"
    o = str(op_raw).lower()
    if "arriendo" in o or "alquiler" in o or "renta" in o:
        return "A"
    return "V"


def _robust_extract_metadata(prop_data: dict, details: dict) -> dict:
    """
    Fallback: extrae comuna, tipo y operación escaneando texto libre
    cuando los campos estructurados están vacíos.
    Retorna dict con claves: comuna, tipo, operacion (strings crudos).
    """
    # Textos libres para escanear
    url = (prop_data.get("url") or "").lower()
    desc = (details.get("descripcion") or "").lower()
    company = (details.get("nombre_corredora") or details.get("company_name") or "").lower()
    titulo = (details.get("titulo") or "").lower()
    combined = f"{url} {desc} {company} {titulo}"

    result = {"comuna": "", "tipo": "", "operacion": ""}

    # --- 1. Detectar operación ---
    if not result["operacion"]:
        if any(k in combined for k in ["arriendo", "alquiler", "renta", "bienes-raices-alquiler"]):
            result["operacion"] = "Arriendo"
        elif any(k in combined for k in ["venta", "compra", "bienes-raices-venta"]):
            result["operacion"] = "Venta"

    # --- 2. Detectar tipo de propiedad ---
    if not result["tipo"]:
        tipo_keywords = [
            ("Departamento", ["departamento", "dpto", "depto", "apartamento", "apart"]),
            ("Casa", ["casa ", "casas ", "residencia"]),
            ("Oficina", ["oficina", "local comercial", "local"]),
            ("Terreno", ["terreno", "sitio", "parcela"]),
            ("Bodega", ["bodega", "warehouse"]),
        ]
        for tipo_name, kws in tipo_keywords:
            if any(k in combined for k in kws):
                result["tipo"] = tipo_name
                break

    # --- 3. Detectar comuna (escanea contra todas las comunas conocidas) ---
    if not result["comuna"]:
        # Lista de comunas conocidas ordenadas por longitud desc (evita match parcial)
        known_comunas = sorted(COMUNA_TO_ZONE.keys(), key=len, reverse=True)
        for c in known_comunas:
            # Buscar con normalize: ñuñoa → nunoa en el text también
            c_norm = c.replace("ñ", "n").replace("é", "e").replace("á", "a").replace("ó", "o").replace("ú", "u")
            if c in combined or c_norm in combined:
                result["comuna"] = c
                break

    return result

# --- HELPERS & NORMALIZATION ---
# CHILE_TZ imported at top

def get_chile_now():
    """Retorna datetime actual en Chile."""
    return datetime.now(CHILE_TZ)

def ensure_leads_indexes():
    """Ensure required lead indexes, creating only indexes that are absent.

    This function is called during module initialization for legacy reasons.
    Unconditionally issuing createIndexes on every API import adds needless
    Mongo round-trips (and can block a scraper before distribution starts).
    """
    try:
        db = get_db()
        coll = get_captacion_collection(db)
        required_indexes = (
            ("idx_captacion_origen_listing_id", [("origen", 1), ("listing_id", 1)], {"unique": True}),
            ("idx_captacion_asignacion", [("origen", 1), ("classification.state", 1), ("comuna_slug", 1), ("gestion.ejecutivo_id", 1), ("gestion.estado", 1)], {}),
            ("idx_captacion_agente_listado", [("gestion.ejecutivo_id", 1), ("gestion.estado", 1), ("comuna_slug", 1), ("updated_at", -1)], {}),
            ("idx_captacion_clasificacion", [("origen", 1), ("classification.state", 1), ("comuna_slug", 1)], {}),
            ("idx_captacion_owner_probability", [("origen", 1), ("classification.state", 1), ("classification.owner_probability", -1), ("_id", -1)], {}),
            ("idx_captacion_default_sort", [("origen", 1), ("classification.state", 1), ("updated_at", -1), ("_id", -1)], {}),
            ("idx_captacion_priority_materialized", [("origen", 1), ("classification.state", 1), ("captacion_priority", 1), ("captacion_sort_date", -1), ("_id", -1)], {}),
            ("idx_captacion_date_materialized", [("origen", 1), ("classification.state", 1), ("captacion_sort_date", -1), ("_id", -1)], {}),
            ("idx_captacion_price_materialized", [("origen", 1), ("classification.state", 1), ("captacion_price_sort", 1), ("_id", -1)], {}),
            ("idx_captacion_probability_materialized", [("origen", 1), ("classification.state", 1), ("captacion_probability_sort", -1), ("_id", -1)], {}),
            ("idx_captacion_comuna_materialized", [("origen", 1), ("classification.state", 1), ("captacion_comuna_sort", 1), ("_id", -1)], {}),
            ("idx_captacion_phone_normalized", [("telefono_normalizado", 1)], {}),
            ("idx_captacion_price_uf_range", [("precio_uf_normalizado", 1), ("_id", -1)], {}),
            ("idx_captacion_price_clp_range", [("precio_clp_normalizado", 1), ("_id", -1)], {}),
        )
        existing = {item.get("name") for item in coll.list_indexes()}
        for index_name, index_spec, options in required_indexes:
            if index_name in existing:
                continue
            try:
                coll.create_index(index_spec, name=index_name, **options)
            except Exception:
                # Preserve the historical best-effort behavior for deployments
                # where an index is temporarily unavailable or incompatible.
                pass

        cache_indexes = {item.get("name") for item in db["system_cache"].list_indexes()}
        if "expires_at_1" not in cache_indexes:
            try:
                db["system_cache"].create_index("expires_at", expireAfterSeconds=0)
            except Exception:
                pass

        logger.info("Captación indexes verified; only missing indexes are created.")
    except Exception as e:
        logger.error(f"Error creando indices: {e}")

def _get_lead_days_old(lead):
    # Priorizamos la última actividad conocida sobre la fecha de creación
    created = lead.get("created_at") or lead.get("fecha_creacion")
    last_act = lead.get("ultima_actualizacion_bi")
    
    # Convertir ambos a datetime para comparar
    def parse_dt(val):
        if not val: return None
        try:
            if isinstance(val, str):
                # Handle YYYY-MM-DD HH:MM:SS format from BI
                if " " in val and ":" in val and "+" not in val and "Z" not in val:
                    dt = datetime.strptime(val, "%Y-%m-%d %H:%M:%S")
                else:
                    dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
            else:
                dt = val
            
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=CHILE_TZ)
            return dt.astimezone(CHILE_TZ)
        except Exception:
            return None

    dt_created = parse_dt(created)
    dt_last = parse_dt(last_act)
    
    # Usar el más reciente
    effective_dt = dt_last or dt_created
    if not effective_dt:
        return 0
        
    diff = get_chile_now() - effective_dt
    return max(0, diff.days)

def _extract_numeric(val):
    """Safely extracts a float from a string or number, handling suffixes like 'UF'."""
    if val is None or val == "":
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        # Remove anything that's not a digit or a dot (ignoring separators like commas for now)
        # But we must preserve the decimal point. 
        # Actually, simpler: keep only digits and '.'
        clean = "".join(c for c in val if c.isdigit() or c == "." or c == ",")
        if not clean:
            return 0.0
        # If it has a comma and a dot, it's messy. If only comma, replace with dot.
        if "," in clean and "." not in clean:
            clean = clean.replace(",", ".")
        elif "," in clean and "." in clean:
            # Assume 1.234,56 format or similar. Remove the dot (thousands) and replace comma.
            clean = clean.replace(".", "").replace(",", ".")
        
        try:
            return float(clean)
        except ValueError:
            return 0.0
    return 0.0


def _lead_recency_weight(lead):
    """
    Peso por recencia del lead (últimos 30d = 1.0, 30-90d = 0.5, >90d = 0.25).
    """
    days = _get_lead_days_old(lead)
    if days <= 30: return 1.0
    elif days <= 90: return 0.5
    else: return 0.25



def normalize_commune_v2(c):
    if not c: return ""
    c = str(c).strip().lower()
    c = c.replace("-", " ")
    c = " ".join(c.split())
    mapping = {"stgo": "santiago", "santiago centro": "santiago"}
    return mapping.get(c, c)

COMUNA_TO_ZONE = {
    "san miguel": "RM-SUR", "la florida": "RM-SUR", "macul": "RM-SUR", "puente alto": "RM-SUR", "san bernardo": "RM-SUR",
    "peñalolen": "RM-ORIENTE", "penalolen": "RM-ORIENTE", "nunoa": "RM-ORIENTE", "ñuñoa": "RM-ORIENTE",
    "providencia": "RM-ORIENTE", "las condes": "RM-ORIENTE", "vitacura": "RM-ORIENTE", "lo barnechea": "RM-ORIENTE", "la reina": "RM-ORIENTE",
    "santiago": "RM-CENTRO", "estacion central": "RM-CENTRO",
    "independencia": "RM-NORTE", "recoleta": "RM-NORTE", "huechuraba": "RM-NORTE", "conchali": "RM-NORTE", "quilicura": "RM-NORTE",
    "pudahuel": "RM-PONIENTE", "maipu": "RM-PONIENTE", "cerrillos": "RM-PONIENTE"
}

def classify_lead_quality(lead_price, prop_price, days):
    score = 0
    diff = 1.0 # Max diff if missing price
    if prop_price > 0 and lead_price > 0:
        diff = abs(lead_price - prop_price) / prop_price
        if diff < 0.2: score += 2
        elif diff < 0.35: score += 1
    if days < 30: score += 2
    elif days < 90: score += 1
    
    if score >= 3: return "high", diff
    elif score == 2: return "medium", diff
    else: return "low", diff

def get_matching_leads_analysis(prop_data):
    """
    Motor de Matching Profesional - Demanda Real, Activa y Creíble.
    """
    result = {
        "exact": 0, "zone": 0, "broad": 0,
        "active_recent": 0, "high_match": 0, "medium_match": 0,
        "top_leads": [],
        "zone_name": "", "cluster_id": "", "pitch_text": "",
        "debug": {"total": 0, "after_operation": 0, "after_activity": 0, "after_price": 0}
    }
    
    try:
        details = prop_data.get("details", {})
        comuna_raw = prop_data.get("comuna") or details.get("comuna") or ""
        tipo_raw = prop_data.get("tipo") or prop_data.get("tipo_propiedad") or details.get("tipo_propiedad") or ""
        op_raw = prop_data.get("operacion") or details.get("operacion") or details.get("tipo_operacion") or ""

        # --- FALLBACK: Extracción robusta desde texto libre si faltan campos ---
        if not comuna_raw or not tipo_raw or not op_raw:
            fallback = _robust_extract_metadata(prop_data, details)
            if not comuna_raw:
                comuna_raw = fallback.get("comuna", "")
            if not tipo_raw:
                tipo_raw = fallback.get("tipo", "")
            if not op_raw:
                op_raw = fallback.get("operacion", "")

        tipo_code = _normalize_tipo(tipo_raw)
        prop_price = _extract_numeric(details.get("precio_uf") or prop_data.get("precio_uf") or 0)
        
        # Heurística: Si no hay operación pero el precio es bajísimo (< 1000 UF), es Arriendo
        if not op_raw and prop_price > 0 and prop_price < 1000:
            op_code = "A"
        else:
            op_code = _normalize_operacion(op_raw)
            
        comuna_norm = normalize_commune_v2(comuna_raw)
        zone = COMUNA_TO_ZONE.get(comuna_norm) or get_zone_for_comuna(comuna_raw) or "Sin zona"
        
        # Filtro Inteligente de Precio Máximo
        if prop_price < 3000: max_diff = 0.3    # ~ < 110M
        elif prop_price < 4000: max_diff = 0.35 # ~ < 150M
        else: max_diff = 0.4
            
        result["cluster_id"] = f"{comuna_norm.upper()}-{tipo_code}-{op_code}"
        result["zone_name"] = zone
    except Exception as e:
        logger.error(f"Error metadata match: {e}")
        return result

    try:
        db = get_db()
        
        # 1. Preparar filtros DB (Grok Opt)
        now = get_chile_now()
        date_limit = now - timedelta(days=90)
        
        # Filtro de precio base para DB (luego se refina en Python)
        min_lead_price = prop_price * (1 - max_diff)
        max_lead_price = prop_price * (1 + max_diff)
        
        query = {
            "operacion": op_code,
            "estado": {"$in": ["Por contactar", "Contacto exitoso", "Sin respuesta", "Reunión agendada", "Captado", "NUEVO", "DETECTADO"]},
            "comuna_norm": comuna_norm,
            "tipo": tipo_code,
            "ultima_actualizacion_bi": {"$gte": date_limit} # Native datetime object for indexed performance
        }
        
        # Solo agregar filtro de precio si prop_price es válido (Inclusivo para leads sin precio)
        if prop_price > 0:
            query["$or"] = [
                {"prospecto.presupuesto_uf": {"$exists": False}},
                {"prospecto.presupuesto_uf": 0},
                {"prospecto.presupuesto_uf": {"$gte": min_lead_price, "$lte": max_lead_price}},
                {"prospecto.precio": {"$gte": min_lead_price, "$lte": max_lead_price}}
            ]

        # Proyección positiva para máxima velocidad (Senior Opt)
        projection = {
            "prospecto": 1,
            "operacion": 1,
            "estado": 1,
            "comuna_norm": 1,
            "tipo": 1,
            "ultima_actualizacion_bi": 1
        }

        # Query optimizada con limite, sort y proyeccion (Grok/Senior Opt)
        all_active_leads = list(db["leads"].find(
            query, 
            projection
        ).sort("ultima_actualizacion_bi", -1).limit(50))
        result["debug"]["total"] = len(all_active_leads)

        valid_leads = []
        result["exact_leads"] = []
        result["zone_leads"] = []
        result["broad_leads"] = []
        c_op = 0; c_act = 0; c_price = 0

        for lead in all_active_leads:
            prospecto = lead.get("prospecto", {})
            lead_op = prospecto.get("operacion") or lead.get("operacion") or ""
            lead_op_code = _normalize_operacion(lead_op)
            
            # FILTRO 1: Operacion
            if lead_op_code != op_code: continue
            c_op += 1
            
            # FILTRO 2: Actividad
            days_old = int(_get_lead_days_old(lead))
            if days_old > 90: continue
            c_act += 1
            
            # FILTRO 3: Precio
            lead_price = _extract_numeric(prospecto.get("presupuesto_uf") or prospecto.get("precio") or 0)
            if prop_price > 0 and lead_price > 0:
                diff = abs(lead_price - prop_price) / prop_price
                if diff > max_diff: continue
            c_price += 1
            
            # EVALUACION DE CALIDAD
            quality_label, actual_diff = classify_lead_quality(lead_price, prop_price, days_old)
            
            # FILTRO 4: Tipo de Propiedad (Básico Broad)
            lead_tipo = _normalize_tipo(prospecto.get("tipo") or prospecto.get("tipo_propiedad") or lead.get("tipo_interes") or "")
            if lead_tipo != tipo_code: continue
            
            # MATCHING EXCLUYENTE
            lead_comuna = normalize_commune_v2(prospecto.get("comuna") or lead.get("comuna_interes") or "")
            is_exact = (lead_comuna == comuna_norm)
            
            lead_zone = COMUNA_TO_ZONE.get(lead_comuna) or get_zone_for_comuna(lead_comuna)
            is_zone = False
            if not is_exact:
                if (zone and lead_zone and lead_zone == zone):
                    is_zone = True
                elif zone:
                    pref_str = str(prospecto.get("comunas_preferidas") or "").lower()
                    if normalize_commune_v2(zone) in pref_str or lead_comuna in pref_str: 
                        is_zone = True
            
            bucket = "broad"
            if is_exact:
                result["exact"] += 1
                bucket = "exact"
            elif is_zone:
                result["zone"] += 1
                bucket = "zone"
            else:
                result["broad"] += 1
                
            # COUNTEOS EXTRA
            # Threshold sugerido: 30 días para Arriendo (A), 60 días para Venta (V)
            threshold = 30 if op_code == "A" else 60
            if days_old < threshold: result["active_recent"] += 1
            if quality_label == "high": result["high_match"] += 1
            elif quality_label == "medium": result["medium_match"] += 1
            
            # MASK LEAD
            mapped = _mask_lead_for_preview(lead)
            mapped.update({
                "quality_label": quality_label,
                "days_old": int(days_old),
                "bucket": bucket,
                "diff": float(actual_diff)
            })

            valid_leads.append(mapped)
            
            # POPULATE SPECIFIC BUCKETS
            if bucket == "exact" and len(result["exact_leads"]) < 10:
                result["exact_leads"].append(mapped)
            elif bucket == "zone" and len(result["zone_leads"]) < 10:
                result["zone_leads"].append(mapped)
            elif bucket == "broad" and len(result["broad_leads"]) < 10:
                result["broad_leads"].append(mapped)

        result["debug"].update({"after_operation": c_op, "after_activity": c_act, "after_price": c_price})
        
        # GLOBAL TOP LEADS - ORDENADO Y LIMITADO (CTO Opt)
        result["top_leads"] = sorted(valid_leads, key=lambda x: (x["days_old"], x["diff"]))[:20]

        # LÓGICA DE PITCH AUTOMÁTICA
        tipo_display = {"DEPTO": "departamentos", "CASA": "casas", "OFICINA": "oficinas", "LOCAL": "locales", "TERRENO": "terrenos"}.get(tipo_code, "propiedades")
        op_display = "arriendo" if op_code == "A" else "compra"
        comuna_display = comuna_raw or "su sector"
        total_b = result["exact"] + result["zone"] + result["broad"]
        
        if result["exact"] > 0:
            result["pitch_text"] = f"Tenemos {result['exact']} cliente{'s' if result['exact'] > 1 else ''} buscando activamente exactamente una propiedad como la tuya en {comuna_display}."
        elif result["zone"] > 0:
            result["pitch_text"] = f"Tenemos {result['zone']} cliente{'s' if result['zone'] > 1 else ''} activo{'s' if result['zone'] > 1 else ''} buscando en el sector de {result['zone_name']}, varios compatibles con tu propiedad."
        else:
            result["pitch_text"] = f"Tenemos una base activa de {total_b} clientes buscando {tipo_display} asimilables por precio y características."

    except Exception as e:
        logger.error(f"Error in matching logic: {e}")
        
    return result


def _mask_lead_for_preview(lead):
    """Anonymized version for Verification Modal (Privacy Centric). Ensure no ObjectIds."""
    prospecto = lead.get("prospecto", {})
    nombre = str(prospecto.get("nombre") or lead.get("nombre") or "Cliente")
    
    parts = nombre.strip().split()
    if len(parts) >= 2 and len(parts[0]) > 0 and len(parts[1]) > 0:
        initials = f"{parts[0][0].upper()}{parts[1][0].upper()}"
    elif len(nombre) > 0:
        initials = f"{nombre[0].upper()}"
    else:
        initials = "XX"
        
    executive = str(lead.get("ejecutivo_asignado") or lead.get("ejecutivo") or prospecto.get("ejecutivo") or "Sistema")
    
    # Cast codigo to string to avoid ObjectId serialization issues
    codigo_raw = prospecto.get("codigo") or lead.get("datos_propiedad", {}).get("codigo") or lead.get("codigo") or "S/I"
    codigo_str = str(codigo_raw)
    
    return {
        "full_name": f"Cliente {initials}",
        "executive": executive,
        "codigo_consultado": codigo_str
    }

def get_matching_leads_count(prop_data):
    """Wrapper de retrocompatibilidad. Retorna el número más relevante."""
    analysis = get_matching_leads_analysis(prop_data)
    return analysis["exact"] + analysis["zone"] + analysis["broad"]

SLA_CAPTACION_DIAS = 5  # Días de inactividad antes de liberar una captación asignada

def release_stale_captaciones(sla_dias=SLA_CAPTACION_DIAS):
    """Release stale assignments under the same cross-process run lock."""
    db = get_db()
    lock = MongoDistributionLock(
        db,
        run_id=f"sla-release-{uuid.uuid4()}",
        trigger_source="sla_release",
    )
    if not lock.acquire():
        logger.info("[SLA] distribution_already_running; no se liberaron captaciones.")
        return 0
    try:
        return _release_stale_captaciones_locked(db, sla_dias)
    finally:
        lock.release()


def _release_stale_captaciones_locked(db, sla_dias=SLA_CAPTACION_DIAS):
    coll = get_captacion_collection(db)
    now_utc = datetime.now(timezone.utc)
    umbral = now_utc - timedelta(days=sla_dias)

    # Solo candidatos: asignados, sin gestión reciente (estado NUEVO/GESTION).
    # La evidencia real de gestión (notas/actividades/eventos) se valida en
    # Python con has_management_evidence para no liberar contactos trabajados.
    query = {
        "origen": "toctoc",
        "gestion.ejecutivo_id": {"$exists": True, "$ne": None},
        "gestion.estado": {"$in": ["NUEVO", "GESTION"]},
        "$or": [
            {"gestion.fecha_ultima_gestion": {"$exists": False}, "gestion.fecha_asignacion": {"$lt": umbral}},
            {"gestion.fecha_ultima_gestion": {"$lt": umbral}},
        ]
    }

    candidates = list(coll.find(query, {"_id": 1}))
    if not candidates:
        logger.info("[SLA] Sin captaciones inactivas para liberar.")
        return 0

    # Filtrar por evidencia real de gestión (notas, actividades, eventos,
    # fecha_ultima_gestion). Un contacto con gestión previa nunca se libera.
    try:
        from redistribute_captacion import has_management_evidence
        events_coll = db["captacion_management_events"]
    except Exception:
        events_coll = None

    to_release = []
    for c in candidates:
        prop = coll.find_one({"_id": c["_id"]})
        if prop is None:
            continue
        has_ev, _ = has_management_evidence(prop, events_coll)
        if not has_ev:
            to_release.append(c["_id"])
    if not to_release:
        logger.info("[SLA] Sin captaciones inactivas para liberar (todas con gestión).")
        return 0

    result = coll.update_many(
        {"_id": {"$in": to_release}},
        {"$set": {
            "gestion.ejecutivo_id": None,
            "gestion.ejecutivo_asignado": None,
            "gestion.ejecutivo_nombre": None,
            "gestion.ejecutivo_email": None,
            "gestion.assignment_cycle_id": None,
            "gestion.first_valid_action_at": None,
            "gestion.estado": "NUEVO",
            "gestion.liberada_por_sla": True,
            "gestion.fecha_liberacion": now_utc.isoformat()
        }}
    )

    liberadas = result.modified_count
    if liberadas > 0:
        logger.info(f"[SLA] {liberadas} captacion(es) liberadas por inactividad (>={sla_dias} dias).")
    else:
        logger.info(f"[SLA] Sin captaciones inactivas para liberar.")
    return liberadas


BROKER_GUARD_TERMS = (
    "re max", "re/max", "remax", "fuenzalida", "procasa", "houm", "assetplan",
    "portal inmobiliario", "chilepropiedades", "goplaceit", "easyprop",
    "engel volkers", "coldwell banker", "urbalia", "enlace inmobiliario",
    "capitalizarme", "toctoc",
    "inmobiliaria", "corredor", "corredora", "corretaje", "asesor inmobiliario",
    "asesora inmobiliaria", "agente inmobiliario", "broker inmobiliario",
    "gestion inmobiliaria", "servicios inmobiliarios", "consultora inmobiliaria",
    "bienes raices", "bienes raices", "real estate", "broker", "propiedades",
    "constructora", "limitada", "sociedad",
)

BROKER_GUARD_FIELDS = (
    "company_name", "broker_brand", "publicador_visible",
    "contact_logo_alt", "contact_badges_text",
)

DISTRIBUTION_STATES = ("DUEÑO_SEGURO", "DUEÑO_PROBABLE", "INCIERTO")
# Compatibility alias retained for callers/tests; the canonical source is
# captacion_kpis.CAPTACION_TERMINAL_STATES.
DISTRIBUTION_TERMINAL_STATES = set(CAPTACION_TERMINAL_STATES)
DISTRIBUTION_CANDIDATE_PROJECTION = {
    "_id": 1, "origen": 1, "source_portal": 1, "portal": 1,
    "listing_id": 1, "url": 1, "source_url": 1,
    "title": 1, "titulo": 1, "description": 1, "descripcion": 1,
    "comuna": 1, "comuna_slug": 1,
    "created_at": 1, "first_seen": 1, "first_seen_at": 1,
    "fecha_captura": 1, "processed_at": 1, "scraped_at": 1,
    "scrape_stage": 1, "html_validation_status": 1, "block_reason": 1,
    "pipeline_state": 1, "pipeline_complete": 1, "extractor_health": 1,
    "seller_id_type_raw": 1, "seller_id_type": 1,
    "seller_profile_id": 1, "profile_id": 1,
    "seller_client_id": 1, "client_id": 1,
    "seller_profile_url": 1, "profile_url": 1, "seller_profile_logo": 1,
    "seller_type": 1, "seller_type_evidence": 1, "seller_type_source": 1,
    "publicador_visible": 1, "publisher": 1, "publisher_name": 1,
    "seller_name": 1, "contact_name": 1, "listing_advertiser": 1,
    "seller_jsonld_name": 1, "company_name": 1, "broker_brand": 1,
    "contact_logo_alt": 1, "contact_badges_text": 1,
    "phone_normalized": 1, "telefono_normalizado": 1,
    "phone": 1, "telefono": 1, "phone_original_value": 1,
    "contact_phone": 1, "whatsapp_phone": 1,
    "details.phone_normalized": 1, "details.telefono_normalizado": 1,
    "details.contact_phone": 1, "details.telefono": 1,
    "details.whatsapp_phone": 1, "public_visible_contact.phones": 1,
    "email": 1, "email_contact": 1, "contact_email": 1,
    "domain": 1, "seller_domain": 1, "website": 1, "seller_website": 1,
    "structural_signals": 1, "manual_review_required": 1,
    "yapo_batch_classification.state": 1,
    "classification.state": 1, "classification.final": 1,
    "classification.final_state": 1, "classification.canonical_final": 1,
    "classification.assignment_ready": 1, "classification.exclude_from_assignment": 1,
    "classification.hard_broker_veto": 1, "classification.hard_veto": 1,
    "classification.hard_broker_signal": 1,
    "classification.classification_conflict": 1, "classification.conflict_state": 1,
    "classification.manual_review_required": 1,
    "classification.manual_review_approved": 1,
    "classification.owner_probability": 1,
    "classification.owner_probability_source": 1,
    "classification.owner_probability_completeness": 1,
    "classification.source": 1, "classification.decision_source": 1,
    "classification.deepseek_status": 1, "classification.deepseek_raw": 1,
    "classification.trace.manual_review_approved": 1,
    "classification.trace.deepseek_raw": 1,
    "classification.version": 1, "classification.reason": 1,
    "classification.evidence": 1,
    "classification.publisher_profile_context": 1,
    "classification.pipeline_state": 1, "classification.pipeline_complete": 1,
    "gestion.ejecutivo_id": 1, "gestion.estado": 1,
    "gestion.semantic_review_hold": 1, "gestion.exclude_from_assignment": 1,
    "gestion.fecha_ultima_gestion": 1, "gestion.notas": 1,
    "gestion.actividades": 1,
    **{k:v for k,v in TEXT_PROJECTION.items() if k not in {'title','titulo','description','descripcion'}},
    **ACTIVITY_PROJECTION,
}
_DISTRIBUTION_RUN_LOCK = threading.Lock()


def _has_broker_identity(doc: dict) -> bool:
    """Compatibility wrapper around the shared broker identity guard."""
    return has_broker_identity(doc)


def _distribution_unassigned_clause() -> dict:
    """Require the canonical assignment id to be empty for idempotency.

    Legacy documents may retain an old display name while their canonical
    executive id is null; that name must not make them disappear from the
    normal pool. The atomic id guard is the source of truth for concurrency.
    """
    return distribution_unassigned_clause()


def _distribution_candidate_query(candidate_listing_ids=None, candidate_portal=None) -> dict:
    """Build a bounded candidate query without broadening a portal-scoped run."""
    portal_scope = str(candidate_portal or "").strip().lower()
    if portal_scope and portal_scope not in GLOBAL_PORTAL_ALIASES:
        raise ValueError(f"Unsupported candidate_portal scope: {portal_scope}")
    query = {
        "gestion.semantic_review_hold": {"$ne": True},
        "classification.state": {"$in": list(DISTRIBUTION_STATES)},
    }
    if portal_scope:
        # TOCTOC's exact scope uses the leading fields of the existing unique
        # (origen, listing_id) index; do not retain the global cross-portal $or.
        query["origen"] = portal_scope
        query.update(_distribution_unassigned_clause())
    else:
        # Both clauses use $or internally. Keep them under separate $and
        # elements so the portal scope is not silently overwritten by the
        # unassigned-state clause (or vice versa).
        query["$and"] = [
            {"$or": [
                {"origen": {"$in": list(GLOBAL_PORTAL_ALIASES)}},
                {"source_portal": {"$in": list(GLOBAL_PORTAL_ALIASES)}},
            ]},
            _distribution_unassigned_clause(),
        ]
    scoped_listing_ids = sorted(set(
        str(value).strip()
        for value in (candidate_listing_ids or [])
        if value not in (None, "") and str(value).strip()
    ))
    if scoped_listing_ids:
        query["listing_id"] = {"$in": scoped_listing_ids}
    return query


def _distribution_sort_key(document: dict) -> tuple:
    age_rank, negative_captured_epoch = distribution_age_sort_key(document)
    return (
        assignment_classification_priority(document),
        age_rank,
        negative_captured_epoch,
        str(document.get("_id") or document.get("listing_id") or document.get("url") or ""),
    )


def _distribution_open_workloads(db, agent_ids: list[str]) -> dict[str, int]:
    return open_workloads(db, agent_ids)


def _build_bounded_distribution_plan(
    properties: list[dict],
    agents: list[dict],
    open_workload: dict[str, int],
    *,
    batch_size: int,
    max_per_agent: int,
    max_open: int,
    active_workable_backlog: dict[str, int] | None = None,
) -> tuple[list[tuple[dict, str]], dict[str, int]]:
    """Select a bounded, priority-ordered plan without mutating Mongo."""
    agents_by_id = {agent["id"]: agent for agent in agents}
    commune_to_agents: dict[str, list[str]] = {}
    for agent in agents:
        for commune in agent.get("comunas_interes_norm") or []:
            commune_to_agents.setdefault(commune, []).append(agent["id"])
    run_load = {agent_id: 0 for agent_id in agents_by_id}
    priority_workload = (
        active_workable_backlog
        if active_workable_backlog is not None
        else open_workload
    )
    stats = {"no_coverage": 0, "capacity": 0, "selected": 0}
    plan: list[tuple[dict, str]] = []

    for prop in sorted(properties, key=_distribution_sort_key):
        if len(plan) >= max(0, int(batch_size)):
            break
        slug = prop.get("comuna_slug") or normalize_commune_canonical(prop.get("comuna") or "")
        candidate_ids = commune_to_agents.get(slug, [])
        if not candidate_ids:
            stats["no_coverage"] += 1
            continue
        available_ids = [
            agent_id for agent_id in candidate_ids
            if open_workload.get(agent_id, 0) + run_load.get(agent_id, 0) < max_open
            and run_load.get(agent_id, 0) < max_per_agent
        ]
        if not available_ids:
            stats["capacity"] += 1
            continue
        best_id = min(
            available_ids,
            key=lambda agent_id: (
                priority_workload.get(agent_id, 0) + run_load.get(agent_id, 0),
                agents_by_id[agent_id]["name"].casefold(),
            ),
        )
        plan.append((prop, best_id))
        run_load[best_id] += 1
        stats["selected"] += 1
    return plan, stats


def _record_distribution_metrics(db, metrics: dict) -> None:
    try:
        db[Config.CAPTACION_DISTRIBUTION_METRICS_COLLECTION].insert_one(metrics)
    except Exception:
        logger.exception("[DISTRIBUCION] No se pudo registrar métrica de corrida")


def _atomic_assign_distribution_candidate(
    db,
    coll,
    events_coll,
    document,
    agent,
    now,
    *,
    mode="new",
    expected_current_filter=None,
    allow_management_evidence=False,
    run_load=0,
    max_per_agent=None,
    reason="weighted_commune_background",
    assignment_version="v2_bounded_weighted_commune",
    set_estado="NUEVO",
    candidate_scope=None,
):
    """Compatibility wrapper for the one shared final assignment gate."""
    status = assign_captacion_candidate_atomically(
        db,
        coll,
        events_coll,
        document,
        agent,
        now=now,
        mode=mode,
        expected_current_filter=expected_current_filter,
        allow_management_evidence=allow_management_evidence,
        run_load=run_load,
        max_per_agent=max_per_agent,
        reason=reason,
        assignment_version=assignment_version,
        set_estado=set_estado,
        source_portals=GLOBAL_PORTAL_ALIASES,
        candidate_scope=candidate_scope,
    )
    return "already_assigned" if status == "race_condition" and mode == "new" else status


def distribute_sourced_leads(
    trigger_source="post_scrape_or_manual_distribution",
    *,
    batch_size=None,
    distribution_lock=None,
    dry_run=False,
    target_executive_id=None,
    candidate_listing_ids=None,
    candidate_portal=None,
    candidate_batch_ids=None,
    candidate_classifications=None,
    candidate_communes=None,
    candidate_guards=None,
    max_per_agent=None,
):
    """Distribute one bounded batch, optionally scoped to a run and recipient.

    The optional filters narrow the candidate/user reads only; every candidate
    still passes the same quality, identity, territory, age, capacity, lock,
    and atomic assignment gates as the global distribution.
    """
    started_at = datetime.now(timezone.utc)
    run_id = str(uuid.uuid4())
    if batch_size is not None and (isinstance(batch_size, bool) or int(batch_size) < 1):
        raise ValueError("batch_size debe ser un entero positivo")
    requested_batch = int(batch_size if batch_size is not None else Config.CAPTACION_DISTRIBUTION_BATCH_SIZE)
    scoped_portal = str(candidate_portal or "").strip().lower() or None
    scoped_ids = None
    scoped_batches = None
    scoped_states = set(DISTRIBUTION_STATES)
    scoped_communes = None
    if scoped_portal is not None:
        if scoped_portal not in GLOBAL_PORTAL_ALIASES:
            raise ValueError("candidate_portal no está habilitado en el distribuidor central")
        if candidate_listing_ids is None or isinstance(candidate_listing_ids, (str, bytes)):
            raise ValueError("Un alcance por portal exige una lista explícita de IDs")
        scoped_ids = {str(value).strip() for value in candidate_listing_ids if value is not None and str(value).strip()}
        if len(scoped_ids) > 10000:
            raise ValueError("El alcance excede el máximo de seguridad")
        if candidate_batch_ids is not None:
            if isinstance(candidate_batch_ids, (str, bytes)):
                raise ValueError("candidate_batch_ids debe ser una lista")
            scoped_batches = {str(value).strip() for value in candidate_batch_ids if value is not None and str(value).strip()}
            if len(scoped_batches) > 500:
                raise ValueError("Demasiados lotes seleccionados")
            if not scoped_batches:
                raise ValueError("Una selección explícita de lotes no puede estar vacía")
        if scoped_portal == "yapo" and not scoped_batches:
            raise ValueError("La distribución YAPO exige un alcance explícito de lotes")
        if candidate_classifications is not None:
            if isinstance(candidate_classifications, (str, bytes)):
                raise ValueError("candidate_classifications debe ser una lista")
            scoped_states = {str(value).strip() for value in candidate_classifications}
            if not scoped_states or not scoped_states <= set(DISTRIBUTION_STATES):
                raise ValueError("Clasificaciones fuera de la política central")
        if candidate_communes is not None:
            if isinstance(candidate_communes, (str, bytes)):
                raise ValueError("candidate_communes debe ser una lista")
            scoped_communes = {
                normalize_commune_canonical(str(value))
                for value in candidate_communes if value is not None and str(value).strip()
            }
            if not scoped_communes or len(scoped_communes) > 200:
                raise ValueError("candidate_communes está vacío o excede el límite")
        if candidate_guards is not None and (not isinstance(candidate_guards, dict) or len(candidate_guards) > 10000):
            raise ValueError("candidate_guards inválido")
        if scoped_portal == "yapo" and not dry_run and candidate_guards is None:
            raise ValueError("La confirmación YAPO requiere snapshots de elegibilidad para la compuerta atómica")
        if scoped_portal == "yapo" and not dry_run and set(candidate_guards) != scoped_ids:
            raise ValueError("Los snapshots deben cubrir exactamente todos los IDs confirmados")
    effective_max_per_agent = int(max_per_agent or Config.CAPTACION_DISTRIBUTION_MAX_PER_EXECUTIVE)
    if scoped_portal is not None:
        if isinstance(max_per_agent, bool) or effective_max_per_agent < 1:
            raise ValueError("max_per_agent debe ser positivo")
        if effective_max_per_agent > int(Config.CAPTACION_DISTRIBUTION_MAX_PER_EXECUTIVE):
            raise ValueError("max_per_agent excede el límite vigente de Config")
        configured_max_total = int(getattr(
            Config, "CAPTACION_DISTRIBUTION_DYNAMIC_MAX_TOTAL",
            Config.CAPTACION_DISTRIBUTION_BATCH_SIZE,
        ))
        if requested_batch > configured_max_total:
            raise ValueError("batch_size excede el límite dinámico configurado")
    metrics = {
        "_id": run_id,
        "run_id": run_id,
        "started_at": started_at,
        "source": str(trigger_source),
        "dry_run": bool(dry_run),
        "portal_scope": [scoped_portal] if scoped_portal else sorted(GLOBAL_PORTAL_ALIASES),
        "batch_requested": requested_batch,
        "batch_selected": 0,
        "evaluated": 0,
        "eligible_found": 0,
        "assigned": 0,
        "assigned_by_classification": {state: 0 for state in DISTRIBUTION_STATES},
        "assigned_by_portal": {portal: 0 for portal in ("chilepropiedades", "yapo", "toctoc")},
        "assigned_by_executive": {},
        "active_agents": 0,
        "open_workload_before": {},
        "active_workable_backlog_before": {},
        "priority_workload_policy": "ACTIVE_WORKABLE_BACKLOG",
        "max_open_per_executive": int(Config.CAPTACION_MAX_OPEN_ASSIGNMENTS_PER_EXECUTIVE),
        "max_per_executive_per_run": effective_max_per_agent,
        "terminal_states": list(CAPTACION_TERMINAL_STATES),
        "open_status_policy": "missing_or_unknown_counted_as_open",
        "lock_acquired": False,
        "skipped_by_phone": 0,
        "skipped_by_quality": 0,
        "skipped_by_capacity": 0,
        "skipped_terminal": 0,
        "skipped_race_condition": 0,
        "skipped_already_assigned": 0,
        "skipped_managed": 0,
        "skipped_no_coverage": 0,
        "skipped_stale_for_auto_distribution": 0,
        "skipped_capture_date_unavailable": 0,
        "errors": 0,
        "target_executive_id": str(target_executive_id or ""),
        "candidate_listing_ids": len(set(str(value) for value in (candidate_listing_ids or []) if value)),
        "failure_stage": "",
        "phase_ms": {},
    }
    if scoped_portal is not None and not scoped_ids:
        if dry_run:
            return {
                "run_id": run_id,
                "dry_run": True,
                "portal_scope": [scoped_portal],
                "evaluated": 0,
                "eligible_found": 0,
                "batch_selected": 0,
                "selected_preview": [],
                "simulated_assigned": 0,
                "assigned": 0,
                "candidate_scope_empty": True,
            }
        return 0
    try:
        db = get_db()
    except Exception:
        metrics["failure_stage"] = "get_db"
        logger.exception("[DISTRIBUCION] Mongo unavailable before distribution run=%s", run_id)
        raise
    local_lock_acquired = False
    distributed_lock = distribution_lock
    owns_distributed_lock = False
    if not dry_run and not _DISTRIBUTION_RUN_LOCK.acquire(blocking=False):
        metrics["distribution_already_running"] = 1
        metrics["finished_at"] = datetime.now(timezone.utc)
        _record_distribution_metrics(db, metrics)
        return 0
    if not dry_run:
        local_lock_acquired = True
        owns_distributed_lock = distribution_lock is None
        distributed_lock = distribution_lock or MongoDistributionLock(
            db, run_id=run_id, trigger_source=str(trigger_source)
        )
        if not distributed_lock.acquired and not distributed_lock.acquire():
            metrics["distribution_already_running"] = 1
            metrics["finished_at"] = datetime.now(timezone.utc)
            _record_distribution_metrics(db, metrics)
            _DISTRIBUTION_RUN_LOCK.release()
            return 0
        metrics["lock_acquired"] = True
    distribution_stage = "get_collections"
    try:
        coll = get_captacion_collection(db)
        events_coll = db["captacion_management_events"]
        agents_query = {
            "is_active": True,
            "comunas_interes_norm": {"$exists": True, "$ne": []},
        }
        if target_executive_id:
            target_values = [target_executive_id]
            target_text = str(target_executive_id)
            if ObjectId.is_valid(target_text):
                target_values.append(ObjectId(target_text))
            agents_query["_id"] = {"$in": target_values}
        distribution_stage = "active_executives_query"
        phase_start = _perf_time.perf_counter()
        agents_raw = list(db["usuarios"].find(agents_query))
        metrics["phase_ms"][distribution_stage] = round((_perf_time.perf_counter() - phase_start) * 1000, 1)
        agents_raw = [raw for raw in agents_raw if is_captacion_distribution_executive(raw)]
        agents = []
        for raw in agents_raw:
            agents.append({
                "id": str(raw["_id"]),
                "name": raw.get("nombre") or str(raw["_id"]),
                "comunas_interes_norm": list(raw.get("comunas_interes_norm") or []),
            })
        if not agents:
            logger.info("[DISTRIBUCION] 0 agentes elegibles.")
            return 0

        if target_executive_id is not None:
            target_executive_id = str(target_executive_id).strip()
            agents = [agent for agent in agents if agent["id"] == target_executive_id]
            if not agents:
                raise ValueError("El ejecutivo no está activo o ya no es elegible")

        agent_by_id = {agent["id"]: agent for agent in agents}
        distribution_stage = "open_workloads_query"
        phase_start = _perf_time.perf_counter()
        open_workload = _distribution_open_workloads(db, list(agent_by_id))
        metrics["phase_ms"][distribution_stage] = round((_perf_time.perf_counter() - phase_start) * 1000, 1)
        distribution_stage = "active_workable_backlog_query"
        phase_start = _perf_time.perf_counter()
        active_workable_backlog = active_workable_backlogs(
            db,
            list(agent_by_id),
            events_coll=events_coll,
        )
        metrics["phase_ms"][distribution_stage] = round((_perf_time.perf_counter() - phase_start) * 1000, 1)
        metrics["active_agents"] = len(agents)
        metrics["open_workload_before"] = dict(open_workload)
        metrics["active_workable_backlog_before"] = dict(active_workable_backlog)
        max_open = int(Config.CAPTACION_MAX_OPEN_ASSIGNMENTS_PER_EXECUTIVE)
        max_per_agent = effective_max_per_agent
        batch_size = max(1, requested_batch)

        eligible_query = _distribution_candidate_query(
            candidate_listing_ids=candidate_listing_ids,
            candidate_portal=candidate_portal,
        )
        distribution_stage = "candidate_properties_query"
        phase_start = _perf_time.perf_counter()
        raw_props = list(coll.find(eligible_query, DISTRIBUTION_CANDIDATE_PROJECTION).batch_size(100))
        metrics["phase_ms"][distribution_stage] = round((_perf_time.perf_counter() - phase_start) * 1000, 1)
        metrics["evaluated"] = len(raw_props)
        distribution_stage = "batch_identity_lookups"
        phase_start = _perf_time.perf_counter()
        phone_matches = get_contact_identity_evidence_batch(db, raw_props)
        registry_matches = resolve_broker_identity_batch(db, raw_props)
        metrics["phase_ms"][distribution_stage] = round((_perf_time.perf_counter() - phase_start) * 1000, 1)
        distribution_stage = "candidate_management_events_query"
        phase_start = _perf_time.perf_counter()
        event_clauses = []
        property_ids = [str(prop.get("_id")) for prop in raw_props if prop.get("_id") is not None]
        listing_ids = [str(prop.get("listing_id")) for prop in raw_props if prop.get("listing_id") not in (None, "")]
        listing_urls = [str(prop.get("url")) for prop in raw_props if prop.get("url")]
        if property_ids:
            event_clauses.append({"property_id": {"$in": property_ids}})
        if listing_ids:
            event_clauses.append({"listing_id": {"$in": listing_ids}})
        if listing_urls:
            event_clauses.append({"url": {"$in": listing_urls}})
        managed_event_keys = set()
        if event_clauses:
            for event in events_coll.find({"$or": event_clauses}, {"property_id": 1, "listing_id": 1, "url": 1}):
                for field in ("property_id", "listing_id", "url"):
                    value = event.get(field)
                    if value not in (None, ""):
                        managed_event_keys.add((field, str(value)))
        metrics["phase_ms"][distribution_stage] = round((_perf_time.perf_counter() - phase_start) * 1000, 1)
        distribution_stage = "candidate_gate_merge"
        props = []
        from captacion_distribution import has_management_evidence
        for prop, identity, broker_match in zip(raw_props, phone_matches, registry_matches):
            if is_terminal_state((prop.get("gestion") or {}).get("estado")):
                metrics["skipped_terminal"] += 1
                continue
            decision = can_assign_property(
                prop,
                {
                    "contact_identity": identity,
                    "broker_identity_match": broker_match,
                },
            )
            if not decision["assignment_ready"]:
                if "contact_identity_broker_confirmed" in decision["assignment_block_reasons"]:
                    metrics["skipped_by_phone"] += 1
                else:
                    metrics["skipped_by_quality"] += 1
                continue
            gestion = prop.get("gestion") or {}
            legacy_managed = bool(
                gestion.get("estado") not in {None, "", "NUEVO", "DETECTADO"}
                or gestion.get("fecha_ultima_gestion") is not None
                or gestion.get("notas")
                or gestion.get("actividades")
            )
            has_event = any((field, str(value)) in managed_event_keys for field, value in (
                ("property_id", prop.get("_id")),
                ("listing_id", prop.get("listing_id")),
                ("url", prop.get("url")),
            ) if value not in (None, ""))
            has_ev = legacy_managed or has_event
            if has_ev:
                metrics["skipped_managed"] += 1
                continue
            if _has_broker_identity(prop):
                metrics["skipped_by_quality"] += 1
                continue
            age = distribution_age_decision(prop, now=started_at)
            if not age["eligible"]:
                if age["reason"] == STALE_FOR_AUTO_DISTRIBUTION:
                    metrics["skipped_stale_for_auto_distribution"] += 1
                else:
                    metrics["skipped_capture_date_unavailable"] += 1
                continue
            props.append(prop)
        metrics["eligible_found"] = len(props)
        distribution_stage = "bounded_plan"
        phase_start = _perf_time.perf_counter()
        plan, plan_stats = _build_bounded_distribution_plan(
            props,
            agents,
            open_workload,
            batch_size=batch_size,
            max_per_agent=max_per_agent,
            max_open=max_open,
            active_workable_backlog=active_workable_backlog,
        )
        metrics["batch_selected"] = len(plan)
        metrics["skipped_no_coverage"] = plan_stats["no_coverage"]
        metrics["skipped_by_capacity"] = plan_stats["capacity"]
        metrics["phase_ms"][distribution_stage] = round((_perf_time.perf_counter() - phase_start) * 1000, 1)
        now = datetime.now(timezone.utc)
        run_load = {}

        if dry_run:
            preview = []
            for prop, best_id in plan:
                before = int(open_workload.get(best_id, 0) + run_load.get(best_id, 0))
                preview.append({
                    "property_id": str(prop.get("_id") or prop.get("listing_id") or ""),
                    "listing_id": str(prop.get("listing_id") or ""),
                    "portal": portal_key(prop),
                    "classification": (prop.get("classification") or {}).get("state"),
                    "executive": agent_by_id[best_id]["name"],
                    "executive_id": best_id,
                    "open_workload_before": before,
                    "open_workload_after": before + 1,
                    "active_workable_backlog_before": int(
                        active_workable_backlog.get(best_id, 0) + run_load.get(best_id, 0)
                    ),
                    "active_workable_backlog_after": int(
                        active_workable_backlog.get(best_id, 0) + run_load.get(best_id, 0) + 1
                    ),
                    "priority": assignment_classification_priority(prop),
                    "age_bucket": distribution_age_decision(prop, now=started_at)["bucket"],
                    "age_days": distribution_age_decision(prop, now=started_at)["age_days"],
                    "captured_at": str(distribution_capture_datetime(prop) or ""),
                })
                run_load[best_id] = run_load.get(best_id, 0) + 1
            metrics["selected_preview"] = preview
            metrics["simulated_assigned"] = len(plan)
            metrics["remaining_in_snapshot"] = max(0, metrics["eligible_found"] - len(plan))
            return metrics

        for prop, best_id in plan:
            try:
                distribution_stage = f"atomic_assignment:{prop.get('listing_id') or prop.get('_id')}"
                atomic_scope = None
                if scoped_portal == "yapo":
                    from captacion_distribution_dynamic.catalogo_lotes import MARKERS

                    atomic_scope = {
                        "portal": scoped_portal,
                        "listing_ids": scoped_ids,
                        "batch_ids": scoped_batches or set(),
                        "classification_states": scoped_states,
                        "communes": scoped_communes or set(),
                        "batch_marker_fields": [marker for marker, _ in MARKERS],
                        "availability_max_age_hours": int(getattr(
                            Config, "CAPTACION_DISTRIBUTION_AVAILABILITY_MAX_AGE_HOURS", 24
                        )),
                        "expected_by_listing_id": candidate_guards or {},
                        "require_batch_scope": True,
                    }
                status = _atomic_assign_distribution_candidate(
                    db,
                    coll,
                    events_coll,
                    prop,
                    agent_by_id[best_id],
                    now,
                    run_load=run_load.get(best_id, 0),
                    max_per_agent=max_per_agent,
                    candidate_scope=atomic_scope,
                )
            except Exception:
                metrics["errors"] += 1
                logger.exception("[DISTRIBUCION] Error asignando property_id=%s", prop.get("_id"))
                continue
            if status == "assigned":
                state = str((prop.get("classification") or {}).get("state") or "INCIERTO")
                metrics["assigned"] += 1
                metrics["assigned_by_classification"][state] = metrics["assigned_by_classification"].get(state, 0) + 1
                assigned_portal = portal_key(prop)
                if assigned_portal not in metrics["assigned_by_portal"]:
                    assigned_portal = "unknown"
                    metrics["assigned_by_portal"].setdefault(assigned_portal, 0)
                metrics["assigned_by_portal"][assigned_portal] += 1
                agent_name = agent_by_id[best_id]["name"]
                metrics["assigned_by_executive"][agent_name] = metrics["assigned_by_executive"].get(agent_name, 0) + 1
                run_load[best_id] = run_load.get(best_id, 0) + 1
            elif status == "phone":
                metrics["skipped_by_phone"] += 1
            elif status in {"quality", "stale"}:
                metrics["skipped_by_quality"] += 1
            elif status == "stale_for_auto_distribution":
                metrics["skipped_stale_for_auto_distribution"] += 1
            elif status == "capture_date_unavailable":
                metrics["skipped_capture_date_unavailable"] += 1
            elif status == "managed":
                metrics["skipped_managed"] += 1
            elif status == "no_coverage":
                metrics["skipped_no_coverage"] += 1
            elif status in {"already_assigned", "race_condition", "stale"}:
                metrics["skipped_already_assigned"] += 1
                metrics["skipped_race_condition"] += 1
            elif status == "terminal":
                metrics["skipped_terminal"] += 1

        metrics["remaining_in_snapshot"] = max(0, metrics["eligible_found"] - metrics["assigned"])
        logger.info(
            "[DISTRIBUCION] run=%s evaluadas=%s elegibles=%s batch=%s asignadas=%s phone=%s calidad=%s capacidad=%s",
            run_id, metrics["evaluated"], metrics["eligible_found"], metrics["batch_selected"],
            metrics["assigned"], metrics["skipped_by_phone"], metrics["skipped_by_quality"],
            metrics["skipped_by_capacity"],
        )
        return metrics["assigned"]
    except Exception:
        metrics["failure_stage"] = distribution_stage
        logger.exception(
            "[DISTRIBUCION] run=%s failed_stage=%s target_executive=%s scoped_candidates=%s",
            run_id, distribution_stage, target_executive_id or "GLOBAL",
            metrics.get("candidate_listing_ids", 0),
        )
        raise
    finally:
        metrics["finished_at"] = datetime.now(timezone.utc)
        metrics["duration_ms"] = round((metrics["finished_at"] - started_at).total_seconds() * 1000, 1)
        if not dry_run:
            _record_distribution_metrics(db, metrics)
        if owns_distributed_lock and distributed_lock is not None:
            distributed_lock.release()
        if local_lock_acquired:
            _DISTRIBUTION_RUN_LOCK.release()


def redistribute_inactive_agent_captaciones(
    dry_run=True,
    *,
    batch_size=None,
    allow_large_batch=False,
    distribution_lock=None,
):
    """Reasigna un batch seguro de captaciones de agentes inactivos."""
    from captacion_distribution import resolve_manual_batch_size

    batch_size = resolve_manual_batch_size(batch_size, allow_large=allow_large_batch)
    db = get_db()
    coll = get_captacion_collection(db)
    active_agents = [raw for raw in db["usuarios"].find({
        "is_active": True,
        "comunas_interes_norm": {"$exists": True, "$ne": []},
    }) if is_captacion_distribution_executive(raw)]
    inactive_names = [a.get("nombre") for a in db["usuarios"].find(
        {"is_active": False, "rol": "agente"}, {"nombre": 1}
    ) if a.get("nombre")]
    if not active_agents or not inactive_names:
        return {"matched": 0, "planned": 0, "modified": 0, "uncovered": 0, "by_executive": {}}

    agents_by_id = {str(a["_id"]): a for a in active_agents}
    commune_agents = {}
    for aid, agent in agents_by_id.items():
        for commune in agent.get("comunas_interes_norm") or []:
            commune_agents.setdefault(commune, []).append(aid)

    eligible_states = list(VISIBLE_CLASSIFICATION_STATES)
    properties = list(coll.find({
        "$or": [
            {"origen": {"$in": list(GLOBAL_PORTAL_ALIASES)}},
            {"source_portal": {"$in": list(GLOBAL_PORTAL_ALIASES)}},
        ],
        "classification.state": {"$in": eligible_states},
        "gestion.semantic_review_hold": {"$ne": True},
        "gestion.estado": "NUEVO",
        "gestion.ejecutivo_asignado": {"$in": inactive_names},
    }).sort("_id", 1))
    properties = [
        prop for prop in properties
        if can_assign_property(
            prop,
            {
                "contact_identity": (
                    get_contact_identity_evidence(db, prop)
                    if phone_learning_global_lookup_enabled() else None
                ),
                "broker_identity_match": resolve_broker_identity(db, prop),
            },
        )["assignment_ready"]
    ]

    workloads = {aid: 0 for aid in agents_by_id}
    active_names = [a.get("nombre") for a in active_agents]
    for row in coll.aggregate([
        {"$match": {
            "classification.state": {"$in": eligible_states},
            "gestion.estado": "NUEVO",
            "gestion.ejecutivo_asignado": {"$in": active_names},
        }},
        {"$group": {"_id": "$gestion.ejecutivo_id", "count": {"$sum": 1}}},
    ]):
        if row.get("_id") is not None:
            workloads[str(row["_id"])] = row["count"]

    plan = []
    uncovered = 0
    for prop in properties:
        commune = prop.get("comuna_slug") or normalize_commune_canonical(prop.get("comuna") or "")
        candidates = commune_agents.get(commune, [])
        if not candidates:
            uncovered += 1
            continue
        chosen = min(candidates, key=lambda aid: (workloads.get(aid, 0), agents_by_id[aid].get("nombre", "")))
        workloads[chosen] = workloads.get(chosen, 0) + 1
        plan.append((prop, agents_by_id[chosen]))

    by_executive = {}
    modified = 0
    now = datetime.now(timezone.utc)
    plan = plan[:batch_size]
    lock = distribution_lock
    owns_lock = False
    if not dry_run and lock is None:
        lock = MongoDistributionLock(
            db,
            run_id=str(uuid.uuid4()),
            trigger_source="inactive_agent_reassignment",
        )
        if not lock.acquire():
            return {
                "matched": len(properties), "planned": 0, "modified": 0,
                "uncovered": uncovered, "by_executive": {},
                "distribution_already_running": True,
            }
        owns_lock = True

    try:
        run_load = {}
        for prop, agent in plan:
            name = agent.get("nombre", "")
            if dry_run:
                by_executive[name] = by_executive.get(name, 0) + 1
                continue
            previous_name = prop.get("gestion", {}).get("ejecutivo_asignado")
            status = _atomic_assign_distribution_candidate(
                db,
                coll,
                db["captacion_management_events"],
                prop,
                {
                    "id": str(agent["_id"]),
                    "name": name,
                    "email": agent.get("email", ""),
                    "comunas_interes_norm": list(agent.get("comunas_interes_norm") or []),
                },
                now=now,
                mode="reassign",
                expected_current_filter={
                    "gestion.estado": "NUEVO",
                    "gestion.ejecutivo_asignado": previous_name,
                },
                run_load=run_load.get(str(agent["_id"]), 0),
                max_per_agent=Config.CAPTACION_DISTRIBUTION_MAX_PER_EXECUTIVE,
                reason="inactive_executive",
                assignment_version="v2_active_commune_workload",
                set_estado=None,
            )
            if status == "assigned":
                modified += 1
                agent_id = str(agent["_id"])
                run_load[agent_id] = run_load.get(agent_id, 0) + 1
                by_executive[name] = by_executive.get(name, 0) + 1
    finally:
        if owns_lock and lock is not None:
            lock.release()

    return {
        "matched": len(properties), "planned": len(plan), "modified": modified,
        "uncovered": uncovered, "by_executive": by_executive,
    }

def get_personal_templates(user_name):
    """Retorna las plantillas personalizadas de un usuario."""
    db = get_db()
    templates = list(db["personal_templates"].find({"user_name": user_name}).sort("created_at", -1))
    for t in templates:
        t["_id"] = str(t["_id"])
    return templates

def save_personal_template(user_name, data):
    """Guarda o actualiza una plantilla personalizada."""
    db = get_db()
    data["user_name"] = user_name
    data["created_at"] = get_chile_now().isoformat()
    
    # Limpiar _id si viene vacío o nulo
    if not data.get("_id"):
        data.pop("_id", None)

    if "_id" in data:
        try:
            tid = data.pop("_id")
            db["personal_templates"].update_one(
                {"_id": ObjectId(tid), "user_name": user_name},
                {"$set": data},
                upsert=True
            )
            return str(tid)
        except Exception as e:
            logging.error(f"Error updating template: {e}")
            return None
    else:
        res = db["personal_templates"].insert_one(data)
        return str(res.inserted_id)

def delete_personal_template(template_id, user_name):
    """Elimina una plantilla personalizada asegurando pertenencia."""
    db = get_db()
    try:
        res = db["personal_templates"].delete_one({"_id": ObjectId(template_id), "user_name": user_name})
        return res.deleted_count > 0
    except Exception as e:
        logging.error(f"Error deleting template: {e}")
        return False

# --- AUTO-INITIALIZATION ---
try:
    ensure_leads_indexes()
except:
    pass
