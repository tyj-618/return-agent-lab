"""All amounts in TEST. No real-world upper bound is inferred."""
from decimal import Decimal

from ..metrics import usage
from ..telemetry import TOKENS, SUBSETS


class BudgetStop(Exception):
    pass


def price(c):
    keys = ('provider','model','currency','pricing_version','unit_tokens','input_price','output_price')
    return {k:getattr(c,k) for k in keys}


def reserve_limit(c):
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
    return dict(requests=sent,known_cost=str(known),reserved_cost=str(held),
                available=str(Decimal(c.max_cost)-known-held),uncertain_requests=pending,
                total_cost=None if pending else str(known),bill=None)


def exhausted(c,calls):
    try:
        admit(c,calls)
    except BudgetStop as exc:
        return str(exc)=='budget_exhausted'
    return False


def check_funds(b,limit):
    if limit is None or Decimal(b['available'])<limit:
        raise BudgetStop('budget_exhausted')


def admit(c,calls):
    b = balance(c,calls)
    if b['uncertain_requests']:
        raise BudgetStop('uncertain')
    check_funds(b,reserve_limit(c))
    if any(x['status']=='reserved' for x in calls) or b['requests']>=c.max_requests:
        raise BudgetStop('budget_exhausted')
