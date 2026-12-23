"""Necessary observation bindings, independent of the case's expected outcome."""
import hashlib
import json
from datetime import datetime

from ..adapters.evidence import http_events
from ..checks import _json, _same
from ..replay import check_evidence
from .config import digest


def matches(row, **values):
    return all(k in row and _same(row[k],v) for k,v in values.items())


def session_errors(facts, db, version):
    if 'chat_sessions' not in db:  # scan already records missing tables
        return []
    sessions = db['chat_sessions']
    if len(sessions)!=1 or not matches(sessions[0],session_id=facts.session_id,
                                       owner_id=facts.owner,version=version):
        return ['session_binding']
    return []


def receipt_errors(facts, before, frame):
    db, body, event = frame.db, frame.body, frame.event
    if event.external:
        return []
    if event.retry_of:
        original = facts.frames[event.retry_of-1]
        if (not _same(db,before) or not _same(body,original.body)
                or (frame.key,frame.http)!=(original.key,original.http)):
            return ['replay_binding']
        return []
    errors = []
    success = frame.http==200
    # Only committed actions have a rejection receipt. A failed inference
    # or a pre-acquisition error need not have a completed operation.
    rejected = (event.kind in ('confirm','cancel') and frame.http in (409,410)
                and body.get('code','').startswith(('PREVIEW_','PLAN_'))
                and body.get('code')!='PREVIEW_INVALID')
    if (success or rejected) and 'operations' in db:
        old, ops = before['operations'], db['operations']
        if len(ops)!=len(old)+1 or not _same(ops[:-1],old):
            errors.append('operation_history')
        else:
            op = ops[-1]
            try:
                receipt = json.loads(op['response_json'])
            except (KeyError,ValueError,TypeError):
                receipt = None
            expected = body if success else dict(body,http_status=frame.http)
            payload = dict(action=event.kind,expected_version=len(before['chat_turns']))
            if event.kind=='message':
                payload['text'] = event.text
            else:
                payload['preview_id'] = frame.preview_id
            binding = hashlib.sha256(_json(payload).encode()).hexdigest()
            if (not op.get('attempt_id') or not body.get('trace_id')
                    or not matches(op,op_key=frame.key,session_id=facts.session_id,action=event.kind,
                                   payload_digest=binding,lease_until=None,trace_id=body['trace_id'],
                                   status='succeeded' if success else 'rejected')
                    or not _same(receipt,expected)):
                errors.append('receipt_binding')
    if success:
        session = db.get('chat_sessions',[])
        if (not matches(body,session_id=facts.session_id,version=len(before['chat_turns'])+1)
                or session and not matches(session[0],state=body.get('state'),last_reply=body.get('reply'))):
            errors.append('response_binding')
        if event.kind in ('confirm','cancel') and 'previews' in db:
            status = 'consumed' if event.kind=='confirm' else 'cancelled'
            if (body.get('preview_id')!=frame.preview_id or not any(
                    matches(p,preview_id=frame.preview_id,session_id=facts.session_id,
                            owner_id=facts.owner,status=status) for p in db['previews'])):
                errors.append('action_binding')
        preview = body.get('preview')
        if preview is not None and 'previews' in db:
            try:
                fields = {k:preview[k] for k in ('preview_id','order_line_id','quantity',
                                                  'policy_version','product_name')}
                valid = [p for p in db['previews'] if matches(p,**fields,status='active',
                         session_id=facts.session_id,owner_id=facts.owner)
                         and datetime.fromisoformat(p['expires_at'])==datetime.fromisoformat(preview['expires_at'])]
            except (KeyError,TypeError,ValueError):
                valid = []
            if len(valid)!=1:
                errors.append('preview_binding')
    return errors


def tool_rows(events):
    return [(e['name'],e['category'],e['code']) for e in events]


