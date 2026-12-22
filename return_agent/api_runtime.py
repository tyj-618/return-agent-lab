"""Read-only Agent configuration and offline model for the local HTTP demo."""
import asyncio
import json
import logging
from contextlib import closing
from copy import deepcopy
from uuid import uuid4

from . import store
from .agent import Agent, ModelCall
from .context import ContextBudgetExceeded, ContextBuilder
from .tool_schemas import TOOL_SCHEMAS
from .trace import Tracer, observed

READ_TOOLS = frozenset({"query_orders", "get_return_policy", "preview_return_request"})
PROMPT = (
    "你是退货预览助手。只查询本人的订单和规则，信息不全或有歧义时先澄清。"
    "必须使用 preview_return_request 判断可退性和数量。仅依据工具结果回答，"
    "不能提交，也不能声称已经提交。请用中文简洁回复。"
)


class PreviewAgent(Agent):
    allowed_tools = READ_TOOLS
    tool_schemas = [deepcopy(t) for t in TOOL_SCHEMAS if t["function"]["name"] in READ_TOOLS]

    def __init__(self, model, conn, owner, trace_id, wall_clock, *,
                 context_builder=None, context_observer=None, control=None):
        super().__init__(model, conn, owner, ApiTrace(trace_id), system_prompt=PROMPT)
        if control:
            self.control = control
            self.clock = control.clock
            self.timeout_seconds = control.total_seconds
            self.llm_call_timeout_seconds = control.call_limit
        self.context_builder = context_builder if context_builder is not None else ContextBuilder()
        self.context_observer = context_observer
        self.wall_clock = wall_clock
        self.preview_at = None
        self.preview_product_name = None
        self.reason_code = None
        self._first_plans = {}

    def _record_context(self, stats):
        event = dict(stats, trace_id=self.tracer.run_id, step=self._step)
        logging.getLogger(__name__).debug("context=%s", event)
        if self.context_observer is not None:
            try:
                self.context_observer(event)
            except (Exception, asyncio.CancelledError):
                logging.getLogger(__name__).warning("Context observer failed trace=%s", self.tracer.run_id)

    def _model_input(self):
        try:
            window = self.context_builder.build(self.messages, self._turn_start, self.tool_schemas)
        except ContextBudgetExceeded as exc:
            self._record_context(exc.stats)
            raise
        self._record_context(window.stats)
        return window.messages, window.tools

    @observed("agent")
    async def run_async(self, user_message, connect, blocking):
        steps = self._steps(user_message)
        outcome = None
        while True:
            try:
                request = steps.send(outcome)
            except StopIteration as done:
                return done.value
            try:
                if isinstance(request, ModelCall):
                    if self.control:
                        value = await self.control.await_model(self.llm, request)
                    else:
                        async with asyncio.timeout(request.timeout) as deadline:
                            value = await self.llm.chat(request.messages, request.tools, timeout=request.timeout)
                        if deadline.expired():
                            raise TimeoutError()
                else:
                    value = await blocking(self._read_tool, connect, request.call)
                outcome = value, None
            except Exception as exc:
                outcome = None, exc

    def _read_tool(self, connect, call):
        self._check_execution()
        with closing(connect()) as conn:
            conn.execute("PRAGMA query_only = ON")
            self._check_execution()
            return self._execute(call, connection=conn)

    def _execute(self, call, *, connection=None):
        result, clear = super()._execute(call, connection=connection)
        error = result["error"] or {}
        if error.get("code") in {"TIMEOUT", "STORE_UNAVAILABLE"}:
            raise store.StoreError(error["code"])
        if call.get("name") == "preview_return_request":
            self.reason_code = error.get("code") if error.get("category") == "business" else None
            if result["ok"]:
                # A repeated call for the same item and quantity cannot renew
                # the plan or silently replace its original hash within a turn.
                data = result["data"]
                plan = data["plan"]
                key = (plan["order_line_id"], plan["quantity"])
                if key not in self._first_plans:
                    self._first_plans[key] = (plan.copy(), self.wall_clock(), data["product_name"])
                self.pending_plan, self.preview_at, self.preview_product_name = self._first_plans[key]
            else:
                self.pending_plan = self.preview_at = self.preview_product_name = None
        return result, clear


class ApiTrace(Tracer):
    """Log only diagnostic metadata, never conversation text."""

    def __init__(self, trace_id):
        self.run_id = trace_id

    def _write(self, step, type_, **fields):
        logging.getLogger(__name__).debug("trace=%s step=%s event=%s", self.run_id, step, type_)

    def close(self):
        pass


def tool_call(name, **args):
    return {"tool_calls": [{"id": uuid4().hex, "name": name, "arguments": args,
                            "arguments_raw": json.dumps(args)}]}


class DemoModel:
    """Stateless script for one documented example, with no network fallback."""
    model = "scripted"

    def chat(self, messages, tools, timeout=None):
        last = messages[-1]
        if last["role"] == "user":
            if last["content"] == "我想退一件蓝色短袖":
                return tool_call("query_orders")
            return {"text": "本地脚本示例：请输入“我想退一件蓝色短袖”。"}
        result = json.loads(last["content"])
        if not result["ok"]:
            return {"text": result["error"]["message"]}
        data = result["data"]
        if isinstance(data, list):
            matches = [r for r in data if r["product_name"] == "蓝色 T 恤"]
            if len(matches) != 1:
                return {"text": "请提供具体订单行号。"}
            return tool_call("preview_return_request",
                             order_line_id=matches[0]["order_line_id"], quantity=1)
        return {"text": data["summary"] + "。仅供预览，尚未提交。"}


class AsyncDemoModel:
    """Stateless local script, no SDK or network."""
    model = "scripted"

    async def chat(self, messages, tools, timeout=None):
        return DemoModel.chat(self, messages, tools, timeout)
