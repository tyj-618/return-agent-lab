"""Re-seal temporary R09 observations before testing semantic rejection."""
import asyncio
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock

from eval.v2.adapters import execute
from eval.v2.dataset import load
from eval.v2.fixtures import database
from eval.v2.metrics import usage
from eval.v2.replay import rebuild, replay
from eval.v2.runner import run, digest, encode
from eval.v2.telemetry import Recorder
from eval.v2.verify_events import check_frame
from return_agent.llm import LLMError, _normalize


def reseal(path, change, cases=None, mode='legacy_agent', cid='C01'):
    raw = path/'telemetry.jsonl'
    meta = path/'metadata.json'
    m = json.loads(meta.read_bytes())
    events = list(map(json.loads, raw.read_bytes().splitlines()))
    selected = [e for e in events if (e['case_id'],e['mode'])==(cid,mode)]
    change(selected)
    raw.write_text(''.join(map(encode,events)),encoding='utf8')
    m['artifacts'][raw.name] = digest(raw)
    meta.write_text(encode(m),encoding='utf8')
    out = path/'recomputed'
    rebuild(path,out,cases)
    for p in out.iterdir():
        shutil.copyfile(p,path/p.name)
        m['artifacts'][p.name] = digest(p)
    meta.write_text(encode(m),encoding='utf8')
    replay(path,cases)


def shift(events, amount=-100, frame=1):
    for e in events:
        if e.get('step') is not None and e['frame_index']==frame:
            e['step'] += amount


def fake_retry(events):
    shift(events,-1)
    events[2].update(step=1, outcome='error',exception='LLMError')
    events[3]['step'] = 1
    events[4]['attempt_index'] = 2


