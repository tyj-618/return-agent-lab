import copy
import tempfile
import unittest
from pathlib import Path

from eval.reliability.checks import check, classify
from eval.reliability.metrics import latency, summarize
from eval.reliability.runner import run
from eval.reliability.report import replay


class ReliabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = run("quick", ["A"], [2], 2, 7, Path(temp.name))
        cls.summary, cls.rounds, cls.requests = replay(cls.folder)

    def setUp(self):
        self.row = copy.deepcopy(self.rounds[0])
        self.calls = copy.deepcopy(self.requests[: 2])
        self.db = self.row["after"]

    def verify(self, name):
        self.assertGreater(check(self.row, self.calls)[name], 0)

    def test_normal(self):
        self.assertEqual(self.summary["totals"]["correct_rounds"], 2)

    def test_duplicate(self):
        self.db["requests"].append(self.db["requests"][0])
        self.verify("duplicate_requests_created")

    def test_reserved(self):
        self.db["lines"]["101"][0] += 1
        self.verify("excessive_reservations")

    def test_binding(self):
        self.db["previews"][0]["confirmation_id"] = "wrong"
        self.verify("invalid_preview_bindings")

    def test_partial(self):
        self.db["confirmations"].clear()
        self.verify("partial_transaction_writes")

    def test_replay(self):
        self.calls[1]["trace_id"] = "different"
        self.verify("inconsistent_receipts")

    def test_conflict(self):
        call = dict(status=409, code="VERSION_CONFLICT")
        self.assertEqual(classify("B", call), "expected_conflicts")
        self.assertEqual(classify("D", call), "unexpected_conflicts")
        self.assertEqual(classify("B", dict(call, code="SESSION_BUSY")), "unexpected_conflicts")

    def test_percentiles(self):
        stats = latency([i * 10**6 for i in range(100, 0, -1)])
        self.assertEqual([stats[k] for k in ("mean", "p50", "p95", "p99", "max")],
                         [50.5, 50, 95, 99, 100])

    def test_small(self):
        self.assertIsNone(latency([])["mean"])
        self.assertEqual(latency([1230000])["p99"], 1.23)

    def test_recompute(self):
        import json
        self.assertEqual(self.summary, json.loads((self.folder / "summary.json").read_text()))

    def test_incomplete(self):
        totals = summarize([self.row], self.calls[: 1])["totals"]
        self.assertEqual(totals["correct_rounds"], 0)
        self.assertEqual(totals["completed_rounds"], 0)

    def test_isolation(self):
        self.assertNotEqual(self.rounds[0]["after"]["requests"], self.rounds[1]["after"]["requests"])
        self.assertEqual(self.rounds[1]["before"]["requests"], [])

    def test_no_double_counting_wall(self):
        self.row["wall_ns"] = 10**9
        for call in self.calls:
            call.update(start=0, end=10**9)
        self.assertEqual(summarize([self.row], self.calls)["groups"][0]["rps"], 2)

    def test_incomplete_response(self):
        self.calls[1].update(status=0, code="TimeoutError")
        totals = summarize([self.row], self.calls)["totals"]
        self.assertEqual((totals["completed_rounds"], totals["unexpected_errors"]), (0, 1))

    def test_wrong_history(self):
        self.db["turns"][1]["turn_no"] = 4
        self.verify("incorrect_version_advances")

    def test_wrong_bound_request(self):
        self.db["requests"][0]["order_line_id"] = 202
        self.verify("invalid_preview_bindings")

    def test_unexpected_crash(self):
        from eval.reliability.recovery import score
        result = score([dict(id=1, case="registered", error="TimeoutError")], [])
        self.assertEqual(result["totals"]["recovery_failures"], 1)
        self.assertEqual(result["totals"]["recovery_successes"], 0)

    def test_transaction_fault(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = run("fault", ["receipt"], [1], 1, 42, Path(tmp))
            summary, rows, calls = replay(folder)
            self.assertEqual(summary["totals"]["recovery_successes"], 1)
            rows[0]["intermediate"]["sessions"][0]["version"] += 1
            from eval.reliability.recovery import audit
            self.assertEqual(audit(rows[0], calls)["partial_transaction_writes"], 1)

    def test_mutated_snapshot(self):
        self.db["previews"][0]["product_name"] = "wrong"
        self.verify("invalid_preview_bindings")

    def test_missing_prepare_receipt(self):
        self.db["operations"] = [o for o in self.db["operations"] if o["op_key"] != "prepare"]
        self.verify("inconsistent_receipts")

    def test_duplicate_confirmation(self):
        self.db["confirmations"].append(self.db["confirmations"][0])
        self.verify("duplicate_confirmations")

    def test_wrong_version(self):
        self.db["sessions"][0]["version"] = 3
        self.verify("incorrect_version_advances")

    def test_foreign_key(self):
        self.db["fk"].append({"table": "previews"})
        self.verify("foreign_key_violations")
