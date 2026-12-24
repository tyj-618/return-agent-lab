"""Only a relevant answer may complete a pending return request."""
import unittest

from return_agent.session_store import ServiceError
from tests.test_preview_authorization import DRIVERS, attempt
from tests.test_preview_grounding import Session, preview

CASES = (
    ("订单行5101仅查看，不做任何操作。", True),
    ("订单行5101仅查看。", True),
    ("我没要求退订单行5101。", False),
    ("我没要求退订单行5101。", True),
)


class InheritanceHTTP(unittest.IsolatedAsyncioTestCase):
    async def reject(self, text, prior, repeats=1):
        for driver in DRIVERS:
            with self.subTest(driver=driver, text=text, prior=prior):
                row = await attempt(driver, text, prior=prior, repeats=repeats)
                self.assertEqual(row["inserted"], 0, row)
                self.assertFalse(row["credential"])
                self.assertEqual(row["active"], 0)
                self.assertEqual(row["state"], "idle")
                self.assertEqual(row["writes"], [0, 0, 0])
                self.assertEqual(row["confirmation"], 409 if prior else 404)
                self.assertEqual(len(row["tools"]), repeats)
                for result in row["tools"]:
                    self.assertFalse(result["ok"])
                    self.assertFalse(result["data"])
                    self.assertEqual(result["error"]["code"], "NEEDS_CLARIFICATION")
                self.assertIn("未生成退货预览", row["reply"])
                self.assertNotIn("请确认", row["reply"])

    async def test_external(self):
        for text, prior in CASES:
            await self.reject(text, prior)

    async def test_repeated_denied_tool(self):
        await self.reject("我没有要求退磁吸灯", True, 3)

    async def test_query_without_prior(self):
        await self.reject("只查看订单行5101", False)

    async def test_explicit_withdrawal(self):
        await self.reject("撤回磁吸灯退货申请", True)


class Inheritance(Session):
    def setUp(self):
        super().setUp()
        self.line(828, 93, "白色台历", 1)
        self.line(829, 94, "绿色纸袋", 5)

    def stop(self, text):
        old = self.allowed("我要退白色台历一份", 93, 1)
        self.blocked(text, preview(93, 1))
        self.assertEqual(self.sql("SELECT preview_id,status FROM previews"), [(old, "superseded")])
        with self.assertRaises(ServiceError) as caught:
            self.action(old)
        self.assertEqual(caught.exception.code, "PREVIEW_SUPERSEDED")
        self.assertEqual(self.writes(), (0, 0, 0))

    def test_show_only(self):
        self.stop("只看订单828的白色台历")

    def test_do_nothing(self):
        self.stop("订单行93仅供查看，请勿进行任何操作")

    def test_denial(self):
        self.stop("我没有要求退订单行93")

    def test_withdraw_then_restart(self):
        self.stop("撤销退货申请，订单行93")
        self.blocked("订单行93", preview(93, 1))
        self.allowed("重新申请退一份台历", 93, 1)

    def test_no_prior(self):
        self.blocked("显示订单行93", preview(93, 1))

    def test_pending_query(self):
        self.send("我要退一份", reply="哪件商品？")
        self.blocked("只看白色台历", preview(93, 1))
        self.blocked("订单行93", preview(93, 1))

    def test_mentions_not_answers(self):
        for text in ("给订单行93做个备注", "白色台历的包装破了", "订单828已经到了", "订单行93谢谢"):
            with self.subTest(text=text):
                self.send("我要退一件", reply="哪一行？")
                self.blocked(text, preview(93, 1))

    def test_quantity_not_answer(self):
        self.send("帮我退绿色纸袋", reply="几件？")
        self.blocked("分给同事两件", preview(94, 2))
        self.blocked("两件", preview(94, 2))

    def test_resolved_target_not_pending(self):
        self.stop("订单行93")

    def test_target_answer(self):
        self.send("我要退一件", reply="请提供具体商品")
        self.allowed("订单行93。", 93, 1)

    def test_amount_answer_and_revision(self):
        self.send("我要退绿色纸袋", reply="多少？")
        self.allowed("两件", 94, 2)
        self.allowed("改成三件", 94, 3)

    def test_switch_and_complete(self):
        self.allowed("我要退白色台历", 93, 1)
        self.blocked("改退绿色纸袋", preview(94, 1))
        self.allowed("三件", 94, 3)

    def test_unrelated_target_during_quantity_prompt(self):
        self.send("我要退绿色纸袋", reply="几件？")
        self.blocked("订单行93", preview(93, 1))

    def test_bare_count_cannot_reissue_complete_plan(self):
        self.allowed("退绿色纸袋两件", 94, 2)
        self.blocked("两件", preview(94, 2))

    def test_interrupted_answer_does_not_resume(self):
        self.send("我要退一份", reply="哪一行？")
        self.blocked("订单828的包裹签收了", preview(93, 1))
        self.blocked("订单行93", preview(93, 1))

    def test_no_tool_query_matches_tool_rejection(self):
        old = self.allowed("我要退白色台历", 93, 1)
        reply = self.send("仅查看订单828", reply="已展示。")
        self.assertEqual(reply["state"], "idle")
        self.assertIsNone(reply["preview"])
        self.assertEqual(self.sql("SELECT preview_id,status FROM previews"), [(old, "superseded")])
        self.assertEqual(self.writes(), (0, 0, 0))

    def test_delivery_mention_cannot_reissue(self):
        self.stop("这份台历很早就收到了")

    def test_denied_intent_cannot_be_completed(self):
        self.blocked("我并没有要求退货", preview(93, 1))
        self.blocked("订单行93", preview(93, 1))

    def test_quantity_revision_after_inventory_check(self):
        self.allowed("我要退绿色纸袋两件", 94, 2)
        self.allowed("重新核对库存，数量照旧", 94, 2)
