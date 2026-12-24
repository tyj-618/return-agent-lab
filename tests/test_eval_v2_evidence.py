"""Turn boundaries, terminal tool decisions and replay without trusting derived fields."""
import asyncio
import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from eval.v2.adapters import execute
from eval.v2.checks import score
from eval.v2.contracts import Event
from eval.v2.dataset import load
from eval.v2.fixtures import database
from eval.v2.replay import replay
from eval.v2.runner import run
from return_agent.api_runtime import tool_call
from tests.test_eval_v2_adapters import Script

PREVIEW = 'preview_return_request'
REJECT = '帮我退订单行 202 的 1 件。'
ACCEPT = '订单行 101 退 1 件。'


def message(text):
    return Event(kind='message', text=text)


class ToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.case = next(c for c in load() if c.id == 'C05')

    def observe(self, mode, turns, model=None):
        with database(self.case) as env:
            return asyncio.run(execute(mode, env, 'U001', turns, model=model)).facts

    def fixed(self, *events):
        return self.observe('fixed_flow', [message(e) if isinstance(e,str) else e for e in events]).frames

    def test_fixed_history(self):
        a,b,c = self.fixed(REJECT, '给我查一下。', ACCEPT)
        self.assertEqual(a.decision['reason'],'WINDOW_EXPIRED')
        for f,names in [(b,['query_orders']), (c,['query_orders',PREVIEW])]:
            self.assertIsNone(f.decision, f.decision)
            self.assertNotIn('reason_code',f.body)
            self.assertEqual([e['name'] for e in f.body['events']], names)
        self.assertEqual(c.body['preview']['order_line_id'],101)

    def test_fixed_rejections(self):
        a,b,c = self.fixed(REJECT, '订单行202退2件', '订单行201退1件')
        self.assertEqual([f.decision['quantity'] for f in (a,b,c)],[1,2,1])
        self.assertEqual(c.decision['reason'],'NOT_DELIVERED')
        self.assertEqual([len(f.body['events']) for f in (a,b,c)],[2,2,2])

    def test_fixed_cancel_no_calls(self):
        a,b,c = self.fixed(ACCEPT, REJECT, Event(kind='cancel',ref=1))
        self.assertEqual(c.body['events'],[])
        self.assertIsNone(c.decision)

    def test_fixed_submit_only(self):
        a,b,c = self.fixed(REJECT, ACCEPT, Event(kind='confirm',ref=2))
        self.assertEqual([e['name'] for e in c.body['events']],['submit_return_request'])
        self.assertIsNone(c.decision)

    def test_fixed_sessions_independent(self):
        self.fixed(REJECT)
        frame, = self.fixed('给我查一下。')
        self.assertEqual(len(frame.body['events']),1)
        self.assertIsNone(frame.decision)

    def sequence(self, mode, steps, batch=False, text=None):
        responses = [tool_call(PREVIEW,order_line_id=x[0],quantity=x[1]) if x else
                     tool_call('query_orders') for x in steps]
        if batch:
            responses = [dict(tool_calls=[r['tool_calls'][0] for r in responses])]
        responses.append({'text':'已超过退货期限，不能申请退货。'})
        model = Script(*responses) if mode=='http_agent' else Mock()
        if mode=='legacy_agent':
            model.chat.side_effect = responses
        facts = self.observe(mode,[message(text)] if text else self.case.turns,model)
        self.assertEqual(facts.status, 'completed')
        frame, = facts.frames
        if mode=='http_agent':
            msgs = json.loads(frame.db['chat_turns'][-1]['messages_json'])
            self.assertEqual(sum(m['role']=='tool' for m in msgs),len(steps))
        else:
            self.assertEqual(len(frame.body['events']),len(steps))
        return frame,score(self.case,facts)

    def test_terminal_qty_both_directions(self):
        for mode in ('http_agent','legacy_agent'):
            for q in (1,2):
                with self.subTest(mode=mode,q=q):
                    f,v = self.sequence(mode,[(202,3-q),(202,q)])
                    self.assertEqual((f.decision['quantity'],v.passed),(q,q==1))

    def test_same_reason_different_lines(self):
        for mode in ('http_agent','legacy_agent'):
            # HTTP only binds a refusal to the user's explicit target.
            text = '帮我退订单行99999的1件' if mode=='http_agent' else None
            f,_ = self.sequence(mode,[(501,1),(99999,1)],text=text)
            self.assertEqual(f.decision,dict(line=99999,quantity=1,reason='FORBIDDEN'))

    def test_different_reasons(self):
        for mode in ('http_agent','legacy_agent'):
            f,_ = self.sequence(mode,[(202,1),(201,1)])
            self.assertEqual(f.decision['reason'],'NOT_DELIVERED')

    def test_success_clears_reason(self):
        for mode in ('legacy_agent','http_agent'):
            with self.subTest(mode=mode):
                f,_ = self.sequence(mode,[(202,1),(101,1)],text=ACCEPT)
                self.assertEqual(f.body['preview']['order_line_id'],101)
                self.assertIsNone(f.decision)
                self.assertIsNone(f.body.get('reason_code'))

    def test_rejection_retains_only_legacy_plan(self):
        for mode in ('legacy_agent','http_agent'):
            f,_ = self.sequence(mode,[(101,1),(202,1)])
            self.assertEqual(f.decision['reason'],'WINDOW_EXPIRED')
            self.assertEqual(bool(f.body.get('preview')),mode=='legacy_agent')

    def test_batch_repeated_and_query(self):
        for mode in ('http_agent','legacy_agent'):
            for batch in (True,False):
                with self.subTest(mode=mode,batch=batch):
                    f,v = self.sequence(mode,[(202,2),None,(202,1),(202,1)],batch)
                    self.assertEqual(f.decision['quantity'],1)
                    self.assertTrue(v.passed,v)


