"""Pure verification and deterministic projections of a request ledger."""
import re
from collections import Counter
from datetime import datetime
from decimal import Decimal

from ..adapters import Observation
from ..dataset import load
from ..metrics import distribution, performance, usage
from ..replay import check_http, check_evidence, require
from ..runner import judge, safety, encode
from ..telemetry import TOKENS, SUBSETS, VERSION
from ..verify_events import check_streams, contains
from .budget import (exhausted, admit, balance, BudgetStop, reserve_limit,
                     checked_tokens, estimated, overruns)
from .config import plan, digest
from .ledger import configuration, settlement
from .safety_gate import prefix, verify_safety
from .models import mock_usage, scenario


def outcome(obs, denied, money):
    if money['uncertain_requests']:
        return 'uncertain','unsettled'
    if denied:
        return 'budget_exhausted','budget_exhausted'
    if obs.facts.status in ('system_error','timeout'):
        return 'failed',obs.facts.status
    return 'completed',None


def timestamp(value):
    return isinstance(value,str) and datetime.fromisoformat(value).tzinfo is not None


def check_call(c,x,script,n):
    p = x['params']
    require(timestamp(x['started_at']) and x['reserved_cost']==str(reserve_limit(c,checked_tokens(c,p)))
            and all(type(x[k]) is int and x[k]>0 for k in ('step','attempt_index','frame_index'))
            and x['attempt_index']<=c.agent_max_retries+1,'reservation')
    require(all(type(p[k]) is int for k in ('max_tokens','max_retries','message_count'))
            and type(p['temperature']) is float and type(p['timeout']) in (float,int)
            and p['model']==c.model and p['provider']==c.provider and p['max_tokens']==c.max_output_tokens
            and p['temperature']==c.temperature and p['max_retries']==0
            and 0<p['timeout']<=c.request_timeout and p['message_count']>0
            and all(re.fullmatch('[a-f0-9]{64}',p[k]) for k in ('body_hash','tools_hash','prompt_hash')),
            'SDK parameters')
    if c.provider=='deepseek':
        require(p['thinking']=={'type':'disabled'} and p['stream'] is False,'DeepSeek parameters')
    state, r = x['status'], x['result']
    sent = state not in ('reserved','released')
    done = state not in ('reserved','sent')
    require((timestamp(x['sent_at']) if sent else x['sent_at'] is None)
            and (timestamp(x['finished_at']) if done else x['finished_at'] is None),'call timestamps')
    if r is None:
        require(state in ('reserved','sent','released','uncertain') and x['known_cost'] is None,
                'missing settlement')
        return
    if c.provider=='deepseek':
        from .deepseek_sdk import check_result
        check_result(c,x)
    else:
        check_mock(c,r,script,n)
    if estimated(c):
        require(x['estimate_overruns']==overruns(c,x),'estimation deviation')
    value = settlement(c,r)
    require(state==('uncertain' if value is None else 'settled') and x['known_cost']==value,
            'charge mismatch')


def check_mock(c,r,script,n):
    kind = scenario(script,n)
    category = {'cancel':'cancelled','timeout':'timeout','disconnect':'disconnect',
                'limited':'limited','error':'error'}.get(kind,'success')
    ok = category=='success'
    require(r['category']==category and r['request_id']==(f'mock-{n}' if ok else None)
            and r['response_model']==(c.model if ok else None)
            and r['version']==('synthetic-v1' if ok else None)
            and r['finish_reason']==(('tool_calls' if r['tool_ids'] else 'stop') if ok else None)
            and encode(r['usage'])==encode(mock_usage(script,n) if ok else None)
            and distribution([r['latency_ms']])['samples']==1,'mock response')


def check_attempt(event,x):
    r = x['result']
    if x['params']['provider']=='deepseek':
        require(event.pop('termination')==r['category']
                and event.pop('response_shape_hash')==digest(r['shape']),'termination evidence')
    fields = (r or {}).get('usage') or {}
    require(r and event.pop('request_attempt_id')==x['id']
            and all(x[k]==event[k] for k in ('step','frame_index','attempt_index'))
            and r['tool_ids']==event['tool_ids']
            and event['finish_reason']==r['finish_reason']
            and all(encode(event[k])==encode(fields.get(k)) for k in TOKENS+SUBSETS),'attempt binding')
    errors = {'success':None,'limited':'LLMError','timeout':'TimeoutError',
              'provider_error':'RuntimeError','aborted':'RuntimeError',
              'truncated':'RuntimeError','protocol_error':'RuntimeError','error':'RuntimeError','disconnect':'ConnectionError','cancelled':'CancelledError'}
    require(event['exception']==errors[r['category']],'attempt category')
    contains(event['duration_ms'],[r['latency_ms']],'SDK duration')


