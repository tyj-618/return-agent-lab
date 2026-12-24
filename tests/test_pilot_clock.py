"""Synthetic signatures, actual SQLite and SDK. Frozen workers run in the archive suite."""
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx

from paired.core import digest
from paired_deployment import runtime
from paired_deployment.pilot import DOCS, replay, snapshot
from paired_live.provider import dispatch
from paired_provider.runner import request
from tests.test_paired_live_interrupted import first
from tests.test_pilot_admission import Lab, NOW, END


READY = '2026-12-24T17:26:48Z'
EARLY = '2026-12-24T17:26:47Z'
BACK = '2026-12-25T09:59:59.999999+08:00'
STEPS = ('admission registry before_marker after_marker open credential after_connect '
         'workers job request reserve intent dispatch response settled next').split()


class Clock(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lab = Lab(self.root, snapshot(EARLY, READY, dict.fromkeys(DOCS, 'a'*64)))
        self.connect = Mock(wraps=runtime.mock_client)

    def exercise(self, *, timeout=False, default=NOW, **times):
        lab = self.lab
        stamps = iter(times.get(k, default) for k in STEPS)

        def handler(req):
            if timeout:
                raise httpx.ReadTimeout('test only')
            return dispatch(req)

        def one(book, proc, client, job, clock):
            book.log('begin', job['job_id'])
            request(book, client, first(lab.plan), clock, started=clock())
            if not book.state.block and 'next' in times:
                clock()

        with patch.object(runtime, 'verify_root'), patch.object(runtime, 'drive', one), \
                patch.object(runtime, 'worker', return_value=nullcontext(Mock())), \
                patch.object(runtime, 'mock_client', self.connect):
            out, self.raw = lab.run(self.root, lambda: next(stamps), handler, 1)
        self.assertEqual(self.raw['events'], lab.events())
        self.trust = dict(pin=lab.pin, price=lab.price, checkpoint=out['head'])
        self.assertEqual(self.read(), dict(out, read_only=True))
        self.assertFalse(out['publishable'])
        self.assertTrue(out['test_only'])
        return out

    def read(self):
        return replay(self.raw, self.trust, digest(self.trust), drill=True)

    def verify(self, sent=0, reason='clock_rollback', connected=1, **kw):
        out = self.exercise(**kw)
        c = out['campaigns']['B2-pilot']
        self.assertEqual((self.connect.call_count, self.lab.sent, c['sent'], out['block']),
                         (connected, sent, sent, reason))
        known, held = map(Decimal, (c['known'], c['held']))
        rate = '0.00025856' if kw.get('default') == READY else '0.00051712'
        self.assertEqual(known, Decimal(rate) if sent and reason != 'uncertain' else 0)
        self.assertEqual(held > 0, reason == 'uncertain')
        self.assertEqual(Decimal(out['project_left'])+known+held, Decimal('19.50224782'))
        events = [k for k, _ in self.lab.events()]
        self.assertEqual(events.count('settlement'), int(bool(known)))
        self.assertEqual(events.count('response_recorded'), int(bool(known)))
        self.assertEqual(events[-1], {None:'gate','uncertain':'uncertain','released':'released',
                                     'dispatch_cancelled':'dispatch_cancelled'}.get(
                                         reason, 'settlement' if 'response' in kw else 'gate'))
        return events

    def reject(self, **kw):
        with self.assertRaises(ValueError):
            self.exercise(**kw)
        self.assertEqual((self.lab.sent, self.lab.events(), self.connect.call_count), (0, [], 0))

    def test_second(self):
        self.reject(registry='2026-12-25T09:59:59+08:00')

    def test_microsecond(self):
        self.reject(open=BACK)

    def test_pre_snapshot(self):
        self.reject(open='2026-12-25T01:00:00+08:00')

    def test_before_marker(self):
        self.reject(before_marker=BACK)
        self.assertFalse((self.lab.control.parent/'B2-pilot.consumed').exists())

    def test_after_marker(self):
        self.reject(after_marker=BACK)
        self.assertTrue((self.lab.control.parent/'B2-pilot.consumed').exists())

    def test_before_secret(self):
        self.verify(connected=0, credential=BACK)

    def test_high_credential(self):
        self.verify(credential='2026-12-25T11:00:00+08:00')

    def test_during_connect(self):
        self.verify(after_connect=BACK)

    def test_worker(self):
        self.verify(workers=BACK)

    def test_job(self):
        self.assertNotIn('begin', self.verify(job=BACK))

    def test_between_requests(self):
        self.assertEqual(self.verify(1, next=BACK).count('reserved'), 1)

    def test_protocol_later(self):
        self.lab.grant = self.lab.sign(begin=EARLY)
        self.reject()

    def test_price_later(self):
        self.lab.price = snapshot(READY, EARLY, self.lab.price['sources'])
        from paired_deployment.timing import window
        with self.assertRaisesRegex(ValueError, 'grant outside snapshot'):
            window(self.lab.price, dict(begin=EARLY, end=END), NOW)

    def test_after_midnight(self):
        self.lab.grant = self.lab.sign(end='2026-12-26T00:00:00.000001+08:00')
        self.reject()

    def test_equal_bounds(self):
        self.lab.grant = self.lab.sign(begin=END)
        self.reject()

    def test_start_at_ready(self):
        self.verify(1, None, default=READY)

    def test_end_at_midnight(self):
        self.lab.grant = self.lab.sign(end='2026-12-25T16:00:00Z')
        self.verify(1, None)

    def test_identical(self):
        self.verify(1, None)

    def test_increasing(self):
        self.verify(1, None, **{k:f'2026-12-25T10:00:{i:02}+08:00' for i,k in enumerate(STEPS[:-1])})

    def test_zone(self):
        self.verify(1, None, credential='2026-12-25T02:00:00Z')

    def test_no_zone(self):
        self.reject(admission='2026-12-25T10:00:00')

    def test_future(self):
        self.reject(default=EARLY)

    def test_at_end(self):
        self.reject(default=END)

    def test_reservation_lock(self):
        self.assertNotIn('reserved', self.verify(reserve=BACK))

    def test_reserved(self):
        self.assertNotIn('sent', self.verify(reason='released', intent=BACK))

    def test_cancel(self):
        self.assertIn('sent', self.verify(reason='dispatch_cancelled', dispatch=BACK))

    def test_unknown(self):
        self.verify(1, 'uncertain', timeout=True, response=BACK)
        self.assertEqual(self.lab.events()[-1][1]['observed'], BACK)

    def test_response(self):
        self.verify(1, response=BACK)

    def test_post_settlement(self):
        self.verify(1, settled=BACK)

    def test_repeat_read_and_block_retry(self):
        self.verify(1, response=BACK)
        prior = self.lab.events()
        self.assertEqual(self.read(), self.read())
        with self.assertRaisesRegex(ValueError, 'consumed'):
            self.exercise()
        self.assertEqual(prior, self.lab.events())
        self.assertEqual((self.lab.sent, self.connect.call_count), (1, 1))

    def tamper(self, kind, key):
        self.verify(1, None)
        head = self.lab.pin['start']
        for i,event in enumerate(self.raw['events'], 1):
            if event[0] == kind:
                event[1][key] = BACK
            head = digest([head,i,event])
        self.trust['checkpoint'] = head
        with self.assertRaises(ValueError):
            self.read()

    def test_forged_open(self):
        self.tamper('open','time')

    def test_forged_dispatch(self):
        self.tamper('response_recorded','dispatch_at')

    def test_forged_sent(self):
        self.tamper('sent','time')
