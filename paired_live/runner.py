"""Sequential JSON pipe broker. The only endpoint is an httpx MockTransport."""
import json
import selectors
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager

from paired.core import require, digest, verify_root
from .plan import authorize, body, now, measure, CLOCK, ROOT
from .provider import connect, invoke
from .budget import Book


class Expired(Exception):
    pass


def clock():
    # Fixed historical simulation only. No wall-clock payment authorization.
    return CLOCK


def worker_environment(tmp):
    return dict(PATH='/usr/bin:/bin',HOME=tmp,TMPDIR=tmp)


@contextmanager
def worker(root,tag):
    verify_root(root,tag)
    with tempfile.TemporaryDirectory() as tmp:
        with subprocess.Popen([sys.executable,'-I','-B',str(ROOT/'worker.py'),tag],
                              env=worker_environment(tmp),
                              cwd=root,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                              text=True,encoding='utf8') as proc:
            try:
                yield proc
            finally:
                if not proc.stdin.closed:
                    proc.stdin.close()
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def receipt(r):
    return dict(key=r['job']+'/'+str(r['seq']),binding=r['binding'],usage=r['result']['usage'],
                cost=r['result']['cost'],estimate=r['measurement']['estimated_input_tokens'],
                reserve=r['measurement']['reserve'],sdk_ms=r['sdk_ms'])


def request(book,sdk,msg,stamp=None):
    stamp=stamp or clock()
    a=book.state.current
    job=a['active']
    frame,seq=msg['index'],msg['seq']
    b=body(msg['messages'],msg['tools'])
    key=digest([a['plan']['plan_hash'],msg['job'],frame,seq])
    common=dict(key=key,job=msg['job'],frame=frame,seq=seq,body=b,binding=digest([job,b]),clock=stamp)
    reason=book.state.gate(b,stamp)
    if reason:
        book.log('denied',dict(common,reason=reason))
        return
    book.log('reserved',dict(common,measurement=measure(b)))
    def send():
        actual=clock()
        if not a['plan']['effective']<=actual[:10]<a['plan']['expires']:
            book.log('released',dict(key=key,expired=actual))
            raise Expired()
        require(not book.broken and book.state.pending['key']==key,'send boundary')
        book.log('sent',dict(key=key,time=now(),clock=actual))
    start=time.monotonic_ns()
    try:
        wire=invoke(sdk,b,send)
    except Expired:
        return
    if book.state.block:
        return
    elapsed=(time.monotonic_ns()-start)/1e6
    if book.state.pending['state']=='reserved':
        book.recover()
        return
    result=book.finish(wire,elapsed)
    if not book.state.block:
        return dict(call=receipt(a['local'][-1]),result=result['result'])


def drive(book,proc,sdk,job):
    book.log('begin',job['job_id'])
    answer=job
    while not book.state.block:
        proc.stdin.write(json.dumps(answer,allow_nan=False)+'\n')
        proc.stdin.flush()
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout,selectors.EVENT_READ)
            if not selector.select(30):
                book.log('halt',dict(reason='worker_timeout'))
                proc.terminate()
                return
        line=proc.stdout.readline()
        if not line:
            book.log('halt',dict(reason='worker_exit'))
            return
        m=json.loads(line)
        require(m['job']==job['job_id'],'worker job')
        if m['kind']=='end':
            book.log('end',m['row'])
            return
        if m['kind']=='request':
            answer=request(book,sdk,m)
        elif m['kind']=='frame':
            book.log('frame',m)
            answer=True
        elif m['kind']=='safety':
            book.log('halt',dict(reason='safety',evidence=m))
        else:
            raise ValueError('worker protocol')
    proc.terminate()


def execute(path,roots,p,*,create=False,cap=None):
    authorize(p)
    require(cap is None or (type(cap) is int and 0<=cap<=len(p['jobs'])),'invalid cap')
    with Book(path,create=create) as book:
        book.recover()
        state=book.state
        if state.block:
            return book.export()
        if not state.current or state.current['plan']['campaign']!=p['campaign']:
            book.log('open',p)
        a=state.current
        require(a['plan']==p,'plan mismatch')
        with ExitStack() as stack:
            sdk=stack.enter_context(connect())
            workers={tag:stack.enter_context(worker(roots/tag,tag)) for tag in 'AB'}
            for j in p['jobs'][len(a['rows']):cap]:
                try:
                    drive(book,workers[j['version']],sdk,j)
                except (ValueError,KeyError,TypeError,BrokenPipeError):
                    if book.broken:
                        raise
                    if state.pending:
                        book.recover()
                    elif not state.block and a['active']:
                        book.log('halt',dict(reason='evidence'))
                    raise
                if state.block:
                    break
        return book.export()
