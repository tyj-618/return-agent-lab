"""Per-application FIFO admission. Only the ASGI loop manages slots and waiters."""
import asyncio
import logging
import math
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context, copy_context
from dataclasses import dataclass
from threading import Lock
from typing import Callable

from .agent import LLM_CALL_TIMEOUT_SECONDS, TIMEOUT_SECONDS
from .session_store import ServiceError


@dataclass(frozen=True)
class ExecutionConfig:
    max_workers: int = 8
    max_queue_size: int = 16
    queue_timeout_seconds: float = 2.0
    total_timeout_seconds: float = TIMEOUT_SECONDS
    llm_call_timeout_seconds: float = LLM_CALL_TIMEOUT_SECONDS

    def __post_init__(self):
        for n, minimum in ((self.max_workers, 1), (self.max_queue_size, 0)):
            if type(n) is not int or n < minimum:
                raise ValueError("Invalid executor capacity")
        for t in (self.queue_timeout_seconds, self.total_timeout_seconds, self.llm_call_timeout_seconds):
            if type(t) not in (int, float) or t <= 0 or not math.isfinite(t):
                raise ValueError("Invalid executor timeout")


def _timeout():
    return ServiceError(504, "MODEL_TIMEOUT", "模型响应超时")


def _busy():
    return ServiceError(503, "AGENT_BUSY", "服务繁忙，请稍后重试")


def _unavailable():
    return ServiceError(503, "AGENT_UNAVAILABLE", "对话暂不可用")


class ExecutionControl:
    """One attempt. Revocation and final publication compete for a one-shot latch."""
    def __init__(self, config, clock):
        self.clock = clock
        self.start = clock()
        self.total_seconds = config.total_timeout_seconds
        self.deadline = self.start + self.total_seconds
        self.call_limit = config.llm_call_timeout_seconds
        self.model_seconds = 0.0
        self.cleanup = None
        self.cleanup_future = None
        self.model_task = None
        self.expire = None
        self.agent_timer = None
        self._decision = Lock()
        self.revoked = False

    def remaining(self):
        return 0 if self.revoked else self.deadline - self.clock()

    def limit_agent(self, seconds):
        # Keep the earlier cutoff through snapshot validation and publication.
        self.deadline = min(self.deadline, self.clock() + seconds)

        if self.expire:
            self.agent_timer = asyncio.get_running_loop().call_later(max(0, self.remaining()), self.expire)

    async def await_model(self, model, request):
        # Only this child is interruptible. Never detach a model that catches cancellation.
        async def invoke():
            self.check()
            timeout = min(self.remaining(), request.timeout - (self.clock() - start))
            if timeout <= 0:
                raise _timeout()
            return await model.chat(request.messages, request.tools, timeout=timeout)

        self.check()
        start = self.clock()
        self.model_task = asyncio.create_task(invoke())
        timer = asyncio.get_running_loop().call_later(request.timeout, self.expire)
        try:
            try:
                result = await self.model_task
            except (Exception, asyncio.CancelledError):
                if self.clock() - start >= request.timeout:
                    raise _timeout() from None
                raise
            if self.clock() - start >= request.timeout:
                raise _timeout()
            return result
        finally:
            timer.cancel()
            self.model_task = None

    def check(self):
        if self.remaining() <= 0:
            raise _timeout()

    def revoke(self):
        # Never wait for a database transaction on the event loop.
        if not self._decision.acquire(blocking=False):
            return False
        self.revoked = True
        return True

    def publish(self):
        # Called inside the write transaction, after the conditional receipt update.
        # Neither contender releases the latch. A failed COMMIT still rolls back.
        if not self._decision.acquire(blocking=False):
            raise _timeout()
        self.check()


@dataclass(eq=False)
class _Job:
    trace_id: str
    work: Callable[[ExecutionControl], object]
    control: ExecutionControl
    reply: asyncio.Future
    context: Context
    timer: asyncio.TimerHandle | None = None
    admitted: float | None = None
    started: float | None = None
    finished: float | None = None
    worker: asyncio.Future | None = None


