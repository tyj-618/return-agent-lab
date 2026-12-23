"""Serial matrix executor. Only SQLite is authoritative, directories are projections."""
import argparse
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import json
from pathlib import Path
from uuid import uuid4

import httpx

from ..adapters import execute
from ..fixtures import database
from ..runner import encode, git_state, load
from .batch_plan import (DAY, ZONE, Limits, authorize, dry, example, make_plan,
                         parse_snapshot, shard_hash, strict_json, validate)
from .budget import balance, BudgetStop
from .config import digest
from .deepseek_sdk import provider
from .ledger import Ledger, now
from .models import Meter, respond
from .review import _derive_verified, outcome
from .safety_gate import Gate, checkpoint_hash
from .shared import Pool, Stopped

# All paid shards use the same project authority, never the run/output directory.
REAL_DB = Path.home()/'.return-agent-lab'/'r09-b3.db'


def mock_time():
    return datetime.fromisoformat(DAY+'T10:00:00+08:00')


def clock():
    return datetime.now(ZONE)


def mock_response(req):
    response = respond(req,json.loads(req.content),'normal',1)
    body = response.json()
    body['usage'] = dict(prompt_tokens=100,completion_tokens=50,total_tokens=150,
                         prompt_cache_hit_tokens=0,prompt_cache_miss_tokens=100,
                         completion_tokens_details=dict(reasoning_tokens=0,safety_tokens=0))
    return httpx.Response(200,json=body)


def policy(p):
    return [p[k] for k in ('project','campaign','budget_id','source','shards')]+[digest(p['items'])]


def slice_plan(p, i):
    return dict(plan_hash=p['plan_hash'],source=p['source'],config=p['config'],script='batch',
                items=[p['items'][i]],shard_hash=shard_hash(p,p['items'][i]['shard']),reasons=[])


def binding(data):
    p = data['plan']
    return digest([p['plan_hash'],p['shard_hash'],data['run_id'],p['items'][0],p['config']['pricing_version']])


def checkpoint(data):
    data['dispatches'] = [dict(id=x['id'],row=x['row'],sent=x['sent_at'],
                               params=digest(x['params'])) for x in data['calls']]
    data['checkpoint_hash'] = checkpoint_hash(data)


class BatchGate(Gate):
    def begin(self,facts,frame):
        self.book.boundary()
        super().begin(facts,frame)

    def before_tool(self):
        self.book.boundary()
        super().before_tool()


