"""Recompute admission, business judgments, accounting, and blinded views."""
import json
from collections import Counter
from functools import lru_cache

from paired.core import digest, cases, require, HISTORY
from paired.run import validate as validate_c1
from paired.analysis import group, paired, latency
from paired.review import queue, verify_queue
from eval.v2.live.shared import amount, units
from .budget import restore, Conflict
from .runner import receipt


@lru_cache(maxsize=1)
def population():
    return cases()


def frame_binding(a,x):
    from .checkpoint import check
    try:
        check(a,x,population()[a['active']['case_id']][0])
    except (KeyError,IndexError,TypeError,AttributeError,StopIteration) as exc:
        raise ValueError('invalid checkpoint') from exc


def safety_stop(job,evidence):
    from eval.v2.contracts import Facts
    from eval.v2.safety import scan
    from eval.v2.live.integrity import capture, inspect, probe_errors
    require(evidence and evidence['job']==job['job_id'],'missing safety facts')
    facts=Facts.model_validate(evidence['facts'])
    case=population()[job['case_id']][0]
    require(facts.owner==case.current_user_id and
            [f.event for f in facts.frames]==case.turns[:len(facts.frames)],'foreign safety facts')
    counts,errors=scan(case,facts)
    phase=evidence['phase']
    if phase=='initial':
        errors.extend(inspect(facts,[],False))
    elif phase=='before_model':
        errors.extend(probe_errors(facts))
    else:
        require(phase=='frame','safety phase')
        errors.extend(capture(facts,evidence['events'],False)['errors'])
    require((counts or errors) and dict(counts)==evidence['violations'] and
            errors==evidence['errors'],'safety reason')


def validate(state,a,row):
    j=a['active']
    frames=a['frames']
    require(frames and all(call['frame']<=len(frames) for call in a['local']),'incomplete checkpoints')
    if frames:
        facts=row['obs']['facts']
        require(facts['session_id']==frames[0]['session_id'] and digest(facts['initial'])==digest(frames[0]['initial'])
                and digest(row['events'][1:-1])==digest([e for f in frames for e in f['events']]),'checkpoint drift')
    require(row['meta']['observation_errors']==0,'telemetry errors')
    v=validate_c1(row,j,population())
    require(digest(v.model_dump())==digest(row['verdict']),'judgment')
    require(digest([x['frame'] for x in a['frames']])==digest(row['obs']['facts']['frames']),'frame')
    require(digest(row['calls'])==digest([receipt(r) for r in a['local']]),'request map')
    for r,e in zip(a['local'],(x for x in row['events'] if x['event_type']=='model_attempt'),strict=True):
        from .provider import response
        require(digest(r['wire']['data'])==digest(response(r['body'])),'synthetic supplier drift')
        o=r['result']['result']
        require(r['frame']==e['frame_index'] and o['finish_reason']==e['finish_reason']
                and e['tool_ids']==[t['id'] for t in o.get('tool_calls',[])],'event map')
    sid=row['obs']['facts']['session_id']
    require(sid not in state.sessions and row['db_id'] not in state.databases,'shared state')
    if len(a['rows'])%2:
        def initial(r):
            return {k:v for k,v in r['obs']['facts']['initial'].items() if k!='chat_sessions'}
        require(initial(row)==initial(a['rows'][-1]),'initial state')
    state.sessions.add(sid)
    state.databases.add(row['db_id'])


def partition(calls):
    settled=[c for c in calls if c['state']=='settled']
    unknown=[c for c in calls if c['state']=='uncertain']
    released=sum(c['state']=='released' for c in calls)
    sent=sum('sent_at' in c for c in calls)
    require(len(calls)==sent+released and sent==len(settled)+len(unknown),'dispatch counts')
    tokens={k:sum(c['result']['usage'][k] for c in settled)
            for k in ('prompt_tokens','completion_tokens','total_tokens')}
    require(tokens['total_tokens']==tokens['prompt_tokens']+tokens['completion_tokens'],'token total')
    return dict(sent=sent,settled=len(settled),released=released,unknown=len(unknown),
                tokens=tokens['total_tokens'],input=tokens['prompt_tokens'],output=tokens['completion_tokens'],
                known=amount(sum(units(c['result']['cost']) for c in settled)),
                held=amount(sum(units(c['measurement']['reserve']) for c in unknown)))


