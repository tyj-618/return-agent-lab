"""Single-field mutations against real capacity experiment snapshots."""
import asyncio
import unittest
from copy import deepcopy
from unittest.mock import patch

from eval import execution_eval as experiment


class ReceiptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {}
        check = experiment.consistent
        captured = []

        def capture(*args):
            captured.append(deepcopy(args))
            return check(*args)

        with patch.object(experiment, "consistent", capture):
            report = asyncio.run(experiment.evaluate(workers=(2,), requests=5, queue=2))
        for row, facts in zip(report["runs"], captured, strict=True):
            cls.cases[row["case"]] = facts

    def facts(self, case="capacity"):
        args = deepcopy(self.cases[case])
        self.assertTrue(experiment.consistent(*args))
        return args

    def test_originals(self):
        for name in ("capacity", "same_session", "queue_timeout", "cancel", "execution_timeout"):
            self.facts(name)

    def test_success_binding(self):
        for key, wrong in (("op_key", "wrong"), ("action", "cancel"), ("trace_id", "wrong"),
                           ("http", 504), ("body", "wrong")):
            with self.subTest(field=key):
                args = self.facts()
                args[1]["operations"][0][key] = wrong
                self.assertFalse(experiment.consistent(*args))

    def test_same_session_loser_cannot_take_winner_receipt(self):
        args = self.facts("same_session")
        op, = args[1]["operations"]
        op["op_key"] = "1" if op["op_key"] == "0" else "0"
        self.assertFalse(experiment.consistent(*args))

    def test_failed_attempt_binding(self):
        for case in ("cancel", "execution_timeout"):
            for key, wrong in (("status", "succeeded"), ("status", "processing"),
                               ("trace_id", "wrong"), ("op_key", "wrong"), ("action", "confirm"),
                               ("body", "unexpected"), ("lease_clear", False)):
                with self.subTest(case=case, field=key, wrong=wrong):
                    args = self.facts(case)
                    args[1]["operations"][0][key] = wrong
                    self.assertFalse(experiment.consistent(*args))

    def test_missing_success(self):
        args = self.facts()
        args[1]["operations"].pop()
        self.assertFalse(experiment.consistent(*args))

    def test_unadmitted_operation(self):
        for case in ("capacity", "queue_timeout"):
            args = self.facts(case)
            ops = args[1]["operations"]
            sid = next(s["session_id"] for s in args[1]["sessions"] if not s["version"])
            ops.append(dict(ops[0], session_id=sid))
            self.assertFalse(experiment.consistent(*args))

    def test_version_and_reservations(self):
        args = self.facts()
        args[1]["sessions"][0]["version"] += 1
        self.assertFalse(experiment.consistent(*args))
        args = self.facts()
        args[1]["lines"]["101"][0] += 1
        self.assertFalse(experiment.consistent(*args))

    def test_json_replay_and_request_mutation(self):
        import json
        args = json.loads(json.dumps(self.facts("same_session")))
        self.assertTrue(experiment.consistent(*args))
        winner, loser = sorted(args[2], key=lambda f: f["outcome"] != "success")
        winner["trace_id"], loser["trace_id"] = loser["trace_id"], winner["trace_id"]
        self.assertFalse(experiment.consistent(*args))

    def test_failed_receipt_must_be_sql_null(self):
        for case in ("cancel", "execution_timeout"):
            args = self.facts(case)
            args[1]["operations"][0]["body"] = experiment.digest({})
            self.assertFalse(experiment.consistent(*args))

    def test_request_http_status_must_match_outcome(self):
        for case in self.cases:
            args = self.facts(case)
            for r in args[2]:
                with self.subTest(case=case, outcome=r["outcome"]):
                    original = r["http"]
                    r["http"] = 418
                    self.assertFalse(experiment.consistent(*args))
                    r["http"] = original

    def test_cancelled_request_has_no_http_body(self):
        args = self.facts("cancel")
        args[2][0]["body"] = experiment.digest({})
        self.assertFalse(experiment.consistent(*args))
