"""One admission timeline, reduced from the same events during offline replay."""
from datetime import datetime

from paired.core import require
from paired_provider.authorization import instant, ZONE
from paired_provider.evidence import Project


def window(price, claims, stamp, prior=None):
    ready = max(instant(price[key]) for key in ('fetched', 'chat_fetched'))
    until = datetime.fromisoformat(price['expires'] + 'T00:00:00').replace(tzinfo=ZONE)
    begin, end = (instant(claims[k]) for k in ('begin', 'end'))
    require(ready <= begin < end <= until, 'grant outside snapshot')
    now = instant(stamp)
    require(begin <= now < end, 'time window')
    require(prior is None or now >= prior, 'clock_rollback')
    return now


PREFIX = ('admission', 'registry', 'before_marker', 'after_marker')


class PilotProject(Project):
    """Only the deployment-specific checks extend B1; B1 still owns accounting."""
    def summary(self):
        result = super().summary()
        if self.block:
            status = 'disputed' if self.block in ('uncertain', 'disputed') else 'fault_stop'
        else:
            status = 'complete' if self.current['complete'] else 'partial'
        return dict(result, evidence_class=status)

    phase = None
    intent_time = None

    def apply_event(self, kind, x):
        require(not self.block, 'stopped')
        if kind == 'open':
            require(not self.count and set(x) == {'scope','grant','time','checks'}
                    and [k for k, _ in x['checks']] == list(PREFIX), 'open timeline')
            super().apply_event(kind, x)
            price = self.current['plan']['price']
            prior = None
            for _, stamp in x['checks']:
                prior = window(price, self.grant['claims'], stamp, prior)
            window(price, self.grant['claims'], x['time'], prior)
            self.phase = 'credential'
            return
        if self.intent_time is not None:
            require(kind in ('sent', 'released'), 'unresolved intent')
        if kind == 'gate':
            require(self.current and not self.current['complete'] and not self.pending
                    and set(x) == {'stage','time'} and x['stage'] == self.phase
                    and self.phase in ('credential','after_connect','workers','job','request','reserve','settled'),
                    'gate order')
            self.block = self.gate_at(x['time'])
            if not self.block:
                self.last = instant(x['time'])
                self.phase = dict(credential='after_connect', after_connect='workers',
                                  workers='job', job='begin', request='reserve',
                                  reserve='reserved', settled='request')[self.phase]
            return
        if kind == 'intent_time':
            require(self.pending and self.pending['state']=='reserved' and
                    self.intent_time is None and set(x)=={'key','time'}
                    and self.pending['key']==x['key'], 'intent identity')
            instant(x['time'])
            self.intent_time = x['time']
            return
        if kind in ('begin','reserved'):
            require(self.phase == kind, 'missing gate')
            if kind == 'reserved':
                require(instant(x['time']) == self.last, 'reservation time')
            self.phase = 'request'
        elif kind == 'sent':
            require(x['time'] == self.intent_time, 'intent timestamp')
            self.intent_time = None
        elif kind == 'released' and self.intent_time is not None:
            reason = self.gate_at(self.intent_time)
            require(x['reason'] == 'revoked' or (reason and x['reason'] == reason), 'release time')
            self.intent_time = None
        elif kind == 'uncertain':
            require(set(x) == {'key','reason','dispatch_at','observed'}
                    and not self.gate_at(x['dispatch_at']), 'uncertain dispatch')
            self.last = instant(x['dispatch_at'])
            instant(x['observed'])
        elif kind == 'settlement':
            self.phase = 'settled'
        elif kind in ('end', 'frame'):
            require(self.phase == 'request', 'missing settlement gate')
            if kind == 'end':
                self.phase = 'job'
        elif kind == 'stop':
            require(x not in ('expired','price_expired','clock_rollback'), 'missing stop time')
        super().apply_event(kind, x)
