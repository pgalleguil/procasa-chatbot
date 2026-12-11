import os
import hmac
import re
import uuid
import logging
import threading
import psutil
import time
import asyncio
from collections import defaultdict
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from fastapi import APIRouter, Request, HTTPException, Form, Depends, Header, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse, Response, JSONResponse
from fastapi.templating import Jinja2Templates
from pymongo import MongoClient
from datetime import datetime, timezone, timedelta
from pathlib import Path

from config import Config
from starlette.concurrency import run_in_threadpool
from chatbot.constants import CHILE_TZ
from chatbot.property_lookup import PROPERTY_COLLECTION_NAME
from chatbot.whatsapp_client import send_whatsapp_message

from services.security_contracts import SecurityContracts
from services.pdf_generator_visitas import PDFGeneratorVisitas as PDFGenerator
from services.gdrive_sync import GDriveSync, expedition_folder_name, sanitize_folder_name

logger = logging.getLogger("procasa-visitas")
router = APIRouter(prefix="/visitas", tags=["Visitas"])

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
templates = Jinja2Templates(directory=TEMPLATES_DIR)

active_signatures_lock = threading.Lock()
ACTIVE_SIGNATURES = 0
MAX_CONCURRENT_SIGNATURES = 100
DOCUMENT_LINK_VALIDITY_HOURS = 120

otp_rate_limit = defaultdict(list)
verify_rate_limit = defaultdict(list)
rate_limit_lock = threading.Lock()

def check_rate_limit(ip: str, limit_dict: dict, max_requests: int, window_seconds: int = 60):
    now = time.time()
    with rate_limit_lock:
        limit_dict[ip] = [t for t in limit_dict[ip] if now - t < window_seconds]
        if len(limit_dict[ip]) >= max_requests:
            raise HTTPException(status_code=429, detail="Demasiadas solicitudes. Intente nuevamente en unos minutos.")
        limit_dict[ip].append(now)

whatsapp_failures = 0
whatsapp_breaker_time = 0
whatsapp_breaker_lock = threading.Lock()

async def send_whatsapp_circuit_breaker(phone: str, message: str):
    global whatsapp_failures, whatsapp_breaker_time
    with whatsapp_breaker_lock:
        if time.time() < whatsapp_breaker_time:
            logger.error("[CIRCUIT_BREAKER] whatsapp_service_unavailable activado")
            raise Exception("whatsapp_service_unavailable")
            
    try:
        await send_whatsapp_message(phone, message)
        with whatsapp_breaker_lock:
            whatsapp_failures = 0
    except Exception as e:
        with whatsapp_breaker_lock:
            whatsapp_failures += 1
            if whatsapp_failures >= 5:
                whatsapp_breaker_time = time.time() + 60
                logger.error("[CIRCUIT_BREAKER] whatsapp_service_unavailable activado debido a 5 fallos consecutivos")
        raise e

@contextmanager
def signature_concurrency():
    global ACTIVE_SIGNATURES
    with active_signatures_lock:
        if ACTIVE_SIGNATURES >= MAX_CONCURRENT_SIGNATURES:
            logger.error("[SERVER_ERROR] Concurrency limit exceeded")
            raise HTTPException(status_code=503, detail="El sistema está procesando demasiadas firmas. Intente nuevamente en unos minutos.")
        ACTIVE_SIGNATURES += 1
    try:
        yield
    finally:
        with active_signatures_lock:
            ACTIVE_SIGNATURES -= 1

@router.get("/api/health")
async def health_check():
    db = get_db()
    status_dict = {"status": "ok", "db": "ok", "memory": "ok", "concurrency": ACTIVE_SIGNATURES}
    try:
        await _db_call(db.command, "ping")
    except Exception as e:
        logger.error(f"[SERVER_ERROR] Healthcheck DB failed: {e}")
        status_dict["db"] = "failed"
        status_dict["status"] = "error"
    
    if psutil.virtual_memory().percent > 95:
        logger.warning("[SERVER_ERROR] High memory usage detected")
        status_dict["memory"] = "warning"
        
    return JSONResponse(status_dict, status_code=200 if status_dict["status"] == "ok" else 503)

gdrive_sync = GDriveSync(parent_folder_id=Config.GDRIVE_VISITAS_FOLDER_ID)
_VISITAS_DB_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="visitas_db")


async def _db_call(fn, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_VISITAS_DB_EXECUTOR, lambda: fn(*args, **kwargs))

async def _run_blocking(fn, *args, **kwargs):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_VISITAS_DB_EXECUTOR, lambda: fn(*args, **kwargs))

def get_db():
    client = MongoClient(Config.MONGO_URI)
    return client[Config.DB_NAME]

def get_client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0]
    return request.client.host if request.client else "unknown"

async def _get_request_user(adb, request: Request):
    username = None
    user_role = "agente"
    token = request.cookies.get("access_token")
    if not token:
        return username, user_role
    try:
        from jose import jwt
        payload = jwt.decode(token, Config.SECRET_KEY, algorithms=["HS256"])
        username = payload.get("sub")
        if username:
            user_doc = await adb["usuarios"].find_one({"username": username})
            if user_doc:
                user_role = user_doc.get("rol", "agente")
    except Exception as e:
        logger.error(f"Error decodificando JWT: {e}")
    return username, user_role

def _visit_docs(db, *, code=None, token=None):
    from chatbot.visit_pilot_effects import collection_name
    return db[collection_name(code=code, token=token)]


async def _pilot_access(contract, request):
    """Pilot PDFs/verification are only available to their signer or creator."""
    if not contract.get("pilot_test"):
        return
    from chatbot import visit_pilot
    from chatbot.visit_pilot_effects import document_scope
    from chatbot.storage import get_async_db
    if not document_scope(contract) or request is None:
        raise HTTPException(404, "Documento de prueba no disponible")
    supplied = request.query_params.get("token", "")
    expected = (contract.get("security") or {}).get("token") or ""
    if supplied and expected and hmac.compare_digest(supplied, expected):
        if not contract.get("security", {}).get("token_used"):
            ensure_document_valid(contract)
        return
    username, _ = await _get_request_user(get_async_db(), request)
    config = visit_pilot.scope()
    actor = await _run_blocking(visit_pilot.authorized_actor, get_db(), config) if config else None
    if not actor or username != actor.get("username") or username != contract.get("created_by"):
        raise HTTPException(404, "Documento de prueba no disponible")


async def _pilot_actor(request):
    from chatbot import visit_pilot
    from chatbot.storage import get_async_db
    config = visit_pilot.scope()
    if not config:
        raise HTTPException(503, "Piloto deshabilitado o sin configuración completa")
    username, _ = await _get_request_user(get_async_db(), request)
    actor = await _run_blocking(visit_pilot.authorized_actor, get_db(), config)
    if not actor or not username or actor.get("username") != username:
        raise HTTPException(403, "Usuario no autorizado para el piloto")
    return config, username


@router.post("/api/pilot/start")
async def start_visit_pilot(request: Request):
    from chatbot import visit_pilot
    config, username = await _pilot_actor(request)
    data = await request.json()
    if not isinstance(data, dict) or set(data) - {"owner_outcome"}:
        raise HTTPException(400, "Solo se admite el resultado simulado del propietario")
    try:
        from chatbot.document_executive_delivery import resolve_document_sender, office_session
        from chatbot.visit_pilot_effects import private_drive
        db = get_db()
        actor = await _run_blocking(visit_pilot.authorized_actor, db, config)
        if not actor:
            raise ValueError("pilot_actor_not_ready")
        if config["channel"] == "office":
            if not Config.WASENDER_WEBHOOK_SECRET:
                raise ValueError("pilot_office_webhook_unsigned")
            session = await _run_blocking(office_session, db)
            if not session or session.get("user_id") != "office":
                raise ValueError("pilot_office_not_ready")
        else:
            if os.getenv("PROCASA_EXEC_AUDIT_ENABLED", "0") != "1" or os.getenv("PROCASA_EXEC_AUDIT_WRITE_ENABLED", "0") != "1":
                raise ValueError("pilot_webhook_capture_disabled")
            session = await _run_blocking(resolve_document_sender, db, {"created_by": username, "status": "created"}, username)
            if str(session.get("user_id")) != config["actor_id"] or session.get("capture_enabled") is not True:
                raise ValueError("pilot_session_not_ready")
        prop = await _enrich_with_property_data({"property_code": config["property_code"]})
        if prop.get("_property_found") is not True:
            raise ValueError("pilot_property_not_found")
        await _run_blocking(private_drive, config["drive_parent"])
        return await _run_blocking(visit_pilot.open_case, db, username=username,
                                   owner_outcome=data.get("owner_outcome", "available"))
    except (ValueError, PermissionError) as exc:
        raise HTTPException(409, str(exc)) from None
    except Exception:
        raise HTTPException(409, "No se pudo verificar la sesión, propiedad o archivo privado del piloto") from None


@router.get("/api/pilot/status")
async def visit_pilot_status(request: Request):
    from chatbot import visit_pilot
    config, username = await _pilot_actor(request)
    db = get_db()
    row = await _run_blocking(db[visit_pilot.COLLECTION].find_one, {"_id": config["phone"]})
    if not visit_pilot.scope_matches(row, config) or row.get("username") != username:
        return {"state": "not_started"}
    doc = await _run_blocking(db["visitas_pilot"].find_one, {"_id": row["case_id"]},
                              {"status": 1, "visita_code": 1, "whatsapp_invitation.state": 1})
    return {"case_id": row["case_id"], "state": row["state"],
            "order_code": (doc or {}).get("visita_code"), "order_status": (doc or {}).get("status"),
            "last_delivery": row.get("last_delivery"), "last_error": row.get("last_error")}


@router.post("/api/pilot/close")
async def close_visit_pilot(request: Request):
    from chatbot import visit_pilot
    config, username = await _pilot_actor(request)
    data = await request.json()
    if not isinstance(data, dict) or set(data) != {"case_id"}:
        raise HTTPException(400, "Identificador de caso requerido")
    db = get_db()
    result = await _run_blocking(db[visit_pilot.COLLECTION].update_one,
        {"_id": config["phone"], "case_id": data["case_id"], "username": username,
         "$or": [{"state": {"$nin": ["processing", "dispatching"]}},
                 {"expires_at": {"$lte": datetime.now(timezone.utc)}}]},
        {"$set": {"state": "closed", "closed_at": datetime.now(timezone.utc)}})
    if result.matched_count != 1:
        raise HTTPException(409, "Caso no disponible o con una acción en curso")
    return {"state": "closed"}


async def _pilot_dashboard_rows(adb, username, *, projection=None):
    from chatbot import visit_pilot
    config = visit_pilot.scope()
    if not config or not username:
        return []
    actor = await _run_blocking(visit_pilot.authorized_actor, get_db(), config)
    if not actor or username != actor.get("username"):
        return []
    query = {"created_by": username, "pilot_test": True, "pilot_actor_id": config["actor_id"],
             "phone": config["phone"], "client_data.email": config["email"],
             "property_code": config["property_code"], "pilot_drive_parent": config["drive_parent"],
             "status": {"$ne": "deleted"}}
    cursor = adb["visitas_pilot"].find(query, projection).sort("created_at", -1).limit(100)
    return await cursor.to_list(length=100)


def _normalize_visita_fields(d: dict) -> dict:
    """Minimal normalization for visita order form data."""
    # Test mode is assigned server-side only, never by the public form.
    d.pop("pilot_test", None)
    if d.get("email"):
        d["email"] = d["email"].strip().lower()
    if d.get("cliente_nombre"):
        d["cliente_nombre"] = d["cliente_nombre"].strip()
    if d.get("cliente_rut"):
        d["cliente_rut"] = d["cliente_rut"].strip()
    if d.get("cliente_direccion"):
        d["cliente_direccion"] = d["cliente_direccion"].strip()
    if d.get("cliente_comuna"):
        d["cliente_comuna"] = d["cliente_comuna"].strip().title()
    if d.get("property_comuna"):
        d["property_comuna"] = d["property_comuna"].strip().title()
    if d.get("property_region"):
        d["property_region"] = d["property_region"].strip().title()
    return d


def _published_visit_price(terms: dict) -> str:
    """Use the original operation-specific price, never its converted equivalent."""
    from decimal import Decimal, InvalidOperation

    def amount(value):
        if value is None or isinstance(value, bool):
            return None
        try:
            number = Decimal(str(value).strip().replace(",", "."))
            return number if number.is_finite() and number > 0 else None
        except (InvalidOperation, ValueError):
            return None

    if (terms.get("revision_precio") or {}).get("status") == "needs_review":
        return ""
    currencies = {str(terms.get(k) or "").strip().upper()
                  for k in ("moneda_publicada", "moneda_publicacion")}
    currencies.discard("")
    if len(currencies) > 1 or currencies - {"UF", "CLP"}:
        return ""
    if currencies:
        currency = currencies.pop()
        original = amount(terms.get("precio_publicado_original"))
        published = amount(terms.get("precio_publicado"))
        if original is not None and published is not None and original != published:
            return ""
        value = original if original is not None else published
        if value is None:
            value = amount(terms.get("precio_" + currency.lower()))
    else:
        # Old records can be used only when exactly one operation price exists.
        # Both values without provenance are ambiguous; do not infer from amount,
        # operation, summary or the position of a label in the listing.
        candidates = [(c, amount(terms.get("precio_" + c.lower()))) for c in ("UF", "CLP")]
        candidates = [(c, v) for c, v in candidates if v is not None]
        if len(candidates) != 1:
            return ""
        currency, value = candidates[0]
    if value is None:
        return ""
    if currency == "CLP":
        if value != value.to_integral_value():
            return ""
        return f"${int(value):,}".replace(",", ".")
    whole, _, fraction = format(value, "f").partition(".")
    fraction = fraction.rstrip("0")
    formatted = f"{int(whole):,}".replace(",", ".")
    return formatted + ("," + fraction if fraction else "") + " UF"


