"""Single-host campaign store. Amounts are integer 10^-12 currency units."""
from contextlib import contextmanager
from decimal import Decimal
from datetime import datetime
import fcntl
import json
from pathlib import Path
import sqlite3

from ..runner import encode
from .batch_plan import HISTORY, Limits, ZONE

PRIORITY = ('safety','uncertain','overrun','integrity','manual','request_limit',
            'budget_limit','interrupted','expired')


PHASE = dict(safety='frame_check',uncertain='settlement',overrun='settlement',
             interrupted='recovery',manual='operator',expired='date_check',integrity='validation')


def primary(reasons):
    return next((k for k in PRIORITY if k in reasons),None)


SCALE = 10**12


class Stopped(RuntimeError):
    pass


def units(value):
    if type(value) not in (Decimal,str):
        raise ValueError('decimal amount required')
    scaled = Decimal(value)*SCALE
    if not scaled.is_finite() or scaled<0 or scaled!=int(scaled):
        raise ValueError('invalid money')
    return int(scaled)


def amount(n):
    return format(Decimal(n)/SCALE,'f')


def totals(rows):
    known = held = sent = slots = 0
    for state,reserve,cost in rows:
        if state=='released':
            continue
        slots += 1
        sent += state!='reserved'
        if state=='settled':
            known += int(cost)
        else:
            held += int(reserve)
    return known,held,sent,slots


def balance(limits, history, rows):
    known,held,sent,slots = totals(rows)
    spent = known+held
    return dict(known=amount(known),held=amount(held),requests=sent,slots=slots,
                available=amount(units(limits.target)-spent),
                threshold_left=amount(units(limits.threshold)-spent),
                project_left=amount(units(limits.project)-spent-units(history['known'])-units(history['held'])),
                project_requests=history['requests']+sent)


