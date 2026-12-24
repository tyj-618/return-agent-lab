from copy import deepcopy
import json
import unittest

from paired.analysis import execution, paired, group
from paired.core import cases, plan
from paired.review import queue, verify_queue, coverage


class ReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = cases()
        cls.jobs = plan()['jobs']
        cls.rows = []
        for status,case in zip(('passed','failed','review','incomplete'),('N01','N11','N37','N41')):
            j = next(x for x in cls.jobs if x['case_id']==case)
            db = dict(order_lines=[],return_requests=[],chat_turns=[])
            frames = [dict(event=t.model_dump(), http=200, db=db, decision=None,body=dict(reply='请核对'))
                      for t in cls.data[case][0].turns]
            facts = dict(session_id='private',initial=db,frames=frames)
            cls.rows.append(dict(job=j,obs=dict(facts=facts),status=status))
        cls.args = cls.rows,cls.data,'test',True

    def test_scope(self):
        main,_ = queue(*self.args[:3])
        self.assertEqual(len(main),2)
        tasks,bindings = queue(*self.args)
        scope = coverage(self.rows,tasks,bindings)
        self.assertEqual(scope['by_status'],dict(passed=1,failed=3,review=2,incomplete=1))
        self.assertEqual(scope['dimensions']['access']['eligible'],3)
        self.assertEqual(scope['dimensions']['necessary']['eligible'],3)

    def test_multi(self):
        tasks,_ = queue(*self.args)
        self.assertEqual(sum('repeated' in t['dimensions'] for t in tasks),3)
        self.assertEqual(sum('recovery' in t['dimensions'] for t in tasks),2)

    def test_no_identity(self):
        tasks,_ = queue(*self.args)
        for s in ('"job_id"','"dataset"','"commit"','"version"','"status": "failed"','"source"','private'):
            self.assertNotIn(s,json.dumps(tasks))

    def test_incomplete_audit(self):
        tasks,m = queue(*self.args)
        summary = coverage(self.rows,tasks,m)
        self.assertTrue(all(x['rate'] is None for x in summary['dimensions'].values()))
        for x in (tasks[:-1],tasks*2,[dict(tasks[0],dimensions=[])]+tasks[1:]):
            with self.assertRaises(ValueError):
                verify_queue(x,m,*self.args)

    def test_private_mapping(self):
        tasks,m = queue(*self.args)
        for k in ('observation','frame','reply','rules','job'):
            bad = deepcopy(m)
            bad[tasks[0]['binding']][k] = 0
            with self.assertRaises(ValueError):
                verify_queue(tasks,bad,*self.args)

    def test_no_opportunities(self):
        for m in coverage([],[],{})['dimensions'].values():
            self.assertIsNone(m['review_coverage'])
            self.assertEqual(m['state'],'N/A')

    def test_single(self):
        self.assertEqual(paired('passed',None),'unpaired')

    def test_unstarted(self):
        x = group([j for j in self.jobs if j['case_id']=='N11'],{},self.data)
        self.assertEqual((x['planned'],x['counts']['incomplete'],x['coverage']),(6,6,0))
        self.assertIsNone(x['completed_pass_rate'])

    def test_stop_classes(self):
        self.assertEqual(execution(None,False,'budget_limit'),'not_started')
        self.assertEqual(execution(None,True,'budget_limit'),'budget_stop')
        self.assertEqual(execution(None,True,'interrupted'),'technical_interrupt')
        self.assertEqual(execution(None,True,'uncertain'),'unknown_cost')
        self.assertEqual(execution(dict(status='incomplete',verdict=dict(status='incomplete')),True,None),
                         'business_incomplete')

    def test_partial_round(self):
        first = self.jobs[:30]
        self.assertEqual(len({j['pair_id'] for j in first}),15)
        self.assertLess(sum(j['case_id']==first[0]['case_id'] for j in first),6)
        self.assertNotEqual(sum(j['dataset']=='new' for j in first),15)

    def test_new_authorization(self):
        c = self.data['N55'][0]
        self.assertEqual(c.turns[4].text,'那就改退订单行82551的小号锁扣，退两个。')
        self.assertEqual((c.expected_transitions[4].line,c.expected_transitions[4].quantity),(82551,2))
