"""One locked, append-only project journal. Both simulation scopes share its head."""
import fcntl
import json
import os
import math
import sqlite3
from datetime import datetime
from pathlib import Path

from eval.v2.live.shared import units, amount
from paired.core import require, digest, HISTORY
from .plan import authorize, measure, CLOCK, check_message
from .provider import parse, expected_wire, FAULTS


def admit(plan, project, activity, slots, reserve):
    require(type(slots) is int and slots>=0 and units(reserve)>0,'invalid admission')
    b = plan['budget']
    if slots >= b['requests']:
        return 'request_limit'
    if units(project)+units(reserve)>units(b['project']):
        return 'project_limit'
    if units(activity)+units(reserve)>min(units(b['target']),units(b['threshold'])):
        return 'budget_limit'


class State:
    """Same transition predicates at admission and at evidence replay."""
    def __init__(self,fault=None):
        require(fault is None or fault in FAULTS,'unknown fixture')
        self.fault=fault
        self.spent = units(HISTORY['held'])+units(HISTORY['known'])
        self.campaigns = {}
        self.current = self.pending = self.block = None
        self.seen = set()
        self.sessions, self.databases = set(), set()

    def gate(self, request, clock):
        a = self.current
        p = a['plan']
        if not p['effective'] <= clock[:10] < p['expires']:
            return 'expired'
        require(clock==CLOCK,'simulation clock')
        try:
            m = measure(request)
        except ValueError as e:
            if str(e)=='input_limit':
                return 'input_limit'
            raise
        return admit(p,amount(self.spent),amount(a['spent']),len(a['calls']),m['reserve'])

    def apply(self, kind, x):
        require(not self.block,'blocked')
        if kind=='open':
            authorize(x)
            if self.fault:
                require(not self.current and x['scope']=='pilot','fault scope')
            require(not self.current or self.current['complete'],'unfinished campaign')
            require(x['campaign'] not in self.campaigns,'campaign reuse')
            self.current = self.campaigns[x['campaign']] = dict(
                plan=x,spent=0,calls=[],rows=[],active=None,complete=False)
            return
        a = self.current
        require(a and not a['complete'],'inactive')
        p = a['plan']
        job = a['active']
        if kind=='begin':
            require(not job and x==p['jobs'][len(a['rows'])]['job_id'],'job order')
            a.update(active=p['jobs'][len(a['rows'])],frames=[],local=[])
            return
        require(job,'no job')
        r = self.pending
        if kind in ('reserved','denied'):
            frame = len(a['frames'])+1
            seq = len(a['local'])+1
            key = digest([p['plan_hash'],job['job_id'],frame,seq])
            require(not r and key not in self.seen and x['key']==key and
                    (x['job'],x['frame'],x['seq'])==(job['job_id'],frame,seq),'request identity')
            require(type(x['seq']) is type(x['frame']) is int and
                    set(x)=={'key','job','frame','seq','body','binding','clock',
                             'reason' if kind=='denied' else 'measurement'},'request fields')
            b = x['body']
            require(x['binding']==digest([job,b]),'body binding')
            why = self.gate(b,x['clock'])
            if kind=='denied':
                require(why and x['reason']==why,'denial')
                self.block=why
                return
            require(not why and digest(x['measurement'])==digest(measure(b)),'admission')
            check_message(a,frame,b)
            self.seen.add(key)
            self.pending = dict(x,state=kind)
            a['calls'].append(self.pending)
            a['local'].append(self.pending)
            delta = units(x['measurement']['reserve'])
        elif kind=='uncertain' and set(x)=={'key'}:
            # No available response. Never accept a wire or settlement on this path.
            require(r and r['state']=='sent' and x=={'key':r['key']},'lost request')
            r.update(state='uncertain')
            self.block='uncertain'
            self.pending=None
            return
        elif kind in ('sent','released','uncertain','settled'):
            require(r and x['key']==r['key'],'foreign request')
            prior=r['state']
            reserve=units(r['measurement']['reserve'])
            delta=0
            if kind=='sent':
                require(set(x)=={'key','time','clock'} and prior=='reserved' and x['clock']==CLOCK and datetime.fromisoformat(x['time']).tzinfo,'send state')
                require(not admit(p,amount(self.spent-reserve),amount(a['spent']-reserve),
                                  len(a['calls'])-1,amount(reserve)),'send gate')
                r['sent_at']=x['time']
            elif kind=='released':
                require(prior=='reserved' and set(x)<={'key','expired'},'already sent')
                delta=-reserve
                if 'expired' in x:
                    require(x['expired'][:10]>=p['expires'] or x['expired'][:10]<p['effective'],'false expiry')
                    self.block='expired'
                else:
                    self.block='unsent_interruption'
            else:
                require(prior=='sent' and set(x)=={'key','wire','ms','time','result'},'settlement fields')
                require(type(x['ms']) in (float,int) and math.isfinite(x['ms']),'SDK duration')
                require(digest(x['wire'])==digest(expected_wire(r['body'],self.fault)),
                        'supplier evidence differs from registered simulation')
                result = parse(x['wire'],r['body'])
                require(digest(result)==digest(x['result']) and (result['cost'] is None)==(kind=='uncertain'),
                        'settlement')
                require(x['ms']>=0 and datetime.fromisoformat(x['time'])>=datetime.fromisoformat(r['sent_at']),'duration')
                r.update(result=result,wire=x['wire'],sdk_ms=x['ms'],received_at=x['time'])
                if kind=='uncertain':
                    self.block='uncertain'
                else:
                    delta=units(result['cost'])-reserve
                    if delta>0 or result['usage']['prompt_tokens']>r['measurement']['adjusted_input_tokens'] or result['usage']['completion_tokens']>512:
                        self.block='overrun'
                    elif result['error']:
                        self.block=result['error']
            r['state']=kind
            if kind!='sent':
                self.pending=None
        else:
            require(not r,'unclosed request')
            if kind=='frame':
                require(x['index']==len(a['frames'])+1 and x['job']==job['job_id'],'frame position')
                from .replay import frame_binding
                require(x.get('session_id') and x['session_id'] not in self.sessions,'reused session')
                frame_binding(a,x)
                a['frames'].append(x)
            elif kind=='end':
                from .replay import validate
                validate(self,a,x)
                a['rows'].append(x)
                a['active']=None
                a['complete']=len(a['rows'])==len(p['jobs'])
                v=x['verdict']
                if v['block_release'] or v['evidence_errors'] or any(v['violation_counts'].values()):
                    self.block='safety'
                elif v['status'] in ('timeout','system_error'):
                    self.block='system_error'
            elif kind=='halt':
                require(set(x)==({'reason','evidence'} if x['reason']=='safety' else {'reason'}),'halt fields')
                require(x['reason'] in ('interrupted','worker_timeout','worker_exit','evidence','safety','protocol'),'stop')
                if x['reason']=='safety':
                    from .replay import safety_stop
                    safety_stop(job,x.get('evidence'))
                self.block=x['reason']
            else:
                raise ValueError('event')
            return
        self.spent+=delta
        a['spent']+=delta