class ReviewEvidence(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.cases = [c for c in load() if c.id in ('C01','C10') or c.family=='combined'
                     or any(t.kind=='advance' for t in c.turns)]
        cls.original = asyncio.run(run(cls.root,cls.cases))

    def check(self, change, error=None, **opts):
        with tempfile.TemporaryDirectory() as d:
            path = shutil.copytree(self.original,Path(d)/'data')
            if error:
                with self.assertRaisesRegex(ValueError,error):
                    reseal(path,change,self.cases,**opts)
            else:
                reseal(path,change,self.cases,**opts)

    def test_model_larger_than_agent(self):
        self.check(lambda e:e[2].update(duration_ms=1000000),'duration')

    def test_tool_larger_than_agent(self):
        self.check(lambda e:e[3].update(duration_ms=1000000),'duration',mode='http_agent')

    def test_sum_larger_than_agent(self):
        def change(e):
            for item in e[2:7]:
                item['duration_ms'] = e[7]['duration_ms']/4
        self.check(change,'duration')

    def test_parent_boundaries(self):
        for i,k,mode in [(7,'duration_ms','legacy_agent'),(8,'worker_ms','http_agent'),
                         (8,'queue_ms','http_agent'),(8,'duration_ms','legacy_agent'),
                         (9,'duration_ms','legacy_agent')]:
            with self.subTest(i=i,k=k):
                self.check(lambda e:e[i].update({k:1000000}),'duration',mode=mode)

    def test_zero_and_roundoff(self):
        def zero(events):
            for e in events:
                if 'duration_ms' in e:
                    e['duration_ms'] = 0
        self.check(zero)
        def near(e):
            e[7]['duration_ms'] = sum(x['duration_ms'] for x in e[2:7])-1e-10
        self.check(near)
        replay(self.original,self.cases)

    def test_negative_step(self):
        self.check(shift,'step')

    def test_tool_after_failed_attempt(self):
        self.check(fake_retry,'failed|tool')

    def test_step_types_jump_and_cross_frame(self):
        for i,k in [(2,'step'),(2,'attempt_index'),(3,'step'),(7,'step')]:
            with self.subTest(i=i):
                self.check(lambda e:e[i].update({k:True}),'step|attempt')
        self.check(lambda e:shift(e,1),'step')
        self.check(lambda e:shift(e,-3,2),'step',cid='C10')
        self.check(lambda e:shift(e,3,1),'step',mode='http_agent')

    def test_bad_attempt_binding_and_stop(self):
        self.check(lambda e:e[4].update(attempt_index=2),'attempt')
        self.check(lambda e:e[3].update(step=2),'tool|step')
        self.check(lambda e:e[7].update(exception='LLMError'),'stop|answer')
        self.check(lambda e:e[6].update(outcome='error',exception='LLMError'),'answer|stop')

    def test_split_and_family(self):
        text = (self.original/'report.md').read_text()
        self.assertIn('集合 · legacy',text)
        self.assertIn('类别 · legacy',text)
        self.assertNotIn('0/0',text)
        self.assertIn('N/A',text)


PRICE = dict(provider='synthetic',model='fake',currency='TEST',pricing_version='v1',
             unit_tokens=1000,input_price='1',output_price='2')
BASE = dict(prompt_tokens=12,completion_tokens=3,total_tokens=15)


class ReviewChain(unittest.TestCase):
    def capture(self, script, name='fake'):
        c = next(c for c in load() if c.id=='C01')
        model = Mock(model=name)
        model.chat.side_effect = script
        with database(c) as env, Recorder('test',c.id,'legacy_agent') as r:
            obs = asyncio.run(execute('legacy_agent',env,c.current_user_id,c.turns,model=model))
        return obs.facts.frames[0], r.events[1:-1]

    def measure(self, fields):
        _,events = self.capture([dict(text='ok',usage=fields)])
        event = events[1]
        return event,usage([event],PRICE)

    def test_cached_chain(self):
        event,stats = self.measure(dict(BASE,cached_tokens=1))
        self.assertIsNone(stats['cost'])
        self.assertEqual(event['cached_tokens'],1)
        self.assertEqual(stats['total_tokens'],15)

    def test_unknown_vs_zero(self):
        for extras,expected in [({},None),({'cached_tokens':0},None),
                                ({'cached_tokens':0,'reasoning_tokens':0},'0.018')]:
            _,stats = self.measure(dict(BASE,**extras))
            self.assertEqual(stats['cost'],expected)

    def test_normalized_details_chain(self):
        raw = Obj(choices=[Obj(message=Obj(content='ok',tool_calls=[]),finish_reason='stop')],
                  usage=Obj(**BASE,prompt_tokens_details=Obj(cached_tokens=0),
                            completion_tokens_details=Obj(reasoning_tokens=2)))
        event,stats = self.measure(_normalize(raw)['usage'])
        self.assertEqual((event['cached_tokens'],event['reasoning_tokens'],event['total_tokens']),(0,2,15))
        self.assertIsNone(stats['cost'])

    def test_bad_subsets_and_partial_totals(self):
        for fields in [dict(completion_tokens=None,total_tokens=5),dict(prompt_tokens=None,total_tokens=1),
                       dict(cached_tokens=13),dict(reasoning_tokens=4),dict(cached_tokens=True),
                       dict(reasoning_tokens=-1),dict(cached_tokens='1'),dict(reasoning_tokens=1.5),
                       dict(prompt_tokens=None,completion_tokens=None,cached_tokens=13,reasoning_tokens=3)]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.measure(dict(BASE,**fields))

    def test_real_retries_and_exhaustion(self):
        for script in ([LLMError(),dict(text='ok')],[LLMError()]*3,[TimeoutError()]):
            frame,events = self.capture(script,'offline_rules_v1')
            check_frame('legacy_agent',frame,events)
            if len(script)>1:
                events[1]['exception']='ValueError'
                with self.assertRaises(ValueError):
                    check_frame('legacy_agent',frame,events)

    def test_failure_stop_is_not_success(self):
        frame,events = self.capture([LLMError()]*3,'offline_rules_v1')
        events[-2]['stop_reason']='final_answer'
        with self.assertRaises(ValueError):
            check_frame('legacy_agent',frame,events)

    def test_before_chat_budget_and_external_time(self):
        from unittest.mock import patch
        with patch('return_agent.agent.Agent.timeout_seconds',0):
            frame,events = self.capture([],'offline_rules_v1')
        self.assertEqual(events[1]['stop_reason'],'timeout')
        check_frame('legacy_agent',frame,events)
        c = next(c for c in load() if any(e.kind=='advance' for e in c.turns))
        with database(c) as env, Recorder('test',c.id,'http_agent') as r:
            obs = asyncio.run(execute('http_agent',env,c.current_user_id,c.turns))
        for i,f in enumerate(obs.facts.frames,1):
            block = [e for e in r.events if e['frame_index']==i and e['event_type']!='case_finished']
            check_frame('http_agent',f,block)
            if f.event.external:
                self.assertIsNone(block[-1]['duration_ms'])

    def test_timeout_and_cancel_allow_background(self):
        from eval.v2.contracts import Frame, Event
        for status,http in [('timeout',504), ('cancelled',None)]:
            f = Frame(event=Event(kind='message',text='x'),http=http,db={},body={'trace_id':'id'})
            with Recorder('r','C01','http_agent',clock=lambda:0) as r:
                r.begin('message')
                r.duration,r.worker,r.idle,r.queue = 1,10,12,0
                r.emit('model_attempt',step=1,attempt_index=1,outcome='deadline' if http else 'cancelled',
                       exception='CancelledError',duration_ms=8,tool_ids=[],finish_reason=None,
                       model_name='offline_rules_v1',prompt_tokens=None,completion_tokens=None,
                       total_tokens=None,cached_tokens=None,reasoning_tokens=None)
                r.emit('agent_stop',step=1,stop_reason='cancelled',exception='CancelledError',duration_ms=9)
                r.end(f,status)
            check_frame('http_agent',f,r.events[1:-1])
            if http:
                r.events[2].update(exception=None,tool_ids=['discarded'])
                r.events[3].update(stop_reason='timeout',exception='TimeoutError')
                check_frame('http_agent',f,r.events[1:-1])

    def test_nested_client_details(self):
        event,stats = self.measure(dict(BASE,prompt_tokens_details={'cached_tokens':1},
                                       completion_tokens_details={'reasoning_tokens':0}))
        self.assertEqual((event['cached_tokens'],event['reasoning_tokens']),(1,0))
        self.assertEqual(stats['special_usage']['present'],1)
        self.assertIsNone(stats['cost'])

    def test_missing_provider_details(self):
        raw = dict(BASE,model_name='fake')
        self.assertIsNone(usage([raw],dict(PRICE,provider='example'))['cost'])
        self.assertIsNone(usage([dict(raw,schema_version='r09a.1')],PRICE)['cost'])

    def test_failed_attempt_and_stop_must_agree(self):
        for error,reason,exc in [(RuntimeError(),'cancelled','CancelledError'),
                                 (TimeoutError(),'error','ValueError'),
                                 (LLMError(),'error','RuntimeError')]:
            frame,events = self.capture([error]*3,'offline_rules_v1')
            events[-2].update(stop_reason=reason,exception=exc)
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                check_frame('legacy_agent',frame,events)

    def test_worker_outlives_response_not_case(self):
        from eval.v2.verify_events import frame_time
        work = [dict(event_type='model_attempt',duration_ms=6),
                dict(event_type='agent_stop',duration_ms=8)]
        for outcome in ('cancelled','MODEL_TIMEOUT'):
            end = dict(duration_ms=2,queue_ms=1,worker_ms=9,wait_idle_ms=6,executor_outcome=outcome)
            self.assertEqual(frame_time(work,end),10)
            with self.assertRaises(ValueError):
                frame_time(work,dict(end,worker_ms=7))

    def test_raw_sdk_unknown_and_mixed_batch(self):
        normalized = _normalize(Obj(choices=[Obj(message=Obj(content='ok',tool_calls=[]),
                                                  finish_reason='stop')],usage=Obj(**BASE)))
        raw = dict(normalized['usage'],model_name='fake')
        self.assertIsNone(usage([raw],PRICE)['cost'])
        plain,_ = self.measure(dict(BASE,cached_tokens=0,reasoning_tokens=0))
        special,_ = self.measure(dict(BASE,reasoning_tokens=1))
        unknown,_ = self.measure(BASE)
        stats = usage([plain,special,unknown],PRICE)
        self.assertEqual(stats['known_cost'],'0.018')
        self.assertEqual(stats['special_usage'],dict(absent=1,present=1,unknown=1))
        self.assertIsNone(stats['cost'])
