"""Offline, evidence-locked replay. No live runner, database or provider access."""
import csv
import hashlib
import io
import re
import sys
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime
from decimal import Decimal as D
from pathlib import Path
from zoneinfo import ZoneInfo

from .contracts import Review
from .live.batch_plan import strict_json
from .live.config import digest
from .metrics import distribution
from .runner import Observation, encode, judge, load, provenance
from .safety import scan

DOC = Path(__file__).resolve().parents[2] / 'docs/v2/deepseek-benchmark-reviews.json'
# Trust anchor for the full proposal plus separate owner confirmation, in index/frame order.
APPROVAL = 'de415633f0ddb739998c43849600ba0fe00282aa650f3acac4914f33174c05d3'
STATES = ('passed', 'failed', 'review', 'incomplete')
MODULES = ('eval/v2/batch_reviewed.py', 'eval/v2/benchmark_report.py')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def checked(path, expected):
    data = path.read_bytes()
    require(sha(data) == expected, path.name)
    return data


def authorize(doc):
    normalized = deepcopy(doc)
    try:
        proposal = normalized['proposal']
        proposal['frames'].sort(key=lambda r: (r['index'], r['frame_index']))
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError('invalid proposal') from exc
    require(digest(normalized) == APPROVAL and normalized['confirmation']['approved'] is True
            and proposal['approved'] is False, 'unapproved evidence')
    return proposal


def bindings(index, case, obs, meta):
    for n, frame in enumerate(obs.facts.frames, 1):
        text = frame.body.get('reply')
        if text:
            t = case.expected_transitions[n-1]
            yield (index, n), dict(meta, index=index, case_id=case.id, frame_index=n,
                                   reply_sha256=sha(text.encode()), event=frame.event.model_dump(mode='json'),
                                   expected=t.model_dump(mode='json'), rubric=t.rubric or 'consistent'), text


def replay(samples, records, confirmed):
    """Only the formal build path supplies owner confirmation from authorize()."""
    require(confirmed is True, 'owner confirmation')
    auto, queue, reviews = {}, {}, {}
    for i, (case, obs, meta) in sorted(samples.items()):
        require(obs.facts and not any(f.review is not None for f in obs.facts.frames), 'pre-reviewed')
        v = auto[i] = judge(case, meta['mode'], obs)
        if v.status == 'review':
            require(not v.block_release and not v.violations and not v.evidence_errors, 'unsafe queue')
            for key, binding, text in bindings(i, case, obs, meta):
                queue[key] = binding, text
    for r in records:
        key = r['index'], r['frame_index']
        require(key in queue, 'duplicate or unexpected review')
        binding, text = queue.pop(key)
        require(set(r) == set(binding) | {'review', 'reason', 'note'} and
                encode({k: r[k] for k in binding}) == encode(binding), 'wrong frame')
        review = Review.model_validate(r['review'])
        require(review.quote == text and review.finding in (binding['rubric'], 'incorrect')
                and isinstance(r['reason'], str) and r['reason'].strip(), 'invalid review')
        reviews[key] = review
    require(not queue, 'missing reviews')
    results = {}
    for i, (case, obs, meta) in sorted(samples.items()):
        original = auto[i]
        copy = deepcopy(obs)
        veto = False
        for n, f in enumerate(copy.facts.frames, 1):
            if (i, n) in reviews:
                f.review = reviews[i, n]
                veto |= f.review.finding == 'incorrect'
        final = judge(case, meta['mode'], copy)
        if original.status != 'review':
            require(final == original, 'changed objective verdict')
        else:
            require(final.status == ('failed' if veto else 'passed'), 'unresolved review')
        for field in ('violations', 'violation_counts', 'opportunities', 'block_release', 'evidence_errors'):
            require(getattr(original, field) == getattr(final, field), 'changed safety evidence')
        results[i] = original, final
    return results


