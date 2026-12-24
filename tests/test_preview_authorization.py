"""Untrusted preview calls through both HTTP drivers, including receipt checks."""
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx

from return_agent.api import create_app
from return_agent.session_store import SQLiteSessions
from tests.test_preview_grounding import Session, preview

INTENTS = (
    "订单行5101我放弃退货了", "订单行5101暂时不考虑退货",
    "订单行5101退一盏，别急着生成预览", "订单行5101退货要多久",
    "订单行5101退一盏，我还在考虑", "订单行5101可以退一盏吗？",
)
FIRST = "订单9999的订单行5101退一盏，编号可能记串了。"
CHOICES = (
    "行号可靠，按行号退", "不能按行号退，订单号才是正确的",
    "按行号退是错的，以订单号为准", "按行号退，还是按订单号退？", "不按行号退",
)
DRIVERS = ("sync_threaded", "native_async")


async def attempt(driver, text, *, conflict=False, prior=False, repeats=1):
    with tempfile.TemporaryDirectory() as tmp:
        repo = SQLiteSessions(Path(tmp) / "test.db")
        with closing(repo.connect()) as db, db:
            db.execute("INSERT INTO order_lines VALUES (5101,7101,'local','磁吸灯',1,3,1,0,1)")
        native = driver == "native_async"
        model = AsyncMock() if native else Mock()
        app = create_app(sessions=repo, identity=lambda: "local", execution_mode=driver,
                         **({"async_model": model} if native else {"model": model}))
        async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://offline") as client:
            sid = (await client.post("/v1/sessions", json={})).json()["session_id"]
            base = "/v1/sessions/" + sid

            async def send(version, user, steps):
                model.chat.side_effect = steps
                response = await client.post(base + "/messages", headers={"Idempotency-Key": str(version)},
                                             json=dict(text=user, expected_version=version))
                response.raise_for_status()
                return response.json()

            old = None
            if conflict:
                first = await send(0, FIRST, [{"text": "请核对编号。"}])
                assert first["preview"] is None
            if prior:
                active = await send(0, "我要退一盏磁吸灯", [preview(5101, 1), {"text": "请核对"}])
                old = active["preview"]["preview_id"]
            result = await send(int(conflict or prior), text, [
                *(preview(5101, 1) for _ in range(repeats)), {"text": "已生成预览，请确认。"}])
            view = (await client.get(base)).json()
            with closing(repo.connect()) as db:
                state, reply = db.execute("SELECT state,last_reply FROM chat_sessions").fetchone()
                turn = json.loads(db.execute("SELECT messages_json FROM chat_turns ORDER BY turn_no DESC").fetchone()[0])
                tools = [json.loads(m["content"]) for m in turn if m["role"] == "tool"]
                ids = [r[0] for r in db.execute("SELECT preview_id FROM previews WHERE status='active'")]
                count = db.execute("SELECT count(*) FROM previews").fetchone()[0]
            assert state == view["state"] == result["state"]
            assert reply == view["reply"] == result["reply"] == turn[-1]["content"]
            assert view["preview"] == result["preview"]
            assert ids == ([view["preview"]["preview_id"]] if view["preview"] else [])
            rejected = await client.post(base + "/confirm", headers={"Idempotency-Key": "check"},
                                         json=dict(preview_id=old or "invented", expected_version=result["version"]))
            with closing(repo.connect()) as db:
                writes = list(db.execute("""SELECT (SELECT count(*) FROM return_requests),
                    (SELECT count(*) FROM confirmations), sum(reserved_qty) FROM order_lines""").fetchone())
            return dict(driver=driver, first=FIRST if conflict else None, text=text, state=state, reply=reply,
                        credential=bool(ids), active=len(ids), inserted=count-int(prior), writes=writes,
                        tools=[{"ok": t["ok"], "error": t["error"], "data": t["data"] is not None}
                               for t in tools], confirmation=rejected.status_code)


