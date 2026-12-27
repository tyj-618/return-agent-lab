"""One child table pair in the original DELETE-journal project files."""
import fcntl
import json
import os
import sqlite3
from pathlib import Path
from contextlib import closing, contextmanager

from paired.core import digest, require, verify_root
from paired_deployment import runtime
from paired_deployment.timing import window
from paired_provider.registry import Journal, strict_json
from .contract import NAME, Successor, parent, plan, validate


def events(db, child):
    table = 'successor_events' if child else 'events'
    for n, (i, text) in enumerate(db.execute(
            f'select id,event from journal.{table} order by id'), 1):
        require(i == n, 'gap')
        yield strict_json(text)


def original(db, ledger, control, retired):
    (path, identity, head, revoked), = db.execute('select path,identity,head,revoked from pin')
    require(path == str(ledger.resolve()) and type(revoked) is int and revoked == retired,
            'parent registration')
    raw = dict(identity=strict_json(identity), events=list(events(db, False)))
    marker = control.parent/'B2-pilot.consumed'
    require(marker.is_file() and not marker.is_symlink() and
            marker.read_text() == digest(raw['events'][0][1]['grant']), 'parent marker')
    return raw, head


@contextmanager
def locked(control, ledger):
    for path in (control, ledger):
        require(path.is_file() and not path.is_symlink(), 'missing project')
    lock = control.with_suffix('.executor-lock')
    require(not lock.is_symlink(), 'executor lock')
    with lock.open('a') as f, closing(sqlite3.connect(
            control.resolve().as_uri()+'?mode=rw', uri=True, timeout=2)) as db:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db.execute('attach database ? as journal', (ledger.resolve().as_uri()+'?mode=rw',))
        for name in ('main', 'journal'):
            require(db.execute(f'pragma {name}.journal_mode').fetchone() == ('delete',), 'atomicity')
            db.execute(f'pragma {name}.synchronous=FULL')
        yield db


def restore(raw, config, legacy, drill):
    require(set(config) == {'parent', 'anchor', 'price', 'kit', 'pin', 'grant'}, 'schema')
    info = parent(raw, config['parent'], config['anchor'], legacy, drill=drill)
    p = plan(info, config['price'], config['kit'])
    return Successor(p, config['pin'], config['grant'], drill)


def replay(bundle, trusted_digest, legacy, *, drill=False):
    require(set(bundle) == {'parent','config','events','head'} and
            digest(bundle) == trusted_digest, 'external checkpoint')
    s = restore(bundle['parent'], bundle['config'], legacy, drill)
    for event in bundle['events']:
        s.advance(event)
    require(s.current and (s.block or s.current['complete']) and not s.pending
            and s.head == bundle['head'], 'unresolved segment')
    return s.summary()


def match(db, paths, state, retired):
    raw, head = original(db, paths[1], paths[0], retired)
    require(head == state.info['checkpoint'] and digest(raw) == state.info['raw'], 'parent drift')


def marker(control):
    return control.parent/(NAME+'.consumed')


def deployment(paths, config, legacy, drill):
    """Production uses the existing controller and a separately installed owner approval."""
    require(type(drill) is bool and config['pin']['identity']['test_only'] is drill, 'domain')
    if drill:
        return
    root = Path('/Library/RAL-B3')
    require(paths == (runtime.CONTROL, runtime.LEDGER) and legacy == root/'legacy'
            and Path(__file__).resolve().parents[1] == root/'source', 'fixed installation')
    pin = runtime.installed()
    require(digest(pin) == digest(config['parent']['pin']), 'old controller pin')
    approval = runtime.SYSTEM.parent/'b3'/'config.json'
    seal = root.with_suffix('.guard')/'kit.sha256'
    for path in (root, approval.parent, approval, seal.parent, seal, root/'build.json'):
        st = path.lstat()
        require(not path.is_symlink() and st.st_uid == 0 and not st.st_mode & 0o022, 'deployment owner')
    ex = config['pin']['identity']['execution']
    require(strict_json((root/'build.json').read_bytes()) == dict(
            commit=ex['commit'], tree=ex['tree'], test_only=False)
            and seal.read_text().strip() == config['kit']
            and digest(strict_json(approval.read_bytes())) == digest(config), 'installed identity')


def register(paths, config, legacy, clock, *, drill):
    deployment(paths, config, legacy, drill)
    control, ledger = paths
    with locked(*paths) as db:
        raw, _ = original(db, ledger, control, 0)
        s = restore(raw, config, legacy, drill)
        first = clock()
        c = validate(s.plan, s.pin, config["grant"], drill, first)
        with db:
            db.execute('begin immediate')
            match(db, paths, s, 0)
            require(not os.path.lexists(marker(control)), 'already used')
            # No IF NOT EXISTS: a registered or damaged segment cannot be recycled.
            db.execute('create table successor (seal text, head text, consumed integer, '
                       'revoked integer, registered text)')
            db.execute('create table journal.successor_events (id integer primary key, event text not null)')
            stamp = clock()
            window(s.plan['price'], c, stamp, window(s.plan['price'], c, first))
            db.execute('insert into successor values(?,?,0,0,?)', (digest(config), s.head, stamp))
            require(db.execute('update pin set revoked=1 where revoked=0').rowcount == 1, 'retire')
        return s.info['left']