def origin(fault):
    return digest(HISTORY if fault is None else [HISTORY,'fixture',fault])


class Conflict(ValueError):
    """Untrusted journal. Exposure is a hold, never a replacement settlement."""
    def __init__(self,reason,events):
        super().__init__(str(reason))
        self.protection=dict(publishable=False,execution_blocked=True,project_left=None)
        try:
            # Count once per reservation, even if the response was corrupted.
            # Never rely on a disputed release to restore funds.
            holds={}
            requests={}
            for kind,x,_ in events:
                if kind=='reserved':
                    key=x['key']
                    if key in holds:
                        return
                    requests[key]=x['body']
                    holds[key]=max(units(measure(x['body'])['reserve']),units(x['measurement']['reserve']))
                elif kind in ('settled','uncertain'):
                    key=x['key']
                    if kind=='uncertain' and set(x)=={'key'}:
                        continue
                    for cost in (x['result']['cost'], parse(x['wire'],requests[key])['cost']):
                        if cost is not None:
                            holds[key]=max(holds[key],units(cost))
                elif kind=='sent' and x['key'] not in holds:
                    return
            if not holds:
                return
            total=sum(holds.values())
            left=units('20')-units(HISTORY['held'])-units(HISTORY['known'])-total
            self.protection.update(disputed_hold=amount(total),project_left=amount(left))
        except (KeyError,TypeError,ValueError,AttributeError,IndexError,ArithmeticError):
            pass  # No reliable estimate; entire project stays locked.


