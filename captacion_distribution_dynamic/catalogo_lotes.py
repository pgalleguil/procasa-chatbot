"""Discover recent batches dynamically from MongoDB, with exact server-side scope.
No mutations, network requests to portals, or fixed communes/batch names.
"""
from datetime import datetime, timezone, timedelta
from collections import defaultdict

MARKERS = (
    ('batch_id', 'mongo_persisted_at'),
    ('last_discovery_batch_id', 'discovered_at'),
    ('last_processing_batch_id', 'last_processing_at'),
    ('mongo_last_acknowledged_batch_id', 'mongo_persisted_at'),
    ('yapo_batch_classification.batch_id', 'yapo_batch_classification.classified_at'),
)
STATES = frozenset({'DUEÑO_SEGURO', 'DUEÑO_PROBABLE', 'INCIERTO'})


def clean_ids(values, max_ids=10000):
    if isinstance(values, (str, bytes)):
        raise ValueError('Se requiere una lista de identificadores')
    ids = set()
    for v in values:
        if isinstance(v, bool) or not isinstance(v, (str, int)):
            raise ValueError('Identificador inválido')
        v = str(v).strip()
        if not v or len(v) > 300:
            raise ValueError('Identificador vacío o demasiado largo')
        ids.add(v)
        if len(ids) > max_ids:
            raise ValueError('Alcance excesivo; seleccionar menos lotes')
    if not ids:
        raise ValueError('Alcance vacío; no ejecutar distribución')
    return ids


class BatchCatalog:
    def __init__(self, db, *, enabled_portals=('yapo',), manifest_resolver=None):
        self.db = db
        self.portals = frozenset(enabled_portals)
        self.manifest_resolver = manifest_resolver
        if not self.portals or any(not isinstance(p,str) or not p.strip() for p in self.portals):
            raise ValueError('Configurar portales habilitados en el servidor')

    def _portal(self, portal):
        if portal not in self.portals:
            raise ValueError('Portal no habilitado')
        return portal

    def discover(self, portal, *, days=14, now=None):
        portal = self._portal(portal)
        if isinstance(days,bool) or not isinstance(days,int) or not 1 <= days <= 90:
            raise ValueError('Ventana de 1 a 90 días')
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(days=days)
        # Marker and timestamp are paired; an old batch marker must not inherit a
        # date from a different marker. batch_id/persisted_at is a legacy fallback.
        pipeline = [
            {'$match': {'origen': portal}},
            {'$project': {'listing_id':1,
              'commune': {'$cond':[{'$and':[{'$ne':['$comuna_slug',None]},{'$ne':['$comuna_slug','']}]},
                                  '$comuna_slug',{'$ifNull':['$comuna','']}]},
              'state':{'$cond':[{'$in':['$yapo_batch_classification.state',sorted(STATES)]},'$yapo_batch_classification.state','$classification.state']} if portal=='yapo' else '$classification.state',
              'markers':[{'batch':'$'+m, 'observed_at':{'$convert':{'input':'$'+d,'to':'date','onError':None,'onNull':None}}} for m,d in MARKERS]}},
            {'$unwind':'$markers'},
            {'$match':{'markers.batch':{'$type':'string','$ne':''},'markers.observed_at':{'$gte':cutoff,'$lte':now},'listing_id':{'$exists':True,'$nin':[None,'']}}},
            {'$group':{'_id':{'batch':'$markers.batch','id':'$listing_id'},'observed_at':{'$max':'$markers.observed_at'},'state':{'$first':'$state'},'commune':{'$first':'$commune'}}},
            {'$group':{'_id':'$_id.batch','latest_observed_at':{'$max':'$observed_at'},'recent_ids':{'$sum':1},'potential':{'$sum':{'$cond':[{'$in':['$state',sorted(STATES)]},1,0]}},'communes':{'$addToSet':'$commune'}}},
            {'$sort':{'latest_observed_at':-1,'_id':1}}, {'$limit':501},
        ]
        rows=list(self.db['propiedades_captacion'].aggregate(pipeline, maxTimeMS=15000))
        if len(rows)>500:
            raise ValueError('Demasiados lotes; reducir ventana de búsqueda')
        return [dict(row, portal=portal, scope='RECENT_MARKER_OBSERVATIONS') for row in rows]

    def resolve(self, portal, batches, *, days=14):
        portal=self._portal(portal)
        batches=clean_ids(batches,500)
        visible={str(r['_id']) for r in self.discover(portal,days=days)}
        if not batches <= visible:
            raise ValueError('Lote no pertenece al catálogo reciente; actualizar selección')
        all_ids=set(); audit=[]
        for b in sorted(batches):
            q={'origen':portal,'$or':[{m:b} for m,_ in MARKERS]}
            rows=self.db['propiedades_captacion'].find(q,{'listing_id':1}).limit(10001)
            vals=[r.get('listing_id') for r in rows if r.get('listing_id') not in (None,'')]
            if len(vals)>10000:
                raise ValueError('Lote demasiado grande; usar un alcance acotado')
            ids={str(v).strip() for v in vals if str(v).strip()}
            expected=self.manifest_resolver(portal,b) if self.manifest_resolver else None
            if expected is not None:
                expected=clean_ids(expected)
                missing=expected-ids; outside=ids-expected
                # Never silently include marker-only IDs outside authoritative manifest.
                ids &= expected
                scope='MANIFEST_RECONCILED' if not missing and not outside else 'MANIFEST_PARTIAL'
            else:
                missing=set();outside=set();scope='MONGO_ASSOCIATED_ONLY'
            audit.append({'batch':b,'scope':scope,'ids':len(ids),'missing_from_mongo':len(missing),'outside_manifest':len(outside)})
            all_ids |= ids
            if len(all_ids)>10000:
                raise ValueError('Selección demasiado grande; acotar lotes')
        return {'portal':portal,'ids':sorted(all_ids),'unique_count':len(all_ids),'batch_memberships':sum(x['ids'] for x in audit),'batches':audit}


def executive_coverage(db, canonical_is_agent):
    """Live roster; the CRM predicate, not a list of names, controls eligibility."""
    result=[]; coverage=defaultdict(list)
    for row in db['usuarios'].find({'is_active':True},{'nombre':1,'rol':1,'role':1,'is_active':1,'comunas_interes':1,'comunas_interes_norm':1,'captacion_enabled':1,'is_captacion_agent':1,'ejecutivo_captacion':1,'can_receive_captacion':1}):
        if not canonical_is_agent(row):
            continue
        communes=sorted({c.strip() for c in (row.get('comunas_interes_norm') or []) if isinstance(c,str) and c.strip()})
        if not communes:
            continue
        eid=str(row['_id']); name=str(row.get('nombre') or eid)
        result.append({'id':eid,'nombre':name,'comunas':communes})
        for c in communes:
            coverage[c].append(eid)
    return {'executives':sorted(result,key=lambda r:r['nombre'].casefold()),'coverage':{c:sorted(ids) for c,ids in sorted(coverage.items())}}
