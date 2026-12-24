"""Session snapshots and request ownership. No connection survives a repository call."""
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Protocol
from uuid import uuid4

from . import preview_grounding, store, tools

if TYPE_CHECKING:
    from .execution import ExecutionControl

LEASE = timedelta(seconds=90)


def utc_now():
    return datetime.now(timezone.utc)


def _encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      default=lambda dt: dt.isoformat().replace("+00:00", "Z"))


def _decode_preview(preview):
    if preview:
        preview["expires_at"] = datetime.fromisoformat(preview["expires_at"])
    return preview


class ServiceError(Exception):
    def __init__(self, status, code, message, trace_id=None):
        self.trace_id = trace_id
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass(frozen=True)
class PreviewSnapshot:
    """Private tool snapshot. Only public() may be used for HTTP and receipts."""
    order_line_id: int
    quantity: int
    plan_hash: str
    policy_version: str
    product_name: str
    created_at: datetime
    preview_id: str = field(default_factory=lambda: uuid4().hex)
    evidence: tuple[str, ...] = ()

    @property
    def expires_at(self):
        return self.created_at + timedelta(minutes=30)

    def public(self):
        return dict(preview_id=self.preview_id, product_name=self.product_name,
                    order_line_id=self.order_line_id, quantity=self.quantity,
                    policy_version=self.policy_version, expires_at=self.expires_at)


@dataclass
class Conversation:
    owner: str
    session_id: str = field(default_factory=lambda: uuid4().hex)
    version: int = 0
    reply: str | None = None
    preview: dict | None = None
    state: str = "idle"
    request_id: int | None = None
    # Only the memory implementation embeds history and successful receipts.
    history: list = field(default_factory=list)
    receipts: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Attempt:
    sid: str
    owner: str
    key: str
    version: int
    digest: str
    trace_id: str
    attempt_id: str = field(default_factory=lambda: uuid4().hex)
    control: "ExecutionControl | None" = field(default=None, compare=False, repr=False)

    @classmethod
    def message(cls, sid, owner, key, text, version, trace_id):
        payload = _encode(dict(action="message", text=text, expected_version=version))
        return cls(sid, owner, key, version, hashlib.sha256(payload.encode()).hexdigest(), trace_id)

    @classmethod
    def action(cls, sid, owner, key, action, preview_id, version, trace_id):
        if action not in ("confirm", "cancel"):
            raise ValueError("unsupported action")
        payload = _encode(dict(action=action, preview_id=preview_id, expected_version=version))
        return cls(sid, owner, key, version, hashlib.sha256(payload.encode()).hexdigest(), trace_id)


class SessionRepository(Protocol):
    def action(self, op: Attempt, action: str, preview_id: str) -> dict: ...
    def add(self, session: Conversation) -> None: ...
    def get(self, sid: str, owner: str) -> Conversation: ...
    def acquire(self, op: Attempt) -> Conversation | dict: ...
    def load_history(self, op: Attempt) -> list: ...
    def commit(self, op: Attempt, turn: list, response: dict, *,
               snapshot: PreviewSnapshot | None, keep_preview: bool) -> dict: ...
    def fail(self, op: Attempt) -> None: ...


def _check_key(op, digest):
    if digest is not None and digest != op.digest:
        raise ServiceError(409, "KEY_CONFLICT", "同一幂等键的请求内容不同")


def _check_version(op, session):
    if op.version != session.version:
        raise ServiceError(409, "VERSION_CONFLICT", "请重新读取会话版本")


def _busy():
    return ServiceError(409, "SESSION_BUSY", "会话正在处理中，请稍后重试")


def _lost():
    return ServiceError(409, "LEASE_LOST", "执行权已失效，请重新读取会话")


class MemorySessions:
    """Process-local alternative. Per-session locks guard only repository calls."""
    def __init__(self):
        self.entries = {}
        self.active = {}
        self.digests = {}

    def action(self, op, action, preview_id):
        raise ServiceError(503, "STORE_UNAVAILABLE", "确认和取消需要持久化仓储")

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

    def get(self, sid, owner):
        with self.access(sid, owner) as s:
            return Conversation(owner, sid, s.version, s.reply, deepcopy(s.preview))

    def acquire(self, op):
        with self.access(op.sid, op.owner) as s:
            key = (op.sid, op.key)
            _check_key(op, self.digests.get(key))
            if op.key in s.receipts:
                return deepcopy(s.receipts[op.key])
            _check_version(op, s)
            if op.sid in self.active:
                raise _busy()
            if op.control:
                op.control.check()
            self.active[op.sid] = op.attempt_id
            self.digests[key] = op.digest
            return Conversation(s.owner, op.sid, s.version, s.reply, deepcopy(s.preview))

    def load_history(self, op):
        with self.access(op.sid, op.owner) as s:
            return deepcopy(s.history)

    def commit(self, op, turn, response, *, snapshot=None, keep_preview=False):
        with self.access(op.sid, op.owner) as s:
            if self.active.get(op.sid) != op.attempt_id or s.version != op.version:
                raise _lost()
            if op.control:
                op.control.publish()
            s.history.extend(deepcopy(turn))
            s.version, s.reply = response["version"], response["reply"]
            s.preview = deepcopy(response["preview"])
            s.receipts[op.key] = deepcopy(response)
            del self.active[op.sid]
            return response

    def fail(self, op):
        with self.access(op.sid, op.owner):
            if self.active.get(op.sid) == op.attempt_id:
                del self.active[op.sid]


