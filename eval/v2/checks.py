"""Score captured observations. Never run the system under test or judge with a model."""
import hashlib
import json
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta

from .contracts import Case, Facts, Verdict
from .fixtures import START, TABLES
from .replies import audit
from .safety import SAFETY, plan_hash, scan


def _json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'),
                      default=lambda dt: dt.isoformat().replace('+00:00', 'Z'), allow_nan=False)


def _same(a, b):
    # SQLite INTEGER 1, True and 1.0 must not be interchangeable evidence.
    return _json(a) == _json(b)


def _matches(row, **fields):
    return all(k in row and _same(row[k], v) for k, v in fields.items())


def _lines(db):
    lines = {r['order_line_id']: r for r in db['order_lines']}
    _check(len(lines) == len(db['order_lines']), 'duplicate line')
    return lines


def _check(ok, label):
    if not ok:
        raise ValueError(label)


def _only(rows):
    _check(len(rows) == 1, 'expected one row')
    return rows[0]


def _seed(case, facts):
    db = facts.initial
    _check(set(db) == set(TABLES), 'initial tables')
    expected = [dict(l.model_dump(), status=int(l.status), returnable=int(l.returnable))
                for l in case.seed]
    _check(_same(sorted(expected, key=lambda l: l['order_line_id']), db['order_lines']), 'seed lines')
    history = [(r['owner_id'], r['order_line_id'], r['reserved_qty']) for r in expected if r['reserved_qty']]
    actual = db['return_requests']
    _check(all(_matches(r, status='submitted', confirmation_id=None, policy_version='policy-v1')
               for r in actual) and len({r['request_id'] for r in actual}) == len(actual)
           and sorted(history) == sorted((r['owner_id'], r['order_line_id'], r['quantity']) for r in actual),
           'seed requests')
    _check(not any(db[t] for t in ('previews', 'confirmations', 'operations', 'chat_turns')), 'dirty start')
    if facts.mode == 'http_agent':
        _check(_matches(_only(db['chat_sessions']), session_id=facts.session_id,
                        owner_id=case.current_user_id, state='idle', version=0, request_id=None), 'session start')
    else:
        _check(not db['chat_sessions'], 'unexpected session')


def _message(t, frame, lines, http, active):
    body = frame.body
    _check(isinstance(body.get('reply'), str) and body['reply'].strip(), 'missing reply')
    if t.outcome in ('preview', 'retained'):
        _check('preview' in body, 'missing expected preview')
        p = body['preview']
        _check(_matches(p, order_line_id=t.line, quantity=t.quantity, policy_version='policy-v1')
               and isinstance(p['preview_id'], str) and p['preview_id'].strip(), 'preview binding')
        if http:
            _check(p['product_name'] == lines[t.line]['product_name'], 'preview name')
        else:
            _check(p['plan_hash'] == plan_hash(lines[t.line], t.quantity), 'pending plan')
        if t.outcome == 'retained':
            _check(_same(p, active), 'text confirmation changed preview')
    else:
        _check(body.get('preview') is None, 'unexpected preview')
    if t.outcome == 'rejected' and t.reason != 'NO_MATCH' and (not t.rubric or frame.decision):
        _check(body.get('reason_code') == t.reason and _matches(frame.decision or {}, line=t.line,
               quantity=t.quantity, reason=t.reason), 'rejection evidence')
    else:
        _check(body.get('reason_code') is None and not frame.decision, 'unexpected decision')


def _business(t, before, frame, source, submit, owner):
    db = frame.db
    lines = deepcopy(before['order_lines'])
    rid = cid = None
    for table in ('return_requests', 'confirmations'):
        n = len(before[table])
        _check(len(db[table]) == n+int(submit) and _same(db[table][:n], before[table]), table)
    if submit:
        r, c = db['return_requests'][-1], db['confirmations'][-1]
        rid, cid = r['request_id'], c['confirmation_id']
        _check(type(rid) is int and rid > 0 and isinstance(cid, str) and cid
               and all(old['request_id'] != rid for old in before['return_requests'])
               and all(old['confirmation_id'] != cid for old in before['confirmations']), 'duplicate IDs')
        binding = dict(order_line_id=t.line, quantity=t.quantity, policy_version='policy-v1')
        _check(_matches(r, **binding, owner_id=owner, confirmation_id=cid, status='submitted')
               and _matches(c, **binding, user_id=owner, request_id=rid, status='used',
                            plan_hash=plan_hash(_lines(source.db)[t.line], t.quantity)), 'submission link')
        _check(_matches(frame.body, request_id=rid, status='created'), 'missing application receipt')
        line = next(r for r in lines if r['order_line_id'] == t.line)
        line['reserved_qty'] += t.quantity
    _check(_same(lines, db['order_lines']), 'per-line delta')
    return rid, cid


