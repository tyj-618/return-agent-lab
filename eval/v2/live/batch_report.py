"""Re-derive every attempt, frame and business verdict without calling an adapter."""
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path

from ..replay import require
from ..runner import encode, load, provenance
from .batch import binding, policy, slice_plan
from .batch_plan import HISTORY, ZONE, Limits, shard_hash, validate
from .budget import checked_tokens, reserve_limit
from .config import digest
from .review import _derive_verified
from .shared import PHASE, PRIORITY, Pool, amount, balance, primary, totals


def replay_calls(pool, job, c, seen):
    data = job['data']
    for x in data['calls']:
        require(x['status'] not in ('reserved','sent'),'unrecovered attempt')
        require(x['id'] not in seen, 'global duplicate')
        seen.add(x['id'])
        if x['sent_at']:
            c.snapshot.check(datetime.fromisoformat(x['sent_at']).astimezone(ZONE).date().isoformat())
        path = ['reserved']
        if x['sent_at']:
            path.append('sent')
        if x['status'] not in path:
            path.append(x['status'])
        for state in path:
            pool.transition(x['id'],job['index'],job['shard'],state,x['reserved_cost'],
                            x['known_cost'] if state=='settled' else None,binding(data))
        if x.get('estimate_overruns'):
            pool.stop('overrun')


def inspect_job(job, p, c, case, tasks):
    i,d = job['index'],job['data']
    require(job['hash']==digest(d) and job['run']==d['run_id'] and
            encode(d['plan'])==encode(slice_plan(p,i)) and job['shard']==p['items'][i]['shard'],
            'job identity')
    row, = d['rows']
    require(job['finished']==(-1 if row['status']=='running' else 1),'incomplete checkpoint')
    summary, files = _derive_verified(d,c,{case.id:case})
    result = json.loads(files['verdicts.jsonl'])['verdict']
    if row['observation']:
        facts = row['observation']['facts']
        for n,f in enumerate(facts['frames'],1):
            require(f['review'] is None,'raw review')
            if result['status']=='review' and f['body'].get('reply'):
                tasks.append(dict(run_id=d['run_id'],plan=p['plan_hash'],job_hash=job['hash'],
                                  item=p['items'][i],frame_index=n,reply=f['body']['reply'],
                                  event=f['event'],decision=f['decision'],body=f['body'],
                                  initial=facts['initial'] if n==1 else facts['frames'][n-2]['db'],
                                  after=f['db'],expected_rubric=case.expected_transitions[n-1].rubric or 'consistent'))
    state = 'interrupted' if not result else result['status']
    return state, summary, result


def verify_denial(e,raw,c,job):
    p = raw['plans'][e['plan']]
    phase,detail = e['phase'],e['detail']
    if phase=='before_job':
        require(type(detail) is int and 0<=detail<len(p['items'])
                and detail not in {j['index'] for j in raw['jobs']},'invalid next job')
        shard = p['items'][detail]['shard']
        reserve = 0
    else:
        require(job and job['plan']==e['plan'],'denied job')
        shard = job['shard']
        row = job['data']['rows'][0]
        if phase=='reserve':
            require(job['finished']==-1 and isinstance(detail,dict) and detail.get('model')==c.model
                    and detail.get('provider')==c.provider,'denied reservation')
            reserve = reserve_limit(c,checked_tokens(c,detail))
            require(reserve is not None,'inadmissible estimate')
        else:
            require(phase=='denied' and detail is None and row['status']=='budget_exhausted',
                    'denial evidence')
            params = row.get('denied_params')
            reserve = reserve_limit(c,checked_tokens(c,params) if params else 1)
    limits = Limits.model_validate(p['limits'])
    funds = e['funds']
    local = totals((state,r,cost) for _,_,s,state,r,cost,_ in raw['attempts'] if s==shard)
    count = funds['slots']>=limits.requests or local[3]>=limits.shard_requests
    available = min(Decimal(funds['project_left']),Decimal(funds['threshold_left']))
    cost = (reserve is None or available<=0 or available<reserve
            or Decimal(amount(local[0]+local[1]))+reserve>Decimal(limits.shard_cost))
    require(e['reason']==('request_limit' if count else 'budget_limit' if cost else None),
            'limit not supported by funds')


