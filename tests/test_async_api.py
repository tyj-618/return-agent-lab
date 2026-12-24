import asyncio
import sqlite3
import threading
from unittest.mock import AsyncMock, patch

import httpx

from return_agent.api import create_app
from return_agent.api_runtime import DemoModel, tool_call
from return_agent.execution import ExecutionConfig
from return_agent.session_store import MemorySessions, SQLiteSessions
from tests import test_execution_api as sync
from tests.test_agent_loop import FakeClock
from tests.test_persistence import SessionFixture, TEXT


class NativeTests(SessionFixture):
    # Run the existing transaction barriers unchanged against the second driver.
    gate = sync.ExecutionApiTests.gate
    cancel_at = sync.ExecutionApiTests.cancel_at
    sql_receipt = sync.ExecutionApiTests.sql_receipt
    test_cancel_before_publication = sync.ExecutionApiTests.test_cancel_before_publication
    test_cancel_around_registration = sync.ExecutionApiTests.test_cancel_around_registration
    test_cancel_after_commit_preserves_receipt = sync.ExecutionApiTests.test_cancel_after_commit_preserves_receipt
    test_deadline_during_write_rolls_back = sync.ExecutionApiTests.test_deadline_during_write_rolls_back
    test_cancel_tool = sync.ExecutionApiTests.test_cancel_in_tool_stops_batch_and_closes_connections_on_owner
    test_retry_and_stage_timing = sync.ExecutionApiTests.test_retry_and_stage_timing
    test_late_model_and_tool = sync.ExecutionApiTests.test_late_model_and_tool

    def client(self, *, chat=None, repo=None, **config):
        self.timer = FakeClock()
        self.queued = asyncio.Event()
        self.events = []

        def observe(event):
            self.events.append(event)
            if event["phase"] == "queued":
                self.queued.set()

        async def script(*args, **kwargs):
            return self.model.chat(*args, **kwargs)

        self.mock = AsyncMock()
        self.mock.chat = chat or AsyncMock(side_effect=script)
        self.application = create_app(
            db_path=self.path, sessions=repo, clock=lambda: self.now, monotonic=self.timer,
            execution_mode="native_async", async_model=self.mock, blocking_workers=1,
            execution_config=ExecutionConfig(**config), execution_observer=observe)
        self.pool = self.application.state.executor
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.application), base_url="http://local")
        self.addAsyncCleanup(client.aclose)
        self.addAsyncCleanup(self.pool.close)
        return client

    async def test_mode(self):
        for kwargs in [dict(async_model=AsyncMock()), dict(execution_mode="other"),
                       dict(execution_mode="native_async", model=self.model), dict(model=AsyncMock()),
                       dict(execution_mode="native_async", async_model=self.model)]:
            with self.assertRaises(ValueError):
                create_app(sessions=MemorySessions(), **kwargs)

    async def test_preview_restart_and_replay(self):
        first = self.client()
        body = (await self.send(first)).json()
        self.assertEqual(self.mock.chat.await_count, 3)
        other = self.client()
        self.assertEqual((await self.read(other))["preview"], body["preview"])
        self.assertEqual((await self.send(other)).json(), body)
        self.mock.chat.assert_not_awaited()
        self.assertEqual(len(self.turns()), 1)
        self.assertEqual(self.business(), self.before)

    async def test_original_snapshot(self):
        for change in ("product_name='red'", "reserved_qty=purchased_qty"):
            self.sid = await self.create(self.a)
            preview = tool_call("preview_return_request", order_line_id=101, quantity=1)
            steps = iter([preview] * (2 if change.startswith("product") else 1) + [{"text": "late"}])

            async def chat(*args, **kwargs):
                if self.mock.chat.await_count == 2:
                    await asyncio.to_thread(self.sql, "UPDATE order_lines SET "+change+" WHERE order_line_id=101")
                return next(steps)

            client = self.client(chat=AsyncMock(side_effect=chat))
            r = await self.send(client, "订单行101退1件")
            self.assertEqual(r.json()["code"], "PLAN_CHANGED")
            self.assertEqual(self.turns(), [])
            self.assertEqual(self.sql("SELECT * FROM previews"), [])

    async def test_memory_and_fake_preview(self):
        client = self.client(repo=MemorySessions())
        self.sid = await self.create(client)
        self.assertEqual((await self.send(client)).json()["preview"]["order_line_id"], 101)

        async def mutate(messages, tools, timeout):
            messages.clear()
            tools.clear()
            return {"text": "fake", "preview": {"order_line_id": 101}}

        self.sid = await self.create(self.a)
        self.assertIsNone((await self.send(self.client(chat=mutate))).json()["preview"])
        self.assertEqual(self.turns()[0][0]["content"], TEXT)

    async def test_self_cancel(self):
        client = self.client()
        self.mock.chat.side_effect = [asyncio.CancelledError(), {"text": "ok"}]
        self.assertEqual((await self.send(client)).json()["code"], "AGENT_UNAVAILABLE")
        self.assertEqual(self.sql("SELECT status FROM operations"), [("failed",)])
        self.assertEqual(self.turns(), [])
        self.assertEqual((await self.send(client)).status_code, 200)

    async def test_parallel_wait_frees_database_thread(self):
        entered, release = asyncio.Event(), asyncio.Event()
        seen = []

        async def chat(messages, tools, timeout):
            seen.append(threading.get_ident())
            if len(seen) == 2:
                entered.set()
            await release.wait()
            return {"text": "ok"}

        client = self.client(chat=chat, max_workers=3)
        other = await self.create(client)
        tasks = [asyncio.create_task(self.send(client, sid=s)) for s in (self.sid, other)]
        try:
            async with asyncio.timeout(5):
                await entered.wait()
                self.assertEqual(seen, [threading.get_ident()]*2)
                self.assertNotEqual(await self.pool.blocking(threading.get_ident), seen[0])
                self.assertEqual((await self.send(client, key="race")).json()["code"], "SESSION_BUSY")
                self.assertEqual((await client.get("/health")).status_code, 200)
                self.assertEqual((await self.read(client))["version"], 0)
                await asyncio.to_thread(self.sql, "BEGIN IMMEDIATE")
        finally:
            release.set()
            replies = await asyncio.gather(*tasks)
        self.assertEqual([r.status_code for r in replies], [200, 200])

    async def test_fifo_and_queue_cancel(self):
        entered, release = asyncio.Event(), asyncio.Event()
        order = []

        async def chat(messages, tools, timeout):
            order.append(messages[-1]["content"])
            entered.set()
            await release.wait()
            return {"text": "ok"}

        client = self.client(chat=chat, max_workers=1, max_queue_size=2)
        ids = [await self.create(client) for _ in range(4)]
        tasks = [asyncio.create_task(self.send(client, "0", sid=ids[0]))]
        try:
            await asyncio.wait_for(entered.wait(), 5)
            for i in range(1, 4):
                self.queued.clear()
                tasks.append(asyncio.create_task(self.send(client, str(i), sid=ids[i])))
                await asyncio.wait_for(self.queued.wait(), 5)
                if i == 1:
                    tasks.pop().cancel()
                    async with asyncio.timeout(5):
                        while self.pool.snapshot()["queued_requests"]:
                            await asyncio.sleep(0)
            self.assertEqual((await self.send(client)).json()["code"], "AGENT_BUSY")
        finally:
            release.set()
            await asyncio.gather(*tasks)
        self.assertEqual(order, ["0", "2", "3"])

    async def test_queue_timeout_and_shutdown(self):
        entered = asyncio.Event()

        async def chat(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        client = self.client(chat=chat, max_workers=1, max_queue_size=1, queue_timeout_seconds=.1)
        running = asyncio.create_task(self.send(client))
        await asyncio.wait_for(entered.wait(), 5)
        self.assertEqual((await self.send(client)).json()["code"], "QUEUE_TIMEOUT")
        self.queued.clear()
        queued = asyncio.create_task(self.send(client))
        await asyncio.wait_for(self.queued.wait(), 5)
        await asyncio.wait_for(self.pool.close(), 5)
        for response in (await running, await queued, await self.send(client)):
            self.assertEqual(response.json()["code"], "AGENT_BUSY")
        self.assertFalse(self.pool._background)
        self.assertEqual(self.sql("SELECT status FROM operations"), [("failed",)])

    async def test_ignores_call_or_total_deadline(self):
        for limit in ("total_timeout_seconds", "llm_call_timeout_seconds"):
            cancelled, release = asyncio.Event(), asyncio.Event()

            async def chat(*args, **kwargs):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    await release.wait()
                    return {"text": "late"}

            client = self.client(chat=chat, max_workers=1, max_queue_size=0, **{limit: .25})
            try:
                r = await asyncio.wait_for(self.send(client), 5)
                self.assertEqual((r.status_code, r.json()["code"]), (504, "MODEL_TIMEOUT"))
                await asyncio.wait_for(cancelled.wait(), 5)
                self.assertEqual((await self.send(client)).json()["code"], "AGENT_BUSY")
                self.assertEqual(self.pool.snapshot()["active_workers"], 1)
            finally:
                release.set()
                await asyncio.wait_for(self.pool.wait_idle(), 5)
            self.assertEqual(self.turns(), [])
            self.assertEqual(self.sql("SELECT status,response_json FROM operations"), [("failed", None)])
            self.assertEqual(self.pool.snapshot()["late_result_discarded_count"], 1)

    async def test_cancel_then_same_key_takeover(self):
        entered, release = asyncio.Event(), asyncio.Event()
        cleaned = threading.Event()
        original = SQLiteSessions.fail

        def clean(repo, op):
            original(repo, op)
            cleaned.set()

        async def chat(*args, **kwargs):
            if entered.is_set():
                return {"text": "winner"}
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
                raise ValueError("late")

        client = self.client(chat=chat, max_workers=2)
        with patch.object(SQLiteSessions, "fail", clean):
            task = asyncio.create_task(self.send(client))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertTrue(await asyncio.to_thread(cleaned.wait, 5))
                self.assertEqual((await self.send(client)).json()["reply"], "winner")
            finally:
                release.set()
                await asyncio.wait_for(self.pool.wait_idle(), 5)
        self.assertEqual(self.sql_receipt()["reply"], "winner")
        self.assertEqual(len(self.turns()), 1)

    async def test_cancel_driver(self):
        entered = asyncio.Event()

        async def chat(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()

        client = self.client(chat=chat)
        task = asyncio.create_task(self.send(client))
        await asyncio.wait_for(entered.wait(), 5)
        driver, = self.pool._background
        driver.cancel()
        self.assertEqual((await asyncio.wait_for(task, 5)).json()["code"], "AGENT_UNAVAILABLE")
        await asyncio.wait_for(self.pool.wait_idle(), 5)
        self.assertEqual(self.pool.snapshot()["active_workers"], 0)
        self.assertEqual(self.sql("SELECT status FROM operations"), [("failed",)])

    async def test_publish_then_cancel(self):
        connect = sqlite3.connect
        for broken in (False, True):
            self.sid = await self.create(self.a)
            client = self.client()
            entered, release, pause = self.gate()

            class Gate(sqlite3.Connection):
                def commit(self):
                    if self.execute("SELECT 1 FROM chat_turns WHERE session_id=?", (sid,)).fetchone():
                        pause()
                        if broken:
                            raise sqlite3.OperationalError("commit")
                    super().commit()

            sid = self.sid
            with patch.object(sqlite3, "connect", lambda path: connect(path, factory=Gate)):
                try:
                    await self.cancel_at(client, entered)
                finally:
                    release.set()
                await asyncio.wait_for(self.pool.wait_idle(), 5)
            self.assertEqual(len(self.turns()), int(not broken))
            self.assertEqual(self.sql("SELECT count(*) FROM previews WHERE session_id=?", (sid,)),
                             [(int(not broken),)])
            self.assertEqual(self.sql("SELECT status FROM operations WHERE session_id=?", (sid,)),
                             [("failed" if broken else "succeeded",)])
            self.assertEqual(self.business(), self.before)

    async def test_client_ownership(self):
        client = self.client()
        async with self.application.router.lifespan_context(self.application):
            self.assertEqual((await self.send(client)).status_code, 200)
        self.mock.close.assert_not_awaited()
        for _ in range(2):
            model = AsyncMock()
            model.chat.return_value = {"text": "offline"}
            app = create_app(execution_mode="native_async", sessions=MemorySessions(),
                             async_model_factory=lambda: model)
            async with (app.router.lifespan_context(app),
                        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c):
                sid = await self.create(c)
                self.assertEqual((await self.send(c, sid=sid)).json()["reply"], "offline")
                model.close.assert_not_awaited()
            model.close.assert_awaited_once()

    async def test_local_and_single_limit(self):
        from return_agent.api_runtime import PreviewAgent

        class Short(PreviewAgent):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.timeout_seconds = 1

        async def chat(messages, tools, timeout):
            self.timer.now += timeout
            return {"text": "late"}

        with patch("return_agent.service.PreviewAgent", Short):
            for cap in (5, .5):
                client = self.client(chat=chat, total_timeout_seconds=10, llm_call_timeout_seconds=cap)
                self.assertEqual((await self.send(client)).status_code, 504)
                self.assertEqual(self.timer.now, min(cap, 1))
                self.assertEqual(self.turns(), [])

    async def test_demo_differential_history(self):
        from return_agent.api_runtime import AsyncDemoModel
        other = await self.create(self.a)
        client = self.client(chat=AsyncDemoModel().chat)
        for i, text in enumerate((TEXT, "确认提交", "后续")):
            pair = []
            for c, sid in [(self.a, other), (client, self.sid)]:
                body = (await self.send(c, text, str(i), i, sid)).json()
                self.assertEqual(body["version"], i+1)
                del body["session_id"], body["trace_id"]
                if body["preview"]:
                    del body["preview"]["preview_id"]
                pair.append(body)
            self.assertEqual(*pair)
        left = self.turns()
        self.sid = other
        right = self.turns()
        for turns in (left, right):
            for turn in turns:
                for message in turn:
                    message.pop("tool_call_id", None)
                    for call in message.get("tool_calls", []):
                        del call["id"]
        self.assertEqual(left, right)
        self.assertEqual(self.business(), self.before)

    async def test_large_tool_overflow_and_broken_protocol(self):
        client = self.client()
        self.sql("UPDATE order_lines SET product_name=? WHERE order_line_id=101", ("过长"*5000,))
        before = self.business()
        r = await self.send(client)
        self.assertEqual((r.status_code, r.json()["code"]), (422, "CONTEXT_BUDGET_EXCEEDED"))
        self.assertEqual(self.mock.chat.await_count, 1)
        calls = tool_call("get_return_policy")
        calls["tool_calls"] *= 2
        self.mock.chat.side_effect = [calls]
        r = await self.send(client, key="broken")
        self.assertEqual((r.status_code, r.json()["code"]), (500, "CONTEXT_PROTOCOL_ERROR"))
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.business(), before)

    async def test_expired_attempt_cannot_overwrite_new_owner(self):
        from return_agent.session_store import LEASE
        entered, release = asyncio.Event(), asyncio.Event()

        async def chat(*args, **kwargs):
            entered.set()
            await release.wait()
            return {"text": "stale"}

        old = self.client(chat=chat)
        new = self.client()
        task = asyncio.create_task(self.send(old))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            self.now += LEASE
            winner = (await self.send(new)).json()
            self.assertEqual(winner["version"], 1)
        finally:
            release.set()
        self.assertEqual((await task).json()["code"], "LEASE_LOST")
        self.assertEqual(self.sql_receipt(), winner)
        self.assertEqual(len(self.turns()), 1)
        self.assertEqual(self.sql("SELECT count(*) FROM previews"), [(1,)])

    async def test_concurrent_read_only_tools(self):
        from return_agent import tools
        query = tools.query_orders
        barrier = threading.Barrier(2, timeout=5)
        threads = set()

        def check(conn, owner):
            if not conn.execute("PRAGMA query_only").fetchone()[0]:
                raise AssertionError("write enabled")
            threads.add(threading.get_ident())
            barrier.wait()
            return query(conn, owner)

        app = create_app(db_path=self.path, execution_mode="native_async", blocking_workers=2)
        async with (app.router.lifespan_context(app),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c):
            other = await self.create(c)
            with patch.object(tools, "query_orders", check):
                responses = await asyncio.gather(self.send(c), self.send(c, sid=other))
        self.assertEqual([r.status_code for r in responses], [200, 200])
        self.assertEqual(len(threads), 2)
        self.assertNotIn(threading.get_ident(), threads)
        self.assertEqual(self.business(), self.before)

    async def test_cleanup_during_saturated_pool(self):
        entered, release, pause = self.gate()
        cleaned = threading.Event()
        original = SQLiteSessions.fail

        def clean(repo, op):
            original(repo, op)
            cleaned.set()

        def query(*args):
            pause()
            return []

        client = self.client(max_workers=1)
        with patch.object(SQLiteSessions, "fail", clean), patch("return_agent.store.list_order_lines", query):
            try:
                await self.cancel_at(client, entered)
                self.assertTrue(await asyncio.to_thread(cleaned.wait, 5))
                self.assertEqual(self.pool.snapshot()["active_workers"], 1)
                self.assertEqual(self.sql("SELECT status FROM operations"), [("failed",)])
            finally:
                release.set()
                await asyncio.wait_for(self.pool.wait_idle(), 5)
        self.assertEqual(self.turns(), [])
