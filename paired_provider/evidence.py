"""One reducer shared by SQLite admission, recovery and standalone evidence replay."""
import math
from collections import Counter

from paired.core import require, digest
from paired.run import validate
from paired_live.budget import State, admit, units, amount
from paired_live.plan import check_message
from paired_live.runner import receipt
from paired_live.replay import population
from eval.v2.live.deepseek_price import cost, normalize
from .authorization import candidate, instant, verify
from .provider import measurement, derive, strict_json


def check_row(s, a, row):
    frames, calls = a['frames'], a['local']
    require(frames and all(r['frame']<=len(frames) for r in calls), 'open requests')
    f = row['obs']['facts']
    require(f['session_id']==frames[0]['session_id'] and
            digest(f['initial'])==digest(frames[0]['initial']) and
            digest(f['frames'])==digest([x['frame'] for x in frames]) and
            digest(row['events'][1:-1])==digest([e for x in frames for e in x['events']]) and
            row['meta']['observation_errors']==0, 'checkpoint drift')
    require(digest(row['calls'])==digest([receipt(r) for r in calls]), 'receipts')
    # Frozen C1 validates its own peak-price projection. Never rewrite the ledger.
    projected = [dict(c, cost=str(cost(normalize(c['usage']), 'peak'))) for c in row['calls']]
    verdict = validate(dict(row,calls=projected), a['active'], population())
    require(digest(verdict.model_dump())==digest(row['verdict']), 'verdict')
    require(f['session_id'] not in s.sessions and row['db_id'] not in s.databases, 'isolation')
    if len(a['rows'])%2:
        prev = a['rows'][-1]['obs']['facts']['initial']
        require(all(prev[k]==v for k,v in f['initial'].items() if k!='chat_sessions'), 'pair seed')
    s.sessions.add(f['session_id'])
    s.databases.add(row['db_id'])


