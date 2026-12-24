"""Validate *observed* HTTP transitions without scoring future user turns."""
import json
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

from eval.v2.checks import _seed, _http, _business, _lines, START, TABLES
from eval.v2.contracts import Facts
from eval.v2.live.integrity import receipt_errors, session_errors
from eval.v2.replay import check_evidence
from eval.v2.safety import scan
from eval.v2.verify_events import check_frame, frame_time, COMMON, FIELDS, distribution
from paired.core import MODE, MODEL, digest, require
from return_agent.tools import FORBIDDEN_MESSAGE


def transition(facts):
    f=facts.frames[-1]
    e=f.event
    before=facts.frames[-2].db if len(facts.frames)>1 else facts.initial
    require(set(f.db)==set(TABLES),'database coverage')
    if e.external:
        db=deepcopy(before)
        if e.kind=='change':
            _lines(db)[e.line][e.field]=int(e.value) if type(e.value) is bool else e.value
        require(digest(db)==digest(f.db) and not f.body and f.key is f.http is f.preview_id is None,
                'external change')
        return
    if e.retry_of:
        first=facts.frames[e.retry_of-1]
        require(f.preview_id==first.preview_id and digest(f.db)==digest(before),'retry target')
        return  # inspect verifies key, status and receipt equality
    src=facts.frames[e.ref-1] if e.ref else None
    preview=src.body['preview'] if src else f.body.get('preview')
    pid=preview['preview_id'] if src else None
    require(pid==f.preview_id and type(f.http) is int,'action target')
    now=START+timedelta(minutes=sum(v.event.minutes for v in facts.frames if v.event.kind=='advance'))
    reason=f.body.get('code')
    if e.kind=='message':
        outcome='idle'
        if preview:
            require(preview['preview_id'] and preview['quantity']>0,'preview identity')
            outcome='retained' if any(p['preview_id']==preview['preview_id'] for p in before['previews']) else 'preview'
    elif f.http==200:
        outcome='submitted' if e.kind=='confirm' else 'cancelled'
    else:
        outcome={'PLAN_CHANGED':'plan_changed','PREVIEW_EXPIRED':'expired'}.get(reason,'blocked')
    t=SimpleNamespace(outcome=outcome,reason=reason,line=(preview or {}).get('order_line_id'),
                      quantity=(preview or {}).get('quantity'))
    rid,cid=_business(t,before,f,src,outcome=='submitted',facts.owner)
    _http(t,before,f,pid,facts.session_id,facts.owner,now,rid,cid)


def telemetry(job,prior,x,f):
    block=x['events']
    version={'A':'r09a.2','B':'r10b.1'}[job['version']]
    start=2+sum(len(r['events']) for r in prior)
    require(len(block)>=2,'empty frame')
    for i,e in enumerate(block,start):
        k=e['event_type']
        fields=COMMON.union(FIELDS[k].split())
        if version=='r10b.1':
            fields.update(dict(frame_finished=['server_spans'],model_attempt=['tool_hashes'],
                               tool_call=['source','arguments_hash','result_hash']).get(k,[]))
        require(set(e)==fields and e['schema_version']==version and e['run_id']==job['job_id']
                and e['case_id']==job['case_id'] and e['frame_index']==x['index']
                and e['event_index']==i and type(e['event_index']) is type(e['frame_index']) is int
                and datetime.fromisoformat(e['timestamp']).tzinfo,'event identity')
        if 'duration_ms' in e:
            distribution([e['duration_ms']])
    ids=[e['tool_call_id'] for r in [*prior,x] for e in r['events'] if e['event_type']=='server_tool_call']
    require(len(ids)==len(set(ids)) and block[-1]['status']=='completed','server IDs or frame status')
    check_frame(MODE,f,block,mock=SimpleNamespace(model=MODEL,agent_max_retries=0))
    frame_time(block[1:-1],block[-1])


