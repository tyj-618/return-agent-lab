CREATE UNIQUE INDEX session_owner_pair ON chat_sessions(session_id, owner_id);
CREATE UNIQUE INDEX order_line_owner_pair ON order_lines(order_line_id, owner_id);

CREATE TABLE previews (
    preview_id TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    order_line_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL CHECK (typeof(quantity) = 'integer' AND quantity > 0),
    product_name TEXT NOT NULL,
    plan_hash TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN
        ('active', 'consumed', 'cancelled', 'expired', 'invalid', 'superseded')),
    confirmation_id TEXT UNIQUE REFERENCES confirmations(confirmation_id),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL CHECK (expires_at > created_at),
    updated_at TEXT NOT NULL,
    FOREIGN KEY (session_id, owner_id) REFERENCES chat_sessions(session_id, owner_id),
    FOREIGN KEY (order_line_id, owner_id) REFERENCES order_lines(order_line_id, owner_id)
);

CREATE UNIQUE INDEX one_active_preview ON previews(session_id) WHERE status = 'active';

CREATE TRIGGER prevent_preview_replace BEFORE INSERT ON previews
WHEN EXISTS (SELECT 1 FROM previews WHERE preview_id=NEW.preview_id)
  OR (NEW.status='active' AND EXISTS (
        SELECT 1 FROM previews WHERE session_id=NEW.session_id AND status='active'))
BEGIN
    SELECT RAISE(ABORT, 'cannot replace a preview');
END;

CREATE TRIGGER preview_terminal BEFORE UPDATE OF status ON previews
WHEN OLD.status <> 'active' AND NEW.status <> OLD.status
BEGIN
    SELECT RAISE(ABORT, 'terminal preview');
END;

CREATE TRIGGER preview_snapshot_immutable BEFORE UPDATE OF
    preview_id, session_id, owner_id, order_line_id, quantity, product_name,
    plan_hash, policy_version, created_at, expires_at ON previews
BEGIN
    SELECT RAISE(ABORT, 'immutable preview snapshot');
END;

UPDATE chat_sessions SET state='idle', preview_json=NULL,
    last_reply='旧版预览已失效，请重新生成退货预览。'
WHERE preview_json IS NOT NULL OR state='awaiting_confirmation';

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