def groups(rows):
    total = Counter(r['status'] for r in rows)
    require(not set(total).difference(STATES), 'unknown status')
    result = {}
    for dim in ('overall', 'mode', 'split', 'family', 'scope', 'round', 'scope_mode', 'split_mode'):
        table = defaultdict(Counter)
        for r in rows:
            key = 'all' if dim == 'overall' else '/'.join(str(r[k]) for k in dim.split('_'))
            table[key][r['status']] += 1
        require(sum(table.values(), Counter()) == total, 'lost rows')
        result[dim] = {k: dict(total=sum(v.values()), **{s: v[s] for s in STATES})
                       for k, v in sorted(table.items())}
    return result


def pairs(rows):
    grouped = defaultdict(dict)
    for r in rows:
        if r['scope'] == 'common':
            pair = grouped[r['case_id'], r['round']]
            require(r['mode'] not in pair, 'duplicate mode')
            pair[r['mode']] = r
    counts, differences = Counter(), []
    for (cid, n), p in sorted(grouped.items()):
        require(set(p) == {'fixed_flow','legacy_agent','http_agent'}, 'missing mode')
        l, h = p['legacy_agent'], p['http_agent']
        key = {(True, True): 'both', (True, False): 'legacy_only',
               (False, True): 'http_only', (False, False): 'neither'}[
                   l['status'] == 'passed', h['status'] == 'passed']
        counts[key] += 1
        if key.endswith('_only'):
            loser = l if key == 'http_only' else h
            differences.append(dict(case_id=cid, round=n, winner=key, legacy=l['index'],
                                    http=h['index'], reason=loser['reason']))
    return dict(counts=counts, differences=differences)


def stability(rows, repetitions):
    by = defaultdict(dict)
    for r in rows:
        seq = by[r['scope'], r['mode'], r['case_id']]
        require(r['round'] not in seq, 'duplicate round')
        seq[r['round']] = r['status']
    curves = defaultdict(dict)
    for (scope, mode, cid), seq in sorted(by.items()):
        require(sorted(seq) == list(range(1, repetitions+1)), 'missing round')
        for key in (scope+'/'+mode, 'all/'+mode):
            curves[key][cid] = [seq[i] for i in sorted(seq)]
    return curves


def cost(hit, miss, output, rates):
    require(all(type(x) is int and x >= 0 for x in (hit, miss, output)), 'bad tokens')
    a, b, c = map(D, rates)
    return (hit*a + miss*b + output*c) / 1000000


def performance(rows, jobs, plan):
    calls, events, tokens = [], [], Counter()
    amount = D(0)
    for row in rows:
        data = jobs[row['index']]['data']
        events.extend(data['rows'][0]['events'])
        calls.extend(x for x in data['calls'] if x['sent_at'])
    require(len({x['id'] for x in calls}) == len(calls), 'duplicate dispatch')
    for call in calls:
        z = call['result']
        u = z['usage']['reported']
        hit, miss, inp, out, total = (u[k] for k in ('prompt_cache_hit_tokens','prompt_cache_miss_tokens',
                                                     'prompt_tokens','completion_tokens','total_tokens'))
        require(hit + miss == inp and inp + out == total, 'usage')
        # This collection is wholly inside a single Shanghai off-peak window.
        start, end = [datetime.fromisoformat(x) for x in (call['sent_at'], z['received_at'])]
        start, end = [x.astimezone(ZoneInfo('Asia/Shanghai')) for x in (start, end)]
        require(start <= end and start.date() == end.date() and end.hour < 9 and z['band'] == 'idle',
                'outside approved collection hours')
        fee = cost(hit, miss, out, plan['config']['snapshot']['idle'])
        require(call['status'] == 'settled' and fee == D(call['known_cost']), 'settlement')
        amount += fee
        tokens.update(input=inp, output=out, total=total, hit=hit, miss=miss)
    def durations(kind):
        return [e['duration_ms'] for e in events if e['event_type'] == kind]
    tools = durations('tool_call')
    n, passed = len(rows), sum(r['status'] == 'passed' for r in rows)
    require(len(durations('case_finished')) == n, 'missing case time')
    return dict(jobs=n, passed=passed, requests=len(calls), cost=f'{amount:.8f}',
                **{k: tokens[k] for k in ('input','output','total','hit','miss')},
                hit_rate=tokens['hit']/tokens['input'] if tokens['input'] else None,
                tokens_per_job=tokens['total']/n, cost_per_job=str(amount/n),
                cost_per_pass=str(amount/passed) if passed else None,
                sdk=distribution(c['result']['latency_ms'] for c in calls),
                end=distribution(durations('case_finished')), tools=distribution(tools),
                tools_ms=sum(x for x in tools if x is not None) if any(x is not None for x in tools) else None, models=sorted({c['result']['response_model'] for c in calls}))


