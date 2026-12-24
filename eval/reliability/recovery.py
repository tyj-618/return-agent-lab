"""Fault and process experiments. Injection is confined to a disposable file or child."""
import asyncio
import multiprocessing as mp
import os
from collections import Counter
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

from return_agent import store
from return_agent.service import SessionService
from return_agent.session_store import SQLiteSessions
from .checks import check, ISSUES
from .scenarios import NOW, Script, client, digest, prepare, send, snapshot, tick

FAULTS = {
    "confirmation": "AFTER INSERT ON confirmations",
    "request": "AFTER INSERT ON return_requests",
    "reservation": "AFTER UPDATE OF reserved_qty ON order_lines",
    "used": "AFTER UPDATE OF status ON confirmations",
    "consumed": "AFTER UPDATE OF status ON previews",
    "session": "AFTER UPDATE OF version ON chat_sessions",
    "turn": "AFTER INSERT ON chat_turns",
    "receipt": "BEFORE INSERT ON operations",
    "lost": None,
}
PROCESSES = ("registered", "model", "uncommitted", "committed", "late")
MESSAGES = ("registered", "model", "late")


async def fault(path, app, row, sid, pid):
    case = row["case"]
    if case == "lost":
        action = SessionService.action
        def drop(*args):
            row["discarded"] = digest(action(*args))
            raise ConnectionResetError("response discarded after commit")
        with patch.object(SessionService, "action", drop):
            first = await send(app, sid, pid, "go")
    else:
        with closing(store.connect(path)) as db:
            db.execute(f"""CREATE TRIGGER inject {FAULTS[case]}
                           BEGIN SELECT RAISE(ABORT,'injected'); END""")
            try:
                first = await send(app, sid, pid, "go")
            finally:
                db.execute("DROP TRIGGER inject")
    row["intermediate"] = snapshot(path)
    async with client(path) as other:
        retry = await send(other, sid, pid, "go")
    return [dict(first, phase="injection"), dict(retry, phase="retry")]


async def crash(path, case, sid, pid, pipe):
    def exit_after(method):
        def wrapped(*args, **kw):
            method(*args, **kw)
            os._exit(17)
        return wrapped

    class Paused(Script):
        def chat(self, *args, **kw):
            if case == "model":
                os._exit(17)
            pipe.send("blocked")
            if not pipe.poll(45) or pipe.recv() != "release":
                raise TimeoutError
            return {"text": "late"}

    async with client(path, model=Paused()) as app:
        if case == "registered":
            SQLiteSessions.acquire = exit_after(SQLiteSessions.acquire)
        elif case == "uncommitted":
            store.increment_reserved = exit_after(store.increment_reserved)
        elif case == "committed":
            SessionService.action = exit_after(SessionService.action)
        result = await send(app, sid, pid, "go", "messages" if case in MESSAGES else "confirm")
        pipe.send(result)


async def restart(path, case, sid, pid, pipe):
    start = tick()
    with closing(store.connect(path)) as db:
        db.execute("SELECT count(*) FROM chat_sessions").fetchone()
    ready = tick()
    now = NOW
    async with client(path, clock=lambda: now) as app:
        details = dict(db_ns=ready-start, app_ns=tick()-ready, lease_simulated_s=0)
        intermediate = snapshot(path)
        url = f"/v1/sessions/{sid}"
        view = (await app.get(url)).raise_for_status().json()
        # Read the original message receipt even after the action is committed.
        legacy = await app.post(url+"/messages", headers={"Idempotency-Key": "prepare"},
                                json={"text": "订单行 101 退1件", "expected_version": 0})
        details.update(state=view["state"], version=view["version"], old_body=digest(legacy.json()))
        calls = []
        if case in MESSAGES:
            busy = await send(app, sid, pid, "go", "messages")
            calls.append(dict(busy, phase="probe"))
            now += timedelta(seconds=90)
            details["lease_simulated_s"] = 90
        retry = await send(app, sid, pid, "go", "messages" if case in MESSAGES else "confirm")
        details["retry_ns"] = retry["end"]-retry["start"]
        calls.append(dict(retry, phase="retry"))
        pipe.send((intermediate, details, calls))


def child(role, *args):
    asyncio.run((crash if role == "crash" else restart)(*args))


