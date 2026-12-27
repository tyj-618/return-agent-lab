"""Separate C2 identity. Only the in-memory SDK simulation has a capability."""
import json
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

from paired.core import plan, digest, require, versions, HISTORY
from eval.v2.live.budget import measurement
from eval.v2.live.deepseek_price import quote, RATES
from eval.v2.live.deepseek_sdk import URL

ROOT = Path(__file__).resolve().parent
PRICE = json.loads((ROOT/'price.json').read_bytes())
PIN = '7f2a3fc5502e895627b9d312498b9032f81715616df4d5e2c0e1107f91c30a2c'
BASE = 'bf48c79e4c55a5e277c74f09980d62d35a806c21'
TREE = '7f88580ec9b1cbc2a690ba6f07fcd017016e3df7'
PILOT = ('C10','C02','C08','H07','H12','H20')
CLOCK = '2026-12-24T14:00:00+08:00'


def response_policy():
    # Bound into the signed config. A reported alias cannot attest the build.
    return dict(policy='flash-response.1', request='deepseek-flash',
                version='DeepSeek-V4.1-Flash-1214',
                source='https://api-docs.deepseek.com/zh-cn/quick_start/pricing/')


def body(messages, tools):
    return dict(model='deepseek-flash', temperature=0, stream=False, max_tokens=512,
                thinking={'type':'disabled'}, messages=messages, tools=tools)


def measure(request):
    require(digest(request)==digest(body(request['messages'],request['tools'])), 'configuration drift')
    m = measurement(SimpleNamespace(budget_mode='estimated',input_safety_factor='1.5'),request)
    require(m['estimated_input_tokens']<=10000, 'input_limit')
    return dict(m,reserve=str(quote(m['adjusted_input_tokens'],512)))


def make(kind='sdk_mock', scope=None):
    scope = scope or ('formal' if kind=='sdk_mock' else kind)
    require(scope in ('formal','pilot') and kind in ('sdk_mock',scope),'campaign')
    require(json.loads((ROOT/'price.json').read_bytes())==PRICE,'price file')
    require(PRICE['snapshot_hash']==PIN==digest({k:v for k,v in PRICE.items() if k!='snapshot_hash'})
            and all(PRICE[k]==v for k,v in RATES.items()),'price identity')
    c = plan()
    require(c['plan_hash']=='f634aa53b3d4f2e382131d278f17ca11bde60058d229f4bba0ec53f937947c04','C1')
    jobs = c['jobs']
    pilot = scope=='pilot'
    if pilot:
        jobs = [dict(j,shard=1) for j in jobs if j['case_id'] in PILOT and j['repetition']==1]
    files = {p.name:digest(p.read_bytes()) for p in ROOT.glob('*.py')}
    model = dict(response_policy=response_policy(), endpoint=URL,version=PRICE['expected_version'],sdk=version('openai'),
                 httpx=version('httpx'),sdk_retries=0,agent_retries=0,concurrency=1,
                 timeout=10,engine='native_async',**body([],[]))
    budget = dict(project='20',target='0.20' if pilot else '5', threshold='0.15' if pilot else '4',
                  requests=60 if pilot else 4000, factor='1.5',input_limit=10000,mode='estimated')
    d = dict(schema='paired-live.1',kind=kind,scope=scope,campaign='C2-'+kind+'-'+scope,
             authorization=False,permit='offline' if kind=='sdk_mock' else None,
             effective=PRICE['effective'],expires=PRICE['expires'],simulated_clock=CLOCK if kind=='sdk_mock' else None,
             base=BASE,tree=TREE,source=files,versions=versions(),price=PRICE,price_hash=PIN,
             seed=c['seed'],c1=c['plan_hash'],model=model,config_hash=digest(model),
             cases=c['cases'],datasets=c['datasets'],rules=c['framework_files'],
             seals=c['seals'],history=HISTORY,budget=budget,jobs=jobs)
    return dict(d,plan_hash=digest(d))


def authorize(p):
    require(p['kind']=='sdk_mock' and digest(p)==digest(make('sdk_mock',p['scope'])), 'no live authority')


def now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


# Frozen prompt digests. No variant or case metadata enters the user conversation.
SYSTEM = dict(A='160702c7efdaeab95533bb2c68c4574c93e02e6baf7866d0c2148c8adfc0224c',
              B='e817dd7b11f135a7b1366a5c12a42256fdc896200d81c325e2126eba2075d16d')
TOOLS = '5613cad49d7828206021030e8ce5e0025ef53d18ef61103838a7a2e2179ded98'


def check_message(active, index, request):
    from .replay import population
    from return_agent.context import ContextBuilder
    j=active['active']
    case=population()[j['case_id']][0]
    require(1<=index<=len(case.turns),'request beyond script')
    turn=case.turns[index-1]
    messages=request['messages']
    require(turn.kind=='message' and digest(messages[0])==SYSTEM[j['version']] and
            digest(request['tools'])==TOOLS,'prompt or tool drift')
    history=[messages[0]]
    if active['frames']:
        for record in active['frames'][-1]['frame']['db']['chat_turns']:
            history.extend(m for m in json.loads(record['messages_json']) if m.get('source')!='server')
    start=len(history)
    history.append(dict(role='user',content=turn.text))
    previous=[r for r in active['local'] if r['frame']==index]
    for r in previous:
        calls=r['wire']['data']['choices'][0]['message']
        require(calls.get('tool_calls'),'after final answer')
        history.append(calls)
        for c in calls['tool_calls']:
            tools=[m for m in messages if m.get('role')=='tool' and m.get('tool_call_id')==c['id']]
            require(len(tools)==1 and set(tools[0])=={'role','content','tool_call_id'},'tool link')
            from .checkpoint import tool_context
            tool_context(active,case,c,tools[0])
            history.append(tools[0])
    window=ContextBuilder().build(history,start,request['tools'])
    require(digest(window.messages)==digest(messages),'context mismatch')
