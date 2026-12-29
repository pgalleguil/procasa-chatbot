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


@router.get("/captacion/mensajeria-inicial", include_in_schema=False)
async def retired_captacion_messaging_view():
    # The operator UI lives exclusively in the local Yapo scraper.
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/captacion", status_code=303)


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


def _local_approval_actor(request: Request):
    """Dedicated privileged credential, never accepted from the QA scope."""
    import os
    import re
    from hmac import compare_digest
    from bson import ObjectId
    expected = os.getenv("PROCASA_CAPTACION_LOCAL_APPROVAL_TOKEN", "")
    qa = os.getenv("PROCASA_CAPTACION_ADMIN_TEST_LOCAL_TOKEN", "")
    auth = request.headers.get("authorization", "")
    actor_id = os.getenv("PROCASA_CAPTACION_LOCAL_APPROVAL_USER_ID", "")
    if (not re.fullmatch(r"[A-Za-z0-9_-]{64}", expected)
            or (qa and compare_digest(expected, qa))
            or not auth.startswith("Bearer ") or len(auth)!=71
            or not compare_digest(auth[7:], expected)
            or not ObjectId.is_valid(actor_id)):
        raise HTTPException(status_code=403, detail="aprobador_local_no_autorizado")
    return actor_id


@router.post("/api/captacion/campana-inicial/permission-local", include_in_schema=False)
async def captacion_initial_permission_local(request: Request):
    """Record individual permission backed by evidence. Cannot dispatch or approve."""
    from . import captacion_initial_campaign as campaign
    from fastapi.responses import JSONResponse
    actor_id = _local_approval_actor(request)
    data = await _campaign_json(request, 4096)
    try:
        result = await asyncio.to_thread(lambda: campaign.record_permission(get_db(), data, actor_id))
    except service.Blocked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except Exception:
        raise HTTPException(status_code=503, detail="permiso_no_verificado") from None
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.post("/api/captacion/campana-inicial/approve-local", include_in_schema=False)
async def captacion_initial_campaign_approve_local(request: Request):
    """Separate privileged local credential; approval only, never dispatch."""
    from . import captacion_initial_bridge as bridge
    from fastapi.responses import JSONResponse
    if not bridge.enabled():
        raise HTTPException(status_code=403, detail="campana_no_habilitada")
    actor_id = _local_approval_actor(request)
    data = await _campaign_json(request)
    if (set(data) not in ({"confirm", "manifest"}, {"confirm", "manifest", "permissions_confirmed"})
            or data.get("confirm") is not True or not isinstance(data.get("manifest"), dict)
            or ("permissions_confirmed" in data and data["permissions_confirmed"] is not True)):
        raise HTTPException(status_code=400, detail="confirmacion_requerida")
    # The bridge itself rechecks fresh supervisor role, exact hash, daily
    # cutoff, consent, quality, duplicate history and quotas. No send here.
    try:
        if data.get("permissions_confirmed") is True:
            result = await asyncio.to_thread(lambda: bridge.approve_manifest(
                get_db(), data["manifest"], actor_id, permissions_confirmed=True, allow_pending_validation=True))
        else:
            result = await asyncio.to_thread(lambda: bridge.approve_manifest(get_db(), data["manifest"], actor_id))
    except service.Blocked as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except Exception:
        raise HTTPException(status_code=503, detail="aprobacion_no_verificada") from None
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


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


@router.post("/api/captacion/campana-inicial/admin-test-local", include_in_schema=False)
async def captacion_admin_test_local(request: Request):
    # Scoped server-to-server credential, never exposed in HTML or JS.
    # The only permitted recipient is the configured active administrator.
    import os
    import re
    from hmac import compare_digest
    from bson import ObjectId
    from . import captacion_admin_test as probe
    from fastapi.responses import JSONResponse
    expected=os.getenv("PROCASA_CAPTACION_ADMIN_TEST_LOCAL_TOKEN", "")
    auth=request.headers.get("authorization", "")
    if (not re.fullmatch(r"[A-Za-z0-9_-]{64}",expected) or not auth.startswith("Bearer ")
            or len(auth)!=71 or not compare_digest(auth[7:],expected)):
        raise HTTPException(status_code=403,detail="administrador_no_autorizado")
    admin_id=probe._configured()
    if not admin_id:
        raise HTTPException(status_code=403,detail="administrador_no_autorizado")
    data=await _campaign_json(request,4096)
    if (set(data)!={"executive_id","confirm"} or data["confirm"] is not True
            or not isinstance(data["executive_id"],str) or not ObjectId.is_valid(data["executive_id"])):
        raise HTTPException(status_code=400,detail="confirmacion_requerida")
    def run():
        db=get_db()
        actor=db["usuarios"].find_one({"_id":ObjectId(admin_id),"is_active":True,"rol":{"$in":list(probe.ROLES)}})
        if not probe.allowed_actor(actor):
            raise service.Blocked("administrador_no_autorizado")
        return probe.send_test(db,actor,data["executive_id"])
    try:
        result=await asyncio.to_thread(run)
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
