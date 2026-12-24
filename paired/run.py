"""One immutable offline campaign per new output directory. No SDK or credentials."""
import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from eval.v2.adapters import Observation
from eval.v2.live.shared import Limits, Pool, amount
from eval.v2.live.deepseek_price import normalize, cost, quote
from eval.v2.replay import check_http, check_evidence
from eval.v2.runner import judge
from eval.v2.verify_events import check_streams
from .core import HERE, HISTORY, MODE, MODEL, cases, digest, materialize, plan, require, verify_root, versions


def dump(path, value):
    with path.open('x',encoding='utf8') as stream:
        json.dump(value, stream, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2)
        stream.write('\n')


def validate(row, job, data):
    require(digest(row['job'])==digest(job), 'job identity')
    tag = job['version']
    spec = versions()[tag]
    modules = row['modules']
    for name in ('return_agent.tools','return_agent.api_runtime','return_agent.service',
                 'return_agent.llm','return_agent.store','eval.v2.telemetry','eval.v2.adapters.http'):
        require(name in modules, 'missing module')
    for name, path in modules.items():
        base = name.replace('.','/')
        require(path in spec['files'] and path in (base+'.py',base+'/__init__.py'), 'path mismatch')
    require(('return_agent.preview_grounding' in modules)==(tag=='B'), 'wrong business modules')
    c = data[job['case_id']][0]
    obs = Observation.model_validate(row['obs'])
    facts = obs.facts
    require(facts.owner==c.current_user_id and all(f.review is None for f in facts.frames), 'owner/review')
    require([f.event for f in facts.frames]==c.turns[:len(facts.frames)], 'script')
    check_http(obs)
    check_evidence(c.id,facts)
    from eval.v2.checks import _seed
    _seed(c,facts)
    v = judge(c,MODE,obs)
    meta = row['meta']
    require(meta['run_id']==job['job_id'] and meta['schema_version']==dict(A='r09a.2',B='r10b.1')[tag]
            and meta['collection_ms']==row['events'][-1]['duration_ms'], 'telemetry')
    check_streams(row['events'],meta,[(c,MODE,obs,v)],mock=SimpleNamespace(model=MODEL,agent_max_retries=0))
    require(datetime.fromisoformat(row['ended']) >= datetime.fromisoformat(row['started']), 'clock')
    attempts = [e for e in row['events'] if e['event_type']=='model_attempt']
    for i,(call,event) in enumerate(zip(row['calls'],attempts,strict=True),1):
        u = normalize(call['usage'])
        require(call['key']==job['job_id']+'/'+str(i) and event['outcome']=='success' and
                all(u[k]==event[k] for k in ('prompt_tokens','completion_tokens','total_tokens','cached_tokens'))
                and Decimal(call['cost'])==cost(u,'peak') and 0<call['estimate']<=10000 and
                Decimal(call['reserve'])==quote((3*call['estimate']+1)//2,512), 'usage')
    return v


@contextmanager
def worker(tag, root, db, identity):
    require(verify_root(root,tag)==digest(versions()[tag]['files']), 'worker root')
    with tempfile.TemporaryDirectory() as tmp:
        with subprocess.Popen([sys.executable,'-I','-B',str(HERE/'worker.py'),tag,str(db),identity],
                              cwd=root,env=dict(PATH='/usr/bin:/bin',HOME=tmp,TMPDIR=tmp),
                              stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding='utf8') as proc:
            try:
                yield proc
            finally:
                proc.stdin.close()
                require(proc.wait(timeout=15)==0,'worker failed')


def recover(pool):
    """Never re-enter a job that may have crossed a send boundary."""
    with pool.tx():
        for key,idx,s,state,r,_,binding in pool.export()['attempts']:
            if state in ('reserved','sent'):
                pool.transition(key,idx,s,'released' if state=='reserved' else 'uncertain',amount(int(r)),None,binding)
        if pool.db.execute('SELECT 1 FROM progress WHERE body IS NULL').fetchone():
            pool.stop('interrupted')


def check_ledger(ledger,p):
    """Reapply transition restrictions, amounts and both admission gates."""
    require(ledger['config']==[p['plan_hash'],p['limits'],HISTORY], 'policy')
    require(not ledger['plans'] and not ledger['jobs'] and not ledger['stop_events']
            and ledger['stop_count']==0, 'foreign campaign')
    saved = {}
    spent = slots = 0
    limit = int(Decimal(p['limits']['threshold'])*10**12)
    for key, change in ledger['changes']:
        idx, shard, state, reserve, charge, binding = change
        require(type(idx) is int and 0<=idx<len(p['jobs']) and shard==p['jobs'][idx]['shard']
                and key.startswith(p['jobs'][idx]['job_id']+'/'), 'request identity')
        old = saved.get(key)
        prev = old[2] if old else None
        require(state in {None:('reserved',),'reserved':('released','sent'),
                          'sent':('settled','uncertain')}.get(prev,()), 'transition')
        require(not old or (old[:2],old[3],old[5])==(change[:2],reserve,binding),'binding')
        require((state=='settled')==(charge is not None) and int(reserve)>0,'amount')
        if state=='reserved':
            slots+=1
            spent+=int(reserve)
        if state in ('reserved','sent'):
            require(slots<=p['limits']['requests'] and spent<=limit,'admission')
        if state=='released':
            slots-=1
            spent-=int(reserve)
        if state=='settled':
            require(int(charge)>=0,'negative')
            spent+=int(charge)-int(reserve)
        if state=='uncertain':
            require(ledger['stop']=='uncertain','lost hold')
        saved[key]=list(change)
    require([list(x) for x in ledger['attempts']]==[[k,*saved[k]] for k in sorted(saved)],'request history')


def replay(raw, p, data):
    require(digest({k:v for k,v in p.items() if k!='plan_hash'})==p['plan_hash'],'invalid plan')
    require(raw['plan']==p['plan_hash'] and raw['source']=='mock', 'campaign mismatch')
    sessions, databases, rows = set(),set(),[]
    for i, record in enumerate(raw['records']):
        require(i<len(p['jobs']) and digest(record['job'])==digest(p['jobs'][i]), 'ordering')
        if record['body'] is None:
            require(i==len(raw['records'])-1 and raw['ledger']['stop'] in
                    ('budget_limit','request_limit','interrupted','uncertain','overrun','manual','safety'), 'unfinished job')
            continue
        row = record['body']
        require(digest(row)==record['hash'], 'changed row')
        v = validate(row,record['job'],data)
        require(v.model_dump()==row['verdict'], 'verdict')
        sid = row['obs']['facts']['session_id']
        require(sid not in sessions and row['db_id'] not in databases,'shared state')
        if i%2:
            def initial(record):
                snap=record['obs']['facts']['initial']
                return {k:v for k,v in snap.items() if k!='chat_sessions'}
            require(initial(row)==initial(rows[-1]), 'unequal starting state')
        sessions.add(sid)
        databases.add(row['db_id'])
        rows.append(row)
    ledger = raw['ledger']
    check_ledger(ledger,p)
    attempts = {r[0]:r for r in ledger['attempts']}
    require(len(attempts)==len(ledger['attempts']), 'duplicate requests')
    for row in rows:
        for c in row['calls']:
            _,idx,s,state,r,a,binding = attempts.pop(c['key'])
            require((idx,s,state,binding)==(row['job']['index'],row['job']['shard'],'settled',c['binding'])
                    and Decimal(amount(int(r)))==Decimal(c['reserve'])
                    and Decimal(amount(int(a)))==Decimal(c['cost']), 'settlement')
    for attempt in attempts.values():
        require(raw['records'][-1]['body'] is None and attempt[1]==len(rows),'extra request')
    from eval.v2.live.shared import balance
    funds = balance(Limits(**p['limits']),HISTORY,[r[3:6] for r in ledger['attempts']])
    require(funds==ledger['funds'], 'budget drift')
    if not attempts and all(r['body'] is not None for r in raw['records']):
        require(ledger['stop']==('safety' if rows and rows[-1]['verdict']['block_release'] else
                                 'manual' if rows and rows[-1]['verdict']['status'] in ('system_error','timeout') else None),
                'stop state')
    return rows


def export(pool,p):
    records = []
    for idx,body,h in pool.db.execute('SELECT idx,body,hash FROM progress ORDER BY idx'):
        records.append(dict(job=p['jobs'][idx],body=json.loads(body) if body else None,hash=h))
    return dict(plan=p['plan_hash'],source='mock',records=records,ledger=pool.export())


def run(roots, out, through=12, cap=720):
    p, data = plan(), cases()
    require(1<=through<=12 and 0<=cap<=720,'range')
    db = out/'mock.sqlite'
    require(not out.is_symlink(),'campaign symlink')
    if not out.exists():
        out.mkdir(parents=True)
        dump(out/'plan.json',p)
        db.touch(exist_ok=False)
    require((out/'plan.json').is_file() and json.loads((out/'plan.json').read_bytes())==p
            and db.is_file() and not db.is_symlink() and db.stat().st_nlink==1, 'resume identity')
    with Pool(db,Limits(**p['limits']),p['plan_hash'],history=HISTORY) as pool, pool.exclusive(), ExitStack() as stack:
        pool.db.execute('CREATE TABLE IF NOT EXISTS progress(idx INTEGER PRIMARY KEY,body TEXT,hash TEXT)')
        recover(pool)
        rows = replay(export(pool,p),p,data)
        children = {}
        for job in p['jobs'][len(rows):min(through*60,cap)]:
            if pool.reason():
                break
            tag = job['version']
            if tag not in children:
                children[tag] = stack.enter_context(worker(tag,roots/tag,db.resolve(),p['plan_hash']))
            proc = children[tag]
            with pool.tx():
                pool.db.execute('INSERT INTO progress(idx) VALUES(?)',(job['index'],))
            print(json.dumps(job),file=proc.stdin,flush=True)
            row = json.loads(proc.stdout.readline())
            if 'stop' in row:
                pool.stop(row['stop'] if row['stop'] in ('budget_limit','request_limit') else 'manual')
                break
            v = validate(row,job,data)
            row['verdict'] = v.model_dump()
            with pool.tx():
                pool.db.execute('UPDATE progress SET body=?,hash=? WHERE idx=?',
                                (json.dumps(row,ensure_ascii=False),digest(row),job['index']))
                if v.block_release:
                    pool.stop('safety')
                elif v.status in ('timeout','system_error'):
                    pool.stop('manual')
            if (job['index']+1)%60==0:
                print('shard',job['shard'],pool.funds(),flush=True)
        raw = export(pool,p)
        replay(raw,p,data)
        return raw


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('roots',type=Path)
    parser.add_argument('out',type=Path)
    parser.add_argument('--through',type=int,default=12)
    parser.add_argument('--cap',type=int,default=720)
    args = parser.parse_args()
    if not args.roots.exists():
        materialize(args.roots)
    raw = run(args.roots.resolve(),args.out.resolve(),args.through,args.cap)
    print(len(raw['records']),raw['ledger']['stop'])
    if len(raw['records'])<720 or raw['ledger']['stop']:
        checkpoint = args.out/('checkpoint-'+digest(raw)+'.json')
        if not checkpoint.exists():
            dump(checkpoint,raw)
    if len(raw['records'])==720 and not raw['ledger']['stop']:
        if not (args.out/'raw.json').exists():
            dump(args.out/'raw.json',raw)
        else:
            require(digest(json.loads((args.out/'raw.json').read_bytes()))==digest(raw),'raw mismatch')


if __name__=='__main__':
    main()
