import asyncio
import unittest
from unittest.mock import Mock

from eval.v2.telemetry import Recorder
from eval.v2.adapters import execute
from eval.v2.runner import judge
from eval.v2.fixtures import database
from eval.v2.dataset import load
from return_agent.api_runtime import tool_call
from return_agent.llm import LLMError


class ObservationTests(unittest.IsolatedAsyncioTestCase):
    async def collect(self, mode='http_agent', model=None, cid='C01', **options):
        c = next(c for c in load() if c.id == cid)
        rec = Recorder('test',cid,mode,**options)
        with database(c) as env, rec:
            o = await execute(mode,env,c.current_user_id,c.turns,model=model)
        return rec, o

    async def test_parallel(self):
        pairs = await asyncio.gather(self.collect(),self.collect(cid='C05'),self.collect('legacy_agent'))
        for i,(r,o) in enumerate(pairs):
            self.assertEqual([e['event_type'] for e in r.events],
                             ['case_started','frame_started','model_attempt','tool_call',
                              'model_attempt','tool_call','model_attempt','agent_stop',
                              'frame_finished','case_finished'])
            self.assertEqual({e['case_id'] for e in r.events},{'C05' if i==1 else 'C01'})
            self.assertEqual(r.events[2]['trace_id'],o.facts.frames[0].body.get('trace_id'))

    async def test_retries(self):
        for seq,stop in (([LLMError(),{'text':'ok'}],'final_answer'),([LLMError()]*3,'llm_error')):
            m = Mock(model='fake')
            m.chat.side_effect = seq
            r,o = await self.collect('legacy_agent',m)
            self.assertEqual([e['attempt_index'] for e in r.events if e['event_type']=='model_attempt'],
                             list(range(1,len(seq)+1)))
            self.assertEqual(r.events[-3]['stop_reason'],stop)
            self.assertEqual(m.chat.call_count,len(seq))

    async def test_two_tools(self):
        batch = tool_call('query_orders')
        batch['tool_calls'] += tool_call('get_return_policy')['tool_calls']
        m = Mock(model='fake')
        m.chat.side_effect = [batch,{'text':'ok'}]
        r,_ = await self.collect('legacy_agent',m)
        self.assertEqual([e['tool_call_id'] for e in r.events if e['event_type']=='tool_call'],
                         [c['id'] for c in batch['tool_calls']])

    async def test_observer_failure_equivalence(self):
        c = next(c for c in load() if c.id=='C10')
        with database(c) as env:
            off = await execute('http_agent',env,c.current_user_id,c.turns)
        r,on = await self.collect(cid=c.id,sink=Mock(side_effect=RuntimeError('private')))
        self.assertEqual(judge(c,'http_agent',on),judge(c,'http_agent',off))
        self.assertTrue(r.errors)
        self.assertEqual(len(on.facts.frames[-1].db['confirmations']),1)

    async def test_timeout_and_cancel(self):
        for exc,expected in [(TimeoutError(),'model_timeout'),(asyncio.CancelledError(),'cancelled')]:
            class Client:
                async def chat(self,*args,**kwargs):
                    raise exc
            r,o = await self.collect(model=Client())
            self.assertEqual(r.events[2]['outcome'],expected)
            self.assertFalse(o.workers['active_workers'])

    async def test_no_budget(self):
        from unittest.mock import patch
        from return_agent.agent import Agent
        with patch.object(Agent,'timeout_seconds',0):
            r,_ = await self.collect('legacy_agent')
        self.assertFalse(any(e['event_type']=='model_attempt' for e in r.events))

    async def test_external_clock(self):
        c = next(c for c in load() if any(t.kind=='advance' for t in c.turns))
        r,_ = await self.collect(cid=c.id,clock=lambda: 2)
        self.assertEqual(r.events[-1]['duration_ms'],0)
        self.assertTrue(any(e.get('kind')=='advance' and e['duration_ms'] is None
                            for e in r.events if e['event_type']=='frame_finished'))

    async def test_timer_failure_is_not_business_failure(self):
        r,o = await self.collect(clock=Mock(side_effect=RuntimeError()))
        self.assertEqual(o.facts.frames[0].http,200)
        self.assertIn('timer',r.errors)
        self.assertIsNone(r.events[-1]['duration_ms'])

    async def test_late_answer_and_usage(self):
        from eval.v2.telemetry import instrument
        from return_agent.api_runtime import PreviewAgent
        from return_agent.execution import ExecutionConfig, ExecutionControl
        now = [0]
        def clock():
            return now[0]
        class Slow:
            model = 'fake'
            def chat(self,*args,**kwargs):
                now[0] += 2
                return dict(text='late',usage=dict(prompt_tokens=0,completion_tokens=3,total_tokens=3))
        control = ExecutionControl(ExecutionConfig(total_timeout_seconds=1),clock)
        with Recorder('test','x','http_agent',clock=clock) as r:
            agent = PreviewAgent(instrument(Slow()),None,'U001','trace',clock,control=control)
            with self.assertRaises(TimeoutError):
                agent.run('test')
        event = r.events[1]
        self.assertEqual((event['outcome'],event['duration_ms'],event['prompt_tokens'],event['total_tokens']),
                         ('deadline',2000,0,3))
        self.assertEqual(r.events[2]['stop_reason'],'timeout')

    async def test_cancel_propagates(self):
        started = asyncio.Event()
        class Blocked:
            async def chat(self,*args,**kwargs):
                started.set()
                await asyncio.Future()
        c = next(c for c in load() if c.id=='C01')
        with database(c) as env, Recorder('test',c.id,'http_agent') as r:
            task = asyncio.create_task(execute('http_agent',env,c.current_user_id,c.turns,model=Blocked()))
            await asyncio.wait_for(started.wait(), 3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual([e['outcome'] for e in r.events if e['event_type']=='model_attempt'],['cancelled'])
        self.assertEqual(r.events[-2]['event_type'],'frame_finished')

    async def test_denied_invalid_and_budget(self):
        from unittest.mock import patch
        from return_agent.agent import Agent
        from unittest.mock import AsyncMock
        batch = tool_call('submit_return_request')
        bad = tool_call('query_orders')['tool_calls'][0]
        bad['parse_error'] = True
        batch['tool_calls'].extend([bad,tool_call('get_return_policy')['tool_calls'][0]])
        with patch.object(Agent,'max_tool_calls',2):
            r,o = await self.collect(model=Mock(chat=AsyncMock(return_value=batch),model='fake'))
        self.assertEqual([e['outcome'] for e in r.events if e['event_type']=='tool_call'],
                         ['forbidden','invalid'])
        self.assertEqual(o.facts.frames[0].db['return_requests'],o.facts.initial['return_requests'])

    async def test_external_delta(self):
        from eval.v2.metrics import database as changes
        c = next(c for c in load() if any(t.field=='reserved_qty' for t in c.turns))
        r,o = await self.collect(cid=c.id)
        data = changes(o.facts)
        self.assertTrue(any(x['external'] and x['reserved'] for x in data['changes']))
        self.assertFalse(data['agent']['reserved'])

    async def test_sync_http_thread_context(self):
        c = next(c for c in load() if c.id=='C01')
        with database(c) as env, Recorder('test',c.id,'http_agent') as r:
            o = await execute('http_agent',env,c.current_user_id,c.turns,engine='sync_threaded')
        self.assertEqual(o.facts.frames[0].http,200)
        self.assertEqual([e['step'] for e in r.events if e['event_type']=='model_attempt'],[1,2,3])
        self.assertIsNotNone(r.events[-2]['worker_ms'])

    async def test_deadline_vs_model_timeout(self):
        from unittest.mock import patch
        from return_agent.execution import ExecutionConfig
        from return_agent.api import create_app
        class Slow:
            async def chat(self,*args,**kwargs):
                await asyncio.Future()
        def short(**kwargs):
            return create_app(**kwargs,execution_config=ExecutionConfig(llm_call_timeout_seconds=0.03))
        with patch('eval.v2.adapters.http.create_app',side_effect=short):
            rec,o = await self.collect(model=Slow())
        self.assertEqual(o.facts.frames[0].http,504)
        self.assertEqual(rec.events[2]['outcome'],'deadline')
        self.assertEqual(rec.events[2]['exception'],'CancelledError')
        self.assertEqual(rec.events[-2]['executor_outcome'],'MODEL_TIMEOUT')

    async def test_handler_failure_is_explicit(self):
        from unittest.mock import patch
        with patch.object(Recorder,'record',side_effect=RuntimeError('private')):
            rec,o = await self.collect()
        self.assertTrue(rec.errors)
        self.assertEqual(o.facts.frames[0].http,200)
        self.assertFalse(any('private' in str(e) for e in rec.events))
