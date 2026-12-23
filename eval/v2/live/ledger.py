"""One exclusive local writer. Every dispatch decision survives a process exit."""
import fcntl
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from ..runner import encode, git_state
from .budget import admit, charge, checked_tokens, estimated, overruns, reserve_limit
from .config import Config, digest
from .safety_gate import SafetyStop, checkpoint_hash


class Busy(RuntimeError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


def persist(path, data):
    # Same filesystem, durable replace. Lock the directory, not the replaced file.
    with tempfile.NamedTemporaryFile('w',dir=path.parent,encoding='utf8',delete=False) as f:
        try:
            f.write(encode(dict(data=data,sha256=digest(data))))
            f.flush()
            os.fsync(f.fileno())
            os.replace(f.name,path)
            fd = os.open(path.parent,os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            Path(f.name).unlink(missing_ok=True)


def read(path):
    item = json.loads((Path(path)/'raw.json').read_bytes())
    if digest(item['data'])!=item['sha256']:
        raise ValueError('ledger checksum')
    return item['data']


def configuration(p):
    cls = Config
    if p['source'] in ('deepseek','deepseek_simulation'):
        from .deepseek import DeepSeek, Simulation
        cls = Simulation if p['source']=='deepseek_simulation' else DeepSeek
    return cls.model_validate_json(encode(p['config']))


def settlement(c,result):
    if c.provider=='deepseek':
        from .deepseek_price import estimate
        return estimate(c,result)
    if result['category']=='limited':
        return '0'  # Only the closed mock's explicit non-billable rejection.
    if result['category']!='success':
        return None
    amount = charge(c,result['usage'])
    return None if amount is None else str(amount)


class Ledger:
    def __init__(self,path,approved,resume=False,crash=None):
        self.path,self.plan,self.resume = Path(path),approved,resume
        self.c = configuration(approved)
        self.crash = crash
        self.broken = False
        self.row = self.gate = None
        self.locked = False

    def __enter__(self):
        if not self.resume:
            self.path.mkdir(parents=True)
        self.fd = os.open(self.path,os.O_RDONLY)
        try:
            try:
                fcntl.flock(self.fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy('already executing') from None
            if self.resume:
                self.data = read(self.path)
                if self.data['plan']!=self.plan:
                    raise ValueError('changed plan')
                from .review import audit
                verified, _ = audit(self.data)
                if verified['safety_stop'] and self.data['safety_stop'] is None:
                    self.data['safety_stop'] = verified['safety_stop']
                    self.data['pending']['phase'] = 'blocked'
                    self.save()
                self.locked = self.data['pending'] is not None or self.data['safety_stop'] is not None
            else:
                commit,dirty = git_state()
                rows = [dict(x,status='planned' if x['supported'] else 'unsupported',
                             started_at=None,finished_at=None,events=[],observation=None,failure=None)
                        for x in self.plan['items']]
                self.data = dict(run_id=uuid4().hex,plan=self.plan,commit=commit,dirty=dirty,
                                 rows=rows,calls=[],created_at=now(),safety_version=2,
                                 safety_stop=None,pending=None)
                self.save()
            return self
        except BaseException:
            os.close(self.fd)
            raise

    def __exit__(self,*args):
        os.close(self.fd)
        self.fd = None

    @property
    def calls(self):
        return self.data['calls']

    def save(self):
        if self.broken or self.fd is None:
            raise OSError('inactive ledger')
        self.broken = True
        # Cross-reference even unfinished attempts before a frame exists.
        self.data['dispatches'] = [dict(id=x['id'],row=x['row'],sent=x['sent_at'],
                                       params=digest(x.get('params'))) for x in self.calls]
        self.data['checkpoint_hash'] = checkpoint_hash(self.data)
        persist(self.path/'raw.json',self.data)
        self.broken = False

    def checkpoint(self,point):
        if self.crash==point:
            raise KeyboardInterrupt()

    def guard(self):
        pending = self.data['pending']
        if (self.locked or self.data['safety_stop'] is not None
                or pending and pending['phase'] not in ('checked','executing')):
            raise SafetyStop('unsafe or unverified run')

    def reserve(self,key,fields):
        self.guard()
        for x in self.calls:
            if x['id']==key:
                if any(x[k]!=v for k,v in fields.items()):
                    raise ValueError('reservation conflict')
                return x
        tokens = checked_tokens(self.c,fields.get("params",{}))
        admit(self.c,self.calls,tokens)
        if self.row is None or self.row['status']!='running':
            raise ValueError('no active combination')
        x = dict(id=key,row=self.data['rows'].index(self.row),status='reserved',
                 started_at=now(),sent_at=None,finished_at=None,result=None,
                 reserved_cost=str(reserve_limit(self.c,tokens)),known_cost=None,**fields)
        self.calls.append(x)
        self.save()
        self.checkpoint('reserved')
        return x

    def send(self,x):
        self.guard()
        if x is not self.calls[-1] or x['status']!='reserved':
            raise ValueError('repeat dispatch')
        tokens = checked_tokens(self.c,x.get("params",{}))
        admit(self.c,self.calls[:-1],tokens)
        if x['reserved_cost']!=str(reserve_limit(self.c,tokens)):
            raise ValueError('changed reservation')
        x.update(status='sent',sent_at=now())
        self.save()
        self.checkpoint('sent')

    def settle(self,key,result):
        x = next(x for x in self.calls if x['id']==key)
        if x['result'] is not None:
            if encode(result)!=encode(x['result']):
                raise ValueError('settlement conflict')
            return
        if x['status']!='sent':
            raise ValueError('unbound settlement')
        self.checkpoint('before_settle')
        value = settlement(self.c,result)
        x.update(status='uncertain' if value is None else 'settled',known_cost=value,
                 result=result,finished_at=now())
        if estimated(self.c):
            x['estimate_overruns'] = overruns(self.c,x)
        self.save()

    def recover(self):
        if self.locked:
            # Retain the incomplete checkpoint for review. Only unsent holds can be released.
            for x in self.calls:
                if x['status']=='reserved':
                    x.update(status='released',finished_at=now())
                    self.save()
            return
        for i,row in enumerate(self.data['rows']):
            if row['status']!='running':
                continue
            sent = False
            for x in self.calls:
                if x['row']!=i:
                    continue
                if x['status']=='reserved':
                    x.update(status='released',finished_at=now())
                elif x['status']!='released':
                    sent = True
                    if x['status']=='sent':
                        x.update(status='uncertain',finished_at=now())
            if sent:
                row.update(status='interrupted',finished_at=now(),failure='lost_worker')
            else:
                row.update(status='planned',started_at=None)
            self.save()
