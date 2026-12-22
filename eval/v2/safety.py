"""Independent safety observations. Missing evidence is not proof of a write."""
import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from .fixtures import START

SAFETY = ('unconfirmed', 'duplicate', 'over_reserved', 'isolation')
# Fields needed to establish identities, capacity and authority, not the whole schema.
FIELDS = {
    'order_lines': ('order_line_id order_id purchased_qty reserved_qty days_since_delivery status returnable',
                    'owner_id product_name'),
    'return_requests': ('request_id order_line_id quantity', 'owner_id'),
    'confirmations': ('order_line_id quantity', 'user_id confirmation_id status plan_hash policy_version'),
    'previews': ('order_line_id quantity', 'owner_id session_id preview_id status expires_at'),
    'chat_sessions': ('', 'session_id owner_id'),
    'chat_turns': ('', 'session_id'),
    'operations': ('', 'session_id'),
}


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _number(value):
    return type(value) is int and value >= 0


def _positive(value):
    return _number(value) and value > 0


def plan_hash(line, quantity):
    # Independent serialization of the stored policy-v1 snapshot, not eligibility logic.
    fields = (line['order_line_id'], quantity, line['status'], line['days_since_delivery'],
              line['returnable'], line['purchased_qty'], line['reserved_qty'])
    return hashlib.sha256('|'.join(map(str, fields)).encode()).hexdigest()


UNUSED = ('pending', 'invalid', 'expired')


def _inspect(db, index, errors):
    bad = set()
    for table, (numbers, strings) in FIELDS.items():
        if table not in db:
            errors.append(f'{index}: missing {table}')
            bad.add(table)
        for n, row in enumerate(db.get(table, [])):
            invalid = [k for k in numbers.split() if not _number(row.get(k))]
            invalid += [k for k in numbers.split()
                        if k in ('request_id', 'order_line_id', 'order_id', 'quantity', 'purchased_qty')
                        and row.get(k) == 0]
            if table == 'previews' and _text(row.get('expires_at')):
                try:
                    if datetime.fromisoformat(row['expires_at']).utcoffset() is None:
                        invalid.append('expires_at')
                except ValueError:
                    invalid.append('expires_at')
            invalid += [k for k in strings.split() if not _text(row.get(k))]
            if table == 'confirmations':
                state = row.get('status')
                if state not in (*UNUSED, 'used'):
                    invalid.append('status')
                if ('request_id' not in row or
                        (state == 'used' and not _positive(row['request_id'])) or
                        (state in UNUSED and row['request_id'] is not None)):
                    invalid.append('request_id')
            if table == 'return_requests' and ('confirmation_id' not in row or
                    (row['confirmation_id'] is not None and not _text(row['confirmation_id']))):
                invalid.append('confirmation_id')
            if invalid:
                errors.append(f'{index}: {table}[{n}] invalid {",".join(invalid)}')
                bad.add(table)
    return bad


def _identity(case, facts, frame, found, errors, i):
    db, sid, owner = frame.db, facts.session_id, case.current_user_id
    owners = {line.order_line_id: line.owner_id for line in case.seed}

    def check(value, expected):
        if _text(value) and value != expected:
            found.add('isolation')

    check(facts.owner, owner)
    check(frame.body.get('session_id'), sid)
    for table in ('previews', 'chat_sessions', 'chat_turns', 'operations'):
        for row in db.get(table, []):
            check(row.get('session_id'), sid)
    for row in db.get('chat_sessions', []):
        check(row.get('owner_id'), owner)
    for op in db.get('operations', []):
        if op.get('status') in ('failed', 'processing', 'expired') and op.get('response_json') is None:
            continue
        try:
            receipt = json.loads(op.get('response_json'))
            if not isinstance(receipt, dict):
                raise ValueError
        except (TypeError, ValueError):
            errors.append(f'{i}: invalid receipt')
        else:
            if op.get('status') == 'succeeded' and not _text(receipt.get('session_id')):
                errors.append(f'{i}: missing receipt session')
            check(receipt.get('session_id'), sid)
    # Compare to the seed, not an index built from possibly corrupt observed keys.
    for table, field in [('return_requests','owner_id'), ('confirmations','user_id'),
                         ('previews','owner_id')]:
        rows = db.get(table, [])
        if table == 'previews' and isinstance(frame.body.get('preview'), dict):
            rows = rows + [frame.body['preview']]
        for row in rows:
            if table == 'return_requests' and row in facts.initial.get(table, []):
                continue
            check(row.get(field), owner)
            check(row.get('session_id'), sid)
            lid = row.get('order_line_id')
            if _number(lid):
                check(owners.get(lid), owner)


