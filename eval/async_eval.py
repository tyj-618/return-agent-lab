"""Offline paired ASGI measurements. Run with no arguments or --replay FILE."""
import argparse
import asyncio
import hashlib
import json
import platform
import sqlite3
import tempfile
import threading
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from unittest.mock import patch

import fastapi
import httpx

from eval.execution_eval import consistent, evidence, percentiles
from eval.reliability.scenarios import digest
from return_agent import tools
from return_agent.api import create_app
from return_agent.execution import ExecutionConfig
from return_agent.session_store import SQLiteSessions

MODES = ("sync_threaded", "native_async")
DELAY = .025
ROOT = Path(__file__).resolve().parents[1]
INDEX = ContextVar("index", default=None)


def sources():
    files = [Path(__file__).resolve(), ROOT/"eval/execution_eval.py", ROOT/"eval/reliability/scenarios.py",
             *sorted((ROOT/"return_agent").glob("*.py")), *sorted((ROOT/"return_agent").glob("*.sql"))]
    return {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


def plan(sizes, repeat):
    for case, counts in (("A", sizes), ("B", [16])):
        for n in counts:
            for i in range(repeat):
                for mode in MODES[::1 if i % 2 == 0 else -1]:
                    yield case, n, i+1, mode
    for case in ("C_cancel", "C_late", "C_timeout", "D"):
        for mode in MODES:
            yield case, 4 if case == "D" else 1, 1, mode


def parameters(case):
    return ExecutionConfig(8, 32, 10, .5 if case == "C_timeout" else 30, 10), 2 if case == "B" else 8


class Probe:
    def __init__(self, case, n):
        self.case = case
        self.loop = asyncio.get_running_loop()
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()
        self.signal = threading.Event()
        self.lock = threading.Lock()
        self.model = []
        self.db = []
        self.cleanup = []
        self.samples = [dict(inputs=[]) for _ in range(n)]
        self.interrupted = False
        self.start = time.perf_counter_ns()

    def now(self):
        return time.perf_counter_ns() - self.start

    def observe(self, event):
        if event["phase"] == "request":
            self.samples[INDEX.get()].update(trace_id=event["trace_id"], queue_wait_ms=event["queue_wait_ms"])
            if self.case == "C_cancel":
                # Sync cooperative cancellation needs an explicit stop signal.
                self.signal.set()

    @contextmanager
    def measure(self, intervals):
        start = self.now()
        try:
            yield
        finally:
            intervals.append([threading.get_ident(), start, self.now(), INDEX.get()])

    def begin(self, messages, schemas):
        with self.lock:
            inputs = self.samples[INDEX.get()]["inputs"]
            inputs.append(digest([messages, schemas]))
            if len(inputs) > 1 or self.case in ("A", "B"):
                return False
            if all(s["inputs"] for s in self.samples):
                self.loop.call_soon_threadsafe(self.entered.set)
            return True

    @staticmethod
    def answer(messages):
        if messages[-1]["role"] == "user":
            return {"tool_calls": [dict(name="query_orders", id="q", arguments={}, arguments_raw="{}")]}
        if messages[-1]["role"] != "tool" or not json.loads(messages[-1]["content"])["ok"]:
            raise ValueError("Expected successful query")
        return {"text": "done"}

    def chat(self, messages, tools, timeout):
        with self.measure(self.model):
            if self.begin(messages, tools):
                if not self.signal.wait(10):
                    raise TimeoutError()
                if self.case == "C_cancel":
                    self.interrupted = True
                    raise asyncio.CancelledError()
            else:
                time.sleep(DELAY)
            return self.answer(messages)


class AsyncProbe(Probe):
    async def chat(self, messages, tools, timeout):
        with self.measure(self.model):
            if self.begin(messages, tools):
                try:
                    await self.gate.wait()
                except asyncio.CancelledError:
                    self.interrupted = True
                    if self.case == "C_cancel":
                        raise
                    await self.gate.wait()
            else:
                await asyncio.sleep(DELAY)
            return self.answer(messages)


async def run(path, case, n, iteration, mode):
    native = mode == MODES[1]
    p = (AsyncProbe if native else Probe)(case, n)
    config, threads = parameters(case)

    class MeasuredSessions(SQLiteSessions):
        def fail(self, op):
            token = INDEX.set(None)
            try:
                with p.measure(p.cleanup):
                    return super().fail(op)
            finally:
                INDEX.reset(token)

        @contextmanager
        def _db(self, **kwargs):
            if INDEX.get() is None:
                with super()._db(**kwargs) as db:
                    yield db
            else:
                with p.measure(p.db), super()._db(**kwargs) as db:
                    yield db

    query = tools.query_orders

    def timed_query(*args):
        with p.measure(p.db):
            return query(*args)

    repo = await asyncio.to_thread(MeasuredSessions, path, seed_new=True)
    app = create_app(sessions=repo, execution_config=config, execution_mode=mode,
                     blocking_workers=threads, execution_observer=p.observe,
                     **({"async_model": p} if native else {"model": p}))
    pool = app.state.executor
    probes = {}
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client):
        ids = [(await client.post("/v1/sessions", json={})).json()["session_id"] for _ in range(n+1)]
        before = await asyncio.to_thread(evidence, path)

        async def send(i):
            INDEX.set(i)
            row = p.samples[i]
            sid = ids[i]
            row.update(session_id=sid, op_key=str(i), action="message", start=p.now())
            try:
                response = await client.post(f"/v1/sessions/{sid}/messages",
                                             headers={"Idempotency-Key": str(i)},
                                             json={"text": "查询订单", "expected_version": 0})
            except asyncio.CancelledError:
                row.update(end=p.now(), outcome="cancelled", http=None, body=None)
            else:
                body = response.json()
                if body["trace_id"] != row["trace_id"]:
                    raise ValueError("Trace mismatch")
                if response.status_code == 200 and (body["reply"], body["session_id"], body["version"],
                                                    body["state"], body["preview"]) != ("done", sid, 1, "idle", None):
                    raise ValueError("Bad reply")
                row.update(end=p.now(), outcome=body.get("code", "success"),
                           http=response.status_code, body=digest(body))

        with patch.object(tools, "query_orders", timed_query):
            tasks = [asyncio.create_task(send(i)) for i in range(n)]
            try:
                if case.startswith("C") or case == "D":
                    await asyncio.wait_for(p.entered.wait(), 5)
                    if case == "D":
                        probes["start"] = p.now()
                        probes["health"] = (await client.get("/health")).status_code
                        probes["read"] = (await client.get("/v1/sessions/"+ids[-1])).status_code
                        probes["beats"] = []
                        for _ in range(4):
                            tick = p.loop.create_future()
                            p.loop.call_soon(tick.set_result, None)
                            await tick
                            probes["beats"].append(p.now())
                    else:
                        if case != "C_timeout":
                            tasks[0].cancel()
                        await asyncio.wait_for(tasks[0], 5)
                        probes["held"] = pool.snapshot()["active_workers"]
            finally:
                p.gate.set()
                p.signal.set()
                await asyncio.gather(*tasks)
                await asyncio.wait_for(pool.wait_idle(), 10)
        after = await asyncio.to_thread(evidence, path)
    return dict(case=case, n=n, iteration=iteration, mode=mode, config=vars(config), threads=threads,
                requests=p.samples, before=before, after=after, loop=threading.get_ident(),
                db=p.db, model=p.model, cleanup=p.cleanup, counters=pool.snapshot(), probes=probes, interrupted=p.interrupted)