class Project(State):
    def __init__(self, identity, *, archive=None):
        super().__init__()
        self.archive = archive
        self.identity = identity
        self.nonces = set()
        self.last = self.grant = None
        self.head = digest(identity)
        self.count = 0

    def gate_at(self, stamp):
        t = instant(stamp)
        p = self.current['plan']
        c = self.grant['claims']
        if self.last and t<self.last:
            return 'clock_rollback'
        if not instant(c['begin'])<=t<instant(c['end']):
            return 'expired'
        if not p['effective']<=t.date().isoformat()<p['expires']:
            return 'price_expired'

    def apply_event(self, kind, x):
        require(not self.block, 'stopped')
        if kind=='open':
            require(not self.current or self.current['complete'], 'unfinished')
            scope = x['scope']
            deployment = None
            if self.archive is None:
                p = candidate(scope)
            else:
                p, deployment = self.archive(scope)
            c = verify(x['grant'], self.identity['public'], p, self.identity['ledger'],
                       self.head, self.identity['mode'], deployment=deployment)
            require(p['campaign'] not in self.campaigns and c['nonce'] not in self.nonces, 'reuse')
            self.nonces.add(c['nonce'])
            self.grant = x['grant']
            self.current = self.campaigns[p['campaign']] = dict(
                plan=p, spent=0, calls=[], rows=[], active=None, complete=False)
            require(not self.gate_at(x['time']), 'not currently authorized')
            self.last = instant(x['time'])
            return
        a, r = self.current, self.pending
        require(a and not a['complete'], 'inactive')
        j, p = a['active'], a['plan']
        if kind in ('begin','halt','frame'):
            super().apply(kind,x)
            return
        if kind=='end':
            require(not r and j, 'pending')
            check_row(self,a,x)
            a['rows'].append(x)
            a.update(active=None, complete=len(a['rows'])==len(p['jobs']))
            v = x['verdict']
            if v['block_release'] or v['evidence_errors'] or any(v['violation_counts'].values()):
                self.block = 'safety'
            if v['status'] in ('timeout','system_error'):
                self.block = 'system_error'
            return
        if kind=='stop':
            require(not r and x in ('revoked','expired','price_expired','clock_rollback',
                    'request_limit','budget_limit','project_limit','input_limit','interrupted'), 'stop')
            self.block = x
            return
        require(j, 'job')
        if kind=='reserved':
            i, n = len(a['frames'])+1, len(a['local'])+1
            b = x['body']
            require(not r and not self.gate_at(x['time']) and
                    digest(x)==digest(self.reservation(b,i,n,x['time'])), 'reservation identity')
            # Worker stores only the normalized function calls, not provider extensions.
            prior = []
            for prev in a['local']:
                o = prev['result']['result']
                m = dict(role='assistant',content=None)
                if 'tool_calls' in o:
                    m['tool_calls'] = [dict(id=c['id'],type='function',function=dict(
                        name=c['name'],arguments=c['arguments_raw'])) for c in o['tool_calls']]
                prior.append(dict(frame=prev['frame'],wire=dict(data=dict(choices=[dict(message=m)]))))
            check_message(dict(a,local=prior),i,b)
            delta = units(x['measurement']['reserve'])
            require(not self.denial(delta), 'budget')
            self.pending = dict(x,state=kind)
            a['calls'].append(self.pending)
            a['local'].append(self.pending)
            self.last = instant(x['time'])
        else:
            require(r and x['key']==r['key'], 'request identity')
            prior = r['state']
            reserve = units(r['measurement']['reserve'])
            delta = 0
            if kind=='sent':
                data = x['raw'].encode()
                require(prior=='reserved' and not self.gate_at(x['time']) and not self.denial(reserve,True)
                        and x['sha256']==digest(data) and len(data)==r['measurement']['input_bytes']
                        and digest(strict_json(data))==digest(r['body']), 'send boundary')
                self.last = instant(x['time'])
                r.update(sent_at=x['time'], serialized=x['raw'])
            elif kind=='dispatch_cancelled':
                require(prior=='sent' and type(x['revoked']) is int and x['revoked'] in (0,1),
                        'cancel state')
                temporal = self.gate_at(x['time'])
                reason = 'revoked' if x['revoked'] else temporal
                require(reason and digest(x)==digest(self.cancellation(reason,x['time'],x['revoked'])),
                        'cancellation proof')
                delta = -reserve
                self.pending = None
                self.block = kind
                r.update(cancelled=x, reason=reason)
                # Keep the original released accounting bucket, with explicit
                # cancellation provenance distinct from a pre-intent release.
                kind = 'released'
            elif kind=='response_recorded':
                if self.current['plan']['plan_hash'] not in ORIGINAL:
                    require('dispatch_at' in x and not self.gate_at(x['dispatch_at']), 'dispatch time')
                    self.last = instant(x['dispatch_at'])
                require(prior=='sent' and type(x['status']) is int and 100<=x['status']<=599
                        and math.isfinite(x['ms']) and x['ms']>=0, 'response state')
                r.update(response=x, sdk_ms=x['ms'])
            elif kind=='settlement':
                require(prior=='response_recorded', 'unrecorded')
                derived = derive(r)
                require(digest(x['derived'])==digest(derived), 'response derivation')
                r.update(**derived)
                result = r['result']
                if result['cost'] is None:
                    kind = self.block = 'disputed'
                else:
                    kind = 'settled'
                    delta = units(result['cost'])-reserve
                    usage = result['usage']
                    if delta>0 or usage['prompt_tokens']>r['measurement']['adjusted_input_tokens'] or usage['completion_tokens']>512:
                        self.block = 'overrun'
                    elif result['error']:
                        self.block = result['error']
                    elif x['sdk_error']:
                        self.block = 'sdk_error'
                r['sdk_error'] = x['sdk_error']
                t = instant(r['response']['received'])
                if t<self.last:
                    self.block = 'clock_rollback'
                self.last = max(t,self.last)
                self.pending = None
            elif kind in ('released','uncertain'):
                require(prior=={'released':'reserved','uncertain':'sent'}[kind], 'unsafe release')
                if kind=='released':
                    delta = -reserve
                self.pending = None
                self.block = kind
                r['reason'] = x['reason']
            else:
                raise ValueError('unknown transition')
            r['state'] = kind
        self.spent += delta
        a['spent'] += delta

    def cancellation(self, reason, stamp, revoked):
        r = self.pending
        return dict(key=r['key'],campaign=r['campaign'],job=r['job'],intent=self.head,
                    time=stamp,revoked=revoked,reason=reason,release=r['measurement']['reserve'])

    def reservation(self,b,i,n,stamp):
        p, j = self.current['plan'], self.current['active']
        return dict(key=digest([self.identity['ledger'],p['plan_hash'],j['job_id'],i,n]),
                    campaign=p['campaign'],job=j['job_id'],frame=i,seq=n,body=b,
                    binding=digest([j,b]),time=stamp,measurement=measurement(b))

    def denial(self,reserve,held=False):
        a = self.current
        d = reserve if held else 0
        return admit(a['plan'],amount(self.spent-d),amount(a['spent']-d),
                     len(a['calls'])-int(held),amount(reserve))

    def advance(self,event):
        k,x = event
        self.apply_event(k,x)
        self.count += 1
        self.head = digest([self.head,self.count,event])

    def lifecycle(self):
        if self.block:
            return self.block if self.block in ('revoked','expired','price_expired') else 'needs_review'
        a = self.current
        if not a:
            return 'unstarted'
        if a['complete']:
            return 'completed'
        return 'partial' if a['calls'] else 'started'

    def summary(self):
        out = {}
        for key,a in self.campaigns.items():
            calls = a['calls']
            known = sum(units(c['result']['cost']) for c in calls if c['state']=='settled')
            held = sum(units(c['measurement']['reserve']) for c in calls
                       if c['state'] not in ('settled','released'))
            require(known+held==a['spent'], 'partition')
            out[key] = dict(known=amount(known),held=amount(held),
                sent=sum('sent_at' in c and 'cancelled' not in c for c in calls),
                tokens=sum(c['result']['usage']['total_tokens'] for c in calls if c['state']=='settled'),
                states=Counter(r['state'] for r in calls), complete=a['complete'],
                statuses=Counter(r['verdict']['status'] for r in a['rows']),
                active=a['active'],prefix=len(a.get('frames',[])) if a['active'] else 0,
                model_tools=sum(e['event_type']=='tool_call' for r in a['rows'] for e in r['events']),
                server_tools=sum(e['event_type']=='server_tool_call' for r in a['rows'] for e in r['events']))
        require(sum(units(c['known'])+units(c['held']) for c in out.values())+
                units('0.48875418')+units('0.008998')==self.spent, 'project conservation')
        return dict(campaigns=out, lifecycle=self.lifecycle(), block=self.block, project_left=amount(units('20')-self.spent),
                    publishable=False, head=self.head, count=self.count)


