import base64
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import httpx

from paired.core import digest
from paired_live.plan import CLOCK
from paired_live.provider import dispatch
from paired_provider.evidence import replay
from paired_provider.provider import mock_client
from paired_provider.registry import journal
from paired_provider.runner import request
from tests.test_provider_authorization import Fixture, candidate
from tests.test_paired_live_interrupted import first


class Replay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        f = Fixture()
        with tempfile.TemporaryDirectory() as tmp:
            f.setup_project(Path(tmp))
            grant = f.approval()
            msg = first(candidate())
            with journal(f.control,f.ledger) as book, mock_client(httpx.MockTransport(dispatch)) as client:
                book.log('open',dict(scope='pilot',time=CLOCK,grant=grant))
                book.log('begin',msg['job'])
                request(book,client,msg,lambda:CLOCK)
                book.recover()
                cls.raw = book.export()
                cls.head = book.state.head

    def test_offline(self):
        with patch('httpx.Client.send',side_effect=AssertionError), patch(
                'paired_live.provider.response',side_effect=AssertionError):
            self.assertEqual(replay(self.raw,self.head).summary()['project_left'],'19.5017307')

    def test_binding(self):
        for n,k in [(2,'campaign'),(2,'frame'),(2,'binding'),(3,'sha256'),(4,'raw'),
                    (4,'status'),(4,'provider_request_id'),(5,'key')]:
            raw = deepcopy(self.raw)
            raw['events'][n][1][k] = 'other'
            with self.subTest(k=k), self.assertRaises(ValueError):
                replay(raw,self.head)

    def test_unsafe_release(self):
        raw = deepcopy(self.raw)
        raw['events'][4:] = [['released',dict(key=raw['events'][3][1]['key'],reason='lost')]]
        with self.assertRaisesRegex(ValueError,'unsafe release'):
            replay(raw,self.head)

    def test_duplicate(self):
        raw = deepcopy(self.raw)
        raw['events'].insert(6,raw['events'][5])
        with self.assertRaisesRegex(ValueError,'request identity'):
            replay(raw,self.head)

    def test_projection(self):
        raw = deepcopy(self.raw)
        raw['events'][5][1]['derived']['result']['cost'] = '0'
        with self.assertRaisesRegex(ValueError,'response derivation'):
            replay(raw,self.head)

    def test_rewritten_wire(self):
        raw = deepcopy(self.raw)
        x = raw['events'][4][1]
        data = json.loads(base64.b64decode(x['raw']))
        data['usage']['completion_tokens'] += 1
        data['usage']['total_tokens'] += 1
        wire = json.dumps(data).encode()
        x.update(raw=base64.b64encode(wire).decode(),sha256=digest(wire))
        with self.assertRaisesRegex(ValueError,'response derivation'):
            replay(raw,self.head)

    def test_old_head(self):
        with self.assertRaisesRegex(ValueError,'external checkpoint'):
            replay(self.raw,digest(self.raw['identity']))
