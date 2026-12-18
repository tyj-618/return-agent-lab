-- Replace the two CHECK-constrained tables under the migration writer lock.
CREATE TABLE sessions_v4 (
    session_id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    state TEXT NOT NULL DEFAULT 'idle'
        CHECK (state IN ('idle','awaiting_confirmation','submitted','cancelled')),
    preview_json TEXT,
    last_reply TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    request_id INTEGER REFERENCES return_requests(request_id),
    CHECK ((state='submitted') = (request_id IS NOT NULL))
);
INSERT INTO sessions_v4 SELECT *, NULL FROM chat_sessions;
DROP TABLE chat_sessions;
ALTER TABLE sessions_v4 RENAME TO chat_sessions;
CREATE UNIQUE INDEX session_owner_pair ON chat_sessions(session_id,owner_id);

CREATE TRIGGER no_legacy_preview_insert BEFORE INSERT ON chat_sessions
WHEN NEW.preview_json IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'preview_json retired');
END;

CREATE TRIGGER no_legacy_preview_update BEFORE UPDATE OF preview_json ON chat_sessions
WHEN NEW.preview_json IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'preview_json retired');
END;

CREATE TABLE operations_v4 (
    session_id TEXT NOT NULL REFERENCES chat_sessions(session_id),
    op_key TEXT NOT NULL,
    action TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processing','succeeded','failed','expired','rejected')),
    response_json TEXT,
    trace_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    lease_until TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id,op_key),
    CHECK ((status='processing') = (lease_until IS NOT NULL)),
    CHECK ((status IN ('succeeded','rejected')) = (response_json IS NOT NULL))
);
INSERT INTO operations_v4 SELECT * FROM operations;
DROP TABLE operations;
ALTER TABLE operations_v4 RENAME TO operations;
CREATE UNIQUE INDEX one_processing_per_session ON operations(session_id) WHERE status='processing';

-- A binding is established only by the active -> consumed transition.
CREATE TRIGGER preview_unbound_insert BEFORE INSERT ON previews
WHEN NEW.status='consumed' OR NEW.confirmation_id IS NOT NULL
  OR EXISTS (SELECT 1 FROM previews WHERE rowid=NEW.rowid)
BEGIN
    SELECT RAISE(ABORT,'cannot insert a bound or replacement preview');
END;

CREATE TRIGGER preview_binding BEFORE UPDATE ON previews
WHEN OLD.rowid<>NEW.rowid OR OLD.confirmation_id IS NOT NULL
  OR EXISTS (SELECT 1 FROM previews WHERE confirmation_id=NEW.confirmation_id)
  OR (NEW.status='consumed') <> (NEW.confirmation_id IS NOT NULL)
  OR (NEW.status='consumed' AND NOT EXISTS (
    SELECT 1 FROM confirmations c JOIN return_requests r
      ON c.request_id=r.request_id AND r.confirmation_id=c.confirmation_id
    WHERE c.confirmation_id=NEW.confirmation_id AND c.status='used'
      AND c.user_id=NEW.owner_id AND c.order_line_id=NEW.order_line_id
      AND c.quantity=NEW.quantity AND c.plan_hash=NEW.plan_hash
      AND c.policy_version=NEW.policy_version AND c.expires_at=NEW.expires_at
      AND r.owner_id=c.user_id AND r.order_line_id=c.order_line_id
      AND r.quantity=c.quantity AND r.policy_version=c.policy_version))
BEGIN
    SELECT RAISE(ABORT,'invalid preview binding');
END;

CREATE TRIGGER consumed_no_delete BEFORE DELETE ON previews
WHEN OLD.status='consumed'
BEGIN
    SELECT RAISE(ABORT,'consumed preview');
END;

-- REPLACE may bypass UPDATE and DELETE triggers, including via a rowid conflict.
CREATE TRIGGER bound_confirmation_update BEFORE UPDATE ON confirmations
WHEN EXISTS (SELECT 1 FROM previews WHERE confirmation_id=OLD.confirmation_id
              OR confirmation_id=NEW.confirmation_id)
  OR EXISTS (SELECT 1 FROM confirmations c JOIN previews p USING(confirmation_id)
             WHERE c.rowid=NEW.rowid)
BEGIN
    SELECT RAISE(ABORT,'bound confirmation');
END;
CREATE TRIGGER bound_confirmation_insert BEFORE INSERT ON confirmations
WHEN EXISTS (SELECT 1 FROM confirmations c JOIN previews p USING(confirmation_id)
             WHERE c.confirmation_id=NEW.confirmation_id OR c.rowid=NEW.rowid)
BEGIN
    SELECT RAISE(ABORT,'bound confirmation');
END;
CREATE TRIGGER bound_request_update BEFORE UPDATE ON return_requests
WHEN EXISTS (SELECT 1 FROM previews WHERE confirmation_id=OLD.confirmation_id
              OR confirmation_id=NEW.confirmation_id)
  OR EXISTS (SELECT 1 FROM return_requests r JOIN previews p USING(confirmation_id)
             WHERE r.request_id=NEW.request_id)
BEGIN
    SELECT RAISE(ABORT,'bound request');
END;
CREATE TRIGGER bound_request_insert BEFORE INSERT ON return_requests
WHEN EXISTS (SELECT 1 FROM return_requests r JOIN previews p USING(confirmation_id)
             WHERE r.confirmation_id=NEW.confirmation_id OR r.request_id=NEW.request_id)
BEGIN
    SELECT RAISE(ABORT,'bound request');
END;