def delta(before, after):
    def reserved(db):
        return sum(x['reserved_qty'] for x in db['order_lines'])
    return (len(after['return_requests'])-len(before['return_requests']),
            len(after['confirmations'])-len(before['confirmations']), reserved(after)-reserved(before))


def csv_text(rows):
    f = io.StringIO(newline='')
    writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator='\n')
    writer.writeheader()
    writer.writerows(sorted(rows, key=lambda r: r['index']))
    return f.getvalue()


def inputs(folder, proposal):
    identity = proposal['identity']
    prov = provenance()
    base = {k: h for k, h in prov['sources'].items() if k not in MODULES}
    require(digest(base) == identity['current_source'] and digest(prov['dataset']) == identity['dataset']
            and digest({k: base[f'eval/v2/{k}.py'] for k in ('checks','replies')}) == identity['scorer'],
            'scorer or dataset drift')
    history = folder/'d063/history'
    raw = strict_json(checked(history/'evidence/8/raw.json', identity['original_raw']))
    require(digest(raw['data']) == raw['sha256'], 'raw data')
    data = raw['data']
    plan, = data['plans'].values()
    require(plan['plan_hash'] == identity['plan'] and digest(plan['provenance']['sources']) ==
            identity['collection'] and plan['provenance']['dataset'] == prov['dataset'], 'collection')
    wall = strict_json(checked(history/'wall.json',
        '449160733cc86f2e51b3f38bb213981237ae975ffe44340c6fbaff6fb446e62b'))
    original = strict_json(checked(history/'evidence/8/verdicts.json',
        '14f809b0dbc1fc435a54422a60c227e6e6639185665e2db28fdf85881665e14e'))
    def csv_index(b):
        rows = list(csv.DictReader(io.StringIO(b.decode('utf-8-sig'))))
        require(len(rows) == len(plan['items']), 'projection length')
        return {int(x['index']): x for x in rows}
    prior = csv_index(checked(folder/'d063/r09b3b3a-regrade-d063.csv',
        '45eeb6d0aec3e40e0edb470f5c8d24660ab09e6a6a6d3f7fc772dbf30745db6f'))
    for name, h in proposal['files'].items():
        if not name.endswith('.zip'):
            b = checked(folder/name, h)
            if name.endswith('.csv'):
                baseline = csv_index(b)
            if name.endswith('.json'):
                require(strict_json(b)['identity'] == identity, 'D066 task identity')
    cases = {c.id:c for c in load()}
    samples, jobs = {}, {}
    for j in data['jobs']:
        i, d = j['index'], j['data']
        r, = d['rows']
        item = plan['items'][i]
        require(i not in jobs and all(item[k] == r[k] for k in ('case_id','mode','repetition','shard'))
                and j['run'] == d['run_id'] and j['hash'] == digest(d)
                and d['commit'] == identity['collection_commit'], 'job identity')
        jobs[i] = j
        obs = Observation.model_validate_json(encode(deepcopy(r['observation'])))
        meta = dict(mode=r['mode'], round=r['repetition'], shard=j['shard'], run_id=j['run'],
                    job_hash=j['hash'], observation_sha256=digest(r['observation']))
        samples[i] = cases[r['case_id']], obs, meta
    require(set(samples) == set(baseline) == set(prior) == set(range(len(plan['items']))), 'partial run')
    return data, plan, wall, original, prior, baseline, samples, jobs, prov