def peak(intervals, *, threads=False):
    events = []
    for tid, start, end, _ in intervals:
        if not 0 <= start < end:
            raise ValueError("Bad interval")
        events.extend([(start, 1, tid), (end, -1, tid)])
    active = Counter()
    highest = 0
    # The per-thread subsequence is chronological. End (-1) precedes start
    # (+1) on ties, so adjacent half-open intervals can share a worker.
    for _, delta, tid in sorted(events):
        if threads and delta == 1 and active[tid]:
            raise ValueError(f"Overlapping blocking intervals on thread {tid}")
        active[tid] += delta
        highest = max(highest, sum(v > 0 for v in active.values()) if threads else active.total())
    return highest


def verify(run, expected, reference):
    case, n, iteration, mode = expected
    rows, counters = run["requests"], run["counters"]
    model, db, loop = run["model"], run["db"], run["loop"]
    config, threads = parameters(case)
    cancelled = case.startswith("C")
    outcome = ("MODEL_TIMEOUT" if case == "C_timeout" else "cancelled") if cancelled else "success"
    native = mode == MODES[1]
    if ((run["case"], run["n"], run["iteration"], run["mode"]) != expected
            or len(rows) != n or run["config"] != vars(config) or run["threads"] != threads
            or not consistent(run["before"], run["after"], rows)
            or len({r["session_id"] for r in rows}) != n
            or len(run["before"]["sessions"]) != n+1
            or counters["active_workers"] or counters["queued_requests"]
            or counters["peak_active_workers"] > config.max_workers
            or counters["late_result_discarded_count"] != int(cancelled)
            or counters["execution_timeout_count"] != int(case == "C_timeout")
            or counters["cancelled_count"] != int(outcome == "cancelled")):
        raise ValueError(f"Bad plan, counters or database facts: {expected}")
    # Validate the combined physical workload before aggregating repetitions.
    # Native model waits can overlap on the loop and are not blocking units.
    blocking = db if native else db + model
    if (any((tid == loop) != native for tid, *_ in model)
            or any(tid == loop for tid, *_ in db)
            or len({tid for tid, *_ in db+model if tid != loop}) > threads
            or peak(model) > config.max_workers or peak(blocking, threads=True) > threads
            or Counter(i for *_, i in model) != Counter({i: 1 if cancelled else 2 for i in range(n)})
            or Counter(i for *_, i in db) != Counter({i: 2 if cancelled else 4 for i in range(n)})):
        raise ValueError(f"Invalid work intervals: {expected}")
    for i, row in enumerate(rows):
        spans = sorted((a, b) for _, a, b, j in model if i == j)
        units = sorted((a, b) for _, a, b, j in db if i == j)
        expected_order = [*units[:2], spans[0]]
        if not cancelled:
            expected_order.extend([units[2], spans[1], units[3]])
            if not native and len({t for t, _, _, j in db+model if j == i}) != 1:
                raise ValueError("Synchronous worker changed")
        if (any(x[1] > y[0] for x, y in zip(expected_order, expected_order[1:]))
                or units[0][0] < row["start"] or units[-1][1] > row["end"]
                or row["outcome"] != outcome or not 0 <= row["start"] <= spans[0][0] < row["end"]
                or row["queue_wait_ms"] < 0 or row["inputs"] != reference[:len(spans)]
                or (not cancelled and spans[-1][1] > row["end"])):
            raise ValueError("Non-comparable request")
    probe = run["probes"]
    if bool(run["cleanup"]) != cancelled or any(tid == loop for tid, *_ in run["cleanup"]):
        raise ValueError("Invalid cleanup")
    if cancelled:
        if (run["interrupted"] != (native or case == "C_cancel") or
                (case != "C_cancel" and (probe["held"] != 1 or model[0][2] < rows[0]["end"]))):
            raise ValueError("Incorrect cancellation")
    if case == "D":
        beats = probe["beats"]
        if (probe["health"] != 200 or probe["read"] != 200 or len(beats) != 4
                or beats != sorted(set(beats)) or not probe["start"] < beats[0]
                or sum(a <= probe["start"] and b >= beats[-1] for _, a, b, _ in model) != n):
            raise ValueError("Probe outside model wait")