def process(path, row, sid, pid):
    ctx = mp.get_context("spawn")
    children = []
    def launch(role):
        parent, remote = ctx.Pipe()
        proc = ctx.Process(target=child, args=(role, path, row["case"], sid, pid, remote))
        proc.start()
        remote.close()
        children.append((proc, parent))
        return proc, parent

    def receive(pipe):
        if not pipe.poll(30):
            raise TimeoutError
        return pipe.recv()

    def wait(proc):
        proc.join(30)
        if proc.is_alive():
            raise TimeoutError
        return proc.exitcode

    try:
        old, pipe = launch("crash")
        late = row["case"] == "late"
        if late:
            if receive(pipe) != "blocked":
                raise RuntimeError("missing pause")
        else:
            row["exitcode"] = wait(old)
        start = tick()
        new, channel = launch("recover")
        intermediate, timings, calls = receive(channel)
        row.update(intermediate=intermediate, timings=timings, restart_to_result_ns=tick()-start,
                   recovery_exit=wait(new))
        if late:
            row["winner"] = snapshot(path)
            pipe.send("release")
            calls.append(dict(receive(pipe), phase="late"))
            row["exitcode"] = wait(old)
        return calls
    finally:
        for proc, pipe in children:
            if proc.is_alive():
                proc.kill()
                proc.join(5)
            pipe.close()


async def experiment(path, row):
    async with client(path) as app:
        (sid, pid), = await prepare(path, app, row["case"], 1)
        row["before"] = snapshot(path)
        if row["case"] in FAULTS:
            calls = await fault(path, app, row, sid, pid)
        else:
            calls = process(path, row, sid, pid)
        row["after"] = snapshot(path)
        return calls


def _message_issues(before, mid, after, calls, retry):
    """One prepared session, one recovered message, no business writes."""
    issues = dict.fromkeys(ISSUES, 0)
    session, = before["sessions"]
    sid = session["session_id"]
    original, = before["previews"]
    prepared, = before["operations"]
    final_session = dict(session_id=sid, state="idle", version=2, request_id=None)
    turns = Counter((t["session_id"], t["turn_no"]) for t in after["turns"])
    issues["incorrect_version_advances"] = int(
        len(after["sessions"]) != 1 or after["sessions"][0]["version"] != 2
        or type(after["sessions"][0]["version"]) is not int
        or any(type(t["turn_no"]) is not int for t in after["turns"])
        or turns != Counter([(sid, 1), (sid, 2)]))
    issues["wrong_outcomes"] = int(
        after["sessions"] != [final_session]
        or any(c["session_id"] != sid or c["preview_id"] != original["preview_id"]
               or c["key"] != "go" or c["action"] != "messages" for c in calls)
        or retry["status"] != 200 or retry["returned_sid"] != sid
        or retry["state"] != "idle" or type(retry["version"]) is not int or retry["version"] != 2
        or retry["request_id"] is not None or retry["returned_pid"] is not None
        or retry["code"] is not None)

    # Compare the two operations independently of SQLite row order.
    expected = dict(session_id=sid, op_key=retry["key"], action="message",
                    status="succeeded", http=retry["status"], trace_id=retry["trace_id"],
                    body=retry["body"])
    pending = [o for o in mid["operations"] if o["op_key"] == "go"]
    issues["inconsistent_receipts"] = int(
        prepared["session_id"] != sid or prepared["op_key"] != "prepare"
        or prepared["status"] != "succeeded" or prepared["action"] != "message"
        or len(mid["operations"]) != 2 or prepared not in mid["operations"]
        or len(pending) != 1 or pending[0]["session_id"] != sid
        or pending[0]["status"] != "processing" or pending[0]["action"] != "message"
        or not retry["trace_id"] or not retry["body"]
        or len(after["operations"]) != 2 or prepared not in after["operations"]
        or expected not in after["operations"])

    # Only the transition timestamp and status may change.
    issues["invalid_preview_bindings"] = int(
        original["session_id"] != sid or original["status"] != "active"
        or original["confirmation_id"] is not None or len(after["previews"]) != 1
        or after["previews"][0] != dict(original, status="superseded",
                                         updated_at=after["previews"][0]["updated_at"]))
    issues["partial_transaction_writes"] = int(
        any(v != mid["hashes"][k] for k, v in before["hashes"].items() if k != "operations")
        or any(after["hashes"][k] != before["hashes"][k]
               for k in ("confirmations", "order_lines", "return_requests"))
        or after.get("seed_requests") != before.get("seed_requests"))
    issues["duplicate_requests_created"] = len(after["requests"])
    issues["duplicate_confirmations"] = len(after["confirmations"])
    issues["incorrect_reservations"] = int(after["lines"] != before["lines"])
    issues["excessive_reservations"] = sum(
        after["lines"][k][0] > line[0] for k, line in before["lines"].items())
    return issues