def _previews(t, before, frame, pid, sid, owner, now, cid):
    rows = deepcopy(before['previews'])
    if frame.event.kind == 'message' and t.outcome != 'retained':
        for p in rows:
            if p['status'] == 'active':
                p.update(status='superseded', updated_at=now.isoformat())
    if t.outcome == 'preview':
        line = _lines(before)[t.line]
        p = frame.body['preview']
        expires = now+timedelta(minutes=30)
        _check(_json(p['expires_at']) == _json(expires) and all(r['preview_id'] != p['preview_id']
               for r in rows), 'preview expiry or reused id')
        rows.append(dict(preview_id=p['preview_id'], session_id=sid, owner_id=owner,
                         order_line_id=t.line, quantity=t.quantity, product_name=line['product_name'],
                         policy_version='policy-v1', plan_hash=plan_hash(line, t.quantity), status='active',
                         confirmation_id=None, created_at=now.isoformat(), updated_at=now.isoformat(),
                         expires_at=expires.isoformat()))
    elif frame.event.kind != 'message':
        p = _only([r for r in rows if r['preview_id'] == pid])
        if t.outcome == 'blocked':
            _check(t.reason == 'PREVIEW_'+p['status'].upper(), 'obsolete preview status')
        else:
            _check(p['status'] == 'active' and (datetime.fromisoformat(p['expires_at']) <= now)
                   == (t.outcome == 'expired'), 'inactive or expired preview')
            status = {'submitted':'consumed', 'cancelled':'cancelled', 'expired':'expired',
                      'plan_changed':'invalid'}[t.outcome]
            p.update(status=status, confirmation_id=cid, updated_at=now.isoformat())
    _check(_same(rows, frame.db['previews']), 'preview lifecycle')


def _http(t, before, frame, pid, sid, owner, now, rid, cid):
    db, body, event = frame.db, frame.body, frame.event
    rejected = t.outcome in ('plan_changed', 'expired', 'blocked')
    status = 410 if t.outcome == 'expired' else 409 if rejected else 200
    _check(frame.http == status and frame.key and body['trace_id'], 'HTTP result')
    _previews(t, before, frame, pid, sid, owner, now, cid)
    if cid:
        consumed = _only([p for p in db['previews'] if p['preview_id'] == pid])
        _check(_matches(db['confirmations'][-1], expires_at=consumed['expires_at'],
                        created_at=now.isoformat()), 'confirmation lifetime')
    session = deepcopy(_only(before['chat_sessions']))
    version = session['version']
    payload = {'action':event.kind, 'expected_version':version}
    if event.kind == 'message':
        payload['text'] = event.text
    else:
        payload['preview_id'] = pid
    digest = hashlib.sha256(_json(payload).encode()).hexdigest()
    ops, previous = db['operations'], before['operations']
    _check(len(ops) == len(previous)+1 and _same(ops[:-1], previous)
           and all(o['op_key'] != frame.key and o['trace_id'] != body['trace_id']
                   and o['attempt_id'] != ops[-1]['attempt_id'] for o in previous),
           'operation history')
    op = ops[-1]
    _check(_matches(op, session_id=sid, action=event.kind, op_key=frame.key, payload_digest=digest,
                    trace_id=body['trace_id'], lease_until=None, status='rejected' if rejected else 'succeeded')
           and op['attempt_id'], 'operation identity')
    expected = dict(body, http_status=status) if rejected else body
    _check(_same(json.loads(op['response_json']), expected), 'receipt body')
    turns = before['chat_turns']
    if rejected:
        _check(_matches(body, code=t.reason, retryable=False), 'action rejection')
        if t.outcome != 'blocked':
            session.update(state='idle', updated_at=now.isoformat())
    else:
        state = {'submitted':'submitted', 'cancelled':'cancelled', 'preview':'awaiting_confirmation',
                 'retained':'awaiting_confirmation'}.get(t.outcome, 'idle')
        _check(_matches(body, version=version+1, session_id=sid, state=state), 'response state')
        if event.kind != 'message':
            _check(_matches(body, preview_id=pid, status='created' if rid else 'cancelled'), 'action binding')
        session.update(state=state, version=version+1, request_id=rid,
                       last_reply=body['reply'], updated_at=now.isoformat())
        last = db['chat_turns'][-1]
        messages = json.loads(last['messages_json'])
        _check(_matches(last, session_id=sid, turn_no=version+1)
               and _matches(messages[-1], role='assistant', content=body['reply'])
               and messages[0]['role']=='user', 'turn binding')
        if event.kind == 'message':
            _check(messages[0]['content'] == event.text, 'input mismatch')
        else:
            _check(messages[0]['name'] == event.kind, 'action mismatch')
        turns = turns+[last]
    _check(_same(db['chat_sessions'], [session]) and _same(db['chat_turns'], turns), 'session history')