class BatchLedger(Ledger):
    """Reuse Ledger transitions; save the checkpoint and accounting in one transaction."""
    def __init__(self,pool,p,c,i,approval,time_fn,crash,git):
        self.pool,self.parent,self.c,self.index = pool,p,c,i
        self.plan = slice_plan(p,i)
        self.shard = p['items'][i]['shard']
        self.mock = p['source']=='mock'
        self.approval,self.time_fn,self.crash = approval,time_fn,crash
        self.locked = self.broken = False
        self.row = dict(p['items'][i],status='running',started_at=now(),finished_at=None,
                        events=[],observation=None,failure=None)
        self.data = dict(plan=self.plan,run_id=uuid4().hex,created_at=now(),commit=git[0],dirty=git[1],
                         rows=[self.row],calls=[],pending=None,safety_stop=None,safety_version=2)
        self.previous = None
        self.saved = {}

    def stamp(self):
        return self.time_fn().isoformat()

    def boundary(self):
        if self.broken:
            raise Stopped('broken checkpoint')
        self.pool.guard()
        if self.time_fn().astimezone(ZONE).date().isoformat()!=self.c.pricing_verified_at:
            self.pool.stop('expired')
            raise Stopped('expired')

    def authorized(self):
        self.boundary()
        if not self.mock:
            if (self.pool.path!=REAL_DB or self.time_fn is not clock or self.crash
                    or self.pool.identity!=policy(self.parent)
                    or self.pool.limits.model_dump()!=self.parent['limits']):
                raise ValueError('invalid live authority')
            expected = authorize(self.parent,self.shard,self.approval,clock().date().isoformat())
            if self.c!=expected or self.plan!=slice_plan(self.parent,self.index):
                raise ValueError('changed batch identity')

    def guard(self):
        super().guard()
        self.boundary()

    def send(self,x):
        self.authorized()
        super().send(x)

    def settle(self,key,result):
        super().settle(key,result)
        self.checkpoint('settled')

    def save(self):
        if self.broken:
            raise Stopped('checkpoint failure')
        self.broken = True
        pool = self.pool
        try:
            self._commit(pool)
        except Stopped as exc:
            if not pool.reason():
                if str(exc) in ('budget_limit','request_limit'):
                    pool.stop(str(exc),phase='reserve',detail=self.calls[-1]['params'])
                else:
                    pool.stop(str(exc))
            raise
        self.broken = False

    def _commit(self,pool):
        with pool.tx():
            prior = pool.db.execute('SELECT hash,body FROM jobs WHERE idx=?',(self.index,)).fetchone()
            if prior and (prior[0]!=self.previous or digest(json.loads(prior[1]))!=self.previous):
                raise ValueError('stale worker')
            if not prior and self.previous:
                raise ValueError('lost checkpoint')
            if not prior:
                pool.guard()
            for x in self.calls:
                if self.saved.get(x['id'])==x['status']:
                    continue
                if x['status'] in ('reserved','sent'):
                    stamp = self.time_fn().astimezone(ZONE)
                    if stamp.date().isoformat()!=self.c.pricing_verified_at:
                        raise Stopped('expired')
                    if x['status']=='sent':
                        x['sent_at']=stamp.isoformat()
                if not pool.transition(x['id'],self.index,self.shard,x['status'],x['reserved_cost'],
                                       x['known_cost'],binding(self.data)):
                    raise ValueError('reused request')
                self.saved[x['id']]=x['status']
                if x.get('result') and self.time_fn().astimezone(ZONE).date().isoformat()!=self.c.pricing_verified_at:
                    pool.stop('expired')
                if x.get('estimate_overruns'):
                    pool.stop('overrun')
            checkpoint(self.data)
            if self.data['safety_stop']:
                pool.stop('safety')
            if self.row['status']=='budget_exhausted':
                pool.stop('request_limit' if pool.funds()['slots']>=pool.limits.requests else 'budget_limit',
                          phase='denied')
            h = digest(self.data)
            values = (encode(self.data),h,int(self.row['status']!='running'))
            if prior:
                pool.db.execute('UPDATE jobs SET body=?,hash=?,finished=? WHERE idx=?',(*values,self.index))
            else:
                pool.db.execute('INSERT INTO jobs(idx,plan,run,shard,body,hash,finished) VALUES(?,?,?,?,?,?,?)',
                                (self.index,self.plan['plan_hash'],self.data['run_id'],self.shard,*values))
            self.previous=h


@asynccontextmanager
async def connect(meter,mode,handler):
    if mode=='fixed_flow':
        yield None
    else:
        async with provider(handler=handler)(meter,mode) as adapter:
            yield adapter


async def collect_one(book,case,handler):
    book.boundary()
    book.save()
    book.checkpoint('claimed')
    row = book.row
    meter = Meter(book)
    with database(case) as env, meter:
        book.gate = BatchGate(book,case,env.path)
        async with connect(meter,row['mode'],handler) as model:
            obs = await execute(row['mode'],env,case.current_user_id,case.turns,model=model,gate=book.gate)
    if book.broken:
        raise Stopped('unfinished')
    status,failure = outcome(obs,meter.denied,balance(book.c,book.calls))
    if book.data['safety_stop']:
        status,failure = 'safety_blocked','safety_stop'
    book.checkpoint('before_business')
    book.data['pending']=None
    row.update(status=status,failure=failure,finished_at=now(),events=meter.events,
               observation=obs.model_dump(mode='json'))
    book.save()
    book.checkpoint('completed')
    summary,_ = _derive_verified(book.data,book.c,{case.id:case})
    if summary['safety']['block_release']:
        book.pool.stop('safety')


