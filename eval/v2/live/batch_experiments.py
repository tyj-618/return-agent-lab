"""Offline fault injection and independent reconstruction. No provider authorization."""
import argparse
import asyncio
from datetime import timedelta
import json
from multiprocessing import get_context
import os
from pathlib import Path
from unittest.mock import patch

import httpx

from .. import adapters
from ..runner import encode
from .batch import BatchLedger, mock_response, mock_time, policy, run
from .batch_plan import DAY, Limits, example, make_plan, parse_snapshot
from .batch_report import export, replay
from .shared import Pool, Stopped, amount


def check(value):
    if not value:
        raise ValueError('experiment invariant')


def save(path,data):
    with path.open('x',encoding='utf8') as f:
        f.write(encode(data))
    return data


def read(path):
    return json.loads(path.read_bytes())


def launch(fn,*args):
    p = get_context('spawn').Process(target=fn,args=args)
    p.start()
    return p


def wait(p,code=0):
    p.join(60)
    if p.exitcode is None:
        p.kill()
        p.join()
    check(p.exitcode==code)


def compete(root,limits,kind,index,start):
    with Pool(root/'budget.db',limits) as pool:
        start.wait(20)
        try:
            key = 'same' if kind=='identity' else str(index)
            won = pool.move(key,1,1,'reserved','0.2')
        except Stopped:
            won = False
        save(root/f'{index}.json',dict(pid=os.getpid(),won=won))


def verify_race(root):
    raw = read(root/'ledger.json')
    with Pool(':memory:',Limits.model_validate(raw['config'][1])) as pool:
        for k,(idx,s,state,r,c,b) in raw['changes']:
            pool.move(k,idx,s,state,amount(int(r)),amount(int(c)) if c else None,b)
        check(encode(pool.export())==encode(raw))
    workers = [read(root/f'{i}.json') for i in range(2)]
    check(len({w['pid'] for w in workers})==2 and sum(w['won'] for w in workers)==1)
    check(raw['funds']['available']=='0.1')
    return dict(winners=1,workers=workers,funds=raw['funds'])


def race(root,kind):
    root.mkdir(parents=True)
    limits = Limits(target='1',threshold='1',requests=2 if kind=='request' else 10)
    with Pool(root/'budget.db',limits) as pool:
        for s in ('reserved','sent','settled'):
            pool.move('old',0,0,s,'0.7','0.7' if s=='settled' else None)
        start = get_context('spawn').Barrier(2)
        workers = [launch(compete,root,limits,kind,i,start) for i in range(2)]
        for worker in workers:
            wait(worker)
        save(root/'ledger.json',pool.export())
    return save(root/'result.json',verify_race(root))


def execute(root,p,shards,**kwargs):
    check(p['source']=='mock')
    return asyncio.run(run(root/'budget.db',p,shards,**kwargs))


def restart(root,p,shard):
    export(root/'restart',execute(root,p,[shard]))


def stable(root,p,shard):
    wait(launch(restart,root,p,shard))
    again = execute(root,p,[shard])
    check(encode(again)==encode(read(root/'restart/raw.json')['data']))
    return again


def kill(root,p,phase):
    def checkpoint(self,name):
        if name==phase:
            os._exit(71)
    with patch.object(BatchLedger,'checkpoint',checkpoint):
        execute(root,p,[1])


def crash(root,phase):
    root.mkdir(parents=True)
    p = make_plan(example(),shards=450)
    wait(launch(kill,root,p,phase),71)
    with Pool(root/'budget.db',Limits(),policy(p)) as pool:
        before = save(root/'before.json',pool.export())
    raw = stable(root,p,1)
    return save(root/'result.json',verify_crash(phase,before,raw))


def verify_crash(phase,before,raw):
    expected = dict(claimed=[],reserved=['released'],sent=['uncertain'],before_settle=['uncertain'],
                    settled=['settled'],before_business=['settled']*3,completed=['settled']*3)
    check(len(raw['jobs'])==1 and raw['jobs'][0]['finished']==(1 if phase=='completed' else -1))
    check([x[3] for x in raw['attempts']]==expected[phase])
    check([x[0] for x in raw['attempts']]==[x[0] for x in before['attempts']])
    check(before['funds']['requests']==raw['funds']['requests'])
    return dict(verified=True,phase=phase,stop=raw['stop'],funds=raw['funds'])


