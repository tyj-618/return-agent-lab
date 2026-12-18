"""Negative controls for persisted reliability evidence. Never edit published runs."""
import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from eval.reliability import runner
from eval.reliability.checks import check
from eval.reliability.recovery import MESSAGES, score
from eval.reliability.report import replay


class MessageRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            folder = runner.run("process", MESSAGES, [1], 1, 42, Path(tmp))
            cls.result, cls.rows, cls.calls = replay(folder)

    def test_valid_messages(self):
        self.assertEqual(self.result["totals"]["recovery_successes"], 3)

    def reject(self, mutate):
        for original in self.rows:
            with self.subTest(case=original["case"]):
                row = copy.deepcopy(original)
                calls = [copy.deepcopy(c) for c in self.calls if c["id"] == row["id"]]
                mutate(row["after"], calls)
                # Isolate the content check from the existing winner equality check.
                if row["case"] == "late":
                    row["winner"] = copy.deepcopy(row["after"])
                self.assertEqual(score([row], calls)["totals"]["recovery_failures"], 1)

    def test_submitted(self):
        self.reject(lambda db, _: db["sessions"][0].update(state="submitted"))

    def test_turn_99(self):
        self.reject(lambda db, _: db["turns"][1].update(turn_no=99))

    def test_session_identity(self):
        self.reject(lambda db, _: db["sessions"][0].update(session_id="other"))

    def test_session_count(self):
        self.reject(lambda db, _: db["sessions"].append(db["sessions"][0]))

    def test_session_request(self):
        self.reject(lambda db, _: db["sessions"][0].update(request_id=9003))

    def test_missing_nullable_field(self):
        self.reject(lambda db, _: db["sessions"][0].pop("request_id"))

    def test_boolean_turn(self):
        self.reject(lambda db, _: db["turns"][0].update(turn_no=True))

    def test_turn_owner(self):
        self.reject(lambda db, _: db["turns"][0].update(session_id="other"))

    def test_prepare_changed(self):
        self.reject(lambda db, _: db["operations"][0].update(body="changed"))

    def test_receipt_fields(self):
        for field in ("trace_id", "http", "session_id", "action", "body", "op_key"):
            with self.subTest(field=field):
                self.reject(lambda db, _: db["operations"][1].update({field: "changed"}))

    def test_request_response(self):
        for field in ("session_id", "key", "action", "version", "returned_sid", "request_id"):
            with self.subTest(field=field):
                self.reject(lambda _, calls: calls[1].update({field: "wrong"}))

    def test_missing_response(self):
        self.reject(lambda _, calls: calls[1].pop("status"))

    def test_preview_identity(self):
        self.reject(lambda db, _: db["previews"][0].update(preview_id="other"))

    def test_preview_count(self):
        self.reject(lambda db, _: db["previews"].clear())

    def test_bound_preview(self):
        self.reject(lambda db, _: db["previews"][0].update(confirmation_id="unexpected"))

    def test_business_mutations(self):
        self.reject(lambda db, _: db["requests"].append({}))
        self.reject(lambda db, _: db["confirmations"].append({}))
        self.reject(lambda db, _: db["lines"]["101"].__setitem__(1, 3))

    def test_late_overwrite(self):
        row = copy.deepcopy(next(r for r in self.rows if r["case"] == "late"))
        row["winner"]["sessions"][0]["version"] = 3
        self.assertEqual(score([row], self.calls)["totals"]["recovery_failures"], 1)


class ReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.folder = runner.run("quick", ["A"], [2], 2, 42, Path(tmp.name))
        _, cls.rows, cls.calls = replay(cls.folder)

    def setUp(self):
        self.row = copy.deepcopy(self.rows[0])
        self.lines = self.row["after"]["lines"]

    def invalid_lines(self):
        self.assertTrue(any(check(self.row, self.calls[:2]).values()))

    def test_target_purchase(self):
        self.lines["101"][1] = 3
        self.invalid_lines()

    def test_other_purchase(self):
        self.lines["102"][1] += 1
        self.invalid_lines()

    def test_other_reserved(self):
        self.lines["102"][0] += 1
        self.invalid_lines()

    def test_missing_line(self):
        del self.lines["102"]
        self.invalid_lines()

    def test_added_line(self):
        self.lines["999"] = [0, 1]
        self.invalid_lines()

    def test_malformed_line(self):
        self.lines["101"] = [1]
        self.invalid_lines()

    def changed(self, change):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            meta = json.loads((self.folder / "metadata.json").read_text())
            rows, calls = copy.deepcopy((self.rows, self.calls))
            change(meta["plan"], rows, calls)
            (folder / "metadata.json").write_text(json.dumps(meta))
            for name, data in (("rounds", rows), ("requests", calls)):
                (folder / (name + ".jsonl")).write_text("".join(json.dumps(r)+"\n" for r in data))
            return replay(folder)[0]

    def test_duplicate_plan_id(self):
        with self.assertRaises(ValueError):
            self.changed(lambda p, r, c: p.append(p[0]))

    def test_id_mismatch(self):
        with self.assertRaises(ValueError):
            self.changed(lambda p, r, c: r[0].update(id=99))

    def test_case_mismatch(self):
        with self.assertRaises(ValueError):
            self.changed(lambda p, r, c: r[0].update(case="B"))

    def test_n_mismatch(self):
        with self.assertRaises(ValueError):
            self.changed(lambda p, r, c: r[0].update(n=3))

    def test_iteration_mismatch(self):
        with self.assertRaises(ValueError):
            self.changed(lambda p, r, c: r[0].update(iteration=2))

    def test_strict_types(self):
        for key, value in (("id", True), ("n", 2.0), ("iteration", True)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.changed(lambda p, r, c: r[0].update({key: value}))

    def test_missing_field(self):
        with self.assertRaises(ValueError):
            self.changed(lambda p, r, c: r[0].pop("iteration"))

    def test_duplicate_round(self):
        with self.assertRaises(ValueError):
            self.changed(lambda p, r, c: r.append(r[0]))

    def test_missing_round(self):
        result = self.changed(lambda p, r, c: (r.pop(), c.pop(), c.pop()))
        self.assertEqual(result["totals"]["correct_rounds"], 1)
        self.assertEqual(result["failures"][0]["error"], "missing")

    def test_unrecorded_request_round(self):
        with self.assertRaises(ValueError):
            self.changed(lambda p, r, c: r.pop())

    def test_unknown_request_round(self):
        with self.assertRaises(ValueError):
            self.changed(lambda p, r, c: c[0].update(id=99))

    def test_misplaced_request(self):
        with self.assertRaises(ValueError):
            self.changed(lambda p, r, c: c[0].update(id=2))

    def test_without_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "eval/reliability").mkdir(parents=True)
            (root / "return_agent").mkdir()
            (root / "return_agent/tools.py").write_bytes(b"# sample")
            with patch.object(runner, "ROOT", root):
                data = runner.provenance()
            self.assertIsNone(data["commit"])
            self.assertIsNone(data["dirty"])
            self.assertEqual(data["sha256"]["return_agent/tools.py"],
                             hashlib.sha256(b"# sample").hexdigest())