def recover(pool):
    """Only under exclusive worker lock. Never re-execute a claimed combination."""
    with pool.tx():
        for idx,shard,body,h in pool.db.execute('SELECT idx,shard,body,hash FROM jobs WHERE finished=0'):
            d = json.loads(body)
            if digest(d)!=h:
                raise ValueError('damaged checkpoint')
            for x in d['calls']:
                if x['status'] in ('reserved','sent'):
                    state = 'released' if x['status']=='reserved' else 'uncertain'
                    pool.transition(x['id'],idx,shard,state,x['reserved_cost'],None,binding(d))
                    x.update(status=state,finished_at=now())
            if d.get('pending') and d['pending']['phase']=='captured':
                from .safety_gate import verify_safety
                checkpoint(d)
                finding,_ = verify_safety(d,{case.id:case for case in load()})
                if finding:
                    pool.stop('safety')
            checkpoint(d)
            pool.db.execute('UPDATE jobs SET body=?,hash=?,finished=-1 WHERE idx=?',(encode(d),digest(d),idx))
            pool.stop('interrupted')


def register(pool,p):
    with pool.tx():
        if pool.db.execute('SELECT 1 FROM plans WHERE hash=?',(p['plan_hash'],)).fetchone():
            return
        done = sorted(i for i, in pool.db.execute('SELECT idx FROM jobs'))
        if p['excluded']!=done:
            raise ValueError('renewal must bind exact remaining scope')
        for body, in pool.db.execute('SELECT body FROM plans'):
            old = json.loads(body)
            if old['config']['pricing_verified_at']>=p['config']['pricing_verified_at']:
                raise ValueError('no stale or same-day replacement')
        if (pool.reason()=='expired' and all(e['reason']=='expired' for e in pool.events())
                and not pool.db.execute('SELECT 1 FROM jobs WHERE finished!=1').fetchone()):
            pool.db.execute('UPDATE policy SET stop=NULL')
        pool.guard()
        pool.db.execute('INSERT INTO plans VALUES(?,?)',(p['plan_hash'],encode(p)))


async def run(path,p,shards,*,approval=None,time_fn=None,handler=None,crash=None):
    from .batch_report import rebuild
    mock = p['source']=='mock'
    if not mock and (not REAL_DB.is_file() or REAL_DB.is_symlink() or not REAL_DB.stat().st_size):
        raise ValueError('explicit project provisioning required')
    if not mock and (path!=REAL_DB or time_fn is not None or crash is not None
                     or handler is not None or len(shards)!=1):
        raise ValueError('live path')
    time_fn = time_fn or (mock_time if mock else clock)
    today = time_fn().astimezone(ZONE).date().isoformat()
    if not shards or len(set(shards))!=len(shards):
        raise ValueError('empty or duplicate shards')
    for shard in shards:
        c = authorize(p,shard,approval,today)
    if mock:
        if Path(path).resolve()==REAL_DB.resolve() or (REAL_DB.exists() and Path(path).is_file() and Path(path).samefile(REAL_DB)):
            raise ValueError('reserved path')
        handler = handler or mock_response
    cases = {case.id:case for case in load()}
    git = git_state()
    with Pool(path,Limits.model_validate(p['limits']),policy(p),existing=not mock) as pool, pool.exclusive():
        pool.clock = time_fn
        recover(pool)
        if pool.db.execute('SELECT 1 FROM plans').fetchone() and not pool.db.execute(
                'SELECT 1 FROM plans WHERE hash=?',(p['plan_hash'],)).fetchone():
            rebuild(pool.export())
        register(pool,p)
        prior = pool.export()
        try:
            rebuild(prior)
            if pool.reason():
                return prior
            done = {job['index'] for job in prior['jobs']}
            latest = max(x['config']['pricing_verified_at'] for x in prior['plans'].values())
            if latest!=c.pricing_verified_at:
                raise ValueError('superseded price')
            for shard in shards:
                for i,item in enumerate(p['items']):
                    if item['shard']!=shard or i in done or i in p['excluded']:
                        continue
                    if pool.reason():
                        return pool.export()
                    try:
                        pool.check(shard,0)
                    except Stopped as exc:
                        if not pool.reason():
                            pool.stop(str(exc),phase='before_job',detail=i)
                        raise
                    book = BatchLedger(pool,p,c,i,approval,time_fn,crash,git)
                    await collect_one(book,cases[item['case_id']],handler)
        except (Stopped,BudgetStop) as exc:
            if not pool.reason():
                pool.stop('integrity')
            recover(pool)
        except Exception:
            pool.stop('integrity')
            raise
        return pool.export()


