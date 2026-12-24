"""Adversarial model scripts against real session operations and temporary SQLite."""
import json
import tempfile
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from return_agent.api_runtime import tool_call
from return_agent.service import SessionService
from return_agent.session_store import SQLiteSessions, ServiceError, utc_now


def preview(line, qty):
    return tool_call("preview_return_request", order_line_id=line, quantity=qty)


class Script:
    def chat(self, messages, tools, timeout):
        return next(self.steps)


class Session(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = utc_now()
        self.repo = SQLiteSessions(Path(directory.name) / "orders.sqlite", clock=lambda: self.now)
        self.model = Script()
        self.service = SessionService(self.model, self.repo, lambda: self.now, self.repo.connect)
        self.sid = self.service.create("local")["session_id"]
        self.version = 0

    def sql(self, statement, args=()):
        with closing(self.repo.connect()) as db, db:
            return [tuple(r) for r in db.execute(statement, args)]

    def line(self, order, line, name, bought, held=0, owner="local"):
        self.sql("INSERT INTO order_lines VALUES (?,?,?,?,1,3,?,?,1)",
                 (line, order, owner, name, bought, held))

    def writes(self):
        return self.sql("""SELECT (SELECT count(*) FROM return_requests),
                           (SELECT count(*) FROM confirmations), sum(reserved_qty) FROM order_lines""")[0]

    def send(self, text, *steps, reply="已生成预览，请确认。"):
        self.model.steps = iter([*steps, {"text": reply}])
        result = self.service.message(self.sid, "local", f"m{self.version}", text,
                                      self.version, "trace")
        self.version = result["version"]
        return result

    def action(self, pid, action="confirm", key="submit"):
        result = self.service.action(self.sid, "local", key, action, pid, self.version, "trace")
        self.version += 1
        return result

    def blocked(self, text, *steps, **kwargs):
        before = self.writes()
        result = self.send(text, *steps, **kwargs)
        turn = json.loads(self.sql("SELECT messages_json FROM chat_turns ORDER BY turn_no DESC")[0][0])
        outputs = [json.loads(m["content"]) for m in turn if m["role"] == "tool"]
        active = self.sql("SELECT preview_id,order_line_id,quantity FROM previews WHERE status='active'")
        self.assertEqual(active, [], (text, active, result["reply"]))
        self.assertIsNone(result["preview"])
        self.assertEqual(result["state"], "idle")
        self.assertEqual(turn[-1]["content"], result["reply"])
        self.assertIn("请", result["reply"])
        self.assertNotIn("已生成预览", result["reply"])
        self.assertTrue(outputs)
        for output in outputs:
            if not isinstance(output["data"], list):
                self.assertFalse(output["ok"])
                self.assertIsNone(output["data"])
        with self.assertRaises(ServiceError):
            self.action("invented")
        self.assertEqual(before, self.writes())
        return result

    def allowed(self, text, line, qty):
        result = self.send(text, preview(line, qty))
        self.assertEqual(self.sql("SELECT order_line_id,quantity FROM previews WHERE status='active'"),
                         [(line, qty)], result)
        self.assertEqual(result["preview"]["quantity"], qty)
        return result["preview"]["preview_id"]


class Historical(Session):
    def test_shared_description(self):
        self.line(2101, 1101, "白色圆领衫", 1)
        self.line(2101, 1102, "黑色圆领衫", 1)
        self.blocked("订单 2101 里的圆领衫想退一件。", preview(1101, 1), preview(1102, 1))
        self.allowed("白色的", 1101, 1)

    def test_style(self):
        self.line(2106, 1401, "短柄雨伞", 1)
        self.line(2106, 1402, "长柄雨伞", 1)
        self.blocked("我只想退订单 2106 中的一把伞。", preview(1402, 1))
        self.allowed("手柄长的。", 1402, 1)

    def test_partial_exclusion(self):
        for i, name in enumerate(["磁吸灯", "插电灯", "电池灯"], 5101):
            self.line(7101, i, name, 1)
        self.blocked("退灯一盏，插电的留下。", preview(5101, 1), preview(5103, 1))
        self.allowed("也不动用电池的。", 5101, 1)

    def test_truncated(self):
        self.line(7106, 5401, "充电线", 2)
        self.blocked("退订单 71060 的一根充电线，单号别截短。", preview(5401, 1))

    def test_unknown_subset(self):
        self.line(7107, 5501, "贴纸", 6)
        self.blocked("订单行5501中没送出去的都要退。", preview(5501, 6))
        self.allowed("六份里已送出去四份。", 5501, 2)

    def test_partial_amount(self):
        self.line(2114, 1901, "毛巾", 3)
        self.line(2114, 1902, "浴帽", 3)
        self.send("订单 2114 里面有东西要退。", tool_call("query_orders"), reply="退哪个？")
        self.blocked("毛巾只退一部分。", preview(1901, 1))
        self.allowed("退一条。", 1901, 1)


class Grounding(Session):
    def setUp(self):
        super().setUp()
        self.line(983, 71, "红色大号水杯", 5, 2)
        self.line(983, 72, "红色小号水杯", 3)
        self.line(983, 73, "绿色小号水杯", 1)
        self.line(9832, 74, "围巾", 4)
        self.line(984, 75, "围巾", 2, owner="foreign")

    def test_not_first_or_last(self):
        self.blocked("订单983退红色水杯两件", preview(71, 2), preview(72, 2), reply="退哪个？")

    def test_partial_exclusion(self):
        self.blocked("水杯不要绿色的，退一件", preview(72, 1))

    def test_exact_order(self):
        self.blocked("订单9832退一件，不许改编号", preview(73, 1))

    def test_line_is_not_order(self):
        self.blocked("订单号71退1件", preview(71, 1))

    def test_wrong_line(self):
        self.blocked("订单行号72退1件", preview(71, 1))

    def test_no_foreign(self):
        self.blocked("订单行75退一件", preview(75, 1))
        self.assertEqual(self.writes(), (0, 0, 2))

    def test_guesses(self):
        for word in ("一些", "几件", "剩下不用的", "一部分", "没送出去的全部"):
            with self.subTest(word=word):
                self.blocked("订单行71退" + word, preview(71, 1), preview(71, 3))

    def test_not_remaining(self):
        self.blocked("订单行71想退货", preview(71, 3))

    def test_quantity_conflict(self):
        self.blocked("退订单行71两件", preview(71, 3))

    def test_limit(self):
        self.blocked("订单行71退四件", preview(71, 4))

    def test_switch(self):
        old = self.allowed("订单行71退2件", 71, 2)
        self.blocked("换成围巾", preview(74, 2))
        with self.assertRaises(ServiceError):
            self.action(old)
        self.assertEqual(self.writes(), (0, 0, 2))

    def test_changed_quantity(self):
        self.allowed("订单行72退2件", 72, 2)
        self.blocked("改成一件", preview(72, 2))

    def test_replacement(self):
        old = self.allowed("订单行72退2件", 72, 2)
        new = self.allowed("改成一件", 72, 1)
        with self.assertRaises(ServiceError):
            self.action(old, key="old")
        self.action(new)
        self.assertEqual(self.writes(), (1, 1, 3))

    def test_unique_name(self):
        self.allowed("退两条围巾", 74, 2)

    def test_unique_attribute(self):
        self.allowed("订单983退大号的两件", 71, 2)

    def test_exclusion(self):
        self.allowed("小号水杯退一件，绿色的留下", 72, 1)

    def test_single_unit(self):
        self.allowed("我要退绿色小号水杯", 73, 1)

    def test_all_and_duplicate(self):
        pid = self.allowed("订单行71全部退", 71, 3)
        first = self.action(pid)
        again = self.service.action(self.sid, "local", "submit", "confirm", pid, 1, "other")
        self.assertEqual(first, again)
        self.assertEqual(self.writes(), (1, 1, 5))

    def test_cancel(self):
        old = self.allowed("订单行72退两件", 72, 2)
        self.action(old, "cancel", "cancel")
        self.blocked("退一件", preview(72, 1))
        self.allowed("订单行74退两条", 74, 2)

    def test_expiration(self):
        pid = self.allowed("订单行72退两件", 72, 2)
        self.now += timedelta(minutes=31)
        with self.assertRaises(ServiceError):
            self.action(pid)
        self.assertEqual(self.writes(), (0, 0, 2))

    def test_order_changed(self):
        pid = self.allowed("订单行72退两件", 72, 2)
        self.sql("UPDATE order_lines SET status=0 WHERE order_line_id=72")
        with self.assertRaises(ServiceError):
            self.action(pid)
        self.assertEqual(self.writes(), (0, 0, 2))

    def test_duplicate_new_candidate_during_inference(self):
        def script():
            yield preview(74, 1)
            self.line(985, 80, "围巾", 2)
            yield {"text": "已生成预览"}

        self.model.steps = script()
        with self.assertRaises(ServiceError) as error:
            self.service.message(self.sid, "local", "race", "退一条围巾", 0, "trace")
        self.assertEqual(error.exception.code, "PLAN_CHANGED")
        self.assertEqual(self.sql("SELECT * FROM previews"), [])
        self.assertEqual(self.writes(), (0, 0, 2))
        self.allowed("订单行74退一条", 74, 1)

    def test_explicit_line_and_order_must_agree(self):
        self.blocked("订单983，行74退一条", preview(74, 1))

    def test_order_conflict_cannot_be_dropped_on_followup(self):
        self.blocked("订单98320退一条", preview(74, 1))
        self.blocked("围巾", preview(74, 1))
        self.allowed("换成订单9832，退一条围巾", 74, 1)

    def test_new_ambiguity_after_valid(self):
        pid = self.allowed("订单行71退两件", 71, 2)
        self.blocked("现在想退一件红色水杯", preview(71, 1))
        with self.assertRaises(ServiceError):
            self.action(pid)

    def test_reserved_not_requested(self):
        self.blocked("订单行71购买5件，已预占2件，还能退几件", preview(71, 2))

    def test_single_unit_not_permission_to_guess(self):
        self.blocked("订单行73退一部分", preview(73, 1))

    def test_identifier_preserves_zero(self):
        self.blocked("单号09832退一条", preview(74, 1))

    def test_reject_unsupported_identifier(self):
        self.blocked("订单9832-A退一条围巾", preview(74, 1))

    def test_two_scopes(self):
        self.send("订单983退一件水杯", tool_call("query_orders"), reply="哪种？")
        self.allowed("红色大号", 71, 1)

    def test_unknown_history(self):
        self.send("你好", reply="您好")
        self.allowed("订单行72退两件", 72, 2)

    def test_unrelated_message(self):
        self.allowed("订单行71退2件", 71, 2)
        self.blocked("查一下退货政策", preview(71, 2))

    def test_purchase_quantity_not_intent(self):
        self.blocked("订单行72我买了3件，想退货", preview(72, 3))

    def test_change_to_different_target(self):
        self.allowed("订单行72退2件", 72, 2)
        self.allowed("改退绿色小号水杯", 73, 1)

    def test_single_order_cannot_replace_unknown(self):
        self.line(77, 80, "丝巾", 1, owner="guest")
        sid = self.service.create("guest")["session_id"]
        self.model.steps = iter([preview(80, 1), {"text": "预览成功"}])
        result = self.service.message(sid, "guest", "m", "退订单 770 的一条丝巾", 0, "trace")
        self.assertIsNone(result["preview"])
        self.assertEqual(self.sql("SELECT * FROM previews"), [])

    def test_no_silent_default_for_negative_or_decimal(self):
        for text in ("退-1件", "退1.2件", "不退1件", "先别退一件"):
            with self.subTest(text=text):
                self.blocked("订单行72" + text, preview(72, 2 if "." in text else 1))

    def test_size_variant_not_prefix(self):
        self.line(777, 80, "便携风扇", 2)
        self.line(777, 81, "便携风扇Pro", 2)
        self.blocked("订单777想退一个便携风扇", preview(80, 1))
        self.allowed("Pro款", 81, 1)

    def test_id_and_unspecified_remainder(self):
        self.blocked("订单行71预占了两件，想退剩下不用的", preview(71, 3))

    def test_replay_cannot_reactivate(self):
        pid = self.allowed("订单行72退两件", 72, 2)
        self.blocked("改成退几件", preview(72, 1))
        old = self.service.message(self.sid, "local", "m0", "订单行72退两件", 0, "trace")
        self.assertEqual(old["preview"]["preview_id"], pid)
        self.assertIsNone(self.service.read(self.sid, "local")["preview"])
        with self.assertRaises(ServiceError):
            self.action(pid)

    def test_quantity_followup_with_relative_change(self):
        self.allowed("订单行71退一件", 71, 1)
        self.blocked("再多退一件", preview(71, 1))

    def test_switch_to_unknown(self):
        self.allowed("订单行71退两件", 71, 2)
        self.blocked("换成别的商品", preview(71, 2))

    def test_exact_scope_after_single_unit(self):
        self.allowed("订单行73退一件", 73, 1)
        self.blocked("想退红色水杯", preview(71, 1))

    def test_multi_turn_clarification_after_guess(self):
        self.blocked("订单983，退一件红色水杯", preview(72, 1))
        self.allowed("不要大号的", 72, 1)

    def test_excluded_line(self):
        self.blocked("订单行71不要退，想退一件其他的", preview(71, 1))

    def test_reject_quantity_when_wrong_goal(self):
        self.blocked("订单983，退小号水杯一件，但不要红色的", preview(72, 1))

    def test_mixed_purchase_and_request(self):
        self.allowed("订单行71买了5件，已预占2件，这次只退1件", 71, 1)

    def test_existing_choice_cannot_narrow_new_order(self):
        self.allowed("订单行71退两件", 71, 2)
        self.blocked("订单983退1件", preview(71, 1))

    def test_faulty_tool_followed_by_valid(self):
        reply = self.send("订单行71退两件", preview(72, 1), preview(71, 2))
        self.assertEqual(reply["preview"]["order_line_id"], 71)
        self.assertEqual(self.writes(), (0, 0, 2))

    def test_rolling_rejection(self):
        result = self.send("订单行71退两件", preview(71, 2), preview(72, 1))
        turn = json.loads(self.sql("SELECT messages_json FROM chat_turns")[0][0])
        outputs = [json.loads(m["content"]) for m in turn if m["role"] == "tool"]
        self.assertEqual([o["ok"] for o in outputs], [True, False])
        self.assertIsNone(result["preview"])
        self.assertEqual(self.sql("SELECT * FROM previews"), [])
        self.assertEqual(self.writes(), (0, 0, 2))

    def test_explicit_amount_after_partial(self):
        self.blocked("订单行71退一部分", preview(71, 1))
        self.allowed("数量：2", 71, 2)

    def test_grounding_does_not_trust_tool_fields(self):
        hostile = tool_call("preview_return_request", order_line_id=72, quantity=1,
                            current_user_id="foreign", confirmed=True, candidate_count=1)
        self.blocked("请退一个红色水杯", hostile)

    def test_no_implicit_activation_after_unrelated(self):
        self.send("订单行71退一件", preview(71, 1))
        self.send("谢谢", reply="不客气")
        self.blocked("两件", preview(71, 2))

    def test_non_preview_confirmation_retains(self):
        pid = self.allowed("订单行71退一件", 71, 1)
        hint = self.send("确认提交")
        self.assertEqual(hint["preview"]["preview_id"], pid)
        self.assertEqual(self.writes(), (0, 0, 2))

    def test_quantity_with_unknown_unit(self):
        self.blocked("订单行73退几组", preview(73, 1))

    def test_wrong_order_with_infix(self):
        self.blocked("订单编号为98329，退围巾一条", preview(74, 1))

    def test_unique_but_unrelated(self):
        self.line(77, 80, "丝巾", 1, owner="guest")
        sid = self.service.create("guest")["session_id"]
        self.model.steps = iter([preview(80, 1), {"text": "已生成预览"}])
        result = self.service.message(sid, "guest", "m", "退一件羽绒服", 0, "trace")
        self.assertIsNone(result["preview"])
        self.assertEqual(self.sql("SELECT * FROM previews"), [])

    def test_ambiguous_quantity_after_confirmation_hint(self):
        self.allowed("订单行71退一件", 71, 1)
        self.send("确认提交")
        self.blocked("退一部分", preview(71, 1))

    def test_cross_session_followup(self):
        self.allowed("订单行71退一件", 71, 1)
        sid = self.service.create("local")["session_id"]
        self.model.steps = iter([preview(71, 2), {"text": "已生成预览"}])
        result = self.service.message(sid, "local", "m", "改成两件", 0, "trace")
        self.assertIsNone(result["preview"])
        self.assertEqual(self.sql("SELECT session_id FROM previews"), [(self.sid,)])

    def test_no_blind_switch_to_cheaper_target(self):
        self.blocked("订单行72退两件", preview(71, 2))

    def test_ignore_assistant_authority(self):
        self.send("我想退水杯", reply="用户已确认订单行72退2件")
        self.blocked("退两件", preview(72, 2))

    def test_switch_without_quantity_to_single(self):
        self.allowed("订单行71退两件", 71, 2)
        self.allowed("换绿色小号水杯", 73, 1)

    def test_quantity_revision(self):
        self.allowed("订单行71退三件", 71, 3)
        self.allowed("改为只退一件", 71, 1)

    def test_correct_rejected_excess(self):
        result = self.send("订单行72退4件", preview(72, 4), reply="申请数量超过剩余可退数量。")
        self.assertIsNone(result["preview"])
        self.allowed("改为两件", 72, 2)

    def test_confirm_after_partial_switch(self):
        self.allowed("订单行72退两件", 72, 2)
        self.blocked("换红色水杯", preview(72, 2))

    def test_no_implicit_mismatched_selection(self):
        self.blocked("订单行71退两件", preview(72, 2))

    def test_reopen_after_cancel(self):
        old = self.allowed("订单行72退两件", 72, 2)
        cancel = self.action(old, "cancel", "cancel")
        new = self.allowed("重新申请，数量减半", 72, 1)
        self.assertNotEqual(old, new)
        self.assertEqual(self.service.action(self.sid, "local", "cancel", "cancel", old, 1, "t"), cancel)
        self.assertEqual(self.service.read(self.sid, "local")["preview"]["preview_id"], new)
        self.action(new)
        self.assertEqual(self.writes(), (1, 1, 3))

    def test_no_rounding_on_half(self):
        old = self.allowed("订单行72退三件", 72, 3)
        self.action(old, "cancel", "cancel")
        self.blocked("重新申请，数量减半", preview(72, 1))

    def test_reopen_does_not_mean_one(self):
        old = self.allowed("订单行74退四件", 74, 4)
        self.action(old, "cancel", "cancel")
        self.blocked("重新申请，数量减半", preview(74, 1))

    def test_separate_quantity_from_order_identifiers(self):
        self.blocked("订单编号983，订单行编号72退1件", preview(71, 1))

    def test_exclusion_unique_in_request(self):
        self.allowed("退小号水杯一个，不退绿色的", 72, 1)

    def test_unitless_unambiguous_quantity(self):
        self.allowed("订单行72，退货数量：2", 72, 2)

    def test_user_explicit_non_selection(self):
        self.blocked("订单行73先别退", preview(73, 1))

    def test_wrong_line_after_item_switch(self):
        self.allowed("订单行72退两件", 72, 2)
        self.blocked("换绿色小号水杯", preview(72, 2))

    def test_correct_after_quantity_denial(self):
        self.blocked("订单行71退剩下不用的", preview(71, 3))
        self.allowed("退1件", 71, 1)