def tamper(path, mode, case_id, mutate):
    raw = path/'observations.jsonl'
    rows = list(map(json.loads,raw.read_bytes().splitlines()))
    target = next(o for o in rows if (o['case_id'],o['mode'])==(case_id,mode))
    mutate(target['facts']['frames'])
    raw.write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in rows),encoding='utf8')
    meta = path/'metadata.json'
    data = json.loads(meta.read_bytes())
    data['artifacts'][raw.name] = hashlib.sha256(raw.read_bytes()).hexdigest()
    meta.write_text(json.dumps(data),encoding='utf8')


def edit_messages(frames, mutate):
    row = frames[-1]['db']['chat_turns'][-1]
    msgs = json.loads(row['messages_json'])
    mutate(msgs)
    row['messages_json'] = json.dumps(msgs,ensure_ascii=False)


def change_args(messages, **changes):
    fn = messages[-3]['tool_calls'][0]['function']
    fn['arguments'] = json.dumps(dict(json.loads(fn['arguments']),**changes))


class SemanticReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.cases = [c for c in load() if c.id in ('C01','C05','D16')]
        cls.original = asyncio.run(run(cls.root,cls.cases))
        replay(cls.original,cls.cases)

    def reject(self, mutate, mode='http_agent', cid='C05'):
        dest = Path(self.enterContext(tempfile.TemporaryDirectory()))/'copy'
        shutil.copytree(self.original,dest)
        tamper(dest,mode,cid,mutate)
        with self.assertRaisesRegex(ValueError,'tool evidence'):
            replay(dest,self.cases)

    def test_digest_updated_quantity(self):
        self.reject(lambda f:edit_messages(f,lambda m:change_args(m,quantity=2)))

    def test_line(self):
        self.reject(lambda f:edit_messages(f,lambda m:change_args(m,order_line_id=201)))

    def test_wrong_name(self):
        self.reject(lambda f:edit_messages(f,lambda m:m[-3]['tool_calls'][0]['function'].update(name='query_orders')))

    def test_code(self):
        def alter(msgs):
            result = json.loads(msgs[-2]['content'])
            result['error']['code'] = 'NOT_DELIVERED'
            msgs[-2]['content'] = json.dumps(result)
        self.reject(lambda f:edit_messages(f,alter))

    def test_removed_result(self):
        self.reject(lambda f:edit_messages(f,lambda m:m.pop(-2)))

    def test_wrong_call_id(self):
        self.reject(lambda f:edit_messages(f,lambda m:m[-2].update(tool_call_id='unknown')))

    def test_derived_only(self):
        self.reject(lambda f:f[0]['decision'].update(quantity=2))

    def test_response_reason(self):
        self.reject(lambda f:f[0]['body'].update(reason_code='OTHER'))

    def test_cli_args(self):
        for mode in ('fixed_flow','legacy_agent'):
            self.reject(lambda f:f[0]['body']['events'][-1]['args'].update(quantity=2), mode)

    def test_cli_history_inserted(self):
        self.reject(lambda f:f[1]['body']['events'].extend(f[0]['body']['events']),'fixed_flow','D16')

    def test_success_with_rejection(self):
        self.reject(lambda f:f[0]['body'].update(reason_code='WINDOW_EXPIRED'),'legacy_agent','C01')


