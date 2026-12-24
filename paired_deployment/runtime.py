"""The production entry accepts no user-selected controller, clock or transport."""
import os
import subprocess
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

import httpx

from paired.core import digest, require, verify_root
from paired_provider.authorization import verify
from paired_provider.provider import _client, _https_transport, mock_client, strict_json
from paired_provider.registry import journal
from paired_live.runner import worker
from paired_provider.runner import drive
from .timing import PilotProject, window
from .pilot import ROOT, check, plan, resolver

SYSTEM = Path('/etc/return-agent-lab/b2.json')
CONTROL = Path('/var/lib/return-agent-lab/controller/pin.sqlite')
LEDGER = Path('/var/lib/return-agent-lab/project/events.sqlite')


def installed():
    require(SYSTEM.is_file(), 'no deployment')
    for path in (SYSTEM, SYSTEM.parent):
        st = path.lstat()
        require(not path.is_symlink() and st.st_uid == 0 and not st.st_mode & 0o022,
                'untrusted system pin')
    pin = strict_json(SYSTEM.read_bytes())
    require(isinstance(pin, dict) and pin.get('identity', {}).get('public'), 'no trusted key')
    return pin


def git_identity():
    def git(*args):
        return subprocess.check_output(['/usr/bin/git', *args], cwd=ROOT, env={'PATH':'/usr/bin:/bin'})
    require(not git('status', '--porcelain', '--untracked-files=no') and
            not git('ls-files', '--others', '--', 'paired_deployment', 'paired_provider',
                    'paired_live', 'paired', 'eval', 'return_agent'), 'deployment drift')
    return git('rev-parse', 'HEAD', 'HEAD^{tree}').decode().split()


def _execute(pin, price, grant, roots, control, ledger, clock, connect, *, drill, cap=None):
    p = plan(price)
    execution = check(pin, p, drill)
    if not drill:
        require(git_identity() == [execution['commit'], execution['tree']], 'build identity')
    require(isinstance(grant, dict) and set(grant) == {'claims', 'signature'}
            and isinstance(grant['claims'], dict) and isinstance(grant['signature'], str)
            and {'begin','end','nonce'} <= set(grant['claims']), 'unsigned or invalid approval')
    identity = pin['identity']
    c = verify(grant, identity['public'], p, identity['ledger'], pin['start'],
               'production', deployment=execution)
    require(cap is None or (drill and type(cap) is int and cap >= 0), 'run limits')
    checks = []
    prior = None

    def sample(stage):
        nonlocal prior
        stamp = clock()
        prior = window(price, c, stamp, prior)
        checks.append([stage, stamp])
        return stamp

    sample('admission')
    for tag in 'AB':
        verify_root(roots/tag, tag)
    # This pilot consumes one independently registered empty journal. A prior
    # launch, even an interruption, requires controller review, never a retry.
    marker = control.parent/'B2-pilot.consumed'
    require(not marker.exists(), 'already consumed: no automatic resume')
    with journal(control, ledger, 'production') as book:
        s = book.state
        require(s.count == 0 and s.head == pin['start'] and s.identity == identity,
                'not the approved genesis')
        book.state = PilotProject(identity, archive=resolver(p, execution))
        with book.db:
            require(not book._lock(), 'revoked')
            sample('registry')
        sample('before_marker')
        with marker.open('x') as f:
            f.write(digest(grant))
            f.flush()
            os.fsync(f.fileno())
        directory = os.open(marker.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

        sample('after_marker')
        opened = sample('open')
        book.log('open', dict(scope='pilot', grant=grant, time=opened, checks=checks[:-1]))
        _pilot(book, roots, connect, clock, cap)
        return dict(book.state.summary(), test_only=drill), book.export()


class _StoppedBeforeReservation(Exception):
    """Only raised after a durable stop, outside SDK and transport."""


class _TimedJournal:
    """Delegate SDK bookkeeping to B1. Sample again inside the reservation lock."""

    def __init__(self, journal, clock):
        self.book = journal
        self.clock = clock
        self.state = journal.state
        self.dispatch_at = None

    @property
    def broken(self):
        return self.book.broken

    def gate(self, stage, ticket=None):
        with self.book.db:
            require(not self.book._lock(), 'revoked')
            stamp = self.clock()
            self.book._append('gate', dict(stage=stage, time=stamp))
            if ticket is not None and not self.state.block:
                self.book._append('reserved', dict(ticket, time=stamp))
        return stamp

    def log(self, kind, data):
        if kind != 'reserved':
            return self.book.log(kind, data)
        self.dispatch_at = None
        self.gate('reserve', data)
        if self.state.block:
            raise _StoppedBeforeReservation

    def request_clock(self):
        r = self.state.pending
        if not r:
            stamp = self.gate('request')
            if self.state.block:
                raise _StoppedBeforeReservation
            return stamp
        # B1 samples after obtaining its write lock for intent and dispatch.
        # Return the real timestamp even on rollback so B1 can cancel or settle.
        stamp = self.clock()
        if r['state'] == 'reserved':
            self.book._append('intent_time', dict(key=r['key'], time=stamp))
        return stamp

    def dispatch(self, key, clock):
        self.dispatch_at = self.book.dispatch(key, clock)
        return self.dispatch_at

    def settle(self, error, parsed):
        self.book.settle(error, parsed)
        if not self.state.block:
            self.gate('settled')

    def recover(self, error):
        r = self.state.pending
        if r['state'] == 'sent' and self.dispatch_at is not None:
            self.book.log('uncertain', dict(key=r['key'], reason=error,
                          dispatch_at=self.dispatch_at, observed=self.clock()))
        else:
            self.book.recover(error)


def _pilot(book, roots, connect, clock, cap):
    journal = _TimedJournal(book, clock)
    s = book.state
    gate = journal.gate

    with ExitStack() as stack:
        gate('credential')
        if s.block:
            return
        client = stack.enter_context(connect())
        gate('after_connect')
        if s.block:
            return
        workers = {tag:stack.enter_context(worker(roots/tag,tag)) for tag in 'AB'}
        gate('workers')
        if s.block:
            return
        for job in s.current['plan']['jobs'][:cap]:
            gate('job')
            if s.block:
                break
            proc = workers[job['version']]
            try:
                drive(journal, proc, client, job, journal.request_clock)
            except _StoppedBeforeReservation:
                proc.terminate()
            if s.block:
                break


def execute(price, grant, roots, credential_supplier):
    pin = installed()
    def connect():
        return _client(_https_transport(), credential_supplier())
    return _execute(pin, price, grant, roots, CONTROL, LEDGER,
                    lambda: datetime.now(timezone.utc).isoformat(), connect, drill=False)


def rehearse(pin, price, grant, roots, control, ledger, clock, transport, *, cap=None):
    require(type(transport) is httpx.MockTransport, 'mock only')
    return _execute(pin, price, grant, roots, control, ledger, clock,
                    lambda: mock_client(transport), drill=True, cap=cap)