class Pool:
    """One immutable campaign per project database, shared by all run directories."""
    def __init__(self, path, limits, identity='test', *, history=None, timeout=2, existing=False, readonly=False):
        self.clock = lambda: datetime.now(ZONE)
        self.path = Path(path)
        self.limits = limits
        self.history = dict(HISTORY if history is None else history)
        self.identity = identity
        self.config = encode([identity,limits.model_dump(),self.history])
        if readonly:
            self.db = sqlite3.connect(self.path.resolve().as_uri()+'?mode=ro',uri=True)
            self.db.execute('BEGIN')
            return
        target = self.path.resolve().as_uri()+'?mode=rw' if existing else self.path
        self.db = sqlite3.connect(target,uri=existing,timeout=timeout,isolation_level=None,check_same_thread=False)
        try:
            with self.tx():
                if existing:
                    self.reason()
                    if not self.db.execute('SELECT 1 FROM plans').fetchone():
                        raise ValueError('missing initial authorization scope')
                    return
                for sql in (
                    'CREATE TABLE IF NOT EXISTS policy(id INTEGER PRIMARY KEY CHECK(id=1), config TEXT, stop TEXT, stop_count INTEGER DEFAULT 0)',
                    'CREATE TABLE IF NOT EXISTS stops(plan TEXT, reason TEXT, body TEXT, PRIMARY KEY(plan,reason))',
                    'CREATE TABLE IF NOT EXISTS plans(hash TEXT PRIMARY KEY, body TEXT)',
                    'CREATE TABLE IF NOT EXISTS jobs(seq INTEGER PRIMARY KEY, idx INTEGER UNIQUE, plan TEXT, '
                    'run TEXT UNIQUE, shard INTEGER, body TEXT, hash TEXT, finished INTEGER)',
                    "CREATE TABLE IF NOT EXISTS attempts(id TEXT PRIMARY KEY, idx INTEGER, shard INTEGER, "
                    "state TEXT, reserve TEXT, cost TEXT, binding TEXT)",
                    'CREATE TABLE IF NOT EXISTS changes(seq INTEGER PRIMARY KEY, id TEXT, state TEXT, value TEXT)'):
                    self.db.execute(sql)
                self.db.execute('INSERT OR IGNORE INTO policy(id,config,stop) VALUES(1,?,NULL)',(self.config,))
                self.reason()
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self,*_):
        self.db.close()

    @contextmanager
    def tx(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    @contextmanager
    def exclusive(self):
        # Directory-independent writer lock. Released by the kernel after a crash.
        with Path(str(self.path.resolve())+'.worker').open('a') as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
            yield

    def reason(self):
        row = self.db.execute('SELECT config,stop FROM policy WHERE id=1').fetchone()
        if not row or row[0]!=self.config:
            raise ValueError('project or campaign binding')
        return row[1]

    def stop(self,why,*,phase=None,detail=None):
        if not self.db.in_transaction:
            with self.tx():
                return self.stop(why,phase=phase,detail=detail)
        if why not in PRIORITY:
            raise ValueError('unknown stop')
        current = self.reason()
        plan = self.db.execute('SELECT hash,body FROM plans ORDER BY rowid DESC LIMIT 1').fetchone()
        if plan:
            h,body = plan
            config = json.loads(body)
            job = self.db.execute('SELECT idx,run FROM jobs ORDER BY seq DESC LIMIT 1').fetchone()
            change = self.db.execute('SELECT id,value FROM changes ORDER BY seq DESC LIMIT 1').fetchone()
            record = dict(plan=h,campaign=config['campaign'],reason=why,phase=phase or PHASE[why],
                          observed=self.clock().astimezone(ZONE).isoformat(),
                          date=config['config']['pricing_verified_at'],funds=self.funds(),
                          jobs=self.db.execute('SELECT count(*) FROM jobs').fetchone()[0],
                          changes=self.db.execute('SELECT count(*) FROM changes').fetchone()[0],
                          index=job[0] if job else None,run=job[1] if job else None,
                          request=change[0] if change and job and json.loads(change[1])[0]==job[0] else None,detail=detail)
            if self.db.execute('INSERT OR IGNORE INTO stops VALUES(?,?,?)',(h,why,encode(record))).rowcount:
                self.db.execute('UPDATE policy SET stop_count=stop_count+1 WHERE id=1')
        self.db.execute('UPDATE policy SET stop=? WHERE id=1',(primary([current,why]),))

    def events(self):
        events = []
        for h,reason,body in self.db.execute('SELECT plan,reason,body FROM stops ORDER BY rowid'):
            event = json.loads(body)
            if (event['plan'],event['reason'])!=(h,reason):
                raise ValueError('damaged stop record')
            events.append(event)
        return events

    def guard(self):
        if reason:=self.reason():
            raise Stopped(reason)

    def funds(self,shard=None,omit=None):
        rows = self.db.execute('SELECT state,reserve,cost FROM attempts WHERE id IS NOT ? '
                               'AND (? IS NULL OR shard=?)',(omit,shard,shard))
        return balance(self.limits,self.history,rows)

    def check(self,shard,reserve,omit=None):
        self.guard()
        all_funds = self.funds(omit=omit)
        local = self.funds(shard,omit)
        if (all_funds['slots']>=self.limits.requests or local['slots']>=self.limits.shard_requests):
            raise Stopped('request_limit')
        if (Decimal(all_funds['project_left'])<=0 or Decimal(all_funds['threshold_left'])<=0
                or Decimal(all_funds['project_left'])<reserve or Decimal(all_funds['threshold_left'])<reserve
                or Decimal(local['known'])+Decimal(local['held'])+reserve>Decimal(self.limits.shard_cost)):
            raise Stopped('budget_limit')

    def transition(self, key, idx, shard, state, reserve, cost=None, binding='test'):
        """Must be called in the same transaction as the business checkpoint."""
        if not self.db.in_transaction:
            raise RuntimeError('transaction required')
        new = (idx,shard,state,str(units(reserve)),None if cost is None else str(units(cost)),binding)
        old = self.db.execute('SELECT idx,shard,state,reserve,cost,binding FROM attempts WHERE id=?',(key,)).fetchone()
        if old==new:
            return False
        if (state=='settled')!=(cost is not None) or not units(reserve):
            raise ValueError('invalid amount/state')
        if old and (old[:2]!=new[:2] or old[3]!=new[3] or old[5]!=binding):
            raise ValueError('attempt conflict')
        allowed = {None:('reserved',),'reserved':('sent','released'),'sent':('settled','uncertain')}
        if state not in allowed.get(old[2] if old else None,()):
            raise ValueError('stale transition')
        if state in ('reserved','sent'):
            self.check(shard,Decimal(reserve),key)
        self.db.execute('INSERT OR REPLACE INTO attempts VALUES(?,?,?,?,?,?,?)',(key,*new))
        self.db.execute('INSERT INTO changes(id,state,value) VALUES(?,?,?)',(key,state,encode(new)))
        if state=='uncertain':
            self.stop('uncertain')
        if state=='settled' and Decimal(cost)>Decimal(reserve):
            self.stop('overrun')
        return True

    def move(self,*args):
        with self.tx():
            return self.transition(*args)

    def export(self):
        if self.db.execute("SELECT 1 FROM changes WHERE state IS NOT json_extract(value,'$[2]')").fetchone():
            raise ValueError('corrupt transition')
        return dict(config=json.loads(self.config),stop=self.reason(),stop_events=self.events(),
                    stop_count=self.db.execute('SELECT stop_count FROM policy').fetchone()[0],funds=self.funds(),
                    changes=[(key,json.loads(value)) for key,value in
                             self.db.execute('SELECT id,value FROM changes ORDER BY seq')],
                    attempts=[list(x) for x in self.db.execute('SELECT * FROM attempts ORDER BY id')],
                    plans={k:json.loads(v) for k,v in self.db.execute('SELECT hash,body FROM plans')},
                    jobs=[dict(index=i,plan=p,run=run,shard=s,data=json.loads(b),hash=h,finished=f)
                          for i,p,run,s,b,h,f in self.db.execute(
                              'SELECT idx,plan,run,shard,body,hash,finished FROM jobs ORDER BY seq')])
