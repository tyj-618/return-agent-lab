"""Offline ASGI workload. Each round owns its synthetic file and two apps."""
import asyncio
import hashlib
import json
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from time import perf_counter_ns as tick

import httpx

from return_agent import store
from return_agent.api import create_app
from return_agent.api_runtime import DemoModel, tool_call
from return_agent.session_store import SQLiteSessions, ServiceError

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
sample = ContextVar("sample", default=None)


class Script(DemoModel):
    def chat(self, messages, tools, timeout=None):
        last = messages[-1]
        if last["role"] == "user" and last["content"].startswith("订单行 "):
            return tool_call("preview_return_request", order_line_id=int(last["content"].split()[1]), quantity=1)
        return super().chat(messages, tools, timeout)


class ObservedSessions(SQLiteSessions):
    @contextmanager
    def _db(self, *, write=False):
        record = sample.get() if write else None
        if record is not None:
            record["entered"] = tick()
        try:
            with super()._db(write=write) as db:
                if record is not None:
                    record["acquired"] = tick()
                yield db
        except ServiceError as exc:
            if record is not None and isinstance(exc.__cause__, store.StoreTimeout):
                record["lock_timeout"] = True
            raise
        finally:
            if record is not None:
                record["left"] = tick()


def client(path, clock=lambda: NOW, model=None):
    repo = ObservedSessions(path, clock=clock, seed_new=True)
    app = create_app(model=model or Script(), sessions=repo, clock=clock)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local")


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def snapshot(path):
    with closing(store.connect(path)) as db:
        def rows(sql):
            return [dict(r) for r in db.execute(sql)]
        tables = ["confirmations", "return_requests", "order_lines", "previews",
                  "chat_sessions", "operations", "chat_turns"]
        hashes = {t: digest(rows(f"SELECT * FROM {t} ORDER BY rowid")) for t in tables}
        ops = rows("SELECT session_id,op_key,action,status,trace_id,response_json FROM operations")
        for op in ops:
            body = json.loads(op.pop("response_json") or "{}")
            op["http"] = body.pop("http_status", 200)
            op["body"] = digest(body)
        return dict(hashes=hashes, fk=rows("PRAGMA foreign_key_check"),
                    lines={str(i): [r, p] for i, r, p in db.execute(
                        "SELECT order_line_id,reserved_qty,purchased_qty FROM order_lines")},
                    sessions=rows("SELECT session_id,version,state,request_id FROM chat_sessions"),
                    turns=rows("SELECT session_id,turn_no FROM chat_turns"),
                    previews=rows("SELECT * FROM previews"), operations=ops,
                    confirmations=rows("SELECT * FROM confirmations"),
                    seed_requests=digest(rows("SELECT * FROM return_requests WHERE request_id IN (9001,9002)")),
                    requests=rows("SELECT * FROM return_requests WHERE request_id NOT IN (9001,9002)"))


async def prepare(path, app, case, n):
    if case == "D":
        with closing(store.connect(path)) as db, db:
            db.execute("UPDATE order_lines SET reserved_qty=purchased_qty-1 WHERE order_line_id=101")
    if case == "E":
        with closing(store.connect(path)) as db, db:
            db.executemany("INSERT INTO order_lines VALUES (?,?,'U001','demo',1,1,1,0,1)",
                           [(10000+i, 20000+i) for i in range(n)])
    plans = []
    for i in range(n if case in ("D", "E") else 1):
        line = 10000+i if case == "E" else 101
        sid = (await app.post("/v1/sessions", json={})).raise_for_status().json()["session_id"]
        res = await app.post(f"/v1/sessions/{sid}/messages", headers={"Idempotency-Key": "prepare"},
                             json={"text": f"订单行 {line} 退1件", "expected_version": 0})
        body = res.raise_for_status().json()
        if body["version"] != 1 or body["preview"]["order_line_id"] != line:
            raise ValueError("invalid fixture")
        plans.append((sid, body["preview"]["preview_id"]))
    return plans


async def send(app, sid, pid, key, action="confirm"):
    data = dict(session_id=sid, preview_id=pid, key=key, action=action)
    token = sample.set(data)
    data["start"] = tick()
    try:
        payload = {"text": "resume"} if action == "messages" else {"preview_id": pid}
        result = await app.post(f"/v1/sessions/{sid}/{action}", headers={"Idempotency-Key": key},
                                json=dict(payload, expected_version=1))
        data["end"] = tick()
        body = result.json()
        data.update(status=result.status_code, body=digest(body), trace_id=body.get("trace_id"),
                    request_id=body.get("request_id"), code=body.get("code"),
                    version=body.get("version"), state=body.get("state"),
                    returned_pid=body.get("preview_id"), returned_sid=body.get("session_id"))
    except Exception as exc:
        data.update(end=tick(), status=0, code=type(exc).__name__)
    finally:
        sample.reset(token)
    return data


async def race(path, case, n, rng, row):
    async with client(path) as a, client(path) as b:
        plans = await prepare(path, a, case, n)
        row["before"] = snapshot(path)
        order = list(range(n))
        rng.shuffle(order)
        gate = asyncio.Barrier(n+1)

        async def fire(index, i):
            sid, pid = plans[i % len(plans)]
            action = "cancel" if case == "C" and i % 2 else "confirm"
            await asyncio.wait_for(gate.wait(), 15)
            record = await send((a, b)[index%2], sid, pid, str(0 if case == "A" else i), action)
            return dict(record, app=index%2)

        tasks = [asyncio.create_task(fire(index, i)) for index, i in enumerate(order)]
        try:
            await asyncio.wait_for(gate.wait(), 15)
            calls = await asyncio.wait_for(asyncio.gather(*tasks), 60)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 10)
        row["wall_ns"] = max(c["end"] for c in calls) - min(c["start"] for c in calls)
        row["after"] = snapshot(path)
        return calls