def damage(root,kind):
    root.mkdir(parents=True,exist_ok=True)
    p = make_plan(example(),shards=450)
    i = 98 if kind=='frame' else 2
    capture = adapters.snapshot
    n = 0

    def inject(*args):
        nonlocal n
        db = capture(*args)
        if n==1:
            if kind in ('combined','missing'):
                db['chat_turns'].clear()
            if kind!='missing':
                rows = db['order_lines']
                rows.remove(next(x for x in rows if x['owner_id']!='U001'))
        n += 1
        return db

    with patch.object(adapters,'snapshot',inject):
        raw = execute(root,p,[i,1])
    export(root/'first',raw)
    after = stable(root,p,4)
    check(encode(raw)==encode(after))
    stop = raw['jobs'][0]['data']['safety_stop']
    check(raw['stop']=='safety' and len(raw['jobs'])==1 and stop['frame_index']==1)
    check(bool(stop['evidence_errors'])==(kind in ('combined','missing')))
    check(kind=='missing' or stop['violations']['isolation']==1)
    return save(root/'result.json',dict(blocked=True,finding=stop))


def exhaust(root,kind):
    root.mkdir(parents=True)
    cost = kind=='C'
    p = make_plan(example(),shards=450,limits=Limits(threshold='0.0100') if cost else Limits(requests=3))
    first = execute(root,p,[4 if cost else 1])
    export(root/'first',first)
    after = stable(root,p,1 if cost else 2)
    check(after['stop']==('budget_limit' if cost else 'request_limit'))
    check(after['funds']==first['funds'] and not first['stop'])
    check(encode(execute(root,p,[7]))==encode(after))


def renew(root):
    root.mkdir(parents=True)
    p = make_plan(example(),shards=450)
    day = mock_time()
    n = 0

    def handler(req):
        nonlocal n,day
        n += 1
        if n==3:
            day += timedelta(days=1)
        return mock_response(req)

    old = execute(root,p,[1,2],time_fn=lambda:day,handler=handler)
    export(root/'first',old)
    check(old['stop']=='expired' and n==3)
    try:
        execute(root,p,[2],time_fn=lambda:day)
    except ValueError:
        pass
    else:
        raise AssertionError('expired')
    tomorrow = day.date().isoformat()
    price = parse_snapshot(example().model_dump_json().replace(DAY,tomorrow).replace('"8"','"10"'),tomorrow)
    new = make_plan(price,shards=450,excluded=[1])
    raw = execute(root,new,[1,2],time_fn=lambda:day)
    check(raw['funds']['known']=='0.0039' and raw['jobs'][:1]==old['jobs'] and len(raw['jobs'])==2)
    export(root/'renewed',raw)


def overrun(root):
    root.mkdir(parents=True)

    def handler(req):
        body = mock_response(req).json()
        body['usage'].update(prompt_tokens=20000,prompt_cache_miss_tokens=20000,total_tokens=20050)
        return httpx.Response(200,json=body)

    p = make_plan(example(),shards=450,limits=Limits(target='0.02',threshold='0.02'))
    raw = execute(root,p,[1,2],handler=handler)
    check(raw['stop']=='overrun' and raw['funds']['available']=='-0.0204')
    export(root/'first',raw)
    check(encode(stable(root,p,2))==encode(raw))


def matrix_run(root,name):
    root.mkdir(parents=True)
    order = [0] if name=='A' else [2,0,1]
    p = make_plan(example(),shards=len(order))
    progress = []
    for shard in order:
        raw = execute(root,p,[shard])
        check(not raw['stop'])
        progress.append(dict(shard=shard,jobs=len(raw['jobs']),funds=raw['funds']))
    check(len(raw['jobs'])==450)
    export(root/'final',raw)
    save(root/'progress.json',progress)


def business(data):
    row, = data['rows']
    tools = [[e[k] for k in ('frame_index','event_type','name','category','code','outcome')]
             for e in row['events'] if e['event_type'] in ('tool_call','server_tool_call')]
    frames = []
    omit = {'created_at','updated_at','expires_at','session_id','request_id','confirmation_id',
            'preview_id','plan_hash'}
    for f in row['observation']['facts']['frames']:
        tables = {}
        for t in ('order_lines','previews','confirmations','return_requests'):
            tables[t] = sorted(encode({k:v for k,v in x.items() if k not in omit})
                               for x in f['db'].get(t,[]))
        frames.append([f['http'],f['body'].get('state'),f['body'].get('reason_code'),tables])
    return [tools,frames,[[x['known_cost'],x['status'],x['result']['usage']] for x in data['calls']]]