async def _enrich_with_property_data(data: dict, *, operation_override=None) -> dict:
    prop_code = data.get("property_code", "").strip()
    if prop_code:
        # Never retain a client-supplied/previous price on lookup failure.
        data["precio"] = ""
        data.pop("_property_price_error", None)
        try:
            from chatbot.storage import get_async_db
            from chatbot.property_lookup import (
                build_property_lookup_queries,
                get_prop_location,
                get_prop_operation
            )
            adb = get_async_db()
            prop_data = None
            for query in build_property_lookup_queries(prop_code):
                prop_data = await adb[PROPERTY_COLLECTION_NAME].find_one(query)
                if prop_data:
                    break
            if not prop_data:
                data["_property_found"] = False
                return data
            data["_property_found"] = True
            loc = get_prop_location(prop_data)
            data["property_comuna"] = loc.get("comuna", "")
            data["property_region"] = loc.get("region", "")
            op = get_prop_operation(prop_data)
            types = prop_data.get("tipo_operacion") or {}
            operation = operation_override if operation_override is not None else op.get("operacion")
            if operation not in ("Venta", "Arriendo") or types.get(operation.lower()) is not True:
                data["_property_price_error"] = "La operación de la propiedad no está confirmada."
                return data
            data["property_tipo"] = op.get("tipo", "")
            data["operacion"] = operation
            terms = types.get("precio_" + operation.lower()) or {}
            data["precio"] = _published_visit_price(terms)
            if not data["precio"]:
                data["_property_price_error"] = "No se pudo confirmar el precio y moneda original de publicación. Revise la ficha antes de emitir la orden."
        except Exception as e:
            logger.warning(f"[ENRICH] Error enriqueciendo propiedad {prop_code}: {e}")
            data["_property_found"] = False
    return data


def _require_published_visit_price(data: dict):
    if data.get("_property_price_error"):
        raise HTTPException(status_code=422, detail=data["_property_price_error"])


@router.get("/api/property-lookup/{code}")
async def property_lookup_api(code: str):
    """
    Looks up property details to feed into the frontend form.
    """
    try:
        data = {"property_code": code}
        enriched = await _enrich_with_property_data(data)
        if enriched.get("_property_price_error"):
            return {"success": False, "error": enriched["_property_price_error"]}
        if enriched.get("_property_found"):
            return {
                "success": True,
                "data": {
                    "comuna": enriched.get("property_comuna", ""),
                    "region": enriched.get("property_region", ""),
                    "tipo": enriched.get("property_tipo", ""),
                    "precio": enriched.get("precio", ""),
                    "operacion": enriched.get("operacion", "")
                }
            }
        return {"success": False, "error": "Property not found"}
    except Exception as e:
        logger.error(f"Error looking up property {code}: {e}")
        return {"success": False, "error": str(e)}

@router.post("/api/preview")
async def preview_contract(request: Request):
    """Retorna un PDF generado en caliente para previsualización."""
    try:
        data = _normalize_visita_fields(await request.json())
        # Enriquecer con datos de propiedad si el código existe en la BD
        # El preview nunca bloquea: si la propiedad no existe, simplemente no muestra sus datos
        data = await _enrich_with_property_data(data)
        _require_published_visit_price(data)
        data.pop("_property_found", None)  # No bloquear en preview
        
        from chatbot.storage import get_async_db
        adb = get_async_db()
        created_by, user_role = await _get_request_user(adb, request)
        user_doc = await adb["usuarios"].find_one({"username": created_by}) if created_by else None
        if user_doc:
            data["ejecutivo_nombre"] = user_doc.get("nombre", created_by)
            data["ejecutivo_email"] = user_doc.get("email", created_by)
            data["ejecutivo_telefono"] = user_doc.get("phone") or user_doc.get("telefono", "")
        else:
            data["ejecutivo_nombre"] = created_by or ""
            data["ejecutivo_email"] = ""
            data["ejecutivo_telefono"] = ""

        pdf_bytes = await _run_blocking(PDFGenerator.generate_original_contract, data)
        return Response(content=pdf_bytes, media_type="application/pdf")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error generating preview: {e}")
        raise HTTPException(status_code=500, detail=str(e))

async def _create_visit_record(data, *, adb, created_by, user_doc, audit, automation_id=None, before_insert=None):
    """Serialize manual and automatic creation for the same property/client."""
    from hashlib import sha256
    from pymongo.errors import DuplicateKeyError
    from chatbot.phone_utils import normalize_phone_strict, phone_identity_variants
    phone = normalize_phone_strict(str(data.get("phone") or ""))
    code = str(data.get("property_code") or "").strip()
    if not phone or not re.fullmatch(r"[0-9]{1,15}", code):
        if automation_id:
            raise HTTPException(409, "Identidad de orden automática incompleta")
        return await _create_visit_record_unlocked(data, adb=adb, created_by=created_by,
            user_doc=user_doc, audit=audit)
    key = sha256(f"{code}:{phone}".encode()).hexdigest()
    lock = uuid.uuid4().hex
    try:
        await adb["crm_visit_creation_locks"].insert_one({"_id": key, "token": lock,
            "at": datetime.now(timezone.utc), "automation": bool(automation_id)})
    except DuplicateKeyError:
        raise HTTPException(409, "Ya existe una creación de orden en curso para esta propiedad y cliente.")
    try:
        query = {"property_code": {"$in": [code, int(code)]},
            "phone": {"$in": list(set(phone_identity_variants(phone) + [phone[3:]]))},
            "pilot_test": {"$ne": True}, "status": {"$nin": ["deleted", "cancelled"]},
            "created_at": {"$gte": datetime.now(timezone.utc) - timedelta(hours=DOCUMENT_LINK_VALIDITY_HOURS)}}
        operation = data.get("operacion")
        if operation in ("Venta", "Arriendo"):
            # Unknown legacy operation remains a conservative duplicate block.
            query["$or"] = [{"property_data.operacion": operation},
                            {"property_data.operacion": {"$in": [None, ""]}}]
        if not automation_id:
            query["creation_source"] = "visit_automation"
        existing = await adb["visitas"].find_one(query)
        if existing:
            raise HTTPException(409, "Ya existe una orden reciente para esta propiedad y cliente. Revise el módulo de visitas.")
        return await _create_visit_record_unlocked(data, adb=adb, created_by=created_by,
            user_doc=user_doc, audit=audit, automation_id=automation_id, before_insert=before_insert)
    finally:
        await adb["crm_visit_creation_locks"].delete_one({"_id": key, "token": lock})


async def _create_visit_record_unlocked(data, *, adb, created_by, user_doc, audit, automation_id=None, before_insert=None):
    """Shared document generation with explicit server-side actor and audit."""
    # El emisor del orden de visita siempre es el usuario autenticado.
    executive = created_by or ""
    
    if user_doc:
        data["ejecutivo_nombre"] = user_doc.get("nombre", created_by)
        data["ejecutivo_email"] = user_doc.get("email", created_by)
        data["ejecutivo_telefono"] = user_doc.get("phone") or user_doc.get("telefono", "")
    else:
        data["ejecutivo_nombre"] = created_by or ""
        data["ejecutivo_email"] = ""
        data["ejecutivo_telefono"] = ""

    property_code = data.get("property_code", "").strip()
    
    year = datetime.now().year
    short_id = (str(automation_id)[:12] if automation_id else str(uuid.uuid4())[:4]).upper()
    visita_code = f"VIS-{year}-{short_id}"
    # 1. Preparar rutas (PDF se generar\u00e1 as\u00edncronamente)
    data['visita_code'] = visita_code
    perm_dir = BASE_DIR / "visitas_pdf"
    perm_dir.mkdir(parents=True, exist_ok=True)
    perm_original_path = perm_dir / f"{visita_code}_original.pdf"
        
    server_timestamp = SecurityContracts.generate_server_timestamp()
        
    visita_doc = {
        "visita_code": visita_code,
        "message_domain": "document_signature",
        "message_type": "visit_order",
        "recipient_role": "client",
        "state_source": "visitas",
        "responsible_service": "document_signature_delivery",
        "idempotency_key": f"document_signature:{visita_code}:{data.get('phone', '')}",
        "origen": data.get("origen", "CRM"),
        "property_code": property_code,
        "phone": data.get("phone", ""),
        "client_data": {
            "nombre": data.get("cliente_nombre", ""),
            "rut": data.get("cliente_rut", ""),
            "email": data.get("email", ""),
            "direccion": data.get("cliente_direccion", ""),
            "comuna": data.get("cliente_comuna", "")
        },
        "property_data": {
            "property_code": property_code,
            "comuna": data.get("property_comuna", ""),
            "region": data.get("property_region", ""),
            "tipo": data.get("property_tipo", ""),
            "precio": data.get("precio", ""),
            "operacion": data.get("operacion", "")
        },
        "status": "created",
        "executive_data": {
            "nombre": data.get("ejecutivo_nombre", ""),
            "email": data.get("ejecutivo_email", ""),
            "telefono": data.get("ejecutivo_telefono", "")
        },
        "security": {
            "original_hash": None, # Calculado en background
            "original_pdf_path": str(perm_original_path),
            "token": None,
            "token_expiry": None,
            "token_used": False,
            "otp": None,
            "otp_expiry": None,
            "otp_attempts": 0,
            "signed_hash": None,
            "server_hmac": None
        },
        "access_logs": [],
        "timeline": [
            {
                "action": "visita_created",
                "server_timestamp": server_timestamp,
                **audit
            }
        ],
        "version": 1,
        "created_at": datetime.now(CHILE_TZ),
        "created_at_local": datetime.now(CHILE_TZ).strftime('%Y-%m-%d %H:%M:%S'),
        "created_by": created_by,
        "executive": executive
    }
    
    # 2. Generar PDF original y subir a Drive SÍNCRONAMENTE antes de insertar en DB
    try:
        from chatbot.storage import get_db
        local_db = get_db()
        pdf_b = await run_in_threadpool(PDFGenerator.generate_original_contract, data)
        orig_hash = SecurityContracts.hash_document(pdf_b)
        visita_doc["security"]["original_hash"] = orig_hash

        # Subir a Drive: carpeta plana directamente bajo la raíz [prop_code]_[cliente]
        client_name = data.get("cliente_nombre", "")
        prop_code = property_code or data.get("propiedad_codigo", "")
        folder_name = f"{sanitize_folder_name(prop_code, 'Prop')}_{sanitize_folder_name(client_name, 'Cliente')}"
        folder_id = await run_in_threadpool(gdrive_sync.create_subfolder, gdrive_sync.parent_folder_id, folder_name)

        if folder_id and folder_id != "mock_folder_id":
            visita_doc["security"]["gdrive_folder_id"] = folder_id
            file_id = await run_in_threadpool(
                gdrive_sync.upload_file,
                folder_id, f"{visita_code}_original.pdf", pdf_b, "application/pdf"
            )
            if file_id and file_id != "mock_file_id":
                visita_doc["security"]["original_pdf_drive_id"] = file_id
                logger.info(f"[VISITAS] PDF subido a Drive code={visita_code} folder={folder_name} file_id={file_id}")
            else:
                logger.error(f"[VISITAS] upload_file devolvio ID invalido para {visita_code}")
        else:
            logger.error(f"[VISITAS] No se pudo crear carpeta Drive para {visita_code}")

        # Copia local de respaldo
        try:
            t_dir = BASE_DIR / "tmp" / "visitas" / visita_code
            t_dir.mkdir(parents=True, exist_ok=True)
            with open(t_dir / "orden de visita_original.pdf", "wb") as f:
                f.write(pdf_b)
            with open(perm_original_path, "wb") as f:
                f.write(pdf_b)
        except Exception as e_local:
            logger.warning(f"[VISITAS] Error guardando copia local {visita_code}: {e_local}")
    except Exception as e_pdf:
        import traceback
        logger.error(f"[VISITAS] Error generando original: {e_pdf}\n{traceback.format_exc()}")

    if automation_id:
        # Do not create a commercial document from a failed/incomplete
        # archive. A human action may retain the legacy error handling.
        security = visita_doc["security"]
        if not security.get("original_hash") or not security.get("original_pdf_drive_id"):
            raise RuntimeError("automatic_visit_archive_failed")
        visita_doc.update({"automation_case_id": automation_id, "creation_source": "visit_automation"})
        if before_insert is None or not await before_insert():
            raise RuntimeError("automatic_visit_superseded")
    await adb["visitas"].insert_one(visita_doc)
    return visita_doc
        


