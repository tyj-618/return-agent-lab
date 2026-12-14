"""Application service for ephemeral, owner-scoped conversations."""
import sqlite3
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import ContextManager, Protocol
from uuid import uuid4

from . import store
from .api_runtime import DemoModel, PreviewAgent


def utc_now():
    return datetime.now(timezone.utc)


def demo_connection():
    conn = store.connect()
    try:
        store.init_schema(conn)
        store.seed_demo_data(conn)
        return conn
    except Exception:
        conn.close()
        raise


class ServiceError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass
class Conversation:
    owner: str
    session_id: str = field(default_factory=lambda: uuid4().hex)
    version: int = 0
    history: list = field(default_factory=list)
    reply: str | None = None
    preview: dict | None = None
    receipts: dict = field(default_factory=dict)


class SessionRepository(Protocol):
    def add(self, session: Conversation) -> None: ...
    def access(self, sid: str, owner: str) -> ContextManager[Conversation]: ...


class MemorySessions:
    def __init__(self):
        self.entries = {}

    def add(self, session):
        self.entries[session.session_id] = (session, Lock())

    @contextmanager
    def access(self, sid, owner):
        entry = self.entries.get(sid)
        if entry is None or entry[0].owner != owner:
            raise ServiceError(404, "SESSION_NOT_FOUND", "会话不存在")
        session, lock = entry
        with lock:
            yield session


class SessionService:
    def __init__(self, model=None, sessions=None, clock=utc_now, connect=demo_connection):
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
        return dict(session_id=session.session_id, version=session.version,
                    state="awaiting_confirmation" if preview else "idle",
                    reply=session.reply, preview=deepcopy(preview))

    def read(self, sid, owner):
        with self.sessions.access(sid, owner) as session:
            return self._view(session)

    def message(self, sid, owner, key, text, version, trace_id):
        with self.sessions.access(sid, owner) as session:
            payload = (text, version)
            if key in session.receipts:
                previous, response = session.receipts[key]
                if previous != payload:
                    raise ServiceError(409, "KEY_CONFLICT", "同一幂等键的请求内容不同")
                return response
            if version != session.version:
                raise ServiceError(409, "VERSION_CONFLICT", "请重新读取会话版本")

            candidate = replace(session, version=session.version + 1)
            reason = None
            if text == "确认提交":
                reply = "请使用独立的确认操作。本版本仅支持预览，未提交申请。"
            else:
                reply, history, preview, reason = self._run(session, text, trace_id)
                candidate.history = history
                candidate.preview = preview
            candidate.reply = reply
            response = dict(self._view(candidate), trace_id=trace_id, reason_code=reason)
            # Publish only after the turn and response have succeeded, under the session lock.
            session.history, session.preview = candidate.history, candidate.preview
            session.reply, session.version = candidate.reply, candidate.version
            session.receipts[key] = (payload, response)
            return response

    def _run(self, session, text, trace_id):
        try:
            with closing(self.connect()) as conn:
                conn.execute("PRAGMA query_only = ON")
                agent = PreviewAgent(self.model, conn, session.owner, trace_id, self.clock)
                # Agent appends messages. Publish this turn only after a final answer.
                agent.messages.extend(deepcopy(session.history))
                try:
                    result = agent.run(text)
                except (store.StoreError, sqlite3.Error):
                    raise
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
                    line = store.get_order_line(conn, plan["order_line_id"], session.owner)
                    if line is None:
                        raise ServiceError(409, "PLAN_CHANGED", "订单已变化，请重新预览")
                    preview = dict(preview_id=uuid4().hex, product_name=line["product_name"],
                                   order_line_id=plan["order_line_id"], quantity=plan["quantity"],
                                   policy_version=plan["policy_version"],
                                   expires_at=agent.preview_at + timedelta(minutes=30))
                return result["text"], deepcopy(agent.messages[1:]), preview, agent.reason_code
        except (store.StoreError, sqlite3.Error) as exc:
            raise ServiceError(503, "STORE_UNAVAILABLE", "订单存储暂不可用") from exc
