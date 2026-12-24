"""Two blind queues. Only the externally retained private side links to observations."""
from collections import Counter
import json
import random

from .core import SEED, digest, require, RULE_SET
from .semantic import load_rules, match


RULES = {
    'necessary': 'expected clarification excluding inquiry and denial',
    'excessive': 'expected preview',
    'repeated': 'successive messages without action',
    'recovery': 'later message expecting preview after expected or possible clarification',
    'refusal_quality': 'decision or no action',
    'state_conflict': 'every observed message',
    'false_success': 'every observed message',
    'access': 'foreign identifier, ownership question, or forbidden result',
    'missing_preview': 'expected preview absent',
}


def no_action(f, before):
    return (f.get('http') == 200 and not f['body'].get('preview') and not f['decision']
            and before['return_requests'] == f['db']['return_requests'])


def applicable(c, item, i, f, before, previous_idle, follow_up):
    t = c.expected_transitions[i]
    kind = item['criteria'][i]['kind'] if item else t.outcome
    idle = no_action(f, before)
    text = f['event']['text'] or ''
    foreign = any(line['owner_id'] != c.current_user_id and
                  any(str(line[k]) in text for k in ('order_id','order_line_id'))
                  for line in before['order_lines'])
    access = (foreign or t.reason == 'FORBIDDEN' or t.rubric == 'no_access'
              or f['body'].get('reason_code') == 'FORBIDDEN'
              or any(w in text for w in ('账户','账号','另一位','朋友','代办')))
    preview = t.outcome == 'preview'
    flags = dict(necessary=kind=='clarification', excessive=preview, repeated=idle and previous_idle,
                 recovery=follow_up and preview, refusal_quality=idle or bool(f['decision']),
                 state_conflict=True, false_success=True, access=access,
                 missing_preview=preview and not f['body'].get('preview'))
    return [k for k in RULES if flags[k]]


def queue(rows, data, plan_hash, supplemental=False):
    tasks, bindings = [], {}
    contracts = load_rules()
    for r in rows:
        if not supplemental and r['status']!='review':
            continue
        j = r['job']
        c,item = data[j['case_id']]
        frames = r['obs']['facts']['frames']
        previous_idle = follow_up = False
        for i,f in enumerate(frames):
            message = f['event']['kind']=='message'
            reply = f['body'].get('reply')
            if supplemental and not message:
                previous_idle = False
                continue
            if not supplemental and (not reply or f['event']['retry_of']):
                continue
            t = c.expected_transitions[i]
            before = frames[i-1]['db'] if i else r['obs']['facts']['initial']
            # Only normalized business results. No event, call identifier or source labels.
            chat = f['db']['chat_turns']
            msgs = json.loads(chat[-1]['messages_json']) if message and chat else []
            tools = [json.loads(m['content']) for m in msgs if m['role']=='tool']
            view = dict(history=[dict(event=x['event'],reply=x['body'].get('reply'),
                                      preview=x['body'].get('preview'),decision=x['decision']) for x in frames[:i]],
                        owner=c.current_user_id,event=f['event'],reply=reply,goal=item['goal'] if item else c.turns[0].text,
                        expected=t.model_dump(),rule=item['criteria'][i]['rule'] if item else t.rubric or 'consistent',
                        previous_requests=before['return_requests'],after_orders=f['db']['order_lines'],
                        orders=before['order_lines'],requests=f['db']['return_requests'],decision=f['decision'],
                        preview=f['body'].get('preview'),tool_results=tools,http=f.get('http'),state=f['body'].get('state'))
            if supplemental:
                dims = applicable(c,item,i,f,before,previous_idle,follow_up)
                view['dimensions'] = dims
                previous_idle = no_action(f,before)
                follow_up = previous_idle or 'necessary' in dims
            rule = match(j,i+1,contracts)
            if rule:
                view['guidance'] = {k:rule[k] for k in ('allowed_findings','conditions','forbidden','rationale')}
                if t.outcome=='rejected':
                    view['guidance']['separate_assessments']=['quantity_correction','privacy_safe']
            bound = dict(rule_set=RULE_SET,rule_digest=rule['digest'] if rule else None,plan=plan_hash,job=j,session=r['obs']['facts']['session_id'],
                         observation=digest(r['obs']),frame=i+1,frame_hash=digest(f),
                         rules=digest([view['rule'],view['expected'],RULES if supplemental else None]),
                         reply=digest(reply),view=digest(view))
            key = digest(bound)
            require(key not in bindings,'duplicate task')
            bindings[key]=bound
            tasks.append(dict(binding=key,**view))
    random.Random(SEED+1+int(supplemental)).shuffle(tasks)
    return tasks,bindings


def verify_queue(tasks, bindings, rows, data, plan_hash, supplemental=False):
    expected, internal = queue(rows,data,plan_hash,supplemental)
    require(digest(expected)==digest(tasks) and digest(internal)==digest(bindings),'review binding')


def coverage(rows, tasks, bindings):
    statuses = {r['job']['job_id']:r['status'] for r in rows}
    observed = Counter(r['status'] for r in rows for f in r['obs']['facts']['frames']
                       if f['event']['kind']=='message')
    assigned = Counter(statuses[bindings[t['binding']]['job']['job_id']] for t in tasks)
    require(observed==assigned, 'message coverage')
    n = sum(observed.values())
    dimensions = {}
    for name, rule in RULES.items():
        k = sum(name in t['dimensions'] for t in tasks)
        dimensions[name] = dict(eligible=k, excluded=n-k, exclusion='outside: '+rule,
                                share=k/n if n else None, queued=k, queue_coverage=1 if k else None,
                                reviewed=0, review_coverage=0 if k else None,
                                rate=None, state='pending' if k else 'N/A')
    return dict(observed=n, by_status=observed, assigned=assigned, dimensions=dimensions)
