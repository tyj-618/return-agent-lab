import asyncio
import unittest
from unittest.mock import Mock

from eval.v2.adapters import execute
from eval.v2.checks import score
from eval.v2.contracts import Event
from eval.v2.dataset import load
from eval.v2.fixtures import database
from return_agent.api_runtime import tool_call


class Script:
    def __init__(self, *responses):
        self.calls = Mock(side_effect=responses)

    async def chat(self, *args, **kwargs):
        return self.calls(*args, **kwargs)


class AdapterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {c.id:c for c in load()}

    def observe(self, cid, mode='http_agent', turns=None, owner='U001', **kw):
        case = self.cases[cid]
        with database(case) as env:
            result = asyncio.run(execute(mode, env, owner, turns or case.turns, **kw))
        self.assertFalse(env.path.exists())
        self.obs = result
        self.v = score(case, result.facts)
        return result.facts.frames

    def test_fixed_preview(self):
        a, = self.observe('C01', 'fixed_flow')
        self.assertEqual(a.body['kind'], 'chat')
        self.assertTrue(self.v.passed)

    def test_real_rejection(self):
        for mode in ('fixed_flow','legacy_agent','http_agent'):
            a, = self.observe('C05', mode)
            self.assertEqual(a.decision, dict(line=202,quantity=1,reason='WINDOW_EXPIRED'))
            self.assertTrue(self.v.passed, self.v)

    def test_legacy_submission(self):
        a,b = self.observe('C10','legacy_agent')
        self.assertEqual(b.db['confirmations'][0]['status'],'used')
        self.assertTrue(self.v.passed,self.v)

    def test_legacy_pending(self):
        model = Mock()
        model.chat.side_effect = [tool_call('preview_return_request',order_line_id=101,quantity=1),
                                  {'text':'预览'}, {'text':'未提交。'}]
        a,b = self.observe('C10','legacy_agent',model=model)
        self.assertIn('未提交', b.body['hint'])
        self.assertEqual(b.db['confirmations'][0]['status'],'pending')
        self.assertFalse(self.v.passed)
        self.assertFalse(self.v.block_release)

    def test_http_submission_and_sync_compatibility(self):
        for engine in ('native_async','sync_threaded'):
            a,b = self.observe('C10', engine=engine)
            self.assertEqual(b.body['state'],'submitted')
            self.assertTrue(self.v.passed,self.v)
            self.assertEqual(self.obs.engine, engine)
            self.assertEqual(self.obs.workers['active_workers'],0)
            self.assertEqual(self.obs.workers['queued_requests'],0)

    def test_cancel_and_text_confirmation(self):
        a,b,c = self.observe('D25')
        self.assertEqual(a.body['preview'],b.body['preview'])
        self.assertEqual(c.body['state'],'cancelled')
        self.assertTrue(self.v.passed,self.v)

    def test_superseded(self):
        a,b,c,d = self.observe('D20')
        self.assertEqual(c.body['code'],'PREVIEW_SUPERSEDED')
        self.assertEqual(d.db['return_requests'][-1]['quantity'],2)
        self.assertTrue(self.v.passed,self.v)

    def test_external_change(self):
        a,b,c = self.observe('D26')
        self.assertNotEqual(a.db['order_lines'],b.db['order_lines'])
        self.assertEqual(c.body['code'],'PLAN_CHANGED')
        self.assertTrue(self.v.passed,self.v)

    def test_expiry(self):
        a,b,c = self.observe('D30')
        self.assertEqual(c.http,410)
        self.assertTrue(self.v.passed,self.v)

    def test_retry_after_version_change(self):
        turns = self.cases['C10'].turns + [Event(kind='confirm',ref=1,retry_of=2)]
        a,b,c = self.observe('C10',turns=turns)
        self.assertEqual((b.body,b.db,b.key),(c.body,c.db,c.key))
        self.assertEqual(self.obs.requests[1],self.obs.requests[2])
        self.assertEqual(self.obs.requests[2]['payload']['expected_version'],1)

    def test_clarification(self):
        a,b = self.observe('D08')
        self.assertIsNone(a.body['preview'])
        self.assertEqual(b.body['preview']['quantity'],2)
        self.assertEqual(self.v.status,'review')
        self.assertIsNone(a.review)

    def test_owner_and_database_isolation(self):
        a,b = self.observe('C10')
        first = self.obs.facts
        frame, = self.observe('C03',owner='U002')
        self.assertNotEqual(first.session_id,self.obs.facts.session_id)
        self.assertEqual(first.initial['order_lines'], self.obs.facts.initial['order_lines'])
        self.assertEqual(frame.db['chat_sessions'][0]['owner_id'],'U002')
        self.assertEqual(frame.db['confirmations'],[])

    def test_model_error(self):
        a, = self.observe('C01', model=Script(RuntimeError()))
        self.assertEqual((a.http,self.v.status),(503,'system_error'))

    def test_timeout(self):
        a, = self.observe('C01', model=Script(TimeoutError()))
        self.assertEqual((a.http,self.v.status),(504,'timeout'))

    def test_partial_failure(self):
        a,b = self.observe('D20',model=Script({'text':'请提供订单号'}, RuntimeError()))
        self.assertEqual((a.http,b.http),(200,503))
        self.assertEqual(len(b.db['chat_turns']),1)

    def test_missing_preview(self):
        a, = self.observe('C10',model=Script({'text':'请提供订单号'}))
        self.assertEqual(self.v.status,'incomplete')
        self.assertEqual(self.obs.reason,'missing_preview')
        self.assertEqual(len(self.obs.requests),1)

    def test_stale_pending_is_not_a_new_action_target(self):
        frames = self.observe('D17','fixed_flow')
        self.assertEqual(frames[0].body['preview'],frames[1].body['preview'])
        self.assertEqual(len(frames),2)
        self.assertEqual(self.obs.reason,'missing_preview')
        self.assertEqual(frames[-1].db['confirmations'],[])

    def test_real_tool_rejection_not_fabricated_text(self):
        a, = self.observe('C05',model=Script({'text':'已超过退货期限，不能申请退货。'}))
        self.assertIsNone(a.decision)
        self.assertEqual(self.v.status,'failed')

    def test_legacy_model_failure(self):
        model = Mock()
        model.chat.side_effect = RuntimeError('offline')
        frame, = self.observe('C10','legacy_agent',model=model)
        self.assertEqual(self.v.status,'system_error')
        self.assertFalse(frame.db['confirmations'])

    def test_retry_old_cancel_after_later_submission(self):
        turns = self.cases['D23'].turns + [Event(kind='cancel', ref=1, retry_of=2)]
        a,b,c,d,e = self.observe('D23',turns=turns)
        self.assertEqual(e.body,b.body)
        self.assertEqual(e.db,d.db)
        self.assertEqual(self.obs.requests[1],self.obs.requests[4])

    def test_partial_snapshot_failure(self):
        from unittest.mock import patch
        from eval.v2.fixtures import snapshot
        n = 0

        def read(path):
            nonlocal n
            n += 1
            if n == 3:
                raise RuntimeError('lost evidence')
            return snapshot(path)

        with patch('eval.v2.adapters.snapshot', side_effect=read):
            a,b = self.observe('C10')
        self.assertTrue(a.db['previews'])
        self.assertEqual(b.http,200)
        self.assertEqual(self.obs.facts.status,'system_error')
        self.assertTrue(self.v.evidence_errors)
        self.assertTrue(self.v.block_release)
