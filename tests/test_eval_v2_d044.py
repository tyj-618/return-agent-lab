"""D044. Exercise the real settle-to-row-save window with an offline SDK."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from eval.v2.live.config import plan
from eval.v2.live.experiments import config
from eval.v2.live.ledger import Ledger, read, persist
from eval.v2.live.models import AsyncClient, respond
from eval.v2.live.review import audit
from eval.v2.live.runner import run, replay


def interrupt(path, *, repeats=1, mode='legacy_agent', at=1):
    c = config(case_ids=['C01'], evaluation_modes=[mode], repetitions=repeats)
    args = path, c, plan(c)['plan_hash']
    settle, chat = Ledger.settle, AsyncClient.chat

    def inject(book, key, result):
        settle(book, key, result)
        if len(book.calls) == at:
            raise KeyboardInterrupt()

    async def invoke():
        parent = asyncio.current_task()
        errors = []
        asyncio.get_running_loop().set_exception_handler(lambda loop, ctx: errors.append(ctx))

        async def bridge(*a, **kw):
            try:
                return await chat(*a, **kw)
            except KeyboardInterrupt:
                # Don't let SIGINT semantics escape a child task into the event loop.
                parent.cancel()
                raise asyncio.CancelledError() from None

        with patch.object(Ledger, 'settle', inject), patch.object(AsyncClient, 'chat', bridge):
            try:
                await run(*args)
            except asyncio.CancelledError:
                parent.uncancel()
                if mode != 'http_agent':
                    raise
            except KeyboardInterrupt:
                if mode != 'legacy_agent':
                    raise
            else:
                raise AssertionError('interruption missing')
        if errors or asyncio.all_tasks() != {parent}:
            raise AssertionError('unclean loop shutdown')

    asyncio.run(invoke())
    before = read(path)
    if len(before['calls']) != at or before['calls'][-1]['status'] != 'settled':
        raise AssertionError('missing durable settlement')
    return args


class LedgerUsageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('network')))

    def test_post_settlement(self):
        for mode, at, repeats in [('legacy_agent',1,1), ('legacy_agent',1,2),
                                  ('http_agent',1,1), ('legacy_agent',2,1), ('legacy_agent',3,1)]:
            with self.subTest(mode=mode, at=at, repeats=repeats):
                path = self.root/f'{mode}-{at}-{repeats}'
                with patch('eval.v2.live.models.respond', wraps=respond) as send:
                    args = interrupt(path, mode=mode, at=at, repeats=repeats)
                    snapshot = read(path)['calls']
                    s = asyncio.run(run(*args, resume=True))
                    self.assertEqual(asyncio.run(run(*args, resume=True)), s)
                    self.assertEqual(send.call_count, at + 3*(repeats-1))
                self.assertEqual(replay(path), s)
                self.assertEqual(replay(path), s)
                d = read(path)
                self.assertEqual(d['calls'][:at], snapshot)
                first = d['rows'][0]
                self.assertEqual((first['status'], first['events'], first['observation']),
                                 ('interrupted', [], None))
                self.assertEqual((s['passed'], s['completed'], s['interrupted']), (repeats-1,repeats-1,1))
                self.assertEqual(s['performance']['usage']['calls'], 3*(repeats-1))
                self.assertEqual(s['known_cost'], ['0','0.2','0.4','0.6','0.8'][s['requests']])
                total = sum(x['result']['usage']['total_tokens'] for x in d['calls'])
                u = s['request_usage']
                self.assertEqual(u['total_tokens'], total, f"requests={s['requests']} cost={s['known_cost']} coverage={s['usage_coverage']}")
                self.assertEqual((u['calls'],u['complete_usage_calls']), (s['requests'],)*2)
                self.assertEqual((u['known_prompt_tokens'],u['known_completion_tokens'],
                                  u['known_total_tokens']), (100*u['calls'],50*u['calls'],total))
                self.assertEqual((u['observed_calls'],u['unobserved_calls']), (3*(repeats-1),at))
                self.assertEqual((u['known_cost'],u['reserved_cost']), (s['known_cost'],'0'))
                out = self.root/(path.name+'-rebuilt')
                self.assertEqual(replay(path,out),s)
                for f in out.iterdir():
                    self.assertEqual(f.read_bytes(), (path/f.name).read_bytes())

    def test_coverage_and_cost_are_independent(self):
        for script, expected in [
            ('normal',(3,3,0,0,450,'0.6','0')),
            ('missing',(1,0,0,1,None,'0','0.4')),
            ('partial',(1,0,1,0,None,'0','0.4')),
            ('special',(1,1,0,0,150,'0','0.4')),
            ('retry',(4,3,0,1,None,'0.6','0')),
            ('reference',(3,2,0,1,None,'0.5','0.4')),
            ('limited',(3,0,0,3,None,'0','0')),
        ]:
            with self.subTest(script=script):
                c = config(case_ids=['C01'],evaluation_modes=['legacy_agent'])
                s = asyncio.run(run(self.root/script,c,plan(c,script)['plan_hash'],script))
                u = s['request_usage']
                self.assertEqual(tuple(u[k] for k in ('calls','complete_usage_calls','partial_usage_calls',
                    'missing_usage_calls','total_tokens','known_cost','reserved_cost')),expected)
                self.assertEqual(u['coverage'],expected[1]/expected[0])
                self.assertEqual(u['coverage'],s['usage_coverage'])
                self.assertEqual(u['unobserved_calls'],0)
                self.assertEqual(u['calls'],s['performance']['usage']['calls'])
                if script=='partial':
                    self.assertEqual(u['known_prompt_tokens'],100)
                    self.assertIsNone(u['known_completion_tokens'])
                if script=='special':
                    self.assertEqual(u['special_usage']['present'],1)
                    self.assertIsNone(u['total_cost'])
                if script=='missing':
                    self.assertIsNone(u['known_prompt_tokens'])
                if script=='retry':
                    self.assertEqual(u['known_total_tokens'],450)

    def test_unsent_and_unsettled(self):
        c = config(case_ids=['C01'],evaluation_modes=['legacy_agent'],max_requests=1)
        for point in ('reserved','sent'):
            path = self.root/point
            args = path,c,plan(c)['plan_hash']
            with self.assertRaises(KeyboardInterrupt):
                asyncio.run(run(*args,crash=point))
            u = audit(read(path))[0]['request_usage']
            self.assertEqual(u['calls'],int(point=='sent'))
            self.assertIsNone(u['total_tokens'])
            self.assertEqual(u['reserved_cost'],'0.4')
            s = asyncio.run(run(*args,resume=True))
            u = s['request_usage']
            self.assertEqual(u['calls'],1)
            if point=='reserved':
                self.assertEqual(read(path)['calls'][0]['status'],'released')
                self.assertEqual((s['status'],u['known_cost'],u['total_tokens']),('budget_exhausted','0.2',150))
            else:
                self.assertEqual((u['missing_usage_calls'],u['unobserved_calls']),(1,1))

    def test_tamper(self):
        path = self.root/'run'
        args = interrupt(path,repeats=2)
        s = asyncio.run(run(*args,resume=True))
        s['request_usage']['known_total_tokens'] = 450
        (path/'summary.json').write_text(json.dumps(s))
        with self.assertRaises(ValueError):
            replay(path)
        original = json.dumps(read(path))
        for modify in (lambda d:d['calls'][0]['result']['usage'].update(prompt_tokens=0),
                       lambda d:d['rows'][1]['events'].pop(2),
                       lambda d:d['rows'][0].update(status='completed')):
            data = json.loads(original)
            modify(data)
            persist(path/'raw.json',data)
            with self.assertRaises(ValueError):
                replay(path,self.root/'tampered')
