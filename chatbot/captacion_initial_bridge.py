"""Explicitly armed, batch-scoped bridge for scraper. No alternate sender.

No network sends are permitted by default. A supervisor must independently
approve the exact manifest after recipient opt-in, then the scraper receives a
short-lived batch-scoped token. All provider sends use dispatch_approved.
"""
from collections import Counter
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from hmac import compare_digest
import json
import os
import re
import secrets

from bson import ObjectId
from pymongo.errors import DuplicateKeyError
import requests
from config import Config
from . import captacion_initial_campaign as c
from . import captacion_whatsapp as wa
from .phone_utils import phone_identity_variants

JOBS = 'captacion_initial_batch_dispatches'
ROLES = ('admin', 'supervisor', 'jefatura')
BASE = 'https://www.wasenderapi.com/api'


def enabled():
    return (os.getenv('PROCASA_CAPTACION_INITIAL_BRIDGE_ENABLED', '0') == '1'
            and os.getenv('PROCASA_CAPTACION_INITIAL_SEND_ENABLED', '0') == '1'
            and wa.send_enabled())


def _require_enabled():
    if not enabled():
        raise wa.Blocked('campana_no_habilitada')


def _digest(data):
    return sha256(json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _now():
    return datetime.now(timezone.utc)


def _provider_get(path, token, params=None):
    response = requests.get(BASE + path, headers={'Authorization': 'Bearer '+token},
                            params=params, timeout=6, allow_redirects=False)
    if response.status_code != 200:
        raise wa.Blocked('historial_proveedor_incompleto')
    value = response.json()
    if not isinstance(value, dict) or value.get('success') is not True:
        raise wa.Blocked('historial_proveedor_incompleto')
    return value.get('data')


def provider_history_clear(phones, *, get=_provider_get, token=None, max_pages=20):
    """Fail closed if API history is incomplete. Never inspect message content."""
    token = token or Config.WASENDER_PERSONAL_ACCESS_TOKEN
    if not token:
        return False
    targets = {v.lstrip('+') for p in phones for v in phone_identity_variants(p)}
    try:
        sessions = get('/whatsapp-sessions', token)
        if not isinstance(sessions, list) or not sessions:
            return False
        for row in sessions:
            sid = str(row.get('id') or '')
            if not re.fullmatch(r'\d+', sid) or row.get('log_messages') is not True:
                return False
            for page in range(1, max_pages+1):
                data = get('/whatsapp-sessions/'+sid+'/message-logs', token, {'page':page,'per_page':100})
                if not isinstance(data, dict) or not isinstance(data.get('data'), list) or type(data.get('last_page')) is not int:
                    return False
                for log in data['data']:
                    peer = log.get('to')
                    if not isinstance(peer, str) or not peer:
                        return False
                    if peer.endswith("@lid"):
                        return False
                    digits = re.sub(r'\D', '', peer.split('@')[0])
                    if digits in targets:
                        return False
                if page >= data['last_page']:
                    break
                if page == max_pages:
                    return False
        return True
    except Exception:
        return False


def _verify_session(db, uid):
    from .crm_executive_outbound import _enabled_session_ids, verify_provider_sender_identity
    from .crm_executive_outbound_api import _session_status
    try:
        user, session = wa._session_for_user(db, uid)
        if session["session_id"] not in _enabled_session_ids() or _session_status(session) != "connected":
            return False
        verify_provider_sender_identity(session, expected_phone=user.get("telefono"), force=True)
        return True
    except Exception:
        return False


def approve_manifest(db, manifest, actor_id, *, now=None, history_check=provider_history_clear, session_check=None,
                     permissions_confirmed=False, allow_pending_validation=False):
    _require_enabled(); now = c.utc(now or _now()); local = now.astimezone(c.CHILE)
    if not ObjectId.is_valid(actor_id) or not db['usuarios'].find_one({'_id':ObjectId(actor_id),'is_active':True,'rol':{'$in':ROLES}}, {'_id':1}):
        raise wa.Blocked('supervisor_requerido')
    fields={'state','local_date','items','limit','start','end','interval','sha256'}
    if not isinstance(manifest, dict) or set(manifest) not in (fields,fields|{'stopped_manifest_sha256'},fields|{'preprovider_recovery_sha256'}):
        raise wa.Blocked('lote_invalido')
    plan = {k:v for k,v in manifest.items() if k!='sha256'}
    if manifest.get('sha256') != _digest(plan) or manifest['state'] != 'DRAFT_NOT_APPROVED' or manifest['local_date'] != local.date().isoformat():
        raise wa.Blocked('lote_modificado_o_vencido')
    cap,start,end,interval = [manifest[k] for k in ('limit','start','end','interval')]
    if (type(cap) is not int or not 1 <= cap <= c.LIMIT or type(interval) is not int or not 30 <= interval <= 3600
            or not isinstance(start,str) or not isinstance(end,str)
            or any(not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', x) for x in (start,end))
            or not '09:00' <= start < end <= '20:00' or local.weekday() >= 5 or local.strftime('%H:%M') >= end):
        raise wa.Blocked('horario_o_limite_invalido')
    batch='initial-'+local.date().isoformat()
    prior=db[c.APPROVALS].find_one({'_id':batch})
    resuming='stopped_manifest_sha256' in manifest
    recovering='preprovider_recovery_sha256' in manifest
    pending={}
    if recovering:
        if (not prior or prior.get('state') not in ('APPROVED','STOPPED') or prior.get('revoked_at') is not None
                or prior.get('manifest_sha256')!=manifest['preprovider_recovery_sha256']
                or permissions_confirmed is not True or prior.get('dispatch_claim')
                or not c.utc(prior.get('expires_at')) or c.utc(prior['expires_at'])<=now):
            raise wa.Blocked('recuperacion_no_verificada')
        if cap!=prior['limit'] or interval<prior['interval'] or start<prior['start'] or end>prior['end']:
            raise wa.Blocked('horario_o_limite_invalido')
        jobs={j['property_id']:j for j in db[JOBS].find({'batch_id':batch})}
        if any(j.get('state')=='STARTED' for j in jobs.values()) or any(
                i['property_id'] not in jobs or i.get('preprovider_recovery')
                for i in prior['items']):
            raise wa.Blocked('lote_en_proceso')
        originals=[*prior.get('prior_approvals',[]),prior]
        for previous in originals:
            for i in previous.get('items',[]):
                job=jobs.get(i['property_id'],{})
                if job.get('state')=='BLOCKED' and job.get('executive_id')==i.get('executive_id') and not job.get('preprovider_recovered') and not i.get('preprovider_recovery'):
                    pending[i['property_id']]=i
    elif resuming:
        if (not prior or prior.get('state')!='STOPPED' or prior.get('revoked_at') is not None
                or prior.get('manifest_sha256')!=manifest['stopped_manifest_sha256']
                or permissions_confirmed is not True or prior.get('dispatch_claim')
                or not c.utc(prior.get('expires_at')) or c.utc(prior.get('expires_at'))<=now):
            raise wa.Blocked('lote_detenido_no_recuperable')
        if cap>prior['limit'] or interval<prior['interval'] or start<prior['start'] or end>prior['end']:
            raise wa.Blocked('horario_o_limite_invalido')
        jobs=list(db[JOBS].find({'batch_id':batch},{'property_id':1,'state':1}))
        if any(j.get('state')=='STARTED' for j in jobs):
            raise wa.Blocked('envio_en_proceso')
        attempted={str(j['property_id']) for j in jobs}
        pending={i['property_id']:i for i in prior['items'] if i['property_id'] not in attempted}
    elif prior:
        raise wa.Blocked('lote_diario_ya_existe')
    items = manifest['items']; team = dict(c.current_team(db,local.date()))
    if not isinstance(items,list) or not 1 <= len(items) <= min(100, len(team)*cap):
        raise wa.Blocked('lote_invalido')
    seen_ids=set(); seen_phones=set(); phones=[]; counts=Counter(); approved=[]; verified_users=set()
    verify=session_check or _verify_session
    for item in items:
        if not isinstance(item,dict) or set(item) != {'property_id','executive_id','phone_hash','assignment_cycle_id','text','text_sha256'}:
            raise wa.Blocked('ficha_invalida')
        uid,pid = item['executive_id'],item['property_id']
        if not isinstance(uid,str) or not isinstance(pid,str) or uid not in team or not ObjectId.is_valid(pid) or pid in seen_ids:
            raise wa.Blocked('ficha_o_ejecutivo_invalido')
        if resuming or recovering:
            original=pending.get(pid)
            if (not original or any(item[k]!=original.get(k) for k in
                    ('property_id','executive_id','phone_hash','assignment_cycle_id'))
                    or (allow_pending_validation is True and original.get('allow_pending_validation') is not True)):
                raise wa.Blocked('ficha_no_pendiente_del_lote')
        text=item['text']; counts[uid]+=1
        if counts[uid] > cap or not isinstance(text,str) or not 1 <= len(text.strip()) <= 2000 or sha256(text.encode()).hexdigest()!=item['text_sha256']:
            raise wa.Blocked('mensaje_o_cupo_invalido')
        doc=wa._lookup_property(db,pid)
        proof=c.preprovider_recovery_proof(db,batch,item) if recovering else None
        if recovering and (not proof or proof[0]['text_sha256']!=original.get('text_sha256') or proof[0]['slot']>cap):raise wa.Blocked('recuperacion_no_verificada')
        phone,reasons=c.candidate(db,doc,uid,now,
            reserved_key=proof[0]['_id'] if proof else None,
            thread_key=proof[1]['_id'] if proof else None,
            dispatch_id=proof[2]['_id'] if proof else None,
            permissions_confirmed=permissions_confirmed is True,
            allow_pending_validation=allow_pending_validation is True)
        if not phone or reasons or c._hash_phone(phone)!=item['phone_hash'] or wa._assignment_cycle(doc)!=item['assignment_cycle_id'] or phone in seen_phones:
            raise wa.Blocked('ficha_no_elegible')
        wa._property(db,pid,uid)
        if uid not in verified_users:
            if not verify(db, uid):
                raise wa.Blocked("sesion_no_verificada")
            verified_users.add(uid)
        used=db[c.RESERVATIONS].count_documents({'executive_id':uid,'local_date':local.date().isoformat()})
        if used+(0 if recovering else counts[uid]) > cap:
            raise wa.Blocked('cupo_agotado')
        seen_ids.add(pid);seen_phones.add(phone);phones.append(phone)
        approved.append({**item,'daily_limit':cap})
        if recovering:
            approved[-1].update(preprovider_recovery=True,recovery_dispatch_id=proof[2]['_id'])
        if permissions_confirmed is True:
            approved[-1]['permissions_confirmed'] = True
        if allow_pending_validation is True:
            approved[-1]['allow_pending_validation'] = True
    if not history_check(phones):
        raise wa.Blocked('historial_proveedor_incompleto_o_contacto_previo')
    # A stopped lot can only be reapproved for its never-attempted original
    # recipients, under a fresh exact text hash and explicit supervisor approval.
    # Keep the same daily identity, reservations, job keys and throttle.
    expires=local.replace(hour=int(end[:2]),minute=int(end[3:]),second=0,microsecond=0).astimezone(timezone.utc)
    token=secrets.token_urlsafe(32)
    if resuming or recovering:
        expires=min(expires,c.utc(prior['expires_at']))
    values={'state':'APPROVED','local_date':local.date().isoformat(),
            'approved_at':now,'expires_at':expires,'approved_by':actor_id,'items':approved,
            'start':start,'end':end,'interval':interval,'limit':cap,'manifest_sha256':manifest['sha256'],
            'bridge_token_sha256':sha256(token.encode()).hexdigest()}
    if resuming or recovering:
        archived={k:prior[k] for k in ('items','manifest_sha256','approved_by','approved_at','expires_at',
                                      'start','end','interval','limit') if k in prior}
        archived['state']=prior['state']
        # CAS also invalidates the old token. No mutation if a competing
        # operator or an in-flight dispatch changed this approval.
        if db[c.APPROVALS].update_one({'_id':batch,'state':prior['state'],'revoked_at':None,
                'manifest_sha256':prior['manifest_sha256'],
                'bridge_token_sha256':prior['bridge_token_sha256'],
                'dispatch_claim':None},
                {'$set':values,'$push':{'prior_approvals':archived}}).modified_count!=1:
            raise wa.Blocked('lote_detenido_no_recuperable')
    else:
        try:
            db[c.APPROVALS].insert_one({'_id':batch,**values})
        except DuplicateKeyError:
            raise wa.Blocked('lote_diario_ya_existe') from None
    return {'batch_id':batch,'token':token,'items':len(approved),'expires_at':expires.isoformat()}


def _batch(db, batch_id, token, now):
    _require_enabled()
    if not isinstance(batch_id,str) or not re.fullmatch(r'initial-\d{4}-\d{2}-\d{2}',batch_id) or not isinstance(token,str) or not 32 <= len(token) <= 100:
        raise wa.Blocked('lote_no_autorizado')
    row=db[c.APPROVALS].find_one({'_id':batch_id})
    if (not row or not isinstance(row.get('bridge_token_sha256'),str) or not compare_digest(row['bridge_token_sha256'],sha256(token.encode()).hexdigest())
            or row.get('revoked_at') is not None or not c.utc(row.get('expires_at')) or c.utc(row['expires_at'])<=now):
        raise wa.Blocked('lote_no_autorizado')
    return row


def control(db, batch_id, token, action, *, now=None):
    now=c.utc(now or _now());row=_batch(db,batch_id,token,now)
    if action in ('pause','resume','stop'):
        prior,following={'pause':(['APPROVED'],'PAUSED'),'resume':(['PAUSED'],'APPROVED'),'stop':(['APPROVED','PAUSED'],'STOPPED')}[action]
        db[c.APPROVALS].update_one({'_id':batch_id,'state':{'$in':prior},
            'bridge_token_sha256':row['bridge_token_sha256']},{'$set':{'state':following}})
        row=_batch(db,batch_id,token,now)
    elif action!='status':
        raise wa.Blocked('accion_invalida')
    jobs={x['property_id']:x for x in db[JOBS].find({'batch_id':batch_id},{'property_id':1,'state':1,'preprovider_recovered':1})}
    def job_state(i):
        j=jobs.get(i['property_id'],{})
        if i.get('preprovider_recovery') and j.get('state')=='BLOCKED' and not j.get('preprovider_recovered'):
            return 'PENDING'
        return j.get('state','PENDING')
    return {'state':row['state'],'manifest_sha256':row['manifest_sha256'],'local_date':row['local_date'],
            'interval':row['interval'],'items':[{'property_id':i['property_id'],'executive_id':i['executive_id'],
               'state':job_state(i)} for i in row['items']]}


def dispatch(db,batch_id,token,uid,pid,*,now=None,history_check=provider_history_clear,sender=c.dispatch_approved,session_check=None):
    now=c.utc(now or _now());row=_batch(db,batch_id,token,now)
    if row['state']!='APPROVED':raise wa.Blocked('lote_no_activo')
    local=now.astimezone(c.CHILE).strftime('%H:%M')
    if not row['start']<=local<row['end'] or not c._business_window(now):raise wa.Blocked('fuera_horario')
    item=c._approved_item(db,batch_id,uid,pid,now)
    key=_digest([batch_id,pid]);existing=db[JOBS].find_one({'_id':key})
    recovering=bool(item.get('preprovider_recovery') and existing and existing.get('state')=='BLOCKED'
                    and not existing.get('preprovider_recovered'))
    if existing and not recovering:return {'status':existing['state'].lower()}
    if item.get('preprovider_recovery') and not recovering:raise wa.Blocked('recuperacion_no_verificada')
    claim=secrets.token_hex(16)
    if db[c.APPROVALS].update_one({'_id':batch_id,'state':'APPROVED',
        'bridge_token_sha256':row['bridge_token_sha256'],'dispatch_claim':None,
        '$or':[{'next_send_at':{'$exists':False}},{'next_send_at':{'$lte':now}}]},
        {'$set':{'next_send_at':now+timedelta(seconds=row['interval']),'dispatch_claim':claim}}).modified_count!=1:
        return {'status':'wait_interval'}
    try:
        if recovering:
            audit={k:v for k,v in existing.items() if k!='_id'}
            if db[JOBS].update_one({'_id':key,'state':'BLOCKED','preprovider_recovered':{'$exists':False}},
                {'$set':{'state':'STARTED','created_at':now,'preprovider_recovered':True},
                 '$push':{'prior_attempts':audit},'$unset':{'result_at':''}}).modified_count!=1:
                raise DuplicateKeyError('recovery already claimed')
        else:
            db[JOBS].insert_one({'_id':key,'batch_id':batch_id,'property_id':pid,'executive_id':uid,'state':'STARTED','created_at':now})
    except DuplicateKeyError:
        db[c.APPROVALS].update_one({'_id':batch_id,'dispatch_claim':claim},{'$unset':{'dispatch_claim':''}})
        return {'status':'already_started'}
    # Once a request begins, a crash/timeout can never trigger another provider
    # attempt. The central sender additionally reserves the phone/slot atomically.
    try:
        doc=wa._lookup_property(db,pid)
        proof=c.preprovider_recovery_proof(db,batch_id,item) if recovering else None
        if recovering and (not proof or proof[2]['_id']!=item.get('recovery_dispatch_id')):
            raise wa.Blocked('recuperacion_no_verificada')
        phone,reasons=c.candidate(db,doc,uid,now,
            reserved_key=proof[0]['_id'] if proof else None,
            thread_key=proof[1]['_id'] if proof else None,
            dispatch_id=proof[2]['_id'] if proof else None,
            permissions_confirmed=item.get("permissions_confirmed") is True,
            allow_pending_validation=item.get("allow_pending_validation") is True)
        if not phone or reasons or c._hash_phone(phone)!=item['phone_hash'] or not history_check([phone]):
            result={'status':'blocked'}
        elif not (session_check or _verify_session)(db,uid):
            result={'status':'sesion_no_verificada'}
        else:result=sender(db,batch_id=batch_id,owner_id=uid,property_id=pid)
        state=str(result.get('status') or 'delivery_unknown').upper()
    except wa.Blocked:state='BLOCKED'
    except Exception:state='DELIVERY_UNKNOWN'
    db[JOBS].update_one({'_id':key,'state':'STARTED'},{'$set':{'state':state,'result_at':_now()}})
    db[c.APPROVALS].update_one({'_id':batch_id,'dispatch_claim':claim},{'$unset':{'dispatch_claim':''}})
    return {'status':state.lower()}
