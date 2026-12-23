"""Validate the offline event grammar independently of the generated tables."""
import json
from collections import deque
from datetime import datetime
from math import fsum, isclose

from return_agent.agent import (MAX_CONSECUTIVE_TOOL_ERRORS, MAX_LLM_RETRIES,
                                MAX_TOOL_CALLS, MAX_TURNS)

from .adapters.evidence import http_events, require
from .metrics import distribution
from .telemetry import VERSION, TOKENS, SUBSETS, outcome


COMMON = set('schema_version run_id case_id mode event_index frame_index trace_id timestamp event_type'.split())
FIELDS = {
    'case_started':'',
    'case_finished':'duration_ms errors',
    'frame_started':'kind',
    'frame_finished':'kind duration_ms queue_ms worker_ms wait_idle_ms http status executor_outcome',
    'model_attempt':'duration_ms step exception attempt_index outcome model_name finish_reason tool_ids '
                    'prompt_tokens completion_tokens total_tokens cached_tokens reasoning_tokens',
    'tool_call':'duration_ms step exception tool_call_id name outcome category code',
    'agent_stop':'duration_ms step exception stop_reason',
}


def contains(parent, parts, label):
    """Only compare monotonic intervals known to be sequential and enclosed."""
    total = fsum(parts)
    require(total <= parent or isclose(total, parent, abs_tol=1e-6, rel_tol=1e-12),
            'duration exceeds ' + label)


def frame_time(work, last):
    if last['duration_ms'] is None:
        return 0
    action = last['duration_ms']
    queue = last['queue_ms'] or 0
    worker = last['worker_ms']
    contains(action, [queue], 'action queue')
    if worker is not None and last['executor_outcome']=='success':
        contains(action, [queue, worker], 'completed action')
    if work and work[-1]['event_type']=='agent_stop':
        agent = work[-1]['duration_ms']
        contains(agent, [e['duration_ms'] for e in work[:-1]], 'agent')
        if worker is not None:
            contains(worker, [agent], 'worker')
        elif last['mode']=='legacy_agent':
            contains(action, [agent], 'CLI action')
    # A timed-out client may return before the worker. Response parsing can also
    # leave an unmeasured gap before wait_idle. Both intervals fit in the case.
    return max(action + (last['wait_idle_ms'] or 0), queue + (worker or 0))


def supplier(config):
    return getattr(config,'provider',None)=='deepseek'


