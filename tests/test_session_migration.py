import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from return_agent import store
from return_agent.api import create_app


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
        self.assertEqual(self.version(), 2)
        self.assertEqual(self.tables(), {"order_lines", "return_requests", "confirmations",
                                         "chat_sessions", "chat_turns", "operations"})

    def test_upgrade(self):
        self.legacy()
        store.init_schema(self.db)
        self.assertEqual(self.version(), 2)
        self.assertIn("operations", self.tables())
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
        self.db.execute("PRAGMA user_version=3")
        with self.assertRaises(store.StoreError):
            store.init_schema(self.db)
        self.assertEqual(self.version(), 3)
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
        self.assertEqual(self.version(), 2)
        self.assertTrue({"chat_sessions", "chat_turns", "operations"} <= self.tables())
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