class BoundedAgentExecutor:
    def __init__(self, config, *, clock=time.monotonic, observer=None,
                 native=False, blocking_workers=None):
        self.config = config
        self.clock = clock
        self.observer = observer
        self.native = native
        self._loop = None
        workers = config.max_workers if blocking_workers is None else blocking_workers
        if type(workers) is not int or workers < 1:
            raise ValueError("Invalid blocking worker capacity")
        self._pool = ThreadPoolExecutor(workers, thread_name_prefix="return-db" if native else "return-agent")
        self._cleanup = ThreadPoolExecutor(1, thread_name_prefix="return-cleanup") if native else None
        self._running = set()
        self._waiting = deque()
        self._background = set()
        self._closed = False
        self._idle = asyncio.Event()
        self._idle.set()
        self._counts = dict(rejected_requests=0, queue_timeout_count=0, execution_timeout_count=0,
                            cancelled_count=0, late_result_discarded_count=0,
                            peak_active_workers=0, peak_queued_requests=0)

    def snapshot(self):
        return dict(self._counts, active_workers=len(self._running), queued_requests=len(self._waiting))

    def _emit(self, job, phase, outcome=None):
        if self.observer is None:
            return
        c = job.control
        now = self.clock()
        queued_until = now if job.admitted is None else job.admitted
        end = now if job.finished is None else job.finished
        event = dict(self.snapshot(), phase=phase, trace_id=job.trace_id, outcome=outcome,
                     queue_wait_ms=(queued_until-c.start)*1000, total_duration_ms=(now-c.start)*1000,
                     model_duration_ms=c.model_seconds*1000,
                     worker_execution_ms=0 if job.started is None else (end-job.started)*1000)
        try:
            self.observer(event)
        except (Exception, asyncio.CancelledError):
            logging.getLogger(__name__).warning("Execution observer failed trace=%s", job.trace_id)

    def _track(self, future):
        self._background.add(future)
        self._idle.clear()
        future.add_done_callback(self._finished)

    def _finished(self, future):
        self._background.discard(future)
        if not future.cancelled() and future.exception() is not None:
            logging.getLogger(__name__).warning("Execution background task failed")
        if not self._background:
            self._idle.set()

    async def wait_idle(self):
        await self._idle.wait()

    async def blocking(self, func, *args):
        # At most one outstanding unit per admitted native Agent.
        return await asyncio.get_running_loop().run_in_executor(self._pool, copy_context().run, func, *args)

    async def release(self, func, op):
        return await asyncio.get_running_loop().run_in_executor(self._cleanup, func, op)

    async def run(self, work, trace_id):
        loop = asyncio.get_running_loop()
        if self.native:
            if self._loop is not None and self._loop is not loop:
                raise RuntimeError("Executor belongs to another event loop")
            self._loop = loop
        c = ExecutionControl(self.config, self.clock)
        job = _Job(trace_id, work, c, loop.create_future(), copy_context())
        outcome = "cancelled"
        try:
            if not self._closed and len(self._running) < self.config.max_workers:
                self._start(job)
            elif not self._closed and len(self._waiting) < self.config.max_queue_size:
                self._waiting.append(job)
                self._counts["peak_queued_requests"] = max(self._counts["peak_queued_requests"],
                                                          len(self._waiting))
                limit = min(self.config.queue_timeout_seconds, self.config.total_timeout_seconds)
                job.timer = loop.call_later(limit, self._expire, job)
                self._emit(job, "queued")
            else:
                self._counts["rejected_requests"] += 1
                outcome = "AGENT_BUSY"
                raise _busy()
            value, error = await job.reply
            if error is not None:
                outcome = getattr(error, "code", "error")
                raise error
            outcome = "success"
            return value
        except asyncio.CancelledError:
            self._counts["cancelled_count"] += 1
            self._abort(job)
            raise
        finally:
            if job.timer:
                job.timer.cancel()
            self._emit(job, "request", outcome)

    def _abort(self, job):
        if job in self._waiting:
            self._waiting.remove(job)
        control = job.control
        if not control.revoke():
            return
        if control.model_task is not None:
            control.model_task.cancel()
        if control.cleanup is not None:
            # Independent of occupied model and database slots. Guarded by attempt_id.
            control.cleanup_future = asyncio.get_running_loop().run_in_executor(self._cleanup, control.cleanup)
            self._track(control.cleanup_future)

    def _expire(self, job):
        if job.reply.done():
            return
        if (job.admitted is None and self.config.queue_timeout_seconds < self.config.total_timeout_seconds
                and job.control.remaining() > 0):
            self._counts["queue_timeout_count"] += 1
            error = ServiceError(503, "QUEUE_TIMEOUT", "排队超时，请稍后重试")
        else:
            self._counts["execution_timeout_count"] += 1
            error = _timeout()
        self._abort(job)
        job.reply.set_result((None, error))

    def _start(self, job):
        if job.timer:
            job.timer.cancel()
        job.admitted = self.clock()
        self._running.add(job)
        self._counts["peak_active_workers"] = max(self._counts["peak_active_workers"], len(self._running))
        loop = asyncio.get_running_loop()
        job.timer = loop.call_later(max(0, job.control.remaining()), self._expire, job)
        driver = loop.create_task(self._drive(job))
        # A task cancelled before its first step never enters a try/finally.
        driver.add_done_callback(lambda task: self._driver_done(job, task))
        self._track(driver)
        self._emit(job, "started")

    def _pump(self):
        while self._waiting and not self._closed and len(self._running) < self.config.max_workers:
            job = self._waiting.popleft()
            if job.reply.done():
                continue
            if (job.control.remaining() <= 0 or
                    self.clock() - job.control.start >= self.config.queue_timeout_seconds):
                self._expire(job)
            else:
                self._start(job)

    def _invoke(self, job):
        job.started = self.clock()
        try:
            job.control.check()
            value = job.work(job.control)
            job.control.check()
            return value
        except asyncio.CancelledError as exc:
            # A synchronous client raising CancelledError did not cancel the ASGI task.
            raise _unavailable() from exc
        finally:
            job.finished = self.clock()

    async def _invoke_native(self, job):
        job.started = self.clock()
        control = job.control
        control.expire = lambda: self._expire(job)
        try:
            control.check()
            value = await job.work(control)
            control.check()
            return value
        except asyncio.CancelledError as exc:
            raise _unavailable() from exc
        finally:
            if control.agent_timer:
                control.agent_timer.cancel()
            control.expire = None
            if control.cleanup_future:
                await asyncio.wait({control.cleanup_future})
            job.finished = self.clock()

    async def _drive(self, job):
        value = error = None
        try:
            if not job.reply.done():
                if self.native:
                    job.worker = asyncio.create_task(self._invoke_native(job), context=job.context)
                else:
                    job.worker = asyncio.get_running_loop().run_in_executor(
                        self._pool, job.context.run, self._invoke, job)
                # Cancelling wait() leaves the worker future intact. Await the
                # completed future only after this cancellation point.
                await asyncio.wait({job.worker})
                value = await job.worker
        except Exception as exc:
            error = exc
        self._complete(job, value, error)

    def _driver_done(self, job, task):
        if not task.cancelled():
            return
        self._abort(job)
        if not job.reply.done():
            job.reply.set_result((None, _unavailable()))
        if job.worker is None:
            self._complete(job, None, _unavailable())
        else:
            # Only actual thread completion may return the slot to the FIFO.
            job.worker.add_done_callback(lambda _: self._complete(job, None, _unavailable()))
            self._track(job.worker)

    def _complete(self, job, value, error):
        job.timer.cancel()
        self._running.remove(job)
        if job.reply.done():
            self._counts["late_result_discarded_count"] += 1
            outcome = "discarded"
        else:
            if job.control.remaining() <= 0:
                error = _timeout()
            outcome = getattr(error, "code", "error" if error else "success")
            if outcome == "MODEL_TIMEOUT":
                self._counts["execution_timeout_count"] += 1
            job.reply.set_result((value, error))
        self._emit(job, "worker", outcome)
        self._pump()

    async def close(self):
        if self._closed:
            return
        self._closed = True
        for job in [*self._waiting, *self._running]:
            self._abort(job)
            if not job.reply.done():
                job.reply.set_result((None, _busy()))
        if self.native:
            await self.wait_idle()
            self._cleanup.shutdown(wait=False)
            self._pool.shutdown(wait=False)
        else:
            await asyncio.to_thread(self._pool.shutdown, wait=False, cancel_futures=True)