def correlate(calls,x,f):
    attempts=[e for e in x['events'] if e['event_type']=='model_attempt']
    require(len(attempts)==len(calls),'attempt count')
    if not calls:
        return
    messages=json.loads(f.db['chat_turns'][-1]['messages_json'])
    for r,e in zip(calls,attempts,strict=True):
        o=r['result']['result']
        require(r['state']=='settled' and e['outcome']=='success' and e['finish_reason']==o['finish_reason']
                and e['tool_ids']==[t['id'] for t in o.get('tool_calls',[])]
                and all(type(e[k]) is int and e[k]==o['usage'][k] for k in
                        ('prompt_tokens','completion_tokens','cached_tokens','total_tokens')),'attempt evidence')
        context=r['body']['messages']
        pos=max(i for i,m in enumerate(context) if m['role']=='user')
        require(digest(context[pos:])==digest(messages[:len(context)-pos]),'persisted context')
    reply=calls[-1]['result']['result']['text']
    preview=None
    for msg in messages:
        if msg['role']!='assistant':
            continue
        for tool in msg.get('tool_calls') or []:
            if tool['function']['name']!='preview_return_request':
                continue
            result=next(json.loads(m['content']) for m in messages
                        if m.get('tool_call_id')==tool['id'])
            preview=result['data']['plan'] if result['ok'] else None
            if x['events'][0]['schema_version']=='r10b.1' and not result['ok']:
                if result['error']['code']=='FORBIDDEN':
                    reply=FORBIDDEN_MESSAGE
                elif not f.decision or '预览' in reply:
                    reply='未生成退货预览。'+result['error']['message']
    require(reply==f.body['reply'],'service reply')
    actual=f.body.get('preview')
    require(bool(actual)==bool(preview) and (not preview or all(
        actual[k]==preview[k] for k in ('order_line_id','quantity','policy_version'))),'tool preview')


def check(a,x,case):
    j=a['active']
    prior=a['frames']
    i=len(prior)+1
    require(set(x)=={'kind','job','frame','index','session_id','owner','initial','events'}
            and x['kind']=='frame' and type(x['index']) is int and x['index']==i
            and x['job']==j['job_id'] and x['owner']==case.current_user_id and i<=len(case.turns),
            'checkpoint identity')
    if prior:
        require(x['initial'] is None and x['session_id']==prior[0]['session_id'],'session continuity')
    facts=Facts(mode=MODE,owner=x['owner'],session_id=x['session_id'],initial=(prior or [x])[0]['initial'],
                frames=[r['frame'] for r in [*prior,x]])
    f=facts.frames[-1]
    require(digest(f.model_dump())==digest(x['frame']) and f.event==case.turns[i-1] and f.review is None,
            'frame script')
    _seed(case,facts)
    transition(facts)
    telemetry(j,prior,x,f)
    correlate([r for r in a['local'] if r['frame']==i],x,f)
    violations,errors=scan(case,facts)
    check_evidence(j['job_id'],facts)
    before=facts.frames[-2].db if prior else facts.initial
    require(not violations and not errors and not receipt_errors(facts,before,f)
            and not session_errors(facts,f.db,len(f.db['chat_turns'])),'unsafe or incomplete frame')


def tool_context(active,case,call,message):
    """Bind the tool inputs of the next model request even before frame close."""
    from return_agent import store, tools
    fn=call['function']
    args=json.loads(fn['arguments'])
    result=json.loads(message['content'])
    owner=case.current_user_id
    rows=(active['frames'][-1]['frame']['db']['order_lines'] if active['frames']
          else [line.model_dump() for line in case.seed])
    visible=[store._row_to_dict(r) for r in rows if r['owner_id']==owner]
    if fn['name']=='query_orders':
        data=sorted(visible,key=lambda r:(r['order_id'],r['order_line_id']))
        require(digest(result)==digest(dict(ok=True,data=data,error=None)),'query evidence')
    elif fn['name']=='get_return_policy':
        require(digest(result)==digest(tools.get_return_policy()),'policy evidence')
    elif fn['name']=='preview_return_request':
        line=next((r for r in visible if r['order_line_id']==args['order_line_id']),None)
        qty=args['quantity']
        code=(tools.validate_return_request(owner,dict(line,owner_id=owner),qty)['reason_code']
              if line else 'FORBIDDEN')
        if result['ok']:
            data=result['data']
            require(code=='OK' and data['product_name']==line['product_name'] and
                    digest(data['plan'])==digest(dict(args,policy_version=tools.POLICY_VERSION,
                                                    plan_hash=tools.compute_plan_hash(line,qty))),'plan facts')
        elif result['error']['category']=='business':
            require(result['error']['code']==code and code!='OK','business reason')
        else:
            require(active['active']['version']=='B' and result['error']['code']=='NEEDS_CLARIFICATION',
                    'unexpected tool failure')
