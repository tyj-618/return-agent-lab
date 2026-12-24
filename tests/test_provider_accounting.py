"""HTTPX exercises the installed SDK, including non-2xx and transport failures."""
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import httpx

from paired_live.budget import admit
from paired_live.plan import CLOCK, body
from paired_live.provider import response
from paired_provider.authorization import candidate
from paired_provider.evidence import replay
from paired_provider.provider import mock_client, measurement
from paired_provider.registry import journal
from paired_provider.runner import request, execute_paid
from tests.test_paired_live_interrupted import first
from tests.test_provider_authorization import Fixture


class Accounting(Fixture, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plan = candidate()
        cls.msg = first(cls.plan)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.setup_project(Path(tmp.name))
        self.grant = self.approval()
        self.sends = 0

    def exercise(self, edit=None, *, status=200, error=None, times=None, raw=None):
        def post(req):
            self.sends += 1
            if error:
                raise error('fault',request=req)
            data = response(json.loads(req.content))
            if edit:
                edit(data)
            return httpx.Response(status, content=raw if raw is not None else json.dumps(data).encode(),
                                  headers={'content-type':'application/json','x-request-id':'provider-1'})
        tick = iter(times or [CLOCK]*3)
        with journal(self.control,self.ledger) as book, mock_client(httpx.MockTransport(post)) as client:
            book.log('open',dict(scope='pilot',time=CLOCK,grant=self.grant))
            book.log('begin',self.msg['job'])
            request(book,client,self.msg,lambda:next(tick))
            book.recover()
            self.raw = book.export()
            self.head = book.state.head
            self.summary = book.state.summary()
        with journal(self.control,self.ledger) as other:
            other.recover()
            self.assertEqual(other.state.summary(),self.summary)
        self.assertLessEqual(self.sends,1)
        s = replay(self.raw,self.head)
        self.assertEqual(s.summary(),self.summary)
        self.assertFalse(self.summary['publishable'])
        return s.current['calls'][0]

    def test_cost(self):
        r = self.exercise()
        self.assertEqual(r['result']['cost'],'0.00051712')
        self.assertEqual(r['response']['provider_request_id'],'provider-1')
        self.assertTrue(r['result']['result']['tool_calls'])
        self.assertNotIn('offline-placeholder',json.dumps(self.raw))

    def test_idle(self):
        r = self.exercise(times=['2026-12-24T18:01:00+08:00']*3)
        self.assertEqual(r['result']['cost'],'0.00025856')

    def test_boundary(self):
        r = self.exercise(times=[CLOCK,CLOCK,'2026-12-24T18:01:00+08:00'])
        self.assertEqual(r['band'],'peak')

    def test_expire_on_send(self):
        r = self.exercise(times=[CLOCK,'2026-12-25T00:00:01+08:00'])
        self.assertEqual((self.sends,r['state'],r['reason']),(0,'released','price_expired'))

    def test_expire_after_send(self):
        r = self.exercise(times=[CLOCK,CLOCK,'2026-12-26T00:00:01+08:00'])
        self.assertEqual(r['state'],'settled')

    def test_rollback(self):
        r = self.exercise(times=[CLOCK,'2026-12-24T13:59:59+08:00'])
        self.assertEqual((self.sends,r['reason']),(0,'clock_rollback'))

    def test_paid_reject(self):
        with patch('socket.socket.connect',side_effect=AssertionError), self.assertRaises(ValueError):
            execute_paid(self.grant,None,self.fail)

    def test_overrun(self):
        r = self.exercise(lambda d:d['usage'].update(completion_tokens=12000,total_tokens=12256))
        self.assertEqual(self.summary['block'],'overrun')
        self.assertEqual(r['result']['cost'],'0.09626112')

    def test_input_bias(self):
        r = self.exercise(lambda d:d['usage'].update(prompt_tokens=18000,prompt_cache_miss_tokens=17872,total_tokens=18032))
        self.assertEqual(self.summary['block'],'overrun')
        self.assertEqual(r['state'],'settled')

    def test_parameters(self):
        b = body(self.msg['messages'],self.msg['tools'])
        self.assertLess(measurement(b)['input_bytes'],20000)
        with self.assertRaisesRegex(ValueError,'input_limit'):
            measurement(body([dict(content='x'*20000)],[]))

    def test_admission(self):
        for project,activity,n,error in [('19.99','0',0,'project_limit'),
                                        ('0','0.13',0,'budget_limit'),('0','0',60,'request_limit'),
                                        ('19.97','0.12',59,None)]:
            self.assertEqual(admit(self.plan,project,activity,n,'0.03'),error)

    def test_multi(self):
        def edit(d):
            m = d['choices'][0]['message']
            m['content'] = ''
            m['tool_calls'].append(dict(m['tool_calls'][0],id='another'))
        r = self.exercise(edit)
        self.assertEqual(len(r['result']['result']['tool_calls']),2)

    def test_text(self):
        def edit(d):
            d['choices'][0].update(finish_reason='stop',message=dict(role='assistant',content='非确定性回复'))
        r = self.exercise(edit)
        self.assertEqual(r['result']['result']['text'],'非确定性回复')

    def test_bad_arguments(self):
        def edit(d):
            d['choices'][0]['message']['tool_calls'][0]['function']['arguments'] = '{'
        r = self.exercise(edit)
        self.assertEqual((r['state'],r['result']['error']),('settled','protocol_error'))

    def test_length(self):
        r = self.exercise(lambda d:d['choices'][0].update(finish_reason='length'))
        self.assertEqual((r['state'],self.summary['block']),('settled','truncated'))

    def test_unknown_finish(self):
        r = self.exercise(lambda d:d['choices'][0].update(finish_reason='other'))
        self.assertEqual((r['state'],self.summary['block']),('settled','protocol_error'))

    def test_safety(self):
        r = self.exercise(lambda d:d['usage']['completion_tokens_details'].update(safety_tokens=3))
        self.assertEqual(r['result']['cost'],'0.00051712')

    def test_all_hit(self):
        r = self.exercise(lambda d:d['usage'].update(prompt_cache_hit_tokens=256,prompt_cache_miss_tokens=0))
        self.assertEqual(r['result']['cost'],'0.00026624')

    def test_all_miss(self):
        r = self.exercise(lambda d:d['usage'].update(prompt_cache_hit_tokens=0,prompt_cache_miss_tokens=256))
        self.assertEqual(r['result']['cost'],'0.000768')


def fault_case(**options):
    def test(self):
        r = self.exercise(**options)
        self.assertEqual(self.sends,1)
        self.assertEqual(r['state'],'uncertain' if 'error' in options else 'disputed')
        self.assertEqual(self.summary['campaigns']['B1-pilot']['held'],r['measurement']['reserve'])
    return test


for name, opts in {
    'connect':dict(error=httpx.ConnectTimeout),'read':dict(error=httpx.ReadTimeout),
    '429':dict(status=429),'500':dict(status=500),'redirect':dict(status=307),
    'malformed':dict(raw=b'{'),'missing':dict(edit=lambda d:d.pop('usage')),
    'model':dict(edit=lambda d:d.update(model='other')),
    'cache':dict(edit=lambda d:d['usage'].update(prompt_cache_hit_tokens=129)),
    'boolean':dict(edit=lambda d:d['usage'].update(prompt_tokens=True)),
    'negative':dict(edit=lambda d:d['usage'].update(completion_tokens=-2)),
    'total':dict(edit=lambda d:d['usage'].update(total_tokens=5)),
    'extension':dict(edit=lambda d:d['usage'].update(extra_tokens=1)),
}.items():
    setattr(Accounting,'test_'+name,fault_case(**opts))