# Read-only compatibility with the two initial B1 signed simulation plans.
# Never used by the live journal or by production evidence verification.
ORIGINAL = {
    'd6bbb5663d260a98bc325fb0da7ffb2a146051ace3950d651862e01cbe43efe8',
    '739feefb79e5a0c415db68f3a7db856000f2f72152ed91ef4f89f436925c16ca',
}
ORIGINAL_FILES = {
    "__init__.py": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "__main__.py": "46d530076089ba2b0cca367c9c12b7535da6a179fd4d5f62d2cbea5f4bb45133",
    "authorization.py": "9841908db8d97c7ad5bdbbdadc656bf28689fe03242e3e959046da58caf24c40",
    "evidence.py": "d235e95bf7b1a9f0c784c39973747e9efbad2901e56cab1e05d4bb276becbc33",
    "provider.py": "439984584639705f85fe90394af399fff710dca78e56d5139a6eb99b93aabc99",
    "registry.py": "678afc2d27135c61d94fff8dee5e580a9fa13fbc64e8690d50c323a28dd1fd55",
    "runner.py": "aa546473a0b7e332213be0c8caca2b05bda27bcb9e90489cc47da0b4c75b835b"
}


def replay(raw, checkpoint):
    require(set(raw)=={'identity','events'} and raw['identity']['mode']=='simulation', 'simulation evidence')
    def simulation(scope):
        p = candidate(scope)
        if original:
            p['provider_source'] = ORIGINAL_FILES
            del p['plan_hash']
            p['plan_hash'] = digest(p)
            require(p['plan_hash'] in ORIGINAL,'legacy plan drift')
        return p, None

    events = raw['events']
    original = bool(events and events[0][0]=='open' and
                    events[0][1]['grant']['claims']['plan'] in ORIGINAL)
    state = Project(raw['identity'], archive=simulation)
    for event in raw['events']:
        state.advance(event)
    require(not state.pending and state.head==checkpoint, 'external checkpoint')
    return state
