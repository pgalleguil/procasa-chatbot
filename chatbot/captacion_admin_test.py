"""Opted-in administrator-only WhatsApp test; never a commercial contact.

Only the configured authenticated supervisor can dispatch to their own
registered number, from an active executive's individually verified session.
One test per sender/day; a verified, time-bounded test conversation accepts
natural replies. Tagged events remain supported. Store only test events in
isolated collections.
"""
from datetime import datetime, timezone, timedelta
import os
import re
import secrets

from bson import ObjectId
from pymongo.errors import DuplicateKeyError
import requests

from config import Config
from . import captacion_whatsapp as wa
from . import captacion_initial_campaign as campaign
from .captacion_reply_classification import LABELS, classify_reply, classify_thread, reply_details
from .phone_utils import normalize_phone_strict, has_real_phone
from .whatsapp_client import normalize_whatsapp_recipient, _provider_message_id

JOBS = 'captacion_admin_test_jobs'
MESSAGES = 'captacion_admin_test_messages'
ROLES = {'admin','supervisor','jefatura'}
MARKER = re.compile(r'^PRUEBA PROCASA ([A-F0-9]{10})(?:\s|$)', re.I)
NATURAL_REPLY_WINDOW = timedelta(minutes=30)


def _now():
    return datetime.now(timezone.utc)


def _utc(value):
    if not isinstance(value,datetime):return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _phone(value):
    p=normalize_phone_strict(str(value or ''))
    return p if p and has_real_phone(p) and re.fullmatch(r'\+569\d{8}',p) else None


def _configured():
    configured=os.getenv('PROCASA_CAPTACION_ADMIN_TEST_USER_ID','')
    return configured if ObjectId.is_valid(configured) else None

def allowed_actor(actor):
    configured=_configured()
    return bool(configured
        and isinstance(actor,dict) and str(actor.get('_id'))==configured
        and actor.get('rol') in ROLES and actor.get('is_active') is not False)


def _administrator(db,actor):
    if not allowed_actor(actor):raise wa.Blocked('administrador_no_autorizado')
    fresh=db['usuarios'].find_one({'_id':ObjectId(str(actor['_id'])),'is_active':True,'rol':{'$in':list(ROLES)}})
    if not allowed_actor(fresh):raise wa.Blocked('administrador_no_autorizado')
    target=_phone(fresh.get('telefono'))
    if not target:raise wa.Blocked('telefono_administrador_no_verificado')
    return fresh,target


def status(db,actor,*,now=None):
    admin,target=_administrator(db,actor);now=now or _now()
    team=campaign.current_team(db,now.astimezone(campaign.CHILE).date())
    rows=[]
    for j in db[JOBS].find({'administrator_id':str(admin['_id'])}).sort('created_at',-1).limit(20):
        replies=[]
        for m in db[MESSAGES].find({'job_id':j['_id'],'direction':'inbound'}).sort('timestamp',1).limit(30):
            replies.append({'text':m['response'],'classification':m['classification'],
                'label':m.get('classification_label') or reply_details(m['response'])['label'],
                'detail':m.get('classification_detail') or reply_details(m['response'])['detail'],
                'timestamp':_utc(m['timestamp']).isoformat()})
        rows.append({'job_id':j['_id'],'executive':j['executive_name'],'code':j['code'],
            'state':j['state'],'outbound_captured':j.get('outbound_captured',False),
            'created_at':_utc(j['created_at']).isoformat(),'replies':replies,
            'classification':j.get('classification'),'classification_label':LABELS.get(j.get('classification'),j.get('classification')),
            'message':j['text']})
    return {'phone_masked':'••••'+target[-4:],'executives':[{'id':uid,'name':name} for uid,name in team],
            'jobs':rows,'production_enabled':False}


def _session_check(db,uid,target):
    from .crm_executive_outbound import _enabled_session_ids,verify_provider_sender_identity
    from .crm_executive_outbound_api import _session_status
    user,session=wa._session_for_user(db,uid)
    source=_phone(user.get('telefono'))
    if not source or source==target or session['session_id'] not in _enabled_session_ids():
        raise wa.Blocked('sesion_o_numero_no_autorizado')
    if _session_status(session)!='connected':raise wa.Blocked('sesion_desconectada')
    verify_provider_sender_identity(session,expected_phone=user.get('telefono'),force=True)
    # A supervisor can already have historical lead test records. The
    # exact coded probe is routed before all commercial intake and writes
    # exclusively to its own collections. Do not disable commercial gates.
    # An outstanding real visit inquiry is kept separate and still blocks.
    from .commercial_visit_orchestration import enabled as visit_enabled, owner_request_for_peer
    if visit_enabled() and owner_request_for_peer(db,session,target,_now()):
        raise wa.Blocked('consulta_visita_activa')
    return user,session,source


