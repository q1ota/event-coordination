CREATE TABLE IF NOT EXISTS chats (
    kind TEXT NOT NULL CHECK (kind IN ('coordination', 'territory', 'council', 'event')),
    scope_id TEXT NOT NULL,
    telegram_chat_id INTEGER NOT NULL,
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    bot_id INTEGER NOT NULL,
    bound_at TEXT NOT NULL,
    PRIMARY KEY (kind, scope_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS chats_telegram_chat_id ON chats(telegram_chat_id);
CREATE TABLE IF NOT EXISTS join_requests (
    update_id INTEGER PRIMARY KEY,
    telegram_chat_id INTEGER NOT NULL,
    telegram_user_id INTEGER NOT NULL,
    allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)),
    decision TEXT NOT NULL CHECK (decision IN ('approve', 'decline')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
    error TEXT,
    processed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS join_requests_chat_user
    ON join_requests(telegram_chat_id, telegram_user_id, processed_at);
CREATE TABLE IF NOT EXISTS access_revocations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_chat_id INTEGER NOT NULL,
    telegram_user_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
    error TEXT,
    processed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS access_revocations_chat_user
    ON access_revocations(telegram_chat_id, telegram_user_id, id);
CREATE TABLE IF NOT EXISTS membership_reconciliations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_chat_id INTEGER NOT NULL,
    telegram_user_id INTEGER NOT NULL,
    allowed INTEGER NOT NULL CHECK (allowed IN (0, 1)),
    action TEXT NOT NULL CHECK (action IN ('keep', 'revoke', 'protect', 'skip')),
    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
    error TEXT,
    processed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS membership_reconciliations_chat_user
    ON membership_reconciliations(telegram_chat_id, telegram_user_id, id);
CREATE TABLE IF NOT EXISTS reminder_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('due_soon', 'overdue', 'owner_overdue', 'help')),
    recipient_id TEXT NOT NULL,
    unique_key TEXT NOT NULL,
    due_at TEXT NOT NULL,
    next_attempt_at TEXT NOT NULL,
    last_attempt_at TEXT,
    last_success_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    status TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed', 'cancelled')),
    error TEXT,
    payload TEXT,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS reminder_jobs_unique_key ON reminder_jobs(unique_key);
CREATE INDEX IF NOT EXISTS reminder_jobs_due ON reminder_jobs(status, next_attempt_at);
CREATE TABLE IF NOT EXISTS report_deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    outbox_message_id TEXT NOT NULL,
    coordination_chat_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sending', 'succeeded', 'unknown', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at TEXT NOT NULL,
    last_attempt_at TEXT,
    delivered_at TEXT,
    telegram_message_id INTEGER,
    last_error TEXT,
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS report_deliveries_event_chat
    ON report_deliveries(event_id, coordination_chat_id);
CREATE INDEX IF NOT EXISTS report_deliveries_due
    ON report_deliveries(status, next_attempt_at);
CREATE TABLE IF NOT EXISTS report_delivery_parts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER NOT NULL,
    position INTEGER NOT NULL CHECK (position >= 0),
    kind TEXT NOT NULL CHECK (kind IN ('text', 'photo')),
    file_id TEXT,
    telegram_message_id INTEGER,
    status TEXT NOT NULL CHECK (status IN ('pending', 'sending', 'succeeded', 'unknown', 'failed')),
    last_error TEXT,
    UNIQUE (delivery_id, position)
);
CREATE INDEX IF NOT EXISTS report_delivery_parts_delivery
    ON report_delivery_parts(delivery_id, position);
CREATE TABLE IF NOT EXISTS invite_links (
    telegram_chat_id INTEGER NOT NULL,
    invite_link TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    creates_join_request INTEGER,
    PRIMARY KEY (telegram_chat_id, invite_link)
);
CREATE TABLE IF NOT EXISTS chat_archives (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    telegram_chat_id INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'pending', 'in_progress', 'partially_archived', 'awaiting_operator', 'archived', 'failed'
    )),
    invites_revoked INTEGER NOT NULL DEFAULT 0 CHECK (invites_revoked IN (0, 1)),
    permissions_restricted INTEGER NOT NULL DEFAULT 0 CHECK (permissions_restricted IN (0, 1)),
    pending_requests_processed INTEGER NOT NULL DEFAULT 0 CHECK (pending_requests_processed IN (0, 1)),
    reminders_stopped INTEGER NOT NULL DEFAULT 0 CHECK (reminders_stopped IN (0, 1)),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at TEXT NOT NULL,
    last_attempt_at TEXT,
    archived_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS chat_archives_event_chat
    ON chat_archives(event_id, telegram_chat_id);
CREATE INDEX IF NOT EXISTS chat_archives_due
    ON chat_archives(status, next_attempt_at);
