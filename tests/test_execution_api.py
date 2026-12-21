"""HTTP deadlines and revocation against file SQLite and actual worker threads."""
import asyncio
import threading
from unittest.mock import patch

import httpx

from return_agent.api import create_app
from return_agent.api_runtime import tool_call
from return_agent.llm import LLMError
from return_agent.session_store import SQLiteSessions
from tests.test_agent_loop import FakeClock
from tests.test_persistence import SessionFixture, TEXT


class ExecutionApiTests(SessionFixture):
    async def test_cancel_before_publication(self):
        entered, release = threading.Event(), threading.Event()
        original = SQLiteSessions._update_preview

        def pause(repo, *args):
            preview = original(repo, *args)
            entered.set()
            assert release.wait(10)
            return preview

        with patch.object(SQLiteSessions, "_update_preview", pause):
            task = asyncio.create_task(self.send(self.client()))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
            await asyncio.wait_for(self.pool.wait_idle(), 5)
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.sql("SELECT status,response_json FROM operations"), [("failed", None)])
        self.assertEqual(self.sql("SELECT count(*) FROM previews"), [(0,)])
        self.assertEqual(self.business(), self.before)

    def client(self, *, repo=None, observer=None, **config):
        from return_agent.execution import ExecutionConfig
        self.events = []
        self.queued = asyncio.Event()

        def record(event):
            self.events.append(event)
            if event["phase"] == "queued":
                self.queued.set()
            if observer:
                observer(event)

        self.timer = FakeClock()
        self.application = create_app(
            db_path=self.path, model=self.model, sessions=repo, clock=lambda: self.now,
            execution_config=ExecutionConfig(**config), execution_observer=record,
            monotonic=self.timer)
        self.pool = self.application.state.executor
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.application), base_url="http://local")
        self.addAsyncCleanup(client.aclose)
        self.addAsyncCleanup(self.pool.close)
        return client

    def gate(self):
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def pause():
            entered.set()
            assert release.wait(10)

        return entered, release, pause

    async def cancel_at(self, client, entered):
        task = asyncio.create_task(self.send(client))
        self.assertTrue(await asyncio.to_thread(entered.wait, 5))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_saturation_and_queue_timeout(self):
        client = self.client(max_workers=1, max_queue_size=1, queue_timeout_seconds=0.3)
        others = [await self.create(client) for _ in range(3)]
        previews = [(await self.send(client, sid=sid)).json()["preview"] for sid in others[:2]]
        entered, release, pause = self.gate()

        def chat(*args, **kwargs):
            pause()
            return {"text": "ok"}

        with patch.object(self.model, "chat", chat):
            first = asyncio.create_task(self.send(client))
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            queued = asyncio.create_task(self.send(client, sid=others[2]))
            await asyncio.wait_for(self.queued.wait(), 5)
            for sid in ["missing", others[0], self.sid]:
                res = await self.send(client, sid=sid)
                self.assertEqual((res.status_code, res.json()["code"], res.json()["retryable"]),
                                 (503, "AGENT_BUSY", True))
                self.assertTrue(res.json()["trace_id"])
            self.assertEqual((await client.get("/health")).status_code, 200)
            self.assertEqual((await self.read(client, others[2]))["version"], 0)
            for action, sid, p in zip(["confirm", "cancel"], others, previews):
                r = await client.post(f"/v1/sessions/{sid}/{action}", headers={"Idempotency-Key": action},
                                      json=dict(preview_id=p["preview_id"], expected_version=1))
                self.assertEqual(r.status_code, 200)
            res = await asyncio.wait_for(queued, 5)
            self.assertEqual((res.status_code, res.json()["code"]), (503, "QUEUE_TIMEOUT"))
            self.assertEqual(self.sql("SELECT * FROM operations WHERE session_id=?", (others[2],)), [])
            self.assertEqual(self.pool.snapshot()["queue_timeout_count"], 1)
            release.set()
            self.assertEqual((await first).status_code, 200)

    async def test_cancel_during_model_and_takeover(self):
        for fail in (False, True):
            self.sid = await self.create(self.a)
            client = self.client(max_workers=2)
            entered, release, pause = self.gate()
            cleaned = threading.Event()
            original = SQLiteSessions.fail

            def clean(repo, op):
                original(repo, op)
                cleaned.set()

            def slow(*args, **kwargs):
                pause()
                if fail:
                    raise RuntimeError("late")
                return tool_call("query_orders")

            with patch.object(SQLiteSessions, "fail", clean), patch.object(self.model, "chat", slow):
                await self.cancel_at(client, entered)
                self.assertTrue(await asyncio.to_thread(cleaned.wait, 5))
            self.assertEqual(self.pool.snapshot()["active_workers"], 1)
            new_entered, new_release, new_pause = self.gate()

            def winner(*args, **kwargs):
                new_pause()
                return {"text": "winner"}

            with patch.object(self.model, "chat", winner), patch("return_agent.store.list_order_lines") as query:
                new = asyncio.create_task(self.send(client))
                self.assertTrue(await asyncio.to_thread(new_entered.wait, 5))
                release.set()
                async with asyncio.timeout(5):
                    while self.pool.snapshot()["active_workers"] != 1:
                        await asyncio.sleep(0)
                self.assertEqual(self.sql("SELECT status FROM operations WHERE session_id=?", (self.sid,)),
                                 [("processing",)])
                query.assert_not_called()
                new_release.set()
                self.assertEqual((await new).json()["reply"], "winner")
            self.assertEqual(len(self.turns()), 1)
            self.assertEqual(self.pool.snapshot()["late_result_discarded_count"], 1)
            self.assertEqual(self.business(), self.before)

    async def test_cancel_around_registration(self):
        for method in ("acquire", "load_history"):
            self.sid = await self.create(self.a)
            client = self.client()
            entered, release, pause = self.gate()
            original = getattr(SQLiteSessions, method)

            def wait(repo, op):
                pause()
                return original(repo, op)

            with patch.object(SQLiteSessions, method, wait):
                await self.cancel_at(client, entered)
                release.set()
                await asyncio.wait_for(self.pool.wait_idle(), 5)
            self.assertEqual(self.model.calls, [])
            self.assertEqual(self.turns(), [])
            self.assertEqual(self.sql("SELECT status FROM operations WHERE status='processing'"), [])

    async def test_cancel_after_commit_preserves_receipt(self):
        client = self.client()
        entered, release, pause = self.gate()
        original = SQLiteSessions.commit

        def wait(*args, **kwargs):
            result = original(*args, **kwargs)
            pause()
            return result

        with patch.object(SQLiteSessions, "commit", wait):
            await self.cancel_at(client, entered)
            release.set()
            await asyncio.wait_for(self.pool.wait_idle(), 5)
        count = len(self.model.calls)
        self.assertEqual((await self.send(client)).json(),
                         self.sql_receipt())
        self.assertEqual(len(self.model.calls), count)
        self.assertEqual(len(self.turns()), 1)
        self.assertEqual(self.sql("SELECT count(*) FROM previews"), [(1,)])

    def sql_receipt(self):
        import json
        return json.loads(self.sql("SELECT response_json FROM operations WHERE session_id=?",
                                   (self.sid,))[0][0])

    async def test_server_timeout_before_worker_exits(self):
        client = self.client(max_workers=1, max_queue_size=0, total_timeout_seconds=0.5)
        entered, release, pause = self.gate()

        def slow(*args, **kwargs):
            pause()
            return {"text": "late"}

        with patch.object(self.model, "chat", slow):
            task = asyncio.create_task(self.send(client))
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            self.assertEqual((await asyncio.wait_for(task, 5)).status_code, 504)
            self.assertEqual((await self.send(client)).json()["code"], "AGENT_BUSY")
            self.assertEqual(self.pool.snapshot()["active_workers"], 1)
            release.set()
            await asyncio.wait_for(self.pool.wait_idle(), 5)
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.sql("SELECT status FROM operations"), [("failed",)])
        self.assertEqual(self.pool.snapshot()["late_result_discarded_count"], 1)
        self.assertEqual(self.business(), self.before)

    async def test_retry_and_stage_timing(self):
        client = self.client(total_timeout_seconds=10)
        seen = []

        def model(messages, tools, timeout):
            seen.append(timeout)
            self.timer.now += 2
            if len(seen) == 1:
                raise LLMError("retry")
            return {"text": "ok"}

        with patch.object(self.model, "chat", model):
            self.assertEqual((await self.send(client)).status_code, 200)
        self.assertEqual(seen, [10, 8])
        row = next(e for e in self.events if e["phase"] == "worker")
        self.assertEqual((row["model_duration_ms"], row["worker_execution_ms"]), (4000, 4000))
        self.assertNotIn(TEXT, str(self.events))

    async def test_late_model_and_tool(self):
        for stage in ("model", "tool"):
            client = self.client(total_timeout_seconds=10)
            calls = []

            def model(*args, **kwargs):
                calls.append(1)
                if stage == "model":
                    self.timer.now += 10
                    return {"text": "late"}
                return tool_call("query_orders")

            def query(*args):
                self.timer.now += 10
                return []

            with patch.object(self.model, "chat", model), patch("return_agent.store.list_order_lines", query):
                res = await self.send(client)
            self.assertEqual((res.status_code, res.json()["code"]), (504, "MODEL_TIMEOUT"))
            self.assertEqual(len(calls), 1)
            self.assertEqual(self.turns(), [])
            self.assertEqual(self.business(), self.before)

    async def test_lifespan_and_observer_failure(self):
        def broken(event):
            raise RuntimeError("private")

        for _ in range(2):
            client = self.client(observer=broken)
            async with self.application.router.lifespan_context(self.application):
                self.assertEqual((await self.send(client)).status_code, 200)
            self.assertEqual((await self.send(client)).status_code, 503)

    async def test_cancel_in_tool_stops_batch_and_closes_connections_on_owner(self):
        import sqlite3
        from return_agent import store
        client = self.client()
        opened, closed = {}, {}
        main_thread = threading.get_ident()
        connect = sqlite3.connect

        class Tracked(sqlite3.Connection):
            def close(self):
                super().close()
                closed[self] = threading.get_ident()

        def track(path):
            conn = connect(path, factory=Tracked)
            opened[conn] = threading.get_ident()
            return conn

        entered, release, pause = self.gate()
        calls = tool_call("query_orders")
        calls["tool_calls"].extend(tool_call("get_return_policy")["tool_calls"])

        def wait(*args):
            pause()
            return []

        with (patch.object(store.sqlite3, "connect", track),
              patch.object(self.model, "chat", return_value=calls) as chat,
              patch.object(store, "list_order_lines", wait),
              patch("return_agent.tools.get_return_policy") as policy):
            await self.cancel_at(client, entered)
            release.set()
            await asyncio.wait_for(self.pool.wait_idle(), 5)
            self.assertEqual(chat.call_count, 1)
            policy.assert_not_called()
        self.assertGreaterEqual(len(opened), 4)
        self.assertNotIn(main_thread, opened.values())
        self.assertEqual(opened, closed)
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.business(), self.before)

    async def test_deadline_during_write_rolls_back(self):
        client = self.client(total_timeout_seconds=10)
        original = SQLiteSessions._update_preview

        def slow(*args):
            result = original(*args)
            self.timer.now += 10
            return result

        with patch.object(SQLiteSessions, "_update_preview", slow):
            res = await self.send(client)
        self.assertEqual((res.status_code, res.json()["code"]), (504, "MODEL_TIMEOUT"))
        self.assertEqual(self.sql("SELECT status,response_json FROM operations"), [("failed", None)])
        self.assertEqual(self.sql("SELECT count(*) FROM previews"), [(0,)])
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.business(), self.before)

    async def test_memory_cancel_and_reuse(self):
        from return_agent.session_store import MemorySessions
        repo = MemorySessions()
        client = self.client(repo=repo)
        self.sid = await self.create(client)
        entered, release, pause = self.gate()

        def slow(*args, **kwargs):
            pause()
            return {"text": "late"}

        with patch.object(self.model, "chat", slow):
            await self.cancel_at(client, entered)
            release.set()
            await asyncio.wait_for(self.pool.wait_idle(), 5)
        self.assertFalse(repo.active)
        self.assertEqual((await self.read(client))["version"], 0)
        self.assertEqual((await self.send(client)).json()["version"], 1)

    async def test_parallel_sessions_and_same_session_exclusion(self):
        client = self.client(max_workers=3)
        other = await self.create(client)
        barrier = threading.Barrier(3, timeout=5)
        release = threading.Event()
        self.addCleanup(release.set)

        def chat(messages, tools, timeout):
            barrier.wait()
            assert release.wait(10)
            return {"text": messages[-1]["content"]}

        with patch.object(self.model, "chat", chat):
            first = asyncio.create_task(self.send(client, "A"))
            second = asyncio.create_task(self.send(client, "B", sid=other))
            await asyncio.to_thread(barrier.wait)
            self.assertEqual((await self.send(client, "C", "race")).json()["code"], "SESSION_BUSY")
            release.set()
            self.assertEqual([(await first).json()["reply"], (await second).json()["reply"]], ["A", "B"])

    async def test_capacity_experiment(self):
        from eval.execution_eval import evaluate
        report = await evaluate(workers=(2,), requests=5, queue=2)
        rows = {row["case"]: row for row in report["runs"]}
        self.assertEqual(rows["capacity"]["success"], 4)
        self.assertEqual(rows["capacity"]["rejected"], 1)
        self.assertEqual(rows["queue_timeout"]["queue_timeouts"], 2)
        self.assertEqual(rows["cancel"]["late_discarded"], 1)
        self.assertEqual(rows["execution_timeout"]["execution_timeouts"], 1)
        self.assertEqual(rows["execution_timeout"]["late_discarded"], 1)
        for case in ("execution_timeout", "cancel"):
            self.assertEqual(rows[case]["workers"][0]["outcome"], "discarded")
        self.assertEqual(rows["same_session"]["conflicts"], 1)
        self.assertTrue(all(r["consistent"] and not r["unexpected"] for r in rows.values()))

    async def test_http_queue_cancellation_removes_waiter_before_registration(self):
        client = self.client(max_workers=1, max_queue_size=1)
        other = await self.create(client)
        entered, release, pause = self.gate()

        def chat(messages, tools, timeout):
            if messages[-1]["content"] == "first":
                pause()
            return {"text": "done"}

        with patch.object(self.model, "chat", chat):
            first = asyncio.create_task(self.send(client, "first"))
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            waiting = asyncio.create_task(self.send(client, "second", sid=other))
            await asyncio.wait_for(self.queued.wait(), 5)
            waiting.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiting
            self.assertEqual(self.pool.snapshot()["queued_requests"], 0)
            self.assertEqual(self.sql("SELECT status FROM operations WHERE session_id=?", (other,)), [])
            self.queued.clear()
            retry = asyncio.create_task(self.send(client, "second", sid=other))
            await asyncio.wait_for(self.queued.wait(), 5)
            release.set()
            self.assertEqual([(await first).status_code, (await retry).status_code], [200, 200])

    async def test_shutdown_with_active_sqlite_attempt(self):
        client = self.client()
        entered, release, pause = self.gate()

        def chat(*args, **kwargs):
            pause()
            return {"text": "late"}

        with patch.object(self.model, "chat", chat):
            async with self.application.router.lifespan_context(self.application):
                task = asyncio.create_task(self.send(client))
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            self.assertEqual((await task).json()["code"], "AGENT_BUSY")
            release.set()
            await asyncio.wait_for(self.pool.wait_idle(), 5)
        self.assertEqual(self.sql("SELECT status FROM operations"), [("failed",)])
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.business(), self.before)

    async def test_worker_cancelled_error_is_failed_attempt(self):
        from pydantic import ValidationError
        original = (await self.send(self.a)).json()
        before = await self.read(self.a), self.turns(), self.business()
        for target in (self.model, "tool"):
            client = self.client(max_workers=1, max_queue_size=0)
            failure = asyncio.CancelledError("private")
            injection = (patch.object(self.model, "chat", side_effect=failure)
                         if target is self.model else
                         patch("return_agent.store.list_order_lines", side_effect=failure))
            with injection:
                try:
                    response = await self.send(client, TEXT, "next", 1)
                    result = (response.status_code, response.json()["code"])
                    self.assertNotIn("private", response.text)
                except ValidationError:
                    result = "ValidationError"
            await asyncio.wait_for(self.pool.wait_idle(), 5)
            row = self.sql("SELECT status,lease_until IS NULL,response_json IS NULL "
                           "FROM operations WHERE op_key='next'")
            outcomes = [(e["phase"], e["outcome"]) for e in self.events if e["outcome"]]
            self.assertEqual((result, row, outcomes),
                             ((503, "AGENT_UNAVAILABLE"), [("failed", 1, 1)],
                              [("worker", "AGENT_UNAVAILABLE"), ("request", "AGENT_UNAVAILABLE")]))
            self.assertEqual(self.pool.snapshot()["active_workers"], 0)
            self.assertEqual(self.pool.snapshot()["cancelled_count"], 0)
            self.assertEqual((await self.read(client), self.turns(), self.business()), before)
            self.assertEqual((await self.send(client)).json(), original)
        self.assertEqual((await self.send(client, TEXT, "next", 1)).json()["version"], 2)
        self.assertEqual(len(self.turns()), 2)

    async def test_driver_cancel_does_not_free_running_slot(self):
        loop = asyncio.get_running_loop()
        warnings = []
        self.addCleanup(loop.set_exception_handler, loop.get_exception_handler())
        loop.set_exception_handler(lambda loop, context: warnings.append(context["message"]))
        client = self.client(max_workers=1, max_queue_size=0)
        entered, release, pause = self.gate()

        def blocked(*args, **kwargs):
            pause()
            return {"text": "late"}

        with patch.object(self.model, "chat", blocked):
            request = asyncio.create_task(self.send(client))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                driver, = self.pool._background
                driver.cancel()
                await asyncio.gather(driver, return_exceptions=True)
                self.assertEqual(self.pool.snapshot()["active_workers"], 1)
                self.assertEqual((await asyncio.wait_for(request, 5)).status_code, 503)
                self.assertEqual((await self.send(client)).json()["code"], "AGENT_BUSY")
            finally:
                release.set()
                await asyncio.gather(request, return_exceptions=True)
                await asyncio.wait_for(self.pool.wait_idle(), 5)
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.sql("SELECT status FROM operations"), [("failed",)])
        self.assertEqual(self.pool.snapshot()["active_workers"], 0)
        self.assertEqual(warnings, [])
        self.assertEqual((await self.send(client)).status_code, 200)

    async def test_worker_cancel_after_registration(self):
        client = self.client()
        acquire = SQLiteSessions.acquire

        def interrupt(repo, op):
            acquire(repo, op)
            raise asyncio.CancelledError()

        with patch.object(SQLiteSessions, "acquire", interrupt):
            self.assertEqual((await self.send(client)).status_code, 503)
        self.assertEqual(self.sql("SELECT status,lease_until FROM operations"), [("failed", None)])
        self.assertEqual((await self.send(client)).status_code, 200)

    async def test_cancelled_observers_are_isolated(self):
        def cancelled(event):
            raise asyncio.CancelledError("observer")

        client = self.client(observer=cancelled)
        try:
            self.assertEqual((await self.send(client)).status_code, 200)
        finally:
            await asyncio.wait_for(self.pool.wait_idle(), 5)
        app = create_app(db_path=self.path, model=self.model, clock=lambda: self.now,
                         context_observer=cancelled)
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            self.assertEqual((await self.send(c, "next", "next", 1)).status_code, 200)

    async def test_commit_failure_after_publish(self):
        import sqlite3
        from return_agent import store
        original = sqlite3.connect
        failed = []

        class Connection(sqlite3.Connection):
            def commit(self):
                if self.execute("SELECT 1 FROM operations WHERE status='succeeded'").fetchone():
                    failed.append(True)
                    raise sqlite3.OperationalError("injected commit failure")
                return super().commit()

        with patch.object(store.sqlite3, "connect", lambda path: original(path, factory=Connection)):
            self.assertEqual((await self.send(self.a)).json()["code"], "STORE_UNAVAILABLE")
        self.assertEqual(failed, [True])
        self.assertEqual(self.sql("SELECT status,lease_until FROM operations"), [("failed", None)])
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.sql("SELECT count(*) FROM previews"), [(0,)])
        self.assertEqual(self.business(), self.before)
        self.assertEqual((await self.send(self.a)).status_code, 200)

    async def test_effective_agent_deadline(self):
        from return_agent.api_runtime import PreviewAgent

        for stage, total, local, duration, expected in (
                ("model", 10, 1, 2, 504), ("model", 10, 1, 1, 504),
                ("model", 1, 10, 2, 504), ("model", 10, 1, 0.5, 200),
                ("tool", 10, 1, 1, 504), ("error", 10, 1, 1, 504),
                ("retry", 10, 1, 0.5, 504), ("exception", 10, 1, 1, 504)):
            with self.subTest(stage=stage, total=total, duration=duration):
                self.sid = await self.create(self.a)
                prior = (await self.send(self.a)).json()
                before = await self.read(self.a), self.turns(), self.business()
                client = self.client(total_timeout_seconds=total)
                timeouts = []

                class Limited(PreviewAgent):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, **kwargs)
                        self.timeout_seconds = local

                def chat(messages, tools, timeout):
                    timeouts.append(timeout)
                    if stage == "tool":
                        batch = tool_call("query_orders")
                        batch["tool_calls"].extend(tool_call("get_return_policy")["tool_calls"])
                        return batch
                    self.timer.now += duration
                    if stage == "exception":
                        raise RuntimeError()
                    if stage == "error" or (stage == "retry" and len(timeouts) == 1):
                        raise LLMError("retry")
                    return {"text": "ok"}

                def query(*args):
                    self.timer.now += duration
                    return []

                with (patch("return_agent.service.PreviewAgent", Limited),
                      patch.object(self.model, "chat", chat),
                      patch("return_agent.store.list_order_lines", query),
                      patch("return_agent.tools.get_return_policy") as policy):
                    res = await self.send(client, TEXT, "deadline", 1)
                row = self.sql("SELECT status,response_json IS NULL FROM operations "
                               "WHERE session_id=? AND op_key='deadline'", (self.sid,))
                self.assertEqual(timeouts, [1, 0.5] if stage == "retry" else [1])
                self.assertEqual((res.status_code, row), (expected, [("failed", 1)] if expected == 504
                                                         else [("succeeded", 0)]))
                policy.assert_not_called()
                if expected == 504:
                    self.assertEqual(res.json()["code"], "MODEL_TIMEOUT")
                    self.assertEqual((await self.read(client), self.turns(), self.business()), before)
                    self.assertEqual((await self.send(client)).json(), prior)

    async def test_local_expiry_before_final_publish(self):
        from return_agent.api_runtime import PreviewAgent

        class Limited(PreviewAgent):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.timeout_seconds = 1

        client = self.client(total_timeout_seconds=10)
        original = SQLiteSessions._update_preview

        def delayed(*args):
            result = original(*args)
            self.timer.now += 1
            return result

        with (patch("return_agent.service.PreviewAgent", Limited),
              patch.object(SQLiteSessions, "_update_preview", delayed)):
            res = await self.send(client)
        self.assertEqual(res.status_code, 504)
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.sql("SELECT status,response_json FROM operations"), [("failed", None)])
        self.assertEqual(self.sql("SELECT count(*) FROM previews"), [(0,)])
