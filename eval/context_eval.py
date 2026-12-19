"""Paired offline HTTP runtime inputs. Run with python -m eval.context_eval."""
import json
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone

from return_agent import store
from return_agent.api_runtime import DemoModel, PreviewAgent
from return_agent.context import ContextBudget, ContextBudgetExceeded, ContextBuilder, TokenEstimator

TEXT = "我想退一件蓝色短袖"
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Recorder(DemoModel):
    def __init__(self):
        self.inputs = []

    def chat(self, messages, tools, timeout=None):
        self.inputs.append((messages, tools))
        reply = super().chat(messages, tools, timeout)
        for call in reply.get("tool_calls", []):
            call["id"] = f"current-{len(self.inputs)}"
        return reply


def run(conn, history, budget):
    model, events = Recorder(), []
    agent = PreviewAgent(model, conn, "U001", "offline", lambda: NOW,
                         context_builder=ContextBuilder(budget), context_observer=events.append)
    agent.messages.extend(deepcopy(history))
    try:
        result = agent.run(TEXT)
    except ContextBudgetExceeded:
        if not events[-1]["overflow"]:
            raise
    else:
        if (result["stop_reason"] != "final_answer" or not agent.pending_plan
                or result["tools_used"] != ["query_orders", "preview_return_request"]):
            raise ValueError("Unexpected script execution")
    return model.inputs, events, agent.messages[1 + len(history):]


def protocol_ok(messages):
    pending = set()
    for message in messages:
        if message["role"] == "tool":
            if message["tool_call_id"] not in pending:
                return False
            pending.remove(message["tool_call_id"])
        elif pending:
            return False
        for call in message.get("tool_calls", []):
            if message["role"] != "assistant" or call["id"] in pending:
                return False
            pending.add(call["id"])
    return not pending


def reduction(full, selected):
    return round(100 * (full - selected) / full, 2) if selected is not None else None


def compare(name, turns, extra, budget):
    history = [message for turn in turns for message in turn]
    with closing(store.connect()) as conn:
        store.init_schema(conn, seed_new=True)
        if extra:
            with conn:
                conn.execute("UPDATE order_lines SET product_name=? WHERE order_line_id=102",
                             ("示例" * extra,))
        conn.execute("PRAGMA query_only=ON")
        full, _, expected = run(conn, history, ContextBudget(context_limit=10**7))
        selected, events, actual = run(conn, history, budget)
    overflow = sum(e["overflow"] for e in events)
    if (len(full) != 3 or len(selected) + overflow != len(events)
            or actual != expected[:len(actual)] or (not overflow and actual != expected)):
        raise ValueError("Unpaired tool sequence")

    def measure(messages, tools):
        estimator = TokenEstimator()
        return estimator.estimate(tools) + sum(map(estimator.estimate, messages))

    calls = []
    for i, (messages, tools) in enumerate(full):
        current = messages[1 + len(history):]
        if messages[1:1 + len(history)] != history:
            raise ValueError("Incomplete reference history")
        total = measure(messages, tools)
        event = events[i] if i < len(events) else None
        row = dict(step=i+1, full=total, selected=None, reduction_pct=None,
                   required=measure([messages[0], *current], tools), status="not_attempted",
                   kept=None, dropped=None)
        if event:
            if (total != event["estimated_full_input_tokens"]
                    or row["required"] != event["estimated_required_tokens"]):
                raise ValueError("Incorrect input estimate")
            row.update(status="overflow" if event["overflow"] else "sent")
        if i < len(selected):
            sent, schemas = selected[i]
            dropped = event["dropped_history_turns"]
            suffix = [m for turn in turns[dropped:] for m in turn]
            cost = measure(sent, schemas)
            if (sent != [messages[0], *suffix, *current] or schemas != tools
                    or cost > budget.input_budget or cost != event["estimated_selected_input_tokens"]):
                raise ValueError("Unexpected model input")
            row.update(selected=cost, reduction_pct=reduction(total, cost),
                       kept=len(turns)-dropped, dropped=dropped)
        calls.append(row)
    a = [c["full"] for c in calls]
    b = [c["selected"] for c in calls if c["selected"] is not None]
    return dict(name=name, history_turns=len(turns), full_calls=len(a), selected_calls=len(b),
                full_total=sum(a), selected_total=sum(b), full_max=max(a), selected_max=max(b, default=None),
                full_over_budget_calls=sum(x > budget.input_budget for x in a),
                overflow_count=overflow, reduction_pct=None if overflow else reduction(sum(a), sum(b)),
                protocol_violations=sum(not protocol_ok(m) for m, _ in full + selected), calls=calls)


def evaluate():
    budget = ContextBudget()
    with closing(store.connect()) as conn:
        store.init_schema(conn, seed_new=True)
        conn.execute("PRAGMA query_only=ON")
        _, _, template = run(conn, [], budget)
    turns = []
    for i in range(1, 51):
        turn = deepcopy(template)
        turn[0]["content"] = f"第{i}轮，{TEXT}"
        for msg in turn:
            for call in msg.get("tool_calls", []):
                call["id"] = f'{i}-{call["id"]}'
            if msg["role"] == "tool":
                msg["tool_call_id"] = f'{i}-{msg["tool_call_id"]}'
        turns.append(turn)
    rows = [compare("normal", turns[:n], 0, budget) for n in (1, 5, 10, 20, 50)]
    rows.extend([compare("large_query", turns[:20], 1700, budget),
                 compare("overflow", turns[:20], 5000, budget)])
    return dict(estimator=TokenEstimator.name, input_budget=budget.input_budget,
                **vars(budget), scenarios=rows)


if __name__ == "__main__":
    print(json.dumps(evaluate(), indent=2))
