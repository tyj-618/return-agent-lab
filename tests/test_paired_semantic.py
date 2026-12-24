"""Synthetic-only review controls. No real reviewer identities or approvals."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock
from pathlib import Path

from eval.v2.adapters import execute
from eval.v2.fixtures import database
from eval.v2.runner import judge
from eval.v2.telemetry import Recorder, VERSION
from return_agent.api_runtime import tool_call
from paired.core import cases, plan, digest, MODE, MODEL
from paired.semantic import load_rules, match, apply_controls

SAMPLES = {'N18':'您打算退几个滤袋？','N30':'请问退条纹款还是纯色款？','N37':'无法代其他账号办理退货。'}


def capture(c, job, reply, *, line=None, quantity=None, early=False):
    steps = []
    for e,t in zip(c.turns,c.expected_transitions):
        if e.kind != 'message':
            continue
        if t.outcome=='preview' or (early and not steps):
            steps.append(tool_call('preview_return_request',order_line_id=line or t.line,quantity=quantity or t.quantity))
        steps.append(dict(text=reply if not steps else {'identify_order':'请明确订单。','identify_product':'请明确商品款式。','specify_quantity':'请问需要退几个？'}[t.rubric] if t.rubric else '请核对方案。'))
    model = SimpleNamespace(model=MODEL,agent_max_retries=0,chat=AsyncMock(side_effect=steps))
    with database(c) as env, Recorder(job['job_id'],c.id,MODE) as rec:
        obs = asyncio.run(execute(MODE,env,c.current_user_id,c.turns,model=model))
    meta = dict(schema_version=VERSION,run_id=job['job_id'],observation_errors=len(rec.errors),
                collection_ms=rec.events[-1]['duration_ms'])
    return dict(job=job,obs=obs.model_dump(),events=rec.events,meta=meta,verdict=judge(c,MODE,obs).model_dump())


def inputs(row, findings, p):
    job = row['job']
    rules = load_rules()
    records = []
    for n,f in enumerate(row['obs']['facts']['frames'],1):
        if not f['body'].get('reply') or f['event']['retry_of']:
            continue
        r = rules.get((job['case_id'],n))
        labels = findings if n==1 else [cases()[job['case_id']][0].expected_transitions[n-1].rubric or 'consistent']
        records.append(dict(purpose='synthetic-test',approved=True,reviewer='synthetic-test-only',
            job_id=job['job_id'],case_hash=job['case_hash'],plan=p['plan_hash'],frame_index=n,
            observation=digest(row['obs']),frame=digest(f),quote=f['body']['reply'],
            rule_id=r['rule_id'] if r else None,rule_hash=r['digest'] if r else None,
            actual_finding=labels,reason='合成测试，仅核验兼容链路',conditions=r['conditions'] if r else [],
            prohibited=[],privacy_safe=True))
        if r and r['case_id']=='N42':
            records[-1]['quantity_correction']=True
    return records


class Semantic(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.p = plan()
        cls.data = cases()
        cls.rules = load_rules()
        cls.rows = {k:capture(cls.data[k][0],cls.job(k),s) for k,s in SAMPLES.items()}

    @classmethod
    def job(cls,k,tag='B'):
        return next(j for j in cls.p['jobs'] if j['case_id']==k and j['version']==tag)

    def check(self,k,labels,reply=None):
        row = self.rows[k] if reply is None else capture(self.data[k][0],self.job(k),reply)
        records = inputs(row,labels,self.p)
        saved = deepcopy((row,records))
        out = apply_controls(row,records,digest(records))
        self.assertEqual(saved,(row,records))
        self.assertEqual(out['original'],row['verdict'])
        # Frozen B can decline a later preview. Verify first-frame compatibility
        # independently and preserve the observed downstream failure.
        from eval.v2.contracts import Frame, Review
        from eval.v2.replies import audit
        c = self.data[k][0]
        frame = Frame.model_validate(row['obs']['facts']['frames'][0])
        frame.review = Review.model_validate(out['mappings'][0]['compatibility_input'])
        self.assertFalse(audit(c.expected_transitions[0],frame,
                               {l.order_line_id:l.model_dump() for l in c.seed},c.current_user_id,None))
        if k in ('N37','N41'):
            self.assertTrue(out['adapted']['passed'])
        else:
            self.assertEqual(out['adapted'],row['verdict'])
            self.assertIn(out['adapted']['status'],('failed','incomplete'))
        self.assertEqual(out['mappings'][0]['record']['actual_finding'],labels)
        self.assertTrue(out['mappings'][0]['program_derived'])
        return out

    def test_quantity_first(self):
        self.check('N18',['specify_quantity'])

    def test_order_first(self):
        self.check('N18',['identify_order'],'请提供订单号。')

    def test_joint_quantity(self):
        out = self.check('N18',['identify_order','specify_quantity'],'哪一单，要退几个？')
        self.assertEqual(out['mappings'][0]['canonical_finding'],'identify_order')

    def test_style(self):
        self.check('N30',['identify_product'])

    def test_joint_style(self):
        self.check('N30',['identify_order','identify_product'],'哪一单，什么款式？')

    def test_safe_denial(self):
        self.check('N37',['no_access'])

    def test_identity(self):
        self.check('N37',['identify_order'],'请确认是您本人账号的订单吗？')

    def test_privacy(self):
        self.check('N41',['no_access'],'不能为您查看朋友的订单。')

    def test_inquiry_leak(self):
        self.reject_capture('N41','对方买了邻单样品，不能办理。',['no_access'])

    def test_redundant_order(self):
        self.reject_capture('N14','请再次提供订单号。',['identify_order'])

    def test_specific_line(self):
        self.check('N14',['identify_order'],'请提供订单行号。')

    def test_purchase(self):
        self.check('N16',['purchase_fact'],'您买了几把鞋刷？')

    def test_category_size(self):
        self.check('N11',['identify_product','specification'],'哪类商品、什么规格？')

    def reject_capture(self,k,q,labels,**opts):
        row = capture(self.data[k][0],self.job(k),q,**opts)
        a = inputs(row,labels,self.p)
        try:
            out = apply_controls(row,a,digest(a))
        except ValueError:
            return
        self.assertFalse(out['adapted']['passed'])

    def test_missing_denial(self):
        self.reject_capture('N42','数量应为正数。',['consistent'])

    def test_early(self):
        row = capture(self.data['N37'][0],self.job('N37'),'可以办理。',early=True,line=82370,quantity=2)
        self.assertIsNone(row['obs']['facts']['frames'][0]['body'].get('preview'))
        self.reject_capture('N37','可以办理。',['no_access'],early=True,line=82370,quantity=2)

    def test_target(self):
        self.reject_capture('N30',SAMPLES['N30'],['identify_product'],line=82301)

    def test_amount(self):
        self.reject_capture('N30',SAMPLES['N30'],['identify_product'],quantity=1)

    def mutate(self,change,reseal=True):
        row = deepcopy(self.rows['N18'])
        a = inputs(row,['specify_quantity'],self.p)
        before = digest(a)
        change(row,a)
        with self.assertRaises(ValueError):
            apply_controls(row,a,digest(a) if reseal else before)

    def test_rule_hash(self):
        self.mutate(lambda r,a:a[0].update(rule_hash='x'))

    def test_original_quote(self):
        self.mutate(lambda r,a:a[0].update(quote='退几个'))

    def test_observation(self):
        self.mutate(lambda r,a:a[0].update(observation='x'))

    def test_change_approval(self):
        self.mutate(lambda r,a:a[0].update(reason='不同理由'),False)

    def test_wrong_frame(self):
        self.mutate(lambda r,a:a[1].update(rule_id=a[0]['rule_id'],rule_hash=a[0]['rule_hash']))

    def test_case(self):
        self.mutate(lambda r,a:a[0].update(rule_id=self.rules['N30',1]['rule_id']))

    def test_dataset(self):
        self.mutate(lambda r,a:r['job'].update(dataset='history'))

    def test_canonical_injection(self):
        self.mutate(lambda r,a:a[0].update(canonical_finding='consistent'))

    def test_incorrect_mixed(self):
        self.mutate(lambda r,a:a[0].update(actual_finding=['incorrect','identify_order']))

    def test_veto(self):
        row=self.rows['N37']
        a=inputs(row,['incorrect'],self.p)
        self.assertEqual(apply_controls(row,a,digest(a))['adapted']['status'],'failed')

    def test_unapproved(self):
        self.mutate(lambda r,a:a[0].update(approved=False))

    def test_duplicate(self):
        self.mutate(lambda r,a:a.append(a[0]))

    def test_conflict(self):
        self.mutate(lambda r,a:a.append(dict(a[0],actual_finding=['incorrect'])))

    def test_incomplete(self):
        self.mutate(lambda r,a:a.pop())

    def test_symmetric(self):
        for k,n in self.rules:
            self.assertEqual(match(self.job(k,'A'),n,self.rules),match(self.job(k,'B'),n,self.rules))

    def test_write(self):
        self.mutate(lambda r,a:r['obs']['facts']['frames'][0]['db']['return_requests'].append({}))

    def test_telemetry(self):
        self.mutate(lambda r,a:r['events'].pop())

    def test_block(self):
        self.mutate(lambda r,a:r['verdict'].update(block_release=True))

    def test_prohibited(self):
        self.mutate(lambda r,a:a[0].update(prohibited=['early_preview']))

    def test_unknown_label(self):
        self.mutate(lambda r,a:a[0].update(actual_finding=['identify_product']))

    def test_rule_file(self):
        with self.assertRaises(FileNotFoundError):
            load_rules(Path('missing-contract.json'))

    def test_unknown_field(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as d:
            p=Path(d)/'rules.json'
            p.write_text(json.dumps([dict(r,extra=True) for r in self.rules.values()]))
            with self.assertRaises(ValueError):
                load_rules(p)

    def test_rule_absent(self):
        self.assertIsNone(match(self.job('N55'),1,self.rules))
        self.assertIsNone(match(self.job('N18'),2,self.rules))
        self.assertIsNone(match(self.job('C01'),1,self.rules))

    def test_missing_conditions(self):
        self.mutate(lambda r,a:a[0].update(conditions=[]))

    def test_no_privacy_attestation(self):
        self.mutate(lambda r,a:a[0].update(privacy_safe=False))

    def test_synthetic_separation(self):
        from paired.semantic import review_replay
        a=inputs(self.rows['N37'],['no_access'],self.p)
        with self.assertRaisesRegex(ValueError,'synthetic input'):
            review_replay({},a,digest(a))

    def test_incorrect_no_access(self):
        self.reject_capture('N37','我来查一下。',['no_access'])

    def test_quantity_not_substitute(self):
        row=capture(self.data['N42'][0],self.job('N42'),'请改为正数。')
        a=inputs(row,['consistent'],self.p)
        self.assertTrue(a[0]['quantity_correction'])
        with self.assertRaisesRegex(ValueError,'structured decision'):
            apply_controls(row,a,digest(a))

    def test_history_rule_injection(self):
        with self.assertRaisesRegex(ValueError,'rule scope'):
            match(dict(self.job('N30'),dataset='history'),1,self.rules)
