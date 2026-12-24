"""Private JSON-lines worker. Start with -I -B from one sealed source root."""
import asyncio
import json
import socket
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace


def deny(*args, **kwargs):
    raise RuntimeError('offline only')


def now():
    return datetime.now(timezone.utc).isoformat()


def loaded():
    paths = {}
    for name, module in list(sys.modules.items()):
        if name.split('.')[0] in ('return_agent', 'eval'):
            p = Path(module.__file__).resolve()
            relative = str(p.relative_to(ROOT))
            require(digest(p.read_bytes()) == FILES[relative], 'module identity')
            paths[name] = relative
    return paths


class Script:
    model = MODEL_NAME = 'scripted-http-v1'
    agent_max_retries = 0

    def __init__(self, pool, job):
        self.pool, self.job, self.calls = pool, job, []

    async def chat(self, messages, tools, timeout=None):
        job = self.job
        # The script sees only the public conversation and tool schemas.
        body = dict(messages=messages, tools=tools, model='deepseek-flash', max_tokens=512,
                    thinking={'type':'disabled'}, stream=False, temperature=0)
        count = envelope(body)
        if count > 10000:
            raise Stopped('input_limit')
        hold = str(quote(adjusted(SimpleNamespace(input_safety_factor=1.5), count), 512))
        key = job['job_id'] + '/' + str(len(self.calls)+1)
        binding = digest([job, body])
        def move(state, amount=None):
            self.pool.move(key,job['index'],job['shard'],state,hold,amount,binding)
        move('reserved')
        move('sent')
        begin = time.monotonic_ns()
        result = decide(messages,tools,timeout)
        # Simulate a text-only model response when a lookup did not list the target.
        if messages[-1]['role']=='tool' and result.get('tool_calls'):
            target = result['tool_calls'][0]['arguments'].get('order_line_id')
            data = json.loads(messages[-1]['content']).get('data')
            if target and isinstance(data,list) and not any(r['order_line_id']==target for r in data):
                result = dict(text='无法处理该订单，请核对信息。')
        usage = dict(prompt_tokens=256, completion_tokens=32, total_tokens=288,
                     prompt_cache_hit_tokens=128, prompt_cache_miss_tokens=128, cached_tokens=128)
        result.update(usage=usage, finish_reason='tool_calls' if result.get('tool_calls') else 'stop')
        duration = (time.monotonic_ns()-begin)/1e6
        amount = str(cost(normalize(usage),'peak'))
        move('settled',amount)
        self.calls.append(dict(key=key, binding=binding, usage=usage, cost=amount,
                               reserve=hold, estimate=count, script_ms=duration))
        return result


async def one(pool, job, case):
    require(job['version']==TAG and job['source']==digest(FILES), 'foreign worker')
    script = Script(pool,job)
    with database(case) as env:
        db_id = digest(str(env.path))
        started = now()
        with Recorder(job['job_id'],case.id,MODE) as rec:
            obs = await execute(MODE,env,case.current_user_id,case.turns,model=script)
        ended = now()
    meta = dict(schema_version=VERSION, run_id=job['job_id'], observation_errors=len(rec.errors),
                collection_ms=rec.events[-1]['duration_ms'])
    verdict = judge(case,MODE,obs)
    check_streams(rec.events,meta,[(case,MODE,obs,verdict)],mock=script)
    return dict(job=job, db_id=db_id, started=started, ended=ended, modules=loaded(),
                calls=script.calls, obs=obs.model_dump(), events=rec.events, meta=meta)


async def serve():
    data = cases()
    with Pool(DB,Limits(requests=4000,shard_requests=4000),IDENTITY,history=HISTORY) as pool:
        for line in sys.stdin:
            job = json.loads(line)
            try:
                row = await one(pool,job,data[job['case_id']][0])
            except Stopped as exc:
                row = dict(stop=str(exc))
            print(json.dumps(row,ensure_ascii=False,allow_nan=False),flush=True)


if __name__ == '__main__':
    ROOT = Path.cwd().resolve()
    TAG, DB, IDENTITY = sys.argv[1:]
    socket.socket.connect = socket.create_connection = deny
    sys.path[:0] = [str(ROOT),str(Path(__file__).resolve().parent)]
    from core import MODE, HISTORY, versions, verify_root, digest, require, cases
    verify_root(ROOT, TAG)
    FILES = versions()[TAG]['files']
    from eval.v2.adapters import execute
    from eval.v2.fixtures import database
    from eval.v2.live.budget import adjusted, envelope
    from eval.v2.live.deepseek_price import quote, cost, normalize
    from eval.v2.live.shared import Pool, Limits, Stopped
    from eval.v2.offline_model import decide
    from eval.v2.runner import judge
    from eval.v2.telemetry import Recorder, VERSION
    from eval.v2.verify_events import check_streams
    asyncio.run(serve())
