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
