"""R10-A-D01: model arguments alone never authorize a preview."""
import json
from datetime import timedelta
from unittest.mock import patch

from return_agent import store
from return_agent.session_store import ServiceError
from tests.test_preview_grounding import Session, preview


class Intent(Session):
    def setUp(self):
        super().setUp()
        self.line(7101, 5101, "磁吸灯", 1)

    def test_identifier_only(self):
        self.blocked("订单行5101", preview(5101, 1))

    def test_negative(self):
        self.blocked("订单行5101不需要退货", preview(5101, 1))

    def test_restricted(self):
        self.blocked("订单行5101退一盏，先别生成预览", preview(5101, 1))

    def test_not_an_operation(self):
        for text in ("磁吸灯", "查看订单行5101的详情", "磁吸灯价格多少", "磁吸灯的退货政策",
                     "question", "line:101", "磁吸灯可以退吗？", "订单行5101退货要运费吗",
                     "磁吸灯一盏", "订单行5101的价格", "订单行5101，先查一下"):
            with self.subTest(text=text):
                self.blocked(text, preview(5101, 1))

    def test_pause(self):
        for text in ("暂时不退", "只咨询，不办理", "退一盏，但暂缓办理", "先别生成预览",
                     "退一盏，我还没有决定", "退一件，先暂停", "不需要办理退货", "取消退货",
                     "不用退", "不打算退", "先不要创建方案", "退一件，不要生成任何预览", "暂时不想退货"):
            with self.subTest(text=text):
                self.blocked("订单行5101，" + text, preview(5101, 1))

    def test_continue_line(self):
        self.send("我想退一件衣服。", reply="请明确订单行。")
        self.allowed("订单行5101。", 5101, 1)

    def test_continue_name(self):
        self.send("我要退货", reply="请说明商品。")
        self.allowed("磁吸灯", 5101, 1)

    def test_revoke(self):
        old = self.allowed("退一盏磁吸灯", 5101, 1)
        self.blocked("我还没决定，先别处理", preview(5101, 1))
        with self.assertRaises(ServiceError):
            self.action(old)
        self.blocked("磁吸灯", preview(5101, 1))
        self.allowed("重新退一盏磁吸灯", 5101, 1)

    def test_other_session_untouched(self):
        old = self.allowed("退磁吸灯", 5101, 1)
        sid = self.service.create("local")["session_id"]
        self.model.steps = iter([preview(5101, 1), {"text": "已生成预览"}])
        result = self.service.message(sid, "local", "k", "磁吸灯暂时不退", 0, "trace")
        self.assertIsNone(result["preview"])
        self.assertEqual(self.service.read(self.sid, "local")["preview"]["preview_id"], old)
        self.assertEqual(self.writes(), (0, 0, 0))

    def test_no_assistant_permission(self):
        self.send("查询价格", reply="你已经要求退货了")
        self.blocked("订单行5101", preview(5101, 1))

    def test_quantity_switch(self):
        self.line(900, 82, "滑板", 5)
        self.line(900, 83, "护具", 3)
        self.send("我想退滑板", reply="几件？")
        self.allowed("两件", 82, 2)
        self.blocked("改退护具", preview(83, 2))
        self.allowed("一件", 83, 1)

    def test_existing_cancel(self):
        old = self.allowed("退磁吸灯", 5101, 1)
        self.action(old, "cancel", "cancel")
        self.blocked("订单行5101", preview(5101, 1))
        self.allowed("我要重新退磁吸灯", 5101, 1)