def send_test(db,actor,uid,*,now=None,post=None,session_check=None):
    if not wa.send_enabled():raise wa.Blocked('envio_de_prueba_no_habilitado')
    admin,target=_administrator(db,actor);now=now or _now();day=now.astimezone(campaign.CHILE).date()
    team=dict(campaign.current_team(db,day))
    if not isinstance(uid,str) or uid not in team:raise wa.Blocked('ejecutivo_no_autorizado')
    check=session_check or _session_check
    user,session,source=check(db,uid,target)
    if source==target or session['user_id']!=uid:raise wa.Blocked('sesion_o_numero_no_autorizado')
    # Unique per supervisor/sender/day, including failed or uncertain tests.
    job_id=wa._hash('admin-test',admin['_id'],uid,day.isoformat())
    code=secrets.token_hex(5).upper()
    text=(f'PRUEBA PROCASA {code} — prueba interna de mensajería, no es una captación real. '
          f'Soy {team[uid]}. Responde normalmente como si fueras el propietario, '
          'por ejemplo: Soy corredor. No necesitas incluir el código.')
    row={'_id':job_id,'code':code,'administrator_id':str(admin['_id']),'administrator_phone':target,
         'executive_id':uid,'executive_name':team[uid],'executive_phone':source,
         'session_id':str(session['session_id']),'created_at':now,'expires_at':now+timedelta(hours=24),
         'text':text,'state':'provider_attempt','local_date':day.isoformat()}
    db[JOBS].create_index([('session_id',1),('administrator_phone',1),('expires_at',1)],name='admin_test_session_phone_expiry')
    db[JOBS].create_index([('executive_phone',1),('expires_at',1)],name='admin_test_mirror_expiry')
    db[JOBS].create_index([('code',1),('expires_at',1)],name='admin_test_code_expiry')
    db[MESSAGES].create_index([('job_id',1),('direction',1),('timestamp',1)],name='admin_test_messages_job')
    try:db[JOBS].insert_one(row)
    except DuplicateKeyError:raise wa.Blocked('prueba_diaria_ya_registrada') from None
    state='blocked';provider_id=None
    try:
        # Revalidate immediately before this single, tagged test message.
        fresh,fresh_target=_administrator(db,actor)
        if fresh_target!=target:raise wa.Blocked('telefono_administrador_modificado')
        user2,session2,source2=check(db,uid,target)
        if source2!=source or session2['session_id']!=session['session_id'] or session2['token']!=session['token']:
            raise wa.Blocked('sesion_modificada')
        state='delivery_unknown'
        # Record the explicit provider attempt before any network I/O; the
        # signed incoming event can arrive before the outbound echo.
        db[JOBS].update_one({'_id':job_id},{'$set':{'provider_started_at':_now()}})
        response=(post or requests.post)(Config.WASENDER_BASE_URL.rstrip('/')+'/send-message',
            json={'to':normalize_whatsapp_recipient(target),'text':text},
            headers={'Authorization':'Bearer '+session2['token'],'Content-Type':'application/json'},
            timeout=15,allow_redirects=False)
        body=response.json()
        if isinstance(body,dict) and response.status_code in (200,201) and body.get('success') is True:
            provider_id=_provider_message_id(body)
            state='accepted' if provider_id else 'accepted_without_provider_id'
        elif response.status_code in (400,401,403,404,422,429) and isinstance(body,dict) and body.get('success') is False:
            state='rejected'
    except wa.Blocked:state='blocked'
    except Exception:state='delivery_unknown'
    db[JOBS].update_one({'_id':job_id},{'$set':{'state':state,'provider_message_id':provider_id,'result_at':_now()}})
    return {'job_id':job_id,'code':code,'state':state,'phone_masked':'••••'+target[-4:]}


def _job_for_text(db,text,now):
    if not _configured() or not isinstance(text,str):return None
    match=MARKER.match(text.strip())
    if not match:return None
    rows=list(db[JOBS].find({'code':match[1].upper(),'expires_at':{'$gt':now},'state':{'$in':['provider_attempt','accepted','accepted_without_provider_id','delivery_unknown']}}).limit(2))
    return rows[0] if len(rows)==1 and _utc(rows[0]['created_at'])<=now else None


def _marked_reply(job,text):
    match=MARKER.match(text.strip())
    if not match or match[1].upper()!=job['code']:return None
    tail=text.strip()[match.end():].strip()
    return tail if tail and len(tail)<=2000 and text!=job['text'] else None