def audit(row, calls):
    try:
        return _audit(row, calls)
    except (KeyError, IndexError, TypeError, ValueError):
        # A missing nullable field is not evidence for a null value.
        return dict(dict.fromkeys(ISSUES, 0), malformed_evidence=1)


def _audit(row, calls):
    case = row["case"]
    before, mid, after = (row[k] for k in ("before", "intermediate", "after"))
    phases = {c["phase"]: c for c in calls}
    retry = phases["retry"]
    issues = dict.fromkeys(ISSUES, 0)
    if case in MESSAGES:
        if len(phases) != len(calls) or len(calls) != (3 if case == "late" else 2):
            raise ValueError("unexpected recovery phases")
        probe = phases["probe"]
        issues = _message_issues(before, mid, after, calls, retry)
        issues["wrong_outcomes"] += int((probe["status"], probe["code"]) != (409, "SESSION_BUSY"))
        if case == "late":
            late = phases["late"]
            issues["wrong_outcomes"] += int((late["status"], late["code"]) != (409, "LEASE_LOST")
                                             or row["winner"] != after)
    else:
        issues.update(check(dict(row, case="A"), [retry]))
        if case in ("committed", "lost"):
            issues["inconsistent_receipts"] += int(mid != after)
        else:
            issues["partial_transaction_writes"] += int(mid != before)
    if case in PROCESSES:
        timing = row["timings"]
        issues["wrong_outcomes"] += int(row["exitcode"] != (0 if case == "late" else 17)
            or row["recovery_exit"] != 0 or timing["old_body"] != before["operations"][0]["body"]
            or (timing["state"], timing["version"]) !=
               (("submitted", 2) if case == "committed" else ("awaiting_confirmation", 1)))
    else:
        first = phases["injection"]
        if case == "lost":
            issues["wrong_outcomes"] += int(first["code"] != "ConnectionResetError"
                                            or row["discarded"] != retry["body"])
        else:
            issues["wrong_outcomes"] += int((first["status"], first["code"]) != (503, "STORE_UNAVAILABLE"))
    issues["foreign_key_violations"] = len(mid["fk"])+len(after["fk"])
    return issues


def score(rounds, calls):
    stats = Counter(dict.fromkeys(ISSUES, 0))
    stats.update(planned_rounds=len(rounds), completed_rounds=0, recovery_successes=0,
                 recovery_failures=0, successful_responses=0, expected_conflicts=0,
                 unexpected_conflicts=0, unexpected_errors=0, lock_timeouts=0,
                 planned_requests=0, completed_requests=0)
    details, failures = [], []
    for row in rounds:
        batch = [c for c in calls if c["id"] == row["id"]]
        case = row["case"]
        expected = 3 if case == "late" else 1 if case in ("uncommitted", "committed") else 2
        stats["planned_requests"] += expected
        for c in batch:
            status = c.get("status")
            stats["completed_requests"] += int(bool(status))
            stats["lock_timeouts"] += int(c.get("lock_timeout", False))
            if status == 200:
                stats["successful_responses"] += 1
            elif status == 409:
                correct = {"probe": "SESSION_BUSY", "late": "LEASE_LOST"}.get(c.get("phase")) == c.get("code")
                stats["expected_conflicts" if correct else "unexpected_conflicts"] += 1
            elif c.get("phase") != "injection" or c.get("code") not in ("ConnectionResetError", "STORE_UNAVAILABLE"):
                stats["unexpected_errors"] += 1
        errors = {}
        if "after" in row and len(batch) == expected:
            stats["completed_rounds"] += 1
            errors = audit(row, batch)
            stats.update(errors)
        else:
            errors["incomplete"] = 1
        ok = not any(errors.values())
        stats["recovery_successes" if ok else "recovery_failures"] += 1
        details.append(dict(case=case, ok=ok, exitcode=row.get("exitcode"),
                            timing={k: v for k, v in row.get("timings", {}).items()
                                    if k.endswith(("_ns", "_s"))}))
        if not ok:
            failures.append(dict(id=row["id"], issues=errors, error=row.get("error")))
    return dict(totals=dict(stats), groups=[], details=details, failures=failures)
