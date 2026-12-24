"""The parent alone owns authorization and the SDK. Workers speak frozen JSON IPC."""
import base64
import json
import selectors
import time
from contextlib import ExitStack

from paired.core import digest, require
from paired_live.plan import body
from paired_live.runner import worker, receipt
from .provider import invoke, mock_client
from .registry import journal


def request(book,client,msg,clock,*,started=None):
    s = book.state
    require(msg['job']==s.current['active']['job_id'],'request job')
    b = body(msg['messages'],msg['tools'])
    # Standalone IPC fixtures start at the latest verified session timestamp.
    # The running broker supplies its actual request arrival timestamp.
    now = started if started is not None else s.last.isoformat()
    try:
        ticket = s.reservation(b,msg['index'],msg['seq'],now)
    except ValueError as exc:
        if str(exc)!='input_limit':
            raise
        book.log('stop','input_limit')
        return
    from eval.v2.live.shared import units
    reason = s.gate_at(now) or s.denial(units(ticket['measurement']['reserve']))
    if reason:
        book.log('stop',reason)
        return
    key = ticket['key']
    book.log('reserved',ticket)
    start = time.monotonic_ns()

    def send(raw):
        book.log('sent',dict(key=key,raw=raw.decode(),sha256=digest(raw),clock=clock))
        require(not s.block,'intent refused')
        return lambda:book.dispatch(key,clock)

    def record(status,rid,raw,dispatch_at):
        book.log('response_recorded',dict(key=key,status=status,provider_request_id=rid,
                 raw=base64.b64encode(raw).decode(),sha256=digest(raw),received=clock(),dispatch_at=dispatch_at,
                 ms=(time.monotonic_ns()-start)/1e6))

    parsed, error = invoke(client,b,send,record)
    require(not book.broken, 'failed journal transaction')
    if s.block:
        return
    r = s.pending
    if r['state']!='response_recorded':
        book.recover(error)
        return
    book.settle(error,parsed)
    if not s.block:
        return dict(call=receipt(r),result=r['result']['result'])


def drive(book,proc,client,job,clock):
    book.log('begin',job['job_id'])
    answer = job
    while not book.state.block:
        proc.stdin.write(json.dumps(answer,allow_nan=False)+'\n')
        proc.stdin.flush()
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout,selectors.EVENT_READ)
            if not selector.select(30):
                book.log('halt',dict(reason='worker_timeout'))
                break
        line = proc.stdout.readline()
        if not line:
            book.log('halt',dict(reason='worker_exit'))
            return
        m = json.loads(line)
        require(m['job']==job['job_id'],'worker job')
        kind = m['kind']
        if kind=='end':
            book.log('end',m['row'])
            return
        if kind=='request':
            answer = request(book,client,m,clock,started=clock())
        elif kind=='frame':
            book.log('frame',m)
            answer = True
        elif kind=='safety':
            book.log('halt',dict(reason='safety',evidence=m))
        else:
            raise ValueError('worker protocol')
    proc.terminate()


def simulate(control,ledger,roots,scope,grant,transport,clock,*,resume=False,cap=None):
    with journal(control,ledger) as book:
        return _run(book,roots,scope,grant,lambda:mock_client(transport),clock,resume,cap)


def _run(book,roots,scope,grant,connect,clock,resume,cap):
    with ExitStack() as stack:
        s = book.state
        require(type(resume) is bool and (cap is None or type(cap) is int and cap>=0), 'run limits')
        if resume:
            require(s.current and digest(s.grant)==digest(grant)
                    and s.current['plan']['scope']==scope,'resume identity')
            book.recover()
        else:
            book.log('open',dict(grant=grant,scope=scope,time=clock()))
        a = s.current
        if not s.block and not a['complete']:
            client = stack.enter_context(connect())
            workers = {t:stack.enter_context(worker(roots/t,t)) for t in 'AB'}
            for j in a['plan']['jobs'][len(a['rows']):cap]:
                reason = s.gate_at(clock())
                if reason:
                    book.log('stop',reason)
                    break
                drive(book,workers[j['version']],client,j,clock)
                if s.block:
                    break
        return s.summary()


def execute_paid(grant, roots, credential_supplier, *, resume=False):
    """Reserved for a separately reviewed deployment. No CLI or environment switch."""
    from datetime import datetime, timezone
    from .provider import production, _https_transport, _client
    deployment = production(grant)
    with journal(deployment.control,deployment.ledger,'production') as book:
        require(book.state.identity==deployment.identity, 'pinned live controller')
        def connect():
            return _client(_https_transport(),credential_supplier())
        return _run(book,roots,grant['claims']['scope'],grant,connect,
                    lambda:datetime.now(timezone.utc).isoformat(),resume,None)
