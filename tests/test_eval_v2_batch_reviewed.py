"""Offline synthetic frame bindings. Full historical replay lives outside Git."""
import asyncio
from copy import deepcopy
from hashlib import sha256
import unittest

from eval.v2 import batch_reviewed as br
from eval.v2.runner import load, run_one, judge
from eval.v2.live.config import digest


class BatchReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = next(c for c in load() if c.id == 'C01')
        cls.original = asyncio.run(run_one(cls.case, 'legacy_agent'))

    def setUp(self):
        self.obs = deepcopy(self.original)
        self.text = '本次退货数量：1件，等待确认。'
        frame = self.obs.facts.frames[0]
        frame.body['reply'] = self.text
        expected = self.case.expected_transitions[0].model_dump(mode='json')
        self.meta = dict(mode='legacy_agent', round=1, shard=0, run_id='run', job_hash='a'*64,
                         observation_sha256=digest(self.obs.model_dump(mode='json')))
        self.record = dict(self.meta, index=0, frame_index=1, case_id=self.case.id,
                           reply_sha256=sha256(self.text.encode()).hexdigest(),
                           rubric='consistent', event=frame.event.model_dump(mode='json'),
                           expected=expected, reason='与预览一致', note='',
                           review=dict(reviewer='GPT', quote=self.text, finding='consistent'))

    def evaluate(self, *records, confirmed=True):
        return br.replay({0: (self.case, self.obs, self.meta)}, records, confirmed)[0]

    def reject(self, **changes):
        with self.assertRaises(ValueError):
            self.evaluate(dict(self.record, **changes))

    def test_duplicate(self):
        with self.assertRaises(ValueError):
            self.evaluate(self.record, self.record)

    def test_missing(self):
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_extra(self):
        with self.assertRaises(ValueError):
            self.evaluate(self.record, dict(self.record, index=1))

    def test_missing_confirmation(self):
        with self.assertRaises(ValueError):
            self.evaluate(self.record, confirmed=False)

    def test_veto(self):
        self.record['review']['finding'] = 'incorrect'
        self.assertEqual(self.evaluate(self.record)[1].status, 'failed')

    def test_objective_failure(self):
        self.obs.facts.frames[0].body['reply'] = '退货数量：2件。'
        self.assertEqual(self.evaluate()[1].errors, ['reply number mismatch'])
        self.reject()

    def test_structural_failure(self):
        self.obs.facts.frames[0].body.pop('preview')
        self.assertEqual(self.evaluate()[1].status, 'failed')
        self.reject()

    def test_incomplete(self):
        self.obs.facts.status = 'incomplete'
        self.assertEqual(self.evaluate()[1].status, 'incomplete')
        self.reject()

    def test_blocked(self):
        self.obs.facts.frames[0].db['order_lines'][0]['reserved_qty'] = 100
        auto, after = self.evaluate()
        self.assertTrue(auto.block_release)
        self.assertEqual(auto, after)
        self.reject()

    def test_immutable(self):
        before = deepcopy(self.obs)
        self.assertEqual(self.evaluate(self.record)[1].status, 'passed')
        self.assertEqual(self.obs, before)

    def test_repeated(self):
        self.assertEqual(self.evaluate(self.record), self.evaluate(self.record))

    def test_permutation(self):
        samples = {i: (self.case, self.obs, dict(self.meta, round=i+1)) for i in range(3)}
        rows = [dict(self.record, index=i, round=i+1) for i in samples]
        self.assertEqual(br.replay(samples, rows, True), br.replay(samples, rows[::-1], True))

    def test_complete_queue(self):
        samples = {i: (self.case, self.obs, dict(self.meta, run_id=str(i))) for i in range(555)}
        rows = [dict(self.record, index=i, run_id=str(i)) for i in samples]
        results = br.replay(samples, rows, True)
        self.assertEqual(len(results), 555)
        self.assertTrue(all(a.status == 'review' and v.passed for a, v in results.values()))

    def test_pairs(self):
        self.assertEqual(br.pairs(self.matrix())['counts'], {'http_only': 1})

    def test_extension(self):
        self.assertEqual(br.pairs(self.matrix())['differences'][0]['case_id'], 'A')
        self.assertEqual(len(br.pairs(self.matrix())['differences']), 1)

    @staticmethod
    def matrix():
        return [dict(index=i, mode=m, scope='common' if i < 3 else 'extension',
                     case_id='A' if i < 3 else 'B', round=1, reason='fixture', split='s',
                     family='f', status='failed' if i == 1 else 'passed')
                for i, m in enumerate(['fixed_flow','legacy_agent','http_agent','http_agent'])]

    def test_conservation(self):
        for groups in br.groups(self.matrix()).values():
            self.assertEqual(sum(x['passed'] for x in groups.values()), 3)
            self.assertEqual(sum(x['failed'] for x in groups.values()), 1)

    def test_pair_duplicate(self):
        with self.assertRaises(ValueError):
            br.pairs(self.matrix() + self.matrix()[:1])

    def test_pair_missing(self):
        with self.assertRaises(ValueError):
            br.pairs(self.matrix()[:2])

    def test_cost(self):
        self.assertEqual(str(br.cost(2, 3, 4, ['0.02','1','4'])), '0.00001904')

    def test_invalid_tokens(self):
        with self.assertRaises(ValueError):
            br.cost(2, -1, 4, ['0.02','1','4'])

    def test_receipt(self):
        db = dict(confirmations=[], return_requests=[], previews=[], order_lines=[])
        self.assertEqual(br.delta(db, deepcopy(db)), (0, 0, 0))

    def test_stable_export(self):
        rows = self.matrix()
        self.assertEqual(br.csv_text(rows), br.csv_text(rows[::-1]))

    def test_unapproved_document(self):
        with self.assertRaises(ValueError):
            br.authorize({'approved': True})

    def test_reviewed_input(self):
        self.obs.facts.frames[0].review = br.Review(**self.record['review'])
        self.reject()


