"""Sealed prefix attacks. No external archives, credentials or network."""
import asyncio
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from eval.v2.adapters import execute
from eval.v2.fixtures import database
from eval.v2.telemetry import Recorder
from paired.core import HISTORY, MODEL, MODE, digest
from paired_live.budget import Book, restore
from paired_live.plan import make, body
from paired_live.provider import connect, parse, response
from paired_live.runner import request
from paired_live.replay import rebuild, frame_binding, population


def seal(events):
    head=digest(HISTORY)
    for i,e in enumerate(events):
        head=e[2]=digest([head,i,*e[:2]])
    return head


def first(p):
    job=p['jobs'][0]
    case=population()[job['case_id']][0]
    from return_agent.api_runtime import PreviewAgent
    system=('你是退货预览助手。只查询本人的订单和规则，信息不全或有歧义时先澄清。'
            '必须使用 preview_return_request 判断可退性和数量。仅依据工具结果回答，'
            '不能提交，也不能声称已经提交。请用中文简洁回复。')
    msg=dict(job=job['job_id'],index=1,seq=1,tools=PreviewAgent.tool_schemas,
             messages=[dict(role='system',content=system),dict(role='user',content=case.turns[0].text)])
    return msg


class Prefix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        p=make('sdk_mock','pilot')
        msg=first(p)
        with tempfile.TemporaryDirectory() as tmp, Book(Path(tmp)/'book',create=True) as b,connect() as sdk:
            b.log('open',p)
            b.log('begin',msg['job'])
            request(b,sdk,msg)
            b.recover()
            cls.raw=b.export()

    def mutate(self,change):
        raw=deepcopy(self.raw)
        e=raw['events']
        x=e[4][1]
        change(x)
        x['result']=parse(x['wire'],e[2][1]['body'])
        raw['head']=seal(e)
        with self.assertRaises(ValueError):
            rebuild(raw)

    def test_output(self):
        self.mutate(lambda x:x['wire']['data']['usage'].update(completion_tokens=1,total_tokens=257))

    def test_input(self):
        self.mutate(lambda x:x['wire']['data']['usage'].update(prompt_tokens=257,total_tokens=289,prompt_cache_hit_tokens=129))

    def test_hit(self):
        self.mutate(lambda x:x['wire']['data']['usage'].update(prompt_cache_hit_tokens=127,prompt_cache_miss_tokens=129))

    def test_id(self):
        self.mutate(lambda x:x['wire']['data'].update(id='other'))

    def test_version(self):
        self.mutate(lambda x:x['wire']['data'].update(model='other'))

    def test_order(self):
        self.mutate(lambda x:x['wire']['data']['choices'][0]['message']['tool_calls'].insert(0,
            dict(id='another',type='function',function=dict(name='query_orders',arguments='{}'))))

    def test_tool_id(self):
        self.mutate(lambda x:x['wire']['data']['choices'][0]['message']['tool_calls'][0].update(id='other'))

    def test_name(self):
        self.mutate(lambda x:x['wire']['data']['choices'][0]['message']['tool_calls'][0]['function'].update(name='other'))

    def test_arguments(self):
        self.mutate(lambda x:x['wire']['data']['choices'][0]['message']['tool_calls'][0]['function'].update(arguments='{ }'))

    def test_text(self):
        self.mutate(lambda x:x['wire']['data']['choices'][0]['message'].update(content='other'))

    def test_duration(self):
        self.mutate(lambda x:x.update(ms=True))

    def test_fault(self):
        self.mutate(lambda x:x.update(fault='overrun'))

    def test_unregistered_timeout(self):
        e=deepcopy(self.raw['events'][:5])
        e[-1][0]='uncertain'
        x=e[-1][1]
        x['wire']=dict(status=None,data=None,error='ReadTimeout')
        x['result']=parse(x['wire'],e[2][1]['body'])
        seal(e)
        with self.assertRaises(ValueError):
            restore(e)

    def test_unfinished(self):
        p=rebuild(self.raw)
        a=p['campaigns']['C2-sdk_mock-pilot']
        self.assertFalse(p['publishable'])
        self.assertEqual(a['interrupted']['tokens'],288)
        self.assertEqual(a['completed']['known'],'0')
        self.assertEqual(a['interrupted']['known'],a['known'])
        self.assertEqual(a['prefix'],'settled_without_frame')

    def test_quarantine(self):
        e=deepcopy(self.raw['events'])
        e[4][1]['result']['cost']='0'
        seal(e)
        with self.assertRaises(ValueError) as cm:
            restore(e)
        self.assertFalse(cm.exception.protection['publishable'])
        self.assertLess(float(cm.exception.protection['project_left']),19.50224782)

    def test_recovery_windows(self):
        for cut in (3,4,5):
            with tempfile.TemporaryDirectory() as tmp, Book(Path(tmp)/'book',create=True) as b:
                for k,x,_ in self.raw['events'][:cut]:
                    b.log(k,x)
                b.recover()
                before=rebuild(b.export())
                b.recover()
                self.assertEqual(before,rebuild(b.export()))
                a=before['campaigns']['C2-sdk_mock-pilot']
                self.assertEqual(a['interrupted']['held']!='0',cut==4)
                self.assertEqual(a['interrupted']['sent'],int(cut>3))


