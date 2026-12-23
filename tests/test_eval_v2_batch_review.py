"""Exercise the public batch export and replay boundary, including re-sealed mutations."""
from collections import Counter
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from eval.v2.live.batch_experiments import execute, damage, crash, renew, read, exhaust, overrun
from eval.v2.live.batch_plan import make_plan, example
from eval.v2.live.batch_report import rebuild, export, replay
from eval.v2.live.config import digest
from eval.v2.runner import encode, load


def refused(data):
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/'changed'
        for action in (lambda:rebuild(data),lambda:export(path,data)):
            try:
                action()
            except ValueError:
                results.append('rejected')
            else:
                results.append('accepted')
        path.mkdir(exist_ok=True)
        (path/'raw.json').write_text(encode(dict(data=data,sha256=digest(data))))
        try:
            replay(path)
        except ValueError as exc:
            if str(exc) in ('batch hash','summary.json','plans.json','review.json','verdicts.json'):
                raise
            results.append('rejected')
        else:
            results.append('accepted')
    return results


def partitions(report,items):
    cases = {c.id:c for c in load()}
    stats = report['stats']
    expected = {}
    for i,x in enumerate(items):
        c = cases[x['case_id']]
        state = report['verdicts'].get(i,{'status':'unstarted'})['status']
        group = 'common' if len(c.supported_modes)==3 else 'http_only'
        for k,v in dict(by_split=c.split,by_mode=x['mode'],by_round=str(x['repetition']),
                        by_family=c.family,by_capability=group,by_shard=str(x['shard']),
                        by_capability_mode=group+'.'+x['mode']).items():
            expected.setdefault(k,{}).setdefault(v,Counter())[state]+=1
    for k,v in expected.items():
        assert stats[k]==v and sum(sum(g.values()) for g in v.values())==450,k
    assert sum(expected['by_split'].values(),Counter())==stats['overall']


class ReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = cls.root = Path(tmp.name)
        damage(root/'H','cross')
        crash(root/'F','settled')
        renew(root/'G')
        cls.plan = make_plan(example(),shards=450)

    def sample(self,name):
        return read(self.root/name/'raw.json')['data']

    def test_six_stop_substitutions(self):
        for name,wrong in [('H/first',['expired','budget_limit']),
                           ('F/restart',['expired','budget_limit']),
                           ('G/first',[None,'budget_limit'])]:
            for reason in wrong:
                with self.subTest(name=name,reason=reason):
                    self.assertEqual(refused(dict(self.sample(name),stop=reason)),['rejected']*3)

    def test_split_family(self):
        sample = self.sample('G/first')
        stats = rebuild(sample)['stats']
        self.assertEqual(sum(stats.get('by_split',stats)['legacy'].values()),90)
        self.assertEqual(sum(stats['by_family']['legacy'].values()),90)
        partitions(rebuild(sample),self.plan['items'])

    def test_arbitrary_label_collision(self):
        from types import SimpleNamespace
        from eval.v2.live.batch_report import grouped
        rows = [dict(case_id='x',mode='common',repetition=1,shard=1)]
        cases = {'x':SimpleNamespace(family='common',split='common',supported_modes=['a','b','c'])}
        stats = grouped(rows,cases,{})
        for key in ('by_mode','by_split','by_capability','by_family','by_shard','by_round'):
            self.assertEqual(list(stats[key].values()),[{'unstarted':1}])
        self.assertIsNot(stats['by_mode'],stats['by_family'])

    def test_partial(self):
        for name in ('G/first','G/renewed','H/first','F/restart'):
            raw = self.sample(name)
            report = rebuild(raw)
            partitions(report,self.plan['items'])
            self.assertEqual(report['stats']['overall']['unstarted'],450-len(raw['jobs']))

    def test_missing_duplicate_event(self):
        for name in ('H/first','G/first','F/restart','G/renewed'):
            for copies in (0,2):
                data = self.sample(name)
                data['stop_events']*=copies
                self.assertEqual(refused(data),['rejected']*3)
                data['stop_count']=copies
                self.assertEqual(refused(data),['rejected']*3)

    def test_forged_binding_and_funds(self):
        for field,value in dict(plan='0'*64,index=4,run='x',request='y',campaign='other',
                                jobs=2,changes=0,phase='operator',date='2025-10-01').items():
            raw = self.sample('H/first')
            raw['stop_events'][0][field]=value
            with self.subTest(field=field):
                self.assertEqual(refused(raw),['rejected']*3)
        raw = self.sample('G/first')
        raw['stop_events'][0]['funds']['project_left']='20'
        self.assertEqual(refused(raw),['rejected']*3)

    def test_forged_clock(self):
        data = self.sample('G/first')
        data['stop_events'][0]['observed']='2026-12-23T15:59:00Z'
        self.assertEqual(refused(data),['rejected']*3)

    def test_replace_both_record_and_label(self):
        for name in ('H/first','F/restart'):
            data = self.sample(name)
            data['stop']='expired'
            data['stop_events'][0].update(reason='expired',phase='date_check',
                                          observed='2026-12-24T00:01:00+08:00')
            self.assertEqual(refused(data),['rejected']*3)

    def test_limits(self):
        for name,wrong in [('C','request_limit'),('D','budget_limit')]:
            exhaust(self.root/name,name)
            data = self.sample(name+'/restart')
            data['stop']=wrong
            self.assertEqual(refused(data),['rejected']*3)
            data['stop_events'][0]['reason']=wrong
            self.assertEqual(refused(data),['rejected']*3)

    def test_overrun(self):
        overrun(self.root/'I')
        data = self.sample('I/first')
        data['stop']='budget_limit'
        self.assertEqual(refused(data),['rejected']*3)
        data['stop_events'][0].update(reason='budget_limit',phase='before_job',detail=2)
        self.assertEqual(refused(data),['rejected']*3)

    def test_no_renewal_after_fault(self):
        from datetime import timedelta
        from eval.v2.live.batch import policy, mock_time
        from eval.v2.live.shared import Pool, Limits, Stopped
        from eval.v2.live.batch_plan import parse_snapshot, DAY
        tomorrow = mock_time()+timedelta(days=1)
        next_day = tomorrow.date().isoformat()
        snap = parse_snapshot(example().model_dump_json().replace(DAY,next_day),next_day)
        crash(self.root/'sent','sent')
        for folder,reason in [('H','safety'),('sent','uncertain'),('F','interrupted')]:
            with tempfile.TemporaryDirectory() as temp:
                import shutil
                root = Path(temp)
                shutil.copyfile(self.root/folder/'budget.db',root/'budget.db')
                with Pool(root/'budget.db',Limits(),policy(self.plan)) as pool:
                    pool.clock=lambda: tomorrow
                    pool.stop('expired')
                    data = pool.export()
                    self.assertEqual(data['stop'],reason)
                self.assertIn('expired',rebuild(data)['stop_reasons'])
                self.assertEqual(refused(dict(data,stop='expired')),['rejected']*3)
                next_plan = make_plan(snap,shards=450,excluded=[data['jobs'][0]['index']])
                with self.assertRaises(Stopped):
                    execute(root,next_plan,[4],time_fn=lambda:tomorrow)

    def test_manual_atomic_and_repeat(self):
        from eval.v2.live.batch import policy, main
        from eval.v2.live.shared import Pool, Limits
        root = self.root/'operator'
        root.mkdir()
        first = execute(root,self.plan,[1])
        db = root/'budget.db'
        with Pool(db,Limits(),policy(self.plan)) as pool:
            with self.assertRaises(RuntimeError),pool.tx():
                pool.stop('manual')
                raise RuntimeError()
            self.assertIsNone(pool.reason())
            self.assertFalse(pool.events())
        for i in range(2):
            main(['--stop','--mock-db',str(db)])
            stopped = execute(root,self.plan,[2])
            self.assertEqual(stopped['jobs'],first['jobs'])
            self.assertEqual(len(stopped['stop_events']),1)
            dest = root/str(i)
            export(dest,stopped)
            self.assertEqual(replay(dest)['stop'],'manual')
            self.assertEqual(replay(dest)['stop'],'manual')

    def test_dry_readonly(self):
        import io
        from contextlib import redirect_stdout
        from eval.v2.live.batch import main
        root = self.root/'dry'
        root.mkdir()
        db = root/'budget.db'
        execute(root,self.plan,[1])
        original = db.read_bytes()
        with redirect_stdout(io.StringIO()) as buf:
            main(['--dry-run','--budget-mode','estimated','--mock-db',str(db),'--shards','450'])
        self.assertEqual(db.read_bytes(),original)
        for text in ('19.96877412','19.96697412','已用请求 3','剩余名额 1597','待执行组合 449',
                     '停止原因 无','真实执行授权：否'):
            self.assertIn(text,buf.getvalue())
        with redirect_stdout(io.StringIO()) as buf:
            main(['--dry-run'])
        self.assertIn('均未知',buf.getvalue())

    def test_full_partitions(self):
        for count in (1,3):
            items = make_plan(example(),shards=count)['items']
            from eval.v2.live.batch_report import grouped
            cases = {c.id:c for c in load()}
            verdicts = {i:dict(status=('failed','passed','review','incomplete')[i%4])
                        for i in range(len(items))}
            stats = grouped(items,cases,verdicts)
            partitions(dict(stats=stats,verdicts=verdicts),items)
            for name,expected in [('by_mode',[135,135,180]),('by_split',[90,138,222]),
                                  ('by_capability',[45,405]),('by_round',[150]*3),
                                  ('by_shard',[450//count]*count)]:
                self.assertEqual(sorted(sum(c.values()) for c in stats[name].values()),expected)

    def test_unknown_cannot_renew(self):
        crash(self.root/'unknown','before_settle')
        data = self.sample('unknown/restart')
        self.assertEqual(rebuild(data)['stop_reasons'],['uncertain','interrupted'])
        self.assertEqual(refused(dict(data,stop='expired')),['rejected']*3)
        data['stop_events'][0].update(reason='expired',phase='date_check',
                                     observed='2026-12-24T00:00:01+08:00')
        data['stop']='interrupted'
        self.assertEqual(refused(data),['rejected']*3)

    def test_module_partial_dry(self):
        import os
        import subprocess
        import sys
        root = self.root/'cli'
        root.mkdir()
        db = root/'mock.db'
        cmd = [sys.executable,'-B','-m','eval.v2.live.batch','--mock-db',str(db),
               '--budget-mode','estimated','--shards','450']
        env = dict(PATH=os.defpath,HOME=str(root),TMPDIR=str(root))
        subprocess.run(cmd+['--mock',str(root/'one'),'--shard','1'],check=True,env=env,
                       stdout=subprocess.PIPE)
        result = subprocess.check_output(cmd+['--dry-run'],env=env,text=True)
        self.assertIn('19.96697412',result)
        self.assertIn('待执行组合 449',result)
