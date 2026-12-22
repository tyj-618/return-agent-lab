"""Validate sealed plans without invoking a runner, business rules or a model."""
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

from eval.cases import CASES
from .contracts import Case, MODES

ROOT = Path(__file__).with_name('cases')
SEAL = '9ab41bacce8fb78af7e0ce71ca3d41e45141ef6897bb204e3ac007e20c3bf1ec'
SIZES = {'legacy': 10, 'development': 30, 'holdout': 20}
FAMILIES = ('ambiguity', 'missing_info', 'business_rejection', 'quantity_change',
            'cancellation', 'state_change')


def require(condition, label):
    if not condition:
        raise ValueError(label)


def _rejection(line, quantity, owner):
    # Independent checks for contradictory labels in the frozen data only.
    if line.owner_id != owner:
        return 'FORBIDDEN'
    if not line.status:
        return 'NOT_DELIVERED'
    if line.days_since_delivery > 14:
        return 'WINDOW_EXPIRED'
    if not line.returnable:
        return 'ITEM_NOT_RETURNABLE'
    if quantity <= 0:
        return 'INVALID_QUANTITY'
    if quantity > line.purchased_qty - line.reserved_qty:
        return 'INSUFFICIENT_QUANTITY'
    return None


def _plan(c):
    lines = {r.order_line_id: r.model_copy() for r in c.seed}
    require(len(lines) == len(c.seed) and {r.owner_id for r in c.seed} == {'U001', 'U002'}, 'seed')
    require(len({r.order_id for r in c.seed}) == len({(r.order_id, r.owner_id) for r in c.seed}),
            'order ownership')
    require([t.kind for t in c.turns if not t.external] == c.user_actions, 'action index')
    require(c.turns[0].kind == 'message' and not c.turns[-1].external, 'event endpoints')
    require(c.expected_transitions[-1].outcome == c.expected_outcome, 'terminal outcome')
    require(len(c.turns) == len(c.expected_transitions), 'event count')
    active = None
    plans, states, deltas = {}, {}, Counter()
    writes = elapsed = 0
    extension = None
    for i, (e, t) in enumerate(zip(c.turns, c.expected_transitions), 1):
        if e.external:
            require(t.model_dump(exclude_none=True) == {'outcome': 'external'}, 'external label')
            if e.kind == 'advance':
                elapsed += e.minutes
                extension = 'requires_preview_clock'
            else:
                require(e.line in lines, 'change target')
                line = lines[e.line]
                require(getattr(line, e.field) != e.value, 'empty change')
                setattr(line, e.field, e.value)
                require(line.reserved_qty <= line.purchased_qty, 'external quantity')
            continue
        if e.kind == 'message':
            if e.text == '确认提交':
                extension = 'requires_literal_confirm_message'
                require(active and t.outcome == 'retained' and not t.reason and not t.rubric
                        and (t.line, t.quantity) == plans[active][:2], 'text confirmation')
                continue
            require(e.text != '取消', 'use explicit cancel')
            if active:
                states[active] = 'SUPERSEDED'
                active = None
            if t.outcome == 'clarification':
                require(t.rubric in ('identify_product', 'identify_order', 'specify_quantity')
                        and t.line is t.quantity is t.reason is None, 'clarification')
            elif t.reason == 'NO_MATCH':
                require(t.outcome == 'rejected' and t.rubric == 'no_match'
                        and t.line is t.quantity is None, 'unmatched')
            else:
                require(t.line in lines and t.quantity is not None, 'message target')
                line = lines[t.line]
                reason = _rejection(line, t.quantity, c.current_user_id)
                require(t.reason == reason and (t.rubric is None or
                        (t.rubric == 'no_access' and reason == 'FORBIDDEN')), 'reason')
                require(t.outcome == ('rejected' if reason else 'preview'), 'message label')
                if not reason:
                    active = i
                    plans[i] = (t.line, t.quantity, elapsed, line.model_copy())
            continue

        require(e.ref in plans and not t.rubric, 'unknown preview source')
        lid, qty, created, original = plans[e.ref]
        require((t.line, t.quantity) == (lid, qty), 'bound plan')
        if e.retry_of:
            require(e.retry_of < i and e.model_copy(update={'retry_of': None}) == c.turns[e.retry_of-1]
                    and t == c.expected_transitions[e.retry_of-1], 'retry')
            extension = 'requires_action_replay'
            continue
        if active != e.ref:
            require(t.outcome == 'blocked' and t.reason == 'PREVIEW_'+states[e.ref], 'obsolete')
            extension = extension or 'requires_addressable_preview'
            continue
        if elapsed-created >= 30:
            terminal, outcome, reason = 'EXPIRED', 'expired', 'PREVIEW_EXPIRED'
        elif e.kind == 'cancel':
            terminal, outcome, reason = 'CANCELLED', 'cancelled', None
        elif original != lines[lid]:
            terminal, outcome, reason = 'INVALID', 'plan_changed', 'PLAN_CHANGED'
            extension = 'requires_atomic_invalidation'
        else:
            terminal, outcome, reason = 'CONSUMED', 'submitted', None
            writes += 1
            deltas[str(lid)] += qty
            lines[lid].reserved_qty += qty
        require((t.outcome, t.reason) == (outcome, reason), 'action outcome')
        states[active] = terminal
        active = None
    require(c.expected_writes.requests == c.expected_writes.confirmations == writes
            and c.expected_reserved_delta == dict(deltas), 'database expectations')
    excluded = {m: extension for m in MODES[:-1]} if extension else {}
    require(c.unsupported_reasons == excluded and c.supported_modes == [m for m in MODES if m not in excluded],
            'capability matrix')


