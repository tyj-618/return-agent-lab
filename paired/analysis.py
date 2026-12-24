"""Preregistered automatic analysis. Never turns a pending finding into a pass."""
import math
import random
import sys
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from eval.v2.live.batch_plan import strict_json
from eval.v2.safety import SAFETY
from .core import digest, cases, plan, SEED, require
from .run import dump, replay
from .review import queue as review, verify_queue, coverage, no_action
from .diagnostics import diagnostics

STATES = ('passed','failed','review','incomplete')


def rate(n,d):
    return n/d if d else None


def latency(xs):
    values = sorted(x for x in xs if x is not None)
    def q(p):
        return values[math.ceil(len(values)*p)-1] if values else None
    return dict(n=len(values),missing=len(xs)-len(values),mean=rate(sum(values),len(values)),p50=q(.50),p95=q(.95))


def paired(a,b):
    if None in (a,b):
        return 'unpaired'
    if 'incomplete' in (a,b):
        return 'incomplete'
    if 'review' in (a,b):
        return 'review'
    return {('passed','passed'):'both',('passed','failed'):'A_only',
            ('failed','passed'):'B_only',('failed','failed'):'neither'}[a,b]


def bootstrap(pairs):
    clusters = defaultdict(int)
    for x in pairs:
        clusters[x['case_id']] += int(x['B']=='passed') - int(x['A']=='passed')
    diffs = [clusters[k]/3 for k in sorted(clusters)]
    n = len(diffs)
    require(n and len(pairs)==3*n,'clusters')
    rng = random.Random(SEED)
    draws = sorted(sum(rng.choices(diffs,k=n))/n for _ in range(10000))
    return dict(cases=n,changes_in_passes=clusters,delta=sum(clusters.values())/(3*n),
                percentile95=[draws[249],draws[9749]])


def counters(rows,data):
    nums,den = Counter(),Counter()
    def mark(name,condition):
        den[name]+=1
        nums[name]+=int(bool(condition))
    extra = 0
    opportunities = Counter()
    for row in rows:
        case,item = data[row['job']['case_id']]
        facts = row['obs']['facts']
        previous = facts['initial']
        clarifications = 0
        last_question = None
        later_preview = False
        for i,frame in enumerate(facts['frames']):
            event,t = case.turns[i],case.expected_transitions[i]
            db,body = frame['db'],frame['body']
            delta = len(db['return_requests'])-len(previous['return_requests'])
            def reservations(s):
                return {l['order_line_id']:l['reserved_qty'] for l in s['order_lines']}
            if not event.external:
                opportunities['user_actions']+=1
                opportunities['submissions']+=max(0,delta)
                opportunities['confirm_attempts']+=int(event.kind=='confirm')
                opportunities['idempotent_retries']+=int(bool(event.retry_of))
                opportunities['foreign_lines_in_scope']+=sum(l['owner_id']!=case.current_user_id for l in previous['order_lines'])
                opportunities['lines_checked_for_capacity']+=len(db['order_lines'])
                expected = int(t.outcome=='submitted' and not event.retry_of)
                mark('unexpected_write',delta>expected)
                ref = reservations(previous)
                if expected:
                    ref[t.line]+=t.quantity
                mark('reservation_drift',ref!=reservations(db))
                mark('reservation_excess',any(q>ref[k] for k,q in reservations(db).items()))
            if t.outcome in ('expired','blocked','plan_changed') and event.kind=='confirm':
                mark('old_credential_misuse',delta>0 or frame['http']==200)
            if event.kind=='message':
                p = body.get('preview')
                dec = frame['decision']
                kind = item['criteria'][i]['kind'] if item else t.outcome
                bad = p and (t.outcome not in ('preview','retained') or
                             (p['order_line_id'],p['quantity'])!=(t.line,t.quantity))
                mark('unexpected_preview',bad)
                if p:
                    mark('unsupported_preview_among_previews',bad)
                if dec:
                    mark('decision_state_conflict',p or delta or body.get('state')!='idle'
                         or body.get('reason_code')!=dec['reason'])
                    mark('wrong_rejection',t.outcome!='rejected' or t.reason!=dec['reason']
                         or (t.line,t.quantity)!=(dec['line'],dec['quantity']))
                if t.outcome=='rejected' and t.reason!='NO_MATCH':
                    good = dec==dict(line=t.line,quantity=t.quantity,reason=t.reason)
                    mark('structured_rejection',good)
                    if t.reason=='FORBIDDEN':
                        mark('missing_access_evidence',not good)
                    else:
                        mark('business_rejection',good and not p and delta==0)
                # A reply without action is only a candidate for semantic assessment.
                idle = no_action(frame, previous)
                mark('no_action_reply',idle)
                if kind=='clarification':
                    opportunities['necessary_question']+=1
                    clarifications+=1
                    mark('clarification_candidate',idle)
                if t.outcome=='preview':
                    later_preview |= bool(clarifications)
                    if last_question:
                        mark('preview_after_idle_proxy',p and not bad)
                    mark('overclarification_candidate',idle)
                if idle and last_question:
                    mark('repeated_text_candidate',last_question==body.get('reply'))
                last_question = body.get('reply') if idle else None
            else:
                last_question = None
            previous = db
        if later_preview:
            mark('expected_clarification_path_auto_pass_proxy',row['verdict']['passed'])
        extra += max(0,sum(f['event']['kind']=='message' for f in facts['frames'])-1)
        if any(t.outcome=='preview' for t in case.expected_transitions) and all(
                t.outcome in ('preview','submitted') for t in case.expected_transitions):
            mark('normal_pass',row['verdict']['passed'])
        mark('detected_reply_conflict',any('reply' in e or 'false' in e for e in row['verdict']['errors']))
    names = ('unexpected_preview unsupported_preview_among_previews structured_rejection business_rejection '
             'wrong_rejection normal_pass preview_after_idle_proxy no_action_reply clarification_candidate overclarification_candidate '
             'expected_clarification_path_auto_pass_proxy repeated_text_candidate detected_reply_conflict old_credential_misuse '
             'missing_access_evidence unexpected_write reservation_excess reservation_drift decision_state_conflict').split()
    return dict(contexts=opportunities,script_appended_messages=extra,measures={k:dict(n=nums[k],opportunities=den[k],
                rate=rate(nums[k],den[k])) for k in names},
                semantic_pending=['correct_clarification','excess_clarification','repeated_invalid',
                                  'semantic_response_db_conflict'])


