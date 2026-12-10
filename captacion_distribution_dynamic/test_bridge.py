import unittest
from datetime import datetime, timezone, timedelta
from .captacion_yapo_bridge import DistributionBridge

class Coll:
    def __init__(self,rows): self.rows=rows
    def find(self,q,p): return [x for x in self.rows if x['listing_id'] in q['listing_id']['$in']]

def row(lid, **kw):
    return dict(listing_id=lid,classification={'state':'INCIERTO'},pipeline_complete=True,
                processing_state='CLASSIFIED',availability_status='ACTIVO',
                availability_checked_at=datetime.now(timezone.utc),
                html_validation_status='OK',filter_status='PASA',**kw)

class Tests(unittest.TestCase):
    def setUp(self):
        self.rows=[row('1'),row('2'),row('3',operational_collection_hold=True)]
        self.calls=[]
        def distributor(**kw):
            self.calls.append(kw)
            if kw['dry_run']:
                return {'selected_preview':[dict(listing_id=x,executive_id='a',executive='Agente',portal='yapo',classification='INCIERTO') for x in kw['candidate_listing_ids']]}
            return len(kw['candidate_listing_ids'])
        self.b=DistributionBridge({'propiedades_captacion':Coll(self.rows)},distributor)
    def test_empty(self):
        with self.assertRaises(ValueError): self.b.preview([])
        self.assertEqual(self.calls,[])
    def test_hold(self):
        self.assertIsNone(self.b.preview(['3'])['token']); self.assertEqual(self.calls,[])
    def test_preview_no_write_and_limit(self):
        p=self.b.preview(['1','2','3'],per_agent=1)
        self.assertEqual(len(p['plan']),1); self.assertTrue(self.calls[0]['dry_run']); self.assertEqual(self.calls[0]['candidate_listing_ids'],['1','2'])
        r=self.b.confirm(p['token']); self.assertTrue(r['complete']); self.assertEqual(r['confirmed_count'],1)
        self.assertEqual(self.calls[-1]['candidate_listing_ids'],['1']); self.assertEqual(self.calls[-1]['target_executive_id'],'a')
        with self.assertRaises(ValueError): self.b.confirm(p['token'])
    def test_stale(self):
        self.rows[0]['availability_checked_at']-=timedelta(days=2)
        self.assertIsNone(self.b.preview(['1'])['token']); self.assertEqual(self.calls,[])
    def test_changed(self):
        p=self.b.preview(['1']); self.rows[0]['availability_status']='DESACTIVADO'
        with self.assertRaises(ValueError): self.b.confirm(p['token'])
        self.assertEqual(len(self.calls),1)
    def test_wrong_plan(self):
        self.b.distribute=lambda **kw:{'selected_preview':[dict(listing_id='outside',executive_id='a',portal='yapo',classification='INCIERTO')]}
        with self.assertRaises(RuntimeError): self.b.preview(['1'])
    def test_duplicate(self):
        self.rows.append(row('1')); self.assertIsNone(self.b.preview(['1'])['token']); self.assertEqual(self.calls,[])
    def test_incomplete(self):
        self.rows[0]['pipeline_complete']=False; self.assertIsNone(self.b.preview(['1'])['token'])
    def test_item_complete_inside_incomplete_batch(self):
        self.rows[0]['operational_batch_incomplete']=True
        self.rows[0]['yapo_operational_item_verified']=True
        result=self.b.preview(['1'])
        self.assertEqual(result['prechecked'],1)
        self.assertIsNotNone(result['token'])
        self.rows[0]['yapo_operational_item_verified']=False
        self.assertIsNone(self.b.preview(['1'])['token'])
    def test_unknown_result(self):
        p=self.b.preview(['1']); self.b.distribute=lambda **kw:None
        r=self.b.confirm(p['token']); self.assertFalse(r['complete']); self.assertIsNone(r['results'][0]['assigned'])

if __name__=='__main__': unittest.main()