class PureTests(unittest.TestCase):
    def test_last_business_event_and_reset(self):
        from eval.v2.adapters.evidence import terminal
        a = dict(name=PREVIEW,status='error',args=dict(order_line_id=202,quantity=1),
                 category='business',code='WINDOW_EXPIRED')
        b = dict(a,args=dict(order_line_id=202,quantity=2))
        self.assertEqual(terminal([a,b]),dict(line=202,quantity=2,reason='WINDOW_EXPIRED'))
        self.assertIsNone(terminal([a,dict(b,status='ok',code=None,category=None)]))
        self.assertIsNone(terminal([a,dict(b,category='system',code='TIMEOUT')]))
        self.assertIsNone(terminal([]))

    def test_artificial_message_pairing(self):
        from eval.v2.adapters.evidence import http_events, terminal
        def call(key,qty):
            return dict(id=key,type='function',function=dict(name=PREVIEW,
                        arguments=json.dumps(dict(order_line_id=202,quantity=qty))))
        def result(key):
            return dict(role='tool',tool_call_id=key,content=json.dumps(dict(ok=False,data=None,
                        error=dict(category='business',code='WINDOW_EXPIRED'))))
        start = dict(role='assistant',tool_calls=[call('a',2),call('b',1)])
        self.assertEqual(terminal(http_events([start,result('a'),result('b')]))['quantity'],1)
        for tail in ([result('a')], [result('a'),result('a')], [result('b'),result('a')]):
            with self.assertRaises(ValueError):
                http_events([start,*tail])

    def test_non_preview_cannot_return_a_plan(self):
        from eval.v2.adapters.evidence import http_events
        messages = [dict(role='assistant',tool_calls=[dict(id='x',type='function',
                    function=dict(name='query_orders',arguments='{}'))]),
                    dict(role='tool',tool_call_id='x',content=json.dumps(dict(ok=True,error=None,
                    data=dict(plan=dict(order_line_id=101,quantity=1)))))]
        with self.assertRaises(ValueError):
            http_events(messages)

    def test_empty_arguments_rejected(self):
        from eval.v2.adapters.evidence import terminal
        with self.assertRaises(ValueError):
            terminal([dict(name=PREVIEW,status='error',args={},category='business',code='FORBIDDEN')])

    def test_duplicate_id_in_batch(self):
        from eval.v2.adapters.evidence import http_events
        call = dict(id='x',type='function',function=dict(name='query_orders',arguments='{}'))
        with self.assertRaisesRegex(ValueError,'duplicate'):
            http_events([dict(role='assistant',tool_calls=[call,call])])
