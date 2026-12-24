"""Validate the offline event grammar independently of the generated tables."""
import json
import re
from collections import deque
from datetime import datetime
from math import fsum, isclose

from return_agent import preview_grounding
from return_agent.tools import FORBIDDEN_MESSAGE
from return_agent.agent import (MAX_CONSECUTIVE_TOOL_ERRORS, MAX_LLM_RETRIES,
                                MAX_TOOL_CALLS, MAX_TURNS)

from .adapters.evidence import http_events, require, terminal, verify
from .metrics import distribution
from .telemetry import LEGACY_VERSION, VERSION, fingerprint, wire_hash, TOKENS, SUBSETS, outcome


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


FIELDS['server_tool_call'] = FIELDS['tool_call']+' source arguments_hash result_hash'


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
    extra = []
    if work and work[-1]['event_type']=='server_tool_call':
        extra = [work[-1]['duration_ms']]
        work = work[:-1]
    if work and work[-1]['event_type']=='agent_stop':
        agent = work[-1]['duration_ms']
        contains(agent, [e['duration_ms'] for e in work[:-1]], 'agent')
        if worker is not None:
            contains(worker, [agent,*extra], 'worker')
        elif last['mode']=='legacy_agent':
            contains(action, [agent], 'CLI action')
    # A timed-out client may return before the worker. Response parsing can also
    # leave an unmeasured gap before wait_idle. Both intervals fit in the case.
    return max(action + (last['wait_idle_ms'] or 0), queue + (worker or 0))


def supplier(config):
    return getattr(config,'provider',None)=='deepseek'


def tool_events(work):
    return [e for e in work if e['event_type'] in ('tool_call','server_tool_call')]


def check_http_turn(messages, work, deepseek, version):
    """Pair both tool origins in wire order, but only model batches with attempts."""
    raw = http_events(messages,deepseek=deepseek)
    events = tool_events(work)
    results = [m for m in messages if m['role']=='tool']
    require([m['tool_call_id'] for m in results]==[e['tool_call_id'] for e in events], 'HTTP tool IDs')
    batches, calls = [], []
    for i,m in enumerate(messages):
        server = 'source' in m
        if server:
            require(version==VERSION and m['source']=='server' and
                    (m['role'],i-len(messages)) in (('assistant',-3),('tool',-2)), 'dispatch source')
        if m['role']!='assistant':
            continue
        batch = m.get('tool_calls') or []
        if server:
            require(m.get('name')=='server_authorization' and m.get('content') is None
                    and len(batch)==1 and messages[-1]['role']=='assistant', 'server dispatch')
        else:
            require(m.get('name')!='server_authorization','missing dispatch source')
            batches.append([t['id'] for t in batch])
        for call in batch:
            require(('source' in call)==server and (not server or call['source']=='server'),'call source')
            calls.append((server,call))
    require(batches==[e['tool_ids'] for e in work if e['event_type']=='model_attempt'
                      and e['outcome']=='success'], 'model turns')
    for (server,call),result,event in zip(calls,results,events,strict=True):
        require(server==('source' in result)==(event['event_type']=='server_tool_call'),'tool source')
        if version==VERSION:
            fn = call['function']
            require(event.get('source')==('server' if server else 'model')
                    and event.get('arguments_hash')==wire_hash(call)
                    and event.get('result_hash')==fingerprint(json.loads(result['content'])), 'tool binding')
            if server:
                require(call.get('type')=='function' and fn['name']=='preview_return_request'
                        and event['code']=='FORBIDDEN','server decision')
    return raw


