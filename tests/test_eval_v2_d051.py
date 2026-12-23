"""D051: real response shape, synthetic transports only."""
import asyncio
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from eval.v2.live import deepseek as ds
from eval.v2.live.deepseek_price import cost, normalize
from eval.v2.live.ledger import Ledger, read
from eval.v2.live.models import respond
from eval.v2.live.runner import replay


def sample(safety=0):
    return dict(prompt_tokens=873,completion_tokens=28,total_tokens=901,
                prompt_cache_hit_tokens=0,prompt_cache_miss_tokens=873,
                prompt_tokens_details=dict(cached_tokens=0),
                completion_tokens_details=dict(reasoning_tokens=0,safety_tokens=safety))


def trial(path,c,usage,*,seen=None,abort=False,resume=False):
    sent = [] if seen is None else seen
    def handler(req):
        sent.append(req.url.host)
        body = json.loads(req.content)
        index = len(sent)
        data = respond(req,body,'normal',index).json()
        data['usage'] = usage(index) if callable(usage) else usage
        if abort:
            data['choices'][0]['finish_reason'] = 'aborted'
        return httpx.Response(200,json=data)
    return asyncio.run(ds.simulate(path,c,handler,resume=resume))


def config(**kw):
    return ds.config(**dict(dict(case_ids=['C01'],budget_mode='estimated'),**kw))


class SafetyUsageTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket.connect',side_effect=AssertionError('network')))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root/'run'

    def check_price(self,raw):
        u = normalize(raw)
        self.assertEqual(cost(u,'idle'),Decimal('0.000985'),u['special'])
        self.assertEqual(cost(u,'peak'),Decimal('0.001970'))
        self.assertEqual(u['reported'],raw)
        self.assertEqual(u['special'],{})
        self.assertEqual((u['prompt_tokens'],u['completion_tokens'],u['total_tokens']),(873,28,901))
        self.assertEqual(u['reasoning_tokens'],raw['completion_tokens_details']['reasoning_tokens'])
        self.assertEqual(u.get('safety_tokens'),raw['completion_tokens_details'].get('safety_tokens'))

    def test_real_zero(self):
        self.check_price(sample())

    def test_positive(self):
        self.check_price(sample(3))

    def test_absent(self):
        raw = sample()
        del raw['completion_tokens_details']['safety_tokens']
        self.check_price(raw)
        self.assertNotIn('safety_tokens',normalize(raw)['reported']['completion_tokens_details'])

    def test_both_agents(self):
        for value in (0,3):
            with self.subTest(value=value):
                path = self.root/str(value)
                raw = sample(value)
                seen = []
                s = trial(path,config(),raw,seen=seen)
                self.assertEqual((s['requests'],s['passed'],s['uncertain_requests']),(6,2,0))
                self.assertEqual(s['request_usage']['total_tokens'],5406)
                self.assertEqual(s['performance']['usage']['total_tokens'],5406)
                d = read(path)
                for row in d['rows']:
                    models = [e for e in row['events'] if e['event_type']=='model_attempt']
                    self.assertEqual([e['total_tokens'] for e in models],[901]*3)
                    self.assertTrue(models[0]['tool_ids'])
                    self.assertEqual(models[-1]['finish_reason'],'stop')
                for x in d['calls']:
                    r = x['result']
                    self.assertEqual(r['usage']['reported'],raw)
                    self.assertEqual(r['usage']['safety_tokens'],value)
                    self.assertEqual(x['status'],'settled')
                    self.assertEqual(Decimal(x['known_cost']),Decimal('0.000985' if r['band']=='idle' else '0.001970'))
                self.assertEqual(sum(Decimal(x['known_cost']) for x in d['calls']),Decimal(s['total_cost']))
                self.assertEqual(trial(path,config(),raw,resume=True,seen=seen),s)
                self.assertEqual(len(seen),6)
                self.assertEqual(replay(path),s)

    def test_subset_bounds_independent_of_reasoning(self):
        raw = sample(28)
        raw['completion_tokens_details']['reasoning_tokens'] = 28
        self.check_price(raw)

    def test_invalid_values(self):
        for v in (29,-1,True,False,'3',3.0,0.5,float('nan'),float('inf'),None,{},[]):
            with self.subTest(value=v), self.assertRaises(ValueError):
                normalize(sample(v))

    def test_missing_parent_and_contradictions(self):
        raw = sample()
        del raw['completion_tokens']
        for r in (raw,dict(sample(1),completion_tokens=None),dict(sample(3),total_tokens=900),
                  dict(sample(3),total_tokens=902),dict(sample(),prompt_cache_hit_tokens=1)):
            with self.subTest(raw=r), self.assertRaises(ValueError):
                normalize(r)

    def test_unknown_exact_paths(self):
        for group,name in [(None,'safety_tokens'),(None,'unknown_billable_tokens'),
                           ('prompt_tokens_details','safety_tokens'),
                           ('prompt_tokens_details','other'),
                           ('completion_tokens_details','unknown_billable_tokens'),
                           ('completion_tokens_details','safety_tokens_extra')]:
            for value in (0,7):
                with self.subTest(group=group,name=name,value=value):
                    raw = sample(3)
                    (raw[group] if group else raw)[name] = value
                    u = normalize(raw)
                    self.assertEqual(u['special'],{(group+'.' if group else '')+name:value})
                    self.assertEqual(u['safety_tokens'],3)
                    self.assertEqual(u['reported'],raw)
                    self.assertIsNone(cost(u,'peak'))
                    self.assertIsNone(cost(u,'idle'))

    def test_unknown_structure(self):
        for name in ('prompt_tokens_details','completion_tokens_details','other_details'):
            raw = sample()
            raw.setdefault(name,{})['billing'] = {'safety_tokens':0}
            with self.subTest(name=name), self.assertRaises(ValueError):
                normalize(raw)

    def test_cache_and_reasoning(self):
        raw = sample(3)
        raw.update(prompt_cache_hit_tokens=400,prompt_cache_miss_tokens=473)
        raw['prompt_tokens_details']['cached_tokens'] = 400
        raw['completion_tokens_details']['reasoning_tokens'] = 7
        s = trial(self.path,config(),raw)
        self.assertEqual((s['requests'],s['passed']),(6,2))
        stats = s['request_usage']
        self.assertEqual((stats['known_prompt_cache_hit_tokens'],stats['known_prompt_cache_miss_tokens'],
                          stats['known_reasoning_tokens'],stats['total_tokens']),(2400,2838,42,5406))
        for x in read(self.path)['calls']:
            self.assertEqual(Decimal(x['known_cost']),Decimal('0.000593' if x['result']['band']=='idle' else '0.001186'))
        self.assertEqual(replay(self.path),s)

    def test_known_and_held(self):
        def usage(i):
            raw = sample()
            if i==2:
                raw['completion_tokens_details']['unknown_billable_tokens'] = 0
            return raw
        for mode in ('legacy_agent','http_agent'):
            path = self.root/mode
            c = config(evaluation_modes=[mode])
            s = trial(path,c,usage)
            a,b = read(path)['calls']
            self.assertEqual((a['status'],b['status']),('settled','uncertain'))
            self.assertEqual((s['known_cost'],s['reserved_cost'],s['total_cost']),
                             (a['known_cost'],b['reserved_cost'],None))
            self.assertEqual(s['request_usage']['total_tokens'],1802)
            self.assertEqual(trial(path,c,usage,resume=True),s)
            self.assertEqual(replay(path),s)

    def test_aborted(self):
        s = trial(self.path,config(),sample(3),abort=True)
        self.assertEqual((s['passed'],s['failed'],s['requests']),(0,2,2))
        self.assertEqual(s['request_outcomes'],{'aborted':2})
        self.assertEqual(s['request_usage']['total_tokens'],1802)
        self.assertGreater(Decimal(s['total_cost']),0)
        self.assertFalse(any(e['event_type']=='tool_call' for row in read(self.path)['rows'] for e in row['events']))
        self.assertEqual(replay(self.path),s)

    def test_budget(self):
        c = config(max_requests=1)
        s = trial(self.path,c,sample())
        self.assertEqual((s['status'],s['requests'],s['uncertain_requests']),('budget_exhausted',1,0))
        self.assertEqual(s['request_usage']['total_tokens'],901)
        self.assertEqual(trial(self.path,c,sample(),resume=True),s)
        self.assertEqual(replay(self.path),s)

    def test_post_settlement(self):
        s = interrupted(self.path)
        self.assertEqual((s['requests'],s['interrupted'],s['passed']),(4,1,1))
        self.assertEqual(s['request_usage']['total_tokens'],3604)
        self.assertEqual(s['performance']['usage']['total_tokens'],2703)
        self.assertEqual(s['request_usage']['unobserved_calls'],1)
        self.assertEqual(replay(self.path),s)

    def test_rebuild_and_tampering(self):
        from eval.v2.live.review import audit
        from eval.v2.live.safety_gate import checkpoint_hash
        s = trial(self.path,config(),sample(3))
        out = self.root/'rebuilt'
        self.assertEqual(replay(self.path,out),s)
        for file in out.iterdir():
            self.assertEqual(file.read_bytes(),(self.path/file.name).read_bytes())
        for reported in (False,True):
            d = read(self.path)
            u = d['calls'][0]['result']['usage']
            target = u['reported']['completion_tokens_details'] if reported else u
            target['safety_tokens'] = 4
            d['checkpoint_hash'] = checkpoint_hash(d)
            with self.assertRaises(ValueError):
                audit(d)


def interrupted(path):
    original = Ledger.settle
    def crash(book,key,result):
        original(book,key,result)
        raise KeyboardInterrupt()
    seen = []
    c = config()
    with patch.object(Ledger,'settle',crash):
        try:
            trial(path,c,sample(),seen=seen)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('missing interruption')
    first, = read(path)['calls']
    assert first['status']=='settled'
    s = trial(path,c,sample(),seen=seen,resume=True)
    assert trial(path,c,sample(),seen=seen,resume=True)==s
    assert read(path)['calls'][0]==first and len(seen)==4
    return s
