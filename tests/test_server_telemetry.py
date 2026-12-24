"""Offline service authorization spans and strict cross-source binding."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from eval.v2.adapters import execute
from eval.v2.contracts import Event
from eval.v2.dataset import load
from eval.v2.fixtures import database
from eval.v2.metrics import performance
from eval.v2.runner import judge
from eval.v2.telemetry import Recorder, VERSION
from eval.v2.verify_events import check_streams
from return_agent import tools
from return_agent.api_runtime import tool_call
from return_agent.service import SessionService, ServiceError
from tests.test_persistence import SessionFixture

DENY = '请退订单行501两件'
TEXT = dict(text='核对', usage=dict(prompt_tokens=11, completion_tokens=3, total_tokens=14))
MODE = 'http_agent'


def preview(line, quantity):
    return tool_call('preview_return_request', order_line_id=line, quantity=quantity)


class ServerTelemetry(unittest.IsolatedAsyncioTestCase):
    async def collect(self, *steps, text=DENY, driver='native_async'):
        c = next(c for c in load() if c.id=='C01')
        model = SimpleNamespace(model='script', agent_max_retries=0,
                                chat=(AsyncMock if driver=='native_async' else Mock)(side_effect=steps))
        with database(c) as env, Recorder('test', c.id, MODE) as meter:
            obs = await execute(MODE, env, c.current_user_id, [Event(kind='message',text=text)],
                                model=model, engine=driver)
        self.assertFalse(meter.errors)
        self.meta = dict(schema_version=VERSION, run_id='test', observation_errors=0,
                         collection_ms=meter.events[-1]['duration_ms'])
        self.events = meter.events
        self.rows = [(c,MODE,obs,judge(c,MODE,obs))]
        self.model = model
        self.frame = obs.facts.frames[0]
        self.check()

    def check(self):
        check_streams(self.events,self.meta,self.rows,mock=self.model)

    def servers(self):
        return [e for e in self.events if e['event_type']=='server_tool_call']

    async def test_no_model_tool(self):
        for driver in ('sync_threaded','native_async'):
            await self.collect(TEXT, driver=driver)
            self.assertEqual(len(self.servers()),1)
            self.assertEqual(self.frame.decision,dict(line=501,quantity=2,reason='FORBIDDEN'))
            self.assertEqual(self.model.chat.call_count,1)
            self.assertEqual(self.events[-4]['event_type'],'agent_stop')
            self.assertEqual(self.servers()[0]['source'],'server')

    async def test_query_then_server(self):
        await self.collect(tool_call('query_orders'),TEXT)
        self.assertEqual([e['event_type'] for e in self.events[2:-2]],
                         ['model_attempt','tool_call','model_attempt','agent_stop','server_tool_call'])

    async def test_no_duplicate(self):
        await self.collect(preview(501,2),TEXT)
        self.assertFalse(self.servers())
        self.assertEqual(self.frame.body['reason_code'],'FORBIDDEN')

    async def test_owner(self):
        await self.collect(preview(101,1),TEXT,text='订单行101退一件')
        self.assertTrue(self.frame.body['preview'])
        self.assertFalse(self.servers())

    async def test_question(self):
        await self.collect(TEXT,text='订单行501能退两件吗？')
        self.assertIsNone(self.frame.decision)
        self.assertFalse(self.servers())

    async def test_accounting(self):
        await self.collect(TEXT)
        def stats(events):
            return performance([dict(status='review',events=events,duration_ms=self.meta['collection_ms'])])
        s = stats(self.events)
        self.assertEqual(s['usage'],stats([e for e in self.events if e not in self.servers()])['usage'])
        self.assertEqual(s['usage']['calls'],1)
        self.assertEqual(s['tool_sources'],{'server':1})
        self.assertEqual(s['server_tool']['all']['samples'],1)
        self.assertEqual(s['model_tool']['all']['samples'],0)
        self.assertEqual(s['tool']['all']['mean'],self.servers()[0]['duration_ms'])

    async def test_tool_error(self):
        for code in ('TIMEOUT','STORE_UNAVAILABLE'):
            with patch.object(tools,'preview_return_request',return_value=dict(ok=False,data=None,
                    error=dict(category='system',code=code,message='offline'))):
                await self.collect(TEXT)
            self.assertEqual(self.servers()[0]['code'],code)
            self.assertEqual(self.frame.http,503)
            self.assertFalse(self.frame.db['chat_turns'])

    async def test_exception(self):
        with patch.object(tools,'preview_return_request',side_effect=RuntimeError('private')):
            await self.collect(TEXT)
        self.assertEqual(self.servers()[0]['exception'],'RuntimeError')
        self.assertNotIn('private',json.dumps(self.events))
        self.assertFalse(self.frame.db['chat_turns'])

    async def test_publish_failed(self):
        with patch.object(SessionService,'_publish',side_effect=ServiceError(503,'STORE_UNAVAILABLE','publish')):
            await self.collect(TEXT)
        self.assertEqual(self.servers()[0]['code'],'FORBIDDEN')
        self.assertFalse(self.frame.db['chat_turns'])
        self.assertNotEqual(self.frame.http,200)

    async def test_lost_unpublished_event(self):
        with patch.object(SessionService,'_publish',side_effect=ServiceError(503,'STORE_UNAVAILABLE','test')):
            await self.collect(TEXT)
        self.events.pop(-3)
        for i,e in enumerate(self.events,1): e['event_index']=i
        with self.assertRaisesRegex(ValueError,'server span coverage'):
            self.check()

    async def test_model_stopped(self):
        for exc in (TimeoutError(),asyncio.CancelledError()):
            await self.collect(exc)
            self.assertFalse(self.servers())
            self.assertFalse(self.frame.db['chat_turns'])

    async def test_tampering(self):
        await self.collect(tool_call('query_orders'),TEXT)
        saved=deepcopy(self.events)
        for field,values in dict(source=['model',None,'other'],name=['query_orders'],
                code=['TIMEOUT'],category=['system'],outcome=['success'],step=[8],
                frame_index=[0],run_id=['other'],tool_call_id=['server-'+'0'*32],
                duration_ms=[None,-1,True,float('inf'),float('nan'),1e10],
                event_type=['tool_call'],arguments_hash=['0'*64],result_hash=['1'*64],
                schema_version=['r09a.2','unknown']).items():
            for val in values:
                with self.subTest(field=field,value=val), self.assertRaises(ValueError):
                    self.events=deepcopy(saved)
                    self.events[-3][field]=val
                    self.check()
        for change in ('remove','repeat','early','model','source','duration','stop','model_args','attempt'):
            with self.subTest(change=change),self.assertRaises(ValueError):
                self.events=deepcopy(saved)
                if change=='remove': self.events.pop(-3)
                if change=='repeat': self.events.insert(-3,dict(self.events[-3]))
                if change=='early': self.events.insert(-3,self.events.pop(-3))
                if change=='model': self.events[3]['event_type']='server_tool_call'
                if change in ('source','duration'): del self.events[-3]['source' if change=='source' else 'duration_ms']
                if change=='stop': self.events[-4]['stop_reason']='timeout'
                if change=='model_args': self.events[3]['arguments_hash']='f'*64
                if change=='attempt': self.events[-5]['tool_ids']=[self.events[-3]['tool_call_id']]
                for i,e in enumerate(self.events,1): e['event_index']=i
                self.check()

    async def test_rehashed_wrong_target(self):
        from eval.v2.telemetry import wire_hash, fingerprint
        await self.collect(TEXT)
        turn=self.frame.db['chat_turns'][-1]
        messages=json.loads(turn['messages_json'])
        call=messages[-3]['tool_calls'][0]
        call['function']['arguments']=json.dumps(dict(order_line_id=888,quantity=2))
        turn['messages_json']=json.dumps(messages)
        self.frame.decision['line']=888
        self.events[-3]['arguments_hash']=wire_hash(call)
        self.events[-2]['server_spans']=[fingerprint(self.events[-3])]
        with self.assertRaisesRegex(ValueError,'authorization target'):
            self.check()

    async def test_chat_binding(self):
        await self.collect(tool_call('query_orders'),TEXT)
        turn=self.frame.db['chat_turns'][-1]
        saved=turn['messages_json']
        for change in ('dispatch','call','result','args','message','model','remove','unknown'):
            with self.subTest(change=change),self.assertRaises(ValueError):
                m=json.loads(saved)
                if change=='dispatch': del m[-3]['source']
                if change=='call': m[-3]['tool_calls'][0]['source']='model'
                if change=='result': m[-2]['source']='model'
                if change=='args': m[-3]['tool_calls'][0]['function']['arguments']='{}'
                if change=='message': m[-2]['content']=m[-2]['content'].replace('FORBIDDEN','TIMEOUT')
                if change=='model': m[1]['source']='server'
                if change=='remove': del m[-3:-1]
                if change=='unknown': m[2]['source']='other'
                turn['messages_json']=json.dumps(m)
                self.check()

    async def test_versions(self):
        await self.collect(TEXT,text='仅咨询')
        self.meta['schema_version']='r09a.2'
        for e in self.events:
            e['schema_version']='r09a.2'
            e.pop('tool_hashes',None)
            e.pop('server_spans',None)
        self.check()
        self.meta['schema_version']='unknown'
        with self.assertRaises(ValueError): self.check()
        await self.collect(TEXT)
        self.meta['schema_version']='r09a.2'
        for e in self.events:
            e['schema_version']='r09a.2'
            e.pop('tool_hashes',None)
            e.pop('server_spans',None)
        with self.assertRaises(ValueError): self.check()

    async def test_no_prefix_inference(self):
        step = tool_call('query_orders')
        step['tool_calls'][0]['id'] = 'server-' + 'a'*32
        await self.collect(step,TEXT)
        self.assertEqual(self.events[3]['source'],'model')
        self.assertEqual(len(self.servers()),1)
        self.assertNotEqual(self.events[3]['tool_call_id'],self.servers()[0]['tool_call_id'])

    async def test_complementary_target(self):
        c = next(c for c in load() if c.id=='C01')
        model = SimpleNamespace(model='script',agent_max_retries=0,chat=AsyncMock(side_effect=[TEXT,TEXT]))
        with database(c) as env, Recorder('two',c.id,MODE) as rec:
            obs = await execute(MODE,env,c.current_user_id,
                                [Event(kind='message',text=t) for t in ('我要退两件','订单行501')],model=model)
        self.assertEqual([e['frame_index'] for e in rec.events if e['event_type']=='server_tool_call'],[2])
        meta = dict(schema_version=VERSION,run_id='two',observation_errors=0,
                    collection_ms=rec.events[-1]['duration_ms'])
        rows = [(c,MODE,obs,judge(c,MODE,obs))]
        check_streams(rec.events,meta,rows,mock=model)
        obs.facts.frames[-1].event.text = '我只查看订单行501'
        with self.assertRaises(ValueError):
            check_streams(rec.events,meta,rows,mock=model)

    async def test_legacy_model_tool(self):
        await self.collect(preview(101,1),TEXT,text='订单行101退一件')
        self.meta['schema_version']='r09a.2'
        for e in self.events:
            e['schema_version']='r09a.2'
            for key in ('server_spans','tool_hashes','source','arguments_hash','result_hash'):
                e.pop(key,None)
        self.check()
        self.events[2]['tool_ids']=['changed']
        with self.assertRaises(ValueError): self.check()

    async def test_after_stop_model_tool(self):
        await self.collect(tool_call('query_orders'),TEXT)
        self.events.insert(-2,self.events.pop(3))
        for i,e in enumerate(self.events,1): e['event_index']=i
        with self.assertRaises(ValueError): self.check()

    async def test_wrong_mode(self):
        await self.collect(TEXT)
        for event in self.events:
            event['mode']='legacy_agent'
        case,_,obs,v=self.rows[0]
        with self.assertRaises(ValueError):
            check_streams(self.events,self.meta,[(case,'legacy_agent',obs,v)],mock=self.model)

    async def test_local_message(self):
        await self.collect(TEXT,text='确认提交')
        self.assertEqual(self.model.chat.call_count,0)
        self.assertEqual([e['event_type'] for e in self.events[1:-1]],['frame_started','frame_finished'])

    async def test_commit_conflict(self):
        with patch('return_agent.session_store.SQLiteSessions.commit',
                   side_effect=ServiceError(409,'VERSION_CONFLICT','conflict')):
            await self.collect(TEXT)
        self.assertEqual(self.frame.http,409)
        self.assertEqual(self.servers()[0]['outcome'],'rejected')
        self.assertFalse(self.frame.db['chat_turns'])
        self.assertIsNone(self.frame.decision)


class Receipts(SessionFixture):
    async def test_idempotent_no_second_span(self):
        from eval.v2.telemetry import instrument
        model=Mock(model='script')
        model.chat.return_value=TEXT
        with Recorder('receipt','fixture',MODE) as rec:
            client=self.app(model=instrument(model))
            first=await self.send(client,DENY)
            before=deepcopy(rec.events)
            second=await self.send(client,DENY)
        self.assertEqual(first.json()['reason_code'],'FORBIDDEN')
        self.assertEqual(first.json(),second.json())
        self.assertEqual(rec.events[:-1],before)
        self.assertEqual(len([e for e in before if e['event_type']=='server_tool_call']),1)
        self.assertEqual(model.chat.call_count,1)
        self.assertEqual(len(self.turns()),1)
        self.assertEqual(self.business(),self.before)
