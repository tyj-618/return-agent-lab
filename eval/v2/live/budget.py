"""Shared admission and balance with source-specific reservation bounds."""
from decimal import Decimal, ROUND_CEILING
import json

from ..metrics import usage
from ..telemetry import TOKENS, SUBSETS


class BudgetStop(Exception):
    pass


def price(c):
    keys = ('provider','model','currency','pricing_version','unit_tokens','input_price','output_price')
    return {k:getattr(c,k) for k in keys}


def estimated(c):
    return getattr(c,'budget_mode',None)=='estimated'


def envelope_bytes(body):
    return len(json.dumps(body,sort_keys=True,ensure_ascii=False,allow_nan=False,
                          separators=(',',':')).encode('utf8'))


def envelope(body):
    return (envelope_bytes(body)+1)//2


def adjusted(c,tokens):
    if type(tokens) is not int or tokens<=0:
        raise ValueError('invalid token estimate')
    return int((Decimal(tokens)*Decimal(str(c.input_safety_factor))).to_integral_value(
        rounding=ROUND_CEILING))


def measurement(c,body):
    if not estimated(c):
        return {}
    size = envelope_bytes(body)
    tokens = (size+1)//2
    return dict(input_bytes=size,estimated_input_tokens=tokens,
                adjusted_input_tokens=adjusted(c,tokens))


def checked_tokens(c,params):
    if not estimated(c):
        return None
    size = params['input_bytes']
    tokens = params['estimated_input_tokens']
    if (type(size) is not int or size<=0 or tokens!=(size+1)//2
            or type(params['adjusted_input_tokens']) is not int
            or params['adjusted_input_tokens']!=adjusted(c,tokens)):
        raise ValueError('invalid reservation evidence')
    return tokens


def reserve_limit(c,tokens=None):
    if c.provider=='deepseek':
        from .deepseek_price import quote
        if estimated(c):
            if tokens is None or tokens>c.max_estimated_input_tokens:
                return None
            if snapshot := getattr(c,'snapshot',None):
                _, miss, output = map(Decimal,snapshot.peak)
                return (adjusted(c,tokens)*miss+c.max_output_tokens*output)/snapshot.unit_tokens
            return quote(adjusted(c,tokens),c.max_output_tokens)
        return quote(c.input_bound,c.max_output_tokens) if c.input_bound else None
    if (not c.max_input_tokens or c.pricing_verified_at!='2026-12-22' or c.reasoning!='included'
            or c.cache_read_price is not None or c.cache_write_price is not None):
        return None
    return (Decimal(c.input_price)*c.max_input_tokens +
            Decimal(c.output_price)*c.max_output_tokens)/c.unit_tokens


def charge(c, fields):
    if not fields or reserve_limit(c) is None:
        return None
    item = {k:fields.get(k) for k in TOKENS+SUBSETS}
    stats = usage([dict(item,model_name=c.model)],price(c))
    if (item['prompt_tokens'] or 0)>c.max_input_tokens or (item['completion_tokens'] or 0)>c.max_output_tokens:
        raise ValueError('out of contract usage')
    return None if stats['cost'] is None else Decimal(stats['cost'])


def balance(c, calls):
    known = held = Decimal(0)
    sent = pending = 0
    for x in calls:
        if x['status']=='released':
            continue
        if x['status']!='reserved':
            sent += 1
        if x['known_cost'] is None:
            held += Decimal(x['reserved_cost'])
            pending += x['status']!='reserved'
        else:
            known += Decimal(x['known_cost'])
    funds = dict(requests=sent,known_cost=str(known),reserved_cost=str(held),
                 available=str(Decimal(c.max_cost)-known-held),uncertain_requests=pending,
                 total_cost=None if pending else str(known),bill=None)
    if estimated(c):
        funds['threshold_available'] = str(Decimal(c.stop_threshold)-known-held)
    return funds


def overruns(c,x):
    if not estimated(c) or x['sent_at'] is None:
        return []
    u = (x['result'] or {}).get('usage') or {}
    flags = []
    if (u.get('prompt_tokens') or 0)>x['params']['adjusted_input_tokens']:
        flags.append('input')
    if (u.get('completion_tokens') or 0)>c.max_output_tokens:
        flags.append('output')
    if x['known_cost'] is not None and Decimal(x['known_cost'])>Decimal(x['reserved_cost']):
        flags.append('cost')
    return flags


def exhausted(c,calls):
    try:
        admit(c,calls)
    except BudgetStop as exc:
        return str(exc)=='budget_exhausted'
    return False


def check_funds(b,limit):
    if limit is None or Decimal(b['available'])<limit:
        raise BudgetStop('budget_exhausted')


def admit(c,calls,tokens=None):
    b = balance(c,calls)
    if b['uncertain_requests']:
        raise BudgetStop('uncertain')
    if estimated(c):
        if any(overruns(c,x) for x in calls):
            raise BudgetStop('budget_exhausted')
        # Before the Agent builds a payload we can only check the minimum.
        b['available'] = b['threshold_available']
        check_funds(b,reserve_limit(c,1 if tokens is None else tokens))
    else:
        check_funds(b,reserve_limit(c))
    if any(x['status']=='reserved' for x in calls) or b['requests']>=c.max_requests:
        raise BudgetStop('budget_exhausted')
