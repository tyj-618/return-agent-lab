"""Offline, additive input estimates and complete-turn selection for HTTP."""
import json
from copy import deepcopy
from dataclasses import dataclass


@dataclass(frozen=True)
class ContextBudget:
    context_limit: int = 8192
    reserved_output_tokens: int = 1024
    safety_margin: int = 512

    def __post_init__(self):
        for value, minimum in ((self.context_limit, 1), (self.reserved_output_tokens, 1),
                               (self.safety_margin, 0)):
            if type(value) is not int or value < minimum:
                raise ValueError("Invalid context budget")
        if self.input_budget <= 0:
            raise ValueError("Context budget leaves no input space")

    @property
    def input_budget(self):
        return self.context_limit - self.reserved_output_tokens - self.safety_margin


class TokenEstimator:
    """Local approximation only. Charge each message and the tool list once."""
    name = "utf8-json-div3-v1"

    def estimate(self, value):
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return 4 + (len(raw.encode("utf-8")) + 2) // 3


class ContextBudgetExceeded(Exception):
    def __init__(self, stats):
        super().__init__("Required model input exceeds the estimated budget")
        self.stats = stats


class ContextProtocolError(ValueError):
    """Invalid message order or incomplete function calling group."""


@dataclass(frozen=True)
class ContextWindow:
    messages: list
    tools: list
    stats: dict


def _require(condition):
    if not condition:
        raise ContextProtocolError("Invalid context message sequence")


def _validate_turn(turn, *, complete):
    """History ends in a final assistant message. A live turn awaits one."""
    _require(turn and turn[0].get("role") == "user" and isinstance(turn[0].get("content"), str))
    pending = set()
    for index, message in enumerate(turn[1:], 1):
        if pending:
            result_id = message.get("tool_call_id")
            _require(message.get("role") == "tool" and isinstance(result_id, str)
                     and result_id in pending and isinstance(message.get("content"), str))
            pending.remove(result_id)
            continue
        _require(message.get("role") == "assistant")
        calls = message.get("tool_calls")
        if calls is None or calls == []:
            _require(complete and index == len(turn)-1 and isinstance(message.get("content"), str))
            return
        _require(isinstance(calls, list))
        for call in calls:
            _require(isinstance(call, dict) and call.get("type") == "function")
            call_id, function = call.get("id"), call.get("function")
            _require(isinstance(call_id, str) and call_id.strip() and call_id not in pending)
            _require(isinstance(function, dict) and isinstance(function.get("name"), str)
                     and function["name"].strip() and isinstance(function.get("arguments"), str))
            pending.add(call_id)
    _require(not pending and not complete)


def history_turns(history):
    """Parse the flat repository history, including named user action events."""
    start = 0
    for i, message in enumerate(history):
        if i and message.get("role") == "user":
            turn = history[start:i]
            _validate_turn(turn, complete=True)
            yield turn
            start = i
    if history:
        turn = history[start:]
        _validate_turn(turn, complete=True)
        yield turn


class ContextBuilder:
    def __init__(self, budget=None, estimator=None):
        self.budget = budget if budget is not None else ContextBudget()
        self.estimator = estimator if estimator is not None else TokenEstimator()

    def _cost(self, value):
        cost = self.estimator.estimate(value)
        if type(cost) is not int or cost < 0:
            raise ValueError("Estimator must return a nonnegative integer")
        return cost

    def build(self, messages, turn_start, tools):
        _require(type(turn_start) is int and 1 <= turn_start < len(messages))
        _require(all(isinstance(m, dict) for m in messages))
        for message in messages:
            if "tool_calls" in message:
                _require(message.get("role") == "assistant")
            if "tool_call_id" in message:
                _require(message.get("role") == "tool")
        _require(messages[0].get("role") == "system" and isinstance(messages[0].get("content"), str))
        current = messages[turn_start:]
        _validate_turn(current, complete=False)
        budget = self.budget
        required = self._cost(messages[0]) + self._cost(tools) + sum(map(self._cost, current))
        # Each historic message is measured once. Keep only offsets and costs.
        costs = [(len(turn), sum(map(self._cost, turn)))
                 for turn in history_turns(messages[1:turn_start])]
        selected, start, kept = required, turn_start, 0
        for length, cost in reversed(costs):
            if selected + cost > budget.input_budget:
                break
            selected += cost
            start -= length
            kept += 1
        overflow = required > budget.input_budget
        stats = dict(context_limit=budget.context_limit, input_budget=budget.input_budget,
                     reserved_output_tokens=budget.reserved_output_tokens,
                     safety_margin=budget.safety_margin, estimator_name=self.estimator.name,
                     estimated_full_input_tokens=required + sum(cost for _, cost in costs),
                     estimated_required_tokens=required,
                     estimated_selected_input_tokens=None if overflow else selected,
                     total_history_turns=len(costs), kept_history_turns=kept,
                     dropped_history_turns=len(costs)-kept,
                     trimmed=not overflow and kept < len(costs), overflow=overflow)
        if overflow:
            raise ContextBudgetExceeded(stats)
        return ContextWindow(deepcopy([messages[0], *messages[start:]]), deepcopy(tools), stats)
