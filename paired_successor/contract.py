"""Single successor of the disputed pilot. No production identifiers or secrets."""
import json
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

from eval.v2.live.shared import amount, units
from paired.core import HISTORY, digest, require
from paired_deployment import pilot
from paired_deployment.timing import PilotProject, window
from paired_live.budget import admit
from paired_provider.authorization import instant, verify
from paired_provider.evidence import Project

NAME = 'B2-pilot-02'
# Public frozen replay sources, not an execution identity or ledger checkpoint.
LEGACY = 'bff3f624c2432d47d8d36bf06d312205a4499b3cd4f2ef736957bb3fe5e55ab3'
FOLDERS = {'paired', 'paired_live', 'paired_provider', 'paired_deployment', 'eval', 'return_agent'}
READ = """
import sys,json
sys.path.insert(0,sys.argv[1])
from paired_deployment.pilot import replay
raw,trust,anchor,drill=json.load(sys.stdin)
print(json.dumps(replay(raw,trust,anchor,drill=drill)))
"""


def parent(raw, trust, anchor, legacy, *, drill):
    """Run the old verifier in an isolated interpreter. Never select code from events."""
    require(type(drill) is bool and digest(trust) == anchor, 'parent trust')
    root = Path(legacy)
    require(not root.is_symlink() and {p.name for p in root.iterdir()} == FOLDERS, 'legacy layout')
    files = {}
    for path in root.rglob('*'):
        require(not path.is_symlink() and (path.is_dir() or path.is_file()), 'legacy link')
        if path.is_file():
            files[path.relative_to(root).as_posix()] = digest(path.read_bytes())
    require(digest(files) == LEGACY, 'legacy build')
    proc = subprocess.run([sys.executable, '-I', '-B', '-c', READ, str(root.resolve())],
                          input=json.dumps([raw, trust, anchor, drill], allow_nan=False).encode(),
                          capture_output=True, env={'PATH': '/usr/bin:/bin'}, timeout=30)
    require(proc.returncode == 0, 'legacy replay')
    summary = json.loads(proc.stdout)
    events = raw['events']
    require(summary['block'] == 'disputed' and summary['lifecycle'] == 'needs_review'
            and summary['count'] == 13 and list(summary['campaigns']) == ['B2-pilot']
            and events[-1][0] == 'settlement', 'parent terminal')
    a = summary['campaigns']['B2-pilot']
    result = events[-1][1]['derived']
    require(a['states'] == {'disputed': 1} and a['sent'] == 1 and not a['statuses']
            and a['active']['job_id'] == 'history-H12-1-A' and not a['prefix']
            and not a['complete'] and not units(a['known']) and units(a['held']) > 0
            and result['result']['error'] == 'model_drift' and result['wire']['status'] == 200
            and not events[-1][1]['sdk_error'], 'unexpected dispute')
    # Constrain the exception to the observed alias and trustworthy usage.
    # Independent diagnosis never replaces the old settlement.
    from paired_live.provider import parse
    ticket, = (x for k, x in events if k == 'reserved')
    response, = (x for k, x in events if k == 'response_recorded')
    decoded = parse(result['wire'], ticket['body'])
    require(decoded['cost'] is not None and decoded['identity']['kind'] == 'alias'
            and units(decoded['cost']) <= units(a['held'])
            and units(a['held']) == units(ticket['measurement']['reserve']), 'unsupported response')
    grant = events[0][1]['grant']
    require(instant(response['received']) >= instant(response['dispatch_at']), 'parent time')
    return dict(trust=anchor, raw=digest(raw), checkpoint=summary['head'], pin=trust['pin'],
                verifier=LEGACY, campaign='B2-pilot', count=summary['count'], sent=a['sent'],
                known=a['known'], held=a['held'], left=summary['project_left'],
                consumed=digest(grant), prior_nonce=digest(grant['claims']['nonce']),
                last=response['received'])


