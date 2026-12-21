"""Orchestrate turns without holding a SQLite write transaction during inference."""
import asyncio
import logging
import sqlite3
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import timezone
from functools import partial

from . import store, tools
from .api_runtime import DemoModel, PreviewAgent
from .context import ContextBudgetExceeded, ContextProtocolError
from .session_store import (
    Attempt, Conversation, MemorySessions, PreviewSnapshot, ServiceError, SessionRepository, utc_now,
)


def demo_connection():
    conn = store.connect()
    try:
        store.init_schema(conn)
        store.seed_demo_data(conn)
        return conn
    except Exception:
        conn.close()
        raise


class SessionService:
    def __init__(self, model=None, sessions: SessionRepository | None = None, clock=utc_now,
                 connect=demo_connection, *, context_builder=None, context_observer=None):
        self.context_builder = context_builder
        self.context_observer = context_observer
        self.model = DemoModel() if model is None else model
        self.sessions = MemorySessions() if sessions is None else sessions
        self.clock = clock
        self.connect = connect

    def create(self, owner):
        session = Conversation(owner)
        self.sessions.add(session)
        return self._view(session)

    def _view(self, session):
        preview = session.preview
        if preview and preview["expires_at"] <= self.clock():
            preview = None
        if session.state in ("submitted", "cancelled"):
            return dict(session_id=session.session_id, version=session.version,
                        state=session.state, reply=session.reply, preview=None,
                        request_id=session.request_id)
        return dict(session_id=session.session_id, version=session.version,
                    state="awaiting_confirmation" if preview else "idle",
                    reply=session.reply, preview=deepcopy(preview))

    def read(self, sid, owner):
        return self._view(self.sessions.get(sid, owner))

    def action(self, sid, owner, key, action, preview_id, version, trace_id):
        op = Attempt.action(sid, owner, key, action, preview_id, version, trace_id)
        result = self.sessions.action(op, action, preview_id)
        if "http_status" in result:
            raise ServiceError(result["http_status"], result["code"], result["message"],
                               trace_id=result["trace_id"])
        return result

    def message(self, sid, owner, key, text, version, trace_id, *, control=None):
        op = Attempt.message(sid, owner, key, text, version, trace_id)
        if control:
            control.cleanup = partial(self.sessions.fail, op)
            op = replace(op, control=control)
            control.check()
        try:
            acquired = self.sessions.acquire(op)
        except asyncio.CancelledError:
            # A synchronous wrapper can raise after registration has committed.
            self._release(op)
            raise
        if isinstance(acquired, dict):
            return acquired
        try:
            if control:
                control.check()
            candidate = replace(acquired, version=version + 1, state="idle", request_id=None)
            reason = None
            snapshot = None
            keep_preview = text == "确认提交"
            if keep_preview:
                candidate.reply = "请使用独立的确认操作。本条消息未提交申请。"
                turn = [{"role": "user", "content": text},
                        {"role": "assistant", "content": candidate.reply}]
            else:
                history = self.sessions.load_history(op)
                candidate.reply, turn, snapshot, reason = self._run(
                    owner, history, text, trace_id, control
                )
                candidate.preview = snapshot.public() if snapshot else None
            response = dict(self._view(candidate), trace_id=trace_id, reason_code=reason)
            if control:
                control.check()
            return self.sessions.commit(op, turn, response, snapshot=snapshot, keep_preview=keep_preview)
        except (Exception, asyncio.CancelledError):
            self._release(op)
            raise

    def _release(self, op):
        try:
            self.sessions.fail(op)
        except ServiceError:
            # A storage outage can also prevent cleanup. The lease bounds recovery.
            logging.getLogger(__name__).warning("Release failed: trace=%s", op.trace_id)

    def _run(self, owner, history, text, trace_id, control=None):
        if control:
            control.check()
        try:
            with closing(self.connect()) as conn:
                conn.execute("PRAGMA query_only = ON")
                agent = PreviewAgent(self.model, conn, owner, trace_id, self.clock,
                                     context_builder=self.context_builder,
                                     context_observer=self.context_observer, control=control)
                # Agent appends messages. Publish this turn only after a final answer.
                agent.messages.extend(history)
                start = len(agent.messages)
                try:
                    result = agent.run(text)
                except (ServiceError, store.StoreError, sqlite3.Error):
                    raise
                except ContextBudgetExceeded as exc:
                    raise ServiceError(422, "CONTEXT_BUDGET_EXCEEDED", "本轮必要内容超出上下文预算") from exc
                except ContextProtocolError as exc:
                    raise ServiceError(500, "CONTEXT_PROTOCOL_ERROR", "对话消息结构不完整") from exc
                except TimeoutError as exc:
                    raise ServiceError(504, "MODEL_TIMEOUT", "模型响应超时") from exc
                except Exception as exc:
                    raise ServiceError(503, "AGENT_UNAVAILABLE", "对话暂不可用") from exc
                if result["stop_reason"] == "timeout":
                    raise ServiceError(504, "MODEL_TIMEOUT", "模型响应超时")
                if result["stop_reason"] != "final_answer" or not isinstance(result["text"], str):
                    raise ServiceError(503, "AGENT_UNAVAILABLE", "对话暂不可用")

                preview = None
                if agent.preview_at and agent.pending_plan:
                    plan = agent.pending_plan
                    line = store.get_order_line(conn, plan["order_line_id"], owner)
                    # Reject changes during inference. Submission must still revalidate in its transaction.
                    if (line is None
                            or tools.compute_plan_hash(line, plan["quantity"]) != plan["plan_hash"]
                            or line["product_name"] != agent.preview_product_name):
                        raise ServiceError(409, "PLAN_CHANGED", "订单已变化，请重新预览")
                    preview = PreviewSnapshot(**plan, product_name=agent.preview_product_name,
                                              created_at=agent.preview_at.astimezone(timezone.utc))
                return result["text"], agent.messages[start:], preview, agent.reason_code
        except (store.StoreError, sqlite3.Error) as exc:
            raise ServiceError(503, "STORE_UNAVAILABLE", "订单存储暂不可用") from exc
