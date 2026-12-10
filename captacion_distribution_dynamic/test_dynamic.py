import unittest
from datetime import datetime, timezone, timedelta
from collections import Counter
from .catalogo_lotes import BatchCatalog, executive_coverage, clean_ids
from .captacion_yapo_bridge import DistributionBridge
from .modulo_distribucion import DistributionModule

NOW=datetime.now(timezone.utc)

def row(i,b,portal='yapo',commune='macul',**kw):
    d=dict(listing_id=i,origen=portal,batch_id=b,comuna_slug=commune,
           classification={'state':'INCIERTO'},pipeline_complete=True,
           processing_state='CLASSIFIED',availability_status='ACTIVO',
           availability_checked_at=NOW,mongo_persisted_at=NOW,
           html_validation_status='OK',filter_status='PASA')
    d.update(kw);return d

def get(d,p):
    for k in p.split('.'):
        d=d.get(k) if isinstance(d,dict) else None
    return d

class Cursor(list):
    def limit(self,n):return Cursor(self[:n])

class Props:
    def __init__(self,rows):self.rows=rows
    def find(self,q,p):
        assert q.get('origen'), 'portal scope required'
        return Cursor(x for x in self.rows if x['origen']==q['origen'] and (
            any(get(x,k)==v for clause in q['$or'] for k,v in clause.items()) if '$or' in q else x['listing_id'] in q['listing_id']['$in']))
    def aggregate(self,pipeline,**kw):
        # Mock evaluates the dynamic marker scope, not MongoDB's aggregation engine.
        from .catalogo_lotes import MARKERS
        portal=pipeline[0]['$match']['origen']
        bounds=pipeline[3]['$match']['markers.observed_at']
        grouped={}
        for x in self.rows:
            if x['origen']!=portal:continue
            for marker,date in MARKERS:
                batch=get(x,marker); seen=get(x,date)
                if batch and seen and bounds['$gte']<=seen<=bounds['$lte']:
                    grouped.setdefault(batch,set()).add(x['listing_id'])
        return [{'_id':b,'recent_ids':len(ids)} for b,ids in grouped.items()]

class Users:
    def __init__(self,rows):self.rows=rows
    def find(self,q,p):return [x for x in self.rows if x['is_active']]

def agent(i,name,communes,active=True,rol='agente'):
    return {'_id':i,'nombre':name,'comunas_interes_norm':communes,'is_active':active,'rol':rol}

class DynamicTests(unittest.TestCase):
    def setUp(self):
        self.rows=[row('1','new_m1'),row('2','new_m1'),row('3','new_m2',commune='nunoa'),row('4','new_m2',commune='nunoa',last_discovery_batch_id='new_m1',discovered_at=NOW),row('1','other',portal='toctoc'),row('5','old',mongo_persisted_at=NOW-timedelta(days=40))]
        self.users=[agent('m','Mariela',['macul','nunoa']),agent('s','Susana',['macul','nunoa','vitacura']),agent('x','Inactiva',['macul'],False),agent('z','Supervisor',['macul'],True,'supervisor')]
        self.db={'propiedades_captacion':Props(self.rows),'usuarios':Users(self.users)}
        self.calls=[]
        def distributor(**kw):
            self.calls.append(kw)
            if not kw['dry_run']:return len(kw['candidate_listing_ids'])
            # Stand-in for canonical shared-territory planner, not CRM validation.
            cap=kw.get('max_per_agent',100);load=Counter(); plan=[]
            for lid in kw['candidate_listing_ids']:
                choices=[kw['target_executive_id']] if kw.get('target_executive_id') else ['m','s']
                choices=[x for x in choices if load[x]<cap]
                if not choices:break
                a=min(choices,key=lambda x:(load[x],x));load[a]+=1
                plan.append({'listing_id':lid,'executive_id':a,'executive':a,'portal':kw['candidate_portal'],'classification':'INCIERTO'})
                if len(plan)>=kw['batch_size']:break
            return {'selected_preview':plan}
        self.bridge=DistributionBridge(self.db,distributor,canonical_cap_supported=True)
        self.module=DistributionModule(self.db,{'yapo':self.bridge},lambda r:r['rol']=='agente')
    def test_new_commune_and_rescrape(self):
        self.assertEqual({x['_id'] for x in self.module.recent_batches('yapo')},{'new_m1','new_m2'})
        self.rows.append(row('6','tomorrow_new',commune='pudahuel'))
        self.assertIn('tomorrow_new',{x['_id'] for x in self.module.recent_batches('yapo')})
        self.assertEqual(self.module.catalog.resolve('yapo',['new_m1','new_m2'])['ids'],['1','2','3','4'])
    def test_shared_territory_and_caps(self):
        self.assertEqual(self.module.executives()['coverage']['macul'],['m','s'])
        p=self.module.preview('yapo',['new_m1','new_m2'],per_agent=2)
        self.assertEqual(Counter(x['executive_id'] for x in p['plan']),{'m':2,'s':2})
        self.assertEqual(len({x['listing_id'] for x in p['plan']}),4)
        self.assertTrue(p['cap_reoptimized']); self.assertTrue(self.calls[0]['dry_run'])
        self.assertEqual(self.calls[0]['max_per_agent'],2)
        self.assertEqual(self.module.confirm('yapo',p['token'])['confirmed_count'],4)
        self.assertTrue(all(x['candidate_listing_ids'] for x in self.calls))
    def test_inactive_and_supervisor(self):
        for a in ['x','z']:
            with self.assertRaises(ValueError):self.module.preview('yapo',['new_m1'],target_executive_id=a)
        self.assertFalse(self.calls)
    def test_preferences_updated(self):
        self.users[0]['comunas_interes_norm']=['san-miguel']
        self.assertEqual(self.module.executives()['coverage']['macul'],['s'])
    def test_empty_old_unknown_portal(self):
        for p,bs in [('yapo',[]),('yapo',['old']),('yapo',['not_real']),('toctoc',['other'])]:
            with self.assertRaises(ValueError):self.module.preview(p,bs)
        self.assertFalse(self.calls)
    def test_manifest_no_scope_expansion(self):
        c=BatchCatalog(self.db,manifest_resolver=lambda p,b:['1','missing'])
        r=c.resolve('yapo',['new_m1'])
        self.assertEqual(r['ids'],['1']);self.assertEqual(r['batches'][0]['missing_from_mongo'],1)
        self.assertEqual(r['batches'][0]['scope'],'MANIFEST_PARTIAL')
    def test_future_portal_explicit(self):
        c=BatchCatalog(self.db,enabled_portals=['yapo','toctoc'])
        self.assertEqual(c.resolve('toctoc',['other'])['ids'],['1'])
        self.assertEqual(c.resolve('yapo',['new_m1'])['ids'],['1','2','4'])
    def test_empty_manifest_intersection(self):
        m=DistributionModule(self.db,{'yapo':self.bridge},lambda r:r['rol']=='agente',lambda p,b:['not_here'])
        self.assertIsNone(m.preview('yapo',['new_m1'])['token']); self.assertFalse(self.calls)
    def test_invalid_ids(self):
        for v in [[],[''],[True], 'abc']:
            with self.assertRaises(ValueError):clean_ids(v)
    def test_cap_violation_fails(self):
        self.bridge.distribute=lambda **kw:{'selected_preview':[{'listing_id':x,'executive_id':'m','portal':'yapo','classification':'INCIERTO'} for x in kw['candidate_listing_ids']]}
        with self.assertRaises(RuntimeError):self.module.preview('yapo',['new_m1'],per_agent=1)

if __name__=='__main__':unittest.main()
