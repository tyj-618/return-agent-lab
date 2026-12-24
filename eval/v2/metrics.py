"""Pure reductions over measured samples. Missing values never become zero."""
from collections import Counter
from decimal import Decimal
from math import ceil, isfinite
from statistics import mean

from .telemetry import SUBSETS, TOKENS


def distribution(values, timeouts=0):
    values = list(values)
    valid = [x for x in values if x is not None]
    if any(type(x) not in (int,float) or not isfinite(x) or x < 0 for x in valid):
        raise ValueError('invalid duration')
    valid.sort()
    n = len(valid)

    def rank(p):
        return valid[ceil(p*n)-1] if n else None

    return dict(samples=n,missing=len(values)-n,timeouts=timeouts,
                mean=mean(valid) if n else None,p50=rank(.5),p95=rank(.95))


def special_usage(call, price):
    """Only the original synthetic fixture contract assumes plain per-token rates."""
    p, c, total = (call[k] for k in TOKENS)
    cached, reasoning = (call.get(k) for k in SUBSETS)
    lower = 0
    for key, part, parent in zip(SUBSETS, (cached, reasoning), (p, c)):
        if part is not None and (type(part) is not int or part < 0
                                 or (parent is not None and part > parent)):
            raise ValueError('invalid '+key)
        lower += parent if parent is not None else (part or 0)
    if total is not None and lower > total:
        raise ValueError('contradictory partial usage')
    if cached or reasoning:
        return 'present'
    if cached == reasoning == 0:
        return 'absent'
    if (price and price['provider']=='synthetic' and call.get('event_type')=='model_attempt'
            and 'schema_version' not in call
            and not any(k in call for k in SUBSETS)):
        return 'absent'
    return 'unknown'


def usage(calls, price=None):
    totals = dict.fromkeys(TOKENS)
    complete = partial = special = 0
    subsets = Counter()
    amount = None
    if price is not None:
        for field in ('provider','model','currency','pricing_version'):
            if not isinstance(price.get(field),str) or not price[field]:
                raise ValueError('invalid pricing identity')
        unit = price['unit_tokens']
        rates = [Decimal(str(price[k])) for k in ('input_price','output_price')]
        if type(unit) is not int or unit <= 0 or any(not x.is_finite() or x < 0 for x in rates):
            raise ValueError('invalid price')
    for call in calls:
        p,c,t = (call[k] for k in TOKENS)
        for key in TOKENS:
            value = call[key]
            if value is not None:
                if type(value) is not int or value < 0:
                    raise ValueError('invalid '+key)
                totals[key] = (totals[key] or 0) + value
        state = special_usage(call, price)
        subsets[state] += 1
        if p is not None and c is not None:
            if t is not None and p+c != t:
                raise ValueError('contradictory usage')
            complete += 1
        elif any(x is not None for x in (p,c,t)):
            partial += 1
        if price is not None:
            if call['model_name'] != price['model'] or any(
                    call.get(k,price[k]) != price[k] for k in ('currency','pricing_version','provider')):
                raise ValueError('mixed price schedules')
            if state != 'absent':
                special += 1
                continue
            for count, rate in zip((p,c), rates):
                if count is not None:
                    amount = (amount or Decimal(0)) + count*rate
    n = len(calls)
    known = format(amount/unit,'f') if amount is not None else None
    full = n > 0 and complete == n
    return dict(calls=n,complete_usage_calls=complete,missing_usage_calls=n-complete,
                partial_usage_calls=partial,coverage=complete/n if n else None,
                **{'known_'+k:v for k,v in totals.items()},
                total_tokens=totals['prompt_tokens']+totals['completion_tokens'] if full else None,
                special_usage={k:subsets[k] for k in ('absent','present','unknown')},
                pricing=price,unsupported_price_calls=special,known_cost=known,
                cost=known if full and not special else None)


