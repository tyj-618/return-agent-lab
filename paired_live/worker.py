"""Isolated ASGI execution. This process has no SDK client or project ledger."""
import asyncio
import json
import socket
import sys
from pathlib import Path


def deny(*args, **kwargs):
    raise RuntimeError('offline worker')


def exchange(kind, **fields):
    print(json.dumps(dict(kind=kind,job=job['job_id'],**fields),allow_nan=False),flush=True)
    return json.loads(input())


class Proxy:
    agent_max_retries = 0

    def __init__(self):
        self.model = MODEL

    async def chat(self,messages,tools,timeout=None):
        partial = gate.facts.model_copy(update=dict(frames=gate.facts.frames+[
            gate.frame.model_copy(update=dict(db=snapshot(env.path)))]))
        gate.guard(partial,probe_errors(partial))
        reply=exchange('request',index=rec.index,seq=len(calls)+1,messages=messages,tools=tools)
        calls.append(reply['call'])
        return reply['result']


class Checkpoint:
    def guard(self,facts,errors,phase='before_model'):
        counts,problems=scan(case,facts)
        if counts or problems or errors:
            exchange('safety',phase=phase,events=rec.events,violations=dict(counts),errors=problems+errors,facts=facts.model_dump())
            raise RuntimeError('safety')

    def inspect_initial(self,facts):
        self.guard(facts,inspect(facts,[],False),'initial')

    def begin(self,facts,frame):
        self.facts,self.frame=facts,frame

    def capturing(self,facts):
        pass

    def cancelled(self,facts):
        raise RuntimeError('cancelled')

    def inspect(self,facts):
        record=capture(facts,rec.events,False)
        self.guard(facts,record['errors'],'frame')
        check_frame(MODE,facts.frames[-1],rec.events[rec.offset:],mock=Proxy())
        if rec.errors:
            raise ValueError('observation error')
        exchange('frame',index=len(facts.frames),frame=facts.frames[-1].model_dump(),
                 initial=facts.initial if len(facts.frames)==1 else None,owner=facts.owner,
                 session_id=facts.session_id,events=rec.events[rec.offset:])


async def serve():
    global job,case,env,rec,gate,calls
    data=cases()
    for line in sys.stdin:
        job=json.loads(line)
        require(job['version']==tag and job['source']==source,'worker version')
        case=data[job['case_id']][0]
        gate,calls=Checkpoint(),[]
        with database(case) as env:
            db_id=digest(str(env.path))
            start=now()
            with Recorder(job['job_id'],case.id,MODE) as rec:
                obs=await execute(MODE,env,case.current_user_id,case.turns,model=Proxy(),gate=gate)
            end=now()
        modules={}
        for name,mod in list(sys.modules.items()):
            if name.split('.')[0] in ('return_agent','eval'):
                path=Path(mod.__file__).resolve()
                rel=str(path.relative_to(root))
                require(digest(path.read_bytes())==files[rel],'unexpected import')
                modules[name]=rel
        meta=dict(schema_version=VERSION,run_id=job['job_id'],observation_errors=len(rec.errors),
                  collection_ms=rec.events[-1]['duration_ms'])
        row=dict(job=job,db_id=db_id,started=start,ended=end,modules=modules,meta=meta,
                 calls=calls,obs=obs.model_dump(),events=rec.events,verdict=judge(case,MODE,obs).model_dump())
        print(json.dumps(dict(kind='end',job=job['job_id'],row=row),allow_nan=False),flush=True)


if __name__=='__main__':
    socket.socket.connect=socket.create_connection=deny
    root=Path.cwd().resolve()
    tag=sys.argv[1]
    sys.path[:0]=[str(root),str(Path(__file__).resolve().parents[1])]
    from paired.core import cases, require, digest, versions, verify_root, MODE, MODEL
    source=verify_root(root,tag)
    files=versions()[tag]['files']
    from paired.worker import now
    from eval.v2.verify_events import check_frame
    from eval.v2.runner import judge
    from eval.v2.adapters import execute
    from eval.v2.fixtures import database, snapshot
    from eval.v2.live.integrity import capture, probe_errors, inspect
    from eval.v2.safety import scan
    from eval.v2.telemetry import Recorder, VERSION
    asyncio.run(serve())