@router.post("/api/create")
async def create_contract(request: Request, background_tasks: BackgroundTasks):
    """Crea o actualiza un orden de visita (desde CRM)"""
    try:
        data = _normalize_visita_fields(await request.json())
        data = await _enrich_with_property_data(data)
        if data.get("_property_found") is False:
            raise HTTPException(status_code=400, detail="El código de propiedad ingresado no existe en nuestra base de datos. Por favor verifique e intente nuevamente.")
        
        _require_published_visit_price(data)
        from chatbot.storage import get_async_db
        adb = get_async_db()
        # Extraer usuario/rol desde JWT
        created_by, user_role = await _get_request_user(adb, request)
        user_doc = await adb["usuarios"].find_one({"username": created_by}) if created_by else None
        visita_doc = await _create_visit_record(data, adb=adb, created_by=created_by,
            user_doc=user_doc, audit={"ip": get_client_ip(request), "user_agent": request.headers.get("user-agent", "")})
        visita_code = visita_doc["visita_code"]
        base_url = str(request.base_url).rstrip('/')
        url_firma = f"{base_url}/visitas/view/{visita_code}"
        
        return {
            "status": "success",
            "visita_code": visita_code,
            "url_firma": url_firma,
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error en /api/create: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.get("/api/download/{visita_code}")
async def download_original_pdf(visita_code: str, request: Request = None):
    """Permite descargar o ver el PDF original"""
    db = get_db()
    contract = await _db_call(_visit_docs(db, code=visita_code).find_one, {"visita_code": visita_code})
    if not contract:
        raise HTTPException(status_code=404, detail="Orden de Visita no encontrado")
    await _pilot_access(contract, request)

    pdf_bytes = None
    security = contract.get("security", {})

    # ── Prioridad 1: Google Drive (fuente primaria permanente) ──────────────
    drive_id = security.get("original_pdf_drive_id")
    if drive_id:
        try:
            gdrive = GDriveSync()
            pdf_bytes = await run_in_threadpool(gdrive.download_file, drive_id)
            if pdf_bytes:
                logger.info(f"[DOWNLOAD] PDF servido desde Drive code={visita_code}")
            else:
                logger.warning(f"[DOWNLOAD] Drive devolvió vacío code={visita_code} drive_id={drive_id}")
        except Exception as e:
            logger.error(f"[DOWNLOAD] Error descargando desde Drive code={visita_code}: {e}")

    # ── Prioridad 2: caché local (solo si Drive no respondió) ───────────────
    if not pdf_bytes:
        for local_path in [
            Path(security.get("original_pdf_path") or ""),
            BASE_DIR / "visitas_pdf" / f"{visita_code}_original.pdf",
            BASE_DIR / "tmp" / "visitas" / visita_code / "orden de visita_original.pdf",
        ]:
            try:
                if local_path and local_path.exists():
                    with open(local_path, "rb") as f:
                        pdf_bytes = f.read()
                    logger.info(f"[DOWNLOAD] PDF servido desde caché local {local_path}")
                    break
            except Exception:
                pass

    if contract.get("pilot_test") and not pdf_bytes:
        raise HTTPException(503, "PDF original de prueba no disponible; no se regenerará")

    # ── Prioridad 3: Regenerar + subir a Drive para no volver a fallar ──────
    if not pdf_bytes:
        logger.warning(f"[DOWNLOAD] PDF no disponible en Drive ni local, regenerando code={visita_code}")
        data_payload = {
            "visita_code": contract.get("visita_code"),
            "origen": contract.get("origen", ""),
            "property_code": contract.get("property_code", ""),
            "phone": contract.get("phone", ""),
            "cliente_nombre": contract.get("client_data", {}).get("nombre", ""),
            "cliente_rut": contract.get("client_data", {}).get("rut", ""),
            "email": contract.get("client_data", {}).get("email", ""),
            "propiedad_direccion": contract.get("property_data", {}).get("direccion", ""),
            "comuna": contract.get("property_data", {}).get("comuna", ""),
            "ciudad_firma": contract.get("property_data", {}).get("ciudad_firma", "Santiago de Chile"),
            "tipo": contract.get("property_data", {}).get("tipo", "Arriendo"),
            "rol": contract.get("property_data", {}).get("rol", ""),
            "vigencia": contract.get("property_data", {}).get("vigencia", "30"),
            "precio": contract.get("property_data", {}).get("precio", ""),
            "comision": contract.get("property_data", {}).get("comision", ""),
            "ejecutivo_nombre": contract.get("executive_data", {}).get("nombre", ""),
            "ejecutivo_email": contract.get("executive_data", {}).get("email", ""),
            "created_at": contract.get("created_at"),
            "version": contract.get("version", 1)
        }
        pdf_bytes = PDFGenerator.generate_original_contract(data_payload)
        # Subir a Drive ahora para que próximas solicitudes no vuelvan a regenerar
        try:
            local_db = get_db()
            folder_id = security.get("gdrive_folder_id") or _get_or_create_expedition_folder(
                local_db, "visitas", "visita_code", visita_code,
                data_payload["cliente_nombre"], data_payload["property_code"]
            )
            if folder_id:
                new_file_id = gdrive_sync.upload_file(
                    folder_id, f"{visita_code}_original.pdf", pdf_bytes, "application/pdf"
                )
                if new_file_id and new_file_id != "mock_file_id":
                    local_db["visitas"].update_one(
                        {"visita_code": visita_code},
                        {"$set": {
                            "security.original_pdf_drive_id": new_file_id,
                            "security.gdrive_folder_id": folder_id
                        }}
                    )
                    logger.info(f"[DOWNLOAD] PDF regenerado y subido a carpeta de expediente code={visita_code} file_id={new_file_id}")
        except Exception as e:
            logger.error(f"[DOWNLOAD] No se pudo subir PDF regenerado a Drive code={visita_code}: {e}")

    prop_code = contract.get('property_code', 'SD')
    tipo_raw = contract.get('property_data', {}).get('tipo', 'Arriendo')
    tipo = tipo_raw.replace(" ", "_")

    from fastapi.responses import StreamingResponse
    import io
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "Content-Disposition": f"inline; filename=Orden_Visita_{tipo}_{prop_code}_{visita_code}.pdf"
        }
    )

@router.get("/api/download_signed/{visita_code}")
async def download_signed_pdf(visita_code: str, request: Request = None):
    """Permite descargar el PDF firmado (Forza descarga)"""
    db = get_db()
    contract = await _db_call(_visit_docs(db, code=visita_code).find_one, {"visita_code": visita_code})
    if not contract:
        raise HTTPException(status_code=404, detail="Orden de Visita no encontrado")
    await _pilot_access(contract, request)

    if not _signature_evidence_complete(contract):
        raise HTTPException(status_code=409, detail="Documento con firma pendiente de verificación")

    prop_code = contract.get('property_code', 'SD')
    tipo_raw = contract.get('property_data', {}).get('tipo', 'Arriendo')
    tipo = tipo_raw.replace(" ", "_")
    filename = f"Orden_Visita_Autorizacion_{tipo}_{prop_code}_{visita_code}.pdf"

    local_path = contract.get("security", {}).get("signed_pdf_path")
    if local_path and os.path.exists(local_path):
        from fastapi.responses import FileResponse
        return FileResponse(
            path=local_path,
            filename=filename,
            media_type="application/pdf",
            content_disposition_type="attachment",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
        )

    file_id = contract.get("security", {}).get("signed_pdf_drive_id")
    if file_id:
        try:
            gdrive = GDriveSync()
            pdf_bytes = await run_in_threadpool(gdrive.download_file, file_id)
            if pdf_bytes:
                from fastapi.responses import StreamingResponse
                import io
                return StreamingResponse(
                    io.BytesIO(pdf_bytes),
                    media_type="application/pdf",
                    headers={
                        "Cache-Control": "no-store, no-cache, must-revalidate",
                        "Content-Disposition": f'attachment; filename="{filename}"'
                    }
                )
        except Exception as e:
            logger.error(f"Error downloading from GDrive: {e}")

    # Nunca fabricar un nuevo 'PDF firmado' sin evidencia criptográfica.
    raise HTTPException(status_code=503, detail="PDF firmado original no disponible; contacte a administración")

    # Regeneración histórica desactivada para preservar integridad documental.
    # REGENERAMOS el PDF firmado dinámicamente:
    logger.info(f"Regenerando PDF firmado para {visita_code} dinámicamente...")
    
    # 1. Regenerar el original
    data_payload = {
        "visita_code": contract.get("visita_code"),
        "origen": contract.get("origen", ""),
        "property_code": contract.get("property_code", ""),
        "phone": contract.get("phone", ""),
        "cliente_nombre": contract.get("client_data", {}).get("nombre", ""),
        "cliente_rut": contract.get("client_data", {}).get("rut", ""),
        "email": contract.get("client_data", {}).get("email", ""),
        "property_tipo": contract.get("property_data", {}).get("tipo", "Arriendo"),
        "property_comuna": contract.get("property_data", {}).get("comuna", ""),
        "property_region": contract.get("property_data", {}).get("region", ""),
        "operacion": contract.get("property_data", {}).get("operacion", ""),
        "precio": contract.get("property_data", {}).get("precio", ""),
        "ejecutivo_nombre": contract.get("executive_data", {}).get("nombre", ""),
        "ejecutivo_email": contract.get("executive_data", {}).get("email", ""),
        "ejecutivo_telefono": contract.get("executive_data", {}).get("telefono", ""),
        "created_at": contract.get("created_at"),
        "version": contract.get("version", 1)
    }
    original_bytes = PDFGenerator.generate_original_contract(data_payload)
    
    # 2. Reconstruir la evidencia desde la DB
    timeline = contract.get("timeline", [])
    accepted_event = next((evt for evt in timeline if evt.get("action") == "accepted"), {})
    
    security_data = contract.get("security", {})
    transaction_uuid = security_data.get("transaction_uuid")
    if not transaction_uuid:
        vt = security_data.get("verify_token", "")
        if len(vt) == 32:
            transaction_uuid = f"{vt[:8]}-{vt[8:12]}-{vt[12:16]}-{vt[16:20]}-{vt[20:]}"
        else:
            transaction_uuid = str(uuid.uuid4())

    evidence_data = {
        "visita_code": transaction_uuid,
        "contract_code": visita_code,
        "verify_token": security_data.get("verify_token", ""),
        "server_timestamp": accepted_event.get("server_timestamp", ""),
        "ip": accepted_event.get("ip", ""),
        "geo_info": accepted_event.get("geo_location", "Localización no disponible"),
        "timezone": accepted_event.get("timezone", "America/Santiago (CLT)"),
        "user_agent": accepted_event.get("user_agent", ""),
        "original_hash": security_data.get("original_hash", ""),
        "server_hmac": security_data.get("server_hmac", ""),
        "timeline_hash": security_data.get("timeline_hash", ""),
        "read_time_seconds": accepted_event.get("read_time_seconds", 0),
        "scrolled_to_bottom": "Sí" if accepted_event.get("scrolled_to_bottom") else "No",
        "read_method": accepted_event.get("read_method", "scroll")
    }
    
    # Evitar fallar si faltan datos en orden de visitas antiguos
    base_url = getattr(Config, "CRM_BASE_URL", "https://procasa.cl").rstrip('/')
    verify_url = f"{base_url}/visitas/verify/{visita_code}"
    
    signed_pdf_bytes = PDFGenerator.generate_signed_contract(original_bytes, contract, evidence_data, verify_url)
    
    from fastapi.responses import StreamingResponse
    import io
    return StreamingResponse(
        io.BytesIO(signed_pdf_bytes),
        media_type="application/pdf",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Content-Disposition": f'attachment; filename="{filename}"'
        }
    )

@router.get("/api/view_signed/{visita_code}")
async def view_signed_pdf(visita_code: str, request: Request = None):
    """Permite visualizar el PDF firmado dentro del navegador"""
    db = get_db()
    contract = await _db_call(_visit_docs(db, code=visita_code).find_one, {"visita_code": visita_code})
    if not contract:
        raise HTTPException(status_code=404, detail="Orden de Visita no encontrado")
    await _pilot_access(contract, request)

    if not _signature_evidence_complete(contract):
        raise HTTPException(status_code=409, detail="Documento con firma pendiente de verificación")

    prop_code = contract.get('property_code', 'SD')
    tipo_raw = contract.get('property_data', {}).get('tipo', 'Arriendo')
    tipo = tipo_raw.replace(" ", "_")
    filename = f"Orden_Visita_Autorizacion_{tipo}_{prop_code}_{visita_code}.pdf"

    local_path = contract.get("security", {}).get("signed_pdf_path")
    if local_path and os.path.exists(local_path):
        from fastapi.responses import FileResponse
        return FileResponse(
            path=local_path,
            filename=filename,
            media_type="application/pdf",
            content_disposition_type="inline",
            headers={"Cache-Control": "no-store, no-cache, must-revalidate"}
        )

    file_id = contract.get("security", {}).get("signed_pdf_drive_id")
    if file_id:
        try:
            gdrive = GDriveSync()
            pdf_bytes = await run_in_threadpool(gdrive.download_file, file_id)
            if pdf_bytes:
                from fastapi.responses import StreamingResponse
                import io
                return StreamingResponse(
                    io.BytesIO(pdf_bytes),
                    media_type="application/pdf",
                    headers={
                        "Cache-Control": "no-store, no-cache, must-revalidate",
                        "Content-Disposition": f'inline; filename="{filename}"'
                    }
                )
        except Exception as e:
            logger.error(f"Error downloading from GDrive: {e}")
            
    # Nunca fabricar un nuevo 'PDF firmado' sin evidencia criptográfica.
    raise HTTPException(status_code=503, detail="PDF firmado original no disponible; contacte a administración")

    # Regeneración histórica desactivada para preservar integridad documental.
    # REGENERAMOS el PDF firmado dinámicamente:
    logger.info(f"Regenerando PDF firmado para {visita_code} dinámicamente...")
    
    # 1. Regenerar el original
    data_payload = {
        "visita_code": contract.get("visita_code"),
        "origen": contract.get("origen", ""),
        "property_code": contract.get("property_code", ""),
        "phone": contract.get("phone", ""),
        "cliente_nombre": contract.get("client_data", {}).get("nombre", ""),
        "cliente_rut": contract.get("client_data", {}).get("rut", ""),
        "email": contract.get("client_data", {}).get("email", ""),
        "property_tipo": contract.get("property_data", {}).get("tipo", "Arriendo"),
        "property_comuna": contract.get("property_data", {}).get("comuna", ""),
        "property_region": contract.get("property_data", {}).get("region", ""),
        "operacion": contract.get("property_data", {}).get("operacion", ""),
        "precio": contract.get("property_data", {}).get("precio", ""),
        "ejecutivo_nombre": contract.get("executive_data", {}).get("nombre", ""),
        "ejecutivo_email": contract.get("executive_data", {}).get("email", ""),
        "ejecutivo_telefono": contract.get("executive_data", {}).get("telefono", ""),
        "created_at": contract.get("created_at"),
        "version": contract.get("version", 1)
    }
    original_bytes = PDFGenerator.generate_original_contract(data_payload)
    
    # 2. Reconstruir la evidencia desde la DB
    timeline = contract.get("timeline", [])
    accepted_event = next((evt for evt in timeline if evt.get("action") == "accepted"), {})
    
    security_data = contract.get("security", {})
    transaction_uuid = security_data.get("transaction_uuid")
    if not transaction_uuid:
        vt = security_data.get("verify_token", "")
        if len(vt) == 32:
            transaction_uuid = f"{vt[:8]}-{vt[8:12]}-{vt[12:16]}-{vt[16:20]}-{vt[20:]}"
        else:
            transaction_uuid = str(uuid.uuid4())

    evidence_data = {
        "visita_code": transaction_uuid,
        "contract_code": visita_code,
        "verify_token": security_data.get("verify_token", ""),
        "server_timestamp": accepted_event.get("server_timestamp", ""),
        "ip": accepted_event.get("ip", ""),
        "geo_info": accepted_event.get("geo_location", "Localización no disponible"),
        "timezone": accepted_event.get("timezone", "America/Santiago (CLT)"),
        "user_agent": accepted_event.get("user_agent", ""),
        "original_hash": security_data.get("original_hash", ""),
        "server_hmac": security_data.get("server_hmac", ""),
        "timeline_hash": security_data.get("timeline_hash", ""),
        "read_time_seconds": accepted_event.get("read_time_seconds", 0),
        "scrolled_to_bottom": "Sí" if accepted_event.get("scrolled_to_bottom") else "No",
        "read_method": accepted_event.get("read_method", "scroll")
    }
    
    # Evitar fallar si faltan datos en orden de visitas antiguos
    base_url = getattr(Config, "CRM_BASE_URL", "https://procasa.cl").rstrip('/')
    verify_url = f"{base_url}/visitas/verify/{visita_code}"
    
    signed_pdf_bytes = PDFGenerator.generate_signed_contract(original_bytes, contract, evidence_data, verify_url)
    
    from fastapi.responses import StreamingResponse
    import io
    return StreamingResponse(
        io.BytesIO(signed_pdf_bytes),
        media_type="application/pdf",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Content-Disposition": f'inline; filename="{filename}"'
        }
    )

