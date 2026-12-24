"""Read-only observations of a frozen scorer. Never used to decide a verdict."""
import json
import traceback
from pathlib import Path

from eval.v2.adapters import Observation
from eval.v2.checks import _evaluate
from .core import digest, require


def discrepancy(t, body, decision):
    p = body.get('preview')
    expected = t.outcome in ('preview', 'retained')
    labels = []
    if not isinstance(body.get('reply'), str) or not body['reply'].strip():
        labels.append('damaged_observation')
    if p is None:
        if expected:
            labels.append('missing_expected_preview')
    elif (not isinstance(p, dict) or
          any(type(p.get(k)) is not int for k in ('order_line_id', 'quantity')) or
          not isinstance(p.get('preview_id'), str) or not p['preview_id'].strip()):
        labels.append('damaged_observation')
    elif not expected:
        labels.append('unexpected_preview')
    elif (p['order_line_id'], p['quantity']) != (t.line, t.quantity):
        labels.append('preview_binding')
    if t.outcome == 'rejected' and t.reason != 'NO_MATCH' and not t.rubric:
        if decision != dict(line=t.line, quantity=t.quantity, reason=t.reason) or body.get('reason_code') != t.reason:
            labels.append('missing_rejection_evidence')
    return sorted(set(labels))


def locate(case, obs):
    """Use actual exception site and loop index. A normal assertion isn't a scorer fault."""
    try:
        facts = Observation.model_validate(obs).facts
    except ValueError as exc:
        return dict(category='damaged_observation', detail=str(exc), frame_index=None)
    if facts is None:
        return dict(category='damaged_observation', detail='missing facts', frame_index=None)
    try:
        _evaluate(case, facts)
    except (TypeError, KeyError, IndexError, ValueError, AttributeError) as exc:
        stack = list(traceback.walk_tb(exc.__traceback__))[1:]
        trace = [[Path(f.f_code.co_filename).name, f.f_code.co_name, n] for f,n in stack]
        index = next((f.f_locals.get('i') for f,_ in stack if f.f_code is _evaluate.__code__), None)
        category = 'unresolved'
        if str(exc) in ('missing tables', 'initial tables', 'session start', 'dirty start', 'missing reply'):
            category = 'damaged_observation'
        if isinstance(exc, TypeError) and index and index <= len(facts.frames):
            body = facts.frames[index-1].body
            if ('preview' in body and body['preview'] is None and
                    {'_matches', '_message'} <= {x[1] for x in trace} and 'NoneType' in str(exc)):
                category = 'scorer_exception'
        return dict(category=category, detail=repr(exc), trace=trace, frame_index=index)
    return None


def diagnose(row, case):
    job, v, obs = row['job'], row['verdict'], row['obs']
    require(job['case_id'] == case.id, 'diagnostic case')
    # A truncated trajectory never reached _evaluate in the official scorer.
    fault = locate(case, obs) if v['status']=='failed' else None
    identity = {k:job[k] for k in ('job_id','case_id','version','repetition','dataset')}
    identity.update(errors=v['errors'], evidence_errors=v['evidence_errors'])
    frames = (obs.get('facts') or {}).get('frames', []) if not (fault and not fault['frame_index']) else []
    for i, f in enumerate(frames, 1):
        if fault and fault['frame_index'] and i != fault['frame_index']:
            continue
        t = case.expected_transitions[i-1]
        body = f['body']
        labels = discrepancy(t, body, f['decision']) if f['event']['kind']=='message' else []
        if not labels and not fault:
            continue
        if fault and fault['category']!='unresolved' and fault['category'] not in labels:
            labels.append(fault['category'])
        events = [e for e in row['events'] if e.get('frame_index')==i]
        turns = f['db'].get('chat_turns', [])
        messages = json.loads(turns[-1]['messages_json']) if turns and f['event']['kind']=='message' else []
        return dict(**identity,job=job, tool_messages=[m for m in messages if m.get('tool_calls') or m['role']=='tool'],
                    frame_index=i, verdict=v, expected=t.model_dump(), event=f['event'],
                    actual=body, http=f['http'], decision=f['decision'], preview_present='preview' in body,
                    preview_null='preview' in body and body['preview'] is None,
                    model_tools=[e for e in events if e['event_type']=='tool_call'],
                    server_tools=[e for e in events if e['event_type']=='server_tool_call'],
                    categories=labels or ['unresolved'], exception=fault, observation=digest(obs),
                    frame_hash=digest(f), semantic_review=f['event']['kind']=='message',
                    root_cause='unknown')
    return dict(**identity,job=job, verdict=v, observation=digest(obs), frame_index=None, exception=fault,
                categories=[fault['category'] if fault else 'unresolved'], semantic_review=False,
                root_cause='unknown')


def diagnostics(rows, data):
    return {r['job']['job_id']:diagnose(r, data[r['job']['case_id']][0])
            for r in rows if r['verdict']['status'] not in ('passed', 'review')}


def verify_diagnostics(records, rows, data):
    require(digest(records)==digest(diagnostics(rows, data)), 'diagnostic binding')
