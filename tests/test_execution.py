import asyncio
import threading
import unittest

from return_agent.execution import BoundedAgentExecutor, ExecutionConfig
from return_agent.session_store import ServiceError
from tests.test_agent_loop import FakeClock


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    def test_config(self):
        config = ExecutionConfig()
        self.assertEqual((config.max_workers, config.max_queue_size, config.queue_timeout_seconds,
                          config.total_timeout_seconds, config.llm_call_timeout_seconds), (8, 16, 2, 60, 30))
        for key in vars(config):
            values = [True, False, "1", None, -1, float("inf"), float("nan")]
            if key != "max_queue_size":
                values.append(0)
            if key.startswith("max_"):
                values.append(1.5)
            for bad in values:
                with self.subTest(key=key, value=bad), self.assertRaises(ValueError):
                    ExecutionConfig(**{key: bad})

    def pool(self, workers=1, queue=2, **options):
        self.clock = FakeClock()
        self.events = []
        self.enqueued = asyncio.Event()

        def observe(event):
            self.events.append(event)
            if event["phase"] == "queued":
                self.enqueued.set()

        pool = BoundedAgentExecutor(ExecutionConfig(workers, queue, **options),
                                    clock=self.clock, observer=observe)
        self.addAsyncCleanup(pool.close)
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        return pool

    async def block(self, pool):
        entered = threading.Event()

        def wait(control):
            entered.set()
            assert self.release.wait(10)

        task = asyncio.create_task(pool.run(wait, "block"))
        self.assertTrue(await asyncio.to_thread(entered.wait, 5))
        return task

    async def queue(self, pool, work, name):
        self.enqueued.clear()
        task = asyncio.create_task(pool.run(work, name))
        await asyncio.wait_for(self.enqueued.wait(), 5)
        return task

    async def error(self, coro, code):
        with self.assertRaises(ServiceError) as caught:
            await coro
        self.assertEqual(caught.exception.code, code)

    async def test_capacity_fifo_and_reuse(self):
        pool = self.pool(2)
        first, second = await self.block(pool), await self.block(pool)
        order = []
        a = await self.queue(pool, lambda _: order.append(1), "a")
        b = await self.queue(pool, lambda _: order.append(2), "b")
        await self.error(pool.run(lambda _: self.fail(), "busy"), "AGENT_BUSY")
        self.assertEqual(pool.snapshot()["active_workers"], 2)
        self.assertEqual(pool.snapshot()["queued_requests"], 2)
        a.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await a
        c = await self.queue(pool, lambda _: order.append(3), "c")
        self.release.set()
        await asyncio.gather(first, second, b, c)
        self.assertCountEqual(order, [2, 3])
        self.assertEqual([e["trace_id"] for e in self.events if e["phase"] == "started"],
                         ["block", "block", "b", "c"])
        with self.assertRaises(ZeroDivisionError):
            await pool.run(lambda _: 1/0, "error")
        for n in range(20):
            self.assertEqual(await pool.run(lambda _: n, str(n)), n)
        counts = pool.snapshot()
        self.assertEqual((counts["active_workers"], counts["queued_requests"],
                          counts["peak_active_workers"], counts["peak_queued_requests"],
                          counts["rejected_requests"], counts["cancelled_count"]), (0, 0, 2, 2, 1, 1))

    async def test_no_queue_and_independent_pool(self):
        pool = self.pool(queue=0)
        first = await self.block(pool)
        await self.error(pool.run(lambda _: None, "busy"), "AGENT_BUSY")
        other = BoundedAgentExecutor(ExecutionConfig(1, 0))
        self.addAsyncCleanup(other.close)
        self.assertEqual(await other.run(lambda _: 42, "other"), 42)
        self.release.set()
        await first

    async def test_wait_counts_toward_total(self):
        pool = self.pool(total_timeout_seconds=10, queue_timeout_seconds=15)
        first = await self.block(pool)
        queued = await self.queue(pool, lambda control: control.remaining(), "queued")
        self.clock.now += 3
        self.release.set()
        await first
        self.assertEqual(await queued, 7)
        row = next(e for e in self.events if e["phase"] == "request" and e["trace_id"] == "queued")
        self.assertEqual((row["queue_wait_ms"], row["total_duration_ms"]), (3000, 3000))

    async def test_total_deadline_before_queue_limit(self):
        pool = self.pool(total_timeout_seconds=1)
        first = await self.block(pool)
        queued = await self.queue(pool, lambda _: self.fail(), "expired")
        self.clock.now = 1
        self.release.set()
        await self.error(first, "MODEL_TIMEOUT")
        await self.error(queued, "MODEL_TIMEOUT")
        self.assertEqual(pool.snapshot()["execution_timeout_count"], 2)

    async def test_close_running_and_queued(self):
        pool = self.pool()
        first = await self.block(pool)
        queued = await self.queue(pool, lambda _: self.fail(), "q")
        await pool.close()
        for task in (first, queued, pool.run(lambda _: self.fail(), "after")):
            await self.error(task, "AGENT_BUSY")
        self.assertEqual(pool.snapshot()["active_workers"], 1)
        self.release.set()
        await asyncio.wait_for(pool.wait_idle(), 5)
        self.assertEqual(pool.snapshot()["active_workers"], 0)
        self.assertEqual(pool.snapshot()["late_result_discarded_count"], 1)

    async def test_driver_cancel_before_first_step(self):
        pool = self.pool()
        def cancel(event):
            if event["phase"] == "started":
                driver, = pool._background
                driver.cancel()

        pool.observer = cancel
        await self.error(asyncio.wait_for(pool.run(lambda _: self.fail(), "pre"), 2), "AGENT_UNAVAILABLE")
        await pool.wait_idle()
        self.assertEqual(pool.snapshot()["active_workers"], 0)

    async def test_close_with_completion_ready(self):
        pool = self.pool()
        first = await self.block(pool)
        queued = await self.queue(pool, lambda _: self.fail(), "wait")
        self.release.set()
        await pool.close()
        await self.error(first, "AGENT_BUSY")
        await self.error(queued, "AGENT_BUSY")
        await asyncio.wait_for(pool.wait_idle(), 5)
        self.assertEqual((pool.snapshot()["active_workers"], pool.snapshot()["queued_requests"]), (0, 0))