@router.put("/api/{visita_code}/update")
async def update_visita(visita_code: str, request: Request):
    """Actualiza los datos de una orden de visita (solo si no ha sido enviada aún)"""
    from chatbot.storage import get_async_db
    adb = get_async_db()
    username, user_role = await _get_request_user(adb, request)

    contract = await adb["visitas"].find_one({"visita_code": visita_code})
    if not contract:
        raise HTTPException(status_code=404, detail="Orden de Visita no encontrada")

    # Bloqueo estricto si ya se ha enviado o firmado
    if contract.get("status") in ["otp_requested", "otp_verified", "signed"]:
        raise HTTPException(status_code=403, detail="La orden ya está en proceso de firma o firmada y NO puede ser editada por protección de integridad documental.")

    # Solo se puede editar libremente si está en estado 'created' o 'opened'. Para otros, requiere admin.
    if contract.get("status") not in ["created", "opened", "sent"]:
        if user_role not in ["supervisor", "admin"]:
            raise HTTPException(status_code=403, detail="No tiene permisos para editar esta orden en su estado actual.")

    data = _normalize_visita_fields(await request.json())
    
    if data.get("property_code"):
        enriched = await _enrich_with_property_data({"property_code": data["property_code"]})
        if enriched.get("_property_found") is False:
            raise HTTPException(status_code=400, detail="El código de propiedad ingresado no existe en nuestra base de datos.")
        _require_published_visit_price(enriched)

    update_fields = {}
    if data.get("cliente_nombre"):
        update_fields["client_data.nombre"] = data["cliente_nombre"]
    if data.get("cliente_rut"):
        update_fields["client_data.rut"] = data["cliente_rut"]
    if data.get("email"):
        update_fields["client_data.email"] = data["email"]
    if data.get("cliente_direccion") is not None:
        update_fields["client_data.direccion"] = data.get("cliente_direccion", "")
    if data.get("cliente_comuna") is not None:
        update_fields["client_data.comuna"] = data.get("cliente_comuna", "")
    if data.get("phone"):
        update_fields["phone"] = data["phone"]
    if data.get("property_code"):
        update_fields["property_code"] = data["property_code"]
        # Reutilizar el precio ya validado, sin una segunda lectura de cartera.
        if enriched.get("property_comuna"):
            update_fields["property_data.comuna"] = enriched["property_comuna"]
        if enriched.get("property_region"):
            update_fields["property_data.region"] = enriched["property_region"]
        if enriched.get("property_tipo"):
            update_fields["property_data.tipo"] = enriched["property_tipo"]
        if enriched.get("precio"):
            update_fields["property_data.precio"] = enriched["precio"]
        if enriched.get("operacion"):
            update_fields["property_data.operacion"] = enriched["operacion"]

    if not update_fields:
        return {"status": "success", "message": "Sin cambios"}

    # --- Auditoría de Edición ---
    from datetime import datetime, timezone
    update_fields["updated_by"] = username
    update_fields["updated_at"] = datetime.now(timezone.utc)
    
    edit_record = {
        "updated_by": username,
        "updated_at": datetime.now(timezone.utc),
        "changes": {k: v for k, v in update_fields.items() if k not in ["updated_by", "updated_at"]}
    }

    await adb["visitas"].update_one(
        {"visita_code": visita_code},
        {
            "$set": update_fields,
            "$push": {"edit_history": edit_record}
        }
    )

    # Regenerar el PDF original en background después de editar
    contract_updated = await adb["visitas"].find_one({"visita_code": visita_code})
    if contract_updated:
        exec_data = contract_updated.get("executive_data", {})
        prop_data = contract_updated.get("property_data", {})
        data_payload = {
            "visita_code": visita_code,
            "property_code": contract_updated.get("property_code", ""),
            "phone": contract_updated.get("phone", ""),
            "cliente_nombre": contract_updated.get("client_data", {}).get("nombre", ""),
            "cliente_rut": contract_updated.get("client_data", {}).get("rut", ""),
            "email": contract_updated.get("client_data", {}).get("email", ""),
            "cliente_direccion": contract_updated.get("client_data", {}).get("direccion", ""),
            "cliente_comuna": contract_updated.get("client_data", {}).get("comuna", ""),
            # Datos de propiedad desde property_data (subdocumento en MongoDB)
            "property_comuna": prop_data.get("comuna", ""),
            "property_region": prop_data.get("region", ""),
            "property_tipo": prop_data.get("tipo", ""),
            "precio": prop_data.get("precio", ""),
            "operacion": prop_data.get("operacion", ""),
            # Datos del ejecutivo
            "ejecutivo_nombre": exec_data.get("nombre", ""),
            "ejecutivo_email": exec_data.get("email", ""),
            "ejecutivo_telefono": exec_data.get("phone") or exec_data.get("telefono", ""),
        }
        try:
            pdf_bytes = await _run_blocking(PDFGenerator.generate_original_contract, data_payload)
            perm_dir = BASE_DIR / "visitas_pdf"
            perm_dir.mkdir(parents=True, exist_ok=True)
            perm_path = perm_dir / f"{visita_code}_original.pdf"
            with open(perm_path, "wb") as f:
                f.write(pdf_bytes)
            # También actualizar el tmp para mantener consistencia entre rutas
            tmp_dir_upd = BASE_DIR / "tmp" / "visitas" / visita_code
            tmp_dir_upd.mkdir(parents=True, exist_ok=True)
            try:
                with open(tmp_dir_upd / "orden de visita_original.pdf", "wb") as f:
                    f.write(pdf_bytes)
            except Exception as tmp_err:
                logger.warning(f"[UPDATE] No se pudo actualizar tmp PDF para {visita_code}: {tmp_err}")
            orig_hash = SecurityContracts.hash_document(pdf_bytes)
            await adb["visitas"].update_one(
                {"visita_code": visita_code},
                {"$set": {"security.original_hash": orig_hash, "security.original_pdf_path": str(perm_path)}}
            )
        except Exception as e:
            logger.warning(f"[UPDATE] No se pudo regenerar PDF para {visita_code}: {e}")

    return {"status": "success", "message": "Orden de visita actualizada correctamente"}

@router.post("/api/{visita_code}/send")
async def send_contract(visita_code: str, request: Request):
    """Genera token y envía por WhatsApp"""
    from chatbot.storage import get_async_db
    adb = get_async_db()
    username, user_role = await _get_request_user(adb, request)
    contract = await adb["visitas"].find_one({"visita_code": visita_code})
    if not contract:
        raise HTTPException(status_code=404, detail="Orden de Visita no encontrado")
    # Una aceptación registrada no se puede degradar a 'sent'.
    if contract.get("security", {}).get("token_used") or contract.get("status") in ("signature_finalizing", "signature_processing_failed", "signed"):
        raise HTTPException(status_code=409, detail="Aceptación ya registrada; no es posible reenviar una orden para nueva firma")
    # Después del primer envío, solo supervisor/admin puede reenviar
    if contract.get("status") in ["sent", "opened", "otp_requested", "otp_verified", "signed", "accepted"]:
        if user_role not in ["supervisor", "admin"]:
            raise HTTPException(status_code=403, detail="Solo supervisor/admin puede reenviar orden de visitas ya enviados.")
        
    # Reusar token si aún es válido y asegurar la nueva ventana de 120 horas.
    if contract.get("security", {}).get("token") and not contract["security"]["token_used"]:
        expiry = contract["security"]["token_expiry"]
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        if now < expiry:
            token = contract["security"]["token"]
            expiry = max(expiry, now + timedelta(hours=DOCUMENT_LINK_VALIDITY_HOURS))
        else:
            token = str(uuid.uuid4()).replace("-", "")
            expiry = now + timedelta(hours=DOCUMENT_LINK_VALIDITY_HOURS)
    else:
        token = str(uuid.uuid4()).replace("-", "")
        expiry = datetime.now(timezone.utc) + timedelta(hours=DOCUMENT_LINK_VALIDITY_HOURS)
    
    server_timestamp = SecurityContracts.generate_server_timestamp()
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    
    # Enviar WhatsApp
    phone = contract.get("phone", "")
    # Usar la base_url de la request actual para que funcione localmente o en prod
    base_url = str(request.base_url).rstrip('/')
    link = f"{base_url}/visitas/view/{token}"
    
    nombre = contract.get('client_data', {}).get('nombre', contract.get('cliente_nombre', ''))
    direccion = contract.get('property_data', {}).get('direccion', contract.get('propiedad_direccion', ''))
    
    property_code_display = contract.get("property_code", "")
    mensaje = f"""Hola {nombre} 👋

Para coordinar la visita de la propiedad:
https://www.procasa.cl/{property_code_display}

Necesitamos que revise y firme digitalmente la Orden de Visita.

🔒 Este enlace es personal, confidencial e intransferible. Al ingresar y firmar el documento, usted confirma ser el titular de este número telefónico y acepta las condiciones asociadas a la visita.

La firma electrónica utilizada en este proceso se encuentra respaldada por la Ley N° 19.799 sobre Documentos y Firma Electrónica.

👉 Revise y firme aquí:
{link}"""
    
    from chatbot.document_executive_delivery import send_document_invitation
    return await send_document_invitation(
        adb, collection="visitas", document=contract, username=username,
        phone=phone, message=mensaje, token=token, expiry=expiry,
        action="visita_sent", server_timestamp=server_timestamp, ip=ip, ua=ua,
    )


@router.get("/api/statuses")
async def visitas_statuses(request: Request):
    from chatbot.storage import get_async_db
    adb = get_async_db()
    username, user_role = await _get_request_user(adb, request)
    if user_role in ["supervisor", "admin"]:
        query = {"status": {"$ne": "deleted"}}
    else:
        query = {"status": {"$ne": "deleted"}, "created_by": username}
    rows = await adb["visitas"].find(
        query, {"visita_code": 1, "status": 1, "security": 1}
    ).to_list(length=300)
    rows.extend(await _pilot_dashboard_rows(adb, username, projection={"visita_code": 1, "status": 1, "security": 1}))
    return {"items": [{
        "visita_code": r.get("visita_code"),
        "status": r.get("status", "created"),
        "signature_complete": _signature_evidence_complete(r),
    } for r in rows]}

def ensure_document_valid(contract: dict):
    """Verifica la expiración real del documento (120 horas) en todos los endpoints"""
    now = datetime.now(timezone.utc)
    token_expiry = contract["security"].get("token_expiry")
    if token_expiry:
        if token_expiry.tzinfo is None:
            token_expiry = token_expiry.replace(tzinfo=timezone.utc)
        if now > token_expiry:
            raise HTTPException(status_code=410, detail="DOCUMENT_EXPIRED")


def active_token_query(token: str) -> dict:
    """Commercial and QA signing tokens never share a document collection."""
    from chatbot.visit_pilot_effects import token_filter
    return token_filter(token)

