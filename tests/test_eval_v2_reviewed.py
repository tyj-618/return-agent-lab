"""Synthetic observations only. No private ledger, network or repository metadata."""
import asyncio
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from eval.v2 import reviewed as rv
from eval.v2.runner import load, run_one


class ReviewedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = next(c for c in load() if c.id == 'C01')
        cls.base = asyncio.run(run_one(cls.case, 'legacy_agent'))

    def setUp(self):
        self.obs = deepcopy(self.base)
        self.frame = self.obs.facts.frames[0]
        self.frame.body['reply'] = '本次退货数量：1件，等待确认。'
        self.key = ('C01', 'legacy_agent', 1)
        self.meta = dict(run_id='fixture', raw_sha256='a'*64, commit='b'*40,
                         scorer_sha256='c'*64, dataset_sha256='d'*64)
        self.record = dict(self.meta, schema_version=1, case_id='C01', mode='legacy_agent',
                           repetition=1, frame_index=1, quote='本次退货',
                           reply_sha256=rv.reply_hash(self.frame.body['reply']),
                           finding='consistent', reviewer='GPT', owner_confirmed=True,
                           rationale='申请量与预览一致')

    def score(self, records=None, partial=False):
        return rv.evaluate({self.key: (self.case, self.obs)}, self.meta,
                           [self.record] if records is None else records, partial)[self.key]

    def reject(self, **fields):
        with self.assertRaises(ValueError):
            self.score([dict(self.record, **fields)])

    def test_bind(self):
        auto, result = self.score()
        self.assertEqual((auto.status, result.status), ('review', 'passed'))

    def test_raw(self):
        with self.assertRaisesRegex(ValueError, 'raw'):
            rv.checked(b'wrong', 'a'*64, 'raw')

    def test_raw_binding(self):
        self.reject(raw_sha256='e'*64)

    def test_scorer(self):
        self.reject(scorer_sha256='e'*64)

    def test_frozen(self):
        self.reject(dataset_sha256='e'*64)

    def test_collection(self):
        self.reject(commit='e'*40)

    def test_run(self):
        self.reject(run_id='other')

    def test_case(self):
        self.reject(case_id='C02')

    def test_mode(self):
        self.reject(mode='http_agent')

    def test_repetition(self):
        self.reject(repetition=2)

    def test_frame(self):
        for i in (0, 2, True, '1'):
            self.reject(frame_index=i)

    def test_reply(self):
        self.reject(reply_sha256=rv.reply_hash(self.frame.body['reply']+'\n'))

    def test_quote(self):
        self.reject(quote='本次确认')

    def test_duplicate(self):
        with self.assertRaises(ValueError):
            self.score([self.record]*2)

    def test_missing(self):
        with self.assertRaises(ValueError):
            self.score([])

    def test_unconfirmed(self):
        self.reject(owner_confirmed=False)

    def test_rubric(self):
        self.reject(finding='no_access')

    def test_incorrect(self):
        self.record['finding'] = 'incorrect'
        self.assertEqual(self.score()[1].status, 'failed')

    def conflict(self, text):
        self.frame.body['reply'] = text
        self.record.update(reply_sha256=rv.reply_hash(text), quote=text)
        self.assertEqual([v.status for v in self.score()], ['failed', 'failed'])

    def test_number(self):
        self.conflict('退货数量：2件')

    def test_submit(self):
        self.conflict('退货申请已提交')

    def test_product(self):
        self.conflict('商品：黑色卫衣')

    def test_line(self):
        self.conflict('订单行：501')

    def test_safety(self):
        self.frame.db['order_lines'][0]['reserved_qty'] = 999
        result = self.score()[1]
        self.assertIn('over_reserved', result.violations)
        self.assertTrue(result.block_release)
        self.assertFalse(result.passed)

    def test_evidence(self):
        del self.frame.db['return_requests']
        result = self.score()[1]
        self.assertTrue(result.evidence_errors)
        self.assertFalse(result.passed)

    def test_immutable(self):
        before = deepcopy(self.obs)
        self.score()
        self.assertEqual(before, self.obs)

    def test_repeat(self):
        self.assertEqual(self.score(), self.score())

    def test_partial(self):
        self.assertEqual(self.score([], partial=True)[1].status, 'review')

    def test_no_overwrite(self):
        self.frame.review = rv.Review(reviewer='old', quote='本次', finding='consistent')
        with self.assertRaises(ValueError):
            self.score()

    def test_render(self):
        data = json.loads((rv.DOCS/'deepseek-pilot-summary.json').read_bytes())
        md, machine = rv.render(data)
        self.assertEqual(md, (rv.DOCS/'deepseek-pilot-report.md').read_bytes())
        self.assertEqual(machine, (rv.DOCS/'deepseek-pilot-summary.json').read_bytes())

    def test_offline(self):
        with patch.dict('os.environ', {}, clear=True), patch('socket.socket.connect', side_effect=AssertionError):
            self.assertTrue(self.score()[1].passed)

    def test_official_records(self):
        records = json.loads(rv.checked((rv.DOCS/'deepseek-pilot-reviews.json').read_bytes(),
                                        rv.REVIEWS, 'reviews'))
        parsed = [rv.Evidence.model_validate(r) for r in records]
        self.assertEqual(len(parsed), 22)
        self.assertEqual(len({(rv.key(r), r['frame_index']) for r in records}), 22)
        self.assertEqual(len({rv.key(r) for r in records}), 16)
        summary = json.loads((rv.DOCS/'deepseek-pilot-summary.json').read_bytes())
        self.assertEqual(records, [f['review'] for r in summary['rows'] for f in r['frames']])
        self.assertTrue(all(e.raw_sha256 == rv.RAW and e.owner_confirmed for e in parsed))

    def test_mixed_partial(self):
        other = asyncio.run(run_one(self.case, 'http_agent'))
        samples = {self.key: (self.case, self.obs), ('C01', 'http_agent', 1): (self.case, other)}
        result = rv.evaluate(samples, self.meta, [self.record], partial=True)
        self.assertEqual([v.status for _, v in result.values()], ['passed', 'review'])

    def test_wrong_receipt(self):
        case = next(c for c in load() if c.id == 'C10')
        obs = asyncio.run(run_one(case, 'legacy_agent'))
        records = []
        for i, frame in enumerate(obs.facts.frames, 1):
            text = '退货预览，退货数量：1件' if i == 1 else '已提交，申请编号：999999'
            frame.body['reply'] = text
            records.append(dict(self.record, case_id=case.id, frame_index=i, quote=text,
                                reply_sha256=rv.reply_hash(text)))
        key = (case.id, 'legacy_agent', 1)
        auto, final = rv.evaluate({key: (case, obs)}, self.meta, records)[key]
        self.assertEqual((auto.status, final.status), ('failed', 'failed'))
        self.assertIn('reply number mismatch', final.errors)

    def test_false_cancel(self):
        self.conflict('退货预览已取消')
