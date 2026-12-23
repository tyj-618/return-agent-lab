"""Supplier counts and tariff estimates. Never a provider invoice."""
from decimal import Decimal
from zoneinfo import ZoneInfo
import re

from ..metrics import usage
from ..telemetry import TOKENS, SUBSETS

RATES = {'peak': ['0.04','2','8'], 'idle': ['0.02','1','4']}
HIT, MISS = 'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens'
DETAIL = {'prompt_tokens_details': 'cached_tokens', 'completion_tokens_details': 'reasoning_tokens'}


def period(start, end):
    """Conservative across boundaries, clock anomalies and uncertain holidays."""
    if not start or not end or not start.tzinfo or not end.tzinfo or end < start:
        return 'peak'
    a,b = (x.astimezone(ZoneInfo('Asia/Shanghai')) for x in (start,end))
    if a.date()!=b.date():
        return 'peak'
    if a.weekday()>=5 or b.hour<9 or (a.hour>=12 and b.hour<14) or a.hour>=18:
        return 'idle'
    return 'peak'


def counts(raw, nested=False):
    """Allow numerical extensions only. Opaque metadata prevents settlement."""
    if not isinstance(raw,dict):
        raise ValueError('invalid usage')
    result = {}
    for name,v in raw.items():
        if not nested and name in DETAIL and isinstance(v,dict):
            result[name] = counts(v,True)
        elif re.fullmatch(r'[a-z][a-z0-9_]{0,63}',name) and (v is None or type(v) is int and 0<=v<10**12):
            result[name] = v
        else:
            raise ValueError('invalid usage field')
    return result


def normalize(raw):
    if raw is None:
        return None
    raw = counts(raw)
    u = {k: raw.get(k) for k in TOKENS+SUBSETS+(HIT,MISS)}
    special = {k:v for k,v in raw.items() if k not in u and k not in DETAIL}
    for name,key in DETAIL.items():
        group = raw.get(name)
        if group is None:
            continue
        if not isinstance(group,dict):
            raise ValueError('invalid usage details')
        for field,value in group.items():
            if field==key:
                continue
            if name=='completion_tokens_details' and field=='safety_tokens':
                # Already included in completion_tokens. counts() checked the
                # integer range. Do not infer a value for an absent field.
                output = u['completion_tokens']
                if value is None or output is None or value>output:
                    raise ValueError('invalid safety_tokens subset')
                u['safety_tokens'] = value
            else:
                special[name+'.'+field] = value
        if group.get(key) is not None:
            if u[key] not in (None,group[key]):
                raise ValueError('conflicting detail')
            u[key] = group[key]
    derived = {}
    hit = u[HIT]
    if hit is None and u['cached_tokens'] is not None:
        u[HIT] = u['cached_tokens']
        derived[HIT] = 'cached_tokens'
    elif hit is not None and u['cached_tokens'] not in (None,hit):
        raise ValueError('conflicting cache counts')
    p = u['prompt_tokens']
    if p is None and None not in (u[HIT],u[MISS]):
        u['prompt_tokens'] = p = u[HIT]+u[MISS]
        derived['prompt_tokens'] = 'hit + miss'
    if p is not None:
        for key,other in ((HIT,MISS),(MISS,HIT)):
            if u[key] is None and u[other] is not None:
                u[key] = p-u[other]
                derived[key] = 'prompt_tokens - '+other
        if u[HIT] is not None and (min(u[HIT],u[MISS])<0 or u[HIT]+u[MISS]!=p):
            raise ValueError('cache mismatch')
    u['cached_tokens'] = u[HIT]
    usage([u])
    if p is None and u[MISS] is not None and u['total_tokens'] is not None:
        if u[MISS]+(u['completion_tokens'] or u['reasoning_tokens'] or 0)>u['total_tokens']:
            raise ValueError('miss exceeds total')
    return dict(u,reported=raw,derived=derived,special=special)


def cost(u,band,snapshot=None):
    if not u or band not in RATES or u['special']:
        return None
    values = (u[HIT],u[MISS],u['completion_tokens'])
    if None in values:
        return None
    return sum(n*Decimal(rate) for n,rate in zip(values,getattr(snapshot,band) if snapshot else RATES[band]))/1000000


def quote(inputs,outputs):
    return (inputs*Decimal(RATES['peak'][1])+outputs*Decimal(RATES['peak'][2]))/1000000


def estimate(c,r):
    u = r['usage']
    if (r['category'] not in ('success','aborted','truncated','protocol_error') or not u or r['response_model'] not in (c.model,c.expected_version)
            or u['completion_tokens'] is None
            or (c.budget_mode=='strict' and u['completion_tokens']>c.max_output_tokens)
            or u['prompt_tokens'] is None
            or (c.budget_mode=='strict' and (not c.input_bound or u['prompt_tokens']>c.input_bound))):
        return None
    amount = cost(u,r['band'],getattr(c,'snapshot',None))
    return None if amount is None else str(amount)