@router.get("/view/{token}", response_class=HTMLResponse)
async def view_visita_public(token: str, request: Request):
    """Vista pública para el cliente"""
    db = get_db()
    contract = await _db_call(_visit_docs(db, token=token).find_one, active_token_query(token))
    
    if not contract:
        return HTMLResponse("<h1>Enlace inválido o expirado.</h1>", status_code=404)
        
    is_signed = contract["security"].get("token_used", False)
    document_finalized = _signature_evidence_complete(contract)
    
    # Solo expira a las 120h si NO está firmado. Si ya se firmó, el acceso es permanente.
    if not is_signed:
        try:
            ensure_document_valid(contract)
        except HTTPException:
            return HTMLResponse("<h1>Enlace inválido o expirado.</h1>", status_code=404)
    logger.info(f"[METRIC] visitas_started: {contract['visita_code']}")
        
    # Registrar acceso
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    server_timestamp = SecurityContracts.generate_server_timestamp()
    
    update_query = {
        "$push": {
            "access_logs": {"ip": ip, "user_agent": ua, "timestamp": server_timestamp},
            "timeline": {
                "action": "link_opened",
                "server_timestamp": server_timestamp,
                "ip": ip,
                "user_agent": ua
            }
        }
    }
    update_filter = {"visita_code": contract["visita_code"]}
    if not is_signed and contract.get("status") not in ["signed", "accepted"]:
        update_query["$set"] = {"status": "opened"}
        # La condición en MongoDB evita degradar una firma si esta ocurre
        # entre el find_one() y el update_one().
        update_filter.update({
            "status": {"$nin": ["signed", "accepted"]},
            "security.token_used": {"$ne": True},
        })

    await _db_call(
        _visit_docs(db, token=token).update_one,
        update_filter,
        update_query,
    )
    
    # Obtener token_expiry exacto en America/Santiago para evitar el bug de las 27 horas
    expiry = contract["security"].get("token_expiry")
    token_expiry_iso = ""
    if expiry:
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        import pytz
        chile_tz = pytz.timezone('America/Santiago')
        expiry_chile = expiry.astimezone(chile_tz)
        token_expiry_iso = expiry_chile.isoformat()
        
    return templates.TemplateResponse(request, "visita_view.html", {
        "request": request,
        "contract": contract,
        "token": token,
        "token_expiry_iso": token_expiry_iso,
        "is_signed": is_signed,
        "document_finalized": document_finalized
    })

@router.post("/api/{token}/validate-rut")
async def validate_rut(token: str, request: Request):
    """Valida el RUT contra el orden de visita antes de solicitar el OTP (sin enviarlo)"""
    data = await request.json()
    rut_ingresado = data.get("rut", "").strip()
    
    db = get_db()
    contract = await _db_call(_visit_docs(db, token=token).find_one, active_token_query(token))
    if not contract:
        raise HTTPException(status_code=403, detail="DOCUMENT_EXPIRED")
        
    visita_rut = contract.get("client_data", {}).get("rut", "").strip()
    if not visita_rut:
        visita_rut = contract.get("cliente_rut", "").strip()

    if visita_rut:
        rut_clean = ''.join(filter(str.isalnum, rut_ingresado)).upper()
        visita_rut_clean = ''.join(filter(str.isalnum, visita_rut)).upper()
        if visita_rut_clean != rut_clean:
            raise HTTPException(status_code=400, detail="RUT no coincide con el registrado.")
        
    return {"status": "ok"}

@router.post("/api/{token}/request-otp")
async def request_otp(token: str, request: Request, background_tasks: BackgroundTasks):
    """Genera OTP y lo env\u00eda por WA en background"""
    t_otp_start = time.time()
    data = await request.json()
    rut_ingresado = data.get("rut", "").strip()
    
    ip = get_client_ip(request)
    check_rate_limit(ip, otp_rate_limit, 3, window_seconds=10)
    
    from chatbot.storage import get_async_db
    adb = get_async_db()
    contract = await _visit_docs(adb, token=token).find_one(active_token_query(token))
    if not contract:
        raise HTTPException(status_code=404, detail="Token inv\u00e1lido")
        
    ensure_document_valid(contract)
    
    if contract.get("status") == "signed" or contract["security"].get("token_used"):
        return JSONResponse(status_code=200, content={"status": "already_signed"})
        
    now = datetime.now(timezone.utc)
    blocked_until = contract["security"].get("blocked_until")
    if blocked_until:
        if blocked_until.tzinfo is None:
            blocked_until = blocked_until.replace(tzinfo=timezone.utc)
        if now < blocked_until:
            wait_seconds = int((blocked_until - now).total_seconds())
            raise HTTPException(status_code=429, detail=f"El sistema est\u00e1 bloqueado temporalmente. Por favor espera {wait_seconds} segundos.")
            
    visita_rut = contract.get("client_data", {}).get("rut", "").strip()
    if not visita_rut:
        visita_rut = contract.get("cliente_rut", "").strip()

    if visita_rut:
        rut_clean = ''.join(filter(str.isalnum, rut_ingresado)).upper()
        visita_rut_clean = ''.join(filter(str.isalnum, visita_rut)).upper()
        if visita_rut_clean != rut_clean:
            raise HTTPException(status_code=400, detail="RUT no coincide con el registrado.")
    # Rate limiting: bloquear si se solicit\u00f3 OTP hace menos de 30 segundos
    now = datetime.now(timezone.utc)
    last_request = contract["security"].get("last_otp_request")
    otp_expiry = contract["security"].get("otp_expiry")
    
    if otp_expiry and otp_expiry.tzinfo is None:
        otp_expiry = otp_expiry.replace(tzinfo=timezone.utc)
        
    if otp_expiry and now > otp_expiry:
        # El OTP anterior expir\u00f3, permitimos solicitar uno nuevo inmediatamente y limpiamos el IP limit
        with rate_limit_lock:
            if ip in otp_rate_limit:
                otp_rate_limit[ip] = []
    elif last_request:
        if last_request.tzinfo is None:
            last_request = last_request.replace(tzinfo=timezone.utc)
        seconds_elapsed = (now - last_request).total_seconds()
        if seconds_elapsed < 10:
            raise HTTPException(status_code=429, detail="Espera unos segundos antes de solicitar un nuevo c\u00f3digo.")

    otp = SecurityContracts.generate_otp(4)
    otp_expiry = now + timedelta(minutes=5)
    
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    server_timestamp = SecurityContracts.generate_server_timestamp()
    
    otp_guard = {"visita_code": contract["visita_code"]}
    if contract.get("pilot_test"):
        otp_guard.update({"security.last_otp_request": contract["security"].get("last_otp_request"),
                          "security.token_used": {"$ne": True}})
    otp_write = await _visit_docs(adb, token=token).update_one(
        otp_guard,
        {
            "$set": {
                "status": "otp_requested",
                "security.otp": otp,
                "security.otp_expiry": otp_expiry,
                "security.otp_attempts": 0,
                "security.last_otp_request": now,
                "security.blocked_until": None
            },
            "$push": {
                "timeline": {
                    "$each": [
                        {
                            "action": "rut_confirmed",
                            "server_timestamp": server_timestamp,
                            "ip": ip,
                            "user_agent": ua
                        },
                        {
                            "action": "otp_requested",
                            "server_timestamp": server_timestamp,
                            "ip": ip,
                            "user_agent": ua
                        }
                    ]
                }
            }
        }
    )
    
    if contract.get("pilot_test") and otp_write.modified_count != 1:
        raise HTTPException(429, "Ya existe una solicitud de código en curso")

    mensaje = f"""Código de verificación: *{otp}*

⏳ Válido por 5 minutos.
🔒 No compartas este código con nadie."""
    
    if contract.get("pilot_test"):
        try:
            await _visit_docs(adb, token=token).update_one(
                {"visita_code": contract["visita_code"]},
                {"$push": {"messages": {
                    "phone": contract["phone"],
                    "message_content": "Código de verificación enviado (contenido protegido)" if contract.get("pilot_test") else mensaje,
                    "message_type": "otp_sent",
                    "timestamp_utc": datetime.now(timezone.utc)
                }}}
            )
        except Exception as e:
            logger.error(f"[MSG_LOG] Error guardando mensaje OTP: {e}")

    # Enviar WhatsApp en background
    async def send_wa_bg_task(phone, msg, c_code):
        try:
            if contract.get("pilot_test"):
                from chatbot.visit_pilot_effects import document_scope, _contact_isolated
                if not document_scope(contract) or phone != contract["phone"]:
                    raise RuntimeError("pilot_recipient_scope_changed")
                if not await _run_blocking(_contact_isolated, get_db(), phone):
                    raise RuntimeError("pilot_recipient_not_isolated")
                msg = "[PILOTO PROCASA] " + msg
            if contract.get("pilot_test"):
                await send_whatsapp_circuit_breaker(phone, msg)
            else:
                from chatbot.document_executive_delivery import send_document_lifecycle
                result = await run_in_threadpool(send_document_lifecycle, get_db(), "visitas",
                                                  contract["_id"], phone, msg, "otp", generation=now)
                if result not in ("accepted", "not_claimed", "superseded"):
                    raise RuntimeError("document_otp_" + result)
        except Exception as e:
            logger.error(f"[OTP_FAILED] Error enviando WhatsApp al {phone}: {e}")
            from chatbot.storage import get_async_db
            local_adb = get_async_db()
            await _visit_docs(local_adb, code=c_code).update_one(
                {"visita_code": c_code},
                {"$push": {"timeline": {"action": "otp_delivery_failed", "server_timestamp": server_timestamp, "ip": ip, "user_agent": ua, "error": str(e)}}}
            )

    background_tasks.add_task(send_wa_bg_task, contract["phone"], mensaje, contract["visita_code"])
    
    t_otp_elapsed = time.time() - t_otp_start
    logger.info(f"[TIMING] request_otp: visita_code={contract['visita_code']} response_time={t_otp_elapsed:.3f}s")
    return {"status": "ok"}

@router.post("/api/{token}/verify-otp")
async def verify_otp(token: str, request: Request):
    data = await request.json()
    otp_ingresado = data.get("otp", "").strip()
    
    ip = get_client_ip(request)
    check_rate_limit(ip, verify_rate_limit, 10, window_seconds=60)
    
    db = get_db()
    contract = await _db_call(_visit_docs(db, token=token).find_one, active_token_query(token))
    if not contract:
        raise HTTPException(status_code=404)
        
    ensure_document_valid(contract)
    
    if contract.get("status") == "signed" or contract["security"].get("token_used"):
        return JSONResponse(status_code=200, content={"status": "already_signed"})
        
    if contract.get("status") == "otp_verified":
        return {"status": "ok"}
        
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    server_timestamp = SecurityContracts.generate_server_timestamp()
    
    # Check blocks
    now = datetime.now(timezone.utc)
    blocked_until = contract["security"].get("blocked_until")
    if blocked_until:
        if blocked_until.tzinfo is None:
            blocked_until = blocked_until.replace(tzinfo=timezone.utc)
        if now < blocked_until:
            wait_seconds = int((blocked_until - now).total_seconds())
            raise HTTPException(status_code=429, detail=f"OTP_BLOCKED|{wait_seconds}")
            
    # Check attempts
    attempts = contract["security"].get("otp_attempts", 0)
        
    # Check expiry
    expiry = contract["security"]["otp_expiry"]
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    if now > expiry:
        logger.info(f"[USER_RETURNED_TO_STEP2] visita_code={contract['visita_code']} reason=OTP_EXPIRED timestamp={now}")
        raise HTTPException(status_code=400, detail="OTP_EXPIRED")
        
    # Validate
    if otp_ingresado != contract["security"]["otp"]:
        attempts += 1
        update_doc = {
            "$set": {"security.otp_attempts": attempts},
            "$push": {"timeline": {"action": "otp_failed_attempt", "server_timestamp": server_timestamp, "ip": ip, "user_agent": ua, "details": "OTP incorrecto"}}
        }
        
        if attempts >= 5:
            blocked_until_new = now + timedelta(seconds=60)
            update_doc["$set"]["security.blocked_until"] = blocked_until_new
            update_doc["$push"]["timeline"] = {"action": "otp_blocked_max_attempts", "server_timestamp": server_timestamp, "ip": ip, "user_agent": ua}
            await _db_call(_visit_docs(db, token=token).update_one, {"visita_code": contract["visita_code"]}, update_doc)
            raise HTTPException(status_code=429, detail="OTP_BLOCKED|60")
        else:
            await _db_call(_visit_docs(db, token=token).update_one, {"visita_code": contract["visita_code"]}, update_doc)
            remaining = 5 - attempts
            raise HTTPException(status_code=400, detail=f"OTP_INVALID|{remaining}")
        
    # Success
    await _db_call(
        _visit_docs(db, token=token).update_one,
        {"visita_code": contract["visita_code"]},
        {
            "$set": {"status": "otp_verified", "security.otp": None}, # Invalidate OTP
            "$push": {"timeline": {"action": "otp_verified", "server_timestamp": server_timestamp, "ip": ip, "user_agent": ua}}
        }
    )
    return {"status": "ok"}

@router.post("/api/{token}/accept_terms")
async def accept_terms(token: str, request: Request):
    db = get_db()
    contract = await _db_call(_visit_docs(db, token=token).find_one, active_token_query(token))
    if not contract: return {"status": "error"}
    
    ip = get_client_ip(request)
    ua = request.headers.get("user-agent", "")
    server_timestamp = SecurityContracts.generate_server_timestamp()
    
    data = await request.json()
    checkbox_state = data.get("accepted", False)
    
    await _db_call(
        _visit_docs(db, token=token).update_one,
        {"visita_code": contract["visita_code"]},
        {"$push": {"timeline": {
            "action": "terms_accepted", 
            "server_timestamp": server_timestamp, 
            "ip": ip, 
            "user_agent": ua,
            "checkbox_state": checkbox_state
        }}}
    )
    return {"status": "ok"}

def _signature_evidence_complete(contract: dict) -> bool:
    """Firma completa exige PDF archivado y tres evidencias SHA-256 no vacías."""
    security = contract.get("security") or {}
    return (
        contract.get("status") == "signed"
        and bool(security.get("signed_pdf_drive_id"))
        and all(
            isinstance(security.get(field), str)
            and re.fullmatch(r"[0-9a-fA-F]{64}", security[field])
            for field in ("original_hash", "signed_hash", "timeline_hash", "server_hmac")
        )
    )


