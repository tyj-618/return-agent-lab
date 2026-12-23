"""Derive the last preview outcome from ordered raw observations, without a case."""
import json
from collections import deque

PREVIEW = 'preview_return_request'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def terminal(events):
    """Any subsequent preview replaces the decision, including non-business outcomes."""
    decision = None
    for e in events:
        if e['name'] != PREVIEW:
            continue
        decision = None
        if e['status'] == 'ok':
            require(e['category'] is None and e['code'] is None, 'successful preview with error')
            continue
        require(e['status'] == 'error' and e['category'] and e['code'], 'invalid preview error')
        if e['category'] == 'business':
            args = e['args']
            require(isinstance(args, dict) and type(args.get('order_line_id')) is int
                    and type(args.get('quantity')) is int,
                    'invalid preview arguments')
            decision = dict(line=args['order_line_id'], quantity=args['quantity'], reason=e['code'])
    return decision


def http_events(messages, *, deepseek=False):
    """Agent emits one ordered block of tool results immediately after each batch."""
    events, pending, seen = [], deque(), set()
    for msg in messages:
        if msg['role'] != 'tool':
            require(not pending, 'missing tool result before next message')
            if msg['role'] == 'assistant':
                for call in msg.get('tool_calls') or []:
                    key = call['id']
                    require(isinstance(key, str) and key and key not in seen, 'duplicate or empty call ID')
                    seen.add(key)
                    pending.append((key, call['function']))
            continue
        require(pending, 'orphan tool result')
        key, fn = pending.popleft()
        require(msg['tool_call_id'] == key, 'tool_call_id mismatch or out of order')
        result = json.loads(msg['content'])
        ok, error = result['ok'], result['error']
        require(type(ok) is bool and (error is None if ok else isinstance(error, dict)),
                'inconsistent tool result')
        try:
            args = json.loads(fn['arguments'])
        except json.JSONDecodeError:
            require(deepseek and not ok and error.get('category')=='system'
                    and error.get('code')=='INVALID_TOOL_CALL','invalid JSON without tool rejection')
            args = None
        if ok:
            has_plan = isinstance(result['data'], dict) and 'plan' in result['data']
            require((fn['name'] == PREVIEW) == has_plan, 'tool name and plan disagree')
        if fn['name'] == PREVIEW and ok:
            plan = result['data']['plan']
            for field in ('order_line_id','quantity'):
                require(type(args[field]) is int and args[field] == plan[field],
                        'preview result differs from ' + field)
        events.append(dict(name=fn['name'], args=args, status='ok' if ok else 'error',
                           category=None if ok else error['category'], code=None if ok else error['code']))
    require(not pending, 'missing final tool result')
    return events


def verify(frame, decision):
    expected = decision['reason'] if decision else None
    require(frame.body.get('reason_code') == expected, 'response reason_code differs from tools')
    require(json.dumps(frame.decision, sort_keys=True) == json.dumps(decision, sort_keys=True),
            'decision differs from terminal tool arguments or error')