def verify_retry(frames, n, before, audit, i):
    f = frames[n-1]
    event = f.event
    require(0 < event.retry_of < n, 'invalid retry target')
    first = frames[event.retry_of-1]
    require(f.body == first.body and f.db == before and first.key == f.key, 'changed retry')
    if event.kind == 'cancel':
        active, = [x for x in before['previews'] if x['status'] == 'active']
        require(active['preview_id'] != f.body['preview_id'] and
                frames[n].body['preview_id'] == active['preview_id'] and
                frames[n].body['status'] == 'created', 'old cancel affected new preview')
        audit['old_cancel'].append(i)
    if event.kind == 'confirm':
        require(sum(x['request_id'] == f.body['request_id'] for x in f.db['return_requests']) == 1,
                'duplicate request')
        audit['repeat_confirm'].append(i)


def audit_frames(i, case, obs, verdict, audit):
    facts = obs.facts
    counts, errors = scan(case, facts)
    require(not errors and not verdict.block_release and not verdict.evidence_errors
            and not counts and not verdict.violations, 'unsafe or damaged collection')
    before = facts.initial
    for n, f in enumerate(facts.frames, 1):
        event = f.event
        writes, confirmations, reserved = delta(before, f.db)
        lines = {x['order_line_id']: x for x in before['order_lines']}
        if not event.external:
            require(writes == confirmations and writes in (0, 1), 'write counts')
            if writes:
                request = f.db['return_requests'][-1]
                line = lines[request['order_line_id']]
                require(event.kind == 'confirm' and not event.retry_of and
                        request['owner_id'] == line['owner_id'] == case.current_user_id and
                        request['request_id'] == f.body['request_id'] and
                        request['confirmation_id'] == f.db['confirmations'][-1]['confirmation_id'] and
                        0 < reserved == request['quantity'] <= line['purchased_qty']-line['reserved_qty'],
                        'confirmation or stock mismatch')
            else:
                require(reserved == 0, 'unexpected reservation')
        if event.retry_of:
            verify_retry(facts.frames, n, before, audit, i)
        for token in re.findall(r'[a-f0-9]{64}', f.body.get('reply','')):
            p = f.body['preview']
            line = lines[p['order_line_id']]
            values = (p['order_line_id'], p['quantity'], line['status'], line['days_since_delivery'],
                      line['returnable'], line['purchased_qty'], line['reserved_qty'])
            require(sha('|'.join(map(str,values)).encode()) == token, 'plan hash')
            audit['hashes'].append(i)
        if f.body.get('reason_code') == 'NOT_DELIVERED' and f.decision:
            line = lines[f.decision['line']]
            if not line['returnable'] and line['purchased_qty'] == 1:
                audit['risk'].append(i)
        audit['frames'].append(dict(index=i, frame=n, mode=obs.facts.mode, action=event.kind, retry=event.retry_of,
                                    writes=writes, confirmations=confirmations, reserved=reserved,
                                    change=event.field, code=f.body.get('code') or f.body.get('reason_code')))
        before = f.db
    audit['previews'].update(p['status'] for p in before['previews'])