def check_server(work, frame, failed):
    server = work[-1]
    require(len(work)>=3 and work[-2]['event_type']=='agent_stop'
            and work[-2]['stop_reason']=='final_answer' and server['step']==work[-2]['step']
            and server['mode']=='http_agent' and server.get('source')=='server'
            and server['schema_version']==VERSION and server['name']=='preview_return_request'
            and isinstance(server['tool_call_id'],str)
            and re.fullmatch('server-[0-9a-f]{32}',server['tool_call_id']), 'server protocol')
    require(all(e['event_type']!='server_tool_call' and (e['event_type']!='tool_call' or
                (e['name']!='preview_return_request' and e['category']!='system'
                 and e['tool_call_id']!=server['tool_call_id'])) for e in work[:-1]), 'duplicate authorization')
    require(distribution([server['duration_ms']])['samples']==1,'server duration')
    for key in ('arguments_hash','result_hash'):
        require(isinstance(server.get(key),str) and re.fullmatch('[0-9a-f]{64}',server[key]), 'server hash')
    # Independently reconstruct the literal target even if both audit rows and
    # their digest have been edited together. Never consult case expectations.
    turns = frame.db.get('chat_turns', [])
    if frame.http==200:
        turns = turns[:-1]
    prior = [m for t in turns[-1:] for m in json.loads(t['messages_json'])]
    prior.append(dict(role='user', content=frame.event.text))
    target = preview_grounding.explicit_return(preview_grounding.user_turns(prior))
    require(target is not None, 'unbound authorization')
    args = json.dumps(dict(order_line_id=target[0], quantity=target[1]))
    require(server['arguments_hash']==fingerprint([server['tool_call_id'],server['name'],args]),
            'authorization target')
    code, category, error = server['code'],server['category'],server['exception']
    if error is not None:
        require(failed and isinstance(error,str) and error and code is category is None
                and server['outcome']=='system_error' and server['result_hash']==fingerprint(None),
                'server exception')
    elif category=='system':
        require(failed and code in ('TIMEOUT','STORE_UNAVAILABLE') and server['outcome']=='system_error',
                'server storage')
    else:
        require((category,code,server['outcome'])==('business','FORBIDDEN','rejected'),
                'server rejection')
        expected = dict(ok=False,data=None,error=dict(category='business',code='FORBIDDEN',
                                                     message=FORBIDDEN_MESSAGE))
        require(server['result_hash']==fingerprint(expected),'authorization result')
        if frame.http==200:
            require(not failed and frame.body.get('reply')==FORBIDDEN_MESSAGE
                    and frame.body.get('reason_code')=='FORBIDDEN'
                    and frame.body.get('preview') is None,'server response')
        else:
            require((failed or frame.http==409) and frame.decision is None
                    and not frame.body.get('reason_code'), 'unpublished authorization')


