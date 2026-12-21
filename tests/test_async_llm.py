import asyncio
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

import httpx
import openai

from return_agent import llm
from return_agent.api import create_app
from return_agent.execution import ExecutionConfig
from tests.test_agent_loop import FakeClock
from tests.test_persistence import SessionFixture


class SDKTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        factory = patch.object(openai, "AsyncOpenAI")
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        sdk = self.factory.return_value
        self.create = sdk.chat.completions.create = AsyncMock()
        self.close = sdk.close = AsyncMock()
        self.client = llm.AsyncLLMClient(model="mock", api_key="placeholder")
        self.addAsyncCleanup(self.client.close)

    async def test_same_parser(self):
        calls = [Obj(id=str(i), function=Obj(name="read", arguments=raw))
                 for i, raw in enumerate(('{"id":1}', "{"))]
        choice = Obj(message=Obj(content=None, tool_calls=calls), finish_reason="tool_calls")
        result = Obj(choices=[choice], usage=Obj(prompt_tokens=11, completion_tokens=2))
        self.create.return_value = result
        with patch.object(openai, "OpenAI") as sync:
            sync.return_value.chat.completions.create.return_value = result
            other = llm.LLMClient(model="mock", api_key="placeholder").chat([], [])
        value = await self.client.chat([], [], timeout=7)
        self.assertEqual(value, other)
        self.assertEqual(value["usage"], dict(prompt_tokens=11, completion_tokens=2))
        self.assertTrue(value["tool_calls"][1]["parse_error"])
        self.assertEqual(value["tool_calls"][1]["arguments_raw"], "{")
        self.assertEqual(value["tool_calls"][0]["arguments"], {"id": 1})
        self.assertEqual(self.factory.call_args.kwargs["max_retries"], 0)
        self.create.assert_awaited_once_with(messages=[], tools=[], model="mock", timeout=7)

    async def test_errors(self):
        for exc, kind in [(openai.APITimeoutError(request=httpx.Request("POST", "http://local")), TimeoutError),
                          (openai.OpenAIError("placeholder"), llm.LLMError),
                          (asyncio.CancelledError(), asyncio.CancelledError)]:
            self.create.side_effect = exc
            with self.assertRaises(kind) as error:
                await self.client.chat([], [])
            self.assertNotIn("placeholder", str(error.exception))

    async def test_loop_isolation_and_close(self):
        with self.assertRaises(RuntimeError):
            await asyncio.to_thread(asyncio.run, self.client.chat([], []))
        await self.client.close()
        self.close.assert_awaited_once()


class SDKTimeoutHTTPTests(SessionFixture):
    async def test_sync_sdk_timeout_retries(self):
        await self.check_timeout("sync_threaded", 3, 503, "AGENT_UNAVAILABLE")

    async def test_native_sdk_timeout_no_retry(self):
        await self.check_timeout("native_async", 1, 504, "MODEL_TIMEOUT")

    async def test_server_deadline_preempts_retries(self):
        for mode in ("sync_threaded", "native_async"):
            with self.subTest(mode=mode):
                self.sid = await self.create(self.a)
                await self.check_timeout(mode, 1, 504, "MODEL_TIMEOUT", expire=True)

    async def check_timeout(self, mode, count, status, code, *, expire=False):
        seed = await self.send(self.a)
        self.assertEqual(seed.status_code, 200)
        view = await self.read(self.a)
        self.assertEqual(view["version"], 1)
        self.assertIsNotNone(view["preview"])

        def snapshot():
            return (self.sql("SELECT * FROM chat_sessions ORDER BY rowid"),
                    self.sql("SELECT * FROM chat_turns ORDER BY rowid"),
                    self.sql("SELECT * FROM previews ORDER BY rowid"),
                    self.sql("SELECT * FROM operations WHERE status='succeeded' ORDER BY rowid"),
                    self.business())

        before = snapshot()
        timer = FakeClock()
        native = mode == "native_async"

        def fail(**kwargs):
            if expire:
                timer.now = 10
            raise openai.APITimeoutError(request=httpx.Request("POST", "http://local"))

        with patch.object(openai, "AsyncOpenAI" if native else "OpenAI") as factory:
            sdk = factory.return_value
            create = (AsyncMock if native else Mock)(side_effect=fail)
            sdk.chat.completions.create = create
            if native:
                sdk.close = AsyncMock()
            cls = llm.AsyncLLMClient if native else llm.LLMClient
            options = dict(model="mock", api_key="placeholder")
            injection = (dict(async_model_factory=lambda: cls(**options)) if native
                         else dict(model=cls(**options)))
            app = create_app(db_path=self.path, clock=lambda: self.now, monotonic=timer,
                             execution_mode=mode, execution_config=ExecutionConfig(total_timeout_seconds=10),
                             **injection)
            async with (app.router.lifespan_context(app),
                        httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                          base_url="http://local") as client):
                res = await self.send(client, "下一轮", "timeout", 1)
                await asyncio.wait_for(app.state.executor.wait_idle(), 5)
                self.assertEqual(app.state.executor.snapshot()["active_workers"], 0)
                self.assertEqual((res.status_code, res.json()["code"]), (status, code))
                self.assertEqual(factory.call_args.kwargs["max_retries"], 0)
                self.assertEqual(create.call_count, count)
                if native:
                    self.assertEqual(create.await_count, count)
                self.assertEqual(timer.now, 10 if expire else 0)
                self.assertEqual(await self.read(client), view)
                self.assertEqual(snapshot(), before)
                self.assertEqual(self.sql("SELECT status, lease_until, response_json FROM operations "
                                          "WHERE session_id=? AND op_key='timeout'", (self.sid,)),
                                 [("failed", None, None)])
                self.assertFalse(self.sql("SELECT 1 FROM operations WHERE status='processing'"))
                self.assertEqual((await self.send(client)).json(), seed.json())
                self.assertEqual(create.call_count, count)
