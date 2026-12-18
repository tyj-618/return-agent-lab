import asyncio
import sqlite3
import threading
from datetime import timedelta
from unittest.mock import patch

from return_agent import tools
from tests.test_persistence import SessionFixture


class ActionTests(SessionFixture):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.first = (await self.send(self.a)).json()
        self.pid = self.first["preview"]["preview_id"]

    async def act(self, action="confirm", key="go", version=1, pid=None, sid=None,
                  client=None, **extra):
        return await (client or self.a).post(
            f"/v1/sessions/{sid or self.sid}/{action}",
            headers={} if key is None else {"Idempotency-Key": key},
            json={"preview_id": self.pid if pid is None else pid,
                  "expected_version": version, **extra})

    def error(self, result, code, status=409):
        self.assertEqual((result.status_code, result.json().get("code")), (status, code))
        self.assertEqual(result.json()["retryable"], status == 503)

    def assert_writes(self, count, initial=0):
        self.assertEqual(self.sql("SELECT count(*) FROM confirmations"), [(count,)])
        self.assertEqual(self.sql("SELECT count(*) FROM return_requests"), [(2 + count,)])
        self.assertEqual(self.sql("SELECT reserved_qty FROM order_lines WHERE order_line_id=101"),
                         [(initial + count,)])
        self.assertEqual(self.sql("SELECT count(*) FROM previews WHERE status='consumed'"), [(count,)])
        self.assertEqual(self.sql("PRAGMA foreign_key_check"), [])

    async def test_confirm_restart_and_lost_response(self):
        b = await self.restart()
        result = await self.act(client=b)
        self.assertEqual(result.status_code, 200)
        data = result.json()
        self.assertEqual((data["request_id"], data["state"], data["status"], data["version"],
                          data["preview_id"]), (9003, "submitted", "created", 2, self.pid))
        self.assertIn("9003", data["reply"])
        await b.aclose()
        c = self.app()
        self.assertEqual((await self.act(client=c)).json(), data)
        self.error(await self.act(client=c, key="again", version=2), "PREVIEW_CONSUMED")
        self.error(await self.act("cancel", "undo", 2, client=c), "PREVIEW_CONSUMED")
        view = await self.read(c)
        self.assertEqual(view, dict(session_id=self.sid, version=2, state="submitted",
                                    preview=None, reply=data["reply"], request_id=9003))
        self.assertEqual(self.sql("""SELECT p.status,c.status,r.request_id FROM previews p
            JOIN confirmations c USING(confirmation_id) JOIN return_requests r USING(confirmation_id)
            WHERE c.request_id=r.request_id AND c.user_id=p.owner_id AND p.quantity=c.quantity
              AND p.order_line_id=c.order_line_id AND p.policy_version=c.policy_version
              AND p.plan_hash=c.plan_hash AND p.expires_at=c.expires_at"""),
                         [("consumed", "used", 9003)])
        self.assertEqual(len(self.model.calls), 3)
        self.assertEqual(len(self.turns()), 2)
        self.assert_writes(1)

    async def test_cancel_and_replay(self):
        data = (await self.act("cancel")).json()
        self.assertEqual((data["status"], data["state"], data["version"]), ("cancelled", "cancelled", 2))
        self.assertEqual((await self.act("cancel", client=self.app())).json(), data)
        for action in ("cancel", "confirm"):
            self.error(await self.act(action, action, 2), "PREVIEW_CANCELLED")
        view = await self.read(self.a)
        self.assertEqual((view["state"], view["version"], view["reply"], view["preview"]),
                         ("cancelled", 2, data["reply"], None))
        self.assertEqual(self.sql("SELECT status,confirmation_id FROM previews"), [("cancelled", None)])
        self.assertEqual((await self.send(self.a)).json(), self.first)
        self.assertEqual(len(self.model.calls), 3)
        await self.send(self.a, "继续", "again", 2)
        self.assertEqual((await self.read(self.a))["state"], "idle")
        self.assertEqual((await self.act("cancel")).json(), data)
        self.assertEqual((await self.read(self.a))["version"], 3)
        self.assertEqual(self.business(), self.before)

    async def test_shared_keys_and_new_preview(self):
        self.error(await self.act(key="k"), "KEY_CONFLICT")
        self.error(await self.act(version=0), "VERSION_CONFLICT")
        original = (await self.act()).json()
        self.error(await self.act("cancel"), "KEY_CONFLICT")
        self.error(await self.act(pid="other"), "KEY_CONFLICT")
        self.error(await self.act(version=2), "KEY_CONFLICT")
        self.error(await self.send(self.a, key="go", version=2), "KEY_CONFLICT")
        second = (await self.send(self.a, key="new", version=2)).json()
        self.assertEqual(second["state"], "awaiting_confirmation")
        self.assertEqual((await self.act()).json(), original)
        view = await self.read(self.a)
        self.assertIsNone(view.get("request_id"))
        self.assertEqual(view["preview"], second["preview"])
        self.assertEqual(view["version"], 3)
        self.assertEqual(len(self.turns()), 3)
        self.assertEqual([m["role"] for m in self.turns()[1]], ["user", "assistant"])
        self.assertEqual(self.turns()[1][0]["name"], "confirm")
        self.assertEqual(self.model.calls[3][-3:-1], self.turns()[1])
        self.assert_writes(1)

    async def test_strict_body(self):
        for action in ("confirm", "cancel"):
            for args in ([{"version": x} for x in (True, "1", -1, 1.5)] +
                         [{"pid": x} for x in ("", "  ", 1)] + [{"key": None}, {"key": "  "}] +
                         [{k: "fake"} for k in ("owner_id", "current_user_id", "order_line_id",
                          "quantity", "product_name", "plan_hash", "policy_version", "confirmation_id")]):
                self.error(await self.act(action, **args), "INVALID_REQUEST", 422)
        self.assertEqual(self.business(), self.before)
        self.assertEqual(self.sql("SELECT version FROM chat_sessions"), [(1,)])

    async def test_owner_before_receipt(self):
        other = self.app("U002")
        sid = await self.create(self.a)
        foreign = await self.create(other)
        for action in ("confirm", "cancel"):
            self.error(await self.act(action, pid="bad"), "PREVIEW_NOT_FOUND", 404)
            self.error(await self.act(action, version=0, sid=sid), "PREVIEW_NOT_FOUND", 404)
            self.error(await self.act(action, version=0, sid=foreign, client=other), "PREVIEW_NOT_FOUND", 404)
        self.assertEqual(self.business(), self.before)
        await self.act()
        await self.read(other, status=404)
        self.error(await self.act(client=other), "SESSION_NOT_FOUND", 404)
        self.assert_writes(1)

    async def test_superseded(self):
        await self.send(self.a, key="next", version=1)
        self.error(await self.act(version=2), "PREVIEW_SUPERSEDED")
        self.assertEqual(self.sql("SELECT status FROM previews ORDER BY rowid"), [("superseded",), ("active",)])
        self.assertEqual(self.business(), self.before)

    async def rejected(self, code, action="confirm", status=409):
        business = self.business()
        first = await self.act(action)
        self.error(first, code, status)
        self.assertEqual(self.sql("SELECT status FROM operations WHERE op_key='go'"), [("rejected",)])
        view = await self.read(self.a)
        self.assertEqual((view["version"], view["state"], view["preview"]), (1, "idle", None))
        terminal = "expired" if status == 410 else "invalid"
        self.assertEqual(self.sql("SELECT status FROM previews"), [(terminal,)])
        self.error(await self.act(key="another"), "PREVIEW_" + terminal.upper(), status)
        self.assertEqual(len(self.turns()), 1)
        await self.send(self.a, "继续", "next", 1)
        retry = await self.act(action, client=self.app())
        self.assertEqual((retry.status_code, retry.json()), (status, first.json()))
        self.assertEqual(self.business(), business)

    async def test_exact_expiry(self):
        self.now += timedelta(minutes=30)
        await self.rejected("PREVIEW_EXPIRED", status=410)

    async def test_late_cancel(self):
        self.now += timedelta(minutes=31)
        await self.rejected("PREVIEW_EXPIRED", "cancel", 410)

    async def test_policy(self):
        with patch.object(tools, "POLICY_VERSION", "policy-v2"):
            await self.rejected("POLICY_CHANGED")

    async def test_revalidate(self):
        with patch("return_agent.validation.WINDOW_DAYS", 1):
            await self.rejected("WINDOW_EXPIRED")

    async def test_rename(self):
        self.sql("UPDATE order_lines SET product_name='红色外套' WHERE order_line_id=101")
        await self.rejected("PLAN_CHANGED")

    async def test_order_status(self):
        self.sql("UPDATE order_lines SET status=0 WHERE order_line_id=101")
        await self.rejected("PLAN_CHANGED")

    async def test_returnable(self):
        self.sql("UPDATE order_lines SET returnable=0 WHERE order_line_id=101")
        await self.rejected("PLAN_CHANGED")

    async def test_reserved(self):
        self.sql("UPDATE order_lines SET reserved_qty=1 WHERE order_line_id=101")
        await self.rejected("PLAN_CHANGED")

    async def test_rollback_and_retry(self):
        for point in ("AFTER INSERT ON confirmations", "AFTER INSERT ON return_requests",
                      "AFTER UPDATE OF reserved_qty ON order_lines", "BEFORE INSERT ON operations"):
            with self.subTest(point=point):
                self.sql(f"CREATE TRIGGER inject {point} BEGIN SELECT RAISE(ABORT,'fault'); END")
                try:
                    self.error(await self.act(), "STORE_UNAVAILABLE", 503)
                finally:
                    self.sql("DROP TRIGGER inject")
                self.assertEqual(self.business(), self.before)
                self.assertEqual(self.sql("SELECT status,confirmation_id FROM previews"), [("active", None)])
                self.assertEqual(self.sql("SELECT version,state FROM chat_sessions"), [(1, "awaiting_confirmation")])
                self.assertEqual(self.sql("SELECT op_key FROM operations"), [("k",)])
                self.assertEqual(len(self.turns()), 1)
        self.assertEqual((await self.act()).status_code, 200)
        self.assert_writes(1)

    async def race(self, second, first_version=1):
        barrier = threading.Barrier(2, timeout=5)
        clients = [self.app(), self.app()]

        async def send(client, **kwargs):
            await asyncio.to_thread(barrier.wait)
            return await self.act(client=client, **kwargs)
        return await asyncio.gather(send(clients[0], version=first_version), send(clients[1], **second))

    async def test_confirm_race(self):
        results = await self.race({"key": "other"})
        self.assertEqual(sorted(r.status_code for r in results), [200, 409])
        self.assert_writes(1)
        self.assertEqual(len(self.turns()), 2)

    async def test_cancel_race(self):
        results = await self.race({"action": "cancel", "key": "other"})
        self.assertEqual(sorted(r.status_code for r in results), [200, 409])
        self.assert_writes(int(results[0].status_code == 200))
        self.assertEqual(len(self.turns()), 2)
        self.assertEqual(self.sql("SELECT status FROM previews"),
                         [("consumed" if results[0].status_code == 200 else "cancelled",)])

    async def test_last_item(self):
        self.sql("UPDATE order_lines SET reserved_qty=1 WHERE order_line_id=101")
        second = await self.create(self.a)
        a = (await self.send(self.a, key="fresh", version=1)).json()
        b = (await self.send(self.a, sid=second)).json()
        self.pid = a["preview"]["preview_id"]
        results = await self.race({"sid": second, "pid": b["preview"]["preview_id"]}, first_version=2)
        self.assertEqual(sorted(r.status_code for r in results), [200, 409])
        self.error(next(r for r in results if r.status_code == 409), "PLAN_CHANGED")
        self.assert_writes(1, initial=1)

    async def test_processing(self):
        entered, release = threading.Event(), threading.Event()
        def block(*args, **kw):
            entered.set()
            assert release.wait(5)
            return {"text": "迟到"}
        with patch.object(self.model, "chat", block):
            task = asyncio.create_task(self.send(self.a, "继续", "slow", 1))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                for action in ("confirm", "cancel"):
                    self.error(await self.act(action), "SESSION_BUSY")
                self.assertEqual(self.business(), self.before)
                self.now += timedelta(seconds=90)
                self.assertEqual((await self.act()).status_code, 200)
            finally:
                release.set()
                late = await task
            self.error(late, "LEASE_LOST")
        self.assertEqual(self.sql("SELECT status FROM operations WHERE op_key='slow'"), [("expired",)])
        self.assert_writes(1)

    async def test_binding_immutable(self):
        with self.assertRaises(sqlite3.IntegrityError):
            self.sql("UPDATE previews SET status='consumed'")
        await self.act()
        for query in ("UPDATE previews SET confirmation_id=NULL",
                      "INSERT OR REPLACE INTO previews SELECT * FROM previews",
                      "UPDATE confirmations SET quantity=2",
                      "INSERT OR REPLACE INTO confirmations SELECT * FROM confirmations",
                      "UPDATE return_requests SET confirmation_id=NULL"):
            with self.subTest(query=query), self.assertRaises(sqlite3.IntegrityError):
                self.sql(query)
        self.assert_writes(1)

    async def test_replace_cannot_steal_binding(self):
        second = await self.create(self.a)
        await self.send(self.a, sid=second)
        self.assertEqual((await self.act()).status_code, 200)
        with self.assertRaises(sqlite3.IntegrityError):
            self.sql("""UPDATE OR REPLACE previews SET status='consumed',
                        confirmation_id=(SELECT confirmation_id FROM confirmations)
                        WHERE session_id=?""", (second,))
        self.assertEqual(self.sql("SELECT status FROM previews ORDER BY rowid"),
                         [("consumed",), ("active",)])

    async def test_concurrent_same_key(self):
        first, second = await self.race({})
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        self.assertEqual(first.json(), second.json())
        self.assertEqual(len(self.turns()), 2)
        self.assert_writes(1)

    async def test_cancel_or_reject_receipt_fault(self):
        for action in ("cancel", "confirm"):
            if action == "confirm":
                self.now += timedelta(minutes=31)
            self.sql("""CREATE TRIGGER inject BEFORE INSERT ON operations
                        BEGIN SELECT RAISE(IGNORE); END""")
            try:
                self.error(await self.act(action), "STORE_UNAVAILABLE", 503)
            finally:
                self.sql("DROP TRIGGER inject")
            self.assertEqual(self.sql("SELECT version,state FROM chat_sessions"), [(1, "awaiting_confirmation")])
            self.assertEqual(self.sql("SELECT status FROM previews"), [("active",)])
            self.assertEqual(self.sql("SELECT op_key FROM operations"), [("k",)])
            self.assertEqual(len(self.turns()), 1)
            self.assertEqual(self.business(), self.before)
        self.error(await self.act(), "PREVIEW_EXPIRED", 410)

    async def test_check_expiry_after_writer_lock(self):
        from return_agent import store
        from contextlib import closing
        b = self.app()
        waiting = threading.Event()
        connect = store.connect

        def observe(path):
            db = connect(path)
            db.set_trace_callback(lambda sql: waiting.set() if sql == "BEGIN IMMEDIATE" else None)
            return db

        with closing(connect(self.path)) as writer, patch.object(store, "connect", observe):
            with store.transaction(writer):
                task = asyncio.create_task(self.act(client=b))
                self.assertTrue(await asyncio.to_thread(waiting.wait, 5))
                self.now += timedelta(minutes=30)
            self.error(await task, "PREVIEW_EXPIRED", 410)
        self.assertEqual(self.business(), self.before)
        self.assertEqual(self.sql("SELECT status FROM previews"), [("expired",)])
