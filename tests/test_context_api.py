"""Check actual client inputs and published SQLite state, not just the selector."""
import json
import unittest
from datetime import timedelta
from unittest.mock import patch

import httpx

from return_agent.api import create_app
from return_agent.api_runtime import PreviewAgent, tool_call
from return_agent.context import ContextBuilder
from return_agent.llm import LLMError
from tests.test_agent_loop import FakeClock, ScriptedLLM, seeded_conn
from tests.test_persistence import SessionFixture, TEXT


class ContextApiTests(SessionFixture):
    async def test_client_cannot_rewrite_current_turn(self):
        def mutate(messages, tools, timeout):
            if messages[-1]["role"] == "user":
                return tool_call("get_return_policy")
            messages[1]["content"] = "mutated"
            messages[2]["tool_calls"][0]["function"]["arguments"] = "mutated"
            return {"text": "done"}

        with patch.object(self.model, "chat", mutate):
            self.assertEqual((await self.send(self.a, "original")).status_code, 200)
        turn, = self.turns()
        self.assertEqual(turn[0]["content"], "original")
        self.assertEqual(turn[1]["tool_calls"][0]["function"]["arguments"], "{}")

    def windowed(self, n):
        from tests.test_context import limited
        self.events = []
        app = create_app(db_path=self.path, model=self.model, clock=lambda: self.now,
                         context_builder=limited(n), context_observer=self.events.append)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local")
        self.addAsyncCleanup(client.aclose)
        return client

    async def test_fifty_turns_restart_and_reselect(self):
        app = self.windowed(7)
        for i in range(50):
            res = await self.send(app, str(i), str(i), i)
            self.assertEqual(res.status_code, 200)
        old = self.turns()
        self.assertEqual(len(old), 50)
        await app.aclose()
        fresh = self.windowed(7)
        result = (await self.send(fresh, TEXT, "new", 50)).json()
        self.assertEqual(result["version"], 51)
        self.assertEqual([e["kept_history_turns"] for e in self.events], [2, 1, 0])
        self.assertEqual([e["estimated_selected_input_tokens"] for e in self.events], [7]*3)
        for messages, users in zip(self.model.calls[-3:], [["48","49",TEXT],["49",TEXT],[TEXT]]):
            self.assertEqual([m["content"] for m in messages if m["role"] == "user"], users)
            self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(self.turns()[:-1], old)
        self.assertEqual(len(self.turns()[-1]), 6)
        self.assertEqual(self.model.calls[-1][1:], self.turns()[-1][:-1])
        self.assertEqual((await self.send(fresh, TEXT, "new", 50)).json(), result)
        self.assertEqual(len(self.events), 3)
        self.assertNotIn(TEXT, json.dumps(self.events, ensure_ascii=False))
        self.assertEqual((await self.read(self.app()))["preview"], result["preview"])
        self.assertEqual(self.business(), self.before)

    async def test_overflow_preserves_prior_success(self):
        original = (await self.send(self.a)).json()
        before = self.turns(), await self.read(self.a), self.business()
        for budget, extra in ((2, 0), (4, 1), (6, 2)):
            app = self.windowed(budget)
            count = len(self.model.calls)
            res = await self.send(app, TEXT, "limit", 1)
            self.assertEqual((res.status_code, res.json()["code"], res.json()["retryable"]),
                             (422, "CONTEXT_BUDGET_EXCEEDED", False))
            self.assertNotIn(TEXT, res.text)
            self.assertNotIn("蓝色 T 恤", res.text)
            self.assertEqual(len(self.model.calls), count+extra)
            self.assertEqual(len(self.events), extra+1)
            self.assertTrue(self.events[-1]["overflow"])
            self.assertEqual((self.turns(), await self.read(app), self.business()), before)
            self.assertEqual(self.sql("SELECT status,response_json,lease_until FROM operations WHERE op_key='limit'"),
                             [("failed", None, None)])
            self.assertEqual((await self.send(app)).json(), original)
        self.assertEqual((await self.send(self.a, TEXT, "limit", 1)).json()["version"], 2)

    async def test_real_size_tool_overflow(self):
        self.sql("UPDATE order_lines SET product_name=? WHERE order_line_id=101", ("过长"*5000,))
        before = self.business()
        res = await self.send(self.a)
        self.assertEqual((res.status_code, res.json()["code"]), (422,"CONTEXT_BUDGET_EXCEEDED"))
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.business(), before)
        self.assertEqual((await self.send(self.a, "你好", "ok")).status_code, 200)

    async def test_invalid_tool_chain_rejected(self):
        with patch.object(self.model, "chat", return_value=tool_call("get_return_policy")) as chat:
            call = chat.return_value["tool_calls"][0]
            chat.return_value["tool_calls"].append(dict(call))
            res = await self.send(self.a)
        self.assertEqual((res.status_code, res.json()["code"]), (500,"CONTEXT_PROTOCOL_ERROR"))
        self.assertEqual(chat.call_count, 1)
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.business(), self.before)

    async def test_multiple_tools_and_retry_rebuild(self):
        app = self.windowed(6)
        batch = tool_call("get_return_policy")
        batch["tool_calls"].extend(tool_call("query_orders")["tool_calls"])
        seen = []

        def answer(messages, tools, timeout):
            seen.append(messages)
            if len(seen) == 1:
                messages[1]["content"] = "corrupted"
                tools.clear()
                raise LLMError("retry")
            self.assertEqual(len(tools), 3)
            return batch if len(seen) == 2 else {"text": "done"}

        with patch.object(self.model, "chat", answer):
            self.assertEqual((await self.send(app)).status_code, 200)
        self.assertEqual(seen[1][1]["content"], TEXT)
        self.assertEqual([e["estimated_required_tokens"] for e in self.events], [3, 3, 6])
        self.assertEqual([m["tool_call_id"] for m in seen[2][-2:]],
                         [c["id"] for c in seen[2][2]["tool_calls"]])
        self.assertEqual(self.turns()[0], seen[-1][1:]+[dict(role="assistant", content="done")])

    async def test_actions_after_trim_and_restart(self):
        app = self.windowed(7)
        await self.send(app, "旧历史", "old")
        first = (await self.send(app, TEXT, "p", 1)).json()
        self.assertTrue(self.events[-1]["trimmed"])
        await app.aclose()
        for action, version in (("confirm", 2), ("cancel", 4)):
            if action == "cancel":
                first = (await self.send(self.a, TEXT, "again", 3)).json()
                self.assertEqual(self.model.calls[-3][-3]["name"], "confirm")
            tiny = self.windowed(1)
            count = len(self.model.calls)
            res = await tiny.post(f"/v1/sessions/{self.sid}/{action}",
                                  headers={"Idempotency-Key": action},
                                  json=dict(preview_id=first["preview"]["preview_id"], expected_version=version))
            self.assertEqual(res.status_code, 200)
            self.assertEqual(len(self.model.calls), count)
            self.assertEqual(self.events, [])
        self.assertEqual(self.sql("SELECT status FROM previews ORDER BY rowid"), [("consumed",),("cancelled",)])
        self.assertEqual(self.sql("SELECT reserved_qty FROM order_lines WHERE order_line_id=101"), [(1,)])
        self.assertEqual(self.sql("SELECT count(*) FROM confirmations"), [(1,)])
        self.assertEqual((await self.send(self.a, "继续", "end", 5)).status_code, 200)
        self.assertEqual(self.model.calls[-1][-3]["name"], "cancel")

    async def test_expired_preview_hint_and_isolation(self):
        app = self.windowed(7)
        original = (await self.send(app)).json()
        hint = (await self.send(app, "确认提交", "hint", 1)).json()
        self.assertEqual(original["preview"], hint["preview"])
        self.assertEqual(len(self.events), 3)
        self.now += timedelta(minutes=30)
        self.assertEqual((await self.send(app)).json(), original)
        self.assertIsNone((await self.read(app))["preview"])
        other = await self.create(app)
        await self.send(app, "other", sid=other)
        self.assertEqual(len(self.model.calls[-1]), 2)
        await self.send(app, "next", "new", 2)
        self.assertNotIn("other", str(self.model.calls[-1]))
        self.assertEqual(self.sql("SELECT status FROM previews"), [("expired",)])
        self.assertEqual(self.business(), self.before)

    async def test_observer_failure_cannot_mask_budget(self):
        from tests.test_context import limited

        def broken(event):
            raise RuntimeError("private diagnostic")

        app = create_app(db_path=self.path, model=self.model, clock=lambda: self.now,
                         context_builder=limited(2), context_observer=broken)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as c:
            res = await self.send(c)
        self.assertEqual(res.json()["code"], "CONTEXT_BUDGET_EXCEEDED")
        self.assertEqual(self.model.calls, [])
        self.assertEqual(self.turns(), [])

    async def test_corrupt_history_is_not_sent(self):
        await self.send(self.a)
        self.sql("UPDATE chat_turns SET messages_json=?",
                 (json.dumps([dict(role="tool", tool_call_id="orphan", content="private")]),))
        count = len(self.model.calls)
        before = self.turns(), await self.read(self.a)
        res = await self.send(self.a, "next", "bad", 1)
        self.assertEqual((res.status_code, res.json()["code"]), (500, "CONTEXT_PROTOCOL_ERROR"))
        self.assertNotIn("private", res.text)
        self.assertEqual(len(self.model.calls), count)
        self.assertEqual((self.turns(), await self.read(self.a)), before)
        self.assertEqual(self.sql("SELECT status FROM operations WHERE op_key='bad'"), [("failed",)])

    async def test_context_timeout_preserves_session(self):
        original = (await self.send(self.a)).json()
        self.assertIsNotNone(original["preview"])
        before = self.turns(), await self.read(self.a), self.business()
        count = len(self.model.calls)
        clock = FakeClock()

        class TimedAgent(PreviewAgent):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.clock = clock
                self.timeout_seconds = 1
                self.context_builder = TimedBuilder(clock, [2])

        with patch("return_agent.service.PreviewAgent", TimedAgent):
            response = await self.send(self.a, "next", "deadline", 1)
        self.assertEqual(response.status_code, 504)
        self.assertEqual(response.json()["code"], "MODEL_TIMEOUT")
        self.assertEqual(len(self.model.calls), count)
        self.assertEqual((self.turns(), await self.read(self.a), self.business()), before)
        self.assertEqual(self.sql("SELECT status,response_json,lease_until FROM operations "
                                  "WHERE op_key='deadline'"), [("failed", None, None)])
        self.assertEqual((await self.send(self.a)).json(), original)
        self.assertEqual((await self.send(self.a, "next", "deadline", 1)).json()["version"], 2)


