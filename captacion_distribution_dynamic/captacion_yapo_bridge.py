"""Adapter for the existing PROCASA distributor. No portal requests or direct assignments.

Install alongside a trusted deployment of api_captacion.py (or inject an
internal authenticated RPC wrapping the same function). Resolve listing IDs
from trusted local batch manifests before calling preview().
"""
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from secrets import token_urlsafe
from threading import RLock
from time import monotonic

from .catalogo_lotes import MARKERS
from yapo_publisher_activity import ACTIVITY_PROJECTION, detect_yapo_publisher_activity
from yapo_text_broker_veto import TEXT_PROJECTION, detect_yapo_text_broker_evidence

STATES = frozenset(('DUEÑO_SEGURO', 'DUEÑO_PROBABLE', 'INCIERTO'))


def _positive(value, upper):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= upper:
        raise ValueError(f'Límite inválido (1 a {upper})')
    return value


def _utc(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    # PyMongo returns BSON UTC datetimes as naive values unless the client was
    # created with tz_aware=True. Interpret that documented storage form as UTC
    # so recently checked YAPO records are not falsely marked as stale.
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class DistributionBridge:
    def __init__(self, db, distributor, *, availability_hours=None, preview_seconds=None,
                 portal="yapo", canonical_cap_supported=False,
                 max_per_agent_limit=None, max_total_limit=None):
        from config import Config

        self.db = db
        self.portal = portal
        self.canonical_cap_supported = canonical_cap_supported
        if not isinstance(portal, str) or not portal.strip():
            raise ValueError("Portal inválido")
        self.distribute = distributor
        availability_hours = (
            availability_hours if availability_hours is not None
            else Config.CAPTACION_DISTRIBUTION_AVAILABILITY_MAX_AGE_HOURS
        )
        preview_seconds = (
            preview_seconds if preview_seconds is not None
            else Config.CAPTACION_DISTRIBUTION_PREVIEW_TTL_SECONDS
        )
        self.max_age = timedelta(hours=_positive(availability_hours, 168))
        self.ttl = _positive(preview_seconds, 900)
        self.max_per_agent_limit = _positive(
            max_per_agent_limit if max_per_agent_limit is not None else Config.CAPTACION_DISTRIBUTION_MAX_PER_EXECUTIVE,
            10000,
        )
        self.max_total_limit = _positive(
            max_total_limit if max_total_limit is not None else getattr(
                Config, 'CAPTACION_DISTRIBUTION_DYNAMIC_MAX_TOTAL', Config.CAPTACION_DISTRIBUTION_BATCH_SIZE
            ), 10000,
        )
        self._plans = {}
        self._lock = RLock()

    def _check(self, ids, states, *, batches=None, communes=None):
        now = datetime.now(timezone.utc)
        rows = self.db['propiedades_captacion'].find(
            {'origen': self.portal, 'listing_id': {'$in': list(ids)}},
            {'listing_id': 1, 'classification.state': 1,
             'yapo_batch_classification.state': 1, 'pipeline_complete': 1,
             'processing_state': 1, 'availability_status': 1,
             'availability_checked_at': 1, 'operational_collection_hold': 1,
             'operational_batch_incomplete': 1,
             'yapo_operational_item_verified': 1, 'filter_status': 1,
             'html_validation_status': 1, 'comuna_slug': 1, 'comuna': 1,
             'gestion.semantic_review_hold': 1,
             **TEXT_PROJECTION,
             **ACTIVITY_PROJECTION,
             **{marker: 1 for marker, _ in MARKERS}})
        seen = Counter(); eligible = set(); reasons = Counter()
        selected_batches = set(batches or ())
        selected_communes = set(communes or ())
        for row in rows:
            lid = str(row['listing_id']); seen[lid] += 1
            cls = (row.get('classification') or {}).get('state')
            batch_cls = (row.get('yapo_batch_classification') or {}).get('state') if self.portal == 'yapo' else None
            checked = _utc(row.get('availability_checked_at'))
            member_batches = set()
            for marker, _ in MARKERS:
                value = row
                for part in marker.split('.'):
                    value = value.get(part) if isinstance(value, dict) else None
                if value not in (None, ''):
                    member_batches.add(str(value).strip())
            from comuna_utils import normalize_commune_canonical
            commune = normalize_commune_canonical(row.get('comuna_slug') or row.get('comuna') or '')
            if cls not in states:
                reason = 'clasificacion_no_seleccionada'
            elif detect_yapo_text_broker_evidence(row):
                reason = 'texto_corretaje_explicito'
            elif detect_yapo_publisher_activity(row):
                reason = 'publicador_con_otro_anuncio_inmobiliario'
            elif batch_cls and cls != batch_cls:
                reason = 'clasificacion_en_conflicto'
            elif selected_batches and not selected_batches.intersection(member_batches):
                reason = 'lote_no_asociado'
            elif selected_communes and commune not in selected_communes:
                reason = 'comuna_fuera_de_seleccion'
            elif row.get('operational_collection_hold') is True or (
                row.get('operational_batch_incomplete') is True
                and row.get('yapo_operational_item_verified') is not True
            ):
                reason = 'bloqueo_operativo'
            elif (row.get('gestion') or {}).get('semantic_review_hold') is True:
                reason = 'revision_comercial_protegida'
            elif row.get('pipeline_complete') is not True or row.get('processing_state') != 'CLASSIFIED':
                reason = 'procesamiento_no_conciliado'
            elif row.get('availability_status') != 'ACTIVO':
                reason = 'disponibilidad_no_activa'
            elif checked is None or not timedelta(0) <= now-checked <= self.max_age:
                reason = 'disponibilidad_vencida_o_desconocida'
            elif row.get('html_validation_status') != 'OK':
                reason = 'html_no_validado'
            elif row.get('filter_status') != 'PASA':
                reason = 'filtro_no_validado'
            else:
                eligible.add(lid); continue
            reasons[reason] += 1
        for lid, n in seen.items():
            if n > 1:
                eligible.discard(lid); reasons['identidad_duplicada'] += 1
        reasons['no_encontrado'] = len(set(ids)-set(seen))
        return eligible, dict(reasons)

    def preview(self, listing_ids, *, states=STATES, target_executive_id=None,
                per_agent=None, total=None, batches=None, communes=None):
        """listing_ids must originate from trusted server-side batch manifests."""
        if isinstance(listing_ids, (str, bytes)):
            raise ValueError('Se requiere una lista de IDs')
        ids = {str(v).strip() for v in listing_ids if v is not None and str(v).strip()}
        if not ids or len(ids) > 10000:
            raise ValueError('Universo vacío o demasiado grande; no se ejecutó el distribuidor')
        states = frozenset(states)
        if not states or not states <= STATES:
            raise ValueError('Clasificaciones no permitidas')
        per_agent = _positive(
            per_agent if per_agent is not None else self.max_per_agent_limit,
            self.max_per_agent_limit,
        )
        total = _positive(
            total if total is not None else self.max_total_limit,
            self.max_total_limit,
        )
        selected_batches = set(batches or ())
        selected_communes = set(communes or ())
        with self._lock:
            self._plans = {k:v for k,v in self._plans.items() if v['expires'] >= monotonic()}
            approved, reasons = self._check(ids, states, batches=batches, communes=communes)
            result = {'universe':len(ids), 'prechecked':len(approved), 'excluded':reasons,
                      'plan':[], 'token':None, 'canonical_metrics':{},
                      'portal':self.portal, 'cap_reoptimized':self.canonical_cap_supported}
            if not approved:
                return result
            metrics = self.distribute(trigger_source='yapo_ui_preview', dry_run=True,
                candidate_portal=self.portal, candidate_listing_ids=sorted(approved),
                target_executive_id=target_executive_id, batch_size=total,
                candidate_batch_ids=sorted(selected_batches),
                candidate_classifications=sorted(states),
                candidate_communes=sorted(selected_communes) if selected_communes else None,
                **({'max_per_agent':per_agent} if self.canonical_cap_supported else {}))
            if metrics == 0:
                return result
            if not isinstance(metrics, dict):
                raise RuntimeError('Respuesta de simulación incompatible')
            loads = Counter(); used=set(); plan=[]
            for p in metrics.get('selected_preview', []):
                lid, agent = str(p.get('listing_id') or ''), str(p.get('executive_id') or '')
                if (lid not in approved or lid in used or not agent or p.get('portal') != self.portal
                    or p.get('classification') not in states
                    or (target_executive_id is not None and agent != str(target_executive_id))):
                    raise RuntimeError('El plan canónico excede el alcance solicitado')
                used.add(lid)
                if loads[agent] >= per_agent or len(plan) >= total:
                    if self.canonical_cap_supported:
                        raise RuntimeError('El distribuidor excedió el límite solicitado')
                    continue
                loads[agent] += 1
                plan.append({'listing_id':lid,'executive_id':agent,
                             'executive':str(p.get('executive') or ''),
                             'classification':p['classification']})
            result['plan'] = [dict(p) for p in plan]
            result['canonical_metrics'] = {k:metrics.get(k) for k in (
                'evaluated','eligible_found','skipped_by_quality','skipped_by_capacity',
                'skipped_no_coverage','skipped_managed','skipped_by_phone',
                'skipped_stale_for_auto_distribution','skipped_capture_date_unavailable')}
            if plan:
                token=token_urlsafe(24)
                self._plans[token]={'expires':monotonic()+self.ttl,'plan':plan,'states':states,
                                    'batches':sorted(selected_batches),'communes':sorted(selected_communes)}
                result['token']=token
            return result

    def confirm(self, token):
        """Single-use preview token. Call only from an authorized POST after explicit UI confirmation.

        Canonical distributor still makes final atomic checks. An execution may
        be partial; no replacement IDs or recipients are added. Never retry an
        uncertain write automatically. Reconcile actual assignments before retry.
        """
        with self._lock:
            p = self._plans.pop(token, None)
            if not p or p['expires'] < monotonic():
                raise ValueError('Simulación inexistente, utilizada o vencida')
            groups=defaultdict(list)
            for row in p['plan']:
                groups[row['executive_id']].append(row['listing_id'])
            ids={x for group in groups.values() for x in group}
            approved,_=self._check(ids,p['states'],batches=p.get('batches'))
            if approved != ids:
                raise ValueError('Cambió la elegibilidad; vuelve a simular')
            results=[]
            for agent, group in groups.items():
                try:
                    assigned=self.distribute(trigger_source='yapo_ui_confirmed', dry_run=False,
                        candidate_portal=self.portal, candidate_listing_ids=group,
                        candidate_batch_ids=sorted(set(p.get('batches') or ())),
                        candidate_classifications=sorted(p['states']),
                        candidate_communes=sorted(set(p.get('communes') or ())) or None,
                        target_executive_id=agent, batch_size=len(group),
                        **({'max_per_agent':len(group)} if self.canonical_cap_supported else {}))
                    if isinstance(assigned,bool) or not isinstance(assigned,int) or not 0<=assigned<=len(group):
                        raise RuntimeError('Resultado canónico inesperado')
                    results.append({'executive_id':agent,'requested':len(group),'assigned':assigned})
                except Exception:
                    results.append({'executive_id':agent,'requested':len(group),'assigned':None,
                                    'status':'RECONCILIACION_REQUERIDA'})
                    break
            return {'requested':len(ids),'confirmed_count':sum(x['assigned'] or 0 for x in results),
                    'results':results,'complete':len(results)==len(groups) and all(x['assigned']==x['requested'] for x in results)}