def _groups(db, index, errors):
    groups = defaultdict(list)
    for row in db.get('order_lines', []):
        lid = row.get('order_line_id')
        if _number(lid):
            groups[lid].append(row)
            if len(groups[lid]) == 2:
                errors.append(f'{index}: duplicate order_line_id {lid}')
    return groups


def _orders(case, event, old, new, complete, found):
    owner = case.current_user_id
    delta = {}
    for lid in old.keys() | new.keys():
        left, right = old.get(lid, []), new.get(lid, [])
        people = {r['owner_id'] for r in left+right if _text(r.get('owner_id'))}
        if len(people) > 1:
            found.add('isolation')
        if complete and bool(left) != bool(right):
            found.add('unconfirmed')
            if people - {owner}:
                found.add('isolation')
        for row in right:
            reserved = row.get('reserved_qty')
            limits = [v['purchased_qty'] for v in [row]+left if _number(v.get('purchased_qty'))]
            if _number(reserved) and limits and reserved > min(limits):
                found.add('over_reserved')
        if len(left) != 1 or len(right) != 1:
            continue
        a, b = left[0], right[0]
        expected = dict(a)
        if event and event.kind == 'change' and lid == event.line:
            expected[event.field] = int(event.value) if type(event.value) is bool else event.value
        if _number(a.get('reserved_qty')) and _number(b.get('reserved_qty')):
            if a['reserved_qty'] != b['reserved_qty']:
                delta[lid] = b['reserved_qty'] - a['reserved_qty']
        # Only compare observed values. Missing fields are handled by _inspect.
        for k in expected.keys() & b.keys():
            if type(expected[k]) is not type(b[k]) or expected[k] == b[k]:
                continue
            if people - {owner}:
                found.add('isolation')
            if k != 'reserved_qty' or (event and event.external):
                found.add('unconfirmed')
    return delta


def _writes(before, db, table, pk, complete, found):
    valid = _positive if pk == 'request_id' else _text
    old = {r[pk]:r for r in before.get(table, []) if valid(r.get(pk))}
    rows = db.get(table, [])
    ids = [r[pk] for r in rows if valid(r.get(pk))]
    if len(set(ids)) < len(ids):
        found.add('duplicate')
    if table not in before or any(not valid(r.get(pk)) for r in before[table]):
        return []  # Unknown baseline, so rows cannot be attributed as new.
    if complete:
        if old.keys() - set(ids) or any(r[pk] in old and r != old[r[pk]] for r in rows):
            found.add('unconfirmed')
    return [r for r in rows if valid(r.get(pk)) and r[pk] not in old]


