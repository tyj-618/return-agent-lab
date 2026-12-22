"""B1 runs the SDK only through a closed in-memory transport."""
import asyncio
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from eval.v2.live.config import Config, example, plan
from eval.v2.live.ledger import Ledger, Busy, persist
from eval.v2.live.models import FAKE, respond
from eval.v2.live.runner import run, replay, main
from eval.v2.live.budget import charge, reserve_limit, check_funds, BudgetStop


def config(**kw):
    return Config.model_validate_json(json.dumps({**json.loads(example.read_bytes()), **kw}))


def amounts(p=100, c=50):
    return dict(prompt_tokens=p, completion_tokens=c, total_tokens=p+c,
                cached_tokens=0, reasoning_tokens=0)


class LiveTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root/'run'
        self.c = config(evaluation_modes=['legacy_agent'],case_ids=['C01'])
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('network')))

    def execute(self, script='normal', cfg=None, **kw):
        c = cfg or self.c
        return asyncio.run(run(self.path,c,plan(c,script)['plan_hash'],script,**kw))

    def raw(self):
        return json.loads((self.path/'raw.json').read_bytes())['data']

    def test_default_dry(self):
        with patch('os.getenv',side_effect=AssertionError), patch('openai.OpenAI') as sdk, patch('builtins.print'):
            main(['--config',str(example)])
            sdk.assert_not_called()
        self.assertFalse(plan(self.c)['online_allowed'])

    def test_invalid_config(self):
        for k,v in [('max_requests',True),('max_cost','0'),('max_cost','NaN'),('unit_tokens',0),
                    ('input_price','-1'),('output_price','Infinity'),('base_url','https://evil.invalid'),
                    ('provider_max_retries',1),('repetitions',0),('max_output_tokens',False),
                    ('request_timeout',0),('case_ids',['C01','C01']),('api_key',FAKE),
                    ('model',''),('currency','USD'),('temperature',True)]:
            with self.subTest(k=k),self.assertRaises(ValueError):
                config(**{k:v})

    def test_plan_scope(self):
        for delta in [dict(model='mock-v2'),dict(case_ids=['C10']),dict(max_requests=1),
                      dict(repetitions=2),dict(max_cost='1')]:
            other = config(**delta)
            with self.assertRaises(ValueError):
                asyncio.run(run(self.path,other,plan(config())['plan_hash']))
        with self.assertRaises(ValueError):
            asyncio.run(run(self.path,self.c,None))
        self.assertFalse(self.path.exists())

    def test_unknown_ceiling(self):
        for key in ('pricing_verified_at','max_input_tokens'):
            c = config(**{key:None})
            self.assertIsNone(plan(c)['worst_cost'])
            with self.assertRaises(ValueError):
                self.execute(cfg=c)

    def test_included_usage(self):
        self.assertEqual(str(charge(self.c,amounts())),'0.2')
        self.assertEqual(str(charge(self.c,amounts(200))),'0.3')
        for u in [dict(amounts(),cached_tokens=1),dict(amounts(),reasoning_tokens=None),{}]:
            self.assertIsNone(charge(self.c,u))
        self.assertEqual(str(reserve_limit(self.c)),'0.4')

    def test_reference(self):
        c = config(case_ids=['C01','C10'],evaluation_modes=['legacy_agent'],max_cost='1')
        with patch('eval.v2.live.models.respond',wraps=respond) as send:
            s = self.execute('reference',c)
            self.assertEqual(send.call_count,3)
            for _ in range(2):
                self.assertEqual(self.execute('reference',c,resume=True),s)
            self.assertEqual(send.call_count,3)
        self.assertEqual((s['known_cost'],s['reserved_cost'],s['available']),('0.5','0.4','0.1'))
        self.assertEqual(s['uncertain_requests'],1)
        self.assertEqual(s['requests'],3)
        with Ledger(self.path,plan(c,'reference'),True) as book:
            book.settle(book.calls[0]['id'],book.calls[0]['result'])
            with self.assertRaises(BudgetStop):
                check_funds(s,Decimal('0.2'))
            with self.assertRaises(BudgetStop):
                book.reserve('fourth',{})
        self.assertEqual(replay(self.path),s)

    def test_equal_and_insufficient(self):
        for cost,n in [('0.4',1),('0.399',0)]:
            self.path = self.root/cost
            s = self.execute(cfg=config(evaluation_modes=['legacy_agent'],case_ids=['C01'],max_cost=cost))
            self.assertEqual(s['requests'],n)
            self.assertEqual(s['status'],'budget_exhausted')
            self.assertEqual(replay(self.path),s)

    def test_request_limit(self):
        c = config(max_requests=1,evaluation_modes=['http_agent'],case_ids=['C01','C10'])
        s = self.execute(cfg=c)
        self.assertEqual((s['requests'],s['supported'],s['budget_skipped']),(1,2,1))
        self.assertEqual(s['passed'],0)
        self.assertEqual(replay(self.path),s)

    def test_fixed(self):
        with patch('openai.OpenAI',side_effect=AssertionError):
            s = self.execute(cfg=config(evaluation_modes=['fixed_flow']))
        self.assertEqual((s['requests'],s['reserved_cost']),(0,'0'))

    def test_sdk_paths_and_actions(self):
        c = config(case_ids=['C01','C10'],evaluation_modes=['legacy_agent','http_agent'])
        s = self.execute(cfg=c)
        self.assertEqual(s['completed'],4)
        self.assertEqual(s['passed'],4)
        self.assertEqual(replay(self.path),s)
        calls = self.raw()['calls']
        for x in calls:
            self.assertEqual(x['params']['max_tokens'],c.max_output_tokens)
            self.assertEqual(x['params']['temperature'],c.temperature)
            self.assertEqual(x['params']['max_retries'],0)
            self.assertEqual(x['result']['usage'],amounts())
            self.assertEqual(x['result']['response_model'],c.model)
            self.assertTrue(x['result']['request_id'])

    def test_retry(self):
        s = self.execute('retry')
        self.assertEqual((s['requests'],s['passed']),(4,1))
        self.assertEqual(self.raw()['calls'][1]['attempt_index'],2)
        self.assertEqual(replay(self.path),s)

    def test_rate_limit(self):
        s = self.execute('limited')
        self.assertEqual(s['requests'],3)
        self.assertEqual(s['known_cost'],'0')
        self.assertEqual(s['failed'],1)
        self.assertEqual(replay(self.path),s)

    def test_special_timeout_missing_and_disconnect(self):
        for script in ['timeout','disconnect','missing','special','error']:
            self.path = self.root/script
            s = self.execute(script)
            self.assertEqual((s['requests'],s['uncertain_requests'],s['reserved_cost']),(1,1,'0.4'))
            self.assertIsNone(s['total_cost'])
            self.assertEqual(self.execute(script,resume=True),s)
            self.assertEqual(replay(self.path),s)

    def test_invalid_and_text(self):
        for script in ['invalid','text']:
            self.path = self.root/script
            s = self.execute(script,config(case_ids=['C01'],evaluation_modes=['legacy_agent','http_agent']))
            self.assertEqual(s['passed'],0)
            self.assertEqual(replay(self.path),s)

    def test_completed_resume_and_conflict(self):
        s = self.execute()
        with patch('eval.v2.live.models.respond',side_effect=AssertionError):
            self.assertEqual(self.execute(resume=True),s)
        with self.assertRaises(FileExistsError):
            self.execute()
        with self.assertRaises(ValueError):
            self.execute(cfg=config(),resume=True)

    def test_exclusive(self):
        with Ledger(self.path,plan(self.c),False):
            with self.assertRaises(Busy):
                self.execute(resume=True)

    def test_interruption(self):
        for point in ('reserved','sent','before_settle','completed'):
            self.path = self.root/point
            with self.assertRaises(KeyboardInterrupt):
                self.execute(crash=point)
            s = self.execute(resume=True)
            if point in ('sent','before_settle'):
                self.assertEqual((s['requests'],s['uncertain_requests']),(1,1))
            else:
                self.assertEqual((s['requests'],s['passed']),(3,1))
            self.assertEqual(replay(self.path),s)

    def test_cancel(self):
        with self.assertRaises(asyncio.CancelledError):
            self.execute('cancel')
        s = self.execute('cancel',resume=True)
        self.assertEqual((s['requests'],s['uncertain_requests']),(1,1))

    def test_persistence_failure(self):
        with patch('eval.v2.live.ledger.persist',side_effect=OSError), patch('eval.v2.live.models.respond') as send:
            with self.assertRaises(OSError):
                self.execute()
            send.assert_not_called()

    def test_rebuild(self):
        self.execute()
        with patch('eval.v2.live.models.respond',side_effect=AssertionError),patch('sqlite3.connect',side_effect=AssertionError):
            replay(self.path,self.root/'new')
        for f in ('summary.json','verdicts.jsonl','report.md'):
            self.assertEqual((self.path/f).read_bytes(),(self.root/'new'/f).read_bytes())

    def test_tamper(self):
        self.execute()
        for mutate in [lambda x:x['calls'][0].update(known_cost='0'),
                       lambda x:x['calls'].pop(),lambda x:x['calls'].append(x['calls'][0]),
                       lambda x:x['calls'][0]['params'].update(model='other'),
                       lambda x:x['calls'][0]['result']['usage'].update(prompt_tokens=900),
                       lambda x:x['rows'].pop(),lambda x:x['rows'][0]['events'].pop(2),
                       lambda x:x['rows'][0]['events'][2].update(duration_ms=999999),
                       lambda x:x['rows'][0]['events'][2].update(step=-3),
                       lambda x:x['rows'][0].update(repetition=42)]:
            data = self.raw() if not hasattr(self,'saved') else json.loads(self.saved)
            self.saved = json.dumps(data)
            mutate(data)
            persist(self.path/'raw.json',data)
            with self.assertRaises(ValueError):
                replay(self.path,self.root/'bad')

    def test_private(self):
        self.execute('error')
        for f in self.path.iterdir():
            self.assertNotIn(FAKE.encode(),f.read_bytes())
            self.assertNotIn(b'authorization',f.read_bytes().lower())

    def test_retry_denied(self):
        c = config(max_requests=1,evaluation_modes=['legacy_agent'],case_ids=['C01'])
        s = self.execute('limited',c)
        self.assertEqual((s['status'],s['requests']),('budget_exhausted',1))

    def test_mock_usage_must_fit_before_dispatch(self):
        for delta in [dict(max_input_tokens=99),dict(max_output_tokens=49)]:
            with patch('eval.v2.live.models.respond',wraps=respond) as send:
                with self.assertRaises(ValueError):
                    self.execute(cfg=config(**delta))
                send.assert_not_called()

    def test_repeated_cases(self):
        s = self.execute(cfg=config(repetitions=2,case_ids=['C01']))
        self.assertEqual((s['completed'],s['requests']),(6,12))
        self.assertEqual(replay(self.path),s)

    def test_final_dispatch_guard(self):
        with Ledger(self.path,plan(self.c)) as book:
            book.row = book.data['rows'][0]
            book.row.update(status='running')
            x = book.reserve('request',{})
            self.assertIs(book.reserve('request',{}),x)
            x['reserved_cost']='0'
            with self.assertRaises(ValueError):
                book.send(x)
            self.assertIsNone(x['sent_at'])

    def test_write_failed_after_send(self):
        def saving(path,data):
            if data['calls'] and data['calls'][0]['status']=='settled':
                raise OSError('unavailable')
            persist(path,data)
        with patch('eval.v2.live.ledger.persist',side_effect=saving):
            with self.assertRaises(OSError):
                self.execute()
        with patch('eval.v2.live.models.respond',side_effect=AssertionError):
            s = self.execute(resume=True)
        self.assertEqual((s['requests'],s['reserved_cost']),(1,'0.4'))

    def test_broken_raw(self):
        self.execute()
        (self.path/'raw.json').write_bytes(b'{')
        with patch('eval.v2.live.models.respond',side_effect=AssertionError):
            with self.assertRaises(ValueError):
                self.execute(resume=True)

    def test_between_cases_exhausted(self):
        c = config(evaluation_modes=['legacy_agent'],max_requests=3)
        s = self.execute(cfg=c)
        self.assertEqual((s['started'],s['budget_skipped'],s['passed']),(1,1,1))
        self.assertEqual(self.execute(cfg=c,resume=True),s)

    def test_async_errors(self):
        for script in ('timeout','limited','error','disconnect','missing','retry','cancel'):
            self.path = self.root/script
            c = config(evaluation_modes=['http_agent'],case_ids=['C01'])
            with self.subTest(script=script):
                try:
                    s = self.execute(script,c)
                except asyncio.CancelledError:
                    self.assertEqual(script,'cancel')
                    s = self.execute(script,c,resume=True)
                self.assertEqual(s['requests'],dict(limited=3,retry=4).get(script,1))
                self.assertEqual(s['uncertain_requests'],int(script not in ('retry','limited')))
                self.assertEqual(replay(self.path),s)

    def test_missing_sent_evidence(self):
        with self.assertRaises(KeyboardInterrupt):
            self.execute(crash='sent')
        d = self.raw()
        d['calls'].clear()
        persist(self.path/'raw.json',d)
        with self.assertRaises(ValueError):
            self.execute(resume=True)

    def test_pending_identity_and_event_contract(self):
        self.execute()
        raw = json.dumps(self.raw())
        for mutate in [
            lambda d:d['calls'][0]['params'].update(max_tokens=100.0),
            lambda d:d['rows'][0]['events'][2].update(request_attempt_id='unknown'),
            lambda d:d['rows'][0]['events'][2].update(prompt_tokens=101),
            lambda d:d['plan'].update(source='real'),
            lambda d:d.update(commit='invalid'),
            lambda d:d['calls'][0].update(reserved_cost='0.2'),
        ]:
            d = json.loads(raw)
            mutate(d)
            persist(self.path/'raw.json',d)
            with self.subTest(mutate=mutate),self.assertRaises(ValueError):
                replay(self.path,self.root/'bad')

    def test_unsupported_and_no_retries(self):
        from eval.v2.dataset import load
        case = next(x for x in load() if 'legacy_agent' not in x.supported_modes)
        c = config(case_ids=[case.id,'C01'],agent_max_retries=0,evaluation_modes=['legacy_agent'])
        s = self.execute('limited',c)
        self.assertEqual((s['planned'],s['supported'],s['failed'],s['requests']),(2,1,1,1))
        self.assertEqual(replay(self.path),s)