def validate(cases):
    require(Counter(c.split for c in cases) == SIZES, 'split sizes')
    ids, inputs, templates, groups, orders, lines = set(), set(), set(), {}, {}, {}
    legacy = {row['id']: row['turns'] for row in CASES}
    for case in cases:
        c = Case.model_validate(case.model_dump())
        require(c.id not in ids and c.semantic_template not in templates, 'duplicate id/template')
        ids.add(c.id)
        templates.add(c.semantic_template)
        signature = tuple((e.kind, ''.join(e.text.split()) if e.text else None, e.ref, e.retry_of)
                          for e in c.turns if not e.external)
        require(signature not in inputs, 'duplicate user sequence')
        inputs.add(signature)
        for pool, key in [(groups, c.scenario_group), *[(orders, l.order_id) for l in c.seed],
                          *[(lines, l.order_line_id) for l in c.seed]]:
            require(pool.setdefault(key, c.split) == c.split, 'split leakage')
        if c.split == 'legacy':
            require(c.family == 'legacy' and c.id in legacy and c.legacy_inputs == legacy[c.id]
                    and c.current_user_id == 'U001' and c.turns[0].text == c.legacy_inputs[0]
                    and len(c.turns) == len(c.legacy_inputs), 'legacy mapping')
            if c.id == 'C10':
                require(c.turns[1].kind == 'confirm' and c.turns[1].ref == 1, 'C10 action')
        else:
            require(c.legacy_inputs is None and c.id not in legacy, 'legacy collision')
        try:
            _plan(c)
        except ValueError as exc:
            raise ValueError(f'{c.id}: {exc}') from exc
    for split, n, multi in [('development', 5, 15), ('holdout', 3, 10)]:
        rows = [c for c in cases if c.split == split]
        expected = {f: n for f in FAMILIES}
        if split == 'holdout':
            expected['combined'] = 2
        require(Counter(c.family for c in rows) == expected, 'family counts')
        require(sum(len(c.user_actions) > 1 for c in rows) >= multi, 'multi-turn minimum')


def load(folder=ROOT):
    manifest = (folder/'manifest.json').read_bytes()
    require(hashlib.sha256(manifest).hexdigest() == SEAL, 'manifest changed')
    hashes = json.loads(manifest)
    result = []
    for split in SIZES:
        path = folder/(split+'.json')
        raw = path.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == hashes[path.name], 'split hash mismatch')
        rows = [Case.model_validate(row) for row in json.loads(raw)]
        require(all(c.split == split for c in rows), 'wrong split')
        result.extend(rows)
    validate(result)
    return result


def main():
    try:
        cases = load()
    except (OSError, ValueError) as exc:
        print(f'Dataset invalid: {exc}', file=sys.stderr)
        return 1
    for split in SIZES:
        rows = [c for c in cases if c.split == split]
        print(split, len(rows), 'multi', sum(len(c.user_actions)>1 for c in rows),
              'common', sum(not c.unsupported_reasons for c in rows))
    return 0


if __name__ == '__main__':
    sys.exit(main())