def _natural_job(db,session,phone,parsed,stamp,active,*,direct,mirrored):
    """Only signed, exact test peers inside the confirmed outbound window."""
    text=parsed.get('content')
    if (not isinstance(text,str) or not text.strip() or len(text.strip())>2000
        or text.strip().upper().startswith('PRUEBA PROCASA')):
        return None
    # No untagged executive-originated conversations, and no inbound
    # unrelated executive messages on the administrator's mirrored session.
    if direct and not parsed['from_me']:
        scope={'session_id':str(session.get('session_id')),
               'executive_id':session.get('user_id'),'administrator_phone':phone}
    elif mirrored and parsed['from_me']:
        account=db['usuarios'].find_one({'_id':session.get('user_oid'),'is_active':True},{'telefono':1})
        own=_phone((account or {}).get('telefono'))
        if not own:return None
        scope={'executive_phone':phone,'administrator_phone':own,
               'executive_id':{'$ne':session.get('user_id')}}
    else:return None
    rows=list(db[JOBS].find({**active,**scope,
        'administrator_id':_configured(),
        'state':{'$in':['provider_attempt','accepted','accepted_without_provider_id','delivery_unknown']}}).limit(2))
    if len(rows)!=1:return None
    job=rows[0]
    sent=_utc(job.get('outbound_timestamp'))
    started=_utc(job.get('provider_started_at'))
    # Legacy jobs have only an authenticated signed echo. New jobs may
    # temporarily stage authenticated early replies after the actual attempt.
    if sent and job.get('outbound_captured'):
        if not sent<=stamp<sent+NATURAL_REPLY_WINDOW:return None
    elif not started or not started.replace(microsecond=0)<=stamp<started+NATURAL_REPLY_WINDOW:
        return None
    admin=db['usuarios'].find_one({'_id':ObjectId(job['administrator_id']),'is_active':True})
    if not allowed_actor(admin) or _phone(admin.get('telefono'))!=job['administrator_phone']:return None
    return job


def _refresh_classification(db,job):
    recent=list(db[MESSAGES].find({'job_id':job['_id'],'direction':'inbound'},
        {'response':1,'timestamp':1}).sort([('timestamp',-1),('_id',-1)]).limit(30))
    if recent:
        category,_=classify_thread([{'content':m['response']} for m in recent])
        db[JOBS].update_one({'_id':job['_id']},{'$set':{
            'last_reply_at':recent[0]['timestamp'],'classification':category}})


def _reconcile_early(db,job_id):
    # Both the outbound echo and pending insert attempt reconciliation,
    # so either arrival order survives. Pending events stay isolated until
    # an exact signed outbound echo confirms the test conversation.
    job=db[JOBS].find_one({'_id':job_id,'outbound_captured':True})
    if not job:return
    if job.get('state') not in ('provider_attempt','accepted','accepted_without_provider_id','delivery_unknown'):return
    sent=_utc(job.get('outbound_timestamp'))
    if not sent:return
    db[MESSAGES].update_many({'job_id':job_id,'direction':'pending_inbound',
        'timestamp':{'$gte':sent,'$lt':sent+NATURAL_REPLY_WINDOW}}, {'$set':{'direction':'inbound'}})
    _refresh_classification(db,job)


def ignore_office(db,phone,text,from_me,*,now=None):
    # Only the tagged message delivered to the administrator's own office
    # phone or their tagged reply towards this exact executive is suppressed.
    now=now or _now();job=_job_for_text(db,text,now)
    if not job or phone!=job['executive_phone']:return False
    return (text==job['text'] if not from_me else _marked_reply(job,text) is not None)


def resolve_lid(db,session,lid,*,now=None,reverse=None):
    from .executive_whatsapp_audit import _cached_lid_from_pn
    if not _configured():return None
    now=now or _now();reverse=reverse or _cached_lid_from_pn
    # Only a single active exact test link with independent reverse PN→LID.
    rows=list(db[JOBS].find({'session_id':str(session.get('session_id')),
                             'executive_id':session.get('user_id'),'expires_at':{'$gt':now}}).limit(2))
    if len(rows)!=1:return None
    target=rows[0]['administrator_phone']
    return target if reverse(target,session)==lid else None