def budget(info, original):
    held = units(info['held'])
    require(info['sent'] == 1 and not units(info['known']) and held > 0
            and units(info['left']) + held + units(HISTORY['known']) + units(HISTORY['held'])
            == units(original['project']), 'parent conservation')
    require(held < units(original['threshold']), 'no remaining budget')
    return dict(original, requests=original['requests'] - info['sent'],
                target=amount(units(original['target']) - held),
                threshold=amount(units(original['threshold']) - held))


def plan(info, price, kit):
    require(re.fullmatch('[0-9a-f]{64}', kit), 'installation digest')
    p = pilot.plan(price)
    previous = p.pop('plan_hash')
    files = {f.name: digest(f.read_bytes()) for f in Path(__file__).parent.glob('*.py')}
    p.update(schema='successor.1', campaign=NAME, output_directory=NAME,
             predecessor=info, kit=kit, template=previous, budget=budget(info, p['budget']),
             source_digest=digest([p['source_digest'], files]), successor_files=files)
    return dict(p, plan_hash=digest(p))


def binding(p, build):
    i = p['predecessor']['pin']['identity']
    return pilot.binding(p, *build, i['ledger'], i['public'],
                         i['execution']['history_seal'], i['test_only'])


def validate(p, pin, grant, drill, stamp):
    old = p['predecessor']
    ex = pilot.check(pin, p, drill)
    require(pin == binding(p, (ex['commit'], ex['tree'])), 'account mismatch')
    i = pin['identity']
    c = verify(grant, i['public'], p, i['ledger'], pin['start'], 'production', deployment=ex)
    require(digest(c['nonce']) != old['prior_nonce'], 'nonce reuse')
    require(instant(old['last']) <= instant(c['begin']) and
            instant(c['end']) - instant(c['begin']) <= timedelta(minutes=30), 'successor interval')
    window(p['price'], c, stamp)
    return c


class Successor(PilotProject):
    """The activity uses residual limits. Project headroom includes the parent once."""
    def __init__(self, p, pin, grant, drill):
        self.info = p['predecessor']
        self.approval = digest(grant)
        self.drill = drill
        self.plan, self.pin = p, pin
        super().__init__(pin['identity'], archive=pilot.resolver(p, pin['identity']['execution']))

    def denial(self, reserve, held=False):
        a = self.current
        offset = reserve if held else 0
        return admit(self.plan, amount(self.spent + units(self.info['held']) - offset),
                     amount(a['spent'] - offset), len(a['calls']) - int(held), amount(reserve))

    def apply_event(self, kind, x):
        if kind == 'open':
            require(digest(x['grant']) == self.approval, 'different grant')
            c = validate(self.plan, self.pin, x['grant'], self.drill, x['time'])
            x = x.copy()
            self.registered = x.pop('registered')
            prior = window(self.plan['price'], c, self.registered)
            window(self.plan['price'], c, x['checks'][0][1], prior)
        if kind == 'lost_dispatch':
            r = self.pending
            require(r and r['state'] == 'sent' and x == {'key': r['key']}, 'not in flight')
            # A crash lost the dispatch timestamp. Never invent a release or resend.
            Project.apply_event(self, 'uncertain', dict(key=r['key'], reason='interrupted'))
        else:
            super().apply_event(kind, x)

    def summary(self):
        out = super().summary() if self.current else dict(Project.summary(self), evidence_class='unstarted')
        a = out['campaigns'].get(NAME, dict(sent=0, known='0', held='0'))
        hold = units(self.info['held'])
        out.update(project_left=amount(units('20') - self.spent - hold),
                   project_requests=HISTORY['requests'] + self.info['sent'] + a['sent'],
                   pilot_requests=self.info['sent'] + a['sent'], inherited=self.info['held'],
                   project_known=amount(units(HISTORY['known']) + units(a['known'])),
                   project_held=amount(units(HISTORY['held']) + hold + units(a['held'])),
                   test_only=self.drill)
        require(units(out['project_known']) + units(out['project_held']) == self.spent + hold,
                'project conservation')
        return out
