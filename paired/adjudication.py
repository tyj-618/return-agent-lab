"""Independent, sealed second opinions. Only a specific signal can be resolved."""
from copy import deepcopy

from .core import digest, require


def ticket(record, signal):
    return dict(plan_hash=record['plan'], job_id=record['job_id'], case_hash=record['case_hash'],
                frame_index=record['frame_index'], frame_hash=record['frame'],
                observation_hash=record['observation'], reply_hash=digest(record['quote']),
                rule_id=record['rule_id'], rule_hash=record['rule_hash'],
                review_hash=digest(record), purpose=record['purpose'], signal=signal)


def decisions(items, seal):
    if not items:
        require(seal is None, 'unexpected adjudication seal')
        return {}
    require(digest(items)==seal,'adjudication seal')
    by_review = {}
    for item in items:
        key = item.get('review_hash')
        require(type(key) is str and key not in by_review, 'duplicate adjudication')
        by_review[key] = item
    return by_review


def resolve(record, signal, remaining):
    request = ticket(record,signal)
    decision = remaining.pop(request['review_hash'],None)
    if decision is None:
        return request,None
    require(set(decision)==set(request)|{'approved','outcome','source','rationale'}
            and digest({k:decision[k] for k in request})==digest(request)
            and decision['approved'] is True and decision['outcome'] in ('confirm','deny','pending')
            and all(type(decision[k]) is str and decision[k].strip() for k in ('source','rationale'))
            and decision['source'].strip()!=record['reviewer'].strip(), 'adjudication binding')
    if record['purpose']=='offline-review':
        require(not decision['source'].strip().startswith('synthetic-'),'synthetic adjudication')
    return request,deepcopy(decision)
