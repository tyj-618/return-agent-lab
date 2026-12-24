import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import httpx
from paired.core import digest
from paired_live.plan import make, authorize, body, measure
from paired_live.provider import response, parse, connect, invoke
from paired_live.budget import Book, admit
from paired_live.runner import execute
from paired_live.replay import rebuild, verify

BODY = body([dict(role='user', content='测试')], [dict(type='function', function=dict(name='query_orders'))])


class Contract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = make('sdk_mock','pilot')

    def test_matrix(self):
        p = make('formal')
        self.assertEqual(len(p['jobs']),720)
        self.assertEqual(len({j['pair_id'] for j in p['jobs']}),360)
        self.assertEqual(sum(j['order']=='AB' for j in p['jobs']),360)
        self.assertEqual(len(self.plan['jobs']),12)
        for kind in ('pilot','formal'):
            with self.assertRaises(ValueError):
                authorize(make(kind))

    def test_drift(self):
        for k in ('campaign','source','model','price','authorization','jobs','versions','cases','expires'):
            with self.subTest(k=k), self.assertRaises(ValueError):
                p = deepcopy(self.plan)
                p[k] = None
                authorize(p)

    def test_bounds(self):
        for spent, amount in [('0.14','0.01'),('0.149999999999','0.000000000001')]:
            self.assertIsNone(admit(self.plan,spent,spent,59,amount))
        for i,args in enumerate([('0.14','0.14',0,'0.010000000001'),('0','0',60,'0.01'),
                                  ('19.999','0',0,'0.01')]):
            self.assertTrue(admit(self.plan,*args),i)
        with self.assertRaises(ValueError):
            measure(body([dict(role='user',content='x'*21000)],[]))

    def test_query(self):
        with connect() as sdk:
            sent=[]
            wire=invoke(sdk,BODY,lambda:sent.append(True))
            self.assertEqual(sent,[True])
            self.assertEqual(wire['status'],200)
            self.assertEqual(parse(wire,BODY)['result']['tool_calls'][0]['name'],'query_orders')

    def test_responses(self):
        w=response(BODY)
        one=w['choices'][0]
        call=one['message']['tool_calls'][0]
        two=deepcopy(call)
        two['id']='different'
        one['message']['tool_calls'].append(two)
        def check():
            return parse(dict(status=200,data=w,error=None),BODY)
        self.assertEqual(len(check()['result']['tool_calls']),2)
        two['id']=call['id']
        self.assertTrue(check()['error'])
        self.assertIsNotNone(check()['cost'])
        two['id']='different'
        two['function']['arguments']='{'
        self.assertTrue(check()['error'])
        one['finish_reason']='length'
        self.assertEqual(check()['error'],'truncated')
        self.assertIsNotNone(check()['cost'])

    def test_usage(self):
        for key,value in [('total_tokens',2),('prompt_tokens',-1),('prompt_cache_hit_tokens',0),
                          ('prompt_cache_miss_tokens',None),('extension',1)]:
            w=response(BODY)
            w['usage'][key]=value
            self.assertIsNone(parse(dict(status=200,data=w,error=None),BODY)['cost'])
        for key in ('usage','model'):
            w=response(BODY)
            del w[key]
            self.assertIsNone(parse(dict(status=200,data=w,error=None),BODY)['cost'])

    def test_transport(self):
        for code in (401,402,403,429,500,307):
            with self.subTest(code=code),patch('paired_live.provider.dispatch',return_value=httpx.Response(code)) as fake,connect() as sdk:
                sent=[]
                w=invoke(sdk,BODY,lambda:sent.append(True))
                self.assertEqual((w['status'],fake.call_count,sent),(code,1,[True]))
                self.assertIsNone(parse(w,BODY)['cost'])
        for error in (httpx.ReadTimeout,httpx.ConnectTimeout,httpx.ReadError):
            with patch('paired_live.provider.dispatch',side_effect=error('secret')) as fake,connect() as sdk:
                w=invoke(sdk,BODY,lambda:None)
                self.assertEqual(fake.call_count,1)
                self.assertNotIn('secret',str(w))
                self.assertTrue(w['error'])

    def test_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/'project'
            with Book(path,create=True):
                with self.assertRaises(BlockingIOError),Book(path):
                    self.fail()
            with self.assertRaises(FileExistsError),Book(path,create=True):
                self.fail()
            with self.assertRaises(FileNotFoundError),Book(path/'missing'):
                self.fail()

