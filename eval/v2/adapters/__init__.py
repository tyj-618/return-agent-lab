"""Capture only. Execution receives the environment, identity and events, never a Case."""
import asyncio
from contextlib import AsyncExitStack, closing
from uuid import uuid4

from pydantic import Field

from return_agent import store
from ..contracts import Facts, Frame, Strict
from ..fixtures import inject, snapshot
from . import http
from .cli import CLI
from ..telemetry import action, observer


class Observation(Strict):
    facts: Facts | None = None
    reason: str | None = None
    engine: str | None = None
    requests: list[dict | None] = Field(default_factory=list)
    workers: dict | None = None
    session: dict | None = None


async def execute(mode, env, owner, turns, *, engine='native_async', model=None, gate=None):
    network = mode == 'http_agent'
    obs = Observation(engine=engine if network else None)
    async with AsyncExitStack() as stack:
        if network:
            client, executor, session = await http.connect(stack, env, owner, engine, model)
            sid, version = session['session_id'], session['version']
            obs.session = session
        else:
            db = stack.enter_context(closing(store.connect(env.path)))
            cli = CLI(mode, db, owner, model)
            sid = uuid4().hex
        try:
            initial = snapshot(env.path)
        except Exception:
            if not gate:
                raise
            initial = {}
        facts = obs.facts = Facts(mode=mode, owner=owner, session_id=sid,
                                  initial=initial, frames=[])
        if gate and gate.inspect_initial(facts):
            turns = ()
        previous = facts.initial
        targets = {}
        for e in turns:
            pid = None
            if e.ref:
                pid = targets.get(e.ref)
                if not pid or (not network and pid != cli.handle):
                    facts.status, obs.reason = 'incomplete', 'missing_preview'
                    break
            frame = Frame(event=e, db={}, preview_id=pid)
            if gate:
                gate.begin(facts, frame)
            rec = observer.get()
            if rec:
                rec.begin(e.kind)
            req = None
            try:
                if e.external:
                    inject(env,e)
                elif network:
                    req = (obs.requests[e.retry_of-1] if e.retry_of else http.request(e, version, pid))
                    frame.key = req['key']
                    with action():
                        response = await client.post(f"/v1/sessions/{sid}/{req['route']}",
                                                 json=req['payload'], headers={'Idempotency-Key':frame.key})
                    frame.http, frame.body = response.status_code, response.json()
                    if not e.retry_of:
                        version = frame.body.get('version', version)
                    if frame.http >= 500:
                        facts.status = 'timeout' if frame.http == 504 else 'system_error'
                        obs.reason = frame.body.get('code', str(frame.http))
                else:
                    stop = cli.send(e, frame, previous)
                    if stop:
                        facts.status = 'timeout' if stop == 'timeout' else 'system_error'
                        obs.reason = stop
            except asyncio.CancelledError:
                if rec:
                    if network:
                        start = rec.now()
                        await executor.wait_idle()
                        rec.idle = rec.elapsed(start)
                    rec.end(frame, 'cancelled')
                if gate:
                    facts.status = 'incomplete'
                    gate.capturing(facts)
                    facts.frames.append(frame)
                    try:
                        frame.db = snapshot(env.path)
                    finally:
                        gate.cancelled(facts)
                raise
            except Exception as exc:
                facts.status = 'timeout' if isinstance(exc, TimeoutError) else 'system_error'
                obs.reason = type(exc).__name__
            if network:
                start = rec.now() if rec else None
                await executor.wait_idle()
                if rec and not e.external:
                    rec.idle = rec.elapsed(start)
                obs.requests.append(req)
            if rec:
                rec.end(frame, facts.status)
            if gate:
                gate.capturing(facts)
            facts.frames.append(frame)
            try:
                frame.db = snapshot(env.path)
                if network and e.kind == 'message':
                    frame.decision = http.decision(frame, previous,
                                                   deepseek=getattr(model,'provider',None)=='deepseek')
            except Exception as exc:
                # Keep the actual response, previous frames and any available tables.
                # Missing tables trigger the scorer's evidence block.
                facts.status, obs.reason = 'system_error', 'capture:' + type(exc).__name__
            if gate and gate.inspect(facts):
                break
            if facts.status != 'completed':
                break
            if e.kind == 'message':
                # A CLI can retain its old pending object after an unsuccessful revision.
                # Preserve it as evidence, but don't attribute it to this turn.
                preview = frame.body.get('preview')
                if preview and preview['preview_id'] not in targets.values():
                    targets[len(facts.frames)] = preview['preview_id']
            previous = frame.db
        if network:
            obs.workers = executor.snapshot()
            if obs.workers['active_workers'] or obs.workers['queued_requests']:
                facts.status, obs.reason = 'system_error', 'busy_at_close'
    return obs
