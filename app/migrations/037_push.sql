-- Android push notification tokens (per enrolled owner device) and sent-notification keys.
CREATE TABLE push_tokens (
    device_id  TEXT PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
    token      TEXT NOT NULL,
    platform   TEXT NOT NULL DEFAULT 'android',
    updated_at INTEGER NOT NULL
);

CREATE TABLE push_sent (
    key     TEXT PRIMARY KEY,
    sent_at INTEGER NOT NULL
);
