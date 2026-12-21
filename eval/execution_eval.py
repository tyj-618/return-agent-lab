"""Offline event-gated ASGI capacity experiment. No network or provider calls."""
import asyncio
import hashlib
import json
import math
import platform
import sqlite3
import tempfile
import threading
from collections import Counter
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path

import fastapi
import httpx

from eval.reliability.scenarios import digest, snapshot
from return_agent import store
from return_agent.api import create_app
from return_agent.execution import ExecutionConfig


class GateModel:
    def __init__(self, target):
        self.target = target
        self.full = threading.Event()
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.active = self.peak = self.calls = 0

    def chat(self, messages, tools, timeout):
        with self.lock:
            self.active += 1
            self.calls += 1
            self.peak = max(self.peak, self.active)
            if self.active == self.target:
                self.full.set()
        try:
            if not self.release.wait(15):
                raise TimeoutError()
            return {"text": messages[-1]["content"]}
        finally:
            with self.lock:
                self.active -= 1


def percentiles(rows):
    def stats(field):
        data = sorted(r[field] for r in rows)
        return {f"p{p}": round(data[math.ceil(len(data)*p/100)-1], 3) for p in (50, 95, 99)}
    return {field: stats(field) for field in ("queue_wait_ms", "total_duration_ms")}


def evidence(path):
    """Only synthetic identifiers, quantities, status and digests leave the DB."""
    state = snapshot(path)
    # R07 normalizes a missing receipt to an empty body and HTTP 200. Preserve
    # SQL NULL explicitly here without changing the historical R07 format.
    operations = []
    with closing(store.connect(path)) as db:
        for row in db.execute("""SELECT session_id,op_key,action,status,trace_id,
                                 lease_until IS NULL AS lease_clear,response_json
                                 FROM operations ORDER BY session_id,op_key"""):
            op = dict(row)
            raw = op.pop("response_json")
            op["lease_clear"] = bool(op["lease_clear"])
            body = json.loads(raw) if raw is not None else None
            op["http"] = body.get("http_status", 200) if raw is not None else None
            op["body"] = digest(body) if raw is not None else None
            operations.append(op)
    return dict(operations=operations, **{k: state[k] for k in ("hashes", "fk", "lines", "sessions", "turns")})


HTTP = {"success": 200, "cancelled": None, "MODEL_TIMEOUT": 504, "QUEUE_TIMEOUT": 503,
        "AGENT_BUSY": 503, "SESSION_BUSY": 409}


def consistent(before, after, requests):
    """Rebuild exact expected rows from the independent request/response log."""
    unchanged = ("order_lines", "confirmations", "return_requests", "previews")
    if (before["operations"] or before["turns"] or before["fk"] or after["fk"]
            or before["lines"] != after["lines"]
            or any(before["hashes"][t] != after["hashes"][t] for t in unchanged)):
        return False
    sessions = {s["session_id"] for s in before["sessions"]}
    winners, traces, wanted = set(), set(), []
    for i, r in enumerate(requests):
        sid, trace, outcome = r["session_id"], r["trace_id"], r["outcome"]
        if (sid not in sessions or r["op_key"] != str(i) or r["action"] != "message"
                or not trace or trace in traces or outcome not in HTTP or r["http"] != HTTP[outcome]):
            return False
        if outcome == "cancelled":
            if r["body"] is not None:
                return False
        elif not isinstance(r["body"], str) or len(r["body"]) != 64:
            return False
        traces.add(trace)
        success = outcome == "success"
        if success:
            if sid in winners:
                return False
            winners.add(sid)
        elif outcome not in ("cancelled", "MODEL_TIMEOUT"):
            # No registration for queue rejection, queue timeout or session loser.
            continue
        wanted.append(dict(session_id=sid, op_key=r["op_key"], action="message", trace_id=trace,
                           status="succeeded" if success else "failed", lease_clear=True,
                           body=r["body"] if success else None, http=200 if success else None))
    expected = [dict(s, version=int(s["session_id"] in winners)) for s in before["sessions"]]
    if after["sessions"] != expected:
        return False
    if sorted((t["session_id"], t["turn_no"]) for t in after["turns"]) != sorted((s, 1) for s in winners):
        return False
    # Compare multisets, so duplicate rows cannot disappear in an index.
    return Counter(map(digest, after["operations"])) == Counter(map(digest, wanted))