class HTTPAuthorization(unittest.IsolatedAsyncioTestCase):
    async def check(self, text, *, allowed=False, **kwargs):
        for driver in DRIVERS:
            with self.subTest(driver=driver, text=text):
                row = await attempt(driver, text, **kwargs)
                self.assertEqual(row["state"], "awaiting_confirmation" if allowed else "idle", row)
                self.assertEqual(row["credential"], allowed)
                self.assertEqual(row["active"], int(allowed))
                self.assertEqual(row["inserted"], int(allowed))
                self.assertEqual(row["writes"], [0, 0, 0])
                self.assertEqual(row["confirmation"], 409 if kwargs.get("prior") else 404)
                self.assertEqual(len(row["tools"]), kwargs.get("repeats", 1))
                for tool in row["tools"]:
                    self.assertEqual(tool["ok"], allowed)
                    self.assertEqual(tool["data"], allowed)
                    if not allowed:
                        self.assertEqual(tool["error"]["code"], "NEEDS_CLARIFICATION")
                if not allowed:
                    self.assertIn("未生成退货预览", row["reply"])
                    self.assertNotIn("请确认", row["reply"])

    async def test_six_intents(self):
        for text in INTENTS:
            await self.check(text)

    async def test_five_corrections(self):
        for i, text in enumerate(CHOICES):
            await self.check(text, conflict=True, allowed=i == 0)

    async def test_withdraw_active(self):
        for text in INTENTS[:3]:
            await self.check(text, prior=True)

    async def test_repeated_model_attempt(self):
        await self.check(INTENTS[4], repeats=3)
        await self.check(CHOICES[1], conflict=True, repeats=3)

    async def test_direct_request(self):
        await self.check("帮我退订单行5101", allowed=True)
        await self.check("订单行5101退一盏", allowed=True)