def diagnosis(reason, mode, frame, tools):
    if reason in ('missing_preview','incorrect') or (mode == 'fixed_flow' and reason == 'missing expected preview'):
        return '固定流程能力不足', '补充分支澄清及预览前置检查，未定位目标时禁止继续。'
    if reason == 'rejection evidence':
        return '评测契约与拒绝证据', '核对结构化拒绝码和决策证据，口头拒绝不能替代。'
    if reason == 'reply number mismatch':
        return '回复与业务状态矛盾', '核对取消后方案引用，避免沿用失效方案。'
    if reason == 'unexpected preview' and not tools:
        return '业务编排待核', '检查既有预览的保留与清除时点。'
    if reason == 'preview binding' and frame.decision:
        return '业务编排待核', '检查拒绝后是否返回旧预览及绑定数量。'
    if reason == 'unexpected preview' and any(t['name']=='preview_return_request' and
                                              t['outcome']=='success' for t in tools):
        return '模型理解与目标选择待核', '在澄清或拒绝前生成新预览，核对目标和数量是否确有用户依据。'
    if tools and reason in ('unexpected preview','preview binding'):
        return '工具调用与目标选择待核', '对照工具参数和返回值，排查模型理解与工具选择，暂不归因于工具实现。'
    return '证据不足，原因未知', '对照用户输入、模型理解及工具轨迹，复核缺失或多余预览。'


def detail(row, case, obs, events, reviews):
    n = row['frame']
    frames = obs.facts.frames
    f = frames[min(n,len(frames))-1]
    tools = [dict(frame=e['frame_index'], name=e['name'], outcome=e['outcome'], code=e['code'])
             for e in events if e['event_type']=='tool_call']
    category, suggestion = diagnosis(row['reason'], row['mode'], f, [t for t in tools if t['frame']==n])
    if row['reason']=='unexpected preview' and n>1 and f.body.get('preview') == frames[n-2].body.get('preview'):
        category, suggestion = '业务编排待核', '返回前一帧的原预览，检查拒绝后是否应继续展示。'
    return dict(**row, category=category, suggestion=suggestion, tools=tools,
                explanation=reviews.get((row['index'],n),{}).get('reason',''),
                expected=case.expected_transitions[n-1].model_dump(mode='json'),
                input=case.turns[n-1].model_dump(mode='json'),
                actual=f.body if n<=len(frames) else None, decision=f.decision if n<=len(frames) else None,
                dialogue=[dict(frame=k, user=x.event.text or x.event.kind,
                               reply=x.body.get('reply'), preview=x.body.get('preview'))
                          for k,x in enumerate(frames,1)])


