"""Differential tests use identical scripted inputs, including protocol failures."""
import asyncio
import unittest
from copy import deepcopy
from unittest.mock import AsyncMock, Mock, patch

from return_agent.api_runtime import PreviewAgent
from return_agent.context import ContextBudgetExceeded, ContextProtocolError
from return_agent.llm import LLMError
from tests.test_agent_loop import calls_response, make_call, seeded_conn, text_response, tool_response
from tests.test_context import USER, ANSWER, limited

QUERY = make_call("query_orders", {}, "q")
POLICY = make_call("get_return_policy", {}, "p")
PREVIEW = make_call("preview_return_request", {"order_line_id": 101, "quantity": 1}, "r")
DONE = text_response("answer")


class DifferentialTests(unittest.IsolatedAsyncioTestCase):
    async def compare(self, script, *, history=(), budget=100, **limits):
        results = []
        for native in (False, True):
            model = Mock(model="offline")
            model.chat = (AsyncMock if native else Mock)(side_effect=deepcopy(script))
            conn = None if native else seeded_conn()
            agent = PreviewAgent(model, conn, "U001", "trace", lambda: 1,
                                 context_builder=limited(budget))
            agent.clock = lambda: 0
            agent.tracer = Mock(run_id="trace")
            agent.messages.extend(deepcopy(history))
            for name, value in limits.items():
                setattr(agent, name, value)
            try:
                result = (await agent.run_async("订单行101退1件", seeded_conn, asyncio.to_thread)
                          if native else agent.run("订单行101退1件"))
            except (ContextProtocolError, ContextBudgetExceeded, TimeoutError) as exc:
                result = type(exc)
            finally:
                if conn is not None:
                    conn.close()
            if native:
                self.assertEqual(model.chat.await_count, model.chat.call_count)
            results.append((result, agent.messages, agent.pending_plan, agent.reason_code,
                            agent.preview_product_name, agent.preview_at, model.chat.call_args_list,
                            agent.tracer.method_calls))
        self.assertEqual(*results)
        return results[0]

    async def test_steps(self):
        for calls in [[], [QUERY], [POLICY], [PREVIEW], [QUERY, POLICY, PREVIEW]]:
            with self.subTest(calls=calls):
                result = await self.compare([*(calls_response(c) for c in calls), DONE])
                self.assertEqual(result[0]["tools_used"], [c["name"] for c in calls])
                self.assertEqual(result[0]["stop_reason"], "final_answer")
                if PREVIEW in calls:
                    self.assertEqual(result[4], "蓝色 T 恤")
        denied = await self.compare([tool_response("preview_return_request",
                                                   dict(order_line_id=101, quantity=99)), DONE])
        self.assertTrue(denied[3])
        self.assertIsNone(denied[2])

    async def test_batch_and_limits(self):
        batch = calls_response(QUERY, POLICY, PREVIEW)
        result = await self.compare([batch, DONE])
        self.assertEqual([m["tool_call_id"] for m in result[1] if m["role"] == "tool"], ["q", "p", "r"])
        self.assertEqual((await self.compare([batch], max_tool_calls=1))[0]["stop_reason"], "max_tool_calls")
        self.assertEqual((await self.compare([batch], max_turns=1))[0]["stop_reason"], "max_turns")

    async def test_errors_and_forbidden_submit(self):
        bad = calls_response(make_call("unknown", {}, "a"), make_call("submit_return_request", {}, "b"),
                             make_call("query_orders", None, "c", raw="{", parse_error=True))
        with patch("return_agent.tools.submit_return_request") as submit:
            result = await self.compare([bad])
            submit.assert_not_called()
        self.assertEqual(result[0]["stop_reason"], "tool_errors")
        self.assertEqual(sum("INVALID_TOOL_CALL" in str(m) for m in result[1]), 3)

    async def test_retries(self):
        self.assertEqual(len((await self.compare([LLMError(), DONE]))[6]), 2)
        self.assertEqual((await self.compare([LLMError()]*3))[0]["stop_reason"], "llm_error")
        self.assertIs((await self.compare([TimeoutError()]))[0], TimeoutError)

    async def test_windows(self):
        for n in (20, 50):
            result = await self.compare([calls_response(QUERY, POLICY), DONE],
                                        history=[USER, ANSWER]*n, budget=9)
            first, last = result[6]
            self.assertEqual(len(first.args[0]), 8)
            self.assertEqual(sum(m["role"] == "user" for m in last.args[0]), 2)
            self.assertEqual(len(result[1]), 2*n+6)
        self.assertIs((await self.compare([], budget=2))[0], ContextBudgetExceeded)
        self.assertIs((await self.compare([], history=[USER]))[0], ContextProtocolError)
        self.assertIs((await self.compare([calls_response(QUERY)], budget=4))[0], ContextBudgetExceeded)