def main(argv=None):
    from .batch_report import export, replay
    parser = argparse.ArgumentParser(allow_abbrev=False)
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--mock',type=Path)
    action.add_argument('--execute',type=Path)
    action.add_argument('--replay',type=Path)
    action.add_argument('--stop',action='store_true')
    action.add_argument('--dry-run',action='store_true')
    parser.add_argument('--snapshot',type=Path)
    parser.add_argument('--mock-db',type=Path)
    parser.add_argument('--shards',type=int,default=9)
    parser.add_argument('--shard',type=int)
    parser.add_argument('--budget-mode',choices=['strict','estimated'],default='strict')
    parser.add_argument('--approve-plan')
    parser.add_argument('--approve-shard')
    parser.add_argument('--approve-price')
    parser.add_argument('--authorize-provider')
    parser.add_argument('--accept-estimated-budget-risk',action='store_true')
    parser.add_argument('--initialize-project',action='store_true')
    parser.add_argument('--remaining',action='store_true')
    args = parser.parse_args(argv)
    if args.replay:
        print(encode(replay(args.replay)))
        return
    if args.execute and (not args.snapshot or args.mock_db or args.shard is None):
        parser.error('explicit reviewed snapshot and one shard required')
    if args.mock and not args.mock_db:
        parser.error('explicit shared Mock database required')
    if args.stop:
        import sqlite3
        from contextlib import closing
        path = args.mock_db or REAL_DB
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            identity,limits,history = strict_json(db.execute('SELECT config FROM policy').fetchone()[0])
        with Pool(path,Limits.model_validate(limits),identity,history=history,existing=True) as pool:
            pool.stop('manual')
        return
    source = 'mock' if args.mock or args.mock_db else 'deepseek'
    path = args.mock_db or REAL_DB
    day = clock().date().isoformat()
    snapshot = parse_snapshot(args.snapshot.read_bytes(),day) if args.snapshot else example()
    excluded = []
    if args.remaining:
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            excluded = [i for i, in db.execute('SELECT idx FROM jobs')]
            # A renewed authorization covers all its remaining shards, even after partial progress.
            for body, in db.execute('SELECT body FROM plans'):
                active = strict_json(body)
                if active['price_hash']==digest(snapshot.model_dump(mode='json')):
                    excluded = active['excluded']
    p = make_plan(snapshot,source=source,shards=args.shards,budget_mode=args.budget_mode,excluded=excluded)
    if not args.execute and not args.mock:
        current = None
        if (args.mock_db or args.remaining) and path.is_file():
            from .batch_report import rebuild
            import sqlite3
            from contextlib import closing
            with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
                identity,limits,history = strict_json(db.execute('SELECT config FROM policy').fetchone()[0])
            with Pool(path,Limits.model_validate(limits),identity,history=history,readonly=True) as pool:
                raw = pool.export()
                if any(x['source']!=source for x in raw['plans'].values()):
                    raise ValueError('wrong campaign source')
                current = rebuild(raw)
                current['request_limit'] = limits['requests']
        print(dry(p,current=current,today=day))
        return
    output = args.execute or args.mock
    if output.exists():
        raise ValueError('output directory must be new')
    approval = None
    if args.execute:
        approval = (args.approve_plan,args.approve_shard,args.approve_price,
                    args.authorize_provider,args.accept_estimated_budget_risk)
        authorize(p,args.shard,approval,day)
        if args.initialize_project:
            if args.remaining:
                raise ValueError('cannot initialize on renewal')
            REAL_DB.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            REAL_DB.touch(mode=0o600,exist_ok=False)
            with Pool(REAL_DB,Limits.model_validate(p['limits']),policy(p)) as pool:
                register(pool,p)
    shards = [args.shard] if args.shard is not None else list(range(args.shards))
    raw = asyncio.run(run(path,p,shards,approval=approval,
                          time_fn=clock if args.mock and args.snapshot else None))
    export(output,raw)
    print(encode(raw['funds']),raw['stop'])


if __name__=='__main__':
    # The SDK checks the canonical BatchLedger class, not a second __main__ copy.
    from .batch import main as entry
    entry()
