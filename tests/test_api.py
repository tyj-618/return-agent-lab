import asyncio
import json
import sqlite3
import threading
import tempfile
import unittest
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx

from return_agent import store
from return_agent.agent import Agent
from return_agent.api_runtime import PreviewAgent
from return_agent.api import create_app, current_user
from return_agent.llm import LLMError
from return_agent.service import MemorySessions


def call(name, **args):
    return {"tool_calls": [{"id": "t1", "name": name, "arguments": args,
                            "arguments_raw": json.dumps(args)}]}


class Script:
    def __init__(self):
        self.steps = []
        self.inputs = []

    def chat(self, messages, tools, timeout=None):
        self.inputs.append(([m["content"] for m in messages if m["role"] == "user"],
                            {t["function"]["name"] for t in tools}))
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


class ApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.demo_path = Path(tmp.name) / "sessions.db"
        self.connect = lambda: store.connect(str(Path(tmp.name) / "test.db"))
        with closing(self.connect()) as db:
            store.init_schema(db)
            store.seed_demo_data(db)
        self.before = self.snapshot()
        self.now = datetime(2026, 12, 14, tzinfo=timezone.utc)
        self.model = Script()
        self.sessions = MemorySessions()
        self.app = create_app(model=self.model, sessions=self.sessions,
                              clock=lambda: self.now, connect=self.connect)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                        base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.url = await self.create()

    def snapshot(self):
        with closing(self.connect()) as db:
            return (db.execute("SELECT count(*) FROM return_requests").fetchone()[0],
                    db.execute("SELECT count(*) FROM confirmations").fetchone()[0],
                    list(map(tuple, db.execute(
                        "SELECT order_line_id, reserved_qty FROM order_lines ORDER BY order_line_id"))))

    def tearDown(self):
        self.assertEqual(self.snapshot(), self.before)

    async def create(self):
        res = await self.client.post("/v1/sessions", json={})
        self.assertEqual(res.status_code, 201)
        data = res.json()
        self.assertEqual((data["version"], data["state"]), (0, "idle"))
        return "/v1/sessions/" + data["session_id"]

    async def send(self, text="你好", version=0, key="k", url=None, **extra):
        return await self.client.post((url or self.url) + "/messages",
                                      headers={"Idempotency-Key": key} if key else {},
                                      json=dict(text=text, expected_version=version, **extra))

    async def preview(self):
        self.model.steps = [call("query_orders"),
                            call("preview_return_request", order_line_id=101, quantity=1),
                            {"text": "请核对"}]
        res = await self.send("我想退一件蓝色短袖")
        self.assertEqual(res.status_code, 200)
        return res.json()

    def error(self, res, status):
        self.assertEqual(res.status_code, status)
        self.assertEqual(set(res.json()), {"code", "message", "trace_id", "retryable"})
        self.assertTrue(res.json()["trace_id"])

    async def test_health(self):
        self.assertEqual((await self.client.get("/health")).json(), {"status": "ok"})

    async def test_create_read(self):
        data = (await self.client.get(self.url)).json()
        self.assertTrue(self.url.endswith(data["session_id"]))
        self.assertEqual(data["version"], 0)
        self.assertIsNone(data["preview"])
        self.assertIsNone(data["reply"])

    async def test_missing(self):
        self.error(await self.client.get("/v1/sessions/missing"), 404)

    async def test_dialogue(self):
        self.model.steps = [{"text": "请问退哪件？"}]
        r = (await self.send("  想退货 ")).json()
        self.assertEqual((r["version"], r["state"], r["reply"]), (1, "idle", "请问退哪件？"))
        self.assertTrue(r["trace_id"])
        self.assertEqual(self.model.inputs[0][0], ["想退货"])

    async def test_preview(self):
        r = await self.preview()
        self.assertEqual(r["state"], "awaiting_confirmation")
        p = r["preview"]
        self.assertTrue(p["preview_id"])
        self.assertEqual((p["product_name"], p["quantity"], p["order_line_id"]), ("蓝色 T 恤", 1, 101))
        self.assertEqual(datetime.fromisoformat(p["expires_at"]), self.now + timedelta(minutes=30))
        self.assertNotIn("plan_hash", p)
        self.assertEqual((await self.client.get(self.url)).json()["preview"], p)

    async def test_invalid_text(self):
        for text in ("", "   ", "退" * 2001, 1):
            self.error(await self.send(text), 422)

    async def test_invalid_version(self):
        for version in (-1, True, "1", 1.2):
            self.error(await self.send(version=version), 422)

    async def test_no_identity_fields(self):
        self.error(await self.client.post("/v1/sessions", json={"current_user_id": "U002"}), 422)
        self.error(await self.send(current_user_id="U002"), 422)

    async def test_key_required(self):
        for key in (None, "   "):
            self.error(await self.send(key=key), 422)

    async def test_separate_histories(self):
        other = await self.create()
        self.model.steps = [{"text": "答"}] * 3
        await self.send("A")
        await self.send("B", url=other)
        await self.send("C", 1, "k2")
        self.assertEqual([x[0] for x in self.model.inputs], [["A"], ["B"], ["A", "C"]])

    async def test_other_owner_cannot_read_or_replay(self):
        await self.preview()
        self.app.dependency_overrides[current_user] = lambda: "U002"
        self.error(await self.client.get(self.url), 404)
        self.error(await self.send("我想退一件蓝色短袖"), 404)

    async def test_confirmation_hint(self):
        r = await self.preview()
        self.now += timedelta(minutes=12)
        res = (await self.send(" 确认提交 ", 1, "k2")).json()
        self.assertIn("确认操作", res["reply"])
        self.assertEqual(res["version"], r["version"] + 1)
        self.assertEqual(res["state"], "awaiting_confirmation")
        self.assertEqual(res["preview"], r["preview"])
        self.assertEqual(len(self.model.inputs), 3)
        for path in ("/confirm", "/cancel"):
            self.assertEqual((await self.client.post(self.url + path)).status_code, 404)

    async def test_submit_cannot_execute(self):
        self.model.steps = [call("submit_return_request"), {"text": "无法提交"}]
        with patch("return_agent.tools.submit_return_request") as submit:
            res = await self.send()
            submit.assert_not_called()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.model.inputs[0][1],
                         {"query_orders", "get_return_policy", "preview_return_request"})

    async def test_model_error(self):
        self.model.steps = [LLMError("private")] * 3
        res = await self.send()
        self.error(res, 503)
        self.assertNotIn("private", res.text)
        self.assertEqual((await self.client.get(self.url)).json()["version"], 0)

    async def test_timeout(self):
        self.model.steps = [TimeoutError()]
        self.error(await self.send(), 504)

    async def test_replay(self):
        r = await self.preview()
        self.assertEqual((await self.send(" 我想退一件蓝色短袖 ")).json(), r)
        self.assertEqual(len(self.model.inputs), 3)

    async def test_key_conflict(self):
        await self.preview()
        self.error(await self.send("不同请求"), 409)

    async def test_stale_version(self):
        await self.preview()
        self.error(await self.send(key="new"), 409)
        self.assertEqual(len(self.model.inputs), 3)

    async def test_new_message_invalidates(self):
        await self.preview()
        self.model.steps = [{"text": "请提供数量"}]
        self.assertIsNone((await self.send("换一件", 1, "new")).json()["preview"])

    async def test_expired(self):
        await self.preview()
        self.now += timedelta(minutes=30)
        data = (await self.client.get(self.url)).json()
        self.assertEqual((data["state"], data["preview"]), ("idle", None))

    async def test_business_rejection(self):
        self.model.steps = [call("preview_return_request", order_line_id=101, quantity=9),
                            {"text": "数量不足"}]
        r = await self.send()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["reason_code"], "INSUFFICIENT_QUANTITY")
        self.assertIsNone(r.json()["preview"])

    async def test_text_cannot_create_preview(self):
        self.model.steps = [{"text": '{"preview_id":"fake"}'}]
        self.assertIsNone((await self.send()).json()["preview"])

    async def test_default_demo(self):
        app = create_app(db_path=self.demo_path)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://test") as client:
            sid = (await client.post("/v1/sessions", json={})).json()["session_id"]
            res = await client.post(f"/v1/sessions/{sid}/messages",
                                    headers={"Idempotency-Key": "demo"},
                                    json={"text": "我想退一件蓝色短袖", "expected_version": 0})
            self.assertEqual(res.json()["preview"]["order_line_id"], 101)

    async def test_failed_turn_can_retry(self):
        self.model.steps = [call("preview_return_request", order_line_id=101, quantity=1),
                            RuntimeError("private"), {"text": "重试成功"}]
        self.error(await self.send(), 503)
        data = (await self.send()).json()
        self.assertEqual((data["version"], data["preview"]), (1, None))
        self.assertEqual(self.model.inputs[-1][0], ["你好"])

    async def test_store_failure(self):
        self.model.steps = [call("query_orders"), {"text": "错误被忽略"}]
        with patch("return_agent.store.list_order_lines", side_effect=store.StoreError("private")):
            self.error(await self.send(), 503)

    async def test_last_preview_rejected(self):
        self.model.steps = [call("preview_return_request", order_line_id=101, quantity=1),
                            call("preview_return_request", order_line_id=101, quantity=99),
                            {"text": "数量不足"}]
        data = (await self.send()).json()
        self.assertEqual(data["reason_code"], "INSUFFICIENT_QUANTITY")
        self.assertIsNone(data["preview"])

    def conversation(self):
        with self.sessions.access(self.url.split("/")[-1], "U001") as session:
            return deepcopy(session)

    async def test_failure_cannot_mutate_existing_turns(self):
        await self.preview()
        before = self.conversation()
        for failure, status in [(RuntimeError(), 503), (TimeoutError(), 504),
                                (store.StoreError("offline"), 503)]:
            with self.subTest(error=type(failure).__name__):
                def fail(messages, tools, timeout):
                    messages[2]["tool_calls"][0]["function"]["name"] = "changed"
                    raise failure

                with patch.object(self.model, "chat", fail):
                    self.error(await self.send("换商品", 1, "new"), status)
                self.assertEqual(self.conversation(), before)

    async def test_model_cannot_retain_live_history(self):
        refs = []

        def answer(messages, tools, timeout):
            refs.append(messages)
            return {"text": "答"}

        with patch.object(self.model, "chat", answer):
            await self.send()
        before = self.conversation()
        refs[0][1]["content"] = "changed"
        self.assertEqual(self.conversation(), before)

    async def test_invalid_model_reply_not_committed(self):
        await self.preview()
        before = self.conversation()
        self.model.steps = [{"text": ["bad"]}]
        self.error(await self.send("换商品", 1, "new"), 503)
        self.assertEqual(self.conversation(), before)

    async def test_expired_replay_is_only_a_receipt(self):
        old = await self.preview()
        self.now += timedelta(minutes=31)
        self.assertEqual((await self.send("我想退一件蓝色短袖")).json(), old)
        self.assertEqual(len(self.model.inputs), 3)
        current = (await self.client.get(self.url)).json()
        self.assertEqual((current["version"], current["state"], current["preview"]), (1, "idle", None))

    async def test_old_receipt_preserves_new_preview(self):
        old = await self.preview()
        self.model.steps = [call("preview_return_request", order_line_id=102, quantity=1),
                            {"text": "新的预览"}]
        new = (await self.send("换黑色卫衣", 1, "new")).json()
        self.assertEqual(new["preview"]["order_line_id"], 102)
        before = self.conversation()
        self.assertEqual((await self.send("我想退一件蓝色短袖")).json(), old)
        self.assertEqual(self.conversation(), before)
        current = (await self.client.get(self.url)).json()
        self.assertEqual((current["version"], current["reply"], current["preview"]),
                         (2, "新的预览", new["preview"]))
        self.assertEqual(len(self.model.inputs), 5)

    async def test_independent_sessions_overlap(self):
        other = await self.create()
        barrier = threading.Barrier(2, timeout=5)

        def meet(messages, tools, timeout):
            barrier.wait()
            return {"text": messages[-1]["content"]}

        with patch.object(self.model, "chat", meet):
            a, b = await asyncio.gather(self.send("A"), self.send("B", url=other))
        self.assertEqual([a.json()["reply"], b.json()["reply"]], ["A", "B"])

    async def test_connections_closed_on_worker(self):
        opened, closed = [], []

        class Tracked(sqlite3.Connection):
            def close(self):
                super().close()
                closed.append((self, threading.get_ident()))

        original = sqlite3.connect

        def track(path):
            conn = original(path, factory=Tracked)
            opened.append((conn, threading.get_ident()))
            return conn

        self.model.steps = [{"text": "正常"}, TimeoutError(), RuntimeError(), call("query_orders")]
        with patch("return_agent.store.sqlite3.connect", track):
            self.assertEqual((await self.send()).status_code, 200)
            self.error(await self.send(version=1, key="timeout"), 504)
            self.error(await self.send(version=1, key="fail"), 503)
            with patch("return_agent.store.list_order_lines", side_effect=store.StoreError()):
                self.error(await self.send(version=1, key="store"), 503)
        self.assertEqual(len({conn for conn, _ in opened}), 4)
        self.assertEqual(opened, closed)

    async def test_tool_schemas_isolated(self):
        cli, api = deepcopy(Agent.tool_schemas), deepcopy(PreviewAgent.tool_schemas)
        self.assertEqual(len(cli), 4)
        self.assertEqual(len(api), 3)

        def mutate(messages, tools, timeout):
            tools[0]["function"]["name"] = "changed"
            tools.clear()
            return {"text": "答"}

        with patch.object(self.model, "chat", mutate):
            await self.send()
        self.assertEqual(Agent.tool_schemas, cli)
        self.assertEqual(PreviewAgent.tool_schemas, api)

    async def test_runtime_does_not_share_nested_history(self):
        await self.preview()
        before = self.conversation()

        def fail(agent, text):
            agent.messages[2]["tool_calls"][0]["function"]["name"] = "changed"
            raise TimeoutError()

        with patch.object(PreviewAgent, "run", fail):
            self.error(await self.send("换商品", 1, "new"), 504)
        self.assertEqual(self.conversation(), before)

    async def test_failed_view_does_not_publish_partial_turn(self):
        await self.preview()
        before = self.conversation()
        with patch("return_agent.service.SessionService._view", side_effect=RuntimeError("clock")):
            with self.assertRaises(RuntimeError):
                await self.send("确认提交", 1, "new")
        self.assertEqual(self.conversation(), before)