class FramePrefix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        job=next(j for j in make()['jobs'] if j['case_id']=='C10' and j['version']=='B')
        case=population()[job['case_id']][0]
        calls=[]
        class Model:
            model=MODEL
            agent_max_retries=0
            async def chat(self,messages,tools,timeout=None):
                b=body(deepcopy(messages),tools)
                wire=dict(data=response(b),status=200,error=None)
                result=parse(wire,b)
                calls.append(dict(frame=1,body=b,result=deepcopy(result),wire=wire,state='settled'))
                return result['result']
        with database(case) as env,Recorder(job['job_id'],case.id,MODE) as rec:
            obs=asyncio.run(execute(MODE,env,case.current_user_id,case.turns[:1],model=Model()))
        cls.active=dict(active=job,frames=[],local=calls)
        cls.record=dict(kind='frame',job=job['job_id'],index=1,frame=obs.facts.frames[0].model_dump(),
                        initial=obs.facts.initial,session_id=obs.facts.session_id,owner=obs.facts.owner,
                        events=rec.events[1:-1])

    def test_complete_prefix(self):
        frame_binding(self.active,self.record)
        self.assertTrue(self.record['frame']['body']['preview'])

    def reject(self,change):
        x=deepcopy(self.record)
        change(x)
        with self.assertRaises(ValueError):
            frame_binding(self.active,x)

    def test_http(self):
        self.reject(lambda x:x['frame'].update(http=404))

    def test_http_and_event(self):
        self.reject(lambda x:(x['frame'].update(http=404),x['events'][-1].update(http=404)))

    def test_receipt(self):
        self.reject(lambda x:x['frame']['db']['operations'][0].update(response_json='{}'))

    def test_target(self):
        self.reject(lambda x:x['frame']['db']['previews'][0].update(order_line_id=999))

    def test_quantity(self):
        self.reject(lambda x:x['frame']['body']['preview'].update(quantity=7))

    def test_reserved(self):
        self.reject(lambda x:x['frame']['db']['order_lines'][0].update(reserved_qty=9))

    def test_foreign(self):
        self.reject(lambda x:x.update(job='other'))

    def test_owner(self):
        self.reject(lambda x:x.update(owner='other'))

    def test_session(self):
        self.reject(lambda x:x.update(session_id='other'))

    def test_origin(self):
        self.reject(lambda x:next(e for e in x['events'] if e['event_type']=='tool_call').update(source='server'))

    def test_initial(self):
        self.reject(lambda x:x['initial']['order_lines'][0].update(reserved_qty=8))

    def test_event_usage(self):
        self.reject(lambda x:next(e for e in x['events'] if e['event_type']=='model_attempt').update(total_tokens=1))

    def test_no_checkpoint(self):
        self.reject(lambda x:x.pop('events'))


class Recovery(unittest.TestCase):
    def setUp(self):
        self.path=Path(self.enterContext(tempfile.TemporaryDirectory()))/'mock'
        self.p=make('sdk_mock','pilot')

    def test_separate_fixture_root(self):
        with Book(self.path,create=True,fault='timeout') as b:
            b.log('open',self.p)
            raw=b.export()
        for fault in (None,'length'):
            with self.assertRaises(ValueError):
                rebuild(raw,fault=fault)
        self.assertEqual(rebuild(raw,fault='timeout')['fixture'],'timeout')

    def test_injected_response_preserved(self):
        from unittest.mock import patch
        import httpx
        with Book(self.path,create=True) as b,connect() as sdk:
            b.log('open',self.p)
            b.log('begin',self.p['jobs'][0]['job_id'])
            with patch('paired_live.provider.dispatch',return_value=httpx.Response(429)) as mock:
                with self.assertRaises(ValueError):
                    request(b,sdk,first(self.p))
                with self.assertRaises(ValueError):
                    b.recover()
                self.assertEqual(mock.call_count,1)
                self.assertEqual(b.events[-1][1]['wire']['status'],429)
        db=self.path/'sdk_mock.sqlite'
        saved=db.read_bytes()
        for _ in range(2):
            with self.assertRaises(ValueError) as cm,Book(self.path):
                self.fail('damaged evidence reopened')
            self.assertTrue(cm.exception.protection['execution_blocked'])
            self.assertEqual(saved,db.read_bytes())

    def test_unknown_fixture(self):
        with self.assertRaises(ValueError):
            restore([],fault='custom')

    def test_forged_halt(self):
        with Book(self.path,create=True) as b:
            b.log('open',self.p)
            b.log('begin',self.p['jobs'][0]['job_id'])
            with self.assertRaises(ValueError):
                b.log('halt',dict(reason='interrupted',wire={}))