class Journal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p=make('sdk_mock','pilot')

    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/'project'
        j=self.p['jobs'][0]
        from paired.core import cases
        from return_agent.api_runtime import PreviewAgent
        system = ('你是退货预览助手。只查询本人的订单和规则，信息不全或有歧义时先澄清。'
                  '必须使用 preview_return_request 判断可退性和数量。仅依据工具结果回答，'
                  '不能提交，也不能声称已经提交。请用中文简洁回复。')
        self.msg=dict(job=j['job_id'],index=1,seq=1,tools=PreviewAgent.tool_schemas,
                      messages=[dict(role='system',content=system),
                                dict(role='user',content=cases()[j['case_id']][0].turns[0].text)])
        self.fault={'test_unknown':'timeout','test_decline_and_release':'rate_limit',
                    'test_truncated_billed':'length','test_overrun':'overrun'}.get(self._testMethodName)
        self.b=self.enterContext(Book(self.path,create=True,fault=self.fault))
        self.b.log('open',self.p)
        self.b.log('begin',j['job_id'])

    def send(self):
        from paired_live.runner import request
        with connect() as sdk:
            return request(self.b,sdk,self.msg)

    def test_frame_out_of_range(self):
        self.msg['index']=2
        with self.assertRaises(ValueError):
            self.send()

    def test_wrong_job(self):
        self.msg['job']='unknown'
        with self.assertRaises(ValueError):
            self.send()

    def test_unknown(self):
        with patch('paired_live.provider.dispatch',side_effect=httpx.ReadTimeout('timeout')):
            self.assertIsNone(self.send())
        self.assertEqual(self.b.state.block,'uncertain')
        a=rebuild(self.b.export(),fault=self.fault)['campaigns'][self.p['campaign']]
        self.assertEqual(a['requests'],1)
        self.assertNotEqual(a['held'],'0')
        with self.assertRaises(ValueError):
            self.send()

    def test_overrun(self):
        w=response(body(self.msg['messages'],self.msg['tools']))
        w['usage'].update(completion_tokens=3000,total_tokens=3256)
        with patch('paired_live.provider.dispatch',return_value=httpx.Response(200,json=w)):
            self.assertIsNone(self.send())
        self.assertEqual(self.b.state.block,'overrun')
        self.assertEqual(rebuild(self.b.export(),fault=self.fault)['campaigns'][self.p['campaign']]['known'],'0.02426112')

    def test_expired(self):
        from paired_live.runner import request
        self.assertIsNone(request(self.b,None,self.msg,'2026-12-25T00:00:00+08:00'))
        self.assertEqual(self.b.state.block,'expired')

    def test_recovery(self):
        from paired_live.runner import request
        def crash(sdk,b,send):
            send()
            raise InterruptedError()
        with patch('paired_live.runner.invoke',crash),self.assertRaises(InterruptedError):
            request(self.b,None,self.msg)
        self.b.recover()
        self.b.recover()
        self.assertEqual([x[0] for x in self.b.events][-3:],['reserved','sent','uncertain'])
        self.assertEqual(rebuild(self.b.export())['block'],'uncertain')

    def test_release(self):
        with patch('paired_live.runner.invoke',side_effect=InterruptedError),self.assertRaises(InterruptedError):
            self.send()
        self.b.recover()
        self.assertEqual(self.b.events[-1][0],'released')
        self.assertEqual(rebuild(self.b.export())['project_left'],'19.50224782')

    def test_stop_before_send(self):
        self.b.recover()
        self.assertEqual(self.b.state.block,'interrupted')

    def test_settled_not_repeated(self):
        self.send()
        with self.assertRaises(ValueError):
            self.b.log(*self.b.events[-1][:2])
        self.b.recover()
        raw=self.b.export()
        report=rebuild(raw)
        self.assertEqual(report['project_left'],'19.5017307')
        self.assertEqual(report['block'],'interrupted')
        self.assertFalse(report['publishable'])
        self.assertEqual(report,rebuild(raw))
        self.assertEqual(report['campaigns'][self.p['campaign']]['unstarted'],11)

    def test_tamper(self):
        self.send()
        raw=deepcopy(self.b.export())
        raw['events'][-1][1]['result']['cost']='0'
        with self.assertRaises(ValueError):
            rebuild(raw)

    def test_foreign_context(self):
        self.msg['messages'][-1]['content']='wrong case'
        with self.assertRaises(ValueError):
            self.send()

    def test_job_switch(self):
        with self.assertRaises(ValueError):
            self.b.log('begin',self.p['jobs'][1]['job_id'])

    def test_recomputed_chain_fee(self):
        self.send()
        self.b.recover()
        raw=deepcopy(self.b.export())
        raw['events'][-2][1]['result']['cost']='0'
        head=digest(raw['history'])
        for i,e in enumerate(raw['events']):
            head=e[2]=digest([head,i,*e[:2]])
        raw['head']=head
        with self.assertRaises(ValueError):
            rebuild(raw)

    def test_decline_and_release(self):
        with patch('paired_live.provider.dispatch',return_value=httpx.Response(429)):
            self.send()
        with self.assertRaises(ValueError):
            self.b.log('released',dict(key=self.b.state.current['local'][0]['key']))

    def test_invalid_sources(self):
        for item in ('pilot','formal'):
            with self.assertRaises(ValueError):
                execute(self.path,None,make(item))

    def test_truncated_billed(self):
        w=response(body(self.msg['messages'],self.msg['tools']))
        w['choices'][0]['finish_reason']='length'
        with patch('paired_live.provider.dispatch',return_value=httpx.Response(200,json=w)):
            self.assertIsNone(self.send())
        self.assertEqual(self.b.state.block,'truncated')
        self.assertEqual(self.b.state.current['calls'][0]['state'],'settled')

    def test_budget_does_not_reset(self):
        with self.assertRaises(ValueError):
            self.b.log('open',make())

    def test_no_synthetic_authorization(self):
        fake=deepcopy(self.p)
        fake['authorization']=True
        fake.pop('plan_hash')
        fake['plan_hash']=digest(fake)
        with self.assertRaises(ValueError):
            authorize(fake)

    def test_expired_between_reserve_send(self):
        def changed(sdk,b,send):
            with patch('paired_live.runner.clock',return_value='2026-12-25T00:00:01+08:00'):
                send()
            self.fail('sent')
        with patch('paired_live.runner.invoke',changed):
            self.assertIsNone(self.send())
        self.assertEqual(self.b.state.block,'expired')
        self.assertEqual(self.b.events[-1][0],'released')

    def test_identity(self):
        self.msg['messages'][0]['content']+='metadata'
        with self.assertRaises(ValueError):
            self.send()

    def test_worker_exit(self):
        import os
        from types import SimpleNamespace
        from paired_live.runner import drive
        path=self.path.parent/'isolated'
        with Book(path,create=True) as b:
            b.log('open',self.p)
            with open(os.devnull, 'w') as sink:
                read,write=os.pipe()
                os.close(write)
                with os.fdopen(read) as stream:
                    drive(b,SimpleNamespace(stdin=sink,stdout=stream),None,self.p['jobs'][0])
            self.assertEqual(b.state.block,'worker_exit')
            self.assertEqual(b.state.current['calls'],[])

    def test_reject_empty_safety_claim(self):
        with self.assertRaises(ValueError):
            self.b.log('halt',dict(reason='safety'))

    def test_untrusted_tool(self):
        self.msg['tools']=[]
        with self.assertRaises(ValueError):
            self.send()

    def test_release_before_reservation(self):
        with self.assertRaises(ValueError):
            self.b.log('released',dict(key='missing'))