def check_protocol(work, start, failed, *, mock=None):
    stop = work[-1]
    step = start
    previous = None
    pending = deque()
    tools = consecutive = 0
    for item in work[:-1]:
        if item['event_type']=='tool_call':
            require(previous and previous['outcome']=='success' and pending
                    and pending.popleft()==item['tool_call_id'] and item['step']==step, 'unbound tool')
            tools += 1
            require(tools<=MAX_TOOL_CALLS, 'tool budget')
            consecutive = consecutive+1 if item['category']=='system' else 0
            continue
        require(item['event_type']=='model_attempt' and not pending, 'attempt order')
        index = item['attempt_index']
        ids = item['tool_ids']
        require(type(index) is int and 1<=index<=MAX_LLM_RETRIES+1 and isinstance(ids,list)
                and all(isinstance(k,str) and k for k in ids) and len(set(ids))==len(ids), 'attempt fields')
        if mock is None:
            require(item['finish_reason'] is None and item['model_name']=='offline_rules_v1'
                    and all(item[k] is None for k in TOKENS+SUBSETS), 'offline model provenance')
        elif supplier(mock):
            require(item['model_name']==mock.model and index==1 and
                    (item['finish_reason'] is None or isinstance(item['finish_reason'],str)
                     and 0<len(item['finish_reason'])<=160),'DeepSeek attempt provenance')
        else:
            require(item['model_name']==mock.model and index<=mock.agent_max_retries+1
                    and item['finish_reason'] in (None,'tool_calls','stop','length','content_filter'),
                    'mock attempt provenance')
        state, exc = item['outcome'], item['exception']
        require(exc is None or isinstance(exc,str) and exc, 'attempt exception')
        require(item['duration_ms'] is not None and (
            (state=='success' and exc is None) or state=='deadline'
            or (state=='error' and exc not in (None,'CancelledError','TimeoutError'))
            or (state=='model_timeout' and exc in ('TimeoutError','LLMError'))
            or (state=='cancelled' and exc=='CancelledError')), 'attempt outcome')
        require(not ids or exc is None, 'failed attempt proposed tools')
        if index==1:
            require(not previous or previous['outcome']=='success' and previous['tool_ids'],
                    'invalid next step')
            step += 1
            require(step-start<=MAX_TURNS and tools<MAX_TOOL_CALLS
                    and consecutive<MAX_CONSECUTIVE_TOOL_ERRORS, 'step budget')
        else:
            require(previous and previous['exception']=='LLMError'
                    and previous['outcome'] in ('error','model_timeout')
                    and index==previous['attempt_index']+1, 'attempt retry')
        require(item['step']==step, 'model step')
        if state=='success':
            pending.extend(ids)
        previous = item

    reason, exc = stop['stop_reason'],stop['exception']
    # _step increments before context building, even if chat never starts.
    next_unstarted = (not previous or previous['outcome']=='success'
                      and previous['tool_ids'] and not pending)
    allowed = {step} if previous else set()
    if next_unstarted and reason in ('timeout','error','cancelled'):
        allowed.add(step+1)
    require(stop['step'] in allowed, 'stop step')
    state = previous and previous['outcome']
    if reason=='final_answer':
        require(exc is None and state=='success' and not previous['tool_ids'], 'invalid final answer')
        return
    require(failed, 'unexpected stop')
    if state in ('error','model_timeout','deadline','cancelled'):
        cause = previous['exception']
        if state=='cancelled':
            require(reason=='cancelled', 'cancelled attempt stop')
        elif state=='deadline':
            require(reason=='timeout' or (cause=='CancelledError' and reason=='cancelled'),
                    'deadline stop')
        elif cause=='LLMError':
            # Context construction or a budget check can interrupt the next retry.
            require(reason in ('llm_error','timeout') or
                    (previous['attempt_index']<=MAX_LLM_RETRIES and reason=='error'
                     and (exc in ('ContextBudgetExceeded','ContextProtocolError')
                          or mock is not None and exc=='BudgetStop')), 'retry stop')
        elif state=='model_timeout':
            require(reason=='timeout', 'model timeout stop')
        else:
            require((reason=='error' and exc==cause) or
                    (reason=='timeout' and exc in ('TimeoutError','ServiceError')), 'attempt stop')
    if reason=='llm_error':
        require(exc is None and previous and previous['exception']=='LLMError'
                and state in ('error','model_timeout'), 'llm stop')
    elif reason in ('max_turns','max_tool_calls','tool_errors'):
        reached = {'max_turns':step-start==MAX_TURNS, 'max_tool_calls':tools==MAX_TOOL_CALLS,
                   'tool_errors':consecutive>=MAX_CONSECUTIVE_TOOL_ERRORS}
        require(reached[reason] and state=='success' and previous['tool_ids'] and exc is None,
                'budget stop')
    elif reason=='timeout':
        require(exc in (None,'TimeoutError','ServiceError') and state!='cancelled', 'timeout stop')
    elif reason=='cancelled':
        require(exc=='CancelledError', 'cancel stop')
    else:
        require(reason=='error' and isinstance(exc,str) and exc not in ('','CancelledError','TimeoutError'),
                'exception stop')


def check_frame(mode, frame, block, start=0, *, mock=None, missing_chat=False, missing_cli=False):
    first, *work, last = block
    kind = frame.event.kind
    require(first['event_type']=='frame_started' and last['event_type']=='frame_finished'
            and first['kind']==last['kind']==kind and frame.http==last['http'], 'frame boundaries')
    require(all(e['trace_id']==frame.body.get('trace_id') for e in block),'trace mismatch')
    require((last['duration_ms'] is None)==frame.event.external,'action timing')
    network = mode=='http_agent'
    message = network and kind=='message'
    for field in ('queue_ms','worker_ms','wait_idle_ms'):
        distribution([last[field]])
        if field!='wait_idle_ms' and not message:
            require(last[field] is None,'unexpected executor timing')
    for e in work:
        if mode=='fixed_flow':
            require(e['step'] is None, 'fixed step')
        else:
            require(type(e['step']) is int and e['step']>0, 'invalid step')
    if frame.http is not None:
        expected = 'timeout' if frame.http==504 else 'system_error' if frame.http>=500 else 'completed'
        require(last['status']==expected,'frame status')
    if frame.event.external or (network and not message):
        require(not work,'unexpected action events')
        return
    raw = None if missing_cli and not network else frame.body.get('events')
    failed = last['status'] in ('timeout','system_error','cancelled')
    if message and frame.http==200:
        require(last['queue_ms'] is not None and last['worker_ms'] is not None
                and last['executor_outcome']=='success' and last['wait_idle_ms'] is not None,'missing worker')
    if message and frame.http==200 and not missing_chat:
        messages = json.loads(frame.db['chat_turns'][-1]['messages_json'])
        raw = http_events(messages,deepseek=supplier(mock))
        ids = [m['tool_call_id'] for m in messages if m['role']=='tool']
        require(ids==[e['tool_call_id'] for e in work if e['event_type']=='tool_call'],'HTTP tool IDs')
    tools = [e for e in work if e['event_type']=='tool_call']
    if raw is not None:
        require(len(raw)==len(tools),'tool count')
        for a,b in zip(raw,tools):
            expected = outcome(a['category'],a['code'])
            if supplier(mock) and a['name'] not in (
                    'query_orders','get_return_policy','preview_return_request','submit_return_request'):
                require(a['code']=='INVALID_TOOL_CALL' and a['category']=='system','unknown tool accepted')
                expected = 'forbidden'
            if mock and network and a['code']=='INVALID_TOOL_CALL' and a['name']=='submit_return_request':
                expected = 'forbidden'
            require(all(a[k]==b[k] for k in ('name','category','code'))
                    and b['outcome']==expected, 'tool result')
    for tool in tools:
        require((tool['duration_ms'] is None)==(mode=='fixed_flow'),'tool duration')
    if mode=='fixed_flow':
        require(work==tools,'fixed model')
        return
    enters = (message and frame.event.text!='确认提交') or (
        not network and frame.body.get('kind') in ('chat','confirm_created'))
    if not work:
        require(not enters or failed,'missing agent')
        return
    require((enters or failed) and work[-1]['event_type']=='agent_stop','unexpected agent')
    check_protocol(work, start, failed, mock=mock)
    if not failed and message and not missing_chat:
        batches = [[t['id'] for t in msg.get('tool_calls') or []]
                   for msg in messages if msg['role']=='assistant']
        require(batches==[e['tool_ids'] for e in work if e['event_type']=='model_attempt'
                          and e['outcome']=='success'],'model turns')


