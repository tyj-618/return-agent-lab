"""Synthetic HTTP frames and the unchanged scorer, with no supplier."""
import asyncio
from copy import deepcopy
import unittest

from eval.v2.adapters import execute
from eval.v2.fixtures import database
from eval.v2.runner import judge
from paired.core import cases, plan
from paired.diagnostics import diagnostics, discrepancy, locate, verify_diagnostics
from tests.test_eval_v2_adapters import Script


class DiagnosticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = cases()
        c = cls.data['N11'][0]
        cls.case = c
        cls.t = c.expected_transitions[-1]
        cls.preview = dict(order_line_id=cls.t.line, quantity=cls.t.quantity, preview_id='p')
        with database(c) as env:
            obs = asyncio.run(execute('http_agent',env,c.current_user_id,c.turns,
                                      model=Script(*[dict(text='请补充信息') for _ in c.turns])))
        cls.row = dict(job=next(j for j in plan()['jobs'] if j['case_id']==c.id),
                       obs=obs.model_dump(mode='json'), verdict=judge(c,'http_agent',obs).model_dump(),events=[])

    def check(self, expected, **body):
        self.assertEqual(discrepancy(self.t,dict(reply='回复',**body),None),expected)

    def test_absent(self):
        self.check(['missing_expected_preview'])
        obs = deepcopy(self.row['obs'])
        del obs['facts']['frames'][-1]['body']['preview']
        self.assertIn('missing expected preview',locate(self.case,obs)['detail'])

    def test_null(self):
        self.check(['missing_expected_preview'],preview=None)
        self.assertEqual(locate(self.case,self.row['obs'])['category'],'scorer_exception')

    def test_empty(self):
        self.check(['damaged_observation'],preview={})

    def test_invalid_type(self):
        self.check(['damaged_observation'],preview='preview')

    def test_valid(self):
        self.check([],preview=self.preview)

    def test_line(self):
        self.check(['preview_binding'],preview=dict(self.preview,order_line_id=0))

    def test_quantity(self):
        self.check(['preview_binding'],preview=dict(self.preview,quantity=42))

    def test_unexpected(self):
        self.assertEqual(discrepancy(self.case.expected_transitions[0],
                                     dict(reply='回复',preview=self.preview),None),['unexpected_preview'])

    def test_rejection(self):
        t = self.data['N35'][0].expected_transitions[0]
        d = dict(reason=t.reason,line=t.line,quantity=t.quantity)
        body = dict(reply='不可办理',reason_code=t.reason)
        self.assertEqual(discrepancy(t,body,d),[])
        self.assertEqual(discrepancy(t,body,None),['missing_rejection_evidence'])

    def test_damage(self):
        obs = deepcopy(self.row['obs'])
        del obs['facts']['frames'][0]['db']
        self.assertEqual(locate(self.case,obs)['category'],'damaged_observation')

    def test_first_failure(self):
        record, = diagnostics([self.row],self.data).values()
        self.assertEqual(record['frame_index'],3)
        self.assertEqual(record['categories'],['missing_expected_preview','scorer_exception'])
        self.assertTrue(record['preview_present'] and record['preview_null'])

    def test_isolation(self):
        saved = deepcopy(self.row)
        rec, = diagnostics([self.row],self.data).values()
        self.assertIn('invalid evidence',rec['errors'])
        self.assertEqual(saved,self.row)

    def test_binding(self):
        for key in ('job_id','frame_index','categories'):
            d = diagnostics([self.row],self.data)
            next(iter(d.values()))[key] = 'changed'
            with self.assertRaisesRegex(ValueError,'diagnostic binding'):
                verify_diagnostics(d,[self.row],self.data)
