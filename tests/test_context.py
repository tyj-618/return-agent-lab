import unittest
from copy import deepcopy

from return_agent.context import (
    ContextBudget, ContextBudgetExceeded, ContextBuilder, ContextProtocolError, TokenEstimator,
)

SYSTEM = {"role": "system", "content": "rules"}
USER = {"role": "user", "content": "question"}
ANSWER = {"role": "assistant", "content": "answer"}
TOOLS = [{"type": "function", "function": {"name": "read", "parameters": {}}}]


def group(*ids):
    calls = [dict(id=i, type="function", function=dict(name="read", arguments="{}")) for i in ids]
    return [dict(role="assistant", content=None, tool_calls=calls),
            *(dict(role="tool", tool_call_id=i, content="{}") for i in ids)]


class Units:
    name = "one-per-component"

    def __init__(self):
        self.count = 0

    def estimate(self, value):
        self.count += 1
        return 1


def limited(n):
    return ContextBuilder(ContextBudget(n+1, 1, 0), Units())


def select(n, history=(), current=(USER,)):
    return limited(n).build([SYSTEM, *history, *current], 1+len(history), TOOLS)


class BudgetTests(unittest.TestCase):
    def test_default(self):
        budget = ContextBudget()
        self.assertEqual((budget.context_limit, budget.reserved_output_tokens,
                          budget.safety_margin, budget.input_budget), (8192, 1024, 512, 6656))

    def test_invalid(self):
        for key in ("context_limit", "reserved_output_tokens", "safety_margin"):
            for value in (True, False, -1, 1.2, "8192", None):
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    ContextBudget(**{key: value})
        for args in [(0, 1, 0), (5, 0, 0), (5, 4, 1), (5, 6, 0)]:
            with self.assertRaises(ValueError):
                ContextBudget(*args)

    def test_estimator_unicode_and_json(self):
        estimator = TokenEstimator()
        for text in ("", "蓝色 T 恤", "hello 123", "🧵é", '{"k":[42, true]}'):
            msg = dict(USER, content=text)
            self.assertGreater(estimator.estimate(msg), 0)
            self.assertEqual(estimator.estimate(msg), estimator.estimate(dict(reversed(msg.items()))))
            self.assertGreater(estimator.estimate(dict(msg, name="confirm")), estimator.estimate(msg))

    def test_protocol_costs(self):
        estimator = TokenEstimator()
        msg = group("a", "b")[0]
        base = estimator.estimate(msg)
        for key in ("name", "arguments"):
            other = deepcopy(msg)
            other["tool_calls"][1]["function"][key] += "x"*100
            self.assertGreater(estimator.estimate(other), base)
        self.assertGreater(estimator.estimate(group("x"*100)[1]), estimator.estimate(group("x")[1]))
        self.assertGreater(estimator.estimate(TOOLS), estimator.estimate([]))

    def test_output_reserve_changes_selection(self):
        messages = [SYSTEM, USER, ANSWER, USER]
        for reserve, kept in ((1, 1), (2, 0)):
            window = ContextBuilder(ContextBudget(6, reserve, 0), Units()).build(messages, 3, TOOLS)
            self.assertEqual(window.stats["kept_history_turns"], kept)

    def test_exact_and_over_by_one(self):
        window = select(3)
        self.assertEqual(window.messages, [SYSTEM, USER])
        self.assertEqual(window.stats["estimated_selected_input_tokens"], 3)
        self.assertFalse(window.stats["trimmed"])
        with self.assertRaises(ContextBudgetExceeded) as caught:
            select(2)
        self.assertEqual(caught.exception.stats["estimated_required_tokens"], 3)
        self.assertTrue(caught.exception.stats["overflow"])

    def test_large_required_parts(self):
        builder = ContextBuilder()
        huge = "密"*10000
        for messages, tools in (([dict(SYSTEM, content=huge), USER], []),
                                ([SYSTEM, USER], [dict(description=huge)]),
                                ([SYSTEM, dict(USER, content=huge)], TOOLS)):
            with self.assertRaises(ContextBudgetExceeded):
                builder.build(messages, 1, tools)

    def test_long_suffix_and_linear_cost(self):
        for n in (1, 5, 20, 50):
            history = [m for i in range(n) for m in (dict(USER, content=str(i)), ANSWER)]
            builder = limited(13)
            w = builder.build([SYSTEM, *history, USER], 1+len(history), TOOLS)
            self.assertEqual(w.messages, [SYSTEM, *history[-10:], USER])
            self.assertEqual(w.stats["dropped_history_turns"], max(0, n-5))
            self.assertEqual(w.stats["estimated_full_input_tokens"], 3+2*n)
            self.assertEqual(builder.estimator.count, 3+2*n)

    def test_stop_at_newest_large_turn(self):
        history = [USER, ANSWER, USER, *group("a", "b"), ANSWER]
        self.assertEqual(select(7, history).messages, [SYSTEM, USER])
        self.assertEqual(select(8, history).messages, [SYSTEM, *history[2:], USER])

    def test_named_events(self):
        history = [dict(USER, name="confirm"), ANSWER, dict(USER, name="cancel"), ANSWER]
        self.assertEqual(select(5, history).messages, [SYSTEM, *history[2:], USER])
        self.assertEqual(select(7, history).messages, [SYSTEM, *history, USER])

    def test_multi_step_atomic(self):
        history = [USER, *group("a", "b"), *group("c"), ANSWER]
        current = [USER, *group("new")]
        self.assertEqual(select(12, history, current).messages, [SYSTEM, *history, *current])
        self.assertEqual(select(11, history, current).messages, [SYSTEM, *current])
        with self.assertRaises(ContextBudgetExceeded):
            select(4, history, current)

    def test_isolated_nested_objects(self):
        history = [USER, *group("a"), ANSWER]
        original = deepcopy(history)
        window = select(7, history)
        window.messages[2]["tool_calls"][0]["function"]["name"] = "bad"
        window.tools[0]["function"].clear()
        self.assertEqual(history, original)
        self.assertEqual(TOOLS[0]["function"]["name"], "read")

    def test_invalid_history_even_if_dropped(self):
        calls, a, b = group("a", "b")
        for invalid in ([a], [USER], [USER, USER, ANSWER], [USER, calls, a, ANSWER],
                        [USER, calls, a, a, ANSWER], [USER, calls, a, b],
                        [USER, ANSWER, a], [USER, *group("a", "a"), ANSWER]):
            with self.subTest(invalid=invalid), self.assertRaises(ContextProtocolError):
                select(3, invalid)

    def test_invalid_current(self):
        for current in ([], [USER, ANSWER], [USER, group("a")[0]],
                        [USER, *group("a"), group("b")[1]], [USER, USER]):
            with self.assertRaises(ContextProtocolError):
                select(30, current=current)

    def test_reject_misplaced_tool_fields(self):
        for current in ([dict(USER, tool_calls=group("a")[0]["tool_calls"])],
                        [dict(USER, tool_call_id="orphan")]):
            with self.assertRaises(ContextProtocolError):
                select(50, current=current)

    def test_reject_invalid_estimate(self):
        estimator = Units()
        for cost in (-1, True, 1.0):
            estimator.estimate = lambda value: cost
            with self.assertRaises(ValueError):
                ContextBuilder(estimator=estimator).build([SYSTEM, USER], 1, TOOLS)


class ExperimentTests(unittest.TestCase):
    def test_paired_calls(self):
        from eval.context_eval import evaluate
        data = evaluate()
        rows = data["scenarios"]
        self.assertEqual([row["history_turns"] for row in rows[:5]], [1, 5, 10, 20, 50])
        for row in rows:
            self.assertEqual(row["protocol_violations"], 0)
            for call in row["calls"]:
                if call["selected"] is not None:
                    self.assertLessEqual(call["selected"], data["input_budget"])
            if row["overflow_count"]:
                self.assertIsNone(row["reduction_pct"])
                self.assertLess(row["selected_calls"], row["full_calls"])
            else:
                self.assertEqual(row["full_calls"], row["selected_calls"])
                self.assertEqual(row["selected_total"], sum(c["selected"] for c in row["calls"]))
        self.assertEqual(rows[-1]["overflow_count"], 1)
        self.assertGreater(rows[4]["full_total"], rows[4]["selected_total"])