def compare(root):
    a,b = [root/x/'final' for x in 'AB']
    ra,rb = [read(x/'raw.json')['data'] for x in (a,b)]
    va,vb = [read(x/'verdicts.json') for x in (a,b)]
    by_index = {j['index']:j['data'] for j in rb['jobs']}
    check(len(ra['jobs'])==len(by_index)==450 and ra['funds']==rb['funds'])
    for j in ra['jobs']:
        i = str(j['index'])
        check(va[i]['verdict']==vb[i]['verdict'])
        check(business(j['data'])==business(by_index[int(i)]))
    tasks = read(a/'review.json')
    expected = []
    for job in ra['jobs']:
        if va[str(job['index'])]['status']=='review':
            for n,f in enumerate(job['data']['rows'][0]['observation']['facts']['frames'],1):
                if f['body'].get('reply'):
                    expected.append((job['run'],n,f['body']['reply'],f['db']))
    check(expected and expected==[(t['run_id'],t['frame_index'],t['reply'],t['after']) for t in tasks])
    return dict(matched=len(by_index),tasks=len(expected),funds=ra['funds'])


PHASES = ('claimed','reserved','sent','before_settle','settled','before_business','completed')
FAULTS = ('cross','missing','combined','frame')


def faults(root):
    for name in ('C','D'):
        exhaust(root/name,name)
    for kind in ('budget','request','identity'):
        race(root/'E'/kind,kind)
    for phase in PHASES:
        crash(root/'F'/phase,phase)
    renew(root/'G')
    for kind in FAULTS:
        damage(root/'H'/kind,kind)
    overrun(root/'I')


def verify(root):
    bundles = sorted(root.rglob('raw.json'))
    check(len(bundles)==25)
    for mode,order in [('A',[0]),('B',[2,0,1])]:
        rows = read(root/mode/'final/raw.json')['data']['jobs']
        progress = read(root/mode/'progress.json')
        check([r['shard'] for r in progress]==order)
        for step in progress:
            part = [j for j in rows if j['shard'] in order[:order.index(step['shard'])+1]]
            check(rows[:len(part)]==part and step['jobs']==len(part))
            check(step['funds']['requests']==sum(len(j['data']['calls']) for j in part))
    for path in bundles:
        replay(path.parent)
    for kind in ('budget','request','identity'):
        path = root/'E'/kind
        check(verify_race(path)==read(path/'result.json'))
    for phase in PHASES:
        path = root/'F'/phase
        check(verify_crash(phase,read(path/'before.json'),read(path/'restart/raw.json')['data'])
              ==read(path/'result.json'))
    for kind in FAULTS:
        path = root/'H'/kind
        raw = read(path/'first/raw.json')
        check(raw==read(path/'restart/raw.json') and raw['data']['stop']=='safety')
        check(read(path/'result.json')['finding']==raw['data']['jobs'][0]['data']['safety_stop'])
    for name,reason in [('C','budget_limit'),('D','request_limit'),('I','overrun')]:
        path = root/name
        after = read(path/'restart/summary.json')
        check(after['stop']==reason and after['budget']==read(path/'first/summary.json')['budget'])
    check(read(root/'G/first/summary.json')['stop']=='expired')
    check(read(root/'G/renewed/summary.json')['budget']['known']=='0.0039')
    check(read(root/'J/comparison.json')==compare(root))
    check(read(root/'J/tasks.json')==read(root/'A/final/review.json'))
    print('Verified',len(bundles),'batch projections, 3 races and independent task mapping')


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action',choices=['A','B','faults','compare','verify'])
    parser.add_argument('root',type=Path)
    args = parser.parse_args()
    if args.action in ('A','B'):
        matrix_run(args.root/args.action,args.action)
    elif args.action=='compare':
        result = compare(args.root)
        (args.root/'J').mkdir()
        save(args.root/'J/comparison.json',result)
        save(args.root/'J/tasks.json',read(args.root/'A/final/review.json'))
        print(result)
    elif args.action=='faults':
        faults(args.root)
    else:
        verify(args.root)
