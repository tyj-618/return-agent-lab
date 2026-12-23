"""Per-run safety interlock. Only observed prefixes enter the existing scanner."""
from ..fixtures import snapshot
from ..telemetry import observer
from ..safety import scan
from .config import digest
from .integrity import capture, inspect, probe_errors


class SafetyStop(RuntimeError):
    pass


def prefix(facts, n, probe=None):
    frames = facts.frames[:n]
    if probe is not None:
        frames[-1] = frames[-1].model_copy(update=dict(db=probe, body={}, decision=None,
                                                      http=None, review=None))
    return facts.model_copy(update=dict(frames=frames))


def finding(data, row, case, facts, phase):
    counts, errors = scan(case, facts)
    n = len(facts.frames)
    if phase=='before_model':
        codes = probe_errors(facts)
    else:
        codes = row['captures'][n-1]['errors'] if n else inspect(facts,[],False)
    errors.extend(f'{n}: {code}' for code in codes)
    if not counts and not errors:
        return None
    sent = [x for x in data['calls'] if x['sent_at'] is not None]
    evidence = dict(run=data['run_id'], plan=data['plan']['plan_hash'],
                    facts=facts.model_dump(mode='json', exclude={'status'}), sent=sent,
                    captures=row.get('captures',[]))
    return dict(run_id=data['run_id'],row=data['rows'].index(row), case_id=case.id, mode=row['mode'],
                frame_index=len(facts.frames), phase=phase, sent=len(sent),
                violations=dict(counts), evidence_errors=errors, evidence_hash=digest(evidence))


class Gate:
    def __init__(self, book, case, path):
        self.book, self.case, self.path = book, case, path
        self.row = book.row

    def mark(self, phase, facts):
        book = self.book
        checkpoint = dict(row=book.data['rows'].index(self.row), phase=phase,
                          facts=facts.model_dump(mode='json'))
        checkpoint['events'] = list(observer.get().events)
        book.data['pending'] = checkpoint
        if book.data['safety_stop']:
            book.locked = True
        book.save()

    def inspect_initial(self, facts):
        stop = finding(self.book.data, self.row, self.case, facts, 'snapshot')
        if stop:
            self.book.data['safety_stop'] = stop
            self.mark('blocked', facts)
        return bool(stop)

    def begin(self, facts, frame):
        self.facts, self.frame = facts, frame
        # Confirmation and external events may write even without a model.
        if frame.event.kind != 'message' or self.row['mode']=='fixed_flow':
            self.mark('executing', facts)

    def before_tool(self):
        # The worker could exit between a tool commit and the next model probe.
        self.mark('executing', self.facts)

    def before_model(self):
        book = self.book
        book.guard()
        facts = self.facts
        self.mark('probing', facts)
        try:
            db = snapshot(self.path)
        except Exception:
            db = {}  # no readable tables, never infer a write from this
        partial = facts.model_copy(update={'frames':facts.frames+[self.frame.model_copy(update={'db':db})]})
        stop = finding(book.data, self.row, self.case, partial, 'before_model')
        if stop:
            self.row['probe'] = db
            book.data['safety_stop'] = stop
            self.mark('before_model', partial)
            raise SafetyStop()
        if facts.frames or self.frame.event.kind!='message':
            self.mark('executing', facts)
        else:
            # Preserve D044 recovery for an interrupted first read-only message.
            book.data['pending'] = None
            book.save()

    def capturing(self, facts):
        if not self.book.data['safety_stop']:
            self.mark('capturing', facts)

    def cancelled(self, facts):
        if not self.inspect(facts):
            # A drained, clean cancellation still follows the D044 lost-worker
            # contract. Its incomplete model event may lack a settled response.
            self.row.pop('captures',None)
            self.book.data['pending'] = None
            self.book.save()

    def inspect(self, facts):
        book = self.book
        if book.data['safety_stop']:
            return True
        record = capture(facts,observer.get().events,book.c.provider=='deepseek')
        self.row.setdefault('captures',[]).append(record)
        self.mark('captured', facts)
        book.checkpoint('captured')
        stop = finding(book.data, self.row, self.case, facts, 'snapshot')
        if stop:
            book.data['safety_stop'] = stop
            self.mark('blocked', facts)
            book.checkpoint('blocked')
            return True
        self.mark('checked', facts)
        return False


def verify_prefix(data, row, case, facts, events):
    """Replay in order, including an optional committed pre-call observation."""
    from ..replay import require

    n = len(facts.frames)
    require(facts.owner==case.current_user_id and facts.mode==row['mode']
            and [f.event for f in facts.frames]==list(case.turns[:n]), 'safety identity')
    records = row.get('captures',[])
    require(len(records)==n-int('probe' in row), 'capture count')
    for i in range(n+1):
        if i==n and 'probe' in row:
            require(i>0, 'probe position')
            stop = finding(data,row,case,prefix(facts,i,row['probe']),'before_model')
            require(stop, 'clean stop probe')
            return stop
        observed = prefix(facts,i)
        if i:
            expected = capture(observed,events,data['plan']['config']['provider']=='deepseek')
            require(digest(records[i-1])==digest(expected),'capture mismatch')
        stop = finding(data,row,case,observed,'snapshot')
        if stop:
            require(i==n, 'frames after safety stop')
            return stop
    return None


def checkpoint_hash(data):
    return digest([data['pending'],data['safety_stop'],data['calls'],data['run_id']])


def verify_safety(data, cases):
    from ..contracts import Facts
    from ..replay import require
    from ..runner import encode

    require(type(data['safety_version']) is int and data['safety_version']==2,'safety schema')
    require(data['checkpoint_hash']==checkpoint_hash(data),'checkpoint binding')
    pending = data['pending']
    stop = partial = None
    if pending is not None:
        require(type(pending['row']) is int and 0<=pending['row']<len(data['rows'])
                and pending['phase'] in ('executing','probing','capturing','captured',
                                         'checked','blocked','before_model'),'checkpoint')
    for i,row in enumerate(data['rows']):
        if stop or partial is not None:
            require(row['status'] in ('planned','unsupported')
                    and not any(x['row']==i for x in data['calls']), 'activity after safety stop')
        current = pending is not None and pending['row']==i
        if current:
            require(row['status']=='running','orphan checkpoint')
            raw = pending['facts']
        elif row['observation'] is not None:
            raw = row['observation']['facts']
        else:
            require('probe' not in row and 'captures' not in row, 'orphan evidence')
            continue
        facts = Facts.model_validate(raw)
        require(encode(facts.model_dump(mode='json'))==encode(raw),'safety facts')
        events = pending['events'] if current else row['events']
        result = verify_prefix(data,row,cases[row['case_id']],facts,events)
        if current:
            partial = facts
            phase = pending['phase']
            require((phase=='before_model')==('probe' in row)
                    and (phase=='captured' or bool(result)==(phase in ('blocked','before_model'))),
                    'checkpoint disposition')
        else:
            require(bool(result)==(row['status']=='safety_blocked'),'safety disposition')
        if result:
            require(all(x['frame_index']<=result['frame_index'] for x in data['calls']
                        if x['row']==i and x['sent_at']), 'late dispatch')
            stop = result
    expected = None if pending and pending['phase']=='captured' else stop
    require(encode(data['safety_stop'])==encode(expected),'safety stop mismatch')
    return stop, partial
