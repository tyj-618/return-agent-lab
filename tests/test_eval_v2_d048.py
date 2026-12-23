"""External review regressions, using the SDK and actual synthetic Agent paths."""
import asyncio
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from eval.v2.live import deepseek as ds
from eval.v2.live.ledger import Ledger, read
from eval.v2.live.models import respond
from eval.v2.live.review import audit
from eval.v2.live.runner import replay


def responses(reason, *, first=False, mutate=None):
    def handler(request):
        reply = respond(request,json.loads(request.content),'normal',1).json()
        choice = reply['choices'][0]
        if first or choice['finish_reason']=='stop':
            if reason=='missing':
                del choice['finish_reason']
            else:
                choice['finish_reason'] = reason
            if mutate:
                mutate(choice)
        return httpx.Response(200,json=reply)
    return handler


def simulate(path,c,handler,**kw):
    return asyncio.run(ds.simulate(path,c,handler,**kw))


class Local(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket.connect',side_effect=AssertionError('network')))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root/'run'
        self.c = ds.config(case_ids=['C01'])


class Finish(Local):
    def test_external_review(self):
        for reason in ['aborted','length',None,'unknown_error','missing']:
            with self.subTest(reason=reason):
                path = self.root/str(reason)
                s = simulate(path,self.c,responses(reason))
                self.assertEqual(replay(path),s)
                self.assertEqual(s['passed'],0,
                    f"{reason} requests={s['requests']} known_cost={s['known_cost']} replay=True")
                self.assertEqual(s['requests'],6)
                self.assertEqual(s['request_usage']['total_tokens'],900)
                self.assertGreater(Decimal(s['known_cost']),0)
                for row in read(path)['rows']:
                    self.assertEqual(row['status'],'failed')
                    event = [e for e in row['events'] if e['event_type']=='model_attempt'][-1]
                    self.assertEqual(event['finish_reason'],None if reason=='missing' else reason)
                    self.assertEqual(event['outcome'],'error')
                for _ in range(2):
                    self.assertEqual(simulate(path,self.c,responses('stop'),resume=True),s)

    def test_conflicting_tools(self):
        def truncate(choice):
            choice['message']['tool_calls'][0]['function']['arguments']='{'
        def duplicate(choice):
            calls = choice['message']['tool_calls']
            calls.append(calls[0])
        for reason,change in [('length',truncate),('stop',None),('tool_calls',duplicate),
                              ('aborted',None),('unknown_error',None)]:
            with self.subTest(reason=reason):
                path = self.root/reason
                s = simulate(path,self.c,responses(reason,first=True,mutate=change))
                self.assertEqual(s['passed'],0)
                self.assertFalse(any(e['event_type']=='tool_call' for row in read(path)['rows']
                                     for e in row['events']))
                self.assertEqual(replay(path),s)

    def test_empty_tools(self):
        s = simulate(self.path,self.c,responses('tool_calls'))
        self.assertEqual(s['passed'],0)
        self.assertEqual(s['request_outcomes']['protocol_error'],2)

    def test_normal(self):
        s = simulate(self.path,self.c,responses('stop'))
        self.assertEqual((s['passed'],s['requests']),(2,6))
        self.assertEqual(replay(self.path),s)

    def test_tamper(self):
        simulate(self.path,self.c,responses('length'))
        for field,v in [('category','success'),('finish_reason','stop'),('finish_reason','aborted')]:
            data = read(self.path)
            data['calls'][2]['result'][field] = v
            with self.subTest(field=field),self.assertRaises(ValueError):
                audit(data)
        data = read(self.path)
        data['calls'][2]['result']['category']='success'
        data['calls'][2]['result']['finish_reason']='stop'
        with self.assertRaises(ValueError):
            audit(data)


def estimated(**kw):
    return ds.config(**dict(dict(case_ids=['C01'],budget_mode='estimated'),**kw))


def large(tokens):
    def handler(req):
        data = responses('stop')(req).json()
        data['usage'] = dict(prompt_tokens=tokens,completion_tokens=50,total_tokens=tokens+50,
                             prompt_cache_hit_tokens=0,prompt_cache_miss_tokens=tokens)
        return httpx.Response(200,json=data)
    return handler


class Budget(Local):
    def test_modes(self):
        self.assertEqual(self.c.budget_mode,'strict')
        self.assertFalse(ds.plan(self.c)['online_allowed'])
        p = ds.plan(estimated())
        self.assertIsNone(p['worst_cost'])
        self.assertNotEqual(ds.plan(self.c)['plan_hash'],p['plan_hash'])
        self.assertEqual(p['per_request'],'0.034096')

    def test_authorizations(self):
        c = estimated()
        h = ds.plan(c)['plan_hash']
        with patch.object(ds,'datetime') as clock:
            clock.now.return_value = datetime.fromisoformat('2026-12-23T08:00:00+08:00')
            with self.assertRaises(ValueError):
                ds.authorize(c,h,'deepseek',80,'2.00')
            for bad in [None,'bad',ds.plan(self.c)['plan_hash'],ds.plan(c,True)['plan_hash']]:
                with self.assertRaises(ValueError):
                    ds.authorize(c,bad,'deepseek',80,'2.00',True)
            self.assertEqual(ds.authorize(c,h,'deepseek',80,'2.00',True)['plan_hash'],h)
            for delta in [dict(input_safety_factor=1.6),dict(stop_threshold='1.40'),
                          dict(max_estimated_input_tokens=9999),dict(max_output_tokens=511)]:
                with self.assertRaises(ValueError):
                    ds.authorize(estimated(**delta),h,'deepseek',80,'2.00',True)

    def test_types(self):
        for k,v in [('input_safety_factor',True),('input_safety_factor',0.99),
                    ('input_safety_factor','1.5'),('max_estimated_input_tokens',10001),
                    ('max_estimated_input_tokens',False),('stop_threshold','2.01'),
                    ('stop_threshold',1.5),('stop_threshold','0'),('budget_mode','auto')]:
            with self.subTest(k=k),self.assertRaises(ValueError):
                estimated(**{k:v})

    def test_envelope(self):
        from eval.v2.live.budget import envelope, reserve_limit
        c = estimated()
        a = envelope({'messages':[{'role':'system','content':'x'}],'tools':[]})
        self.assertGreater(envelope({'messages':['x'*300],'tools':[]}),a)
        self.assertGreater(envelope({'messages':[],'tools':['z'*300]}),a)
        self.assertEqual(reserve_limit(c,10000),Decimal('0.034096'))
        self.assertEqual(reserve_limit(c,1),Decimal('0.004100'))

    def test_input_denied(self):
        def forbidden(req):
            self.fail('sent')
        s = simulate(self.path,estimated(max_estimated_input_tokens=1),forbidden)
        self.assertEqual((s['requests'],s['status']),(0,'budget_exhausted'))
        self.assertEqual(replay(self.path),s)

    def test_threshold(self):
        simulate(self.path,estimated(max_requests=1),responses('stop'))
        amount = read(self.path)['calls'][0]['reserved_cost']
        for threshold,n in [(amount,1),(str(Decimal(amount)-Decimal('0.000001')),0)]:
            path = self.root/threshold
            s = simulate(path,estimated(stop_threshold=threshold),responses('stop'))
            self.assertEqual((s['requests'],s['status']),(n,'budget_exhausted'))
            self.assertEqual(replay(path),s)

    def test_overrun(self):
        c = estimated()
        s = simulate(self.path,c,large(2200000))
        self.assertEqual(s['requests'],1)
        self.assertGreater(Decimal(s['known_cost']),2)
        self.assertEqual(s['known_cost'],s['total_cost'])
        self.assertTrue(s['estimate_overruns'])
        self.assertEqual(replay(self.path),s)
        with Ledger(self.path,ds.plan(c,True),True) as book:
            x = book.calls[0]
            book.settle(x['id'],x['result'])
        for _ in range(2):
            self.assertEqual(simulate(self.path,c,responses('stop'),resume=True),s)

    def test_request_limit_and_mode(self):
        s = simulate(self.path,estimated(max_requests=1),responses('stop'))
        self.assertEqual(s['requests'],1)
        with self.assertRaises(ValueError):
            simulate(self.path,self.c,responses('stop'),resume=True)

    def test_timeout(self):
        def timeout(req):
            raise httpx.ReadTimeout('fixture')
        c = estimated()
        s = simulate(self.path,c,timeout)
        self.assertEqual(s['requests'],1)
        self.assertIsNone(s['total_cost'])
        self.assertEqual(s['reserved_cost'],read(self.path)['calls'][0]['reserved_cost'])
        self.assertEqual(simulate(self.path,c,responses('stop'),resume=True),s)

    def test_tamper(self):
        simulate(self.path,estimated(),responses('stop'))
        data = read(self.path)
        data['calls'][0]['params']['estimated_input_tokens'] += 1
        with self.assertRaises(ValueError):
            audit(data)

    def test_actual_serialized_estimates(self):
        from eval.v2.live.budget import measurement
        seen = []
        def handler(req):
            seen.append(measurement(estimated(),json.loads(req.content)))
            return responses('stop')(req)
        s = simulate(self.path,estimated(),handler)
        self.assertEqual(s['passed'],2)
        self.assertEqual(len(seen),6)
        for call,m in zip(read(self.path)['calls'],seen,strict=True):
            self.assertEqual(m,{k:call['params'][k] for k in m})
        for i in [0,3]:
            self.assertGreater(seen[i+1]['input_bytes'],seen[i]['input_bytes'])

    def test_guard_recheck(self):
        from eval.v2.live.deepseek_sdk import Adapter
        guard = Adapter.guard
        def forged(adapter,request):
            adapter.current['params']['estimated_input_tokens'] = 1
            guard(adapter,request)
        seen = []
        with patch.object(Adapter,'guard',forged),self.assertRaises(OSError):
            simulate(self.path,estimated(),seen.append)
        self.assertFalse(seen)
        self.assertIsNone(read(self.path)['calls'][0]['sent_at'])

    def test_underestimated_even_if_cheap(self):
        def cached(req):
            data = large(20000)(req).json()
            data['usage'].update(prompt_cache_hit_tokens=20000,prompt_cache_miss_tokens=0)
            return httpx.Response(200,json=data)
        s = simulate(self.path,estimated(),cached)
        self.assertEqual(s['estimate_overruns'][0]['reasons'],['input'])
        self.assertEqual(s['requests'],1)
        self.assertEqual(s['status'],'budget_exhausted')

    def test_missing_usage(self):
        def missing(req):
            data = responses('aborted',first=True)(req).json()
            del data['usage']
            return httpx.Response(200,json=data)
        s = simulate(self.path,estimated(),missing)
        self.assertEqual((s['status'],s['requests']),('uncertain',1))
        self.assertIsNone(s['total_cost'])
        self.assertGreater(Decimal(s['reserved_cost']),0)
        self.assertEqual(replay(self.path),s)

    def test_unknown_usage_on_http(self):
        def broken(req):
            raise httpx.ReadError('offline')
        for i,exc in enumerate([broken,lambda req: (_ for _ in ()).throw(asyncio.CancelledError())]):
            path = self.root/str(i)
            c = estimated(evaluation_modes=['http_agent'])
            s = simulate(path,c,exc)
            self.assertIsNone(s['total_cost'])
            self.assertEqual(s['requests'],1)
            self.assertEqual(simulate(path,c,responses('stop'),resume=True),s)

    def test_stop_before_first_http(self):
        c = estimated(evaluation_modes=['http_agent'],max_estimated_input_tokens=1)
        s = simulate(self.path,c,responses('stop'))
        self.assertEqual(s['requests'],0)
        self.assertEqual(s['status'],'budget_exhausted')
        self.assertEqual(replay(self.path),s)

    def test_interrupted(self):
        c = estimated()
        with self.assertRaises(KeyboardInterrupt):
            simulate(self.path,c,responses('stop'),crash='sent')
        s = simulate(self.path,c,responses('stop'),resume=True)
        self.assertEqual((s['requests'],s['interrupted']),(1,1))
        self.assertIsNone(s['total_cost'])
        self.assertEqual(s['request_usage']['unobserved_calls'],1)

    def test_period_crossing(self):
        self.assertEqual(ds.period(datetime.fromisoformat('2026-12-23T08:59:59+08:00'),
                                   datetime.fromisoformat('2026-12-23T09:00:00+08:00')),'peak')

    def test_cost_overrun_without_input_deviation(self):
        def excess(req):
            data = responses('length',first=True)(req).json()
            data['usage'] = dict(prompt_tokens=100,completion_tokens=10000,total_tokens=10100,
                                 prompt_cache_hit_tokens=0,prompt_cache_miss_tokens=100)
            return httpx.Response(200,json=data)
        s = simulate(self.path,estimated(),excess)
        x = read(self.path)['calls'][0]
        self.assertEqual(s['requests'],1)
        self.assertEqual(x['estimate_overruns'],['output','cost'])
        self.assertGreater(Decimal(x['known_cost']),Decimal(x['reserved_cost']))
        self.assertEqual(s['total_cost'],x['known_cost'])
        self.assertEqual(replay(self.path),s)