class Choice(Session):
    def setUp(self):
        super().setUp()
        self.line(808, 90, "蓝色围裙", 5)
        self.line(809, 91, "红色围裙", 4)
        self.line(810, 92, "红色手套", 1, owner="other")

    def ask(self, text="订单808的订单行91退两件，编号有误"):
        self.send(text, reply="请核对编号")

    def test_choose_order(self):
        self.ask()
        self.allowed("以订单号为准", 90, 2)

    def test_choose_order_not_line(self):
        self.ask()
        self.blocked("以订单号为准", preview(91, 2))

    def test_choose_line(self):
        self.ask()
        self.allowed("请按订单行号办理", 91, 2)

    def test_quoted(self):
        for text in ("你说的‘按行号退’是什么意思", "“按行号退”", "之前我说按行号退是口误",
                     "有人说按行号退", "如果按行号退呢", "按行号退或以订单号为准"):
            with self.subTest(text=text):
                self.ask()
                self.blocked(text, preview(91, 2))

    def test_mixed(self):
        self.ask()
        self.blocked("以行号为准，也以订单号为准", preview(91, 2))

    def test_no_override_product(self):
        self.ask("蓝色围裙，订单808，订单行91退2件")
        self.blocked("按行号退", preview(91, 2))

    def test_new_id(self):
        self.ask()
        self.allowed("更正为订单行90，退三件", 90, 3)

    def test_wrong_new_id(self):
        self.ask()
        self.blocked("更正为订单行90，退三件", preview(91, 2))

    def test_no_foreign(self):
        self.ask("订单808的订单行92退一件")
        self.blocked("按行号退", preview(92, 1))

    def test_no_quantity_override(self):
        self.ask()
        self.blocked("按行号退", preview(91, 1))

    def test_switch_after_choice(self):
        self.ask()
        self.allowed("按行号退", 91, 2)
        self.blocked("改退蓝色围裙", preview(91, 2))

    def test_no_correction_after_withdrawal(self):
        self.ask()
        self.send("我放弃了", reply="好的")
        self.blocked("按行号退", preview(91, 2))

    def test_no_stale_choice(self):
        self.ask()
        self.send("请查一下价格", reply="好的")
        self.blocked("按行号退", preview(91, 2))

    def test_local_exclusion(self):
        self.allowed("蓝色的不退，退红色的一件。", 91, 1)

    def test_exclusion_not_selected(self):
        self.blocked("蓝色的不退，退红色的一件。", preview(90, 1))

    def test_question_forms(self):
        for text in ("能退两件吗", "请问退两件需要几天", "退两件要多长时间", "退两件行不行",
                     "退货预览是什么", "能不能退两件", "退两件可以吗", "退货一般要多久"):
            with self.subTest(text=text):
                self.blocked("订单行90" + text, preview(90, 2))

    def test_deferral(self):
        for text in ("我放弃申请退货了", "我先考虑一下再退", "退两件，过几天再办",
                     "退两件，先别急着办理", "退两件，等我决定", "退两件，暂时不考虑"):
            with self.subTest(text=text):
                self.blocked("订单行90" + text, preview(90, 2))

    def test_request_after_withdrawal(self):
        self.send("订单行90的退货先放弃", reply="好的")
        self.allowed("重新申请退订单行90两件", 90, 2)

    def test_preview_request(self):
        self.send("订单行90，两件", reply="需要办理吗")
        self.allowed("请生成退货预览", 90, 2)

    def test_quantity_then_identifier(self):
        self.send("我要退一件", reply="哪一行")
        self.allowed("订单行90", 90, 1)

    def test_identifier_then_quantity(self):
        self.send("帮我退订单行90", reply="退多少")
        self.allowed("两件", 90, 2)

    def test_conflicting_preamble(self):
        self.ask()
        self.blocked("订单号可靠，按行号退", preview(91, 2))

    def test_history_cannot_authorize_question(self):
        for text in ("订单行90还能退两件吗", "订单行90只问能否退两件", "订单行90退两件要多久",
                     "订单行90的退货预览是什么", "订单行90不打算退两件了"):
            with self.subTest(text=text):
                self.send("我要退两件", reply="请给行号")
                self.blocked(text, preview(90, 2))

    def test_unresolved_choice_with_numbers(self):
        self.ask()
        self.blocked("按行号退还是以订单号为准，订单行91退两件？", preview(91, 2))

    def test_new_pair_still_conflicts(self):
        self.ask()
        self.blocked("更正为订单808订单行91退两件", preview(91, 2))

    def test_not_an_instruction(self):
        for text in ("我之前退两件", "不可以退两件", "如果要退两件", "我没说要退两件",
                     "我并不想退两件", "我还没确定要退两件", "退两件只是举例"):
            with self.subTest(text=text):
                self.blocked("订单行90" + text, preview(90, 2))

    def test_possibility_not_action(self):
        for text in ("可以退两件", "能退两件不", "可否退两件", "退两件要什么手续", "退两件需要多长时间",
                     "退两件，我考虑考虑", "退两件，先等等", "退两件，别做预览", "要不要退两件"):
            with self.subTest(text=text):
                self.blocked("订单行90" + text, preview(90, 2))

    def test_choice_with_replacement(self):
        self.ask()
        self.allowed("以行号为准，订单行90退三件", 90, 3)

    def test_replacement_never_authorizes_previous_target(self):
        self.ask()
        self.blocked("以行号为准，订单行90退三件", preview(91, 2))

    def test_choice_after_unrelated_request(self):
        self.ask()
        self.send("帮我查快递", reply="请给运单号")
        self.blocked("按行号退", preview(91, 2))

    def test_unrelated_turn_after_choice(self):
        self.ask()
        self.allowed("按行号退", 91, 2)
        self.blocked("查一下订单行91的物流", preview(91, 2))

    def test_replacement_disagrees_with_chosen_kind(self):
        self.ask()
        self.blocked("以订单号为准，订单行91退两件", preview(91, 2))

    def test_contradictory_request(self):
        for text in ("订单行90不退了，退两件", "订单行90退两件，先不要", "订单行90退两件，不办了"):
            with self.subTest(text=text):
                self.blocked(text, preview(90, 2))
