CREATE TABLE chat_sessions (
    session_id TEXT PRIMARY KEY NOT NULL,
    owner_id TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 0 CHECK (version >= 0),
    state TEXT NOT NULL DEFAULT 'idle' CHECK (state IN ('idle', 'awaiting_confirmation')),
    preview_json TEXT,
    last_reply TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE chat_turns (
    session_id TEXT NOT NULL REFERENCES chat_sessions(session_id),
    turn_no INTEGER NOT NULL CHECK (turn_no > 0),
    messages_json TEXT NOT NULL,
    usage_json TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, turn_no)
);

CREATE TABLE operations (
    session_id TEXT NOT NULL REFERENCES chat_sessions(session_id),
    op_key TEXT NOT NULL,
    action TEXT NOT NULL,
    payload_digest TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processing', 'succeeded', 'failed', 'expired')),
    response_json TEXT,
    trace_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    lease_until TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, op_key),
    CHECK ((status = 'processing') = (lease_until IS NOT NULL)),
    CHECK ((status = 'succeeded') = (response_json IS NOT NULL))
);

CREATE UNIQUE INDEX one_processing_per_session
    ON operations(session_id) WHERE status = 'processing';