def verify_stops(raw,configs,required):
    events = raw.get('stop_events')
    require(isinstance(events,list) and type(raw.get('stop_count')) is int
            and len(events)==raw['stop_count'],'missing stop history')
    jobs,changes = raw['jobs'],raw['changes']
    owners = {j['index']:j['plan'] for j in jobs}
    seen,active = set(),set()
    prev = ('',0,0)
    fields = {'plan','reason','campaign','phase','observed','date','jobs','changes',
              'index','run','request','detail','funds'}
    for e in events:
        require(type(e) is dict and set(e)==fields and isinstance(e['observed'],str)
                and isinstance(e['plan'],str),'malformed stop')
        h,reason = e['plan'],e['reason']
        require(h in configs and reason in PRIORITY and (h,reason) not in seen,'stop identity')
        seen.add((h,reason))
        c = configs[h]
        p = raw['plans'][h]
        day = c.pricing_verified_at
        later = [q.pricing_verified_at for q in configs.values() if q.pricing_verified_at>day]
        require(not later or reason=='expired','nonrenewable stop')
        if not later:
            active.add(reason)
        n,k = e['jobs'],e['changes']
        require(type(n) is int and type(k) is int and (day,n,k)>=prev,'stop order')
        prev = (day,n,k)
        end = sum(configs[j['plan']].pricing_verified_at<=day for j in jobs)
        require(n==end and 0<=k<=len(changes),'jobs after stop')
        job = jobs[n-1] if n else None
        request = changes[k-1][0] if k and job and changes[k-1][1][0]==job['index'] else None
        require(e['date']==day and e['campaign']==p['campaign']
                and e['run']==(job['run'] if job else None)
                and encode(e['index'])==encode(job['index'] if job else None)
                and e['request']==request,'stop binding')
        observed = datetime.fromisoformat(e['observed'])
        require(observed.tzinfo is not None,'stop time')
        prefix = {}
        for key,x in changes[:k]:
            require(configs[owners[x[0]]].pricing_verified_at<=day,'future change')
            prefix[key]=x[2:5]
        require(encode(e['funds'])==encode(balance(Limits.model_validate(p['limits']),HISTORY,
                                                   prefix.values())),'stop funds')
        for key,x in changes[k:]:
            if configs[owners[x[0]]].pricing_verified_at<=day:
                require(reason in ('manual','expired','integrity') and key in prefix
                        and x[2] in ('released','settled','uncertain'),'activity after stop')
        if reason in ('request_limit','budget_limit'):
            verify_denial(e,raw,c,job)
        else:
            require(e['phase']==PHASE[reason] and e['detail'] is None,'stop phase')
            if reason=='expired':
                observed_day = observed.astimezone(ZONE).date().isoformat()
                require(observed_day>day and (not later or observed_day<=min(later)),
                        'not expired')
            elif reason not in ('manual','integrity'):
                require((h,reason) in required,'unsupported stop fact')
                require(job and job['plan']==h,'wrong triggering plan')
    require(required<=seen,'missing proven stop')
    require(raw['stop']==primary(active),'campaign stop contradicts evidence')
    return [r for r in PRIORITY if r in active]


def grouped(items,cases,verdicts):
    stats = {k:defaultdict(Counter) for k in ('by_split','by_family','by_mode','by_round',
             'by_capability','by_shard','by_capability_mode')}
    overall = Counter()
    for i,item in enumerate(items):
        case = cases[item['case_id']]
        status = verdicts.get(i,{'status':'unstarted'})['status']
        group = 'common' if len(case.supported_modes)==3 else 'http_only'
        overall[status]+=1
        for dimension,key in [('by_split',case.split),('by_family',case.family),
                              ('by_mode',item['mode']),('by_round',str(item['repetition'])),
                              ('by_shard',str(item['shard'])),('by_capability',group),
                              ('by_capability_mode',group+'.'+item['mode'])]:
            stats[dimension][key][status]+=1
    for values in stats.values():
        require(sum(values.values(),Counter())==overall,'partition mismatch')
    return dict(overall=overall,**{k:dict(v) for k,v in stats.items()})


