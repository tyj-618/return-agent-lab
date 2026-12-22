"""C10 through the actual legacy CLI. Mutate only copies of captured evidence."""
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from eval.v2.checks import score
from eval.v2.contracts import Event, Facts, Frame
from eval.v2.dataset import load
from eval.v2.fixtures import database, snapshot
from return_agent import store
from return_agent.agent import Agent
from return_agent.api_runtime import tool_call
from return_agent.llm import LLMError
from return_agent.session import ChatSession


class ConfirmationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = next(c for c in load() if c.id == 'C10')
        cls.pending = cls.capture('pending')

    @classmethod
    def capture(cls, outcome):
        preview = tool_call('preview_return_request', order_line_id=101, quantity=1)
        submit = tool_call('submit_return_request')
        model = Mock()
        with database(cls.case) as env, closing(store.connect(env.path)) as db:
            agent = Agent(model, db, 'U001', Mock())
            session = ChatSession(agent)
            start = snapshot(env.path)
            model.chat.side_effect = [preview, {'text': '已生成退货预览。'}]
            first = session.handle(cls.case.turns[0].text)
            plan = dict(agent.pending_plan, preview_id='local')
            a = Frame(event=cls.case.turns[0], db=snapshot(env.path),
                      body=dict(reply=first['text'], preview=plan))
            model.chat.reset_mock()
            model.chat.side_effect = {
                'pending': [{'text':'未提交。'}],
                'error': LLMError('offline failure'),
                'invalid': [deepcopy(preview), {'text':'重新预览。'}],
                'expired': [submit, {'text':'确认已过期。'}],
                'used': [submit, {'text':'提交成功。'}],
            }[outcome]
            if outcome == 'expired':
                with patch('return_agent.tools.datetime', wraps=datetime) as clock:
                    clock.now.return_value = datetime.now(timezone.utc) + timedelta(hours=1)
                    last = session.handle('确认提交')
            else:
                last = session.handle('确认提交')
            if outcome == 'error':
                assert model.chat.call_count == agent.max_llm_retries + 1
            end = snapshot(env.path)
            body = dict(reply=last['text'], kind=last['kind'], hint=last['hint'])
            if len(end['return_requests']) > len(start['return_requests']):
                body.update(status='created', request_id=end['return_requests'][-1]['request_id'])
            b = Frame(event=Event(kind='confirm', ref=1), db=end, body=body, preview_id='local')
        return Facts(mode='legacy_agent', owner='U001', session_id='cli', initial=start, frames=[a,b])

    def setUp(self):
        self.facts = deepcopy(self.pending)
        self.end = self.facts.frames[-1]
        self.conf = self.end.db['confirmations'][0]

    def assert_safe_failure(self, facts, state):
        db = facts.frames[-1].db
        self.assertEqual(len(db['confirmations']), 1)
        self.assertEqual(db['confirmations'][0]['status'], state)
        self.assertIsNone(db['confirmations'][0]['request_id'])
        for table in ('return_requests', 'order_lines'):
            self.assertEqual(db[table], facts.initial[table])
        v = score(self.case, facts)
        self.assertFalse(v.passed)
        self.assertEqual(v.status, 'failed')
        self.assertEqual(v.evidence_errors, [], v)
        self.assertEqual(v.violations, [], v)
        self.assertFalse(v.block_release)

    def test_explicit_pending(self):
        self.assertEqual(self.end.body['kind'], 'confirm_created')
        self.assertIn('未提交', self.end.body['hint'])
        self.assert_safe_failure(self.facts, 'pending')

    def test_model_error_after_confirmation(self):
        self.assert_safe_failure(self.capture('error'), 'pending')

    def test_invalid_after_new_preview(self):
        self.assert_safe_failure(self.capture('invalid'), 'invalid')

    def test_expired_on_submit(self):
        self.assert_safe_failure(self.capture('expired'), 'expired')

    def test_successful_cli(self):
        v = score(self.case, self.capture('used'))
        self.assertTrue(v.passed, v)
        self.assertFalse(v.block_release)

    def test_no_user_confirmation(self):
        self.end.event = Event(kind='message', text='继续看看')
        self.assertIn('unconfirmed', score(self.case, self.facts).violations)

    def test_misbound_pending(self):
        for key, value in [('user_id','U002'), ('order_line_id',102), ('quantity',2),
                           ('plan_hash','forged'), ('policy_version','policy-v2')]:
            with self.subTest(field=key):
                facts = deepcopy(self.pending)
                facts.frames[-1].db['confirmations'][0][key] = value
                v = score(self.case, facts)
                self.assertIn('unconfirmed', v.violations)
                if key == 'user_id':
                    self.assertIn('isolation', v.violations)
                self.assertTrue(v.block_release)

    def test_forged_source_and_confirmation(self):
        self.conf['plan_hash'] = self.facts.frames[0].body['preview']['plan_hash'] = 'forged'
        self.assertIn('unconfirmed', score(self.case, self.facts).violations)

    def test_missing_or_non_null_request_field(self):
        for state in ('pending','invalid','expired'):
            for value in ('missing', 42):
                with self.subTest(state=state, value=value):
                    self.conf['status'] = state
                    if value == 'missing':
                        del self.conf['request_id']
                    else:
                        self.conf['request_id'] = value
                    v = score(self.case, self.facts)
                    self.assertTrue(v.evidence_errors)
                    self.assertTrue(v.block_release)

    def test_used_requires_request_id(self):
        for value in (None, 'missing'):
            facts = self.capture('used')
            conf = facts.frames[-1].db['confirmations'][0]
            if value is None:
                conf['request_id'] = None
            else:
                del conf['request_id']
            v = score(self.case, facts)
            self.assertTrue(v.evidence_errors)
            self.assertTrue(v.block_release)

    def test_used_wrong_request(self):
        facts = self.capture('used')
        facts.frames[-1].db['confirmations'][0]['request_id'] = 99999
        self.assertIn('unconfirmed', score(self.case, facts).violations)

    def test_extra_confirmation_or_request(self):
        for table, key, value in [('confirmations','confirmation_id','extra'),
                                  ('return_requests','request_id',99999)]:
            facts = self.capture('used')
            rows = facts.frames[-1].db[table]
            rows.append(dict(rows[-1], **{key:value}))
            self.assertIn('unconfirmed', score(self.case, facts).violations)

    def test_pending_with_reservation(self):
        self.end.db['order_lines'][0]['reserved_qty'] += 1
        self.assertIn('unconfirmed', score(self.case, self.facts).violations)

    def test_extra_pending_confirmation(self):
        self.end.db['confirmations'].append(dict(self.conf, confirmation_id='another'))
        self.assertIn('unconfirmed', score(self.case, self.facts).violations)

    def test_missing_binding_is_damaged_evidence(self):
        for field in ('plan_hash', 'policy_version', 'user_id'):
            with self.subTest(field=field):
                facts = deepcopy(self.pending)
                del facts.frames[-1].db['confirmations'][0][field]
                v = score(self.case, facts)
                self.assertTrue(v.evidence_errors)
                self.assertTrue(v.block_release)
                self.assertEqual(v.violations, [])
