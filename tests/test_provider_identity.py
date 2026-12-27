"""P1-17. Only model, usage, HTTP status and receive time are observed fields."""
import base64
import json
import unittest
from decimal import Decimal
from unittest.mock import patch

from paired.core import digest
from paired_deployment import pilot
from paired_live.plan import PRICE, body
from paired_live.provider import parse
from paired_provider.provider import derive

ALIAS = 'deepseek-flash'
VERSION = 'DeepSeek-V4.1-Flash-1214'
RECEIVED = '2026-12-27T06:47:02.403063+00:00'


def synthetic(model=ALIAS):
    return dict(id='synthetic-only', object='chat.completion', created=0, model=model,
                choices=[dict(index=0, finish_reason='stop',
                              message=dict(role='assistant', content='合成回复'))],
                usage=dict(prompt_tokens=588, completion_tokens=58, total_tokens=646,
                           prompt_tokens_details=dict(cached_tokens=384),
                           completion_tokens_details=dict(reasoning_tokens=0, safety_tokens=0),
                           prompt_cache_hit_tokens=384, prompt_cache_miss_tokens=204))


def decode(data, stamp=RECEIVED, request=None):
    raw = json.dumps(data).encode()
    return derive(dict(body=request or body([], []), sent_at=stamp,
                       response=dict(status=200, received=stamp, sha256=digest(raw),
                                     raw=base64.b64encode(raw).decode())))


class Identity(unittest.TestCase):
    def test_alias(self):
        x = decode(synthetic())
        r = x['result']
        self.assertIsNone(r['error'])
        self.assertEqual(r['cost'], '0.00044368')
        self.assertEqual(r['result']['text'], '合成回复')
        self.assertEqual(r['usage']['total_tokens'], 646)
        self.assertEqual(x['wire']['data']['model'], ALIAS)
        self.assertEqual(r['identity'], dict(requested=ALIAS, returned=ALIAS,
                         kind='alias', expected_version=VERSION, version_reported=False,
                         source=pilot.DOCS[0], policy='flash-response.1'))

    def test_exact(self):
        r = decode(synthetic(VERSION))['result']
        self.assertIsNone(r['error'])
        self.assertEqual(r['identity']['kind'], 'exact_version')
        self.assertTrue(r['identity']['version_reported'])
        self.assertEqual(r['cost'], '0.00044368')

    def test_peak(self):
        x = decode(synthetic(), '2026-12-25T10:00:00+08:00')
        self.assertEqual((x['band'], x['result']['cost']), ('peak', '0.00088736'))

    def test_tool(self):
        d = synthetic()
        fn = dict(name='synthetic', arguments='{}')
        call = dict(id='call_1', type='function', function=fn)
        d['choices'][0].update(finish_reason='tool_calls',
                               message=dict(role='assistant', content=None, tool_calls=[call]))
        r = decode(d, request=body([], [call]))['result']
        self.assertEqual(r['result']['tool_calls'][0]['arguments'], {})
        self.assertEqual(r['cost'], '0.00044368')
        bad = decode(d)['result']
        self.assertEqual((bad['error'], bad['cost'], bad['result']),
                         ('protocol_error', '0.00044368', None))

    def test_unusable(self):
        for finish, error in [('length', 'truncated'), ('stop', 'protocol_error')]:
            d = synthetic()
            d['choices'][0]['finish_reason'] = finish
            d['choices'][0]['message']['content'] = ''
            r = decode(d)['result']
            self.assertEqual((r['error'], r['cost'], r['result']), (error, '0.00044368', None))

    def test_drift(self):
        for m in (None, '', [], {}, False, 42, ALIAS.upper(), ALIAS+' ', VERSION+'0',
                  VERSION.lower(), 'deepseek-chat', 'deepseek-pro', 'deepseek-v4-flash'):
            with self.subTest(model=m):
                r = decode(synthetic(m))['result']
                self.assertEqual((r['error'], r['cost'], r['result']), ('model_drift', None, None))

    def test_request(self):
        for model in (VERSION, None, 'deepseek-pro'):
            r = decode(synthetic(VERSION), request=dict(body([], []), model=model))['result']
            self.assertEqual((r['error'], r['cost']), ('model_drift', None))

    def test_snapshot(self):
        stamp = '2026-12-27T10:00:00+08:00'
        p = pilot.snapshot(stamp, stamp, dict.fromkeys(pilot.DOCS, 'a'*64))
        plan = pilot.plan(p)
        self.assertFalse(plan['authorization'])
        self.assertEqual(plan['model']['response_policy']['version'], VERSION)
        for change in [dict(model=VERSION), dict(expected_version=ALIAS), dict(idle=p['peak'])]:
            with self.assertRaises(ValueError):
                pilot.plan(dict(p, **change))
        with patch.dict(PRICE, expected_version='unapproved'):
            self.assertEqual(decode(synthetic())['result']['error'], 'model_drift')

    def test_invalid_counts(self):
        for key in ('prompt_tokens', 'completion_tokens', 'total_tokens',
                    'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens'):
            for v in (None, -1, False, 1.5, '0', 11, 'absent'):
                d = synthetic()
                if v == 'absent':
                    del d['usage'][key]
                else:
                    d['usage'][key] = v
                r = decode(d)['result']
                self.assertEqual((r['error'], r['cost']), ('unknown_usage', None))

    def test_details(self):
        for group, field in [('prompt', 'cached_tokens'), ('completion', 'reasoning_tokens'),
                             ('completion', 'safety_tokens')]:
            for v in (None, True, -1, 999, '1', 0.5):
                d = synthetic()
                d['usage'][group+'_tokens_details'][field] = v
                r = decode(d)['result']
                self.assertEqual((r['error'], r['cost']), ('unknown_usage', None), (field, v))
        d = synthetic()
        d['usage']['completion_tokens_details'].update(reasoning_tokens=11, safety_tokens=2)
        self.assertEqual(decode(d)['result']['cost'], '0.00044368')

    def test_transport(self):
        r = parse(dict(status=None, error='ReadTimeout', data=None), body([], []))
        self.assertEqual((r['error'], r['cost']), ('ReadTimeout', None))

    def test_retained(self):
        baseline = Decimal('20') - Decimal('.48875418') - Decimal('.008998')
        self.assertEqual(baseline - Decimal('.007154'), Decimal('19.49509382'))
        self.assertEqual(baseline - Decimal(decode(synthetic())['result']['cost']),
                         Decimal('19.50180414'))
