import asyncio
import json
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx

from return_agent import store
from return_agent.api import create_app
from return_agent.api_runtime import DemoModel, tool_call

TEXT = "我想退一件蓝色短袖"


class RecordingModel(DemoModel):
    def __init__(self):
        self.calls = []

    def chat(self, messages, tools, timeout=None):
        self.calls.append(list(messages))
        return super().chat(messages, tools, timeout)


class PersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "sessions.db"
        self.now = datetime(2026, 12, 14, tzinfo=timezone.utc)
        self.model = RecordingModel()
        self.a = self.app()
        self.sid = await self.create(self.a)
        self.before = self.business()

    def app(self, user="U001", model=None):
        app = create_app(db_path=self.path, model=model or self.model,
                         identity=lambda: user, clock=lambda: self.now)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local")
        self.addAsyncCleanup(client.aclose)
        return client

    def sql(self, statement, args=()):
        with closing(store.connect(self.path)) as db, db:
            return [tuple(r) for r in db.execute(statement, args)]

    def business(self):
        return [self.sql(f"SELECT * FROM {name} ORDER BY rowid")
                for name in ("order_lines", "return_requests", "confirmations")]

    def tearDown(self):
        self.assertEqual(self.business(), self.before)

    async def create(self, client):
        res = await client.post("/v1/sessions", json={})
        self.assertEqual(res.status_code, 201)
        return res.json()["session_id"]

    async def read(self, client, sid=None, status=200):
        res = await client.get("/v1/sessions/" + (sid or self.sid))
        self.assertEqual(res.status_code, status)
        return res.json()

    async def send(self, client, text=TEXT, key="k", version=0, sid=None):
        return await client.post(f"/v1/sessions/{sid or self.sid}/messages",
                                 headers={"Idempotency-Key": key},
                                 json={"text": text, "expected_version": version})

    def turns(self):
        return [json.loads(r[0]) for r in self.sql(
            "SELECT messages_json FROM chat_turns WHERE session_id=? ORDER BY turn_no", (self.sid,))]

    async def restart(self):
        await self.a.aclose()
        return self.app()

    async def test_create_restart(self):
        self.assertEqual((await self.read(await self.restart()))["session_id"], self.sid)

    async def test_complete_history(self):
        await self.send(self.a)
        await self.send(await self.restart(), "下一轮", "b", 1)
        first, second = self.turns()
        self.assertEqual([m["role"] for m in first],
                         ["user", "assistant", "tool", "assistant", "tool", "assistant"])
        self.assertEqual([m["role"] for m in second], ["user", "assistant"])
        self.assertEqual(self.model.calls[-1][1:-1], first)

    async def test_nested_tool_history(self):
        await self.send(self.a)
        await self.send(await self.restart(), "下一轮", "b", 1)
        history = self.model.calls[-1]
        for i in (2, 4):
            call = history[i]["tool_calls"][0]
            self.assertEqual(call["id"], history[i+1]["tool_call_id"])
            self.assertTrue(json.loads(history[i+1]["content"])["ok"])
        self.assertEqual(json.loads(call["function"]["arguments"])["order_line_id"], 101)

    async def test_version_restart(self):
        await self.send(self.a)
        b = await self.restart()
        self.assertEqual((await self.read(b))["version"], 1)
        self.assertEqual((await self.send(b, key="new")).json()["code"], "VERSION_CONFLICT")

    async def test_preview_restart(self):
        preview = (await self.send(self.a)).json()["preview"]
        self.now += timedelta(minutes=15)
        self.assertEqual((await self.read(await self.restart()))["preview"], preview)

    async def test_expired_restart_and_replay(self):
        old = (await self.send(self.a)).json()
        self.now += timedelta(minutes=31)
        b = await self.restart()
        self.assertEqual((await self.send(b)).json(), old)
        view = await self.read(b)
        self.assertEqual((view["preview"], view["state"]), (None, "idle"))

    async def test_four_sessions_two_owners(self):
        b = self.app("U002")
        pairs = [(self.a, self.sid), (b, await self.create(b)),
                 (self.a, await self.create(self.a)), (b, await self.create(b))]
        for client, sid in pairs:
            res = await self.send(client, sid=sid)
            self.assertEqual(res.json()["preview"]["order_line_id"], 101 if client is self.a else 501)
        for client, sid in reversed(pairs):
            other = b if client is self.a else self.a
            await self.read(other, sid, 404)
            self.assertEqual((await self.send(other, sid=sid)).status_code, 404)
            await self.send(client, sid, "next", 1, sid)
            self.assertEqual([m["content"] for m in self.model.calls[-1] if m["role"] == "user"],
                             [TEXT, sid])

    async def test_confirm_hint_restart(self):
        original = (await self.send(self.a)).json()
        self.now += timedelta(minutes=5)
        reply = (await self.send(await self.restart(), "确认提交", "b", 1)).json()
        self.assertEqual(reply["preview"], original["preview"])
        self.assertEqual(reply["version"], 2)
        self.assertEqual(self.turns()[1][0]["content"], "确认提交")
        self.assertEqual(len(self.model.calls), 3)

    async def test_restart_replay(self):
        r = await self.send(self.a)
        self.assertEqual((await self.send(await self.restart(), " "+TEXT+" ")).json(), r.json())
        self.assertEqual(len(self.turns()), 1)

    async def test_replay_skips_model(self):
        await self.send(self.a)
        calls = len(self.model.calls)
        await self.send(await self.restart())
        self.assertEqual(len(self.model.calls), calls)

    async def test_new_payload_conflicts(self):
        await self.send(self.a)
        b = await self.restart()
        for r in (await self.send(b, "其他"), await self.send(b, version=1)):
            self.assertEqual((r.status_code, r.json()["code"]), (409, "KEY_CONFLICT"))

    async def test_old_receipt(self):
        old = await self.send(self.a)
        await self.send(self.a, key="b", version=1)
        latest = await self.read(self.a)
        b = await self.restart()
        self.assertEqual((await self.send(b)).json(), old.json())
        self.assertEqual(await self.read(b), latest)
        self.assertNotEqual(old.json()["preview"], latest["preview"])

    async def test_failed_retry(self):
        with patch.object(self.model, "chat", side_effect=TimeoutError):
            self.assertEqual((await self.send(self.a)).status_code, 504)
        self.assertEqual(self.sql("SELECT status,response_json FROM operations"), [("failed", None)])
        b = await self.restart()
        self.assertEqual((await self.send(b, "异参")).json()["code"], "KEY_CONFLICT")
        self.assertEqual((await self.send(b)).status_code, 200)
        self.assertEqual(len(self.turns()), 1)

    async def test_failure_keeps_history(self):
        await self.send(self.a)
        before = await self.read(self.a), self.turns()
        with patch.object(self.model, "chat", side_effect=[
                tool_call("preview_return_request", order_line_id=102, quantity=1), RuntimeError()]):
            self.assertEqual((await self.send(self.a, "换", "b", 1)).status_code, 503)
        self.assertEqual((await self.read(await self.restart()), self.turns()), before)

    async def test_commit_rollback(self):
        self.sql("""CREATE TRIGGER inject BEFORE UPDATE OF status ON operations
                    WHEN NEW.status='succeeded' BEGIN SELECT RAISE(ABORT,'fail'); END""")
        self.assertEqual((await self.send(self.a)).status_code, 503)
        self.assertEqual(self.turns(), [])
        self.assertEqual((await self.read(self.a))["version"], 0)
        self.assertEqual(self.sql("SELECT status,response_json FROM operations"), [("failed", None)])
        self.sql("DROP TRIGGER inject")
        self.assertEqual((await self.send(self.a)).status_code, 200)

    async def test_lost_response(self):
        await self.send(self.a)
        stored, = self.sql("SELECT response_json FROM operations")[0]
        res = await self.send(await self.restart())
        self.assertEqual(res.json(), json.loads(stored))
        self.assertEqual(len(self.turns()), 1)

    async def block(self, fail=False, key="k"):
        entered, release = threading.Event(), threading.Event()
        model = DemoModel()

        def wait(*args, **kwargs):
            entered.set()
            if not release.wait(8) or fail:
                raise RuntimeError()
            return {"text": "迟到"}

        model.chat = wait
        client = self.app(model=model)
        task = asyncio.create_task(self.send(client, key=key))
        self.addCleanup(release.set)
        self.assertTrue(await asyncio.to_thread(entered.wait, 5))
        return task, release

    async def test_same_key_processing(self):
        task, release = await self.block()
        try:
            r = await self.send(self.a)
            self.assertEqual((r.status_code, r.json()["code"]), (409, "SESSION_BUSY"))
            self.assertEqual((await self.send(self.a, "异参")).json()["code"], "KEY_CONFLICT")
        finally:
            release.set()
        self.assertEqual((await task).status_code, 200)

    async def test_independent_models_overlap(self):
        other = await self.create(self.a)
        barrier = threading.Barrier(2, timeout=5)
        def meet(*args, **kwargs):
            barrier.wait()
            return {"text": "完成"}
        with patch.object(self.model, "chat", meet):
            results = await asyncio.gather(self.send(self.a), self.send(self.app(), sid=other))
        self.assertEqual([r.status_code for r in results], [200, 200])

    async def test_second_app_sees_busy(self):
        task, release = await self.block()
        try:
            self.assertEqual((await self.send(self.a, key="b")).json()["code"], "SESSION_BUSY")
            self.assertEqual((await self.read(self.a))["version"], 0)
        finally:
            release.set()
        self.assertEqual((await task).status_code, 200)

    async def test_same_version_one_winner(self):
        results = await asyncio.gather(self.send(self.a), self.send(self.app(), key="b"))
        self.assertEqual(sorted(r.status_code for r in results), [200, 409])
        self.assertEqual(len(self.turns()), 1)
        self.assertEqual(self.sql("SELECT count(*) FROM operations WHERE status='succeeded'"), [(1,)])

    async def test_write_during_model(self):
        task, release = await self.block()
        try:
            other = await self.create(self.a)
            self.assertEqual((await self.send(self.a, sid=other)).status_code, 200)
            self.assertFalse(task.done())
        finally:
            release.set()
        self.assertEqual((await task).status_code, 200)

    async def test_expired_same_key_replaced(self):
        task, release = await self.block()
        first = self.sql("SELECT attempt_id FROM operations")
        self.now += timedelta(minutes=2)
        try:
            self.assertEqual((await self.send(self.a)).status_code, 200)
            self.assertNotEqual(first, self.sql("SELECT attempt_id FROM operations"))
        finally:
            release.set()
        self.assertEqual((await task).status_code, 409)
        self.assertEqual(len(self.turns()), 1)

    async def test_expired_other_key_late_result(self):
        task, release = await self.block()
        self.now += timedelta(minutes=2)
        try:
            new = await self.send(self.a, key="new")
        finally:
            release.set()
        self.assertEqual((await task).json()["code"], "LEASE_LOST")
        self.assertEqual((await self.read(self.a))["preview"], new.json()["preview"])
        self.assertEqual(self.sql("SELECT status FROM operations ORDER BY op_key"),
                         [("expired",), ("succeeded",)])

    async def test_old_failure_cannot_release_successor(self):
        old, finish = await self.block(fail=True)
        self.now += timedelta(minutes=2)
        new, release = await self.block()
        try:
            finish.set()
            self.assertEqual((await old).status_code, 503)
            self.assertEqual((await self.send(self.a)).json()["code"], "SESSION_BUSY")
        finally:
            release.set()
        self.assertEqual((await new).status_code, 200)

    async def test_expired_without_successor(self):
        task, release = await self.block()
        self.now += timedelta(minutes=2)
        release.set()
        self.assertEqual((await task).status_code, 409)
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.sql("SELECT status FROM operations"), [("expired",)])

    async def test_business_connection_readonly(self):
        original = store.list_order_lines
        flags = []
        def inspect(conn, owner):
            flags.append(conn.execute("PRAGMA query_only").fetchone()[0])
            return original(conn, owner)
        with patch.object(store, "list_order_lines", inspect):
            await self.send(self.a)
        self.assertEqual(flags, [1])

    async def test_late_success_while_successor_still_processing(self):
        old, finish = await self.block()
        self.now += timedelta(seconds=90)
        new, release = await self.block()
        try:
            finish.set()
            self.assertEqual((await old).json()["code"], "LEASE_LOST")
            self.assertEqual(self.turns(), [])
            self.assertEqual((await self.read(self.a))["version"], 0)
            self.assertEqual((await self.send(self.a)).json()["code"], "SESSION_BUSY")
        finally:
            release.set()
        self.assertEqual((await new).status_code, 200)

    async def test_unexpired_after_agent_budget(self):
        task, release = await self.block()
        self.now += timedelta(seconds=61)
        try:
            self.assertEqual((await self.send(self.a)).json()["code"], "SESSION_BUSY")
        finally:
            release.set()
        self.assertEqual((await task).status_code, 200)

    async def test_crash_after_acquire(self):
        code = """
import os, sys
from datetime import datetime
from return_agent.session_store import SQLiteSessions, Attempt
path, sid, now, text = sys.argv[1:]
repo = SQLiteSessions(path, clock=lambda: datetime.fromisoformat(now))
repo.acquire(Attempt.message(sid, "U001", "k", text, 0, "crash"))
os._exit(17)
"""
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code, str(self.path), self.sid, self.now.isoformat(), TEXT)
        self.assertEqual(await child.wait(), 17)
        b = await self.restart()
        self.assertEqual((await self.send(b)).json()["code"], "SESSION_BUSY")
        self.now += timedelta(seconds=90)
        self.assertEqual((await self.send(b)).status_code, 200)
        self.assertEqual(len(self.turns()), 1)

    async def test_restart_after_process_commit(self):
        code = """
import sys
from datetime import datetime
from return_agent.session_store import SQLiteSessions
from return_agent.service import SessionService
path, sid, now, text = sys.argv[1:]
clock = lambda: datetime.fromisoformat(now)
repo = SQLiteSessions(path, clock=clock)
service = SessionService(sessions=repo, connect=repo.connect, clock=clock)
service.message(sid, "U001", "k", text, 0, "committed")
"""
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", code, str(self.path), self.sid, self.now.isoformat(), TEXT)
        self.assertEqual(await child.wait(), 0)
        b = await self.restart()
        r = await self.send(b)
        self.assertEqual(r.json()["trace_id"], "committed")
        self.assertEqual(self.model.calls, [])
        self.assertEqual((await self.read(b))["preview"], r.json()["preview"])
        self.assertEqual(len(self.turns()), 1)

    async def test_database_rejects_two_processing_rows(self):
        task, release = await self.block()
        try:
            import sqlite3
            with self.assertRaises(sqlite3.IntegrityError):
                self.sql("""INSERT INTO operations
                            SELECT session_id,'other',action,payload_digest,status,response_json,
                                   trace_id,'other',lease_until,created_at,updated_at FROM operations""")
        finally:
            release.set()
        self.assertEqual((await task).status_code, 200)

    async def test_success_replays_while_new_turn_processing(self):
        await self.send(self.a, key="first")
        entered, release = threading.Event(), threading.Event()

        def wait(*args, **kwargs):
            entered.set()
            if not release.wait(8):
                raise RuntimeError()
            return {"text": "完成"}

        with patch.object(self.model, "chat", wait):
            task = asyncio.create_task(self.send(self.a, key="next", version=1))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                replay = await self.send(self.app(), key="first")
                self.assertEqual(replay.json()["version"], 1)
            finally:
                release.set()
            self.assertEqual((await task).json()["version"], 2)

    async def check_preview_change(self, column, value):
        # Commit a different preview first so a failed turn must preserve it.
        with patch.object(self.model, "chat", side_effect=[
                tool_call("preview_return_request", order_line_id=102, quantity=1),
                {"text": "上一次预览"}]):
            first = await self.send(self.a)
        self.assertEqual(first.json()["preview"]["order_line_id"], 102)
        previous = await self.read(self.a), self.turns()
        receipt = self.sql("SELECT response_json FROM operations WHERE op_key='k'")
        original = self.sql(f"SELECT {column} FROM order_lines WHERE order_line_id=101")[0][0]
        snapshots = []

        def answer(messages, tools, timeout):
            result = DemoModel().chat(messages, tools, timeout)
            if result.get("text"):
                plan = json.loads(messages[-1]["content"])["data"]["plan"]
                snapshots.append((plan["order_line_id"], plan["quantity"], self.business()))
                # Independent writer commits after preview, before the final model reply.
                self.sql(f"UPDATE order_lines SET {column}={value} WHERE order_line_id=101")
                snapshots.append(self.business())
            return result

        try:
            with patch.object(self.model, "chat", answer):
                res = await self.send(self.a, key="next", version=1)
            self.assertEqual(snapshots[0], (101, 1, self.before))
            self.assertNotEqual(snapshots[1][0], self.before[0])
            self.assertEqual(snapshots[1][1:], self.before[1:])
            self.assertEqual(self.business(), snapshots[1])
            data = res.json()
            self.assertEqual((res.status_code, data.get("code")), (409, "PLAN_CHANGED"),
                             (data.get("state"), data.get("preview")))
            self.assertNotIn("preview", data)
            self.assertEqual((await self.read(self.a), self.turns()), previous)
            self.assertEqual(self.sql("SELECT response_json FROM operations WHERE op_key='k'"), receipt)
            self.assertEqual(self.sql("SELECT status,response_json FROM operations WHERE op_key='next'"),
                             [("failed", None)])
        finally:
            self.sql(f"UPDATE order_lines SET {column}=? WHERE order_line_id=101", (original,))

    async def test_preview_reserved_changed(self):
        await self.check_preview_change("reserved_qty", "purchased_qty")

    async def test_preview_returnable_changed(self):
        await self.check_preview_change("returnable", 0)

    async def test_preview_status_changed(self):
        await self.check_preview_change("status", 0)

    async def test_old_failure_cannot_release_other_key(self):
        old, finish = await self.block(fail=True)
        self.now += timedelta(minutes=2)
        new, release = await self.block(key="new")
        try:
            finish.set()
            self.assertEqual((await old).status_code, 503)
            self.assertEqual(self.sql("SELECT op_key,status FROM operations ORDER BY op_key"),
                             [("k", "expired"), ("new", "processing")])
            self.assertEqual((await self.send(self.a, key="third")).json()["code"], "SESSION_BUSY")
        finally:
            release.set()
        self.assertEqual((await new).status_code, 200)
        self.assertEqual(len(self.turns()), 1)