class Relations(Session):
    def setUp(self):
        super().setUp()
        self.line(901, 81, "白色毛毯", 8, 2)
        self.line(902, 82, "白色毛毯", 5)
        self.line(902, 83, "抱枕", 1)
        self.line(903, 84, "抱枕", 1, owner="other")
        self.sql("UPDATE order_lines SET days_since_delivery=8 WHERE order_line_id=82")

    def compare(self):
        self.send("这两笔毛毯想退两件", reply="您指哪一笔？")

    def test_earlier(self):
        self.compare()
        self.allowed("选签收时间更早的", 82, 2)

    def test_later(self):
        self.compare()
        self.allowed("晚些收到的那笔", 81, 2)

    def test_tie(self):
        self.compare()
        self.sql("UPDATE order_lines SET days_since_delivery=3")
        self.blocked("收货更早的", preview(81, 2))

    def test_not_delivered(self):
        self.compare()
        self.sql("UPDATE order_lines SET status=0 WHERE order_line_id=82")
        self.blocked("收货较早的", preview(81, 2))

    def test_missing_days(self):
        self.compare()
        original = store.preview_candidates

        def missing(*args):
            rows = original(*args)
            rows[0].pop("days_since_delivery", None)
            return rows

        with patch.object(store, "preview_candidates", missing):
            self.blocked("选收货更早的", preview(82, 2))

    def test_same_order(self):
        self.compare()
        self.allowed("和抱枕同一订单的", 82, 2)

    def test_reference_not_target(self):
        self.compare()
        self.blocked("与抱枕同单的", preview(83, 1))

    def test_duplicate_anchor(self):
        self.line(901, 85, "抱枕", 1)
        self.compare()
        self.blocked("和抱枕同单的", preview(82, 2))

    def test_duplicate_target(self):
        self.line(902, 86, "白色毛毯", 3)
        self.compare()
        self.blocked("与抱枕同单的", preview(82, 2))

    def test_correction(self):
        self.send("订单901订单行82退两件，编号不确定", reply="请核实")
        self.allowed("以订单行号为准", 82, 2)

    def test_conflict_not_implicit(self):
        self.blocked("订单901订单行82退两件", preview(82, 2))
        self.blocked("就按你说的办", preview(82, 2))

    def test_correction_owner(self):
        self.send("订单901订单行84退一件", reply="请核实")
        self.blocked("按行号退", preview(84, 1))

    def test_keep_some(self):
        self.allowed("订单行81退两件", 81, 2)
        self.allowed("可退的保留两件，余下都退", 81, 4)

    def test_wrong_keep_some(self):
        self.allowed("订单行81退两件", 81, 2)
        self.blocked("可退的保留两件，余下都退", preview(81, 2))

    def test_restore(self):
        self.allowed("订单行81退两件", 81, 2)
        self.allowed("改成四件", 81, 4)
        self.allowed("恢复最初的数量", 81, 2)

    def test_wrong_initial(self):
        self.allowed("订单行81退两件", 81, 2)
        self.allowed("改成四件", 81, 4)
        self.blocked("恢复最初的数量", preview(81, 4))

    def test_restore_other_product(self):
        self.allowed("订单行81退两件", 81, 2)
        self.allowed("改退订单行82三件", 82, 3)
        self.blocked("恢复最初的数量", preview(82, 2))

    def test_restore_after_cancel(self):
        pid = self.allowed("订单行81退两件", 81, 2)
        self.action(pid, "cancel", "c")
        self.blocked("恢复最初的数量", preview(81, 2))

    def test_restore_expired(self):
        self.allowed("订单行81退两件", 81, 2)
        self.now += timedelta(minutes=32)
        self.blocked("恢复最初的数量", preview(81, 2))

    def test_unverified_first_amount(self):
        self.blocked("订单行81退两件", preview(81, 1))
        self.allowed("订单行81退三件", 81, 3)
        self.blocked("恢复最初的数量", preview(81, 2))

    def test_unverified_attribute(self):
        self.compare()
        self.blocked("摸起来更软的那条", preview(82, 2))
        self.allowed("明确退订单行82，两件", 82, 2)

    def test_explicit_new_amount_with_correction(self):
        self.send("订单901订单行82退两件", reply="冲突")
        self.blocked("按行号退三件", preview(82, 2))

    def test_wrong_date_attempt(self):
        self.compare()
        self.blocked("选签收更早的，退三件", preview(82, 2))

    def test_decline_overrides_previous_request(self):
        self.allowed("订单行81退两件", 81, 2)
        self.blocked("订单行81不退货了", preview(81, 2))
        self.blocked("订单行81两件", preview(81, 2))

    def test_conflicting_restore(self):
        self.allowed("订单行81退两件", 81, 2)
        self.blocked("恢复最初的数量，但只退一件", preview(81, 2))

    def test_cross_session_restore(self):
        self.allowed("订单行81退两件", 81, 2)
        sid = self.service.create("local")["session_id"]
        self.model.steps = iter([preview(81, 2), {"text": "已生成预览"}])
        result = self.service.message(sid, "local", "k", "恢复最初的数量", 0, "trace")
        self.assertIsNone(result["preview"])
        self.assertEqual(self.writes(), (0, 0, 2))

    def test_wrong_keep_quantity_without_scope(self):
        self.blocked("订单行81保留两件，其余退掉", preview(81, 4))

    def test_unrelated_reference(self):
        self.compare()
        self.blocked("和紫色抱枕同一订单的", preview(82, 2))

    def test_never_take_price_or_permissions_as_intent(self):
        for text in ("只问一下退货流程", "退货要多少钱", "想知道退货条件", "是否支持退货", "怎么申请退货",
                     "退两件，暂时不要办", "先不操作，退2件", "退两件，先不要给我生成预览"):
            with self.subTest(text=text):
                self.blocked("订单行81，" + text, preview(81, 2))

    def test_withdraw_without_tool(self):
        old = self.allowed("订单行81退两件", 81, 2)
        self.send("不需要退货了", reply="好的")
        with self.assertRaises(ServiceError):
            self.action(old)
        self.blocked("订单行81两件", preview(81, 2))

    def test_expiry_breaks_quantity_history(self):
        self.allowed("订单行81退两件", 81, 2)
        self.now += timedelta(minutes=31)
        self.allowed("订单行81退三件", 81, 3)
        self.blocked("恢复最初的数量", preview(81, 2))

    def test_cancellation_breaks_quantity_history(self):
        old = self.allowed("订单行81退两件", 81, 2)
        self.action(old, "cancel", "c")
        self.allowed("订单行81退三件", 81, 3)
        self.blocked("恢复最初的数量", preview(81, 2))

    def test_change_between_choice_and_publish(self):
        self.compare()
        def steps():
            yield preview(82, 2)
            self.sql("UPDATE order_lines SET days_since_delivery=8")
            yield {"text": "预览完成"}
        self.model.steps = steps()
        with self.assertRaises(ServiceError) as error:
            self.service.message(self.sid, "local", "race", "收货早的", 1, "trace")
        self.assertEqual(error.exception.code, "PLAN_CHANGED")
        self.assertEqual(self.sql("SELECT * FROM previews"), [])
        self.assertEqual(self.writes(), (0, 0, 2))

    def test_unconfirmed_implicit_description_then_exact(self):
        self.send("我想退两件毛毯", reply="退哪款？")
        self.blocked("更暖和的那一款", preview(82, 2))
        self.allowed("退订单行82两件", 82, 2)

    def test_retained_quantity_not_selected_quantity(self):
        self.allowed("订单行81退两件", 81, 2)
        self.blocked("能退的留三件，剩下退掉", preview(81, 2))

    def test_delivery_time_is_not_order_time(self):
        self.compare()
        self.blocked("最早下单的", preview(82, 2))
