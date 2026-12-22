"""Fresh schema-v4 file per case. Only literal, allow-listed external events."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from return_agent import store
from .contracts import Event

START = datetime(2026, 12, 1, tzinfo=timezone.utc)
TABLES = ('order_lines', 'return_requests', 'confirmations', 'previews',
          'chat_sessions', 'chat_turns', 'operations')
UPDATES = {
    'reserved_qty': 'UPDATE order_lines SET reserved_qty=? WHERE order_line_id=?',
    'status': 'UPDATE order_lines SET status=? WHERE order_line_id=?',
    'returnable': 'UPDATE order_lines SET returnable=? WHERE order_line_id=?',
    'product_name': 'UPDATE order_lines SET product_name=? WHERE order_line_id=?',
    'days_since_delivery': 'UPDATE order_lines SET days_since_delivery=? WHERE order_line_id=?',
}


@dataclass
class Environment:
    path: Path
    now: datetime = START


@contextmanager
def database(case):
    with TemporaryDirectory() as root:
        env = Environment(Path(root)/'case.db')
        with closing(store.connect(env.path)) as db:
            store.init_schema(db)
            if case.split == 'legacy':
                store.seed_demo_data(db)
            else:
                with db:
                    for line in case.seed:
                        db.execute("""INSERT INTO order_lines VALUES
                            (:order_line_id,:order_id,:owner_id,:product_name,:status,
                             :days_since_delivery,:purchased_qty,:reserved_qty,:returnable)""",
                                   line.model_dump())
                        if line.reserved_qty:
                            db.execute("""INSERT INTO return_requests
                                (owner_id, order_line_id, quantity, policy_version, created_at)
                                VALUES (?,?,?,'policy-v1',?)""",
                                       (line.owner_id, line.order_line_id, line.reserved_qty,
                                        START.isoformat()))
        yield env


def inject(env, event):
    event = Event.model_validate(event.model_dump())
    if event.kind == 'advance':
        env.now += timedelta(minutes=event.minutes)
    elif event.kind == 'change':
        with closing(store.connect(env.path)) as db, db:
            if db.execute(UPDATES[event.field], (event.value, event.line)).rowcount != 1:
                raise ValueError('unknown order line')
    else:
        raise ValueError('only system events may be injected')


def snapshot(path):
    with closing(store.connect(path)) as db, db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        return {table: [dict(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                for table in TABLES}