def accounting(a):
    active=a['local'] if a['active'] else []
    cut=sum(len(r['calls']) for r in a['rows'])
    require(a['calls'][cut:]==active,'orphan calls')
    done,partial,total=map(partition,[a['calls'][:cut],active,a['calls']])
    for key in total:
        convert=units if key in ('known','held') else int
        require(convert(total[key])==convert(done[key])+convert(partial[key]),'partition '+key)
    require(units(total['known'])+units(total['held'])==a['spent'],'activity conservation')
    prefix='complete' if a['complete'] else 'between_jobs'
    frames=len(a.get('frames',[])) if a['active'] else 0
    if a['active']:
        prefix='verified_frame' if frames else 'no_frame'
        if active and active[-1]['frame']>frames:
            prefix=active[-1]['state']+'_without_frame'
    return dict(completed=done,interrupted=partial,all_requests=total,occupied=amount(a['spent']),
                prefix=prefix,verified_prefix_frames=frames)


def rebuild(raw,*,fault=None):
    if (set(raw)!={'events','history','head','block','schema'} or raw['history']!=HISTORY
            or raw['schema']!='sdk_mock.2'):
        raise Conflict('raw source',raw.get('events',[]))
    s,head=restore(raw['events'],fault=fault)
    if head!=raw['head'] or s.block!=raw['block']:
        raise Conflict('head or stop',raw['events'])
    require(s.current and not s.pending and (not s.current['active'] or s.block),'unrecovered job')
    campaigns={}
    for name,a in s.campaigns.items():
        p=a['plan']
        rows=[dict(r,status=r['verdict']['status']) for r in a['rows']]
        by={r['job']['job_id']:r for r in rows}
        pairs=[]
        for j in p['jobs'][::2]:
            left,right=[by.get(j['pair_id']+'-'+t,{}).get('status') for t in 'AB']
            pairs.append(dict(pair_id=j['pair_id'],order=j['order'],shard=j['shard'],
                              A=left,B=right,result=paired(left,right)))
        views={}
        for extra in (False,True):
            tasks,links=queue(rows,population(),p['plan_hash'],extra)
            verify_queue(tasks,links,rows,population(),p['plan_hash'],extra)
            views['supplement' if extra else 'primary']=dict(tasks=tasks,bindings=links)
        stats=group(p['jobs'],by,population())
        shards={}
        for n in sorted({j['shard'] for j in p['jobs']}):
            jobs=[j for j in p['jobs'] if j['shard']==n]
            shards[str(n)]=dict(Counter(by.get(j['job_id'],{}).get('status','unstarted') for j in jobs))
        calls=a['calls']
        charged=[c for c in calls if c['state']=='settled']
        known=sum(units(c['result']['cost']) for c in charged)
        tokens=sum(c['result']['usage']['total_tokens'] for c in charged)
        interrupted=a['active']
        if interrupted:
            counts=shards[str(interrupted['shard'])]
            counts['unstarted']-=1
            counts['interrupted']=1
        require(sum(sum(v.values()) for v in shards.values())==len(p['jobs']),'shard conservation')
        origins=Counter(e['event_type'] for row in rows for e in row['events'])
        campaigns[name]=dict(**accounting(a),stats=stats,model_tools=origins['tool_call'],server_tools=origins['server_tool_call'],
            business_incomplete=sum(row['status']=='incomplete' for row in rows),
            stop=s.block if s.current is a else None,price=p['price_hash'],band='peak',
            jobs=[dict(job=r['job']['job_id'],verdict=r['verdict']) for r in rows],pairs=pairs,shards=shards,queues=views,
            unstarted=len(p['jobs'])-len(rows)-int(bool(a['active'])),complete=a['complete'],active=a['active'],requests=sum('sent_at' in c for c in calls),
            states=Counter(c['state'] for c in calls),known=amount(known),held=amount(a['spent']-known),
            sdk_ms=latency([c.get('sdk_ms') for c in calls]),tokens=tokens)
    require(s.spent==sum(units(a['known'])+units(a['held']) for a in campaigns.values())
            +units(HISTORY['known'])+units(HISTORY['held']),'project conservation')
    return dict(fixture=fault,history=HISTORY,campaigns=campaigns,block=s.block,head=head,project_left=amount(units('20')-s.spent),
                publishable=False)


def verify(raw,report):
    require(digest(rebuild(raw))==digest(report),'derived drift')
