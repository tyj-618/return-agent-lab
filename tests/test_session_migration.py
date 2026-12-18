import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from return_agent import store
from return_agent.api import create_app
from return_agent.service import SessionService
from return_agent.session_store import Attempt, SQLiteSessions


class MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "migration.db"
        self.db = store.connect(self.path)
        self.addCleanup(self.db.close)

    def version(self):
        return self.db.execute("PRAGMA user_version").fetchone()[0]

    def tables(self):
        return {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def legacy(self):
        self.db.executescript(store.SCHEMA_PATH.read_text())
        self.db.execute("PRAGMA user_version=1")
        store.seed_demo_data(self.db)
        with store.transaction(self.db):
            store.create_confirmation(self.db, confirmation_id="c", user_id="U001",
                                      order_line_id=101, quantity=1, policy_version="policy-v1",
                                      plan_hash="hash", created_at="2026-12-01", expires_at="2026-12-02")
            self.db.execute("UPDATE order_lines SET product_name='保留' WHERE order_line_id=101")

    def test_empty(self):
        store.init_schema(self.db)
        self.assertEqual(self.version(), 4)
        self.assertEqual(self.tables(), {"order_lines", "return_requests", "confirmations",
                                         "chat_sessions", "chat_turns", "operations", "previews"})

    def test_upgrade(self):
        self.legacy()
        store.init_schema(self.db)
        self.assertEqual(self.version(), 4)
        self.assertIn("operations", self.tables())
        self.assertIn("previews", self.tables())
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_business_rows_preserved(self):
        self.legacy()
        def rows():
            return [self.db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                    for table in ("order_lines", "return_requests", "confirmations")]
        before = rows()
        store.init_schema(self.db)
        self.assertEqual(rows(), before)

    def test_second_start_does_not_execute_ddl(self):
        store.init_schema(self.db)
        with closing(store.connect(self.path)) as db:
            sql = []
            db.set_trace_callback(sql.append)
            store.init_schema(db)
            self.assertFalse(any("CREATE TABLE" in q.upper() for q in sql))

    def test_rollback_after_partial_ddl(self):
        self.legacy()
        self.db.execute("CREATE TABLE operations (unrelated TEXT)")
        with self.assertRaises(store.StoreError):
            store.init_schema(self.db)
        self.assertEqual(self.version(), 1)
        self.assertNotIn("chat_sessions", self.tables())
        self.assertNotIn("chat_turns", self.tables())
        self.assertIsNotNone(store.get_confirmation(self.db, "c"))

    def test_future_version(self):
        self.db.execute("PRAGMA user_version=5")
        with self.assertRaises(store.StoreError):
            store.init_schema(self.db)
        self.assertEqual(self.version(), 5)
        self.assertFalse(self.tables())

    def test_connection_settings(self):
        self.assertEqual(self.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertGreater(self.db.execute("PRAGMA busy_timeout").fetchone()[0], 0)

    def test_api_bootstrap_never_reseeds_existing_database(self):
        self.legacy()
        with self.db:
            self.db.execute("DELETE FROM order_lines WHERE order_line_id=102")
        store.init_schema(self.db, seed_new=True)
        store.init_schema(self.db, seed_new=True)
        self.assertIsNone(store.get_order_line(self.db, 102, "U001"))

    def start_two_apps(self):
        barrier = threading.Barrier(2, timeout=5)

        def start():
            barrier.wait()
            return create_app(db_path=self.path)

        with ThreadPoolExecutor(max_workers=2) as pool:
            apps = [pool.submit(start) for _ in range(2)]
            self.assertIsNot(apps[0].result(), apps[1].result())
        self.assertEqual(self.version(), 4)
        self.assertTrue({"chat_sessions", "chat_turns", "operations", "previews"} <= self.tables())
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_concurrent_empty_start(self):
        self.start_two_apps()
        self.assertEqual(self.db.execute("SELECT count(*) FROM order_lines").fetchone()[0],
                         len(store.SEED_ORDER_LINES))

    def test_concurrent_v1_start(self):
        self.legacy()
        self.start_two_apps()
        self.assertEqual(store.get_order_line(self.db, 101, "U001")["product_name"], "保留")
        self.assertIsNotNone(store.get_confirmation(self.db, "c"))

    def make_v2(self):
        self.legacy()
        self.db.executescript(store.SESSION_SCHEMA.read_text())
        self.db.execute("PRAGMA user_version=2")
        preview = dict(preview_id="legacy", order_line_id=101, quantity=1, product_name="保留",
                       policy_version="policy-v1", expires_at="2099-01-01T00:00:00Z")
        receipt = dict(session_id="s", version=1, state="awaiting_confirmation", preview=preview,
                       reply="旧预览", trace_id="old", reason_code=None)
        digest = Attempt.message("s", "U001", "k", "预览", 0, "old").digest
        with self.db:
            self.db.execute("""INSERT INTO chat_sessions VALUES
                ('s','U001',1,'awaiting_confirmation',?,'旧预览','t','t')""", (json.dumps(preview),))
            self.db.execute("""INSERT INTO chat_turns VALUES ('s',1,?,NULL,'t')""",
                            (json.dumps([dict(role="user", content="预览"),
                                         dict(role="assistant", content="旧预览")]),))
            self.db.execute("""INSERT INTO operations VALUES
                ('s','k','message',?,'succeeded',?,'old','attempt',NULL,'t','t')""",
                            (digest, json.dumps(receipt)))

    def snapshot(self):
        return [self.db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in ("order_lines", "return_requests", "confirmations", "chat_turns", "operations")]

    def test_v2_receipt_is_history_only(self):
        self.make_v2()
        before = self.snapshot()
        repo = SQLiteSessions(self.path)
        service = SessionService(sessions=repo)
        view = service.read("s", "U001")
        self.assertEqual((view["state"], view["version"], view["preview"]), ("idle", 1, None))
        self.assertIn("重新", view["reply"])
        replay = service.message("s", "U001", "k", "预览", 0, "retry")
        self.assertEqual(replay["preview"]["preview_id"], "legacy")
        self.assertEqual(replay["trace_id"], "old")
        self.assertEqual(service.read("s", "U001"), view)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.db.execute("SELECT count(*) FROM previews").fetchone()[0], 0)

    def test_concurrent_v2_start(self):
        self.make_v2()
        before = self.snapshot()
        self.start_two_apps()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(tuple(self.db.execute("SELECT state,preview_json FROM chat_sessions").fetchone()),
                         ("idle", None))

    def test_v2_failure_restores_old_preview_and_ddl(self):
        self.make_v2()
        before = self.snapshot()
        old = self.db.execute("SELECT * FROM chat_sessions").fetchall()
        self.db.execute("""CREATE TRIGGER break_migration BEFORE UPDATE ON chat_sessions
                           BEGIN SELECT RAISE(ABORT, 'migration failure'); END""")
        with self.assertRaises(store.StoreError):
            store.init_schema(self.db)
        self.assertEqual(self.version(), 2)
        self.assertNotIn("previews", self.tables())
        self.assertEqual(self.db.execute("SELECT * FROM chat_sessions").fetchall(), old)
        self.assertEqual(self.snapshot(), before)

    def test_cli_flow_on_upgraded_file(self):
        from return_agent.agent import Agent
        from return_agent.session import ChatSession
        from return_agent.trace import Tracer
        from tests.test_confirm_flow import ScriptedLLM, preview_then_text, text_response, tool_response

        self.legacy()
        store.init_schema(self.db)
        model = ScriptedLLM(preview_then_text("p", "方案") + [
            tool_response("submit_return_request", {}, "s"), text_response("已提交")])
        with closing(Tracer(str(self.path.with_suffix(".jsonl")))) as trace:
            session = ChatSession(Agent(model, self.db, "U001", trace))
            session.handle("退一件")
            self.assertEqual(session.handle("确认提交")["kind"], "confirm_created")
        self.assertEqual(self.db.execute("SELECT count(*) FROM previews").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM return_requests WHERE order_line_id=101")
                         .fetchone()[0], 1)
        self.assertEqual(store.get_order_line(self.db, 101, "U001")["reserved_qty"], 1)

    def make_v3(self):
        self.make_v2()
        self.db.executescript(store.PREVIEW_SCHEMA.read_text())
        self.db.execute("PRAGMA user_version=3")
        from return_agent.tools import preview_return_request
        plan = preview_return_request(self.db, "U001", 101, 1)["data"]["plan"]
        with self.db:
            self.db.execute("UPDATE chat_sessions SET state='awaiting_confirmation'")
            self.db.execute("""INSERT INTO previews VALUES
                ('p','s','U001',101,1,'保留',?,'policy-v1','active',NULL,
                 '2026-12-01T00:00:00+00:00','2099-01-01T00:00:00+00:00','t')""",
                            (plan["plan_hash"],))

    def test_concurrent_v3_start(self):
        self.make_v3()
        before = self.snapshot()
        preview = self.db.execute("SELECT * FROM previews").fetchall()
        self.start_two_apps()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.db.execute("SELECT * FROM previews").fetchall(), preview)
        repo = SQLiteSessions(self.path)
        self.assertEqual(repo.get("s", "U001").preview["preview_id"], "p")
        self.assertEqual(SessionService(sessions=repo).action(
            "s", "U001", "go", "confirm", "p", 1, "trace")["request_id"], 9003)

    def test_v4_ddl_failure(self):
        self.make_v3()
        self.db.execute("CREATE INDEX block_v4 ON order_lines(status)")
        from unittest.mock import patch
        original = store._apply_schema
        def fail(db, path):
            original(db, path)
            db.execute("CREATE INDEX block_v4 ON order_lines(status)")
        before = self.snapshot()
        schema = self.db.execute("SELECT * FROM sqlite_master").fetchall()
        with patch.object(store, "_apply_schema", fail), self.assertRaises(store.StoreError):
            store.init_schema(self.db)
        self.assertEqual(self.version(), 3)
        self.assertEqual(self.db.execute("SELECT * FROM sqlite_master").fetchall(), schema)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_fk_violation_aborts_migration(self):
        self.make_v3()
        self.db.execute("PRAGMA foreign_keys=OFF")
        with self.db:
            self.db.execute("UPDATE chat_turns SET session_id='missing'")
        with self.assertRaises(store.StoreError):
            store.init_schema(self.db)
        self.assertEqual(self.version(), 3)
        self.assertEqual(self.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_unbound_v3_consumption_cannot_be_imported(self):
        self.make_v3()
        with self.db:
            self.db.execute("UPDATE previews SET status='consumed'")
        with self.assertRaises(store.StoreError):
            store.init_schema(self.db)
        self.assertEqual(self.version(), 3)
        self.assertEqual(self.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