class Segment(Journal):
    """B1 dispatch, with the same file lock and a separate child checkpoint."""
    def __init__(self, db, paths, config, state, guard):
        self.db, self.paths, self.state = db, paths, state
        self.files = dict(main=paths[0], journal=paths[1])
        self.file_ids = self._file_ids()
        self.broken, self.intent = False, None
        self.seal, self.guard = digest(config), guard
        self.version = db.execute('pragma journal.data_version').fetchone()
        (self.registered,), = db.execute('select registered from successor')
        for event in events(db, True):
            state.advance(event)

    def _lock(self):
        self.db.execute('begin immediate')
        match(self.db, self.paths, self.state, 1)
        (seal, head, used, revoked, stamp), = self.db.execute('select * from successor')
        require(self._file_ids() == self.file_ids and seal == self.seal and
                self.db.execute('pragma journal.data_version').fetchone() == self.version
                and stamp == self.registered == getattr(self.state, 'registered', stamp)
                and self.state.head == head and type(revoked) is int and revoked in (0,1)
                and type(used) is int and used == int(bool(self.state.count)), 'control drift')
        if used:
            m = marker(self.paths[0])
            require(not m.is_symlink() and m.read_text() == self.seal, 'missing consumption')
        return revoked

    def _gate(self, key, prior, revoked, clock):
        self.guard()
        return super()._gate(key, prior, revoked, clock)

    def _append(self, kind, x):
        data = json.dumps([kind,x], allow_nan=False, ensure_ascii=False)
        self.state.advance(strict_json(data))
        self.db.execute('insert into journal.successor_events values(?,?)', (self.state.count,data))
        self.db.execute('update successor set head=?,consumed=1', (self.state.head,))

    def events(self):
        return events(self.db, True)


def _run(paths, config, legacy, roots, clock, connect, guard, *, drill):
    deployment(paths, config, legacy, drill)
    control, ledger = paths
    with locked(*paths) as db:
        raw, _ = original(db, ledger, control, 1)
        s = restore(raw, config, legacy, drill)
        grant = config['grant']
        first = clock()
        c = validate(s.plan, s.pin, grant, drill, first)
        checks = [['admission',first]]
        prior = window(s.plan['price'], c, first)

        def sample(stage):
            nonlocal prior
            stamp = clock()
            prior = window(s.plan['price'], c, stamp, prior)
            checks.append([stage, stamp])
            return stamp

        for tag in 'AB':
            verify_root(roots/tag, tag)
        def verify_installation():
            deployment(paths, config, legacy, drill)
            guard()

        book = Segment(db, paths, config, s, verify_installation)
        require(not s.count, 'already consumed')
        guard()
        with db:
            require(not book._lock(), 'revoked')
            window(s.plan['price'], c, first, window(s.plan['price'], c, book.registered))
            sample('registry')
            sample('before_marker')
            with marker(control).open('x') as f:
                f.write(book.seal)
                f.flush()
                os.fsync(f.fileno())
            directory = os.open(control.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            sample('after_marker')
            book._append('open', dict(scope='pilot', grant=grant, registered=book.registered,
                                      time=sample('open'), checks=checks[:-1]))
        runtime._pilot(book, roots, connect, clock, None)
        return s.summary()


def execute(config, credential_supplier, guard):
    """No caller-selected live clock, storage, code tree or HTTP transport."""
    from datetime import datetime, timezone
    root = Path('/Library/RAL-B3')

    def connect():
        return runtime._client(runtime._https_transport(), credential_supplier())

    return _run((runtime.CONTROL, runtime.LEDGER), config, root/'legacy', root/'versions',
                lambda: datetime.now(timezone.utc).isoformat(), connect, guard, drill=False)


def rehearse(paths, config, legacy, roots, clock, transport, guard=lambda: None):
    from paired_provider.provider import mock_client
    return _run(paths, config, legacy, roots, clock, lambda: mock_client(transport),
                guard, drill=True)


def closeout(paths, config, legacy, *, drill, recover=False):
    """No client. Recover only durable facts, never restart the worker."""
    deployment(paths, config, legacy, drill)
    with locked(*paths) as db:
        raw, _ = original(db, paths[1], paths[0], 1)
        s = restore(raw, config, legacy, drill)
        book = Segment(db, paths, config, s, None)
        with db:
            book._lock()
            require(s.current, 'no execution')
        if recover and not s.block and not s.current['complete']:
            if s.pending and s.pending['state'] == 'sent':
                book.log('lost_dispatch', dict(key=s.pending['key']))
            else:
                book.recover()
                if not s.block:
                    book.log('stop', 'interrupted')
        with db:
            book._lock()
            require(not s.pending and (s.block or s.current['complete']), 'recovery required')
            return dict(parent=raw, config=config, events=list(book.events()), head=s.head)