def validate(path, meta, rows):
    lines = path.read_text(encoding='utf8').splitlines()
    return check_streams(map(json.loads,lines),meta,rows)


def check_streams(events, meta, rows, *, mock=None, missing_chat=False, missing_cli=False):
    streams = {(c.id,m):[] for c,m,_,_ in rows}
    require(meta['schema_version']==VERSION and meta['observation_errors']==0,'incomplete telemetry')
    for e in events:
        kind = e['event_type']
        require(kind in FIELDS and set(e)==COMMON.union(FIELDS[kind].split()),'event fields')
        require(type(e['event_index']) is int and type(e['frame_index']) is int,'event indices')
        if 'duration_ms' in e:
            distribution([e['duration_ms']])
        if kind=='tool_call':
            require(e['name'] in ('query_orders','get_return_policy','preview_return_request',
                                  'submit_return_request') or (
                    supplier(mock) and e['outcome']=='forbidden' and e['category']=='system'
                    and e['code']=='INVALID_TOOL_CALL'),'unknown offline tool')
        if kind=='agent_stop':
            require(e['duration_ms'] is not None,'missing agent duration')
        key = e['case_id'],e['mode']
        require(key in streams and e['event_index']==len(streams[key])+1
                and e['run_id']==meta['run_id'] and e['schema_version']==VERSION,'event identity')
        require(datetime.fromisoformat(e['timestamp']).tzinfo is not None,'timestamp')
        streams[key].append(e)
    cases = []
    for c,m,o,v in rows:
        seq = streams[c.id,m]
        if v.status=='unsupported':
            require(not seq,'unsupported events')
            continue
        frames = o.facts.frames if o.facts else []
        require(len(seq)>=2 and seq[0]['event_type']=='case_started' and seq[0]['frame_index']==0
                and seq[-1]['event_type']=='case_finished' and not seq[-1]['errors']
                and seq[-1]['frame_index']==len(frames) and seq[-1]['duration_ms'] is not None
                and seq[0]['trace_id'] is seq[-1]['trace_id'] is None,'case boundaries')
        pos = 1
        step = 0
        spans = []
        for i,frame in enumerate(frames,1):
            start = pos
            while pos<len(seq)-1 and seq[pos]['frame_index']==i:
                pos += 1
            require(pos-start>=2,'missing frame')
            if o.facts.status in ('completed','incomplete') or i<len(frames):
                require(seq[pos-1]['status']=='completed','inconsistent frame status')
            block = seq[start:pos]
            check_frame(m,frame,block,step,mock=mock,missing_chat=missing_chat and i==len(frames),
                        missing_cli=missing_cli and i==len(frames))
            spans.append(frame_time(block[1:-1],block[-1]))
            if m=='legacy_agent' and block[-2]['event_type']=='agent_stop':
                step = block[-2]['step']
        require(pos==len(seq)-1,'unexpected events')
        contains(seq[-1]['duration_ms'], spans, 'case')
        cases.append(seq[-1]['duration_ms'])
    contains(meta['collection_ms'], cases, 'matrix')
    return streams