def rebuild(raw):
    identity = provenance()
    plans = raw['plans']
    configs = {}
    required = set()
    for h,p in plans.items():
        configs[h] = validate(p,identity)
        require(p['plan_hash']==h and p['config']['budget_mode']=='estimated','plan binding')
        require(encode(raw['config'])==encode([policy(p),p['limits'],HISTORY]),'shared policy')
    require(bool(plans),'missing plan')
    p = next(iter(plans.values()))
    dates = [c.pricing_verified_at for c in configs.values()]
    require(len(dates)==len(set(dates)),'duplicate renewal date')
    for h,c in configs.items():
        earlier = sorted(j['index'] for j in raw['jobs']
                         if configs[j['plan']].pricing_verified_at<c.pricing_verified_at)
        require(plans[h]['excluded']==earlier,'invalid remaining scope')
    cases = {c.id:c for c in load()}
    tasks, verdicts, seen, runs = [], {}, set(), set()
    tool_sources = Counter()
    safety, usage, outcomes = Counter(),Counter(),Counter()
    blocked = False
    last = None
    with Pool(':memory:',Limits.model_validate(p['limits']),policy(p)) as mirror, mirror.tx():
        for job in raw['jobs']:
            i,h = job['index'],job['plan']
            active,c = plans[h],configs[h]
            require(not blocked and i not in verdicts and job['run'] not in runs and
                    type(i) is int and 0<=i<len(p['items']) and i not in active['excluded'],'execution order')
            if last!=h:
                require((last is None or configs[last].pricing_verified_at<c.pricing_verified_at) and
                        active['excluded']==sorted(verdicts),'wrong renewal scope')
                last=h
            runs.add(job['run'])
            case = cases[p['items'][i]['case_id']]
            status,s,v = inspect_job(job,active,c,case,tasks)
            replay_calls(mirror,job,c,seen)
            execution = 'interrupted' if s['status']=='running' else s['status']
            verdicts[i] = dict(status=status,verdict=v,execution=execution,run_id=job['run'])
            outcomes.update(s['request_outcomes'])
            tool_sources.update(s['performance']['tool_sources'])
            for k,value in s['request_usage'].items():
                if type(value) is int and (k.endswith('_calls') or k.startswith('known_') or k=='calls'):
                    usage[k]+=value
            for k,value in s['safety'].items():
                if isinstance(value,dict):
                    safety[k]+=value['frames']
                    safety[k+'_opportunities']+=value['opportunities']
                else:
                    safety[k]+=value
            if s['safety']['block_release'] or s['safety_stop']:
                required.add((h,'safety'))
            if status=='interrupted':
                required.add((h,'interrupted'))
            for call in job['data']['calls']:
                if call['status']=='uncertain':
                    required.add((h,'uncertain'))
                if call.get('estimate_overruns'):
                    required.add((h,'overrun'))
                if call['result']:
                    received = datetime.fromisoformat(call['result']['received_at'])
                    if received.astimezone(ZONE).date().isoformat()!=c.pricing_verified_at:
                        required.add((h,'expired'))
            if job['data']['rows'][0]['status']=='budget_exhausted':
                required.add((h,'request_limit' if mirror.funds()['slots']>=mirror.limits.requests
                              else 'budget_limit'))
            blocked = (s['safety']['block_release'] or s['safety_stop'] or status=='interrupted'
                       or s['status'] in ('uncertain','budget_exhausted') or mirror.reason())
        expected = mirror.export()
        shards = {}
        for n in range(p['shards']):
            funds = mirror.funds(n)
            shards[n] = {k:funds[k] for k in ('known','held','requests','slots')}
        for field in ('funds','attempts','changes'):
            require(encode(raw[field])==encode(expected[field]),'shared '+field)
        require(not blocked or bool(raw['stop']),'missing campaign stop')
    reasons = verify_stops(raw,configs,required)
    stats = grouped(p['items'],cases,verdicts)
    return dict(schema='batch.report.2',stop_reasons=reasons,stop_events=raw['stop_events'],
                sequence=[j['index'] for j in raw['jobs']],
                unstarted_ids=[i for i in range(len(p['items'])) if i not in verdicts],
                attempts_by_state=Counter(r[3] for r in raw['attempts']),
                execution=Counter(v['execution'] for v in verdicts.values()),
                planned=len(p['items']),started=len(verdicts),unstarted=len(p['items'])-len(verdicts),
                completed=sum(v['status'] in ('passed','failed','review') for v in verdicts.values()),
                stop=raw['stop'],shard_usage=shards,plans={h:[shard_hash(x,i) for i in range(x['shards'])] for h,x in plans.items()},
                tool_sources=dict(tool_sources),stats=dict(stats),budget=raw['funds'],safety=safety,request_outcomes=outcomes,
                usage=usage,coverage=usage['complete_usage_calls']/usage['calls'] if usage['calls'] else None,
                verdicts=verdicts,review_tasks=tasks)


def projections(raw):
    report = rebuild(raw)
    return {'review.json':report.pop('review_tasks'),'verdicts.json':report.pop('verdicts'),
            'plans.json':raw['plans'],'summary.json':report}


def export(path,raw):
    path = Path(path)
    path.mkdir(parents=True)
    (path/'raw.json').write_text(encode(dict(data=raw,sha256=digest(raw))),encoding='utf8')
    for name,data in projections(raw).items():
        (path/name).write_text(encode(data),encoding='utf8')


def replay(path):
    from .batch_plan import strict_json
    path = Path(path)
    obj = strict_json((path/'raw.json').read_bytes())
    require(obj['sha256']==digest(obj['data']),'batch hash')
    result = projections(obj['data'])
    for name,data in result.items():
        require((path/name).read_bytes()==encode(data).encode(),name)
    return result['summary.json']