def replay(data):
    expected = list(plan(data["sizes"], data["repeat"]))
    if len(data["runs"]) != len(expected) or data["delay_seconds"] != DELAY:
        raise ValueError("Incomplete plan")
    reference = data["runs"][0]["requests"][0]["inputs"]
    if len(reference) != 2:
        raise ValueError("Expected two model inputs")
    groups = defaultdict(list)
    for run, key in zip(data["runs"], expected):
        verify(run, key, reference)
        case, n, _, mode = key
        groups[f"{case}/{n}/{mode}"].append(run)
    summary = {}
    for key, runs in groups.items():
        requests = [r for run in runs for r in run["requests"]]
        elapsed = sum(max(r["end"] for r in run["requests"])-min(r["start"] for r in run["requests"])
                      for run in runs)/1e9
        totals = Counter(r["outcome"] for r in requests)
        samples = [dict(queue_wait_ms=r["queue_wait_ms"], total_duration_ms=(r["end"]-r["start"])/1e6)
                   for r in requests]
        summary[key] = dict(counts=dict(totals), seconds=round(elapsed, 6),
                            successes_per_second=round(totals["success"]/elapsed, 2),
                            model_peak=max(peak(r["model"]) for r in runs),
                            waiting_threads=max(peak([s for s in r["model"] if s[0] != r["loop"]], threads=True)
                                                for r in runs),
                            db_threads=max(peak(r["db"], threads=True) for r in runs), **percentiles(samples))
    return summary


async def evaluate(sizes=(1, 4, 8, 16, 32), repeat=5):
    data = dict(environment=dict(python=platform.python_version(), os=platform.system(), machine=platform.machine(),
                                 sqlite=sqlite3.sqlite_version, httpx=httpx.__version__, fastapi=fastapi.__version__,
                                 transport="ASGITransport", real_llm=False),
                sizes=list(sizes), repeat=repeat, delay_seconds=DELAY, sha256=sources(), runs=[])
    with tempfile.TemporaryDirectory() as tmp:
        for mode in MODES:
            await run(Path(tmp)/f"warm-{mode}.db", "A", 4, 0, mode)
        for i, args in enumerate(plan(sizes, repeat)):
            data["runs"].append(await run(Path(tmp)/f"{i}.db", *args))
    data["summary"] = replay(data)
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--replay", type=Path)
    args = parser.parse_args()
    if args.replay:
        saved = json.loads(args.replay.read_text())
        summary = replay(saved)
        if saved["summary"] != summary or saved["sha256"] != sources():
            raise SystemExit("Summary or source mismatch")
        print(json.dumps(summary, indent=2))
    else:
        print(json.dumps(asyncio.run(evaluate()), separators=(",", ":")))
