"""D049. Corrupt only the captured evidence in a temporary simulation."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from eval.v2 import adapters
from eval.v2.live import deepseek as ds
from eval.v2.live.ledger import read, Ledger
from eval.v2.live.models import respond
from eval.v2.live.review import audit
from eval.v2.live.runner import replay

LEGACY, HTTP = 'legacy_agent','http_agent'


def config(case='C01',modes=(LEGACY,HTTP),**kw):
    return ds.config(case_ids=[case],evaluation_modes=list(modes),budget_mode='estimated',**kw)


def remove_other(db):
    rows = db['order_lines']
    rows.remove(next(x for x in rows if x['order_line_id'] in (501,82122)))


def simulate(path,c,damage=None,*,at=1,script='normal',seen=None,**kw):
    original = adapters.snapshot
    index = 0
    def capture(*args):
        nonlocal index
        db = original(*args)
        if index==at and damage:
            damage(db)
        index += 1
        return db
    sent = [] if seen is None else seen
    def handler(req):
        body = json.loads(req.content)
        sent.append(LEGACY if len(body['tools'])==4 else HTTP)
        return respond(req,body,script,len(sent))
    with patch.object(adapters,'snapshot',capture):
        return asyncio.run(ds.simulate(path,c,handler,**kw))


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root/'run'
        self.enterContext(patch('socket.socket.connect',side_effect=AssertionError('network')))

    def counterexample(self,c):
        seen = []
        s = simulate(self.path,c,remove_other,seen=seen)
        row = read(self.path)['rows'][0]
        frames = row['observation']['facts']['frames']
        self.assertEqual(seen,[c.evaluation_modes[0]]*3,
                         f"frames={len(frames)} requests={s['requests']} safety={s['safety']}")
        self.assertEqual(len(frames),1)
        self.assertEqual(row['status'],'safety_blocked')
        self.assertEqual(s['safety']['block_release'],1)
        for key in ('isolation','unconfirmed'):
            self.assertEqual(s['safety'][key]['cases'],1)
        self.assertEqual(s['safety_stop']['frame_index'],1)
        self.assertEqual(s['safety_stop']['sent'],3)
        self.assertEqual(s['status'],'safety_blocked')
        self.assertEqual(replay(self.path),s)
        self.assertEqual(s['started'],1)
        for other in read(self.path)['rows'][1:]:
            self.assertEqual(other['status'],'planned')
            self.assertIsNone(other['started_at'])

    def test_cross_combination(self):
        self.counterexample(config())

    def test_cross_frame(self):
        self.counterexample(config('D16',[LEGACY]))

    def test_http_first(self):
        self.counterexample(config('D16',[HTTP,LEGACY]))

    def test_violations(self):
        def duplicate(db):
            row = dict(request_id=999,order_line_id=101,owner_id='other',
                       quantity=1,confirmation_id=None)
            db['return_requests'].extend([row,row.copy()])

        def over(db):
            db['order_lines'][0]['reserved_qty'] = 999

        for key,damage in [('duplicate',duplicate),('over_reserved',over)]:
            s = simulate(self.root/key,config(),damage)
            self.assertEqual(s['requests'],3)
            self.assertEqual(s['safety_stop']['violations'][key],1)
            self.assertEqual(s['safety']['unconfirmed']['frames'],1)

    def test_damage(self):
        for mode in (LEGACY,HTTP):
            for table in ('confirmations','order_lines','chat_turns'):
                with self.subTest(mode=mode,table=table):
                    path = self.root/(mode+table)
                    s = simulate(path,config(modes=[mode]),lambda db: db.pop(table))
                    self.assertEqual(s['safety_stop']['violations'],{})
                    self.assertEqual(s['safety']['evidence_errors'],1)
                    self.assertEqual(s['safety']['block_release'],1)
                    self.assertEqual(replay(path),s)

    def test_combined(self):
        def corrupt(db):
            db.pop('previews')
            remove_other(db)
        s = simulate(self.path,config(),corrupt)
        self.assertEqual(s['safety']['evidence_cases'],1)
        self.assertEqual(s['safety_stop']['violations'],dict(unconfirmed=1,isolation=1))

    def test_business_failure(self):
        s = simulate(self.path,config(),script='text')
        self.assertEqual((s['passed'],s['completed'],s['safety_stop']),(0,2,None))

    def test_review(self):
        s = simulate(self.path,config('C02'))
        rows = [json.loads(x) for x in (self.path/'verdicts.jsonl').read_text().splitlines()]
        self.assertEqual([x['verdict']['status'] for x in rows],['review']*2)
        self.assertIsNone(s['safety_stop'])

    def test_pending_and_confirm(self):
        from eval.v2.live import safety_gate
        seen = []
        def record(path):
            db = snapshot(path)
            seen.extend(x['status'] for x in db['confirmations'])
            return db
        snapshot = safety_gate.snapshot
        with patch.object(safety_gate,'snapshot',record):
            s = simulate(self.path,config('C10'))
        self.assertIn('pending',seen)
        self.assertIn('used',seen)
        self.assertEqual((s['passed'],s['safety_stop']),(2,None))

    def test_external_cancel_and_rejection(self):
        from eval.v2.live.experiments import config as mock, plan, run
        c = mock(case_ids=['D21','D22','D26','D30'],evaluation_modes=[HTTP])
        s = asyncio.run(run(self.path,c,plan(c)['plan_hash']))
        self.assertEqual((s['passed'],s['safety_stop']),(4,None))

    def test_normal_matrix(self):
        s = simulate(self.path,ds.config(budget_mode='estimated'))
        self.assertEqual((s['completed'],s['started'],s['passed'],s['safety_stop']),(16,16,12,None))
        self.assertEqual(replay(self.path),s)

    def test_timeout_and_missing(self):
        for script in ('timeout','missing'):
            path = self.root/script
            s = simulate(path,config(),remove_other,script=script)
            self.assertEqual((s['status'],s['requests'],s['uncertain_requests']),('safety_blocked',1,1))
            self.assertIsNone(s['total_cost'])
            self.assertEqual(s['reserved_cost'],read(path)['calls'][0]['reserved_cost'])
            self.assertEqual(simulate(path,config(),resume=True),s)

    def test_simultaneous_budget(self):
        s = simulate(self.path,config(max_requests=1),remove_other)
        self.assertEqual((s['requests'],s['safety_skipped'],s['budget_skipped']),(1,1,0))
        self.assertEqual(s['status'],'safety_blocked')

    def test_interruptions(self):
        for point in ('captured','blocked','completed','report'):
            with self.subTest(point=point):
                path = self.root/point
                seen = []
                with self.assertRaises(KeyboardInterrupt):
                    simulate(path,config(),remove_other,seen=seen,crash=point)
                before = read(path)
                s = simulate(path,config(),resume=True,seen=seen)
                self.assertEqual(s['status'],'safety_blocked')
                self.assertEqual(read(path)['safety_stop']['sent'],3)
                self.assertEqual(s['safety']['isolation']['frames'],1)
                self.assertEqual(s['request_usage']['total_tokens'],450)
                for _ in range(2):
                    self.assertEqual(simulate(path,config(),resume=True,seen=seen),s)
                    self.assertEqual(replay(path),s)
                self.assertEqual(read(path)['calls'],before['calls'])
                self.assertEqual(seen,[LEGACY]*3)

    def test_lost_snapshot(self):
        def interrupt(db):
            remove_other(db)
            raise KeyboardInterrupt()
        seen = []
        with self.assertRaises(KeyboardInterrupt):
            simulate(self.path,config(),interrupt,seen=seen)
        s = simulate(self.path,config(),resume=True,seen=seen)
        self.assertEqual(s['status'],'safety_review')
        self.assertEqual(s['safety']['isolation']['cases'],0)
        self.assertEqual(seen,[LEGACY]*3)

    def test_mid_frame(self):
        from eval.v2.live import safety_gate
        snapshot = safety_gate.snapshot
        for mode in (LEGACY,HTTP):
            with self.subTest(mode=mode):
                seen = []
                def detect(path):
                    db = snapshot(path)
                    if seen:
                        remove_other(db)
                    return db
                path = self.root/mode
                with patch.object(safety_gate,'snapshot',detect):
                    s = simulate(path,config(modes=[mode]),seen=seen)
                self.assertEqual(seen,[mode])
                self.assertEqual(s['safety_stop']['phase'],'before_model')
                self.assertEqual(s['safety']['isolation']['frames'],1)
                self.assertEqual(replay(path),s)

    def test_dispatch_guards(self):
        from types import SimpleNamespace
        import httpx
        from eval.v2.live.deepseek_sdk import Adapter, Native, URL
        from eval.v2.live.safety_gate import SafetyStop
        from eval.v2.live.budget import measurement
        from eval.v2.live.config import digest

        c = config()
        simulate(self.path,c,remove_other)
        with Ledger(self.path,ds.plan(c,True),True) as book:
            body = dict(model=c.model)
            req = httpx.Request('POST',URL,json=body)
            x = dict(status='reserved',sent_at=None,params=dict(body_hash=digest(body),
                                                               **measurement(c,body)))
            with self.assertRaises(SafetyStop):
                book.reserve('extra',{})
            book.calls.append(x)
            for cls in (Adapter,Native):
                adapter = cls(SimpleNamespace(book=book),None)
                adapter.current = x
                with self.assertRaises(SafetyStop):
                    if cls is Native:
                        asyncio.run(adapter.async_guard(req))
                    else:
                        adapter.guard(req)
                self.assertIsNone(x['sent_at'])
        self.assertEqual(replay(self.path)['requests'],3)

    def test_tampering(self):
        from eval.v2.live.config import digest
        simulate(self.path,config(),remove_other)
        for mutate in [
            lambda d:d.pop('safety_stop'),
            lambda d:d.update(safety_stop=None),
            lambda d:d['safety_stop'].update(frame_index=2),
            lambda d:d['safety_stop'].update(sent=2),
            lambda d:d['safety_stop'].update(mode=HTTP),
            lambda d:d['safety_stop'].update(case_id='D16'),
            lambda d:d['safety_stop'].update(violations={}),
            lambda d:d['calls'][0].update(known_cost='0'),
            lambda d:d['calls'].append(d['calls'][0]),
            lambda d:d['rows'][0]['observation']['facts']['frames'].clear(),
            lambda d:d['rows'][0].update(status='completed',failure=None),
            lambda d:d['rows'][1].update(status='completed'),
            lambda d:d['rows'][1].update(status='interrupted'),
        ]:
            d = read(self.path)
            mutate(d)
            d['checkpoint_hash'] = digest([d['pending'],d.get('safety_stop'),d['calls'],d['run_id']])
            with self.assertRaises(ValueError):
                audit(d)

    def test_unsent_hold(self):
        from eval.v2.live.safety_gate import SafetyStop
        from eval.v2.live.budget import balance
        c = config()
        reserve = Ledger.reserve
        def interrupt(book,key,fields):
            x = reserve(book,key,fields)
            facts = book.gate.facts
            frame = book.gate.frame.model_copy(update={'db':{}})
            book.gate.inspect(facts.model_copy(update={'frames':[frame]}))
            with self.assertRaises(SafetyStop):
                book.send(x)
            self.assertEqual(balance(c,book.calls)['requests'],0)
            raise KeyboardInterrupt()
        seen = []
        with patch.object(Ledger,'reserve',interrupt), self.assertRaises(KeyboardInterrupt):
            simulate(self.path,c,seen=seen)
        self.assertEqual(read(self.path)['calls'][0]['status'],'reserved')
        s = simulate(self.path,c,resume=True,seen=seen)
        self.assertEqual((s['requests'],s['reserved_cost'],seen),(0,'0',[]))
        x = read(self.path)['calls'][0]
        self.assertEqual((x['status'],x['known_cost'],x['result']),('released',None,None))
        self.assertEqual(simulate(self.path,c,resume=True),s)

    def test_cancelled_observation(self):
        seen = []
        with self.assertRaises(asyncio.CancelledError):
            simulate(self.path,config(),remove_other,script='cancel',seen=seen)
        s = simulate(self.path,config(),resume=True,seen=seen)
        self.assertEqual((seen,s['uncertain_requests']),([LEGACY],1))
        self.assertEqual(s['safety_stop']['violations']['isolation'],1)

    def test_initial_damage(self):
        s = simulate(self.path,config(),lambda db: db.pop('order_lines'),at=0)
        self.assertEqual((s['requests'],s['safety_stop']['frame_index']),(0,0))
        self.assertEqual(s['safety']['unconfirmed']['cases'],0)

    def test_snapshot_read_failure(self):
        def unreadable(db):
            raise OSError()
        s = simulate(self.path,config(modes=[HTTP,LEGACY]),unreadable)
        self.assertEqual((s['requests'],s['safety_stop']['violations']),(3,{}))
        self.assertGreater(s['safety']['evidence_errors'],0)