@router.post("/api/{token}/accept", dependencies=[Depends(signature_concurrency)])
async def accept_contract(token: str, request: Request, background_tasks: BackgroundTasks):
    import shutil
    db = get_db()
    contract = await _db_call(_visit_docs(db, token=token).find_one, active_token_query(token))
    if not contract:
        logger.error(f"[SERVER_ERROR] Token inválido intentado para {token}")
        raise HTTPException(status_code=403, detail="Token inválido")

    ensure_document_valid(contract)

    # Una aceptación OTP ya registrada nunca vuelve a solicitarse al cliente.
    if contract.get("status") == "signed" or contract["security"].get("token_used"):
        if _signature_evidence_complete(contract):
            return JSONResponse(status_code=200, content={"status": "already_signed", "visita_code": contract["visita_code"]})
        return JSONResponse(status_code=202, content={
            "status": "acceptance_recorded_pending_document",
            "visita_code": contract["visita_code"],
        })

    if contract["status"] != "otp_verified":
        raise HTTPException(status_code=403, detail="Orden de Visita no válido para aceptación")

    # Timeout de sesión de firma (15 min desde OTP)
    # La expiración de sesión NO invalida el documento (vigencia 120h)
    # Solo lanza el error para que frontend vuelva a Paso 2
    SIGNATURE_TIMEOUT_MINUTES = 15
    otp_expiry = contract["security"].get("otp_expiry")
    if otp_expiry:
        if otp_expiry.tzinfo is None:
            otp_expiry = otp_expiry.replace(tzinfo=timezone.utc)
        session_deadline = otp_expiry + timedelta(minutes=SIGNATURE_TIMEOUT_MINUTES)
        if datetime.now(timezone.utc) > session_deadline:
            logger.error(f"[DOCUMENT_EXPIRED] visita_code={contract['visita_code']} reason=SIGNATURE_SESSION_EXPIRED timestamp={datetime.now(timezone.utc)}")
            raise HTTPException(status_code=400, detail="SIGNATURE_SESSION_EXPIRED")
        
    try:
        data = await request.json()
        read_time = data.get("read_time_seconds", 0)
        scrolled_to_bottom = data.get("scrolled_to_bottom", False)
        read_method = data.get("read_method", "scroll")
    except:
        read_time = 0
        scrolled_to_bottom = False
        read_method = "scroll"
        
    ip = get_client_ip(request)
    # Geolocalizaci\u00f3n: NO bloqueante \u2014 se pasa al background task
    geo_info = "Localizaci\u00f3n no disponible"  # default; background task actualizar\u00e1 DB
        
    ua = request.headers.get("user-agent", "")
    server_timestamp = SecurityContracts.generate_server_timestamp()
    visita_code = contract["visita_code"]
    t_sign_start = time.time()
    
    timezone_info = "America/Santiago (CLT)"
    
    # 1. Registrar aceptaci\u00f3n
    claim = await _db_call(
        _visit_docs(db, token=token).update_one,
        {
            "visita_code": visita_code,
            "status": "otp_verified",
            "security.token_used": {"$ne": True},
        },
        {
            "$set": {
                "status": "signature_finalizing",
                "security.token_used": True,
                "security.signature_timestamp": datetime.now(timezone.utc),
                "locked": True
            },
            "$push": {"timeline": {
                "action": "accepted", 
                "server_timestamp": server_timestamp, 
                "ip": ip, 
                "geo_location": geo_info,
                "timezone": timezone_info,
                "user_agent": ua,
                "read_time_seconds": read_time,
                "scrolled_to_bottom": scrolled_to_bottom,
                "read_method": read_method
            }}
        }
    )
    
    if claim.modified_count != 1:
        return JSONResponse(status_code=202, content={
            "status": "acceptance_recorded_pending_document",
            "visita_code": visita_code,
        })

    logger.info(f"[METRIC] visitas_acceptance_recorded: {visita_code}")
    
    # Refrescar documento para tener el timeline completo
    contract = await _db_call(_visit_docs(db, token=token).find_one, {"visita_code": visita_code})
    timeline = contract.get("timeline") or []  # Fix: guard against NoneType
    
    # 2. Generar Firma HMAC del Servidor y Hash del Timeline
    timeline_hash = SecurityContracts.hash_timeline(timeline)
    tmp_dir = BASE_DIR / "tmp" / "visitas" / visita_code
    try:
        # El PDF debe corresponder exactamente al original enviado al firmante.
        security = contract.get("security", {})
        original_bytes = None
        document_drive = gdrive_sync
        if contract.get("pilot_test"):
            from chatbot.visit_pilot_effects import drive_for_document
            document_drive = await run_in_threadpool(drive_for_document, contract)
        original_drive_id = security.get("original_pdf_drive_id")
        if original_drive_id:
            original_bytes = await run_in_threadpool(document_drive.download_file, original_drive_id)
        if not original_bytes:
            for original_path in (
                security.get("original_pdf_path"),
                str(BASE_DIR / "visitas_pdf" / f"{visita_code}_original.pdf"),
            ):
                if original_path and os.path.isfile(original_path):
                    with open(original_path, "rb") as original_file:
                        original_bytes = original_file.read()
                    break
        expected_original_hash = security.get("original_hash")
        if not original_bytes or not expected_original_hash:
            raise RuntimeError("PDF original archivado no disponible o sin hash")
        original_hash = SecurityContracts.hash_document(original_bytes)
        if not hmac.compare_digest(original_hash, expected_original_hash):
            raise RuntimeError("El PDF original difiere del documento aceptado")
        secret_key = getattr(Config, "SECRET_KEY", "")
        if not secret_key or secret_key == "default_secret":
            raise RuntimeError("SECRET_KEY de firma documental no configurada")
        server_hmac = SecurityContracts.generate_server_hmac(visita_code, original_hash, server_timestamp, secret_key)
        base_url = str(request.base_url).rstrip('/')
        verify_token = str(uuid.uuid4()).replace("-", "")
        verify_url = f"{base_url}/visitas/verify/{visita_code}"
        if contract.get("pilot_test"):
            from chatbot.visit_automation_messages import BASE_URL as PILOT_BASE_URL
            verify_url = f"{PILOT_BASE_URL}/visitas/verify/{visita_code}?token={token}"

        transaction_uuid = str(uuid.uuid4())
        evidence_data = {
            "visita_code": transaction_uuid,
            "contract_code": visita_code,
            "verify_token": verify_token,
            "server_timestamp": server_timestamp,
            "ip": ip,
            "geo_info": geo_info,
            "timezone": timezone_info,
            "user_agent": ua,
            "original_hash": original_hash,
            "server_hmac": server_hmac,
            "timeline_hash": timeline_hash,
            "read_time_seconds": read_time,
            "scrolled_to_bottom": "Sí" if scrolled_to_bottom else "No",
            "read_method": read_method
        }

        # 3. Generar PDF Firmado Completo
        signed_pdf_bytes = await run_in_threadpool(PDFGenerator.generate_signed_contract, original_bytes, contract, evidence_data, verify_url)
        signed_hash = SecurityContracts.hash_document(signed_pdf_bytes)

        # Guardar archivos en tmp (para subida a drive)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        with open(tmp_dir / "orden de visita_firmado.pdf", "wb") as f:
            f.write(signed_pdf_bytes)
            
        # Guardar localmente permanente como respaldo por si Drive no funciona
        perm_dir = BASE_DIR / "visitas_pdf"
        perm_dir.mkdir(parents=True, exist_ok=True)
        local_pdf_path = perm_dir / f"{visita_code}_firmado.pdf"
        with open(local_pdf_path, "wb") as f:
            f.write(signed_pdf_bytes)

        import json
        with open(tmp_dir / "hash.txt", "w") as f:
            f.write(f"Original Hash: {original_hash}\nSigned Hash: {signed_hash}\nTimeline Hash: {timeline_hash}\nHMAC: {server_hmac}")
        with open(tmp_dir / "timeline.json", "w") as f:
            json.dump(timeline, f, indent=4)

        # Archivar el PDF firmado ANTES de declarar éxito.
        folder_id = security.get("gdrive_folder_id")
        if not folder_id or folder_id == "mock_folder_id":
            raise RuntimeError("Expediente Drive no disponible")
        signed_drive_id = await run_in_threadpool(
            document_drive.upload_file, folder_id,
            "orden de visita_firmado.pdf", signed_pdf_bytes, "application/pdf"
        )
        if not signed_drive_id or signed_drive_id == "mock_file_id":
            raise RuntimeError("No se pudo archivar el PDF firmado en Drive")
        if contract.get("pilot_test"):
            archived_signed = await run_in_threadpool(document_drive.download_file, signed_drive_id)
            if not archived_signed or not hmac.compare_digest(SecurityContracts.hash_document(archived_signed), signed_hash):
                raise RuntimeError("pilot_signed_archive_hash_mismatch")

        # 5. Confirmar estado firmado y guardar evidencia final.
        await _db_call(
            _visit_docs(db, token=token).update_one,
            {"visita_code": visita_code},
            {"$set": {
                "status": "signed",
                "security.original_hash": original_hash,
                "security.signed_hash": signed_hash,
                "security.server_hmac": server_hmac,
                "security.hmac_timestamp": server_timestamp,
                "security.signature_finalized_at": datetime.now(timezone.utc),
                "security.signed_pdf_drive_id": signed_drive_id,
                "security.timeline_hash": timeline_hash,
                "security.signed_pdf_path": str(local_pdf_path),
                "security.verify_token": verify_token,
                "security.transaction_uuid": transaction_uuid
            }}
        )

        # TSA mock
        tsa_response = f"TSA_MOCK_{datetime.now(timezone.utc).timestamp()}_SIGNED"
        await _db_call(_visit_docs(db, token=token).update_one, {"visita_code": visita_code}, {"$set": {"security.tsa_stamp": tsa_response}})

        # 6. Generar Informe Legal y Subida a Google Drive en Background
        def finalize_bg_task(c_code, c_doc, e_data, t_line, s_pdf_bytes, o_hash, s_hash, t_hash, s_hmac):
            try:
                # Import din\u00e1mico
                from services.pdf_generator_visitas import PDFGeneratorVisitas as PDFGenerator
                l_report_bytes = PDFGenerator.generate_legal_report(c_doc, e_data, t_line)
                
                t_dir = BASE_DIR / "tmp" / "visitas" / c_code
                t_dir.mkdir(parents=True, exist_ok=True)
                with open(t_dir / "informe_legal.pdf", "wb") as f:
                    f.write(l_report_bytes)
                    
                upload_to_gdrive_bg(
                    c_code,
                    {
                        "informe_legal.pdf": l_report_bytes,
                        "hash.txt": f"Original Hash: {o_hash}\nSigned Hash: {s_hash}\nTimeline Hash: {t_hash}\nHMAC: {s_hmac}".encode(),
                    }
                )
            except Exception as e:
                logger.error(f"[BG TASK] Error finalizando orden de visita {c_code}: {e}")

        background_tasks.add_task(
            finalize_bg_task,
            visita_code, contract, evidence_data, timeline, 
            signed_pdf_bytes, original_hash, signed_hash, timeline_hash, server_hmac
        )

        # 7. Notificar al Cliente y enviar email — BACKGROUND (no bloquear respuesta)
        client_email = contract.get("client_data", {}).get("email", contract.get("email", ""))
        background_tasks.add_task(
            notify_client_bg,
            visita_code,
            contract.get("phone", ""),
            client_email,
            contract.get("client_data", {}).get("nombre", ""),
            signed_pdf_bytes,
            contract.get("property_code", "")
        )

        t_sign_elapsed = time.time() - t_sign_start
        logger.info(
            f"[TIMING] accept_contract: visita_code={visita_code} "
            f"response_time={t_sign_elapsed:.3f}s ip={ip} timestamp={server_timestamp}"
        )
        logger.info(
            f"[CONTRACT_SIGNED] visita_code={visita_code} "
            f"rut={contract.get('client_data', {}).get('rut', 'N/A')} "
            f"ip={ip} timestamp={server_timestamp} "
            f"read_time={read_time}s scrolled={scrolled_to_bottom}"
        )

        return {"status": "ok", "visita_code": visita_code}

    except Exception:
        logger.exception("[SIGN] Falló finalización de orden %s; se conserva aceptación OTP", visita_code)
        await _db_call(
            _visit_docs(db, token=token).update_one,
            {"visita_code": visita_code, "status": "signature_finalizing"},
            {"$set": {"status": "signature_processing_failed"}}
        )
        raise HTTPException(status_code=500, detail="Aceptación registrada; documento pendiente de finalización administrativa")

    finally:
        # Limpieza del directorio temporal (siempre, incluso en caso de error)
        # Los archivos ya fueron subidos a GDrive y enviados por email antes de llegar aquí
        shutil.rmtree(tmp_dir, ignore_errors=True)
    