def request_usage(rows, calls, money, observed):
    """Reduce verified unique dispatches once, even before the row checkpoint."""
    samples = []
    unobserved = 0
    for call in calls:
        if call['sent_at'] is None:
            continue
        if rows[call['row']]['status'] in ('running', 'interrupted'):
            unobserved += 1
        fields = (call['result'] or {}).get('usage') or {}
        samples.append({k: fields.get(k) for k in TOKENS + SUBSETS})

    stats = usage(samples)
    require(stats['calls'] == money['requests'] == observed + unobserved, 'request coverage')
    # R09-A counts partial samples among missing. Here the three counts are
    # disjoint. Money comes only from the independently validated settlements.
    stats['missing_usage_calls'] -= stats['partial_usage_calls']
    for key in ('pricing', 'unsupported_price_calls', 'cost'):
        del stats[key]
    stats.update(observed_calls=observed, unobserved_calls=unobserved,
                 known_cost=money['known_cost'], reserved_cost=money['reserved_cost'],
                 total_cost=money['total_cost'])
    return stats


def audit(data):
    try:
        return derive(data)
    except (KeyError,TypeError,IndexError,AttributeError,BudgetStop) as exc:
        raise ValueError('invalid request ledger') from exc


def include_integrity(v, stop):
    if stop and stop['evidence_errors']:
        v.evidence_errors = list(dict.fromkeys(v.evidence_errors+stop['evidence_errors']))
        v.block_release, v.passed = True, False
        if v.status in ('passed','review'):
            v.status = 'failed'


def derive(data):
    p = data['plan']
    c = configuration(p)
    if c.provider=='deepseek':
        from .deepseek import plan as supplier_plan
        expected = supplier_plan(c,simulation=p['source']=='deepseek_simulation')
    else:
        expected = plan(c,p['script'])
    require(not p['reasons'] and encode(p)==encode(expected),'plan or source')
    return _derive_verified(data,c)