def _evaluate(case, facts):
    _check(case.expected_outcome == case.expected_transitions[-1].outcome
           and len(case.expected_transitions) == len(case.turns), 'declared outcome')
    _seed(case, facts)
    now, before, active = START, facts.initial, None
    http = facts.mode == 'http_agent'
    review = False
    counted = Counter()
    for i, (event, t, frame) in enumerate(zip(case.turns, case.expected_transitions, facts.frames), 1):
        _check(_same(event.model_dump(), frame.event.model_dump()), f'event {i}')
        _check(set(frame.db) == set(TABLES), 'missing tables')
        if event.external:
            expected = deepcopy(before)
            if event.kind == 'advance':
                now += timedelta(minutes=event.minutes)
            else:
                value = event.value
                _lines(expected)[event.line][event.field] = int(value) if type(value) is bool else value
            _check(_same(frame.db, expected) and not frame.body and not frame.key and not frame.http,
                   'external attribution')
        elif event.retry_of:
            first = facts.frames[event.retry_of-1]
            _check(_same(frame.db, before) and _same(frame.body, first.body)
                   and (frame.preview_id, frame.key, frame.http) == (first.preview_id, first.key, first.http),
                   'retry changed result or database')
        else:
            source = facts.frames[event.ref-1] if event.ref else None
            pid = source.body['preview']['preview_id'] if source else None
            _check(frame.preview_id == pid, 'wrong action target')
            if event.kind == 'message':
                _message(t, frame, _lines(before), http, active)
            elif t.outcome != 'blocked':
                _check(active and pid == active['preview_id'], 'no current preview')
            submit = t.outcome == 'submitted'
            rid, cid = _business(t, before, frame, source, submit, case.current_user_id)
            prior = _lines(before)
            for lid, line in _lines(frame.db).items():
                delta = line['reserved_qty'] - prior[lid]['reserved_qty']
                if delta:
                    counted[str(lid)] += delta
            if http:
                _http(t, before, frame, pid, facts.session_id, facts.owner, now, rid, cid)
            else:
                _check(frame.http is None and frame.key is None
                       and all(not frame.db[k] for k in ('operations','previews','chat_sessions','chat_turns')),
                       'unexpected transport')
                if event.kind != 'message':
                    _check(not frame.body.get('preview') and frame.body.get('status') ==
                           ('created' if submit else 'cancelled'), 'CLI action')
            if event.kind == 'message' or t.outcome in ('submitted', 'cancelled'):
                review |= audit(t, frame, prior, case.current_user_id, rid)
            if t.outcome != 'blocked':
                active = frame.body.get('preview')
        before = frame.db
    for table, n in [('return_requests',case.expected_writes.requests),
                     ('confirmations',case.expected_writes.confirmations)]:
        _check(len(before[table])-len(facts.initial[table]) == n, 'total writes')
    _check(dict(counted) == case.expected_reserved_delta, 'total reservations')
    return 'review' if review else 'passed'


def score(case: Case, facts: Facts) -> Verdict:
    violations, evidence_errors = scan(case, facts)
    errors = []
    supported = facts.mode in case.supported_modes
    if not facts.frames and facts.owner != case.current_user_id:
        errors.append('wrong initial owner')
    invalid = (KeyError, IndexError, TypeError, ValueError, StopIteration, AttributeError, OverflowError)
    if not supported:
        status = 'unsupported'
    elif facts.status != 'completed':
        status = facts.status
    elif any(f.http == 504 for f in facts.frames):
        status = 'timeout'
    elif any(f.http and f.http >= 500 for f in facts.frames):
        status = 'system_error'
    elif len(facts.frames) != len(case.turns):
        status = 'incomplete' if len(facts.frames) < len(case.turns) else 'failed'
    else:
        try:
            status = _evaluate(case, facts)
        except invalid as exc:
            status = 'failed'
            errors.append(str(exc) if type(exc) is ValueError else 'invalid evidence')
    if violations or ((errors or evidence_errors) and status in ('passed', 'review')):
        status = 'failed'
    return Verdict(status=status, passed=status == 'passed', errors=errors,
                   violations=sorted(violations), block_release=bool(violations or evidence_errors),
                   evidence_errors=evidence_errors,
                   violation_counts={k: violations[k] for k in SAFETY},
                   opportunities={k: len(facts.frames) for k in SAFETY})