def performance(rows, price=None):
    counts = Counter(r['status'] for r in rows)
    supported = [r for r in rows if r['status']!='unsupported']
    samples = [(e,r['status']=='passed') for r in supported for e in r['events']]
    events = [e for e,_ in samples]
    calls = [e for e in events if e['event_type']=='model_attempt']
    tools = [e for e in events if e['event_type'] in ('tool_call','server_tool_call')]
    def source(e):
        if e['event_type']=='server_tool_call':
            return 'server'
        return 'fixed' if e['mode']=='fixed_flow' else 'model'
    stages = {key:[] for key in ('model','tool','model_tool','server_tool','agent','action','message')}
    for event, passed in samples:
        kind = event['event_type']
        if kind in ('tool_call','server_tool_call'):
            stages['tool'].append((event,passed))
            origin = source(event)
            if origin!='fixed':
                stages[origin+'_tool'].append((event,passed))
        elif kind in ('model_attempt','agent_stop'):
            stages[kind.split('_')[0]].append((event,passed))
        elif kind=='frame_finished' and event['kind'] not in ('advance','change'):
            stages['action'].append((event,passed))
            if event['mode']=='http_agent' and event['kind']=='message':
                stages['message'].append((event,passed))

    def timing(items, field='duration_ms'):
        def stats(group):
            return distribution([e[field] for e in group], sum(
                e.get('status')=='timeout' or e.get('outcome') in ('deadline','model_timeout')
                or e.get('stop_reason')=='timeout' for e in group))
        return dict(all=stats([x for x,_ in items]), passed=stats([x for x,ok in items if ok]))

    timing_stats = {'case':timing([(r,r['status']=='passed') for r in supported])}
    for key, items in stages.items():
        timing_stats[key] = timing(items)
        if key=='message':
            for field in ('queue_ms','worker_ms','wait_idle_ms'):
                timing_stats[field] = timing(items,field)
    return dict(planned=len(rows),supported=len(supported),passed=counts['passed'],counts=dict(counts),
                pass_rate=counts['passed']/len(supported) if supported else None,
                retries=sum(e['attempt_index']>1 for e in calls),usage=usage(calls,price),
                outcomes=dict(Counter(e['outcome'] for e in calls)),
                tool_sources=dict(Counter(map(source,tools))),
                tools=dict(Counter(e['name'] for e in tools)),
                tool_outcomes=dict(Counter(e['outcome'] for e in tools)),
                sequences=dict(Counter(' → '.join(e['name'] for e in r['events']
                                                  if e['event_type'] in ('tool_call','server_tool_call')) or '—' for r in supported)),
                **timing_stats)


def database(facts):
    def state(db):
        return dict(requests=len(db['return_requests']), confirmations=len(db['confirmations']),
                    reserved={str(l['order_line_id']): l['reserved_qty'] for l in db['order_lines']})

    initial = before = state(facts.initial)
    actions = []
    net = Counter()
    for i,frame in enumerate(facts.frames,1):
        if not {'order_lines','return_requests','confirmations'} <= frame.db.keys():
            return dict(initial=initial,changes=actions,final=None,agent=None)
        after = state(frame.db)
        if before['reserved'].keys()!=after['reserved'].keys():
            return dict(initial=initial,changes=actions,final=None,agent=None)
        change = {k:after[k]-before[k] for k in ('requests','confirmations')}
        delta = {k:v-before['reserved'][k] for k,v in after['reserved'].items()
                 if v!=before['reserved'][k]}
        event = frame.event
        if not event.external:
            net.update(change)
            net.update(delta)
        actions.append(dict(frame=i,external=event.model_dump(exclude_none=True) if event.external else None,
                            reserved=delta,**change))
        before = after
    return dict(initial=initial,changes=actions,final=before,
                agent=dict(requests=net['requests'],confirmations=net['confirmations'],
                           reserved={k:v for k,v in net.items() if k.isdigit() and v}))


def case_row(case, mode, obs, verdict, events):
    facts = obs.facts
    frames = facts.frames if facts else []
    body = next((f.body for f in reversed(frames) if not f.event.external),{})
    if facts and facts.initial.get('chat_sessions'):
        sessions = (frames[-1].db if frames else facts.initial).get('chat_sessions')
        terminal = sessions[0]['state'] if sessions else None
    else:
        terminal = body.get('status') or body.get('reason_code') or (
            'preview' if body.get('preview') else body.get('kind'))
    return dict(case_id=case.id,mode=mode,split=case.split,terminal=terminal,reason=obs.reason,
                frames=len(frames),expected_frames=len(case.turns),database=database(facts) if facts else None,
                stops=[e['stop_reason'] for e in events if e['event_type']=='agent_stop'],
                tools=[e['name'] for e in events if e['event_type'] in ('tool_call','server_tool_call')],
                duration_ms=events[-1]['duration_ms'] if events else None,
                usage=usage([e for e in events if e['event_type']=='model_attempt']),
                **verdict.model_dump())