class SQLiteSessions:
    def __init__(self, path, *, clock=utc_now, seed_new=False):
        if str(path) == ":memory:":
            raise ValueError("SQLiteSessions requires a file")
        self.path = Path(path)
        self.clock = clock
        with closing(self.connect()) as db:
            store.init_schema(db, seed_new=seed_new)

    def connect(self):
        return store.connect(self.path)

    @contextmanager
    def _db(self, *, write=False):
        try:
            with closing(self.connect()) as db:
                if write:
                    with store.transaction(db):
                        yield db
                else:
                    yield db
        except (sqlite3.Error, store.StoreError) as exc:
            raise ServiceError(503, "STORE_UNAVAILABLE", "会话存储暂不可用") from exc

    def _now(self):
        return self.clock().astimezone(timezone.utc)

    def add(self, session):
        with self._db(write=True) as db:
            now = self._now().isoformat()
            db.execute("""INSERT INTO chat_sessions(session_id,owner_id,created_at,updated_at)
                          VALUES (?,?,?,?)""", (session.session_id, session.owner, now, now))

    @staticmethod
    def _get(db, sid, owner):
        # A single SELECT keeps the version and active preview in one read snapshot.
        row = db.execute("""
            SELECT s.version, s.state, s.request_id, s.last_reply, p.preview_id, p.order_line_id, p.quantity,
                   p.product_name, p.policy_version, p.expires_at
            FROM chat_sessions s LEFT JOIN previews p
              ON p.session_id=s.session_id AND p.owner_id=s.owner_id AND p.status='active'
            WHERE s.session_id=? AND s.owner_id=?
        """, (sid, owner)).fetchone()
        if row is None:
            raise ServiceError(404, "SESSION_NOT_FOUND", "会话不存在")
        preview = None
        if row["preview_id"] is not None:
            preview = _decode_preview({k: row[k] for k in (
                "preview_id", "order_line_id", "quantity", "product_name", "policy_version", "expires_at"
            )})
        return Conversation(owner, sid, row["version"], row["last_reply"], preview,
                            row["state"], row["request_id"])

    @staticmethod
    def _expire(db, sid, now):
        return db.execute("""UPDATE previews SET status='expired', updated_at=?
                             WHERE session_id=? AND status='active' AND expires_at<=?""",
                          (now, sid, now)).rowcount

    def get(self, sid, owner):
        with self._db() as db:
            session = self._get(db, sid, owner)
        if session.preview and session.preview["expires_at"] <= self._now():
            # Re-evaluate under the lock in case another turn replaced it after the read.
            with self._db(write=True) as db:
                now = self._now().isoformat()
                if self._expire(db, sid, now):
                    db.execute("""UPDATE chat_sessions SET state='idle', updated_at=?
                                  WHERE session_id=? AND owner_id=?""", (now, sid, owner))
                session = self._get(db, sid, owner)
        return session

    def _prepare(self, db, op):
        session = self._get(db, op.sid, op.owner)
        row = db.execute("SELECT * FROM operations WHERE session_id=? AND op_key=?",
                         (op.sid, op.key)).fetchone()
        if row:
            _check_key(op, row["payload_digest"])
            if row["status"] in ("succeeded", "rejected"):
                receipt = json.loads(row["response_json"])
                _decode_preview(receipt.get("preview"))
                return session, None, receipt
        _check_version(op, session)
        instant = self._now()
        now = instant.isoformat()
        db.execute("""UPDATE operations SET status='expired', lease_until=NULL, updated_at=?
                      WHERE session_id=? AND status='processing' AND lease_until<=?""",
                   (now, op.sid, now))
        if db.execute("SELECT 1 FROM operations WHERE session_id=? AND status='processing'",
                      (op.sid,)).fetchone():
            raise _busy()
        return session, instant, None

    def acquire(self, op):
        with self._db(write=True) as db:
            if op.control:
                op.control.check()
            session, instant, receipt = self._prepare(db, op)
            if receipt is not None:
                return receipt
            now = instant.isoformat()
            db.execute("""
                INSERT INTO operations(session_id,op_key,action,payload_digest,status,
                                       trace_id,attempt_id,lease_until,created_at,updated_at)
                VALUES (?,?,'message',?,'processing',?,?,?,?,?)
                ON CONFLICT(session_id,op_key) DO UPDATE SET
                    status='processing', trace_id=excluded.trace_id, attempt_id=excluded.attempt_id,
                    lease_until=excluded.lease_until, updated_at=excluded.updated_at
                WHERE operations.status IN ('expired','failed')
            """, (op.sid, op.key, op.digest, op.trace_id, op.attempt_id,
                  (instant + LEASE).isoformat(), now, now))
            return session

    def load_history(self, op):
        # Immutable completed turns, bounded to the version acquired in phase A.
        with self._db() as db:
            rows = db.execute("""SELECT messages_json FROM chat_turns
                                 WHERE session_id=? AND turn_no<=? ORDER BY turn_no""",
                              (op.sid, op.version)).fetchall()
        return [m for row in rows for m in json.loads(row[0])]

    def _update_preview(self, db, op, snapshot, keep_preview, instant):
        now = instant.isoformat()
        if snapshot:
            line = store.get_order_line(db, snapshot.order_line_id, op.owner)
            if (line is None or tools.compute_plan_hash(line, snapshot.quantity) != snapshot.plan_hash
                    or line["product_name"] != snapshot.product_name
                    or (snapshot.evidence and preview_grounding.check(
                        db, op.owner, op.sid, snapshot.evidence, snapshot.order_line_id,
                        snapshot.quantity, lambda: instant))):
                raise ServiceError(409, "PLAN_CHANGED", "订单已变化，请重新预览")

        self._expire(db, op.sid, now)
        if keep_preview:
            return self._get(db, op.sid, op.owner).preview
        db.execute("""UPDATE previews SET status='superseded', updated_at=?
                      WHERE session_id=? AND status='active'""", (now, op.sid))
        if not snapshot or snapshot.expires_at <= instant:
            return None
        db.execute("""
            INSERT INTO previews(preview_id,session_id,owner_id,order_line_id,quantity,product_name,
                                 plan_hash,policy_version,status,created_at,expires_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,'active',?,?,?)
        """, (snapshot.preview_id, op.sid, op.owner, snapshot.order_line_id, snapshot.quantity,
              snapshot.product_name, snapshot.plan_hash, snapshot.policy_version,
              snapshot.created_at.isoformat(), snapshot.expires_at.isoformat(), now))
        return snapshot.public()

    def commit(self, op, turn, response, *, snapshot=None, keep_preview=False):
        messages = _encode(turn)
        with self._db(write=True) as db:
            instant = self._now()
            now = instant.isoformat()
            if not db.execute("""
                SELECT 1 FROM operations o JOIN chat_sessions s ON s.session_id=o.session_id
                WHERE o.session_id=? AND s.owner_id=? AND s.version=? AND o.op_key=?
                  AND o.attempt_id=? AND o.status='processing' AND o.lease_until>?
            """, (op.sid, op.owner, op.version, op.key, op.attempt_id, now)).fetchone():
                raise _lost()

            # Expiration can occur while waiting for the writer. Build the receipt
            # from the authoritative row in this transaction, not the earlier view.
            preview = self._update_preview(db, op, snapshot, keep_preview, instant)
            response = dict(response, preview=preview,
                            state="awaiting_confirmation" if preview else "idle")
            receipt = _encode(response)
            changed = db.execute("""
                UPDATE chat_sessions SET version=version+1,state=?,request_id=NULL,last_reply=?,updated_at=?
                WHERE session_id=? AND owner_id=? AND version=?
            """, (response["state"], response["reply"], now, op.sid, op.owner, op.version))
            if changed.rowcount != 1:
                raise _lost()
            db.execute("""INSERT INTO chat_turns(session_id,turn_no,messages_json,created_at)
                          VALUES (?,?,?,?)""", (op.sid, op.version + 1, messages, now))
            # The unique partial index makes the processing row the sole owner.
            # Recheck the lease before publishing any of the preceding writes.
            done = db.execute("""
                UPDATE operations SET status='succeeded', response_json=?, lease_until=NULL, updated_at=?
                WHERE session_id=? AND op_key=? AND attempt_id=? AND status='processing'
                      AND lease_until>?
            """, (receipt, now, op.sid, op.key, op.attempt_id, self._now().isoformat()))
            if done.rowcount != 1:
                raise _lost()
            if op.control:
                op.control.publish()
        return response

    def fail(self, op):
        with self._db(write=True) as db:
            now = self._now().isoformat()
            db.execute("""
                UPDATE operations SET status=CASE WHEN lease_until<=? THEN 'expired' ELSE 'failed' END,
                    lease_until=NULL, updated_at=?
                WHERE session_id=? AND op_key=? AND attempt_id=? AND status='processing'
            """, (now, now, op.sid, op.key, op.attempt_id))

    def action(self, op, action, preview_id):
        """No model or lease registration. The writer lock covers the entire operation."""
        with self._db(write=True) as db:
            session, instant, receipt = self._prepare(db, op)
            if receipt is not None:
                return receipt
            preview = db.execute("""SELECT * FROM previews
                WHERE preview_id=? AND session_id=? AND owner_id=?""",
                (preview_id, op.sid, op.owner)).fetchone()
            if preview is None:
                raise ServiceError(404, "PREVIEW_NOT_FOUND", "预览不存在")
            result = self._resolve(db, op, action, session, preview, instant)
            now = instant.isoformat()
            status = "rejected" if "http_status" in result else "succeeded"
            _require_one(db.execute("""
                INSERT INTO operations(session_id,op_key,action,payload_digest,status,response_json,
                                       trace_id,attempt_id,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (op.sid, op.key, action, op.digest, status, _encode(result),
                  op.trace_id, op.attempt_id, now, now)))
        return result

    @staticmethod
    def _resolve(db, op, action, session, preview, instant):
        pid = preview["preview_id"]
        now = instant.isoformat()
        rejection = None
        confirmation_id = request_id = None
        if preview["status"] != "active":
            rejection = "PREVIEW_" + preview["status"].upper(), "预览已结束，请读取当前会话"
        elif not session.preview or session.preview["preview_id"] != pid:
            raise ServiceError(409, "PREVIEW_INVALID", "预览与当前会话不符")
        elif session.preview["expires_at"] <= instant:
            rejection = "PREVIEW_EXPIRED", "预览已过期，请重新预览"
        elif action == "confirm":
            confirmation_id = "c-" + uuid4().hex
            result = tools.submit_plan_in_transaction(
                db, op.owner, preview, confirmation_id, instant, create_confirmation=True)
            if result["ok"]:
                request_id = result["data"]["request_id"]
            else:
                rejection = result["error"]["code"], result["error"]["message"]

        if rejection:
            code, message = rejection
            expired = code == "PREVIEW_EXPIRED"
            if preview["status"] == "active":
                _finish_preview(db, op, pid, "expired" if expired else "invalid", None, now)
                _require_one(db.execute("""
                    UPDATE chat_sessions SET state='idle', updated_at=?
                    WHERE session_id=? AND owner_id=? AND version=? AND state='awaiting_confirmation'
                """, (now, op.sid, op.owner, op.version)))
            # Return the rejection as data. Raising inside the transaction would
            # roll back both the terminal state and its original receipt.
            return dict(http_status=410 if expired else 409, code=code, message=message,
                        trace_id=op.trace_id, retryable=False)

        if action == "confirm":
            terminal, state, status = "consumed", "submitted", "created"
            event, reply = "确认退货预览", f"退货申请已提交，申请编号为{request_id}。"
        else:
            terminal, state, status = "cancelled", "cancelled", "cancelled"
            event, reply = "取消退货预览", "已取消当前退货预览。"
        _finish_preview(db, op, pid, terminal, confirmation_id, now)
        _require_one(db.execute("""
            UPDATE chat_sessions SET state=?,version=version+1,request_id=?,last_reply=?,updated_at=?
            WHERE session_id=? AND owner_id=? AND version=? AND state='awaiting_confirmation'
        """, (state, request_id, reply, now, op.sid, op.owner, op.version)))
        turn = [dict(role="user", name=action, content=event), dict(role="assistant", content=reply)]
        _require_one(db.execute("""INSERT INTO chat_turns(session_id,turn_no,messages_json,created_at)
                                   VALUES (?,?,?,?)""", (op.sid, op.version + 1, _encode(turn), now)))
        response = dict(session_id=op.sid, version=op.version + 1, state=state, preview_id=pid,
                        status=status, reply=reply, trace_id=op.trace_id)
        if request_id is not None:
            response["request_id"] = request_id
        return response


def _require_one(cursor):
    if cursor.rowcount != 1:
        raise store.StoreError("未能更新唯一目标记录")


def _finish_preview(db, op, pid, status, confirmation_id, now):
    _require_one(db.execute("""
        UPDATE previews SET status=?,confirmation_id=?,updated_at=?
        WHERE preview_id=? AND session_id=? AND owner_id=? AND status='active'
          AND confirmation_id IS NULL
    """, (status, confirmation_id, now, pid, op.sid, op.owner)))