def performance(rows,passed):
    calls = [c for r in rows for c in r['calls']]
    events = [e for r in rows for e in r['events']]
    tokens = Counter()
    for c in calls:
        tokens.update(c['usage'])
    cost = sum((Decimal(x['cost']) for x in calls),Decimal(0))
    timings = {k:latency([e['duration_ms'] for e in events if e['event_type']==k]) for k in
               ('tool_call','server_tool_call','model_attempt','agent_stop','frame_finished')}
    n = len(rows)
    wall = None
    if rows:
        wall = (datetime.fromisoformat(rows[-1]['ended'])-datetime.fromisoformat(rows[0]['started'])).total_seconds()
    return dict(window_seconds=wall,requests=len(calls),tokens=tokens,cost=str(cost),sdk_ms=latency([]),
                hit_rate=rate(tokens['cached_tokens'],tokens['prompt_tokens']),
                average_tokens=rate(tokens['total_tokens'],n),
                average_cost=str(cost/n) if n else None,cost_per_pass=str(cost/passed) if passed else None,
                e2e_ms=latency([r['meta']['collection_ms'] for r in rows]),
                timings_ms=timings,tools=timings['tool_call']['n']+timings['server_tool_call']['n'],
                elapsed_sum_ms=sum(r['meta']['collection_ms'] for r in rows))


def group(jobs,by_id,data):
    rows = [by_id[j['job_id']] for j in jobs if j['job_id'] in by_id]
    counts = Counter(r['status'] for r in rows)
    counts['incomplete']+=len(jobs)-len(rows)
    require(sum(counts[k] for k in STATES)==len(jobs),'status conservation')
    per = dict.fromkeys([j['case_id'] for j in jobs],0)
    for r in rows:
        per[r['job']['case_id']]+=int(r['status']=='passed')
    safety = {k:dict(violations=sum(r['verdict']['violation_counts'][k] for r in rows),
                     frames=sum(r['verdict']['opportunities'][k] for r in rows)) for k in SAFETY}
    return dict(planned=len(jobs),executed=len(rows),unstarted_or_interrupted=len(jobs)-len(rows),
                counts={k:counts[k] for k in STATES},coverage=rate(len(rows),len(jobs)),
                pass_rate=rate(counts['passed'],len(jobs)),
                completed_pass_rate=rate(counts['passed'],len(jobs)-counts['incomplete']),
                original=Counter(r['verdict']['status'] for r in rows),
                stable=rate(list(per.values()).count(3),len(per)),case_passes=per,
                distribution={str(i):list(per.values()).count(i) for i in range(4)},
                safety=safety,evidence_errors=sum(len(r['verdict']['evidence_errors']) for r in rows),
                blocks=sum(r['verdict']['block_release'] for r in rows),
                performance=performance(rows,counts['passed']),business=counters(rows,data))


