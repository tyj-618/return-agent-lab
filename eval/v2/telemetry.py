"""Per-combination measurements. No prompts, arguments, user IDs or exception text."""
import asyncio
import hashlib
import inspect
import json
import time
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace

from return_agent.llm import usage_fields
from return_agent.trace import observer

LEGACY_VERSION = 'r09a.2'
VERSION = 'r10b.1'


def fingerprint(value):
    # Bind the exact wire arguments or the complete JSON result without logging either.
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def call_hash(call):
    return fingerprint([call.get('id'), call.get('name'), call.get('arguments_raw') or '{}'])


def wire_hash(call):
    fn = call['function']
    return fingerprint([call['id'], fn['name'], fn['arguments']])


SUBSETS = ('cached_tokens', 'reasoning_tokens')
TOKENS = ('prompt_tokens', 'completion_tokens', 'total_tokens')


def outcome(category, code):
    if not code:
        return 'success'
    if code == 'INVALID_TOOL_CALL':
        return 'invalid'
    return 'rejected' if category == 'business' else 'system_error'


def exception(exc):
    if isinstance(exc, asyncio.CancelledError):
        return 'cancelled'
    if isinstance(exc, TimeoutError) or type(getattr(exc, '__context__', None)).__name__ == 'APITimeoutError':
        return 'model_timeout'
    return 'error'


class Recorder:
    def __init__(self, run_id, case_id, mode, *, clock=time.monotonic, sink=None):
        self.identity = dict(schema_version=VERSION, run_id=run_id, case_id=case_id, mode=mode)
        self.clock, self.sink = clock, sink
        self.events, self.errors = [], []
        self.index = 0
        self.executor_outcome = None
        self.trace = self.agent = None

    def __enter__(self):
        self.token = observer.set(self)
        self.emit('case_started')
        self.start = self.now()
        return self

    def __exit__(self, *args):
        observer.reset(self.token)
        self.emit('case_finished', duration_ms=self.elapsed(self.start), errors=list(self.errors))

    def now(self):
        try:
            return self.clock()
        except (Exception, asyncio.CancelledError):
            self.errors.append('timer')
            return None

    def elapsed(self, start):
        end = self.now()
        return None if start is None or end is None else (end-start)*1000

    def emit(self, kind_, **fields):
        event = dict(**self.identity, frame_index=self.index, event_index=len(self.events)+1,
                     trace_id=self.trace, timestamp=datetime.now(timezone.utc).isoformat(),
                     event_type=kind_, **fields)
        self.events.append(event)
        if self.sink:
            try:
                self.sink(deepcopy(event))
            except (Exception, asyncio.CancelledError):
                self.errors.append('sink')

    def begin(self, kind):
        self.index += 1
        self.executor_outcome = None
        self.trace = self.queue = self.worker = self.duration = self.idle = None
        self.emit('frame_started', kind=kind)
        self.offset = len(self.events)-1

    def executor(self, e):
        if e['phase'] == 'request':
            self.executor_outcome = e['outcome']
            self.trace = e['trace_id']
            self.queue = e['queue_wait_ms']
        if e['phase'] == 'worker':
            self.worker = e['worker_execution_ms']

    def end(self, frame, status):
        self.trace = self.trace or frame.body.get('trace_id')
        for event in self.events[self.offset:]:
            event['trace_id'] = self.trace
            if (self.executor_outcome=='MODEL_TIMEOUT' and event['event_type']=='model_attempt'
                    and event['outcome']=='cancelled'):
                event['outcome'] = 'deadline'
        # Preserve the observation even when publication rolls back and no
        # chat_turns record exists. A digest is a consistency check, not a signature.
        extra = {}
        if self.identity['mode']=='http_agent':
            extra['server_spans'] = [fingerprint(e) for e in self.events[self.offset:]
                                     if e['event_type']=='server_tool_call']
        self.emit('frame_finished', **extra, kind=frame.event.kind, duration_ms=self.duration,
                  queue_ms=self.queue, worker_ms=self.worker, wait_idle_ms=self.idle,
                  http=frame.http, status=status, executor_outcome=self.executor_outcome)
        self.trace = self.agent = None

    @contextmanager
    def span(self, kind, agent=None, call=None):
        if kind == 'agent':
            self.agent = agent
            self.trace = getattr(agent.tracer, 'run_id', None)
            self.step = None
        data = SimpleNamespace(result=None)
        error = None
        start = self.now()
        try:
            yield data
        except (Exception, asyncio.CancelledError) as exc:
            error = exc
            raise
        finally:
            duration = self.elapsed(start)
            try:
                self.record(kind, call, data.result, error, duration)
            except (Exception, asyncio.CancelledError):
                self.errors.append(kind)

    def record(self, kind, call, result, error, duration):
        agent = self.agent
        fields = dict(duration_ms=duration, step=agent._step,
                      exception=type(error).__name__ if error else None)
        state = exception(error) if error else 'success'
        if kind == 'agent':
            reason = result['stop_reason'] if result else state
            if isinstance(error,TimeoutError) or getattr(error,"code",None)=="MODEL_TIMEOUT":
                reason = 'timeout'
            self.emit('agent_stop', stop_reason=reason, **fields)
        elif kind in ('tool', 'server_tool'):
            server = kind == 'server_tool'
            value = result if server or not result else result[0]
            detail = (value or {}).get('error') or {}
            if self.identity['mode'] == 'http_agent':
                fields.update(source='server' if server else 'model',
                              arguments_hash=wire_hash(call) if server else call_hash(call),
                              result_hash=fingerprint(value))
            code = detail.get('code')
            category = detail.get('category')
            status = 'system_error' if error else outcome(category,code)
            name = call['function']['name'] if server else call.get('name')
            if name not in agent.allowed_tools:
                status = 'forbidden'
            self.emit('server_tool_call' if server else 'tool_call', name=name, tool_call_id=call.get('id'),
                      outcome=status, category=category, code=code, **fields)
        else:
            self.attempt = self.attempt+1 if self.step == agent._step else 1
            self.step = agent._step
            response = result or {}
            usage = usage_fields(response.get('usage'))
            if agent.control and agent.control.remaining() <= 0 and state != 'cancelled':
                state = 'deadline'
            if self.identity['mode'] == 'http_agent':
                fields['tool_hashes'] = [call_hash(t) for t in response.get('tool_calls') or []]
            self.emit('model_attempt', attempt_index=self.attempt, outcome=state,
                      model_name=call, finish_reason=response.get('finish_reason'),
                      tool_ids=[t.get('id') for t in response.get('tool_calls') or []],
                      **{k:usage.get(k) for k in TOKENS + SUBSETS}, **fields)


def instrument(model):
    """Wrap the actual chat method, after the final scheduler budget check."""
    rec = observer.get()
    if rec is None:
        return model
    name = getattr(model,'model',None)
    if type(model).__module__ == 'eval.v2.offline_model':
        name = 'offline_rules_v1'

    def sync(*args, **kwargs):
        with rec.span('model', call=name) as span:
            span.result = model.chat(*args, **kwargs)
            return span.result

    async def native(*args, **kwargs):
        with rec.span('model', call=name) as span:
            span.result = await model.chat(*args, **kwargs)
            return span.result

    return SimpleNamespace(model=getattr(model,'model',None),
                           chat=native if inspect.iscoroutinefunction(model.chat) else sync)


@contextmanager
def action():
    rec = observer.get()
    start = rec.now() if rec else None
    try:
        yield
    finally:
        if rec:
            rec.duration = rec.elapsed(start)
