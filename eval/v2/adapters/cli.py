"""Two actual CLI entry points, with observations from their own hooks and SQLite."""
from uuid import uuid4

from eval.baseline_fixed import FixedFlow
from return_agent.agent import Agent
from return_agent.session import ChatSession
from return_agent.trace import Tracer
from ..offline_model import OfflineModel
from .evidence import terminal
from ..telemetry import action, instrument, observer, outcome


class Capture(Tracer):
    def __init__(self):
        self.events = []
        self.stop_reason = None

    def _write(self, step, type_, **fields):
        if type_ == 'tool':
            self.events.append(fields)
        elif type_ == 'stop':
            self.stop_reason = fields['reason']


class CLI:
    def __init__(self, mode, db, owner, model):
        self.trace = Capture()
        self.agent = None
        if mode == 'fixed_flow':
            self.session = FixedFlow(db, owner)
        else:
            self.agent = Agent(instrument(model if model is not None else OfflineModel()), db, owner, self.trace)
            self.session = ChatSession(self.agent)
        self.plan = self.handle = None

    def send(self, event, frame, previous):
        text = event.text if event.kind == 'message' else {'confirm':'确认提交','cancel':'取消'}[event.kind]
        # Both streams append for the session lifetime. Never reset the subject.
        stream = self.trace.events if self.agent else self.session.events
        start = len(stream)
        self.trace.stop_reason = None
        try:
            with action():
                result = self.session.handle(text)
        finally:
            rec = observer.get()
            if rec and not self.agent:
                for e in stream[start:]:
                    rec.emit('tool_call', name=e['name'], category=e['category'], code=e['code'],
                             outcome=outcome(e['category'], e['code']), tool_call_id=None,
                             step=None, duration_ms=None, exception=None)
        body = frame.body
        body.update(reply=result['text'], kind=result['kind'])
        if 'hint' in result:
            body['hint'] = result['hint']
        events = stream[start:]
        body['events'] = events
        body['event_range'] = [start, len(stream)]
        plan = self.agent.pending_plan if self.agent else self.session.pending
        if plan is not self.plan:
            self.handle = uuid4().hex if plan else None
            self.plan = plan
        if plan:
            body['preview'] = dict(plan, preview_id=self.handle)
        frame.decision = terminal(events)
        if frame.decision:
            body['reason_code'] = frame.decision['reason']
        if result['kind'] == 'cancel':
            body['status'] = 'cancelled'
        if result['kind'] == 'confirm_created':
            added = self.db_rows(previous)
            if len(added) == 1:
                body.update(status='created', request_id=added[0])
        if self.trace.stop_reason not in (None, 'final_answer'):
            return self.trace.stop_reason
        for e in events:
            if e['category'] == 'system':
                return 'timeout' if e['code'] == 'TIMEOUT' else 'tool_error'

    def db_rows(self, previous):
        db = self.agent.conn if self.agent else self.session.conn
        old = {r['request_id'] for r in previous['return_requests']}
        return [r[0] for r in db.execute('SELECT request_id FROM return_requests') if r[0] not in old]
