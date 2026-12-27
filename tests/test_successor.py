"""Small contract tests. Full two-process old-build replay runs outside Git."""
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from eval.v2.live.shared import units
from paired.core import digest
from paired_deployment import pilot
from paired_provider.authorization import claims
from paired_successor import contract
from tests.test_pilot_admission import Lab, NOW


class Contract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lab = Lab(Path(tmp.name))
        self.info = dict(sent=1, held='0.00715400', known='0', left='19.49509382',
                         pin=self.lab.pin, prior_nonce=digest('b'*32), last=NOW)
        self.p = contract.plan(self.info, self.lab.price, digest('test kit'))
        self.pin = contract.binding(self.p, ('1'*40, '2'*40))
        self.grant = self.sign()
        self.state = contract.Successor(self.p, self.pin, self.grant, True)

    def sign(self, nonce='a'*32, end='2026-12-25T10:30:00+08:00'):
        i = self.pin['identity']
        fields = claims(self.p, i['ledger'], self.pin['start'], nonce, NOW, end,
                        mode='production', deployment=i['execution'])
        return self.lab.sign(**fields)

    def validate(self, grant):
        return contract.validate(self.p, self.pin, grant, True, NOW)

    def test_scope(self):
        self.assertEqual([j['case_id']+j['version'] for j in self.p['jobs']],
                         'H12A H12B C10B C10A H07B H07A C08A C08B C02A C02B H20B H20A'.split())
        self.assertFalse(self.p['authorization'])
        b = self.p['budget']
        self.assertEqual((b['requests'], b['target'], b['threshold']), (59,'0.192846','0.142846'))
        self.assertEqual(self.validate(self.grant)['campaign'], 'B2-pilot-02')

    def test_project_opening(self):
        out = self.state.summary()
        self.assertEqual((out['project_left'],out['project_requests'],out['pilot_requests']),
                         ('19.49509382',1172,1))
        self.assertEqual(out['project_held'],'0.016152')

    def test_conservation(self):
        for mutation in [dict(sent=0), dict(held='0'), dict(held='0.001'), dict(left='20')]:
            with self.assertRaises(ValueError):
                contract.budget(dict(self.info, **mutation), self.lab.plan['budget'])

    def test_59th_and_60th(self):
        s = self.state
        s.current = dict(calls=[None]*58,spent=0)
        r = units('.007154')
        self.assertIsNone(s.denial(r))
        s.current['calls'].append(None)
        s.current['spent'] = r
        s.spent += r
        self.assertIsNone(s.denial(r,held=True))
        self.assertEqual(s.denial(r),'request_limit')
        s.current['calls'].append(None)
        self.assertEqual(s.denial(r,held=True),'request_limit')

    def test_one_unit_over(self):
        s = self.state
        s.current = dict(calls=[],spent=0)
        self.assertIsNone(s.denial(units('0.142846')))
        self.assertEqual(s.denial(units('0.14284601')),'budget_limit')
        s.spent = units('19.99')
        self.assertEqual(s.denial(units('0.003')),'project_limit')

    def test_parent_nonce(self):
        with self.assertRaisesRegex(ValueError,'nonce reuse'):
            self.validate(self.sign('b'*32))

    def test_interval(self):
        with self.assertRaisesRegex(ValueError,'interval'):
            self.validate(self.sign(end='2026-12-25T10:30:01+08:00'))

    def test_other_ledger(self):
        bad = deepcopy(self.pin)
        bad['identity']['ledger'] = 'f'*32
        with self.assertRaises(ValueError):
            contract.validate(self.p,bad,self.grant,True,NOW)

    def test_test_domain(self):
        with self.assertRaises(ValueError):
            contract.validate(self.p,self.pin,self.grant,False,NOW)

    def test_kit_binding(self):
        other = contract.plan(self.info,self.lab.price,digest('other kit'))
        with self.assertRaises(ValueError):
            contract.validate(other,self.pin,self.grant,True,NOW)

    def test_wrong_deployment(self):
        pin = contract.binding(self.p, ('3'*40,'4'*40))
        with self.assertRaises(ValueError):
            contract.validate(self.p,pin,self.grant,True,NOW)

    def test_no_recovery_without_sent(self):
        with self.assertRaises(ValueError):
            self.state.advance(['lost_dispatch',dict(key='fake')])