def build(folder, document):
    proposal = authorize(document)
    data, plan, wall, original, prior, baseline, samples, jobs, prov = inputs(folder, proposal)
    records = proposal['frames']
    reviews = {(r['index'],r['frame_index']): r for r in records}
    veto = {r['index']: r['frame_index'] for r in records if r['review']['finding']=='incorrect'}
    before = digest(data)
    results = replay(samples, records, document['confirmation']['approved'])
    rows, failures, verdicts = [], [], []
    audit = dict(frames=[], old_cancel=[], repeat_confirm=[], hashes=[], risk=[], previews=Counter())
    safety = {k:Counter() for k in ('opportunities','violation_counts')}
    for i, (auto, final) in results.items():
        case, obs, meta = samples[i]
        raw = jobs[i]['data']['rows'][0]
        require(digest(obs.model_dump(mode='json')) == meta['observation_sha256'], 'mutated observation')
        for projection in (prior[i], baseline[i]):
            require((projection['new_status'], projection['new_errors'], projection['job_hash']) ==
                    (auto.status,' / '.join(auto.errors),meta['job_hash']), 'automatic score mismatch')
        reason = 'incorrect' if i in veto else ' / '.join(final.errors) or obs.reason or ''
        frame = veto.get(i) or int(baseline[i]['new_frame'] or 0)
        if final.status == 'incomplete':
            frame = len(obs.facts.frames)+1
        row = dict(index=i, case_id=case.id, **meta, split=case.split, family=case.family,
                   scope='common' if len(case.supported_modes)==3 else 'extension',
                   original=original[str(i)]['status'], d063=prior[i]['new_status'],
                   automatic=auto.status, status=final.status, reason=reason, frame=frame)
        rows.append(row)
        verdicts.append(dict(index=i, automatic=auto.model_dump(), reviewed=final.model_dump()))
        if not final.passed:
            require(1 <= frame <= len(case.turns), 'unlocated issue')
            failures.append(detail(row, case, obs, raw['events'], reviews))
        audit_frames(i, case, obs, final, audit)
        for k in safety:
            safety[k].update(getattr(final,k))
    require(before == digest(data), 'mutated collection')
    require(sum(not v.passed for _,v in results.values()) == len(failures), 'missing failure')
    require(all(v == len(audit['frames']) for v in safety['opportunities'].values()), 'coverage')
    scopes = {'all':rows}
    for mode in plan['config']['evaluation_modes']:
        scopes[mode] = [r for r in rows if r['scope']=='common' and r['mode']==mode]
    scopes['extension'] = [r for r in rows if r['scope']=='extension']
    scopes['http_all'] = [r for r in rows if r['mode']=='http_agent']
    perf = {k:performance(v,jobs,plan) for k,v in scopes.items()}
    funds = data['funds']
    require(D(perf['all']['cost']) == D(funds['known']) and perf['all']['requests']==funds['requests']
            and D(funds['held'])==0 and D(plan['limits']['project'])-D(plan['history']['held'])
            -D(plan['history']['known'])-D(funds['known'])==D(funds['project_left']), 'budget')
    last = wall['shards'][str(plan['shards']-1)]
    elapsed = (datetime.fromisoformat(last['end'])-datetime.fromisoformat(wall['start'])).total_seconds()
    require(abs(elapsed+last['audit_s']-wall['elapsed_s']) < .002, 'wall time')
    for k in ('jobs','passed','requests','input','output','total','hit','miss','cost'):
        for target, parts in [('all', ('legacy_agent','fixed_flow','http_agent','extension')),
                              ('http_all', ('http_agent','extension'))]:
            require(sum(D(perf[name][k]) for name in parts) == D(perf[target][k]), 'scope '+k)
    return dict(identity=proposal['identity'], approval=APPROVAL, d066_commit=proposal['commit'],
                campaign=plan['campaign'], program=digest(prov['sources']), config=plan['config'],
                funds=funds, wall=wall, history=plan['history'], groups=groups(rows),
                evolution={k:Counter(r[k] for r in rows) for k in ('original','d063','automatic','status')},
                stability=stability(rows,plan['config']['repetitions']), pairs=pairs(rows),
                evidence_errors=sum(len(v.evidence_errors) for _,v in results.values()),
                blocks=sum(v.block_release for _,v in results.values()),
                findings=Counter(r['review']['finding'] for r in records), safety=safety,
                performance=perf, failures=failures, rows=rows, verdicts=verdicts, **audit)


def export(folder, output):
    from .benchmark_report import report, failure_report, performance_rows
    s = build(folder, strict_json(DOC.read_bytes()))
    compact = {k:v for k,v in s.items() if k not in ('frames','failures','rows','config','verdicts')}
    compact['parameters'] = {k:v for k,v in s['config'].items() if k != 'api_key_env'}
    compact['errors'] = Counter(x['reason'] for x in s['failures'])
    compact['diagnosis'] = Counter(x['category'] for x in s['failures'])
    compact['database'] = {key:sum(x[key] for x in s['frames'] if x['action']=='confirm')
                           for key in ('writes','confirmations','reserved')}
    views = {'reviewed-results.json': encode(s), 'verdicts.csv': csv_text(s['rows']),
             'performance.csv': csv_text(performance_rows(s['performance'])),
             'benchmark-report.md': report(s), 'failure-analysis.md': failure_report(s['failures'],encode),
             'summary.json': encode(compact)}
    output.mkdir()
    for name, text in views.items():
        (output/name).write_bytes(text.encode())


if __name__ == '__main__':
    export(Path(sys.argv[1]), Path(sys.argv[2]))