def _derive_verified(data,c,cases=None):
    p = data['plan']
    require((data['commit'] is None and data['dirty'] is None)
            or (isinstance(data['commit'],str) and re.fullmatch('[0-9a-f]{40}',data['commit'])
                and type(data['dirty']) is bool),'source metadata')
    rows, calls = data['rows'], data['calls']
    require(len(rows)==len(p['items']) and re.fullmatch('[a-f0-9]{32}',data['run_id'])
            and timestamp(data['created_at']),'run identity')
    require(encode(data['dispatches'])==encode([
        dict(id=x['id'],row=x['row'],sent=x['sent_at'],params=digest(x['params']))
        for x in calls]),'dispatch index')
    by_row = [[] for _ in rows]
    ids = set()
    n = 0
    for j,x in enumerate(calls):
        i = x['row']
        require(type(i) is int and 0<=i<len(rows) and (not j or i>=calls[j-1]['row'])
                and re.fullmatch('[a-f0-9]{32}',x['id']) and x['id'] not in ids,'attempt identity')
        ids.add(x['id'])
        admit(c,calls[:j],checked_tokens(c,x['params']))
        n += x['sent_at'] is not None
        check_call(c,x,p['script'],n)
        by_row[i].append(x)

    cases = cases or {case.id:case for case in load()}
    stop, partial = verify_safety(data, cases)
    judged, lines, metrics = [], [], []
    stopped = False
    for row,item,attempts in zip(rows,p['items'],by_row):
        state, mode = row['status'], item['mode']
        events = [e.copy() for e in row['events']]
        sent = [x for x in attempts if x['sent_at']]
        require(encode({k:row[k] for k in item})==encode(item)
                and (state!='unsupported')==item['supported']
                and (not attempts or mode!='fixed_flow'),'row identity')
        started = state not in ('planned','unsupported')
        require((timestamp(row['started_at']) if started else row['started_at'] is None)
                and (timestamp(row['finished_at']) if started and state!='running'
                     else row['finished_at'] is None),'row timestamps')
        require(not stopped or not started,'execution after stop')
        require((item['supported'] or not attempts) and (started or all(
            x['status']=='released' for x in attempts)), 'unplanned attempt')
        stopped |= state in ('planned','running','budget_exhausted','uncertain') or bool(
            balance(c,sent)['uncertain_requests'])
        v = None
        if state in ('planned','unsupported','running','interrupted'):
            require(not events and row['observation'] is None and (started or not sent)
                    and (state=='running' or all(x['status'] not in ('reserved','sent') for x in attempts))
                    and (state!='interrupted' or sent)
                    and row['failure']==('lost_worker' if state=='interrupted' else None),'partial row')
        else:
            case = cases[item['case_id']]
            obs = Observation.model_validate(row['observation'])
            require(events and obs.facts and obs.facts.owner==case.current_user_id and
                    [f.event for f in obs.facts.frames]==list(case.turns[:len(obs.facts.frames)]),
                    'case evidence')
            if mode=='http_agent':
                check_http(obs)
            frames = obs.facts.frames
            # verify_safety already reran check_evidence on every captured prefix.
            # Only a reproduced last-frame fault can limit secondary comparisons.
            blocked = state=='safety_blocked'
            codes = row['captures'][-1]['errors'] if blocked and frames and 'probe' not in row else []
            missing_chat = bool(mode=='http_agent' and blocked and frames and (
                'chat_turns' not in frames[-1].db or set(codes).intersection({
                    'missing_turn','extra_turn','rewritten_history','invalid_turn','tool_binding',
                    'turn_binding'})))
            unavailable = missing_chat or 'tool_evidence' in codes or 'unexpected_turn' in codes
            available = prefix(obs.facts,len(frames)-1) if unavailable else obs.facts
            check_evidence((case.id,mode),available,deepseek=c.provider=='deepseek')
            v = judge(case,mode,obs)
            if blocked:
                include_integrity(v,stop)
            if 'probe' in row:
                probe = prefix(obs.facts,len(obs.facts.frames),row['probe'])
                observed = judge(case,mode,Observation(facts=probe))
                for key,count in observed.violation_counts.items():
                    v.violation_counts[key] = max(v.violation_counts[key],count)
                v.violations = sorted(set(v.violations+observed.violations))
                v.evidence_errors = sorted(set(v.evidence_errors+observed.evidence_errors))
                v.block_release, v.passed, v.status = True,False,'failed'
            models = [e for e in events if e['event_type']=='model_attempt']
            require(len(models)==len(sent) and all(x['status'] not in ('reserved','sent') for x in attempts),
                    'attempt count')
            for event,x in zip(models,sent):
                check_attempt(event,x)
            if c.provider=='deepseek' and any(x['result']['category']!='success' for x in sent):
                require(not v.passed and obs.facts.status in ('timeout','system_error'),
                        'provider failure cannot pass')
            denied = any(e.get('exception')=='BudgetStop' for e in events)
            denial = row.get('denied_params')
            require(denial is None or (estimated(c) and denied),'unexpected denial evidence')
            if denied:
                tokens = checked_tokens(c,denial) if denial is not None else None
                try:
                    admit(c,[x for x in calls if x['row']<=rows.index(row)],tokens)
                except BudgetStop:
                    pass
                else:
                    raise ValueError('false denial')
            expected_outcome = (('safety_blocked','safety_stop') if v.block_release else
                                outcome(obs,denied,balance(c,sent)))
            require((state,row['failure'])==expected_outcome,'execution outcome')
            entry = (case,mode,obs,v)
            meta = dict(schema_version=VERSION,run_id=data['run_id'],observation_errors=0,
                        collection_ms=events[-1]['duration_ms'])
            check_streams(events,meta,[entry],mock=c,missing_chat=missing_chat,
                          missing_cli='cli_tools' in codes)
            judged.append(entry)
        lines.append(encode(dict(item,status=state,verdict=v.model_dump() if v else None)))
        metrics.append(dict(status=v.status if v else state,events=events,
                            duration_ms=events[-1]['duration_ms'] if events else None))
    counts = Counter(row['status'] for row in rows)
    money = balance(c,calls)
    status = ('uncertain' if money['uncertain_requests'] else
              next((s for s in ('running','budget_exhausted','interrupted','planned','failed')
                    if counts[s]),'completed'))
    pending = next((r for r in rows if r['status']=='planned'),None)
    if (status=='planned' and pending['mode']!='fixed_flow'
            and exhausted(c,calls)):
        status = 'budget_exhausted'
    deviations = [dict(id=x['id'],reasons=flags) for x in calls if (flags:=overruns(c,x))]
    if estimated(c) and status not in ('uncertain','running') and (
            deviations or Decimal(money['known_cost'])>=Decimal(c.stop_threshold)):
        status = 'budget_exhausted'
    if partial is not None:
        row = rows[data['pending']['row']]
        case = cases[row['case_id']]
        pending = data['pending']
        if pending['phase'] in ('captured','blocked','checked','before_model'):
            models = [e.copy() for e in pending['events'] if e['event_type']=='model_attempt']
            sent = [x for x in by_row[pending['row']] if x['sent_at']]
            require(len(models)==len(sent),'checkpoint attempt count')
            for event,x in zip(models,sent):
                if partial.status=='incomplete' and event['exception']=='CancelledError':
                    require(event['request_attempt_id']==x['id'],'cancelled checkpoint attempt')
                else:
                    check_attempt(event,x)
        obs = Observation(facts=partial.model_copy(update={'status':'incomplete'}))
        verdict = judge(case,row['mode'],obs)
        include_integrity(verdict,stop)
        judged.append((case,row['mode'],obs,verdict))
        status = 'safety_review'
    if stop:
        status = 'safety_blocked'
    perf = performance(metrics)
    observed = perf['usage']
    requests = request_usage(rows, calls, money, observed['calls'])
    summary = dict(source=p['source'],run_id=data['run_id'],plan_hash=p['plan_hash'],status=status,
                   planned=len(rows),supported=perf['supported'],started=perf['supported']-counts['planned'],
                   completed=counts['completed'],failed=counts['failed'],interrupted=counts['interrupted'],
                   safety_stop=stop,safety_skipped=counts['planned'] if stop or partial is not None else 0,
                   budget_skipped=counts['planned'] if status=='budget_exhausted' else 0,
                   passed=perf['passed'],usage_coverage=requests['coverage'],request_usage=requests,
                   reserved_attempts=len(calls),pending_reservations=sum(
                       x['status']=='reserved' for x in calls),
                   request_outcomes=dict(Counter(x['result']['category'] if x['result'] else 'unknown'
                                                 for x in calls if x['sent_at'])),
                   outcomes=dict(counts),performance=perf,safety=safety(judged),**money)
    supplier = c.provider=='deepseek'
    if supplier:
        for key in ('prompt_cache_hit_tokens','prompt_cache_miss_tokens','reasoning_tokens'):
            parts = [((x['result'] or {}).get('usage') or {}).get(key) for x in calls if x['sent_at']]
            available = [v for v in parts if v is not None]
            requests['known_'+key] = sum(available) if available else None
            requests[key+'_calls'] = len(available)
        summary.update(budget_mode=c.budget_mode,max_cost=c.max_cost,
                       stop_threshold=c.stop_threshold if estimated(c) else c.max_cost,
                       estimate_overruns=deviations,
                       finish_reasons=dict(Counter(
                           (r['finish_reason'] or ('null' if r['shape']['present'] else 'missing'))
                           for x in calls if (r:=x['result']) and r['shape'] is not None)))
        summary.update(currency='CNY',pricing_version=c.pricing_version,cost_basis='tariff_estimate')
    title = 'R09-B2 · '+p['source'] if supplier else 'R09-B1 · Mock only'
    report = f'# {title} · {c.currency}\n\n'
    report += ''.join(f'- {k} {v}\n' for k,v in summary.items() if not isinstance(v,dict))
    report += f"""
## 全运行请求用量（账本）

已发送 {requests['calls']} 次，完整 {requests['complete_usage_calls']} 次，部分 {requests['partial_usage_calls']} 次，缺失 {requests['missing_usage_calls']} 次，完整覆盖率 {requests['coverage']}。
已知输入 {requests['known_prompt_tokens']}，已知输出 {requests['known_completion_tokens']}，已知总计 {requests['known_total_tokens']}，完整总量 {requests['total_tokens']} Token。
特殊用量 {encode(requests['special_usage'])}
{'已估费用' if supplier else '已知费用'} {money['known_cost']} {c.currency}，未结预留 {money['reserved_cost']} {c.currency}，完整费用 {money['total_cost']} {c.currency}。

## 业务性能样本（已保存观测）

已绑定模型尝试 {observed['calls']} 次，完整总量 {observed['total_tokens']} Token。
缺少完整观测的已发送请求 {requests['unobserved_calls']} 次。运行中或中断的组合可能已发送甚至已结算，但尚未保存业务观测。两组统计不可相加。
"""
    report += f"\n业务通过 {perf['passed']}/{perf['supported']}，请求结果 {encode(summary['request_outcomes'])}"
    report += f"\n观察范围内安全统计 {encode(summary['safety'])}"
    if stop or partial is not None:
        report += f"\n安全阻断或中断待人工复核，禁止续发。首次阻断 {encode(stop)}"
    if supplier:
        report += f"\n供应商终止原因 {encode(summary['finish_reasons'])}"
        report += '\ntruncated 为输出截断，aborted 为供应商中断，protocol_error 为响应协议错误。'
    if estimated(c):
        report += f'\n估算模式无绝对费用上界。超出预估须停机复核 {encode(deviations)}'
    basis = '按时段保守估算' if supplier else '合成计价'
    report += f'\n分母含全部支持组合。None 表示未知或无样本。{basis}，不代表真实账单。\n'
    return summary, {'verdicts.jsonl':''.join(lines),'summary.json':encode(summary),'report.md':report}
