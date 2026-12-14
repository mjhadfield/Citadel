-- Board Scratchpad: design review rounds & option variations (images, audio, video, notes) linked to Unreal board cards.

CREATE TABLE board_scratch_rounds (
    id              TEXT PRIMARY KEY,
    project_slug    TEXT NOT NULL DEFAULT 'overland' REFERENCES board_projects(slug),
    item_id         TEXT NOT NULL DEFAULT '',           -- optional board_items.id or 'studio:<task_id>'
    title           TEXT NOT NULL,
    prompt          TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'request',    -- 'request' | 'review' | 'revisions' | 'decided' | 'archived'
    assignee        TEXT NOT NULL DEFAULT 'unassigned', -- 'unassigned' | 'mike' | 'claude' | 'gemini'
    created_by      TEXT NOT NULL DEFAULT 'mike',       -- 'mike' | 'claude' | 'gemini'
    feedback        TEXT NOT NULL DEFAULT '',
    decided_at      INTEGER,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);

CREATE INDEX idx_board_scratch_rounds_proj ON board_scratch_rounds (project_slug, status, updated_at DESC);
CREATE INDEX idx_board_scratch_rounds_item ON board_scratch_rounds (item_id);

CREATE TABLE board_scratch_options (
    id              TEXT PRIMARY KEY,
    round_id        TEXT NOT NULL REFERENCES board_scratch_rounds(id) ON DELETE CASCADE,
    label           TEXT NOT NULL,
    notes           TEXT NOT NULL DEFAULT '',
    kind            TEXT NOT NULL DEFAULT 'text',       -- 'image' | 'audio' | 'video' | 'file' | 'text'
    file_name       TEXT NOT NULL DEFAULT '',
    stored_name     TEXT NOT NULL DEFAULT '',
    mime_type       TEXT NOT NULL DEFAULT '',
    size_bytes      INTEGER NOT NULL DEFAULT 0,
    verdict         TEXT NOT NULL DEFAULT 'none',       -- 'none' | 'pick' | 'maybe' | 'reject'
    feedback        TEXT NOT NULL DEFAULT '',
    added_by        TEXT NOT NULL DEFAULT 'mike',       -- 'mike' | 'claude' | 'gemini'
    position        INTEGER NOT NULL DEFAULT 0,
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL
);

CREATE INDEX idx_board_scratch_opts_round ON board_scratch_options (round_id, position ASC, created_at ASC);
