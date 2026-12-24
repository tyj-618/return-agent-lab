"""Single controlled host. Keep controller storage outside the campaign tree."""
import fcntl
import json
import sqlite3
import uuid
from contextlib import contextmanager, closing
from pathlib import Path

from paired.core import require, digest
from eval.v2.live.shared import units
from .authorization import PROJECT
from .evidence import Project
from .provider import derive, strict_json


def enroll_mock(control, ledger, public):
    """Test fixtures only. No live project initialization API."""
    control, ledger = Path(control), Path(ledger)
    require(control.parent.resolve()!=ledger.parent.resolve(), 'independent registry directory')
    identity = dict(project=PROJECT, ledger=uuid.uuid4().hex, mode='simulation', public=public)
    control.touch(exist_ok=False,mode=0o600)
    ledger.touch(exist_ok=False,mode=0o600)
    with closing(sqlite3.connect(control)) as db, db:
        db.execute('attach database ? as journal',(str(ledger),))
        db.execute('create table pin(path, identity, head, revoked)')
        db.execute('create table journal.events(id integer primary key, event text not null)')
        db.execute('insert into pin values(?,?,?,0)',(str(ledger.resolve()),json.dumps(identity),digest(identity)))
    return identity


class Journal:
    def __init__(self,db,identity,head,mode):
        self.db = db
        self.broken = False
        self.intent = None
        self.files = {name:Path(path) for _,name,path in db.execute('pragma database_list')
                      if name in ('journal','main')}
        self.path = str(self.files['journal'].resolve())
        self.file_ids = self._file_ids()
        self.version = db.execute('pragma journal.data_version').fetchone()
        self.state = Project(identity)
        require(identity['mode']==mode and identity['project']==PROJECT,'registry mode')
        for event in self.events():
            self.state.advance(event)
        require(self.state.head==head, 'checkpoint conflict')

    def events(self):
        for n,(index,data) in enumerate(self.db.execute('select id,event from journal.events order by id'),1):
            require(index==n, 'event gap')
            yield strict_json(data)

    def export(self):
        return dict(identity=self.state.identity,events=list(self.events()))

    def _file_ids(self):
        result = []
        for path in self.files.values():
            st = path.lstat()
            result.append((st.st_dev,st.st_ino))
        return result

    def _lock(self):
        self.db.execute('begin immediate')
        (path, identity, head, revoked), = self.db.execute(
            'select path,identity,head,revoked from pin')
        require(path==self.path and self._file_ids()==self.file_ids and
                strict_json(identity)==self.state.identity and
                head==self.state.head and type(revoked) is int and revoked in (0,1)
                and self.db.execute('pragma journal.data_version').fetchone()==self.version,
                'controller conflict')
        return revoked

    def _append(self,kind,x):
        data = json.dumps([kind,x],ensure_ascii=False,separators=(',',':'),allow_nan=False)
        self.state.advance(strict_json(data))
        self.db.execute('insert into journal.events values(?,?)',(self.state.count,data))
        self.db.execute('update pin set head=?',(self.state.head,))

    def _gate(self, key, prior, revoked, clock):
        r = self.state.pending
        require(r and r['state']==prior and r['key']==key and not self.state.block
                and self.state.current['calls'][-1] is r, 'dispatch identity')
        require(not self.state.denial(units(r['measurement']['reserve']),True), 'dispatch budget')
        stamp = clock()  # after BEGIN IMMEDIATE and any contention
        return stamp, 'revoked' if revoked else self.state.gate_at(stamp)

    def log(self,kind,x):
        require(not self.broken and kind!='dispatch_cancelled', 'protected journal')
        self.broken = True
        with self.db:
            revoked = self._lock()
            require(not revoked or kind not in ('open','begin','reserved'), 'revoked')
            if kind=='sent':
                x = x.copy()
                stamp, reason = self._gate(x['key'],'reserved',revoked,x.pop('clock'))
                if reason:
                    kind, x = 'released',dict(key=x['key'],reason=reason)
                else:
                    x['time'] = stamp
            self._append(kind,x)
        if kind=='sent':
            self.intent = (self.state.head,x['key'])
        self.broken = False

    def dispatch(self,key,clock):
        """One in-process permission, never reconstructed from durable sent.

        Linearize at the final locked read/time decision. Revocation committed
        earlier wins. Later revocation cannot retract this single handoff.
        Release the SQLite locks before entering the HTTP transport.
        """
        require(not self.broken and self.intent==(self.state.head,key),'no fresh intent')
        self.intent = None
        self.broken = True
        with self.db:
            revoked = self._lock()
            stamp, reason = self._gate(key,'sent',revoked,clock)
            if reason:
                self._append('dispatch_cancelled',self.state.cancellation(reason,stamp,revoked))
        self.broken = False
        require(not reason,'dispatch cancelled')
        return stamp

    def settle(self, error=None, parsed=None):
        r = self.state.pending
        d = derive(r)
        if parsed is not None:
            require(digest(parsed)==digest(d['sdk']), 'SDK projection')
        self.log('settlement',dict(key=r['key'],derived=d,sdk_error=error))

    def recover(self,reason='interrupted'):
        r = self.state.pending
        if r:
            if r['state']=='response_recorded':
                self.settle()
            else:
                self.log('released' if r['state']=='reserved' else 'uncertain',
                         dict(key=r['key'],reason=reason))
        a = self.state.current
        if not self.state.block and a and a['active']:
            self.log('halt',dict(reason='interrupted'))


@contextmanager
def journal(control,ledger,mode='simulation'):
    control, ledger = Path(control), Path(ledger)
    require(not control.is_symlink() and not ledger.is_symlink() and
            control.is_file() and ledger.is_file(), 'missing registry or ledger')
    with control.with_suffix('.executor-lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        with closing(sqlite3.connect(control.resolve().as_uri()+'?mode=rw',uri=True,timeout=1)) as db:
            (path,identity,head), = db.execute('select path,identity,head from pin')
            require(path==str(ledger.resolve()),'ledger path')
            db.execute('attach database ? as journal',(ledger.resolve().as_uri()+'?mode=rw',))
            for name in ('main','journal'):
                require(db.execute(f'pragma {name}.journal_mode').fetchone()==('delete',),'atomic commit')
                db.execute(f'pragma {name}.synchronous=FULL')
            yield Journal(db,strict_json(identity),head,mode)