@router.post("/api/{visita_code}/repair-signature")
async def repair_incomplete_visit_signature(visita_code: str, request: Request, background_tasks: BackgroundTasks):
    """Finalizar un PDF fallido sin repetir el consentimiento del cliente.

    Operación administrativa auditada. Solo usa PDF archivado cuyo SHA-256
    coincide con el original, y OTP + aceptación registrados anteriormente.
    La fecha de aceptación permanece intacta; se registra la recuperación real.
    """
    from chatbot.storage import get_async_db
    adb = get_async_db()
    operator, role = await _get_request_user(adb, request)
    if not operator or role not in ("admin", "supervisor"):
        raise HTTPException(status_code=403, detail="Reparación reservada a administración")

    db = get_db()
    contract = await _db_call(db["visitas"].find_one, {"visita_code": visita_code})
    if not contract or contract.get("status") == "deleted":
        raise HTTPException(status_code=404, detail="Orden no encontrada")
    if _signature_evidence_complete(contract):
        return {"status": "already_finalized", "visita_code": visita_code}

    security = contract.get("security") or {}
    timeline = contract.get("timeline") or []
    otp_verified = any(e.get("action") == "otp_verified" for e in timeline)
    accepted_index = next((i for i, e in enumerate(timeline) if e.get("action") == "accepted"), None)
    if not security.get("token_used") or not otp_verified or accepted_index is None:
        raise HTTPException(status_code=409, detail="No existe evidencia suficiente de OTP y aceptación")
    accepted_event = timeline[accepted_index]
    accepted_timestamp = accepted_event.get("server_timestamp")
    if not accepted_timestamp:
        raise HTTPException(status_code=409, detail="Falta la fecha original de aceptación")

    original_id = security.get("original_pdf_drive_id")
    expected_original_hash = security.get("original_hash")
    folder_id = security.get("gdrive_folder_id")
    if not original_id or not expected_original_hash or not folder_id:
        raise HTTPException(status_code=409, detail="No existe original archivado verificable")
    original_bytes = await run_in_threadpool(gdrive_sync.download_file, original_id)
    if not original_bytes:
        raise HTTPException(status_code=503, detail="No fue posible recuperar el PDF original de Drive")
    original_hash = SecurityContracts.hash_document(original_bytes)
    if not hmac.compare_digest(original_hash, expected_original_hash):
        raise HTTPException(status_code=409, detail="El original archivado no coincide con su hash")

    secret = getattr(Config, "SECRET_KEY", "")
    if not secret or secret == "default_secret":
        raise HTTPException(status_code=503, detail="Clave de integridad no configurada")
    # Solo eventos existentes al momento de la aceptación; visitas posteriores
    # no deben modificar retroactivamente la evidencia.
    evidence_timeline = timeline[:accepted_index + 1]
    timeline_hash = SecurityContracts.hash_timeline(evidence_timeline)
    server_hmac = SecurityContracts.generate_server_hmac(
        visita_code, original_hash, accepted_timestamp, secret
    )
    transaction_uuid = security.get("transaction_uuid") or str(uuid.uuid4())
    verify_token = security.get("verify_token") or uuid.uuid4().hex
    evidence = {
        "visita_code": transaction_uuid,
        "contract_code": visita_code,
        "verify_token": verify_token,
        "server_timestamp": accepted_timestamp,
        "ip": accepted_event.get("ip", ""),
        "geo_info": accepted_event.get("geo_location", "Localización no disponible"),
        "timezone": accepted_event.get("timezone", "America/Santiago (CLT)"),
        "user_agent": accepted_event.get("user_agent", ""),
        "original_hash": original_hash,
        "server_hmac": server_hmac,
        "timeline_hash": timeline_hash,
        "read_time_seconds": accepted_event.get("read_time_seconds", 0),
        "scrolled_to_bottom": "Sí" if accepted_event.get("scrolled_to_bottom") else "No",
        "read_method": accepted_event.get("read_method", "scroll"),
    }
    base_url = getattr(Config, "CRM_BASE_URL", "").rstrip("/") or str(request.base_url).rstrip("/")
    verify_url = f"{base_url}/visitas/verify/{visita_code}"
    try:
        signed_pdf = await run_in_threadpool(
            PDFGenerator.generate_signed_contract, original_bytes, contract, evidence, verify_url
        )
        signed_hash = SecurityContracts.hash_document(signed_pdf)
        drive_file_id = await run_in_threadpool(
            gdrive_sync.upload_file, folder_id,
            "orden de visita_firmado.pdf", signed_pdf, "application/pdf"
        )
        if not drive_file_id or drive_file_id == "mock_file_id":
            raise RuntimeError("Fallo de archivo del PDF firmado en Google Drive")
    except Exception:
        logger.exception("[VISIT_REPAIR] Falló reparación de %s", visita_code)
        raise HTTPException(status_code=503, detail="No se pudo finalizar el documento")

    repaired_at = datetime.now(timezone.utc)
    update = await _db_call(
        db["visitas"].update_one,
        {
            "visita_code": visita_code,
            "status": {"$in": ["signed", "signature_processing_failed", "signature_finalizing"]},
            "security.token_used": True,
            "security.signed_hash": None,
        },
        {
            "$set": {
                "status": "signed",
                "locked": True,
                "security.signed_hash": signed_hash,
                "security.server_hmac": server_hmac,
                "security.timeline_hash": timeline_hash,
                "security.hmac_timestamp": accepted_timestamp,
                "security.hmac_generated_at": repaired_at,
                "security.signed_pdf_drive_id": drive_file_id,
                "security.transaction_uuid": transaction_uuid,
                "security.verify_token": verify_token,
                "security.signature_finalized_at": repaired_at,
                "security.signature_recovered_at": repaired_at,
            },
            "$push": {"timeline": {
                "action": "signature_document_recovered",
                "server_timestamp": repaired_at.isoformat(),
                "operator": operator,
                "original_acceptance_timestamp": accepted_timestamp,
                "original_hash": original_hash,
                "signed_hash": signed_hash,
            }},
        },
    )
    if update.modified_count != 1:
        raise HTTPException(status_code=409, detail="La orden cambió durante la reparación")

    # Enviar correo solamente después de guardar el archivo firmado válido.
    background_tasks.add_task(
        notify_client_bg, visita_code, contract.get("phone", ""),
        (contract.get("client_data") or {}).get("email", ""),
        (contract.get("client_data") or {}).get("nombre", ""),
        signed_pdf, contract.get("property_code", "")
    )
    logger.info("[VISIT_REPAIR] Reparación documentada y archivada code=%s", visita_code)
    return {"status": "recovered", "visita_code": visita_code, "email_queued": bool((contract.get("client_data") or {}).get("email"))}


def _get_or_create_expedition_folder(db, collection, code_field, code, client_name, property_code):
    """
    Estructura jerárquica de 2 niveles en Drive:
    Carpeta Raíz (Ordenes de Visita) -> [Código Propiedad] -> [Nombre Cliente]
    """
    try:
        doc = db[collection].find_one({code_field: code})
        existing_id = (doc or {}).get("security", {}).get("gdrive_folder_id")
        if existing_id and existing_id != "mock_folder_id":
            return existing_id

        # 1. Obtener o crear carpeta de la PROPIEDAD
        prop_folder_name = sanitize_folder_name(property_code, "Propiedad")
        prop_folder_id = None
        existing_prop = db["gdrive_property_folders"].find_one({"property_code": property_code})
        if existing_prop and existing_prop.get("folder_id"):
            prop_folder_id = existing_prop["folder_id"]
        else:
            prop_folder_id = gdrive_sync.create_folder(prop_folder_name)
            if prop_folder_id and prop_folder_id != "mock_folder_id":
                db["gdrive_property_folders"].update_one(
                    {"property_code": property_code},
                    {"$set": {"folder_id": prop_folder_id}},
                    upsert=True
                )

        if not prop_folder_id or prop_folder_id == "mock_folder_id":
            prop_folder_id = gdrive_sync.parent_folder_id

        # 2. Crear subcarpeta del CLIENTE dentro de la carpeta de la PROPIEDAD
        client_folder_name = sanitize_folder_name(client_name, "Cliente")
        client_folder_id = gdrive_sync.create_subfolder(prop_folder_id, client_folder_name)
        if client_folder_id and client_folder_id != "mock_folder_id":
            db[collection].update_one(
                {code_field: code},
                {"$set": {"security.gdrive_folder_id": client_folder_id}}
            )
            return client_folder_id
        return prop_folder_id
    except Exception as e:
        logger.error(f"[GDRIVE] Error obteniendo/creando carpeta jerárquica {code}: {e}")
    return None


def upload_to_gdrive_bg(visita_code: str, files: dict):
    """Sube archivos a GDrive recibiendo bytes en memoria, sin depender del filesystem."""
    try:
        db = get_db()
        contract = _visit_docs(db, code=visita_code).find_one({"visita_code": visita_code})
        if not contract:
            logger.error(f"[GDRIVE] Orden {visita_code} no encontrada para subir expediente")
            return
        client_name = contract.get("client_data", {}).get("nombre", "")
        property_code = contract.get("property_code", "")
        document_drive = gdrive_sync
        if contract.get("pilot_test"):
            from chatbot.visit_pilot_effects import drive_for_document
            document_drive = drive_for_document(contract)
            folder_id = contract.get("security", {}).get("gdrive_folder_id")
        else:
            folder_id = _get_or_create_expedition_folder(
                db, "visitas", "visita_code", visita_code, client_name, property_code
            )
        if not folder_id:
            logger.error(f"[GDRIVE] Sin carpeta para expediente {visita_code}")
            return
        signed_file_id = None
        for filename, content in files.items():
            if isinstance(content, str):
                content = content.encode()
            mime = "application/pdf" if filename.endswith(".pdf") else "text/plain"
            file_id = document_drive.upload_file(folder_id, filename, content, mime)
            if filename == "orden de visita_firmado.pdf":
                signed_file_id = file_id
        # Guardar el file_id del orden de visita firmado en DB para trazabilidad documental
        if signed_file_id:
            _visit_docs(db, code=visita_code).update_one(
                {"visita_code": visita_code},
                {"$set": {"security.signed_pdf_drive_id": signed_file_id}}
            )
        logger.info(f"[GDRIVE] Expediente {visita_code} subido. signed_pdf_id={signed_file_id}")
    except Exception as e:
        logger.error(f"[GDRIVE] Error subiendo expediente {visita_code}: {e}")

def notify_client_bg(visita_code: str, phone: str, client_email: str, nombre: str, signed_pdf_bytes: bytes, property_code: str = ""):
    """Notificar una firma completa; conservar estado por canal para reintentos."""
    import asyncio
    db = get_db()
    contract = _visit_docs(db, code=visita_code).find_one({"visita_code": visita_code})
    if not contract or not _signature_evidence_complete(contract):
        logger.error("[NOTIFY_BG] Documento no finalizado: %s", visita_code)
        return

    if contract.get("pilot_test"):
        from chatbot.visit_pilot_effects import document_scope, _contact_isolated
        if (not document_scope(contract) or phone != contract.get("phone")
                or client_email != contract.get("client_data", {}).get("email")
                or not _contact_isolated(db, phone)):
            return
    notifications = contract.get("notifications") or {}
    mensaje_conf = """✅ ¡Proceso completado con éxito!

Tu Orden de Visita fue firmada electrónicamente y registrada de forma segura conforme a la Ley N° 19.799.

📄 En breve recibirás una copia del documento firmado en tu correo o medio de contacto registrado."""

    if contract.get("pilot_test"):
        mensaje_conf = "[PILOTO PROCASA] Firma técnica completada. Documento de prueba sin obligaciones comerciales."
    if contract.get("pilot_test"):
        if phone and not notifications.get("whatsapp_sent_at"):
            try:
                loop = asyncio.new_event_loop()
                try:
                    asyncio.set_event_loop(loop)
                    success = loop.run_until_complete(send_whatsapp_message(phone, mensaje_conf))
                finally:
                    loop.close()
                    asyncio.set_event_loop(None)
                if success is False:
                    raise RuntimeError("Proveedor WhatsApp rechazó confirmación")
                now = datetime.now(timezone.utc)
                _visit_docs(db, code=visita_code).update_one(
                    {"visita_code": visita_code},
                    {
                        "$set": {"notifications.whatsapp_sent_at": now},
                        "$push": {"messages": {
                            "phone": phone, "message_content": mensaje_conf,
                            "message_type": "confirmation_sent", "timestamp_utc": now,
                        }},
                    },
                )
            except Exception as exc:
                logger.error("[NOTIFY_BG] WhatsApp error %s: %s", visita_code, exc)

    else:
        if phone and not notifications.get("whatsapp_sent_at"):
            try:
                from chatbot.document_executive_delivery import send_document_lifecycle
                send_document_lifecycle(db, "visitas", contract["_id"], phone, mensaje_conf, "confirmation")
            except Exception as exc:
                logger.error("[NOTIFY_BG] WhatsApp error %s: %s", visita_code, type(exc).__name__)

    if client_email and signed_pdf_bytes and not notifications.get("email_sent_at"):
        send_signed_email_task(visita_code, client_email, nombre, signed_pdf_bytes, property_code)

