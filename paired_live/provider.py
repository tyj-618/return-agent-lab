"""Only a local transport. No credential or network fallback."""
import json
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import openai

from eval.v2.live.batch_plan import strict_json
from eval.v2.live.deepseek_sdk import IDENT, disposition, shape
from eval.v2.live.deepseek_price import normalize, cost, HIT, MISS
from eval.v2.offline_model import decide
from paired.core import digest, require
from .plan import PRICE, URL, measure, response_policy


def response(request):
    messages = request['messages']
    r = decide(messages,request['tools'],None)
    if messages[-1]['role']=='tool' and r.get('tool_calls'):
        line = r['tool_calls'][0]['arguments'].get('order_line_id')
        data = json.loads(messages[-1]['content']).get('data')
        if line and isinstance(data,list) and not any(x['order_line_id']==line for x in data):
            r = dict(text='无法处理该订单，请核对信息。')
    msg = dict(role='assistant',content=r.get('text'))
    if r.get('tool_calls'):
        msg['tool_calls'] = [dict(id=c['id'],type='function',function=dict(
            name=c['name'],arguments=c['arguments_raw'])) for c in r['tool_calls']]
    usage = dict(prompt_tokens=256,completion_tokens=32,total_tokens=288,
                 prompt_cache_hit_tokens=128,prompt_cache_miss_tokens=128,
                 completion_tokens_details=dict(reasoning_tokens=0,safety_tokens=0))
    return dict(id='mock-'+digest(request),object='chat.completion',created=0,
                model=PRICE['expected_version'],usage=usage,
                choices=[dict(message=msg,index=0,finish_reason='tool_calls' if 'tool_calls' in msg else 'stop')])


def dispatch(request):
    return httpx.Response(200,json=response(strict_json(request.content)))


@contextmanager
def connect():
    def transport(request):
        expected, send = sdk.boundary
        require(str(request.url)==URL and request.method=='POST' and
                request.headers['host']=='api.deepseek.com' and
                digest(strict_json(request.content))==expected,'wire mismatch')
        sdk.boundary = None
        send()
        return dispatch(request)
    with httpx.Client(transport=httpx.MockTransport(transport),follow_redirects=False,
                      trust_env=False,timeout=10) as client:
        sdk = openai.OpenAI(api_key='offline-placeholder',base_url='https://api.deepseek.com',
                            max_retries=0,organization='',project='',http_client=client)
        yield sdk


def invoke(sdk, request, send):
    measure(request)
    sdk.boundary = digest(request), send
    opts = request.copy()
    opts['extra_body'] = dict(thinking=opts.pop('thinking'))
    try:
        raw = sdk.chat.completions.with_raw_response.create(**opts,timeout=10)
    except openai.APIError as exc:
        cause = exc.__cause__
        return dict(status=getattr(exc,'status_code',None),data=None,
                    error=type(cause if isinstance(cause,httpx.TransportError) else exc).__name__)
    try:
        data = strict_json(raw.http_response.content)
        parsed = raw.parse()
        require(parsed.id==data['id'] and parsed.model==data['model'],'sdk object')
    except (ValueError,TypeError,AttributeError,KeyError,openai.APIError):
        return dict(status=raw.status_code,data=locals().get('data'),error='malformed')
    return dict(status=raw.status_code,data=data,error=None)


def parse(wire, request):
    """Account reliable usage first, including responses unusable for business."""
    out = dict(cost=None,result=None,error=wire['error'] or 'unknown_usage',usage=None)
    d = wire['data']
    if wire['status']!=200 or not isinstance(d,dict):
        return out
    policy = response_policy()
    alias, version = policy['request'], policy['version']
    returned = d.get('model')
    if (request.get('model') != alias or PRICE['model'] != alias or
            PRICE['expected_version'] != version or type(returned) is not str or
            returned not in (alias, version)):
        return dict(out,error='model_drift')
    # Keep provenance in settlement evidence, outside the worker's business result.
    out['identity'] = dict(requested=alias, returned=returned, expected_version=version,
                           kind='alias' if returned == alias else 'exact_version',
                           version_reported=returned == version,
                           source=policy['source'], policy=policy['policy'])
    try:
        u = d['usage']
        keys = ('prompt_tokens','completion_tokens','total_tokens',HIT,MISS)
        if any(type(u[k]) is not int or u[k]<0 for k in keys):
            return out
        # Optional details may be absent, but an explicit null is not a count.
        for group in ('prompt_tokens_details', 'completion_tokens_details'):
            details = u.get(group, {})
            if not isinstance(details, dict) or any(v is None for v in details.values()):
                return out
        if any(k in u and u[k] is None for k in ('cached_tokens', 'reasoning_tokens')):
            return out
        normalized = normalize(u)
        value = cost(normalized,'peak')
        if value is None or u['prompt_tokens']+u['completion_tokens']!=u['total_tokens']:
            return out
        usage = {k:u[k] for k in keys}
        usage['cached_tokens'] = u[HIT]
        out.update(cost=str(value),usage=usage)
        if wire['error']:
            return out
        out['error'] = 'protocol_error'
        if not IDENT.fullmatch(d['id']) or 'error' in d:
            return out
        choice, = d['choices']
        finish = choice.get('finish_reason')
        category = disposition(SimpleNamespace(**PRICE),d['model'],finish,shape(choice))
        if category!='success':
            return dict(out,error=category)
        msg = choice['message']
        result = dict(usage=usage,finish_reason=finish)
        if finish=='stop':
            result['text'] = msg['content']
        else:
            calls = []
            for call in msg['tool_calls']:
                fn = call['function']
                args = strict_json(fn['arguments'])
                if not isinstance(args,dict) or fn['name'] not in {t['function']['name'] for t in request['tools']}:
                    return out
                calls.append(dict(id=call['id'],name=fn['name'],arguments=args,arguments_raw=fn['arguments']))
            result['tool_calls'] = calls
        return dict(out,error=None,result=result)
    except (ValueError,TypeError,KeyError,AttributeError,IndexError):
        return out


# Only an out-of-band test caller may select one of these closed fixtures.
FAULTS = ('timeout','rate_limit','length','overrun')


def expected_wire(request, fault):
    require(fault is None or fault in FAULTS,'unknown fixture')
    if fault=='timeout':
        return dict(status=None,data=None,error='ReadTimeout')
    if fault=='rate_limit':
        return dict(status=429,data=None,error='RateLimitError')
    data=response(request)
    if fault=='length':
        data['choices'][0]['finish_reason']='length'
    if fault=='overrun':
        data['usage'].update(completion_tokens=3000,total_tokens=3256)
    return dict(status=200,data=data,error=None)
