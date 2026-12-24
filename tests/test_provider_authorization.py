import json
import sqlite3
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path

from paired.core import digest
from paired_live.plan import CLOCK
from paired_provider.authorization import claims, payload, candidate, verify
from paired_provider.registry import enroll_mock, journal


class Fixture:
    def setup_project(self, root):
        self.control = root/'control'
        (root/'data').mkdir()
        self.ledger = root/'data'/'ledger'
        self.key = root/'ephemeral'
        subprocess.run(['/usr/bin/ssh-keygen','-q','-t','ed25519','-N','','-C','synthetic',
                        '-f',str(self.key)],check=True,env={})
        self.public = ' '.join(self.key.with_suffix('.pub').read_text().split()[:2])
        self.identity = enroll_mock(self.control,self.ledger,self.public)

    def approval(self,scope='pilot',**changes):
        with journal(self.control,self.ledger) as book:
            start = book.state.head
        c = claims(candidate(scope),self.identity['ledger'],start,uuid.uuid4().hex,
                   '2026-12-24T00:00:00+08:00','2026-12-26T00:00:00+08:00')
        c.update(changes)
        sig = subprocess.run(['/usr/bin/ssh-keygen','-Y','sign','-n','paired-provider-v1',
                              '-f',str(self.key)],input=payload(c),capture_output=True,check=True,env={})
        return dict(claims=c,signature=sig.stdout.decode())


class Authorization(Fixture,unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.setup_project(Path(tmp.name))
        self.grant = self.approval()

    def start(self,scope='pilot',time=CLOCK):
        with journal(self.control,self.ledger) as book:
            book.log('open',dict(scope=scope,grant=self.grant,time=time))

    def test_legal(self):
        self.start()
        with self.assertRaises(ValueError):
            self.start()

    def test_forgery(self):
        self.grant['claims']['nonce'] = uuid.uuid4().hex
        with self.assertRaisesRegex(ValueError,'signature'):
            self.start()

    def test_wrong_scope(self):
        with self.assertRaises(ValueError):
            self.start('formal')

    def test_expired(self):
        with self.assertRaises(ValueError):
            self.start(time='2026-12-26T00:00:00+08:00')

    def test_wrong_binding(self):
        for k in ('budget','jobs','cases','source','model','project','ledger','start','price','plan','tree','mode'):
            old = self.grant['claims'][k]
            self.grant['claims'][k] = digest([k,old])
            with self.subTest(field=k), self.assertRaisesRegex(ValueError,'binding'):
                self.start()
            self.grant['claims'][k] = old

    def test_revoked(self):
        with sqlite3.connect(self.control) as db:
            db.execute('update pin set revoked=1')
        db.close()
        with self.assertRaisesRegex(ValueError,'revoked'):
            self.start()

    def test_lock(self):
        with journal(self.control,self.ledger), self.assertRaises(BlockingIOError):
            self.start()

    def test_missing(self):
        self.ledger.unlink()
        with self.assertRaises(ValueError):
            self.start()
        with self.assertRaises(FileExistsError):
            enroll_mock(self.control,self.ledger,self.public)

    def test_relocation(self):
        p = self.ledger.with_name('other')
        p.write_bytes(self.ledger.read_bytes())
        with self.assertRaisesRegex(ValueError,'ledger path'), journal(self.control,p):
            self.fail()

    def test_rollback(self):
        old = self.ledger.read_bytes()
        self.start()
        self.ledger.write_bytes(old)
        with self.assertRaisesRegex(ValueError,'checkpoint'):
            self.start()