def send_signed_email_task(visita_code: str, email_to: str, nombre: str, pdf_bytes: bytes, property_code: str = "", cc_email: str = ""):
    """Envía el PDF firmado al cliente. Recibe bytes en memoria, sin depender del filesystem."""
    import smtplib
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.mime.base import MIMEBase
    from email import encoders

    try:
        gmail_user = Config.GMAIL_USER
        gmail_pass = Config.GMAIL_PASSWORD
        if not gmail_user or not gmail_pass:
            logger.warning("[EMAIL] Credenciales Gmail no configuradas, omitiendo envío.")
            return False

        prop_label = property_code if property_code else visita_code
        asunto = f"Orden de Visita Firmada – Propiedad {prop_label} – {nombre}"
        
        db = get_db()
        contract = _visit_docs(db, code=visita_code).find_one({"visita_code": visita_code})
        if visita_code.startswith("VIS-QA-"):
            from chatbot.visit_pilot_effects import document_scope
            if not document_scope(contract) or email_to != contract.get("client_data", {}).get("email"):
                return False
        tipo_raw = contract.get("property_data", {}).get("tipo", "Arriendo") if contract else "Arriendo"
        tipo = tipo_raw.replace(" ", "_")
        pdf_filename = f"Orden_Visita_Autorizacion_{tipo}_{prop_label}_{visita_code}.pdf"
        
        # Destinatarios CC
        cc_recipients = ["jpcaro@procasa.cl", "pgalleguillos@procasa.cl"]
        
        # Buscar el email del ejecutivo que creó el documento para incluirlo en copia
        if contract:
            exec_email = contract.get("executive_data", {}).get("email") or contract.get("ejecutivo_email")
            if exec_email and exec_email.strip():
                cc_recipients.append(exec_email.strip())
                
        if cc_email and cc_email != email_to and cc_email not in cc_recipients:
            cc_recipients.append(cc_email)
            
        if contract and contract.get("pilot_test"):
            cc_recipients = []
            asunto = "[PILOTO PROCASA] Documento de prueba firmado"
        cc_str = ", ".join(cc_recipients)
        all_recipients = [email_to] + cc_recipients

        msg = MIMEMultipart()
        msg["From"] = f"Procasa Sucre <{gmail_user}>"
        msg["To"] = email_to
        msg["Cc"] = cc_str
        msg["Subject"] = asunto

        verify_url_email = f"{Config.CRM_BASE_URL}/visitas/verify/{visita_code}"
        body = f"""Estimado/a {nombre}:

Junto con saludar, adjuntamos la Orden de Visita correspondiente a la propiedad N° {prop_label}, la cual ha sido firmada electrónicamente conforme a la Ley N° 19.799 sobre Documentos y Firma Electrónica.

Detalle del documento:
• Propiedad: {prop_label}
• Código de verificación: {visita_code}

Para validar la autenticidad del documento, puede ingresar al siguiente enlace:
{verify_url_email}

Ante cualquier consulta, quedamos atentos para ayudarle.

Saludos cordiales,
Equipo Procasa Sucre"""

        if contract and contract.get("pilot_test"):
            body = "Adjuntamos el PDF de la prueba técnica de firma. No genera obligaciones comerciales."
        msg.attach(MIMEText(body, "plain", "utf-8"))

        part = MIMEBase("application", "octet-stream")
        part.set_payload(pdf_bytes)
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", f'attachment; filename="{pdf_filename}"')
        msg.attach(part)

        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(gmail_user, gmail_pass)
            server.sendmail(gmail_user, all_recipients, msg.as_string())

        logger.info(f"[EMAIL] PDF firmado enviado a {email_to} (CC: {cc_str}) para orden de visita {visita_code}")

        db = get_db()
        _visit_docs(db, code=visita_code).update_one(
            {"visita_code": visita_code},
            {"$set": {"notifications.email_sent_at": datetime.now(timezone.utc), "notifications.email_status": "sent"}}
        )
        _visit_docs(db, code=visita_code).update_one(
            {"visita_code": visita_code},
            {"$push": {"messages": {
                "email": email_to,
                "cc": cc_recipients,
                "message_type": "email_signed_pdf_sent",
                "timestamp_utc": datetime.now(timezone.utc)
            }}}
        )
        return True
    except Exception as e:
        logger.error(f"[EMAIL] Error enviando correo firmado a {email_to}: {e}")
        try:
            get_db()["visitas"].update_one(
                {"visita_code": visita_code},
                {"$set": {"notifications.email_status": "failed", "notifications.email_last_attempt_at": datetime.now(timezone.utc)}}
            )
        except Exception:
            logger.exception("[EMAIL] Error registrando fallo de envío para %s", visita_code)
        return False

@router.delete("/api/delete/{visita_code}")
@router.delete("/api/{visita_code}/delete")
async def delete_contract(visita_code: str):
    """Permite eliminar un orden de visita lógicamente (soft delete)."""
    db = get_db()
    revoked_at = datetime.now(timezone.utc)
    result = await _db_call(
        db["visitas"].update_one,
        {"visita_code": visita_code},
        {
            "$set": {
                "status": "deleted",
                "security.token": None,
                "security.token_expiry": revoked_at,
                "security.token_revoked_at": revoked_at,
                "security.otp": None,
                "security.otp_expiry": revoked_at,
            },
            "$push": {
                "timeline": {
                    "action": "document_deleted",
                    "server_timestamp": revoked_at.isoformat(),
                }
            },
        }
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Orden de Visita no encontrado")
    return {"status": "ok"}

@router.get("/verify/{visita_code}", response_class=HTMLResponse)
async def verify_contract(visita_code: str, request: Request):
    from bson import ObjectId
    def _json_safe(value):
        if isinstance(value, ObjectId):
            return str(value)
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, dict):
            return {k: _json_safe(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_json_safe(v) for v in value]
        return value

    from chatbot.storage import get_async_db
    db = get_async_db()
    contract = await _visit_docs(db, code=visita_code).find_one({"visita_code": visita_code})
    if not contract:
        return HTMLResponse("<h1>Orden de Visita no encontrado</h1>", status_code=404)
    
    await _pilot_access(contract, request)

    # La verificación pública no depende solo de status='signed'.
    security = contract.get("security") or {}
    verification_valid = False
    if _signature_evidence_complete(contract):
        try:
            timeline = contract.get("timeline") or []
            accepted_index = next((i for i, e in enumerate(timeline) if e.get("action") == "accepted"), None)
            otp_verified = any(e.get("action") == "otp_verified" for e in timeline)
            if accepted_index is not None and otp_verified:
                accepted = timeline[accepted_index]
                hmac_timestamp = security.get("hmac_timestamp") or accepted.get("server_timestamp")
                timeline_hash = SecurityContracts.hash_timeline(timeline[:accepted_index + 1])
                secret = getattr(Config, "SECRET_KEY", "")
                if secret and hmac_timestamp and hmac_timestamp == accepted.get("server_timestamp"):
                    expected_hmac = SecurityContracts.generate_server_hmac(
                        visita_code, security["original_hash"], hmac_timestamp, secret
                    )
                    hashes_match = (
                        hmac.compare_digest(security["timeline_hash"], timeline_hash)
                        and hmac.compare_digest(security["server_hmac"], expected_hmac)
                    )
                    if hashes_match:
                        original_id = security.get("original_pdf_drive_id")
                        signed_id = security.get("signed_pdf_drive_id")
                        original_pdf = await run_in_threadpool(gdrive_sync.download_file, original_id) if original_id else None
                        signed_pdf = await run_in_threadpool(gdrive_sync.download_file, signed_id) if signed_id else None
                        verification_valid = bool(
                            original_pdf and signed_pdf
                            and hmac.compare_digest(SecurityContracts.hash_document(original_pdf), security["original_hash"])
                            and hmac.compare_digest(SecurityContracts.hash_document(signed_pdf), security["signed_hash"])
                        )
        except Exception:
            logger.exception("[VISIT_VERIFY] No fue posible comprobar integridad de %s", visita_code)
            verification_valid = False

    # Limpiar datos para evitar errores de serialización y preservar UTC real.
    safe_contract = _json_safe(contract)
    signature_date_raw = security.get("signature_timestamp")
    formatted_date = "---"
    if signature_date_raw:
        try:
            dt = signature_date_raw if isinstance(signature_date_raw, datetime) else datetime.fromisoformat(signature_date_raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            formatted_date = dt.astimezone(CHILE_TZ).strftime("%d-%m-%Y %H:%M CLT")
        except (ValueError, TypeError):
            pass

    recovered_at = security.get("signature_recovered_at")
    recovery_date = None
    if recovered_at:
        try:
            if isinstance(recovered_at, str):
                recovered_at = datetime.fromisoformat(recovered_at)
            if recovered_at.tzinfo is None:
                recovered_at = recovered_at.replace(tzinfo=timezone.utc)
            recovery_date = recovered_at.astimezone(CHILE_TZ).strftime("%d-%m-%Y %H:%M CLT")
        except (ValueError, TypeError):
            pass

    return templates.TemplateResponse(request, "visita_verify.html", {
        "request": request,
        "contract": safe_contract,
        "signature_date_clt": formatted_date,
        "verification_valid": verification_valid,
        "recovery_date_clt": recovery_date,
    })

@router.get("/dashboard", response_class=HTMLResponse)
async def visita_dashboard(request: Request):
    """Módulo principal para gestión y generación de orden de visitas de corretaje"""
    from bson import ObjectId
    from chatbot.storage import get_async_db

    def _json_safe(value):
        """Convierte tipos BSON/fecha a estructuras serializables para Jinja tojson."""
        if isinstance(value, ObjectId):
            return str(value)
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, dict):
            return {k: _json_safe(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_json_safe(v) for v in value]
        return value

    adb = get_async_db()
    username, user_role = await _get_request_user(adb, request)

    if not username:
        return RedirectResponse(url="/", status_code=303)

    # AISLAMIENTO DE DATOS: supervisores/admin ven todos; agentes solo los suyos
    executive_filter = (request.query_params.get("executive") or "").strip()
    if user_role in ["supervisor", "admin"]:
        query = {"status": {"$ne": "deleted"}}
    else:
        query = {"status": {"$ne": "deleted"}, "created_by": username}

    selected_exec_name = ""
    if executive_filter and user_role in ["supervisor", "admin"]:
        selected_user = await adb["usuarios"].find_one({"username": executive_filter}, {"nombre": 1})
        selected_exec_name = ((selected_user or {}).get("nombre") or "").strip()
        query["$or"] = [
            {"executive": executive_filter},
            {"created_by": executive_filter},
        ]
        if selected_exec_name:
            query["$or"].append({"executive": selected_exec_name})

    visitas_cursor = adb["visitas"].find(query).sort("created_at", -1).limit(100)
    contracts = await visitas_cursor.to_list(length=100)
    from chatbot import visit_pilot
    pilot_config = visit_pilot.scope()
    pilot_actor = await _run_blocking(visit_pilot.authorized_actor, get_db(), pilot_config) if pilot_config else None
    pilot_enabled = bool(pilot_actor and pilot_actor.get("username") == username)
    pilot_rows = await _pilot_dashboard_rows(adb, username) if pilot_enabled else []
    if pilot_rows:
        contracts.extend(pilot_rows)
        contracts.sort(key=lambda c: (c.get("created_at") or datetime(1970, 1, 1)).replace(tzinfo=timezone.utc).timestamp(), reverse=True)
        contracts = contracts[:100]

    for c in contracts:
        c["signature_complete"] = _signature_evidence_complete(c)
        if "_id" in c:
            c["_id"] = str(c["_id"])
        if c.get("created_at"):
            dt_utc = c["created_at"].replace(tzinfo=timezone.utc)
            c["created_at"] = dt_utc.astimezone(CHILE_TZ)
        c["edit_data"] = {
            "visita_code": c.get("visita_code", ""),
            "client_data": c.get("client_data", {}),
            "property_data": c.get("property_data", {}),
            "property_code": c.get("property_code", ""),
            "phone": c.get("phone", ""),
            "origen": c.get("origen", ""),
            "ciudad_firma": c.get("property_data", {}).get("ciudad_firma", "Santiago de Chile"),
            "executive": c.get("executive", ""),
            "created_by": c.get("created_by", "")
        }
        c["edit_data"] = _json_safe(c["edit_data"])

    users = await adb["usuarios"].find(
        {"rol": {"$in": ["agente", "supervisor", "admin"]}},
        {"username": 1, "nombre": 1}
    ).to_list(length=300)
    user_name_map = {}
    for u in users:
        uname = (u.get("username") or "").strip()
        if not uname:
            continue
        display_name = (u.get("nombre") or uname).strip()
        user_name_map[uname] = display_name

    executives = []
    if user_role in ["supervisor", "admin"]:
        executives = sorted(
            [
                {"username": uname, "name": name}
                for uname, name in user_name_map.items()
            ],
            key=lambda x: (x.get("name") or x.get("username") or "").lower()
        )

    for c in contracts:
        exec_username = (c.get("executive") or c.get("created_by") or "").strip()
        c["executive_display"] = user_name_map.get(exec_username, exec_username or "---")

    return templates.TemplateResponse(request, "visita_dashboard.html", {
        "request": request,
        "contracts": contracts,
        "user_role": user_role,
        "user_username": username or "",
        "user_display_name": user_name_map.get(username or "", username or ""),
        "executives": executives,
        "executive_filter": executive_filter,
        "pilot_enabled": pilot_enabled
    })

@router.get("/api/test_gdrive")
async def test_gdrive_endpoint():
    """Endpoint de diagnóstico para probar integración con Google Drive en Render"""
    db = get_db()
    result = {"status": "unknown", "logs": [], "errors": []}
    try:
        if not gdrive_sync.service:
            result["status"] = "error"
            result["logs"].append("gdrive_sync.service es None. Verifique GDRIVE_CREDENTIALS_JSON.")
            return result

        result["logs"].append(f"GDRIVE_VISITAS_FOLDER_ID: {gdrive_sync.parent_folder_id}")

        # Test direct create_folder for property 16704
        try:
            file_metadata = {
                'name': '16704',
                'mimeType': 'application/vnd.google-apps.folder',
                'parents': [gdrive_sync.parent_folder_id]
            }
            folder = gdrive_sync.service.files().create(
                body=file_metadata,
                fields='id',
                supportsAllDrives=True
            ).execute()
            prop_id = folder.get('id')
            result["logs"].append(f"Direct create_folder 16704 succeeded! id: {prop_id}")
        except Exception as e_direct:
            result["errors"].append(f"Direct create_folder 16704 FAILED: {type(e_direct).__name__} - {e_direct}")
            prop_id = None

        if prop_id:
            try:
                sub_meta = {
                    'name': 'Francisca_Test',
                    'mimeType': 'application/vnd.google-apps.folder',
                    'parents': [prop_id]
                }
                sub = gdrive_sync.service.files().create(
                    body=sub_meta,
                    fields='id',
                    supportsAllDrives=True
                ).execute()
                sub_id = sub.get('id')
                result["logs"].append(f"Direct create_subfolder Francisca_Test succeeded! id: {sub_id}")
            except Exception as e_sub:
                result["errors"].append(f"Direct create_subfolder FAILED: {type(e_sub).__name__} - {e_sub}")

        result["status"] = "complete"
    except Exception as e:
        import traceback
        result["status"] = "exception"
        result["error"] = str(e)
        result["traceback"] = traceback.format_exc()

    return result
