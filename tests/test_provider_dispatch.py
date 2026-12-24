"""Real SQLite lock contention and independent controller writes, no network."""
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpx

from paired_live.provider import dispatch
from paired_provider.runner import request
from paired_provider.registry import journal
from paired_provider.provider import mock_client
from paired_provider.evidence import replay
from tests.test_provider_authorization import Fixture, CLOCK, candidate
from tests.test_paired_live_interrupted import first

EXPIRED = '2026-12-24T15:00:00+08:00'


def exercise(case):
    fixture = Fixture()
    sent = []
    marks = []
    stamp = CLOCK
    with tempfile.TemporaryDirectory() as tmp:
        fixture.setup_project(Path(tmp))
        grant = fixture.approval(end=EXPIRED if case in 'BCH' else '2026-12-26T00:00:00+08:00')
        msg = first(candidate())

        def controller(sql):
            with closing(sqlite3.connect(fixture.control,timeout=.5)) as db, db:
                db.execute(sql)
            marks.append(sql)

        def transport(req):
            nonlocal stamp
            sent.append(stamp)
            if case=='H':
                stamp = EXPIRED
                controller('update pin set revoked=1')
            if case=='I':
                raise httpx.ReadTimeout('after entry')
            return dispatch(req)

        def clock():
            marks.append(stamp)
            return stamp

        with journal(fixture.control,fixture.ledger) as b, mock_client(httpx.MockTransport(transport)) as client:
            b.log('open',dict(scope='pilot',grant=grant,time=CLOCK))
            b.log('begin',msg['job'])
            log = b.log

            def intercept(kind,x):
                nonlocal stamp
                if kind=='sent' and case=='B':
                    stamp = EXPIRED
                if kind=='sent' and case=='C':
                    with closing(sqlite3.connect(fixture.control,check_same_thread=False)) as other:
                        other.execute('begin immediate')
                        waiting = threading.Event()
                        def unlock():
                            nonlocal stamp
                            waiting.wait(1)
                            time.sleep(.07)
                            stamp = EXPIRED
                            marks.append('unlock')
                            other.commit()
                        b.db.set_trace_callback(lambda sql: waiting.set() if sql.lower()=='begin immediate' else None)
                        thread = threading.Thread(target=unlock)
                        thread.start()
                        try:
                            return log(kind,x)
                        finally:
                            thread.join()
                            b.db.set_trace_callback(None)
                result = log(kind,x)
                if kind=='sent':
                    if case=='D':
                        controller('update pin set revoked=1')
                    elif case=='E':
                        stamp = '2026-12-25T00:00:00+08:00'
                    elif case=='F':
                        stamp = '2026-12-24T13:59:59+08:00'
                    elif case=='J':
                        controller("update pin set path='different-ledger'")
                    elif case=='G':
                        controller("update pin set head='conflict'")
                return result

            failure = None
            with patch.object(b,'log',intercept):
                try:
                    request(b,client,msg,clock)
                except ValueError as exc:
                    if case not in 'GJ':
                        raise
                    failure = str(exc)
            if case not in 'GJ':
                b.recover()
            raw = b.export()
            out = dict(sent=sent,marks=marks,raw=raw,failure=failure)
            if case in 'GJ':
                return out
            summary = b.state.summary()
            out['summary'] = summary
        with journal(fixture.control,fixture.ledger) as b:
            b.recover()
            assert b.export()==raw and b.state.summary()==summary
        assert replay(raw,summary['head']).summary()==summary
        return out


class BoundaryTests(unittest.TestCase):
    def check(self,case):
        result = exercise(case)
        self.assertEqual(len(result['sent']),int(case in 'AHI'),case)
        if case in 'GJ':
            self.assertTrue(result['failure'])
            return
        a = result['summary']['campaigns']['B1-pilot']
        self.assertEqual(a['sent'],len(result['sent']))
        self.assertEqual(a['known'],'0.00051712' if case in 'AH' else '0')
        self.assertEqual(a['held']!='0',case=='I')
        if case in 'BCDEF':
            self.assertEqual(result['summary']['project_left'],'19.50224782')
        if case in 'DEF':
            self.assertEqual(result['raw']['events'][-1][0],'dispatch_cancelled')
        if case=='C':
            self.assertIn('unlock',result['marks'])
            self.assertNotIn('sent',[k for k,x in result['raw']['events']])


for letter in 'ABCDEFGHIJ':
    setattr(BoundaryTests,'test_window_'+letter,lambda self,k=letter:self.check(k))


class Cancellation(unittest.TestCase):
    def test_changed_attribution(self):
        result = exercise('D')
        raw = result['raw']
        x = raw['events'][-1][1]
        for field in ('campaign','job','key','intent','release','reason','revoked'):
            original = x[field]
            x[field] = 'other'
            with self.subTest(field=field), self.assertRaises(ValueError):
                replay(raw,result['summary']['head'])
            x[field] = original

    def test_uncertain_not_releasable(self):
        result = exercise('I')
        raw = result['raw']
        raw['events'][-1][0] = 'released'
        with self.assertRaisesRegex(ValueError,'unsafe release'):
            replay(raw,result['summary']['head'])

    def test_no_dispatch_after_reopen(self):
        f = Fixture()
        with tempfile.TemporaryDirectory() as tmp:
            f.setup_project(Path(tmp))
            grant = f.approval()
            msg = first(candidate())
            with journal(f.control,f.ledger) as b, mock_client(httpx.MockTransport(dispatch)) as client:
                b.log('open',dict(scope='pilot',grant=grant,time=CLOCK))
                b.log('begin',msg['job'])
                with patch.object(b,'dispatch',side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                    request(b,client,msg,lambda:CLOCK)
            with journal(f.control,f.ledger) as b:
                with self.assertRaisesRegex(ValueError,'no fresh intent'):
                    b.dispatch(b.state.pending['key'],lambda:CLOCK)
                with self.assertRaisesRegex(ValueError,'protected journal'):
                    b.log('dispatch_cancelled',{})
                b.recover()
                self.assertEqual(b.state.block,'uncertain')
                self.assertNotEqual(b.state.summary()['campaigns']['B1-pilot']['held'],'0')
