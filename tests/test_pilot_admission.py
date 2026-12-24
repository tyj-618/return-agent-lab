"""Temporary signing domain only. No provider credentials or installed controller."""
import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from paired.core import digest
from paired_live.budget import admit
from paired_live.provider import dispatch
from paired_provider.authorization import claims, payload
from paired_deployment.pilot import BASE, TREE, DOCS, plan, snapshot, binding, replay
from paired_deployment import runtime
from tests.test_provider_authorization import Fixture

NOW = '2026-12-25T10:00:00+08:00'
END = '2026-12-25T12:00:00+08:00'


class Lab(Fixture):
    def __init__(self, root, price=None):
        self.setup_project(root)
        self.price = price or snapshot(NOW, NOW, dict.fromkeys(DOCS, 'a'*64))
        self.plan = plan(self.price)
        self.pin = binding(self.plan, BASE, TREE, self.identity['ledger'], self.public,
                           digest('synthetic registration'), True)
        self.update('update pin set identity=?, head=?',
                    (json.dumps(self.pin['identity']), self.pin['start']))
        self.grant = self.sign()
        self.sent = 0

    def sign(self, **changes):
        c = claims(self.plan, self.identity['ledger'], self.pin['start'], 'b'*32,
                   self.price['chat_fetched'], END, mode='production',
                   deployment=self.pin['identity']['execution'])
        c.update(changes)
        sig = subprocess.run(['/usr/bin/ssh-keygen','-Y','sign','-n','paired-provider-v1',
                              '-f',str(self.key)],input=payload(c),capture_output=True,check=True,env={})
        return dict(claims=c,signature=sig.stdout.decode())

    def update(self, sql, args=()):
        with closing(sqlite3.connect(self.control)) as db, db:
            db.execute(sql,args)

    def events(self):
        with closing(sqlite3.connect(self.ledger)) as db:
            return [json.loads(x) for x, in db.execute('select event from events order by id')]

    def run(self, roots, clock=lambda: NOW, handler=dispatch, cap=None):
        def transport(req):
            self.sent += 1
            return handler(req)
        return runtime.rehearse(self.pin,self.price,self.grant,roots,self.control,self.ledger,
                                 clock,httpx.MockTransport(transport),cap=cap)


def corrupt(lab, name):
    if name == 'no_grant':
        lab.grant = {}
    elif name == 'boolean':
        lab.grant = {'authorization':True}
    elif name == 'wrong_key':
        lab.pin['identity']['public'] = 'ssh-ed25519 AAAA'
    elif name == 'source':
        lab.pin['identity']['execution']['source'] = 'c'*64
    elif name == 'campaign':
        lab.grant = lab.sign(campaign='B2-other')
    elif name == 'missing_registry':
        lab.control = lab.control.parent/'missing'
    elif name == 'history':
        lab.pin['identity']['history']['held'] = '0'
    elif name == 'price':
        lab.pin['price'] = 'c'*64
    elif name == 'rates':
        lab.price['peak'] = ['0','0','0']
    elif name == 'formal':
        lab.grant = lab.sign(scope='formal')
    elif name in ('requests','threshold'):
        lab.grant = lab.sign(budget=dict(lab.plan['budget'], **{name:61 if name=='requests' else '0.16'}))
    elif name == 'checkpoint':
        lab.update('update pin set head=?', ('d'*64,))
    elif name == 'missing_start':
        lab.pin['start'] = ''
    elif name == 'revoked':
        lab.update('update pin set revoked=1')
    elif name == 'signature':
        lab.grant['signature'] = 'invalid'
    elif name == 'domain':
        lab.pin['identity']['test_only'] = False
    elif name == 'expired':
        lab.grant = lab.sign(end='2026-12-25T09:59:59+08:00')
    elif name != 'midnight':
        raise AssertionError(name)


CASES = ('no_grant boolean wrong_key source campaign missing_registry history price rates formal '
         'requests threshold checkpoint missing_start revoked signature domain expired midnight').split()


class Admission(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.lab = Lab(self.root)

    def reject(self, name):
        lab = self.lab
        corrupt(lab,name)
        now = '2026-12-26T00:00:00+08:00' if name=='midnight' else NOW
        with patch.object(runtime,'verify_root'), patch.object(runtime,'mock_client') as connect:
            with self.assertRaises(ValueError):
                lab.run(self.root,lambda: now)
            connect.assert_not_called()
        self.assertEqual((lab.sent,lab.events()),(0,[]))

    def test_missing_installation(self):
        credential = Mock()
        with patch.object(runtime,'SYSTEM',self.root/'absent'), patch.object(runtime,'_https_transport') as net:
            with self.assertRaisesRegex(ValueError,'no deployment'):
                runtime.execute({}, {}, self.root, credential)
            net.assert_not_called()
        credential.assert_not_called()

    def test_drill_cannot_pay(self):
        credential = Mock()
        with patch.object(runtime,'installed',return_value=self.lab.pin):
            with self.assertRaisesRegex(ValueError,'controller binding'):
                runtime.execute(self.lab.price,self.lab.grant,self.root,credential)
        credential.assert_not_called()

    def test_no_trusted_key(self):
        with patch.object(runtime,'installed',return_value={}):
            credential = Mock()
            with self.assertRaisesRegex(ValueError, 'missing independent pin'):
                runtime.execute(self.lab.price, self.lab.grant, self.root, credential)
            credential.assert_not_called()

    def test_dirty(self):
        with patch.object(subprocess,'check_output',return_value=b'M paired/core.py'):
            with self.assertRaisesRegex(ValueError,'deployment drift'):
                runtime.git_identity()

    def test_budget(self):
        p = self.lab.plan
        self.assertEqual(admit(p,'0.50','0.14',60,'0.001'),'request_limit')
        self.assertEqual(admit(p,'0.50','0.14',59,'0.01000001'),'budget_limit')
        self.assertIsNone(admit(p,'0.50','0.14',59,'0.01'))

    def test_tariff_boundary(self):
        with self.assertRaises(ValueError):
            snapshot(NOW,'2026-12-26T00:00:00+08:00',self.lab.price['sources'])

    def test_no_expanded_scope(self):
        p = self.lab.plan
        self.assertFalse(p['authorization'])
        self.assertEqual(len(p['jobs']),12)
        self.assertEqual({j['case_id'] for j in p['jobs']},set('H07 C10 C02 C08 H12 H20'.split()))
        self.assertEqual([j['order'] for j in p['jobs'][::2]].count('AB'),3)

    def test_no_network_transport(self):
        with self.assertRaisesRegex(ValueError,'mock only'):
            runtime.rehearse({}, {}, {}, None,None,None,None,object())

    def test_replay_requires_external_pin(self):
        with self.assertRaisesRegex(ValueError,'untrusted export'):
            replay({}, {}, 'untrusted')


for name in CASES:
    setattr(Admission,'test_'+name,lambda self,n=name:self.reject(n))