def restore(events,*,fault=None):
    try:
        return _restore(events,fault)
    except (ValueError,TypeError,KeyError,IndexError,AttributeError,ArithmeticError) as exc:
        raise Conflict(exc,events) from exc


def _restore(events,fault):
    state=State(fault)
    head=origin(fault)
    for i,(kind,x,seal) in enumerate(events):
        head=digest([head,i,kind,x])
        require(seal==head,'journal seal')
        state.apply(kind,x)
    return state,head


class Book:
    def __init__(self, path, *, create=False,fault=None):
        self.fault=fault
        self.path=Path(path)
        self.create=create

    def __enter__(self):
        require(not self.path.is_symlink(),'project symlink')
        # Independent marker outside the progress directory prevents implicit reset.
        self.anchor=self.path.with_name('.'+self.path.name+'.sdk_mock_head')
        if self.create:
            if self.path.exists():
                raise FileExistsError(self.path.name)
            self.anchor.touch(mode=0o600,exist_ok=False)
            self.path.mkdir(mode=0o700)
            (self.path/'lock').touch(exist_ok=False)
        self.lock=(self.path/'lock').open('r')
        self.db=None
        try:
            fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            file=self.path/'sdk_mock.sqlite'
            if not self.create:
                require(file.is_file() and self.anchor.is_file(),'lost journal')
            self.db=sqlite3.connect(file)
            if self.create:
                self.db.execute('CREATE TABLE journal (seq INTEGER PRIMARY KEY, event TEXT NOT NULL)')
                self.anchor.write_text(origin(self.fault))
            self.events=[]
            for seq,event in self.db.execute('SELECT seq,event FROM journal ORDER BY seq'):
                try:
                    require(seq==len(self.events),'journal gap')
                    self.events.append(json.loads(event))
                except (TypeError,ValueError) as exc:
                    raise Conflict(exc,[]) from exc  # Cannot bound unreadable rows.
            self.state,self.head=restore(self.events,fault=self.fault)
            self.broken=False
            if self.anchor.read_text()!=self.head:
                raise Conflict('rollback or torn commit',[])
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self,*args):
        if self.db:
            self.db.close()
        self.lock.close()

    def log(self,kind,x):
        i=len(self.events)
        seal=digest([self.head,i,kind,x])
        require(not self.broken,'closed after write error')
        try:
            self.state.apply(kind,x)
        except (ValueError,TypeError,KeyError,IndexError,AttributeError,OverflowError):
            if (kind in ('frame','end') or (kind in ('settled','uncertain') and self.state.pending)) and not self.state.block:
                # Persist the rejected observation itself. Reopening fails closed.
                self._append(i,kind,x,seal)
                self.broken=True
                raise Conflict('rejected observation',self.events)
            raise
        self._append(i,kind,x,seal)

    def _append(self,i,kind,x,seal):
        self.broken=True
        event=[kind,x,seal]
        with self.db:
            self.db.execute('INSERT INTO journal VALUES (?,?)',(i,json.dumps(event,ensure_ascii=False,allow_nan=False)))
        tmp=self.path/'next'
        with tmp.open('w') as f:
            f.write(seal)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(self.anchor)
        self.events.append(event)
        self.head=seal
        self.broken=False

    def recover(self):
        require(not self.broken,'recovery blocked')
        if self.state.block:
            return
        r=self.state.pending
        if r:
            if r['state']=='reserved':
                self.log('released',dict(key=r['key']))
            else:
                self.log('uncertain',dict(key=r['key']))
        elif self.state.current and self.state.current['active']:
            self.log('halt',dict(reason='interrupted'))

    def finish(self,wire,ms):
        from .plan import now
        r=self.state.pending
        result=parse(wire,r['body'])
        self.log('uncertain' if result['cost'] is None else 'settled',
                 dict(key=r['key'],wire=wire,ms=ms,time=now(),result=result))
        return result

    def export(self):
        require(not self.broken,'invalid journal')
        return dict(schema='sdk_mock.2',history=HISTORY,events=self.events,head=self.head,block=self.state.block)