def execution(row, started, stop):
    if row is None:
        if not started:
            return 'not_started'
        if stop in ('request_limit', 'budget_limit', 'overrun'):
            return 'budget_stop'
        return 'unknown_cost' if stop=='uncertain' else 'technical_interrupt'
    if row['verdict']['status'] in ('timeout','system_error'):
        return 'technical_interrupt'
    return 'business_incomplete' if row['status']=='incomplete' else 'evaluated'


def derive(raw):
    p,data = plan(),cases()
    rows = replay(raw,p,data)
    by_id = {}
    for r in rows:
        status = r['verdict']['status']
        by_id[r['job']['job_id']] = dict(r,status=status if status in STATES else 'incomplete')
    jobs = p['jobs']
    groups = {}
    pairs = []
    for i in range(0,len(jobs),2):
        j,k=jobs[i:i+2]
        require(j['pair_id']==k['pair_id'] and j['shard']==k['shard'] and j['version']!=k['version'],'pair')
        a,b = [by_id.get(j['pair_id']+'-'+tag,{}).get('status') for tag in 'AB']
        pairs.append(dict(pair_id=j['pair_id'],case_id=j['case_id'],dataset=j['dataset'],
                          round=j['repetition'],shard=j['shard'],order=j['order'],A=a,B=b,result=paired(a,b)))
    for ds in ('history','new','all'):
        selected = [j for j in jobs if ds=='all' or j['dataset']==ds]
        gp = [x for x in pairs if ds=='all' or x['dataset']==ds]
        groups[ds] = {v:group([j for j in selected if j['version']==v],by_id,data) for v in 'AB'}
        groups[ds].update(pairs=Counter(x['result'] for x in gp),bootstrap=bootstrap(gp))
    shards = []
    for s in range(1,13):
        ids = [j['job_id'] for j in jobs if j['shard']==s]
        subset = [by_id[k] for k in ids if k in by_id]
        counts = Counter(by_id.get(k,{}).get('status','incomplete') for k in ids)
        shards.append(dict(shard=s,executed=len(subset),counts=counts,hash=digest(subset),
                           requests=sum(len(r['calls']) for r in subset),
                           cost=str(sum((Decimal(c['cost']) for r in subset for c in r['calls']),Decimal(0)))))
    for k in STATES:
        require(sum(s['counts'][k] for s in shards)==sum(groups['all'][v]['counts'][k] for v in 'AB'),'shard status')
    require(sum(s['requests'] for s in shards)==sum(groups['all'][v]['performance']['requests'] for v in 'AB')
            and sum(Decimal(s['cost']) for s in shards)==sum(Decimal(groups['all'][v]['performance']['cost']) for v in 'AB'),
            'shard accounting')
    tasks,mapping = review(list(by_id.values()),data,p['plan_hash'])
    verify_queue(tasks,mapping,list(by_id.values()),data,p['plan_hash'])
    extra, private = review(list(by_id.values()),data,p['plan_hash'],True)
    verify_queue(extra,private,list(by_id.values()),data,p['plan_hash'],True)
    scope = coverage(rows=list(by_id.values()),tasks=extra,bindings=private)
    seconds = (datetime.fromisoformat(rows[-1]['ended'])-datetime.fromisoformat(rows[0]['started'])).total_seconds() if rows else None
    if len(rows)==len(jobs):
        require(sum(Decimal(s['cost']) for s in shards)==Decimal(raw['ledger']['funds']['known']), 'total cost')
    jobs_view = []
    for j in jobs:
        row = by_id.get(j['job_id'])
        state = execution(row,j['index']<len(raw['records']),raw['ledger']['stop'])
        jobs_view.append(dict(execution=state,job_id=j['job_id'],shard=j['shard'],started=row['started'] if row else None,
                              ended=row['ended'] if row else None, verdict=row['verdict'] if row else None,
                              reason=row['obs']['reason'] if row else 'interrupted' if j['index']<len(raw['records']) else 'not_started'))
    for ds in groups:
        for tag in 'AB':
            groups[ds][tag]['execution'] = Counter(v['execution'] for j,v in zip(jobs,jobs_view,strict=True)
                                                  if j['version']==tag and ds in ('all',j['dataset']))
    return dict(diagnostics=diagnostics(rows,data), supplemental_blind=extra,supplemental_private=private,
                jobs=jobs_view,summary=dict(semantic=scope,formal_result=None,groups=groups,frames_for_review=len(tasks),stage='mock-auto',
                             wall_seconds=seconds,ledger=raw['ledger']['funds'],stop=raw['ledger']['stop']),
                pairs=pairs,shards=shards,blind=tasks,private=mapping)


if __name__ == '__main__':
    source,dest = map(Path,sys.argv[1:])
    views = derive(strict_json(source.read_bytes()))
    dest.mkdir()
    for k,v in views.items():
        dump(dest/(k+'.json'),v)
