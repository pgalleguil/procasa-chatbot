"""Authenticated, bounded Captacion WA endpoints. No auto-sends."""
import asyncio
from fastapi import APIRouter, HTTPException, Request
from . import captacion_whatsapp as service
from .storage import get_db
from captacion_goals import CAPTACION_PRIVILEGED_ROLES

router = APIRouter()


async def _owner(request):
    from webhook import get_current_user_doc
    user = await get_current_user_doc(request)
    if not user or user.get("rol") != "agente":
        raise HTTPException(status_code=403, detail="ejecutivo_no_autorizado")
    return str(user.get("_id") or "")


async def _run(action, *args):
    try:
        return await asyncio.to_thread(lambda: action(get_db(), *args))
    except service.Blocked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.get("/captacion/mensajeria-inicial")
async def view_captacion_initial_campaign(request: Request):
    from webhook import get_current_user_doc, templates
    from fastapi.responses import RedirectResponse
    user = await get_current_user_doc(request)
    if not user:
        return RedirectResponse(url="/?error=sesion_invalida")
    if user.get("rol") not in CAPTACION_PRIVILEGED_ROLES:
        raise HTTPException(status_code=403, detail="supervisor_requerido")
    return templates.TemplateResponse(request, "captacion_initial_campaign.html", {
        "request": request,
    }, headers={"Cache-Control": "no-store"})


@router.get("/api/captacion/campana-inicial/preview")
async def captacion_initial_campaign_preview(request: Request):
    from webhook import get_current_user_doc
    from .captacion_initial_campaign import preview
    user = await get_current_user_doc(request)
    if not user:
        raise HTTPException(status_code=401, detail="no_autenticado")
    if user.get("rol") not in CAPTACION_PRIVILEGED_ROLES:
        raise HTTPException(status_code=403, detail="supervisor_requerido")
    from fastapi.responses import JSONResponse
    try:
        data = await asyncio.to_thread(lambda: preview(get_db()))
    except Exception:
        raise HTTPException(status_code=503, detail="previsualizacion_no_disponible") from None
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@router.get("/api/captacion/{property_id}/whatsapp")
async def captacion_wa_history(request: Request, property_id: str, before: str = ""):
    from webhook import get_current_user_doc
    user = await get_current_user_doc(request)
    if not user:
        raise HTTPException(status_code=401, detail="no_autenticado")
    if not service.enabled():
        return {"enabled": False}
    if user.get("rol") in CAPTACION_PRIVILEGED_ROLES:
        return await _run(service.supervisor_history, property_id, before)
    if user.get("rol") != "agente":
        raise HTTPException(status_code=403, detail="ejecutivo_no_autorizado")
    return await _run(service.history, str(user.get("_id") or ""), property_id, before)


@router.post("/api/captacion/{property_id}/whatsapp")
async def captacion_wa_action(request: Request, property_id: str):
    owner = await _owner(request)
    if not service.enabled():
        raise HTTPException(status_code=503, detail="integracion_no_disponible")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="json_requerido")
    raw = await request.body()
    if len(raw) > 12000:
        raise HTTPException(status_code=413, detail="solicitud_invalida")
    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="solicitud_invalida") from None
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="solicitud_invalida")
    if data == {"action": "unlink"}:
        return await _run(service.unlink, owner, property_id)
    if data.get("action") in ("send", "fallback") and set(data) == {"action", "text", "request_id"}:
        action = service.send if data["action"] == "send" else service.manual_fallback
        return await _run(action, owner, property_id, data["text"], data["request_id"])
    raise HTTPException(status_code=400, detail="solicitud_invalida")
