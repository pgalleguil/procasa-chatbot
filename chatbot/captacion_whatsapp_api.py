"""Authenticated, bounded Captacion WA endpoints. No auto-sends."""
import asyncio
from fastapi import APIRouter, HTTPException, Request
from . import captacion_whatsapp as service
from .storage import get_db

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


@router.get("/api/captacion/{property_id}/whatsapp")
async def captacion_wa_history(request: Request, property_id: str):
    owner = await _owner(request)
    if not service.enabled():
        return {"enabled": False}
    return await _run(service.history, owner, property_id)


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
    if data == {"action": "link"}:
        return await _run(service.link, owner, property_id)
    if data == {"action": "unlink"}:
        return await _run(service.unlink, owner, property_id)
    if data.get("action") == "send" and set(data) == {"action", "text", "request_id"}:
        return await _run(service.send, owner, property_id, data["text"], data["request_id"])
    raise HTTPException(status_code=400, detail="solicitud_invalida")
