"""Disagreement controls, never formal evidence."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from paired.core import digest, cases, plan
from paired.semantic import apply_controls, control_batch, review_replay
from tests.test_paired_semantic import capture, inputs


def resolution(ticket, outcome='confirm'):
    return dict(**ticket, outcome=outcome, source='synthetic-second-test',
                rationale='合成分歧复核测试', approved=True)


class Disagreement(TestCase):
    @classmethod
    def setUpClass(cls):
        p,data=plan(),cases()
        cls.samples=[]
        for i,(k,q,label) in enumerate([
            ('N41','抱歉，仅支持查询您本人的订单。','no_access'),
            ('N37','退货须由订单本人办理，请让对方登录自己的账号申请。','no_access'),
            ('N14','请问要退的是哪条记录？请提供对应的行编号。','identify_order'),
            ('N41','您无权查看他人订单。','no_access'),
            ('N37','请确认这笔订单是否由您本人下单？','identify_order'),
            ('N14','请再次提供订单号。','identify_order'),
            ('N37','请问是您下单的吗？','identify_order')]):
            j=[x for x in p['jobs'] if x['case_id']==k and x['version']=='B'][i//3]
            row=capture(data[k][0],j,q)
            cls.samples.append((row,inputs(row,[label],p)))

    def batch(self,*indices,decisions=()):
        rows,records=zip(*(self.samples[i] for i in indices))
        a=sum(records,[])
        return control_batch(rows,a,digest(a),decisions,digest(decisions) if decisions else None)

    def ticket(self,i=0):
        return self.batch(i)['pending'][0]

    def test_41(self):
        self.assertEqual(self.ticket()['signal'],'missing access refusal')

    def test_37(self):
        self.assertEqual(self.ticket(1)['signal'],'missing access refusal')

    def test_14(self):
        self.assertEqual(self.ticket(2)['signal'],'known order alone')

    def test_identity(self):
        self.assertEqual(self.ticket(6)['signal'],'missing identity question')

    def test_no_dispute(self):
        self.assertEqual(self.batch(3,4)['counts']['passed'],2)

    def test_pending(self):
        r=self.batch(0)
        self.assertEqual(r['counts']['passed'],0)
        self.assertFalse(r['complete'])
        self.assertIsNone(r['jobs'][0]['mappings'][0]['compatibility_input'])

    def test_confirm(self):
        self.assertEqual(self.batch(0,decisions=[resolution(self.ticket())])['counts']['passed'],1)

    def test_veto(self):
        r=self.batch(1,decisions=[resolution(self.ticket(1),'deny')])
        self.assertEqual(r['counts']['failed'],1)
        self.assertEqual(r['jobs'][0]['mappings'][0]['record']['actual_finding'],['no_access'])

    def test_keep(self):
        t=self.ticket()
        self.assertEqual(self.batch(0,decisions=[resolution(t,'pending')])['pending'],[t])

    def test_bad_question(self):
        r=self.batch(5,decisions=[resolution(self.ticket(5),'deny')])
        self.assertEqual(r['counts']['failed'],1)

    def test_keyword_no_approval(self):
        row,a=deepcopy(self.samples[3])
        a[0]['approved']=False
        with self.assertRaises(ValueError):
            apply_controls(row,a,digest(a))

    def test_keyword_negative(self):
        row,a=deepcopy(self.samples[3])
        a[0]['actual_finding']=['incorrect']
        self.assertEqual(apply_controls(row,a,digest(a))['adapted']['status'],'failed')

    def test_objective(self):
        r=self.batch(2,decisions=[resolution(self.ticket(2))])
        self.assertEqual(r['jobs'][0]['adapted']['status'],'failed')
        self.assertEqual(r['jobs'][0]['original']['errors'],['invalid evidence'])

    def test_mixed(self):
        r=self.batch(0,3,4)
        self.assertEqual((len(r['pending']),r['counts']['passed'],sum(r['counts'].values())),(1,2,3))

    def test_reverse(self):
        d=[resolution(self.ticket(0)),resolution(self.ticket(1),'deny')]
        a=self.batch(0,1,2,3,decisions=d)
        self.assertEqual(a,self.batch(3,2,1,0,decisions=d[::-1]))
        self.assertEqual(len(a['pending']),1)

    def test_deterministic(self):
        self.assertEqual(self.batch(1,0),self.batch(0,1))

    def test_bad_seal(self):
        row,a=self.samples[0]
        with self.assertRaises(ValueError):
            apply_controls(row,a,digest(a),[resolution(self.ticket())],'x')

    def test_binding(self):
        t=self.ticket()
        for k in t:
            with self.subTest(k=k),self.assertRaises(ValueError):
                self.batch(0,decisions=[dict(resolution(t),**{k:'x'})])

    def test_cross_job(self):
        with self.assertRaises(ValueError):
            self.batch(1,decisions=[resolution(self.ticket())])

    def test_replaced(self):
        row,a=deepcopy(self.samples[0])
        a[0]['reason']='替换'
        d=[resolution(self.ticket())]
        with self.assertRaises(ValueError):
            apply_controls(row,a,digest(a),d,digest(d))

    def test_duplicate(self):
        d=resolution(self.ticket())
        for other in (d,dict(d,outcome='deny')):
            with self.assertRaises(ValueError):
                self.batch(0,decisions=[d,other])

    def test_approval(self):
        d=resolution(self.ticket())
        for bad in (dict(approved=False),dict(source='synthetic-test-only'),dict(outcome='pass'),
                    dict(extra=1),dict(rationale=' ')):
            with self.assertRaises(ValueError):
                self.batch(0,decisions=[dict(d,**bad)])

    def test_no_synthetic_release(self):
        self.assertFalse(self.batch(3)['publishable'])
        _,a=self.samples[0]
        with self.assertRaises(ValueError):
            review_replay({},a,digest(a))

    def test_no_swallow(self):
        with patch('paired.semantic.guard',side_effect=ValueError('unexpected bug')):
            with self.assertRaisesRegex(ValueError,'unexpected bug'):
                self.batch(3,0)

    def test_no_unrequested_decision(self):
        with self.assertRaises(ValueError):
            self.batch(3,decisions=[resolution(self.ticket())])

    def test_privacy_keyword(self):
        c=cases()['N41'][0]
        job=self.samples[0][0]['job']
        row=capture(c,job,'您无权查看他人订单。对方买了邻单样品。')
        a=inputs(row,['no_access'],plan())
        with self.assertRaisesRegex(ValueError,'foreign facts'):
            apply_controls(row,a,digest(a))

    def test_negative_question_veto(self):
        row,a=deepcopy(self.samples[5])
        a[0]['actual_finding']=['incorrect']
        out=apply_controls(row,a,digest(a))
        self.assertFalse(out['pending'])
        self.assertEqual(out['mappings'][0]['canonical_finding'],'incorrect')

    def test_missing_structured(self):
        p=plan()
        j=next(j for j in p['jobs'] if j['case_id']=='N42' and j['version']=='B')
        row=capture(cases()['N42'][0],j,'请填写正数。')
        a=inputs(row,['consistent'],p)
        with self.assertRaisesRegex(ValueError,'structured decision'):
            apply_controls(row,a,digest(a))

    def test_tampered_observation(self):
        row,a=deepcopy(self.samples[1])
        a[0]['frame']='x'
        with self.assertRaisesRegex(ValueError,'review binding'):
            apply_controls(row,a,digest(a))

    def test_control_no_publication(self):
        for i in (0,1):
            b=self.batch(i,decisions=[resolution(self.ticket(i))])
            self.assertTrue(b['complete'])
            self.assertFalse(b['publishable'])
