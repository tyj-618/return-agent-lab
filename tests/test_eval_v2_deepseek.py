import asyncio
import io
import json
import logging
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx

from eval.v2.live import deepseek as ds
from eval.v2.live.ledger import Ledger, read
from eval.v2.live.review import audit
from eval.v2.live.runner import replay
from eval.v2.live.models import respond


def sample(p=1000, h=600, m=400, c=100):
    return dict(prompt_tokens=p, prompt_cache_hit_tokens=h, prompt_cache_miss_tokens=m,
                completion_tokens=c, total_tokens=p+c)


class Prices(unittest.TestCase):
    def test_official_samples(self):
        for raw, peak, idle in [(sample(), '0.001624', '0.000812'),
                                (sample(10000,0,10000,512), '0.024096', '0.012048'),
                                (sample(1000,1000,0,0), '0.00004', '0.00002'),
                                (sample(0,0,0,0), '0', '0')]:
            u = ds.normalize(raw)
            self.assertEqual(ds.cost(u,'peak'), Decimal(peak))
            self.assertEqual(ds.cost(u,'idle'), Decimal(idle))
            self.assertIsNone(ds.cost(u,'other'))

    def test_contradictions(self):
        for raw in [sample(h=900,m=500),dict(sample(),total_tokens=1),
                    dict(sample(),reasoning_tokens=101),sample(h=True),sample(h=-1),
                    dict(sample(),prompt_tokens_details={'cached_tokens':0})]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                ds.normalize(raw)

    def test_partial(self):
        u = ds.normalize(dict(prompt_tokens=1000,completion_tokens=100,
                              prompt_tokens_details={'cached_tokens':600},
                              completion_tokens_details={'reasoning_tokens':80}))
        self.assertEqual(u['prompt_cache_miss_tokens'],400)
        self.assertIn('prompt_cache_miss_tokens',u['derived'])
        self.assertEqual(ds.cost(u,'peak'),Decimal('0.001624'))
        for raw in [None,{},dict(prompt_tokens=1000,completion_tokens=100),
                    dict(sample(),audio_tokens=9)]:
            self.assertIsNone(ds.cost(ds.normalize(raw),'peak'))

    def test_clock(self):
        def at(h):
            return datetime.fromisoformat('2026-12-23T'+h+':00+08:00')
        for h in ['09:00','11:59','14:00','17:59']:
            self.assertEqual(ds.period(at(h),at(h)),'peak')
        for h in ['08:59','12:00','13:59','18:00']:
            self.assertEqual(ds.period(at(h),at(h)),'idle')
        self.assertEqual(ds.period(at('08:59'),at('18:00')),'peak')