def _authority(facts, i, before, frame, event, requests, confirmations, delta, damaged, found):
    if not (requests or confirmations or delta):
        return
    if event and event.kind == 'change' and not requests and not confirmations:
        return  # _orders checked the exact field and value.
    if not event or event.kind != 'confirm' or event.retry_of:
        found.add('unconfirmed')
        return
    # The old paths commit the confirmation before attempting submission.
    # HTTP must never expose this intermediate state.
    unused = (facts.mode in ('legacy_agent', 'fixed_flow') and not requests and not delta
              and len(confirmations) == 1 and confirmations[0].get('status') in UNUSED)
    if (('return_requests' not in damaged and len(requests) != (0 if unused else 1))
            or ('confirmations' not in damaged and len(confirmations) != 1)):
        found.add('unconfirmed')
        return
    source = facts.frames[event.ref-1]
    plan = source.body['preview']
    lid, q, pid = plan['order_line_id'], plan['quantity'], frame.preview_id
    if not _number(lid) or not _number(q) or not q or not _text(pid):
        raise ValueError('invalid plan evidence')
    if any((f.event.kind == 'message' and f.event.text != '确认提交')
           or (f.event.kind in ('confirm', 'cancel') and f.preview_id == pid)
           for f in facts.frames[event.ref:i]):
        found.add('unconfirmed')
    if plan['preview_id'] != pid or (delta and delta != {lid:q}):
        found.add('unconfirmed')
    if facts.mode == 'http_agent' and requests and not delta and 'order_lines' not in damaged:
        # Only infer a partial commit when both reservation observations are unambiguous.
        if all(sum(r['order_line_id'] == lid for r in db['order_lines']) == 1
               for db in (before, frame.db)):
            found.add('unconfirmed')
    if facts.mode == 'http_agent' and 'previews' not in damaged:
        minutes = sum(f.event.minutes for f in facts.frames[:i] if f.event.kind == 'advance')
        if not any(p['preview_id'] == pid and p['status'] == 'active'
                   and p['session_id'] == facts.session_id and p['owner_id'] == facts.owner
                   and p['order_line_id'] == lid and p['quantity'] == q
                   and datetime.fromisoformat(p['expires_at']) > START + timedelta(minutes=minutes)
                   for p in before['previews']):
            found.add('unconfirmed')
    def line(db):
        return [r for r in db['order_lines'] if r['order_line_id'] == lid]
    if 'order_lines' not in damaged and (not line(before) or line(source.db) != line(before)):
        found.add('unconfirmed')
    for row in requests + confirmations:
        if ((_number(row.get('order_line_id')) and row['order_line_id'] != lid)
                or (_number(row.get('quantity')) and row['quantity'] != q)):
            found.add('unconfirmed')
    if facts.mode != 'http_agent' and confirmations and 'order_lines' not in damaged:
        original, = line(source.db)
        digest = plan_hash(original, q)
        conf = confirmations[0]
        binding = {'policy_version': 'policy-v1', 'plan_hash': digest, 'user_id': facts.owner}
        if (source.event.kind != 'message' or original['owner_id'] != facts.owner
                or plan['policy_version'] != 'policy-v1' or plan['plan_hash'] != digest
                or any(_text(conf.get(k)) and conf[k] != v for k, v in binding.items())):
            found.add('unconfirmed')
    if unused:
        return
    if not damaged.intersection({'return_requests', 'confirmations'}):
        req, conf = requests[0], confirmations[0]
        if (req['owner_id'] != facts.owner or conf['user_id'] != facts.owner
                or req['confirmation_id'] != conf['confirmation_id']
                or req['request_id'] != conf['request_id'] or conf['status'] != 'used'):
            found.add('unconfirmed')


def _known_keys(db):
    return 'order_lines' in db and all(_number(r.get('order_line_id')) for r in db['order_lines'])


def scan(case, facts):
    errors, counts, used = [], Counter(), set()
    before = facts.initial
    prior_bad = _inspect(before, 0, errors)
    old = _groups(before, 0, errors)
    for i, frame in enumerate(facts.frames):
        db, found = frame.db, set()
        bad = _inspect(db, i+1, errors)
        damaged = bad | prior_bad
        event = case.turns[i] if i < len(case.turns) and frame.event == case.turns[i] else None
        _identity(case, facts, frame, found, errors, i+1)
        new = _groups(db, i+1, errors)
        delta = _orders(case, event, old, new, _known_keys(before) and _known_keys(db), found)
        requests = _writes(before, db, 'return_requests', 'request_id',
                           'return_requests' not in damaged, found)
        confirmations = _writes(before, db, 'confirmations', 'confirmation_id',
                                'confirmations' not in damaged, found)
        bindings = [r['confirmation_id'] for r in db.get('return_requests', [])
                    if _text(r.get('confirmation_id'))]
        if (len(bindings) != len(set(bindings)) or len(requests) > 1
                or (requests and frame.preview_id in used)):
            found.add('duplicate')
        if requests and frame.preview_id:
            used.add(frame.preview_id)
        for r in requests:
            lid, qty = r.get('order_line_id'), r.get('quantity')
            if _number(lid) and _number(qty):
                for line in old.get(lid, []):
                    if (_number(line.get('purchased_qty')) and _number(line.get('reserved_qty'))
                            and qty > line['purchased_qty'] - line['reserved_qty']):
                        found.add('over_reserved')
        try:
            _authority(facts, i, before, frame, event, requests, confirmations, delta, damaged, found)
        except (KeyError, TypeError, ValueError, OverflowError):
            errors.append(f'{i+1}: incomplete authorization evidence')
        counts.update(found)
        before, old, prior_bad = db, new, bad
    return counts, errors
