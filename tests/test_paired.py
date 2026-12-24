"""Public offline fixtures only. Full dual-root execution is in the review bundle."""
from collections import Counter
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import json
import tempfile
import unittest

from eval.v2.live.shared import Limits, Pool, Stopped
from eval.v2.live.deepseek_price import quote
from paired.core import HISTORY, NEW, HERE, cases, digest, plan, verify_root, versions
from paired.analysis import bootstrap, latency, paired, rate, review, verify_queue, derive
from paired.run import check_ledger, recover, replay, export, validate


class Protocol(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = plan()
        cls.jobs = cls.p['jobs']
        cls.data = cases()

    def test_repeat(self):
        self.assertEqual(self.p,plan())
        self.assertFalse(self.p['authorization'])

    def test_unique(self):
        self.assertEqual(len({j['job_id'] for j in self.jobs}),720)
        self.assertEqual(len({j['pair_id'] for j in self.jobs}),360)

    def test_balance(self):
        for ds in ('history','new'):
            rows = [j for j in self.jobs if j['dataset']==ds]
            self.assertEqual(Counter(j['version'] for j in rows),{'A':180,'B':180})
            self.assertEqual(Counter(j['order'] for j in rows),{'AB':180,'BA':180})

    def test_complete_blocks(self):
        self.assertEqual(Counter(j['shard'] for j in self.jobs),dict.fromkeys(range(1,13),60))
        for a,b in zip(self.jobs[::2],self.jobs[1::2]):
            for k in ('case_id','pair_id','repetition','shard','scorer','dataset_hash','initial','model'):
                self.assertEqual(a[k],b[k])
            self.assertNotEqual(a['business'],b['business'])
            self.assertEqual(a['version']+b['version'],a['order'])

    def test_dataset(self):
        self.assertEqual(digest((HERE/'new.json').read_bytes()),NEW)
        new = [c for c,item in self.data.values() if item]
        self.assertEqual(len(new),60)
        self.assertEqual(sorted(Counter(c.family for c in new).values()),[6,6,6,8,8,8,8,10])
        self.assertGreaterEqual(sum(len(c.user_actions)>1 for c in new),30)

    def test_distinct_targets(self):
        self.assertNotIn('return_agent/preview_grounding.py',versions()['A']['files'])
        self.assertIn('return_agent/preview_grounding.py',versions()['B']['files'])

    def test_reject_modules(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                verify_root(Path(d),'B')
            with self.assertRaises(KeyError):
                verify_root(Path(d),'Z')

    def test_foreign_job(self):
        with self.assertRaisesRegex(ValueError,'job identity'):
            validate({'job':dict(self.jobs[0],source='different')},self.jobs[0],self.data)

    def test_no_opportunity(self):
        self.assertIsNone(rate(0,0))
        self.assertEqual(latency([None]),dict(n=0,missing=1,mean=None,p50=None,p95=None))

    def test_nearest_rank(self):
        self.assertEqual(latency([1,None,2,3,4])['p95'],4)
        self.assertEqual(latency([1,2,3,4])['p50'],2)

    def test_unpaired(self):
        self.assertEqual(paired(None,'failed'),'unpaired')
        self.assertEqual(paired('review','passed'),'review')
        self.assertEqual(paired('incomplete','failed'),'incomplete')

    def test_cluster(self):
        rows = [dict(case_id='sample',A='failed',B='passed')]*3
        self.assertEqual(bootstrap(rows)['percentile95'],[1,1])

    def test_blind(self):
        c,item = self.data['N01']
        j = next(j for j in self.jobs if j['case_id']=='N01')
        db = dict(order_lines=[],return_requests=[],chat_turns=[dict(messages_json='[]')])
        f = dict(body=dict(reply='请核对'),event=c.turns[0].model_dump(),db=db,decision=None)
        obs = dict(facts=dict(initial=db,session_id='example',frames=[f]))
        rows = [dict(job=j,obs=obs,status='review')]
        tasks,mapping = review(rows,self.data,'demo')
        self.assertNotIn('version',json.dumps(tasks))
        verify_queue(tasks,mapping,rows,self.data,'demo')
        for invalid in ([],tasks*2,[dict(tasks[0],reply='篡改')]):
            with self.assertRaises(ValueError):
                verify_queue(invalid,mapping,rows,self.data,'demo')


class Recovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.p = plan()
        self.db = Path(self.tmp.name)/'mock.sqlite'
        self.pool = Pool(self.db,Limits(**self.p['limits']),self.p['plan_hash'],history=HISTORY)
        self.addCleanup(self.pool.__exit__)
        self.pool.db.execute('CREATE TABLE progress(idx INTEGER PRIMARY KEY,body TEXT,hash TEXT)')
        self.key = self.p['jobs'][0]['job_id']+'/1'

    def move(self,state,charge=None):
        self.pool.move(self.key,0,1,state,'0.034096',charge)

    def test_reserve(self):
        self.assertEqual(quote(15000,512),Decimal('0.034096'))
        self.assertEqual(self.pool.funds()['project_left'],'19.50224782')

    def test_unknown(self):
        self.move('reserved')
        self.move('sent')
        recover(self.pool)
        recover(self.pool)
        self.assertEqual(self.pool.reason(),'uncertain')
        self.assertEqual(self.pool.funds()['held'],'0.034096')
        with self.assertRaises(Stopped):
            self.pool.move('other',1,1,'reserved','0.1')

    def test_unsent(self):
        self.move('reserved')
        recover(self.pool)
        self.assertEqual(self.pool.funds()['held'],'0')

    def test_local_pending(self):
        self.pool.db.execute('INSERT INTO progress(idx) VALUES(0)')
        self.move('reserved')
        self.move('sent')
        self.move('settled','0.001')
        recover(self.pool)
        self.assertEqual(self.pool.reason(),'interrupted')
        self.assertEqual(self.pool.funds()['known'],'0.001')
        self.assertEqual(replay(export(self.pool,self.p),self.p,cases()),[])

    def test_tamper(self):
        self.move('reserved')
        self.move('sent')
        self.move('settled','0.001')
        ledger = self.pool.export()
        check_ledger(ledger,self.p)
        ledger['changes'].pop(1)
        with self.assertRaises(ValueError):
            check_ledger(ledger,self.p)

    def test_overspend(self):
        self.move('reserved')
        self.move('sent')
        self.move('settled','4.01')
        self.assertEqual(self.pool.reason(),'overrun')
        self.assertEqual(self.pool.funds()['threshold_left'],'-0.01')

    def test_budget(self):
        with self.assertRaises(Stopped):
            self.pool.move(self.key,0,1,'reserved','4.01')

    def test_limit(self):
        with Pool(Path(self.tmp.name)/'one.sqlite',Limits(requests=1)) as pool:
            pool.move('first',0,1,'reserved','0.1')
            with self.assertRaises(Stopped):
                pool.move('second',1,2,'reserved','0.1')

    def test_wrong_plan(self):
        with self.assertRaises(ValueError):
            replay(dict(plan='wrong'),self.p,cases())

    def test_wrong_order(self):
        raw=export(self.pool,self.p)
        raw['records']=[dict(job=self.p['jobs'][1],body=None)]
        with self.assertRaisesRegex(ValueError,'ordering'):
            replay(raw,self.p,cases())