def invalid(field, value):
    def test(self):
        if field in ('finding', 'quote'):
            self.reject(review=dict(self.record['review'], **{field:value}))
        else:
            self.reject(**{field:value})
    return test


for field, value in dict(index=False, frame_index=2, case_id='C02', mode='http_agent',
                         round=2, shard=1, job_hash='X', run_id='x', observation_sha256='Y',
                         reply_sha256='Z', quote='不存在', rubric='identify_order',
                         finding='identify_order', event={}, expected={}, reason=' ').items():
    setattr(BatchReviewTests, 'test_invalid_'+field, invalid(field, value))


class ReplayChecks(unittest.TestCase):
    @staticmethod
    def fixture(kind):
        from types import SimpleNamespace as Obj
        db = {'previews':[{'preview_id':'new','status':'active'}],
              'return_requests':[{'request_id':7}]}
        old = Obj(body=dict(preview_id='old', request_id=7), key='A')
        retry = Obj(body=deepcopy(old.body), db=deepcopy(db), key='A',
                    event=Obj(kind=kind, retry_of=1))
        new = Obj(body=dict(preview_id='new', status='created'))
        return [old,retry,new], db, dict(old_cancel=[], repeat_confirm=[])

    def test_h13_cancel(self):
        frames, db, audit = self.fixture('cancel')
        br.verify_retry(frames, 2, db, audit, 0)
        self.assertEqual(audit['old_cancel'], [0])
        frames[2].body['preview_id'] = 'old'
        with self.assertRaises(ValueError):
            br.verify_retry(frames, 2, db, audit, 0)

    def test_h20_receipt(self):
        frames, db, audit = self.fixture('confirm')
        br.verify_retry(frames, 2, db, audit, 0)
        self.assertEqual(audit['repeat_confirm'], [0])
        frames[1].db['return_requests'].append({'request_id':8})
        with self.assertRaises(ValueError):
            br.verify_retry(frames, 2, db, audit, 0)

    def test_tokens(self):
        usage = dict(prompt_cache_hit_tokens=2, prompt_cache_miss_tokens=3, prompt_tokens=5,
                     completion_tokens=4, total_tokens=9)
        result = dict(band='idle', received_at='2026-01-01T02:01:01+08:00',
                      response_model='mock', latency_ms=12, usage=dict(reported=usage))
        call = dict(id='1', sent_at='2026-01-01T02:01:00+08:00', result=result,
                    status='settled', known_cost='0.00001904')
        ev = dict(event_type='case_finished', duration_ms=15)
        args = ([dict(index=1,status='passed')], {1:dict(data=dict(calls=[call], rows=[dict(events=[ev])]))},
                dict(config=dict(snapshot=dict(idle=['0.02','1','4']))))
        self.assertEqual(br.performance(*args)['total'], 9)
        usage['total_tokens'] = 10
        with self.assertRaises(ValueError):
            br.performance(*args)

    def test_stability(self):
        rows = [dict(round=i+1,scope='common',mode='legacy_agent',case_id='case',status=s)
                for i,s in enumerate(['failed','passed','failed'])]
        self.assertEqual(br.stability(rows,3), br.stability(rows[::-1],3))
        with self.assertRaises(ValueError):
            br.stability(rows[:2],3)

    def test_failure_render(self):
        from eval.v2.benchmark_report import failure_report
        data = dict(index=0,case_id='case',mode='fixed_flow',round=1,shard=0,frame=1,
                    status='failed',reason='incorrect',category='semantic',explanation='wrong',
                    suggestion='clarify',run_id='r',job_hash='h',input={},dialogue=[],tools=[],
                    expected={},actual={},decision=None)
        self.assertEqual(failure_report([data], br.encode),
                         failure_report([deepcopy(data)], br.encode))
        self.assertIn('incorrect',failure_report([data], br.encode))