def check_protocol(work, start, failed, *, mock=None, frame=None):
    if work[-1]['event_type']=='server_tool_call':
        require(frame is not None and frame.event.kind=='message' and not frame.event.retry_of,
                'server frame')
        check_server(work,frame,failed)
        work = work[:-1]
    require(work and work[-1]['event_type']=='agent_stop','unexpected agent')
    stop = work[-1]
    step = start
    previous = None
    pending = deque()
    tools = consecutive = 0
    for item in work[:-1]:
        if item['event_type']=='tool_call':
            require(previous and previous['outcome']=='success' and pending
                    and pending.popleft()==item['tool_call_id'] and item['step']==step, 'unbound tool')
            if item['mode']=='http_agent' and item['schema_version']==VERSION:
                pos = len(previous['tool_ids'])-len(pending)-1
                require(item.get('source')=='model' and item.get('arguments_hash')==
                        previous['tool_hashes'][pos], 'model tool binding')
            tools += 1
            require(tools<=MAX_TOOL_CALLS, 'tool budget')
            consecutive = consecutive+1 if item['category']=='system' else 0
            continue
        require(item['event_type']=='model_attempt' and not pending, 'attempt order')
        index = item['attempt_index']
        ids = item['tool_ids']
        require(type(index) is int and 1<=index<=MAX_LLM_RETRIES+1 and isinstance(ids,list)
                and all(isinstance(k,str) and k for k in ids) and len(set(ids))==len(ids), 'attempt fields')
        if item['mode']=='http_agent' and item['schema_version']==VERSION and (item['outcome']=='success' or 'tool_hashes' in item):
            hashes = item.get('tool_hashes')
            require(isinstance(hashes,list) and len(hashes)==len(ids)
                    and all(isinstance(h,str) and re.fullmatch('[a-f0-9]{64}',h) for h in hashes),
                    'attempt tool hashes')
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
    version = first['schema_version']
    require(version in (VERSION,LEGACY_VERSION) and all(
        all(e[k]==first[k] for k in ('schema_version','frame_index','run_id','case_id'))
        and e['mode']==mode and e['event_index']==first['event_index']+i for i,e in enumerate(block)),
        'frame identity')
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
    if network and version==VERSION:
        require(last.get('server_spans')==[fingerprint(e) for e in work
                if e['event_type']=='server_tool_call'], 'server span coverage')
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
        if frame.event.text=='确认提交':
            # The HTTP service handles this message locally without an agent.
            require(not work and messages==[
                dict(role='user',content=frame.event.text),
                dict(role='assistant',content='请使用独立的确认操作。本条消息未提交申请。')
            ], 'local service turn')
            raw = []
        else:
            raw = check_http_turn(messages,work,supplier(mock),version)
        if version==VERSION and (frame.body.get('reason_code')=='FORBIDDEN' or
                                 any(e['event_type']=='server_tool_call' for e in work)):
            verify(frame,terminal(raw))
    tools = tool_events(work)
    if any(e['event_type']=='server_tool_call' for e in work):
        require(message and version==VERSION and work[-1]['event_type']=='server_tool_call'
                and frame.event.text!='确认提交', 'server placement')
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
            require(b['exception'] is None and all(a[k]==b[k] for k in ('name','category','code'))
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
    require(enters or failed,'unexpected agent')
    check_protocol(work, start, failed, mock=mock, frame=frame)


def validate(path, meta, rows):
    require(meta['schema_version']==VERSION,'source schema')
    lines = path.read_text(encoding='utf8').splitlines()
    return check_streams(map(json.loads,lines),meta,rows)


def check_streams(events, meta, rows, *, mock=None, missing_chat=False, missing_cli=False):
    streams = {(c.id,m):[] for c,m,_,_ in rows}
    version = meta['schema_version']
    require(version in (VERSION,LEGACY_VERSION) and meta['observation_errors']==0,'incomplete telemetry')
    server_ids = set()
    for e in events:
        kind = e['event_type']
        require(kind in FIELDS and (kind!='server_tool_call' or version==VERSION),'event type')
        fields = COMMON.union(FIELDS[kind].split())
        if version==VERSION and e['mode']=='http_agent':
            if kind=='frame_finished':
                fields.add('server_spans')
            if kind=='model_attempt':
                fields.add('tool_hashes')
            if kind=='tool_call':
                fields.update(('source','arguments_hash','result_hash'))
        require(set(e)==fields,'event fields')
        require(type(e['event_index']) is int and type(e['frame_index']) is int,'event indices')
        if kind=='tool_call' and version==VERSION and e['mode']=='http_agent':
            require(e['source']=='model' and all(isinstance(e[k],str) and re.fullmatch(
                '[0-9a-f]{64}',e[k]) for k in ('arguments_hash','result_hash')), 'model origin')
        if 'duration_ms' in e:
            distribution([e['duration_ms']])
        if kind=='tool_call':
            require(e['name'] in ('query_orders','get_return_policy','preview_return_request',
                                  'submit_return_request') or (
                    supplier(mock) and e['outcome']=='forbidden' and e['category']=='system'
                    and e['code']=='INVALID_TOOL_CALL'),'unknown offline tool')
        if kind=='server_tool_call':
            key = e['tool_call_id']
            require(isinstance(key,str) and key not in server_ids,'duplicate server execution')
            server_ids.add(key)
        if kind=='agent_stop':
            require(e['duration_ms'] is not None,'missing agent duration')
        key = e['case_id'],e['mode']
        require(key in streams and e['event_index']==len(streams[key])+1
                and e['run_id']==meta['run_id'] and e['schema_version']==version,'event identity')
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
            require(pos-start>=2 and seq[pos-1]['event_type']=='frame_finished','missing frame')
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