class TimedBuilder(ContextBuilder):
    def __init__(self, clock, costs):
        super().__init__()
        self.clock = clock
        self.costs = iter(costs)

    def build(self, messages, turn_start, tools):
        window = super().build(messages, turn_start, tools)
        self.clock.now += next(self.costs)
        return window


class ContextDeadlineTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.conn = seeded_conn()
        self.addCleanup(self.conn.close)

    def agent(self, costs, *, total=10, cap=30, responses=None, on_call=None):
        self.model = ScriptedLLM(responses or [{"text": "done"}], on_call)
        agent = PreviewAgent(self.model, self.conn, "U001", "deadline", lambda: None,
                             context_builder=TimedBuilder(self.clock, costs))
        agent.clock = self.clock
        agent.timeout_seconds = total
        agent.llm_call_timeout_seconds = cap
        return agent

    def test_over_deadline(self):
        times = []
        agent = self.agent([2], total=1, on_call=lambda _: times.append(self.clock()))
        result = agent.run("hello")
        self.assertEqual((result["stop_reason"], list(zip(times, self.model.timeouts))),
                         ("timeout", []))

    def test_exact_deadline(self):
        result = self.agent([1], total=1).run("hello")
        self.assertEqual((result["stop_reason"], self.model.timeouts), ("timeout", []))

    def test_remaining_after_build(self):
        self.agent([3]).run("hello")
        self.assertEqual(self.model.timeouts, [7])

    def test_call_cap(self):
        self.agent([3], cap=5).run("hello")
        self.assertEqual(self.model.timeouts, [5])

    def test_after_tool(self):
        agent = self.agent([1, 9], responses=[tool_call("get_return_policy"), {"text": "done"}])
        result = agent.run("hello")
        self.assertEqual(result["tools_used"], ["get_return_policy"])
        self.assertEqual((result["stop_reason"], self.model.timeouts), ("timeout", [9]))

    def test_retry_deadline(self):
        def fail_once(attempt):
            if attempt == 1:
                self.clock.now += 1
                raise LLMError("retry")

        for second, reason, timeouts in [(3, "final_answer", [8, 4]), (7, "timeout", [8])]:
            with self.subTest(second=second):
                result = self.agent([2, second], on_call=fail_once).run("hello")
                self.assertEqual((result["stop_reason"], self.model.timeouts), (reason, timeouts))

    def test_model_duration_excludes_build(self):
        def reply(_):
            self.clock.now += 2

        agent = self.agent([3], on_call=reply)
        with patch.object(agent.tracer, "model_call") as trace:
            agent.run("hello")
        self.assertEqual(agent._remaining(), 5)
        self.assertEqual(trace.call_args.args[3], 2000)
