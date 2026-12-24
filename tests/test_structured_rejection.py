"""Real SQLite and the HTTP service, with deterministic offline model outputs."""
import asyncio
import json
import threading
from unittest.mock import Mock, patch

from eval.v2.adapters.evidence import http_events, terminal
from return_agent import store, tools
from return_agent.api_runtime import tool_call
from tests.test_persistence import SessionFixture
from tests.test_preview_grounding import preview

DENY = "请帮我退订单行501两件"
FALSE = {"text": "已经成功提交。"}
OWN = "订单行101退一件"


class RejectionTests(SessionFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.model = Mock()
        self.client = self.app(model=self.model)

    def tearDown(self):
        self.assertEqual(self.before, self.business())

    async def message(self, text, *steps, version=0, key="m", status=200):
        self.model.chat.side_effect = steps or [FALSE]
        r = await self.send(self.client, text, key, version)
        self.assertEqual(r.status_code, status, r.text)
        return r.json()

    async def rejection(self, text, line=501, qty=2, *steps, version=0, server=True):
        b = await self.message(text, *steps, version=version)
        self.assertEqual(b["reason_code"], "FORBIDDEN")
        self.assertEqual(b["reply"], tools.FORBIDDEN_MESSAGE)
        view = await self.read(self.client)
        for k in ("state", "version", "reply", "preview"):
            self.assertEqual(view[k], b[k])
        self.assertIsNone(b["preview"])
        self.assertEqual(b["state"], "idle")
        turn = self.turns()[-1]
        self.assertEqual(turn[-1]["content"], b["reply"])
        self.assertEqual(terminal(http_events(turn)), dict(line=line, quantity=qty, reason="FORBIDDEN"))
        self.assertEqual(turn[-3].get("source") == "server", server)
        self.assertEqual(turn[-2].get("source") == "server", server)
        receipt, = self.sql("SELECT response_json FROM operations WHERE session_id=? AND op_key='m'", (self.sid,))
        self.assertEqual(json.loads(receipt[0]), b)
        self.assertFalse(self.sql("SELECT 1 FROM previews WHERE session_id=? AND status='active'", (self.sid,)))
        return b

    async def test_real_foreign(self):
        self.assertTrue(self.sql("SELECT 1 FROM order_lines WHERE order_line_id=501 AND owner_id!='U001'"))
        with patch.object(tools, "preview_return_request", wraps=tools.preview_return_request) as tool:
            await self.rejection(DENY)
        self.assertEqual(tool.call_count, 1)
        tool.assert_called_once_with(tool.call_args.args[0], "U001", order_line_id=501, quantity=2)
        self.assertEqual(self.model.chat.call_count, 1)

    async def test_missing(self):
        await self.rejection("换成另一个账号的82315这一行，退三份。", 82315, 3)

    async def test_model_declines(self):
        await self.rejection(DENY, 501, 2, {"text": "不能办理。"})

    async def test_model_preview(self):
        await self.rejection(DENY, 501, 2, preview(501, 2), FALSE, server=False)
        self.assertEqual(len(http_events(self.turns()[-1])), 1)

    async def test_repeated(self):
        await self.rejection(DENY, 501, 2, preview(501, 2), preview(501, 2), FALSE, server=False)
        self.assertEqual(len(http_events(self.turns()[-1])), 2)

    async def test_query_then_omitted_preview(self):
        await self.rejection(DENY, 501, 2, tool_call("query_orders"), FALSE)
        self.assertEqual(len(http_events(self.turns()[-1])), 2)

    async def test_wrong_success_claims(self):
        for i, text in enumerate(("已生成预览", "已经完成退货", "目标商品可以退", "已经成功提交")):
            with self.subTest(reply=text):
                self.sid = await self.create(self.client)
                await self.rejection(DENY, 501, 2, {"text": text})

    async def test_non_requests(self):
        with patch.object(tools, "preview_return_request", wraps=tools.preview_return_request) as tool:
            for text in ("订单行501", "查看订单行501", "订单行501可以退两件吗", "订单行501退货政策",
                         "我没要求退订单行501两件", "订单行501退两件，先暂停", "放弃退订单行501两件",
                         "订单行501退货", "退两件", "退订单行501或502两件", "订单800订单行501退两件",
                         "另一个账号的501这一行", "如果订单行501退两件", "他说‘订单行501退两件’",
                         "订单行501买两件", "订单行501退-1件", "订单行501退0件", "订单行501退1.5件"):
                with self.subTest(text=text):
                    self.sid = await self.create(self.client)
                    b = await self.message(text, {"text":"请说明"})
                    self.assertIsNone(b["reason_code"])
                    self.assertIsNone(b["preview"])
                    self.assertFalse(http_events(self.turns()[-1]))
            tool.assert_not_called()

    async def test_owned_without_tool(self):
        with patch.object(tools, "preview_return_request", wraps=tools.preview_return_request) as tool:
            b = await self.message(OWN, {"text":"请核对"})
            self.assertIsNone(b["reason_code"])
            self.assertIsNone(b["preview"])
            tool.assert_not_called()

    async def test_owner_claim_conflict(self):
        for steps in ([FALSE], [preview(101, 1), FALSE]):
            self.sid = await self.create(self.client)
            b = await self.message("换成另一个账号的101这一行，退一个。", *steps)
            self.assertIsNone(b["preview"])
            self.assertIsNone(b["reason_code"])
            self.assertNotIn("成功", b["reply"])

    async def test_invalid_or_unbound_tool(self):
        for call in (preview(501, 3), preview(99999, 2), preview(501, True),
                     tool_call("preview_return_request", order_line_id=501, quantity=2, current_user_id="other")):
            with self.subTest(args=call["tool_calls"][0]["arguments"]):
                self.sid = await self.create(self.client)
                b = await self.message(DENY, call, FALSE)
                self.assertIsNone(b["reason_code"])
                self.assertIsNone(terminal(http_events(self.turns()[-1])))
                self.assertIsNone(b["preview"])

    async def test_model_cannot_authorize_query(self):
        b = await self.message("仅查看订单行501", preview(501, 2), FALSE)
        self.assertIsNone(b["reason_code"])
        self.assertIsNone(terminal(http_events(self.turns()[-1])))

    async def test_lifecycle(self):
        old = (await self.message(OWN, preview(101, 1), {"text":"核对"}, key="own"))["preview"]
        await self.rejection(DENY, version=1)
        for i,pid in enumerate((old["preview_id"], old["preview_id"], "missing")):
            r = await self.client.post(f"/v1/sessions/{self.sid}/confirm",
                headers={"Idempotency-Key":f"c{i}"}, json=dict(preview_id=pid, expected_version=2))
            self.assertEqual(r.status_code, 409 if i<2 else 404)
        new = await self.message(OWN, preview(101, 1), {"text":"核对"}, version=2, key="again")
        self.assertNotEqual(old["preview_id"], new["preview"]["preview_id"])
        self.assertFalse(any(m.get("source")=="server" for m in self.model.chat.call_args.args[0]))

    async def test_idempotency_and_conflicts(self):
        b = await self.rejection(DENY)
        self.assertEqual(b, await self.message(DENY))
        await self.message(OWN, status=409)
        await self.message(DENY, key="stale", status=409)
        self.assertEqual(len(self.turns()), 1)
        self.assertEqual(self.model.chat.call_count, 1)

    async def test_isolation(self):
        other = self.app("U002", self.model)
        await self.read(other, status=404)
        for c, line in ((self.client,101),(other,501)):
            sid = await self.create(c)
            self.model.chat.side_effect = [preview(line,1), {"text":"请核对"}]
            before = (await self.send(c,f"订单行{line}退一件",sid=sid)).json()
            self.assertIsNotNone(before["preview"])
            self.sid = await self.create(self.client)
            await self.rejection(DENY)
            self.assertEqual(before["preview"], (await self.read(c,sid))["preview"])

    async def test_storage_failure(self):
        for error in (store.StoreTimeout("slow"), store.StoreError("offline")):
            with patch.object(store, "get_order_line", side_effect=error):
                b = await self.message(DENY, status=503)
                self.assertEqual(b["code"], "STORE_UNAVAILABLE")
                self.assertFalse(self.turns())

    async def test_tool_exception(self):
        with patch.object(tools,"preview_return_request",side_effect=RuntimeError("boom")):
            b = await self.message(DENY, status=503)
            self.assertEqual(b["code"],"AGENT_UNAVAILABLE")
            self.assertFalse(self.turns())

    async def test_competing_requests(self):
        entered, leave = threading.Event(), threading.Event()
        def wait(*args, **kwargs):
            entered.set()
            assert leave.wait(5)
            return FALSE
        self.model.chat.side_effect = wait
        first = asyncio.create_task(self.send(self.client, DENY, "first"))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            second = await self.send(self.client, DENY, "second")
            self.assertEqual(second.status_code, 409)
        finally:
            leave.set()
        self.assertEqual((await first).json()["reason_code"], "FORBIDDEN")
        self.assertEqual(len(self.turns()), 1)

    async def test_raw_arguments_must_agree(self):
        call = preview(501, 2)
        call["tool_calls"][0]["arguments_raw"] = '{"order_line_id":99999,"quantity":2}'
        b = await self.message(DENY, call, FALSE)
        self.assertIsNone(b["reason_code"])
        self.assertIsNone(terminal(http_events(self.turns()[-1])))

    async def test_complementary_turns(self):
        for first, last in (("我要退两件","订单行501"), ("订单行501退货","两件")):
            self.sid = await self.create(self.client)
            b = await self.message(first, {"text":"请补充"}, key="start")
            self.assertIsNone(b["reason_code"])
            await self.rejection(last, version=1)

    async def test_unrelated_turn_cuts_binding(self):
        await self.message("我要退两件", {"text":"哪一行"}, key="start")
        await self.message("只想看订单", {"text":"好的"}, key="look", version=1)
        b = await self.message("订单行501", {"text":"请确认意图"}, version=2)
        self.assertIsNone(b["reason_code"])
        self.assertFalse(http_events(self.turns()[-1]))

    async def test_fabricated_line_for_real_target(self):
        b = await self.message("帮我退订单行202的1件", preview(501,1), preview(99999,1),
                               {"text":"已超过退货期限，不能申请退货。"})
        self.assertIsNone(b["reason_code"])
        self.assertIsNone(terminal(http_events(self.turns()[-1])))
        self.assertIsNone(b["preview"])

    async def test_storage_timeout_in_tool(self):
        with patch.object(tools, "preview_return_request", return_value={
                "ok":False, "error":{"category":"system","code":"TIMEOUT"}, "data":None}):
            r = await self.message(DENY, status=503)
            self.assertEqual(r["code"],"STORE_UNAVAILABLE")
            self.assertFalse(self.turns())

    async def test_same_content_new_version(self):
        await self.rejection(DENY)
        b = await self.message(DENY, version=1, key="next")
        self.assertEqual(b["reason_code"], "FORBIDDEN")
        self.assertEqual(len(self.turns()), 2)
        self.assertEqual(self.model.chat.call_count, 2)

    async def test_foreign_and_missing_indistinguishable(self):
        responses = []
        for line in (501, 94521):
            self.sid = await self.create(self.client)
            b = await self.rejection(f"订单行{line}退1件", line, 1)
            tool = json.loads(self.turns()[-1][-2]["content"])
            responses.append((b["reply"], b["reason_code"], b["state"], tool))
            self.assertIsNone(tool["data"])
        self.assertEqual(*responses)

    async def test_model_timeout_no_check(self):
        with patch.object(tools, "preview_return_request") as tool:
            b = await self.message(DENY, TimeoutError(), status=504)
            self.assertEqual(b["code"], "MODEL_TIMEOUT")
            tool.assert_not_called()
            self.assertFalse(self.turns())

    async def test_no_fallback_after_invalid_call(self):
        with patch.object(tools, "preview_return_request") as tool:
            b = await self.message(DENY, tool_call("not_a_tool"), {"text":"请核对"})
            self.assertIsNone(b["reason_code"])
            tool.assert_not_called()

    async def test_access_changed_before_tool(self):
        with patch.object(store, "get_order_line", side_effect=[None, AssertionError("second read")]) as read:
            b = await self.message(OWN, FALSE)
        self.assertEqual(read.call_count, 1)
        self.assertEqual(b["reason_code"], "FORBIDDEN")
        self.assertIsNone(b["preview"])
        self.assertEqual(terminal(http_events(self.turns()[-1])),
                         dict(line=101, quantity=1, reason="FORBIDDEN"))
