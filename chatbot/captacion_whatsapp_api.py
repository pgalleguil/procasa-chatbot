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
    from .captacion_initial_bridge import enabled as bridge_enabled
    from .captacion_admin_test import allowed_actor as admin_test_allowed
    user = await get_current_user_doc(request)
    if not user:
        return RedirectResponse(url="/?error=sesion_invalida")
    if user.get("rol") not in CAPTACION_PRIVILEGED_ROLES:
        raise HTTPException(status_code=403, detail="supervisor_requerido")
    return templates.TemplateResponse(request, "captacion_initial_campaign.html", {
        "request": request, "bridge_enabled": bridge_enabled(), "admin_test_enabled": admin_test_allowed(user),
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


async def _campaign_json(request, limit=250000):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="json_requerido")
    raw = await request.body()
    if len(raw) > limit:
        raise HTTPException(status_code=413, detail="solicitud_invalida")
    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="solicitud_invalida") from None
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="solicitud_invalida")
    return data


@router.post("/api/captacion/campana-inicial/approve")
async def captacion_initial_campaign_approve(request: Request):
    from . import captacion_initial_bridge as bridge
    if not bridge.enabled():
        raise HTTPException(status_code=403, detail="campana_no_habilitada")
    from webhook import get_current_user_doc
    user = await get_current_user_doc(request)
    if not user or user.get("rol") not in CAPTACION_PRIVILEGED_ROLES:
        raise HTTPException(status_code=403, detail="supervisor_requerido")
    # Browser cookie authentication requires an exact same-origin POST.
    if request.headers.get("origin") != "https://procasa-chatbot-yr8d.onrender.com":
        raise HTTPException(status_code=403, detail="origen_no_autorizado")
    data = await _campaign_json(request)
    from fastapi.responses import JSONResponse
    try:
        result = await asyncio.to_thread(lambda: bridge.approve_manifest(get_db(),data,str(user["_id"])))
    except service.Blocked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except Exception:
        raise HTTPException(status_code=503, detail="aprobacion_no_disponible") from None
    return JSONResponse(result,headers={"Cache-Control":"no-store"})


@router.post("/api/captacion/campana-inicial/bridge")
async def captacion_initial_campaign_bridge(request: Request):
    from . import captacion_initial_bridge as bridge
    if not bridge.enabled():
        raise HTTPException(status_code=403, detail="campana_no_habilitada")
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer ") or len(auth)>110:
        raise HTTPException(status_code=403, detail="lote_no_autorizado")
    token=auth[7:]; data=await _campaign_json(request,4096)
    action=data.get("action")
    try:
        if action in ("status","pause","resume","stop") and set(data)=={"action","batch_id"}:
            result=await asyncio.to_thread(lambda:bridge.control(get_db(),data["batch_id"],token,action))
        elif action=="dispatch" and set(data)=={"action","batch_id","executive_id","property_id"}:
            result=await asyncio.to_thread(lambda:bridge.dispatch(get_db(),data["batch_id"],token,data["executive_id"],data["property_id"]))
        else:
            raise HTTPException(status_code=400,detail="accion_invalida")
    except service.Blocked as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503,detail="estado_entrega_no_verificado") from None
    from fastapi.responses import JSONResponse
    return JSONResponse(result,headers={"Cache-Control":"no-store"})


@router.get("/api/captacion/campana-inicial/admin-test")
async def captacion_admin_test_status(request: Request):
    from webhook import get_current_user_doc
    from . import captacion_admin_test as probe
    from fastapi.responses import JSONResponse
    user = await get_current_user_doc(request)
    if not probe.allowed_actor(user):
        raise HTTPException(status_code=403, detail="administrador_no_autorizado")
    try:
        data=await asyncio.to_thread(lambda:probe.status(get_db(),user))
    except service.Blocked as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from None
    except Exception:
        raise HTTPException(status_code=503,detail="prueba_no_disponible") from None
    return JSONResponse(data,headers={"Cache-Control":"no-store"})


@router.post("/api/captacion/campana-inicial/admin-test")
async def captacion_admin_test_send(request: Request):
    from webhook import get_current_user_doc
    from . import captacion_admin_test as probe
    from fastapi.responses import JSONResponse
    user = await get_current_user_doc(request)
    if not probe.allowed_actor(user) or request.headers.get("origin")!="https://procasa-chatbot-yr8d.onrender.com":
        raise HTTPException(status_code=403,detail="administrador_no_autorizado")
    data=await _campaign_json(request,4096)
    if set(data)!={"executive_id","confirm"} or data["confirm"] is not True:
        raise HTTPException(status_code=400,detail="confirmacion_requerida")
    try:
        result=await asyncio.to_thread(lambda:probe.send_test(get_db(),user,data["executive_id"]))
    except service.Blocked as exc:
        raise HTTPException(status_code=409,detail=str(exc)) from None
    except Exception:
        raise HTTPException(status_code=503,detail="resultado_no_verificado") from None
    return JSONResponse(result,headers={"Cache-Control":"no-store"})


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
