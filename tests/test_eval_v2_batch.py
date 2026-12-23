import asyncio
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from eval.v2.live import batch as b
from eval.v2.live.batch_plan import make_plan, parse_snapshot, example, DAY
from eval.v2.live.shared import Pool, Limits, Stopped


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root/'test.db'

    def test_matrix(self):
        plan = make_plan(example(), shards=7)
        items = plan['items']
        self.assertEqual(len({(x['case_id'], x['mode'], x['repetition']) for x in items}),450)
        self.assertEqual([sum(x['mode']==m for x in items) for m in
                          ('fixed_flow','legacy_agent','http_agent')], [135,135,180])
        self.assertEqual(set(x['shard'] for x in items),set(range(7)))

    def test_snapshot(self):
        raw = example().model_dump_json()
        for bad in [raw.replace('CNY','USD'),raw.replace('Asia/Shanghai','UTC'),
                    raw.replace('2026-12-23','2026-12-24'),raw[:-1]+',"provider":"deepseek"}',
                    raw[:-1]+',"url":"https://example.org"}']:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_snapshot(bad,DAY)

    def test_competition(self):
        from eval.v2.live.batch_experiments import race
        for kind in ('budget','request','identity'):
            self.assertEqual(race(self.root/kind,kind)['winners'],1)

    def test_recovery(self):
        from eval.v2.live.batch_experiments import crash
        for phase in ('reserved','sent','before_settle','settled','completed'):
            self.assertTrue(crash(self.root/phase,phase)['verified'])

    def test_global_stop(self):
        from eval.v2.live.batch_experiments import damage
        self.assertTrue(damage(self.root,'combined')['blocked'])

    def test_bad_snapshots(self):
        valid = example().model_dump(mode='json')
        for k,v in dict(peak=[True,'2','8'],idle=['-1','2','3'],timezone='UTC',
                        verified_at='2026-02-30',unit_tokens=1e6,model='other',
                        contract='other',provider='custom',schedule='*',source='local').items():
            with self.subTest(k=k), self.assertRaises(ValueError):
                parse_snapshot(json.dumps(dict(valid,**{k:v})),DAY)
        for v in ('Infinity','NaN',None,False,3.5,'0','0.0000001','10'):
            with self.subTest(v=v), self.assertRaises(ValueError):
                parse_snapshot(json.dumps(dict(valid,peak=[v,'2','8'])),DAY)
        for raw in ('[]','{}','{"rate":Infinity}', '{"rate":NaN}'):
            with self.assertRaises(ValueError):
                parse_snapshot(raw,DAY)
        with self.assertRaises(ValueError):
            parse_snapshot(json.dumps(valid),'2026-12-24')

    def test_scope(self):
        from copy import deepcopy
        from eval.v2.live.batch_plan import authorize, shard_hash
        p = make_plan(example(),source='deepseek')
        for opts in (dict(output=400),dict(inputs=7000),dict(shards=2),dict(factor=2.0),
                     dict(limits=Limits(requests=2)),dict(excluded=[2])):
            self.assertNotEqual(make_plan(example(),source='deepseek',**opts)['plan_hash'],p['plan_hash'])
        for key in ('config','provenance','limits','history','items'):
            changed = deepcopy(p)
            if key=='items':
                changed[key].pop()
            else:
                changed[key]['extra']=1
            with self.assertRaises(ValueError):
                b.validate(changed)
        for approval in (None,('old',None,None,'deepseek',True),
                         (p['plan_hash'],shard_hash(p,0),p['price_hash'],'deepseek',False)):
            with self.assertRaises(ValueError):
                authorize(p,0,approval,DAY)
        with self.assertRaises(ValueError):
            authorize(make_plan(example(),budget_mode='strict'),0,None,DAY)
        with self.assertRaises(ValueError):
            authorize(make_plan(example()),0,('mock',),DAY)

    def test_funds(self):
        for name,values in [('B1',('0.2','0.3','0.4')),('shards',('0.4','0.3','0.2'))]:
            with Pool(self.root/(name+'.db'),Limits(target='1',threshold='1')) as pool:
                for i,value in enumerate(values):
                    def move(state,cost=None):
                        return pool.move(str(i),i,i,state,value,cost)
                    self.assertTrue(move('reserved'))
                    self.assertFalse(move('reserved'))
                    self.assertTrue(move('sent'))
                    if i<2:
                        self.assertTrue(move('settled',value))
                        self.assertFalse(move('settled',value))
                    else:
                        self.assertTrue(move('uncertain'))
                        with self.assertRaises(ValueError):
                            move('settled',value)
                self.assertEqual(pool.funds()['available'],'0.1')
                self.assertEqual(pool.funds()['held'],values[2])
                with self.assertRaises(Stopped):
                    pool.move('D',3,3,'reserved','0.2')

    def test_import_release(self):
        for _ in range(3):
            with Pool(self.db,Limits()) as pool:
                self.assertEqual(pool.funds()['project_left'],'19.96877412')
                self.assertEqual(pool.funds()['project_requests'],48)
                if not pool.export()['changes']:
                    pool.move('k',1,1,'reserved','1')
                    pool.move('k',1,1,'released','1')
                self.assertFalse(pool.move('k',1,1,'released','1'))
                with self.assertRaises(ValueError):
                    pool.move('k',1,1,'sent','1')
        with self.assertRaises(ValueError):
            Pool(self.db,Limits(requests=2))

    def test_locked(self):
        with Pool(self.db,Limits()) as pool, pool.exclusive():
            with Pool(self.db,Limits()) as other, self.assertRaises(BlockingIOError):
                with other.exclusive():
                    self.fail()
            with pool.tx(), self.assertRaises(sqlite3.OperationalError):
                Pool(self.db,Limits(),timeout=0.01)

    def test_two_sdk_paths_and_service_turn(self):
        from eval.v2.live.batch_report import rebuild
        p = make_plan(example(),shards=450)
        raw = asyncio.run(b.run(self.db,p,[1,2,98]))
        self.assertIsNone(raw['stop'])
        self.assertEqual([len(j['data']['calls']) for j in raw['jobs']],[3,3,3])
        self.assertEqual(rebuild(raw)['usage']['known_total_tokens'],1350)
        frames = raw['jobs'][2]['data']['rows'][0]['observation']['facts']['frames']
        self.assertEqual([f['event']['kind'] for f in frames],['message','message','cancel'])
        self.assertEqual(frames[1]['event']['text'],'确认提交')
        self.assertEqual(frames[1]['body']['reply'],'请使用独立的确认操作。本条消息未提交申请。')
        raw['attempts'][0][4]='1'
        with self.assertRaises(ValueError):
            rebuild(raw)

    def test_manual_stop(self):
        p = make_plan(example(),shards=450)
        raw = asyncio.run(b.run(self.db,p,[1]))
        with Pool(self.db,Limits(),b.policy(p)) as pool:
            pool.stop('manual')
        again = asyncio.run(b.run(self.db,p,[1,2]))
        self.assertEqual(again['stop'],'manual')
        self.assertEqual(raw['jobs'],again['jobs'])

    def test_exhaustion_and_renewal(self):
        from eval.v2.live.batch_experiments import exhaust, renew, overrun
        for k in ('C','D'):
            exhaust(self.root/k,k)
        renew(self.root/'renew')
        overrun(self.root/'overrun')

    def test_timeout_and_unknown_charge(self):
        import httpx
        from eval.v2.live.batch_report import rebuild

        def timeout(req):
            raise httpx.ReadTimeout('mock')

        def unknown(req):
            data = b.mock_response(req).json()
            data['usage']['extra_tokens']=3
            return httpx.Response(200,json=data)

        for handler in (timeout,unknown):
            p = make_plan(example(),shards=450)
            raw = asyncio.run(b.run(self.root/(handler.__name__+'.db'),p,[1,2],handler=handler))
            self.assertEqual(raw['stop'],'uncertain')
            self.assertEqual(rebuild(raw)['budget']['held'],'0.008998')
            self.assertEqual(raw['funds']['requests'],1)

    def test_mid_job_request_limit(self):
        from eval.v2.live.batch_report import rebuild
        for i,limits in enumerate([Limits(requests=1),Limits(shard_requests=1)]):
            p = make_plan(example(),shards=450,limits=limits)
            raw = asyncio.run(b.run(self.root/f'{i}.db',p,[1,2]))
            self.assertEqual(rebuild(raw)['stop'],'request_limit')
            self.assertEqual(raw['funds']['requests'],1)

    def test_cross_shard_late_writer(self):
        from eval.v2.live.batch_experiments import launch, wait
        limits = Limits(target='1',threshold='1')
        with Pool(self.db,limits) as pool:
            with pool.tx():
                wait(launch(locked_writer,self.db,limits))
            for status in ('reserved','sent','uncertain'):
                pool.move('old',1,1,status,'0.4')
            wait(launch(stale_writer,self.db,limits))
            self.assertEqual(pool.funds()['held'],'0.4')
            self.assertEqual(pool.funds()['known'],'0')

    def test_safety_matrix(self):
        from eval.v2.live.batch_experiments import damage
        for kind in ('missing','cross','frame'):
            self.assertTrue(damage(self.root/kind,kind)['blocked'])

    def test_crash_remaining_windows(self):
        from eval.v2.live.batch_experiments import crash
        for phase in ('claimed','before_business'):
            self.assertTrue(crash(self.root/phase,phase)['verified'])

    def test_project_budget(self):
        with Pool(self.db,Limits(project='1',target='1',threshold='1')) as pool:
            with self.assertRaises(Stopped):
                pool.move('x',0,0,'reserved','0.97')
            self.assertEqual(pool.funds()['slots'],0)

    def test_changed_binding_before_restart(self):
        p = make_plan(example(),shards=450)
        asyncio.run(b.run(self.db,p,[1]))
        with Pool(self.db,Limits(),b.policy(p)) as pool:
            pool.db.execute("UPDATE attempts SET cost='0'")
        with self.assertRaises(ValueError):
            asyncio.run(b.run(self.db,p,[2]))
        with Pool(self.db,Limits(),b.policy(p)) as pool:
            self.assertEqual(pool.reason(),'integrity')
            self.assertEqual(pool.funds()['requests'],3)


def locked_writer(db,limits):
    try:
        with Pool(db,limits,timeout=0.02):
            raise AssertionError('lock bypass')
    except sqlite3.OperationalError as exc:
        if 'locked' not in str(exc):
            raise


def stale_writer(db,limits):
    with Pool(db,limits) as pool:
        try:
            pool.move('old',1,1,'settled','0.4','0.3')
        except ValueError:
            return
        raise AssertionError('late settlement')