def capture_signed(db,session,phone,payload,lid=None,*,now=None,parse=None):
    """After signature and identity checks, reserve only exact test events."""
    from .executive_pilot_webhook import _parse_message, _phone_number_from_jid
    from .executive_whatsapp_audit import _event_metadata
    if not _configured():return None
    now=now or _now();parse=parse or _parse_message
    # Do not parse any private conversation unless an exact scoped probe
    # already exists for that signed session and peer (or its admin mirror).
    active={'expires_at':{'$gt':now},'state':{'$in':['provider_attempt','accepted','accepted_without_provider_id','delivery_unknown']}}
    direct=db[JOBS].find_one({**active,'session_id':str(session.get('session_id')),
                              'executive_id':session.get('user_id'),'administrator_phone':phone},{'_id':1})
    mirrored=False
    if not direct and db[JOBS].find_one({**active,'executive_phone':phone},{'_id':1}):
        account=db['usuarios'].find_one({'_id':session.get('user_oid'),'is_active':True},{'telefono':1})
        own=_phone((account or {}).get('telefono'))
        mirrored=bool(own and db[JOBS].find_one({**active,'executive_phone':phone,'administrator_phone':own},{'_id':1}))
    if not direct and not mirrored:return None
    envelope={**payload,'event':'messages.upsert'} if payload.get('event')=='message.sent' else payload
    meta=_event_metadata(payload)
    if not meta:return None
    key,msg,from_me=meta
    # Reject contradictory PN data instead of matching a code alone.
    peers={p for v in [key.get('remoteJidAlt'),key.get('remoteJid'),msg.get('chatId'),
                       *([] if from_me else [key.get('senderPn'),key.get('cleanedSenderPn')])]
           if (p:=_phone_number_from_jid(v))}
    if len(peers)>1 or (peers and phone not in peers):return None
    parsed=parse(envelope,phone,lid)
    if not parsed or parsed.get('timestamp_source')!='provider':return None
    text=parsed['content']
    try:
        stamp=datetime.fromisoformat(parsed['timestamp'].replace('Z','+00:00'))
        if stamp.tzinfo is None or stamp>now:return None
    except (ValueError,TypeError,KeyError):return None
    provider_id=parsed.get('provider_message_id')
    if not provider_id:return None
    job=_job_for_text(db,text,now)
    natural=False
    if not job:
        job=_natural_job(db,session,phone,parsed,stamp,active,direct=direct,mirrored=mirrored)
        natural=bool(job)
    if not job or stamp<_utc(job['created_at']).replace(microsecond=0):return None
    # Mirrored signed webhook for the administrator's own verified session.
    if phone==job['executive_phone'] and session.get('user_id')!=job['executive_id']:
        account=db['usuarios'].find_one({'_id':session.get('user_oid'),'is_active':True},{'telefono':1})
        if account and _phone(account.get('telefono'))==job['administrator_phone'] and (
            (natural and parsed['from_me']) or ignore_office(db,phone,text,parsed['from_me'],now=now)):
            return 'captacion_admin_test_mirror_ignored'
        return None
    if (str(session.get('session_id'))!=job['session_id'] or session.get('user_id')!=job['executive_id']
        or phone!=job['administrator_phone']):return None
    outbound=parsed['from_me']
    reply=None if outbound else (text.strip() if natural else _marked_reply(job,text))
    if (outbound and text!=job['text']) or (not outbound and reply is None):return None
    admin=db['usuarios'].find_one({'_id':ObjectId(job['administrator_id']),'is_active':True})
    if not allowed_actor(admin) or _phone(admin.get('telefono'))!=job['administrator_phone']:return 'captacion_admin_test_conflict'
    # This branch has already matched the authenticated session, exact
    # administrator and the unique tagged or confirmed short test window.
    # These authorized internal replies do not modify commercial records.
    pending=bool(natural and not outbound and not job.get('outbound_captured'))
    row={'_id':wa._hash('admin-test-message',session['session_id'],provider_id),
         'job_id':job['_id'],'direction':'outbound' if outbound else ('pending_inbound' if pending else 'inbound'),
         'timestamp':stamp,'provider_message_id':str(provider_id),'content':text}
    if not outbound:
        detail=reply_details(reply)
        row.update(response=reply,classification=detail['category'],classification_detail=detail['detail'],
                   classification_label=detail['label'],followup_requested=detail['followup_requested'])
    duplicate=False
    try:db[MESSAGES].insert_one(row)
    except DuplicateKeyError:duplicate=True
    if outbound:
        db[JOBS].update_one({'_id':job['_id']},{'$set':{'outbound_captured':True,'outbound_timestamp':stamp}})
        _reconcile_early(db,job['_id'])
    elif pending:
        _reconcile_early(db,job['_id'])
    else:
        _refresh_classification(db,job)
    if duplicate:return 'captacion_admin_test_duplicate'
    return 'captacion_admin_test_pending' if pending else 'captacion_admin_test_stored'
