"""Synthetic, unpublishable production-format evidence. No installed trust root."""
import subprocess
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from paired.core import digest
from paired_provider.authorization import payload, candidate
from paired_provider.offline_verify import verify_archive
from paired_provider.evidence import replay
from paired_provider.provider import production
from tests.test_provider_dispatch import exercise


def drill_material():
    raw = exercise('H')['raw']
    identity = raw['identity']
    execution = dict(commit='a'*40,tree='b'*40)
    p = candidate()
    grant = raw['events'][0][1]['grant']
    with tempfile.TemporaryDirectory() as tmp:
        key = Path(tmp)/'ephemeral'
        subprocess.run(['/usr/bin/ssh-keygen','-q','-t','ed25519','-N','','-C','drill',
                        '-f',str(key)],check=True,env={})
        public = ' '.join(key.with_suffix('.pub').read_text().split()[:2])
        identity.update(public=public,mode='production',test_only=True)
        start = digest(identity)
        grant['claims'].update(mode='production',execution=execution,start=start)
        sig = subprocess.run(['/usr/bin/ssh-keygen','-Y','sign','-n','paired-provider-v1',
                              '-f',str(key)],input=payload(grant['claims']),capture_output=True,
                             check=True,env={})
        grant['signature'] = sig.stdout.decode()
    head = start
    for i,event in enumerate(raw['events'],1):
        head = digest([head,i,event])
    trust = dict(public=public,execution=execution,ledger=identity['ledger'],start=start,
                 checkpoint=head,price=p['price'],test_only=True,
                 plans={'pilot':{k:p[k] for k in ('provider_source','plan_hash')}})
    return raw,trust


class ReadOnly(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source,cls.controller = drill_material()

    def setUp(self):
        self.raw = deepcopy(self.source)
        self.trust = deepcopy(self.controller)

    def verify(self):
        return verify_archive(self.raw,self.trust,digest(self.trust),drill=True)

    def test_historical(self):
        with patch('socket.socket.connect',side_effect=AssertionError), \
             patch('httpx.Client',side_effect=AssertionError), \
             patch('openai.OpenAI',side_effect=AssertionError), \
             patch('sqlite3.connect',side_effect=AssertionError), \
             patch('paired_provider.provider._DEPLOYMENTS',None), \
             patch('os.getenv',side_effect=AssertionError):
            result = self.verify()
        self.assertEqual(result['campaigns']['B1-pilot']['known'],'0.00051712')
        self.assertTrue(result['test_only'] and result['read_only'])
        self.assertFalse(result['publishable'])
        self.assertEqual(self.raw,self.source)
        with self.assertRaises(ValueError):
            production(self.raw['events'][0][1]['grant'])

    def test_drill_not_production(self):
        with self.assertRaisesRegex(ValueError,'trust domain'):
            verify_archive(self.raw,self.trust,digest(self.trust))

    def test_replaced_public(self):
        self.raw['identity']['public'] = 'ssh-ed25519 AAAA'
        with self.assertRaisesRegex(ValueError,'ledger identity'):
            self.verify()

    def test_unpinned(self):
        self.trust['public'] = 'ssh-ed25519 AAAA'
        with self.assertRaisesRegex(ValueError,'untrusted'):
            verify_archive(self.raw,self.trust,digest(self.controller),drill=True)

    def test_deployment(self):
        self.trust['execution']['tree'] = 'c'*40
        with self.assertRaisesRegex(ValueError,'approval binding'):
            self.verify()

    def test_scope(self):
        self.raw['events'][0][1]['scope'] = 'formal'
        with self.assertRaisesRegex(ValueError,'unapproved scope'):
            self.verify()

    def test_price(self):
        self.trust['price']['peak'][0] = '0'
        with self.assertRaisesRegex(ValueError,'tariff'):
            self.verify()

    def test_plan(self):
        self.trust['plans']['pilot']['plan_hash'] = '0'*64
        with self.assertRaisesRegex(ValueError,'historical plan'):
            self.verify()

    def test_checkpoint(self):
        self.trust['checkpoint'] = self.trust['start']
        with self.assertRaisesRegex(ValueError,'checkpoint'):
            self.verify()

    def test_execution_after_expiry(self):
        self.raw['events'][3][1]['time'] = self.raw['events'][0][1]['grant']['claims']['end']
        with self.assertRaisesRegex(ValueError,'send boundary'):
            self.verify()

    def test_domains(self):
        with self.assertRaisesRegex(ValueError,'simulation evidence'):
            replay(self.raw,self.trust['checkpoint'])
        self.raw = exercise('A')['raw']
        with self.assertRaisesRegex(ValueError,'ledger identity'):
            self.verify()

    def test_signature(self):
        self.raw['events'][0][1]['grant']['signature'] = 'invalid'
        with self.assertRaisesRegex(ValueError,'signature'):
            self.verify()