class Integrity(unittest.TestCase):
    def test_loss(self):
        import shutil
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'project'
            with Book(path,create=True):
                pass
            shutil.rmtree(path)
            with self.assertRaises(FileExistsError),Book(path,create=True):
                self.fail()

    def test_truncated_journal(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as t:
            path=Path(t)/'project'
            with Book(path,create=True) as b:
                b.log('open',make('sdk_mock','pilot'))
            db=sqlite3.connect(path/'sdk_mock.sqlite')
            with db:
                db.execute('DELETE FROM journal')
            db.close()
            with self.assertRaises(ValueError),Book(path):
                self.fail()

    def test_no_env(self):
        from paired_live.runner import worker_environment
        self.assertEqual(set(worker_environment('/tmp')),{'HOME','PATH','TMPDIR'})

    def test_model_retries(self):
        with connect() as sdk:
            self.assertEqual(sdk.max_retries,0)
            self.assertFalse(sdk._client.follow_redirects)
            self.assertFalse(sdk._client.trust_env)

    def test_text_and_reasoning(self):
        w=response(BODY)
        w['choices']=[dict(index=0,message=dict(role='assistant',content='完成'),finish_reason='stop')]
        w['usage']['completion_tokens_details']=dict(reasoning_tokens=8,safety_tokens=2)
        r=parse(dict(status=200,data=w,error=None),BODY)
        self.assertEqual(r['result']['text'],'完成')
        self.assertEqual(r['cost'],'0.00051712')

    def test_invalid_termination(self):
        for reason in ('aborted','length','stop','error',None,'new'):
            w=response(BODY)
            w['choices'][0]['finish_reason']=reason
            r=parse(dict(status=200,data=w,error=None),BODY)
            self.assertTrue(r['error'])
            self.assertIsNone(r['result'])
            self.assertEqual(r['cost'],'0.00051712')

    def test_clock_and_price(self):
        from paired_live.plan import PRICE
        with patch.dict(PRICE,peak=['1','1','1']),self.assertRaises(ValueError):
            make()

    def test_full_input(self):
        self.assertGreater(measure(BODY)['estimated_input_tokens'],measure(body([],[]))['estimated_input_tokens'])
        self.assertEqual(measure(BODY)['input_bytes'],len(json.dumps(BODY,separators=(',',':'),ensure_ascii=False).encode()))

    def test_no_invalid_amount(self):
        for v in ('0','-0.01','0.0000000000001',0.1):
            with self.assertRaises(ValueError):
                admit(make('sdk_mock','pilot'),'1','0',0,v)

    def test_complete_guard(self):
        raw=dict(schema='sdk_mock.1',history=make()['history'],block=None,events=[],head=digest(make()['history']))
        with self.assertRaises(ValueError):
            rebuild(raw)

    def test_invalid_cache(self):
        for key,value in [('total_tokens',True),('prompt_cache_hit_tokens',300),('completion_tokens',None)]:
            d=response(BODY)
            d['usage'][key]=value
            self.assertIsNone(parse(dict(status=200,data=d,error=None),BODY)['cost'])

    def test_bad_sdk_objects(self):
        for data in (None,{},[],dict(model='other-version')):
            self.assertIsNone(parse(dict(status=200,data=data,error=None),BODY)['cost'])

    def test_bad_response_id(self):
        d=response(BODY)
        d['id']=''
        r=parse(dict(status=200,data=d,error=None),BODY)
        self.assertTrue(r['error'])
        self.assertIsNotNone(r['cost'])

    def test_wrong_config(self):
        for field,value in [('temperature',1),('model','other'),('stream',True),('max_tokens',513)]:
            with self.assertRaises(ValueError):
                measure(dict(BODY,**{field:value}))

    def test_model_cost_peak(self):
        from eval.v2.live.deepseek_price import quote
        from decimal import Decimal
        self.assertEqual(quote(15000,512),Decimal('0.034096'))

    def test_pending_export(self):
        with tempfile.TemporaryDirectory() as tmp, Book(Path(tmp)/'project',create=True) as b:
            p=make('sdk_mock','pilot')
            b.log('open',p)
            b.log('begin',p['jobs'][0]['job_id'])
            with self.assertRaises(ValueError):
                rebuild(b.export())

    def test_nested_untrusted_usage(self):
        d=response(BODY)
        d['usage']['completion_tokens_details']['safety_tokens']=33
        self.assertIsNone(parse(dict(status=200,data=d,error=None),BODY)['cost'])

    def test_concurrent_process(self):
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as root:
            path=Path(root)/'test'
            with Book(path,create=True):
                result=subprocess.run([sys.executable,'-B','-c',"""
import sys
from paired_live.budget import Book
try:
    with Book(sys.argv[1]):
        raise AssertionError('second writer')
except BlockingIOError:
    print('locked')
""",str(path)],env=dict(HOME=root,PATH='/usr/bin:/bin'),capture_output=True,text=True,timeout=30)
                self.assertEqual((result.returncode,result.stdout),(0,'locked\n'))

    def test_minute_change(self):
        from datetime import datetime
        from eval.v2.live.deepseek_price import period
        self.assertEqual(period(datetime.fromisoformat('2026-12-24T11:59+08:00'),
                                datetime.fromisoformat('2026-12-24T12:01+08:00')),'peak')

    def test_malformed_call(self):
        for args in ('[]','{"x":1,"x":2}','{"a":NaN}'):
            w=response(BODY)
            w['choices'][0]['message']['tool_calls'][0]['function']['arguments']=args
            r=parse(dict(status=200,data=w,error=None),BODY)
            self.assertIsNone(r['result'])
            self.assertEqual(r['cost'],'0.00051712')

    def test_foreign_scope(self):
        p=make('sdk_mock','pilot')
        self.assertEqual({j['dataset'] for j in p['jobs']},{'history'})
        self.assertEqual(sum(j['order']=='BA' for j in p['jobs']),6)
        self.assertNotEqual(p['plan_hash'],make('pilot')['plan_hash'])
        self.assertNotEqual(p['campaign'],make('sdk_mock')['campaign'])

    def test_pair_exposure(self):
        from paired.analysis import paired
        self.assertEqual(paired(None,'passed'),'unpaired')
        self.assertEqual(paired('incomplete','passed'),'incomplete')