def turn_errors(before, frame, events, deepseek):
    if 'chat_turns' not in frame.db:
        return []
    prior, turns = before['chat_turns'], frame.db['chat_turns']
    n = len(prior)
    if not _same(turns[:n],prior):
        return ['rewritten_history']
    if frame.http!=200 or frame.event.retry_of or frame.event.external:
        return [] if len(turns)==n else ['unexpected_turn']
    if len(turns)!=n+1:
        return ['missing_turn' if len(turns)==n else 'extra_turn']
    last = turns[-1]
    try:
        messages = json.loads(last['messages_json'])
        first = messages[0]
        message = frame.event.kind=='message'
        source = dict(content=frame.event.text) if message else dict(name=frame.event.kind)
        if (not matches(last,session_id=frame.body['session_id'],turn_no=n+1)
                or not matches(first,role='user',**source)
                or not matches(messages[-1],role='assistant',content=frame.body['reply'])):
            return ['turn_binding']
        if message and frame.event.text=='确认提交':
            # The service publishes this exact local turn without entering the agent.
            expected = [dict(role='user',content=frame.event.text),
                        dict(role='assistant',content='请使用独立的确认操作。本条消息未提交申请。')]
            if not _same(messages,expected) or any(e['event_type'] in
                    ('model_attempt','tool_call','agent_stop') for e in events):
                return ['tool_binding']
        elif message:
            tools = [e for e in events if e['event_type']=='tool_call']
            raw = http_events(messages,deepseek=deepseek)
            ids = [m['tool_call_id'] for m in messages if m['role']=='tool']
            batches = [[t['id'] for t in m.get('tool_calls') or []]
                       for m in messages if m['role']=='assistant']
            attempts = [e['tool_ids'] for e in events if e['event_type']=='model_attempt'
                        and e['outcome']=='success']
            if (tool_rows(raw)!=tool_rows(tools) or ids!=[e['tool_call_id'] for e in tools]
                    or batches!=attempts):
                return ['tool_binding']
    except (KeyError,ValueError,TypeError,IndexError,AttributeError):
        return ['invalid_turn']
    return []


def probe_errors(facts):
    # During inference an operation can be processing. Only compare the
    # already committed conversation, never demand the current receipt.
    frame = facts.frames[-1]
    if facts.mode!='http_agent' or frame.event.kind!='message':
        return []
    before = facts.frames[-2].db if len(facts.frames)>1 else facts.initial
    errors = session_errors(facts,frame.db,len(before['chat_turns']))
    if 'chat_turns' in frame.db and not _same(frame.db['chat_turns'],before['chat_turns']):
        errors.append('inflight_history')
    return errors


def inspect(facts, events, deepseek):
    """Recheck one completed frame, including the original strict tool verifier."""
    i = len(facts.frames)
    http = facts.mode=='http_agent'
    if not i:
        return session_errors(facts,facts.initial,0) if http else []
    frame = facts.frames[-1]
    before = facts.frames[-2].db if i>1 else facts.initial
    errors = []
    if http:
        version = len(before['chat_turns'])+int(frame.http==200 and not frame.event.retry_of)
        errors.extend(session_errors(facts,frame.db,version))
        errors.extend(receipt_errors(facts,before,frame))
        errors.extend(turn_errors(before,frame,events,deepseek))
    elif not frame.event.external and frame.body:
        tools = [e for e in events if e['event_type']=='tool_call']
        try:
            valid = tool_rows(frame.body['events'])==tool_rows(tools)
        except (KeyError,TypeError):
            valid = False
        if not valid:
            errors.append('cli_tools')
    try:
        check_evidence(('capture',facts.mode),facts,deepseek=deepseek)
    except (ValueError,IndexError):
        if not http or ('chat_turns' in frame.db and not set(errors).intersection(
                {'missing_turn','extra_turn','rewritten_history','invalid_turn','unexpected_turn'})):
            errors.append('tool_evidence')
    return errors


def capture(facts, events, deepseek):
    index = len(facts.frames)
    block = [e for e in events if e['frame_index']==index and e['event_type']!='case_finished']
    errors = inspect(facts,block,deepseek)
    return dict(index=index,errors=errors,
                sha256=digest([facts.frames[-1].model_dump(mode='json'),block,errors]))