class Provider(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root/'run'
        self.c = ds.config()
        self.enterContext(patch('socket.socket.connect',side_effect=AssertionError('network')))
        self.seen = []

    def test_dry(self):
        with patch('os.getenv',side_effect=AssertionError), patch('httpx.Client') as sync, \
                patch('httpx.AsyncClient') as native, redirect_stdout(io.StringIO()) as output:
            ds.main([])
            sync.assert_not_called()
            native.assert_not_called()
        p = ds.plan(self.c)
        self.assertIn(p['plan_hash'],output.getvalue())
        self.assertEqual(len(p['items']),16)
        self.assertFalse(p['online_allowed'])
        self.assertIsNone(p['worst_cost'])

    def test_invalid(self):
        for k,v in [('base_url','https://api.deepseek.com.evil.invalid'),('api_key','fake'),
                    ('model','deepseek-v4-pro'),('temperature',True),('thinking','enabled'),
                    ('stream',True),('provider_max_retries',1),('agent_max_retries',1),
                    ('max_cost','2.01'),('max_requests',81),('case_ids',['H01']),
                    ('pricing_version','stale')]:
            with self.subTest(k=k),self.assertRaises(ValueError):
                ds.config(**{k:v})

    def test_auth(self):
        h = ds.plan(self.c)['plan_hash']
        with patch('os.getenv',side_effect=AssertionError):
            for a in [None,'bad',h,ds.plan(self.c,simulation=True)['plan_hash']]:
                with self.assertRaises(ValueError):
                    ds.authorize(self.c,a,'deepseek',80,'2.00')
            for key,value in [('max_cost','1'),('max_requests',1)]:
                self.assertNotEqual(h,ds.plan(ds.config(**{key:value}))['plan_hash'])
        with patch.dict('os.environ',{},clear=True),self.assertRaises(ValueError):
            ds.credential()

    def handler(self,request):
        body = json.loads(request.content)
        self.seen.append((str(request.url),body))
        return respond(request,body,'normal',len(self.seen))

    def simulate(self,handler=None,**kw):
        c = ds.config(case_ids=['C01'],**kw)
        return asyncio.run(ds.simulate(self.path,c,handler or self.handler))

    def test_sdk(self):
        summary = self.simulate()
        self.assertEqual(summary['passed'],2)
        self.assertEqual(replay(self.path),summary)
        self.assertEqual({len(b['tools']) for _,b in self.seen},{3,4})
        for url,b in self.seen:
            self.assertEqual(url,'https://api.deepseek.com/chat/completions')
            self.assertEqual(b['thinking'],{'type':'disabled'})
            self.assertEqual((b['model'],b['temperature'],b['max_tokens'],b['stream']),
                             ('deepseek-flash',0,512,False))

    def test_boundaries(self):
        for cash,n in [('0.024096',1),('0.02409599',0),('0.01',0)]:
            self.path = self.root/cash
            self.seen.clear()
            s = self.simulate(max_cost=cash,max_requests=1)
            self.assertEqual(len(self.seen),n)
            self.assertEqual(s['status'],'budget_exhausted')

    def test_errors(self):
        secret = 'FAKE'+'-SENSITIVE-B2'
        for mode in self.c.evaluation_modes:
            for status in [307,429,500,0]:
                self.path = self.root/(mode+str(status))
                def failure(req):
                    self.seen.append(str(req.url))
                    if not status:
                        raise httpx.ReadTimeout(secret)
                    return httpx.Response(status,headers={'location':'https://evil.invalid'},
                                          json={'error':{'message':secret}})
                self.seen.clear()
                out = io.StringIO()
                with redirect_stdout(out),self.assertLogs(level=logging.DEBUG) as logs:
                    logging.debug('start')
                    s = self.simulate(failure,evaluation_modes=[mode])
                self.assertEqual(len(self.seen),1)
                self.assertIsNone(s['total_cost'])
                self.assertEqual(s['reserved_cost'],'0.024096')
                self.assertEqual(s['passed'],0)
                self.assertNotIn(secret,out.getvalue()+str(logs.output)+''.join(
                    p.read_text() for p in self.path.iterdir()))
                self.assertEqual(replay(self.path),s)

    def scripted(self,arguments=None,finish='stop',usage=None,name='query_orders'):
        def handler(req):
            data = self.handler(req).json()
            data['usage'] = sample() if usage is None else usage
            calls = [dict(id=f'call_{i}',type='function',function=dict(name=name,arguments=arg))
                     for i,arg in enumerate(arguments or [])] if len(self.seen)==1 else []
            data['choices'][0].update(finish_reason='tool_calls' if calls else finish,
                                      message=dict(role='assistant',tool_calls=calls,
                                                   content=None if calls else '拒绝回答。'))
            return httpx.Response(200,json=data,headers={'x-request-id':'fixture-id'})
        return handler

    def test_multi(self):
        for mode in self.c.evaluation_modes:
            self.path = self.root/mode
            self.seen.clear()
            s = self.simulate(self.scripted(['{}','{}'],'other_stop'),
                              evaluation_modes=[mode])
            self.assertEqual(s['requests'],2)
            self.assertEqual(read(self.path)['calls'][0]['result']['tool_ids'],['call_0','call_1'])
            self.assertEqual(replay(self.path),s)

    def test_invalid_json(self):
        for mode in self.c.evaluation_modes:
            self.path = self.root/mode
            self.seen.clear()
            s = self.simulate(self.scripted(['{']),evaluation_modes=[mode])
            self.assertEqual(s['passed'],0)
            self.assertEqual(replay(self.path),s)

    def test_unknown_tool(self):
        s = self.simulate(self.scripted(['{}'],name='invented_tool'),evaluation_modes=['http_agent'])
        self.assertEqual(s['passed'],0)
        self.assertEqual(replay(self.path),s)

    def test_text(self):
        s = self.simulate(self.scripted(finish='length'))
        self.assertEqual(s['passed'],0)
        self.assertEqual(s['requests'],2)
        for call in read(self.path)['calls']:
            self.assertEqual(call['result']['request_id'],'fixture-id')
            self.assertEqual(call['result']['usage']['reported'],sample())

    def test_special(self):
        s = self.simulate(self.scripted(usage=dict(sample(),audio_tokens=3)))
        self.assertIsNone(s['total_cost'])
        self.assertEqual(s['requests'],1)
        self.assertEqual(read(self.path)['calls'][0]['result']['usage']['special'],{'audio_tokens':3})

    def test_resume(self):
        original = Ledger.settle
        def interrupt(book,key,r):
            original(book,key,r)
            raise KeyboardInterrupt()
        with patch.object(Ledger,'settle',interrupt), self.assertRaises(KeyboardInterrupt):
            self.simulate()
        c = ds.config(case_ids=['C01'])
        for _ in range(2):
            s = asyncio.run(ds.simulate(self.path,c,self.handler,resume=True))
            self.assertEqual(s['request_usage']['unobserved_calls'],1)
            self.assertEqual(s['requests'],4)
            self.assertEqual(s['request_usage']['total_tokens'],600)
            self.assertEqual(s['performance']['usage']['total_tokens'],450)
            self.assertEqual(replay(self.path),s)
        with Ledger(self.path,ds.plan(c,True),True) as book:
            x = book.calls[0]
            book.settle(x['id'],x['result'])
            with self.assertRaises(ValueError):
                book.settle(x['id'],{})

    def test_cancel_close(self):
        from eval.v2.live.deepseek_sdk import Native
        orig = Native.chat
        clients = []
        async def capture(adapter,*a,**kw):
            clients.append(adapter.sdk)
            return await orig(adapter,*a,**kw)
        def cancel(req):
            raise asyncio.CancelledError()
        with patch.object(Native,'chat',capture):
            s = self.simulate(cancel,evaluation_modes=['http_agent'])
            self.assertEqual(s['request_outcomes'],{'cancelled':1})
            self.assertEqual(read(self.path)['rows'][0]['observation']['facts']['frames'][0]['http'],503)
        self.assertTrue(clients[0].is_closed())
        c = ds.config(case_ids=['C01'],evaluation_modes=['http_agent'])
        s = asyncio.run(ds.simulate(self.path,c,self.handler,resume=True))
        self.assertEqual(s['requests'],1)
        self.assertIsNone(s['total_cost'])
        self.assertFalse(self.seen)

    def test_tamper(self):
        self.simulate()
        for k,v in [('provider','fictional'),('price_version','other'),('requested_model','other'),
                    ('category','timeout'),('usage',None),('band','other')]:
            data = read(self.path)
            data['calls'][0]['result'][k] = v
            with self.subTest(k=k),self.assertRaises(ValueError):
                audit(data)

    def test_error_cannot_pass(self):
        def bad(req):
            data = self.handler(req).json()
            data['choices'][0]['finish_reason'] = 'insufficient_system_resource'
            return httpx.Response(200,json=data)
        s = self.simulate(bad)
        self.assertEqual(s['passed'],0)
        self.assertEqual(s['requests'],1)
        self.assertIsNone(s['total_cost'])
        self.assertEqual(s['request_usage']['total_tokens'],150)
        self.assertEqual(replay(self.path),s)

    def test_echo(self):
        from eval.v2.live.deepseek_sdk import FAKE
        def echo(req):
            data = self.handler(req).json()
            data['choices'][0]['message']['content'] = req.headers['authorization']
            return httpx.Response(200,json=data)
        s = self.simulate(echo)
        self.assertEqual(s['requests'],1)
        self.assertNotIn(FAKE,''.join(p.read_text() for p in self.path.iterdir()))

    def test_limits_and_authorization_independent(self):
        from eval.v2.live.config import plan as mock_plan
        from eval.v2.live.experiments import config as mock_config
        with patch.object(ds,'VERIFIED_INPUT_BOUND',10000),patch.object(ds,'datetime') as clock:
            clock.now.return_value = datetime.fromisoformat('2026-12-23T08:30:00+08:00')
            p = ds.plan(self.c)
            valid = [p['plan_hash'],'deepseek',80,'2.00']
            self.assertEqual(ds.authorize(self.c,*valid),p)
            for i,v in [(0,None),(0,'bad'),(0,mock_plan(mock_config())['plan_hash']),
                        (1,'mock'),(1,None),(2,None),(2,79),(3,None),(3,'1')]:
                args = valid.copy()
                args[i] = v
                with self.assertRaises(ValueError):
                    ds.authorize(self.c,*args)
            with self.assertRaises(ValueError):
                ds.authorize(ds.config(max_cost='1'),*valid)
            clock.now.return_value = datetime.fromisoformat('2026-12-24T08:30:00+08:00')
            with self.assertRaises(ValueError):
                ds.authorize(self.c,*valid)

    def test_final_guard(self):
        from eval.v2.live.deepseek_sdk import Adapter
        original = Adapter.guard
        def change(adapter,request):
            request.url = httpx.URL('https://evil.invalid/')
            original(adapter,request)
        with patch.object(Adapter,'guard',change),self.assertRaises(OSError):
            self.simulate()
        self.assertFalse(self.seen)
        self.assertIsNone(read(self.path)['calls'][0]['sent_at'])

    def test_budget_sample_e(self):
        from eval.v2.live.budget import check_funds, BudgetStop
        with self.assertRaises(BudgetStop):
            check_funds({'available':'0.01'},Decimal('0.02'))

    def test_cache_coverage(self):
        s = self.simulate(self.scripted())
        self.assertEqual(s['request_usage']['known_prompt_cache_hit_tokens'],1200)
        self.assertEqual(s['request_usage']['known_prompt_cache_miss_tokens'],800)
        self.assertIsNone(s['request_usage']['known_reasoning_tokens'])
        self.assertEqual(s['request_usage']['total_tokens'],2200)

    def test_dry_even_with_fixture_key(self):
        from eval.v2.live.deepseek_sdk import FAKE
        with patch.dict('os.environ',{'DEEPSEEK_API_KEY':FAKE},clear=True), \
                patch.object(ds,'credential',side_effect=AssertionError), \
                patch('openai.OpenAI',side_effect=AssertionError),redirect_stdout(io.StringIO()) as output:
            ds.main([])
            with self.assertRaises(ValueError):
                ds.main(['--execute',str(self.path),'--approve-plan',ds.plan(self.c)['plan_hash'],
                         '--authorize-provider','deepseek','--max-cost','2.00','--max-requests','80'])
            self.assertNotIn(FAKE,output.getvalue())
            self.assertFalse(self.path.exists())