async def scenario(path, case, n, workers, queue):
    config = ExecutionConfig(workers, queue, queue_timeout_seconds=0.5 if case == "queue_timeout" else 5,
                             total_timeout_seconds=0.5 if case == "execution_timeout" else 60)
    target = 1 if case in ("same_session", "cancel") else workers
    model = GateModel(target)
    events = []
    index = ContextVar("index")
    traces = {}
    settled = asyncio.Event()

    def observe(event):
        if event["phase"] == "request":
            traces[index.get()] = event["trace_id"]
        events.append(event)
        if event["phase"] == "request" and sum(e["phase"] == "request" for e in events) == n-target:
            settled.set()
        if (case == "capacity" and event["active_workers"] == target
                and event["queued_requests"] == queue and event["rejected_requests"] == n-target-queue):
            settled.set()

    app = await asyncio.to_thread(create_app, model=model, db_path=path, execution_config=config,
                                  execution_observer=observe)
    pool = app.state.executor
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client):
        ids = [(await client.post("/v1/sessions", json={})).json()["session_id"]
               for _ in range(1 if case == "same_session" else n)]
        before = await asyncio.to_thread(evidence, path)
        requests = [None] * n

        async def send(i):
            sid = ids[i % len(ids)]
            index.set(i)
            fact = dict(session_id=sid, op_key=str(i), action="message")
            try:
                response = await client.post(f"/v1/sessions/{sid}/messages",
                                             headers={"Idempotency-Key": fact["op_key"]},
                                             json={"text": f"item-{i}", "expected_version": 0})
            except asyncio.CancelledError:
                fact.update(outcome="cancelled", http=None, body=None)
            else:
                body = response.json()
                if body["trace_id"] != traces[i]:
                    raise ValueError("Mismatched HTTP trace")
                if response.status_code == 200:
                    if body["session_id"] != sid or body["reply"] != f"item-{i}" or body["version"] != 1:
                        raise ValueError("Incorrect response")
                    outcome = "success"
                else:
                    outcome = body["code"]
                fact.update(outcome=outcome, http=response.status_code, body=digest(body))
            requests[i] = dict(fact, trace_id=traces[i])

        tasks = [asyncio.create_task(send(i)) for i in range(n)]
        try:
            if not await asyncio.to_thread(model.full.wait, 8):
                raise RuntimeError("Model barrier not reached")
            if case == "cancel":
                tasks[0].cancel()
                await tasks[0]
            elif case == "execution_timeout":
                await asyncio.wait_for(tasks[0], 5)
            else:
                await asyncio.wait_for(settled.wait(), 8)
            health = (await client.get("/health")).status_code
        finally:
            model.release.set()
            await asyncio.gather(*tasks)
            await asyncio.wait_for(pool.wait_idle(), 10)
        after = await asyncio.to_thread(evidence, path)
        counts = pool.snapshot()
    expected = {
        "capacity": Counter(success=workers+queue, AGENT_BUSY=n-workers-queue),
        "same_session": Counter(success=1, SESSION_BUSY=1),
        "queue_timeout": Counter(success=workers, QUEUE_TIMEOUT=queue),
        "cancel": Counter(cancelled=1),
        "execution_timeout": Counter(MODEL_TIMEOUT=1),
    }[case]
    totals = Counter(r["outcome"] for r in requests)
    discarded = totals["MODEL_TIMEOUT"] + totals["cancelled"]

    def measurements(phase):
        fields = ("trace_id", "outcome", "queue_wait_ms", "total_duration_ms", "worker_execution_ms", "model_duration_ms")
        return [{k: e[k] for k in fields} for e in events if e["phase"] == phase]

    samples = measurements("request")
    timings = {code: percentiles([r for r in samples if r["outcome"] == code]) for code in totals}
    ok = consistent(before, after, requests)
    if (not ok or totals != expected or health != 200 or model.peak != target
            or counts["peak_active_workers"] > workers or counts["peak_queued_requests"] > queue
            or counts["queued_requests"] or counts["active_workers"]
            or counts["late_result_discarded_count"] != discarded
            or counts["execution_timeout_count"] != totals["MODEL_TIMEOUT"]
            or counts["rejected_requests"] != totals["AGENT_BUSY"]
            or counts["queue_timeout_count"] != totals["QUEUE_TIMEOUT"]
            or model.calls != totals["success"] + discarded
            or Counter((s["trace_id"], s["outcome"]) for s in samples)
            != Counter((r["trace_id"], r["outcome"]) for r in requests)):
        raise AssertionError((case, totals, counts, ok))
    return dict(case=case, requests=n, config=vars(config), model_peak=model.peak,
                worker_peak=counts["peak_active_workers"], queue_peak=counts["peak_queued_requests"],
                success=totals["success"], conflicts=totals["SESSION_BUSY"], rejected=totals["AGENT_BUSY"],
                queue_timeouts=totals["QUEUE_TIMEOUT"], execution_timeouts=counts["execution_timeout_count"],
                cancelled=totals["cancelled"], late_discarded=counts["late_result_discarded_count"],
                unexpected=sum((totals-expected).values()), health=health, consistent=ok,
                timings=timings, samples=samples, workers=measurements("worker"),
                request_facts=requests, before=before, after=after)


async def evaluate(workers=(1, 2, 4, 8), requests=20, queue=4):
    plans = [("capacity", requests, w, queue) for w in workers]
    plans.extend([("same_session", 2, 2, 0), ("queue_timeout", 3, 1, 2),
                  ("cancel", 1, 1, 0), ("execution_timeout", 1, 1, 0)])
    runs = []
    with tempfile.TemporaryDirectory() as folder:
        for i, plan in enumerate(plans):
            runs.append(await scenario(Path(folder)/f"{i}.db", *plan))
    root = Path(__file__).resolve().parents[1]
    files = [Path(__file__).resolve(), root/"eval/reliability/scenarios.py",
             *sorted((root/"return_agent").glob("*.py"))]
    return dict(environment=dict(python=platform.python_version(), os=platform.system(),
                                 machine=platform.machine(), fastapi=fastapi.__version__,
                                 httpx=httpx.__version__, sqlite=sqlite3.sqlite_version,
                                 transport="ASGITransport", model="event-gated echo", real_llm=False),
                sha256={str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files},
                runs=runs)


if __name__ == "__main__":
    print(json.dumps(asyncio.run(evaluate()), indent=2))
