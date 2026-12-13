-- Project Board: Ideas & feature specs in Citadel, paired with live read-only Overland studio tasks.

CREATE TABLE board_projects (
    slug        TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'board',          -- 'studio' | 'board'
    repo_path   TEXT NOT NULL DEFAULT '',
    icon        TEXT NOT NULL DEFAULT 'unreal',
    sort_order  INTEGER NOT NULL DEFAULT 0,
    archived    INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL
);

CREATE TABLE board_items (
    id              TEXT PRIMARY KEY,
    project_slug    TEXT NOT NULL DEFAULT 'overland' REFERENCES board_projects(slug),
    title           TEXT NOT NULL,
    stage           TEXT NOT NULL DEFAULT 'idea',       -- 'idea' | 'spec' | 'ready' | 'in_progress' | 'review' | 'done'
    assignee        TEXT NOT NULL DEFAULT 'unassigned', -- 'unassigned' | 'mike' | 'claude' | 'gemini'
    priority        TEXT NOT NULL DEFAULT 'normal',     -- 'low' | 'normal' | 'high' | 'urgent'
    tags            TEXT NOT NULL DEFAULT '[]',         -- JSON array of lowercase tags
    body            TEXT NOT NULL DEFAULT '',           -- Markdown spec (with optional - [ ] checklists)
    files_hint      TEXT NOT NULL DEFAULT '',           -- Comma-separated scope paths for promotion
    linked_task_id  TEXT NOT NULL DEFAULT '',           -- Overland studio task id once promoted
    needs_mike      INTEGER NOT NULL DEFAULT 0,         -- Flagged for Mike's decision or approval
    position        INTEGER NOT NULL DEFAULT 0,
    archived        INTEGER NOT NULL DEFAULT 0,
    created_by      TEXT NOT NULL DEFAULT 'mike',
    created_at      INTEGER NOT NULL,
    updated_at      INTEGER NOT NULL,
    completed_at    INTEGER
);

CREATE INDEX idx_board_items_proj ON board_items (project_slug, archived, stage, position, updated_at DESC);
CREATE INDEX idx_board_items_task ON board_items (linked_task_id);

CREATE TABLE board_comments (
    id          TEXT PRIMARY KEY,
    item_id     TEXT NOT NULL,                          -- board_items.id or 'studio:<task_id>'
    author      TEXT NOT NULL DEFAULT 'mike',           -- 'mike' | 'claude' | 'gemini'
    body        TEXT NOT NULL,
    created_at  INTEGER NOT NULL
);

CREATE INDEX idx_board_comments_item ON board_comments (item_id, created_at ASC);

-- Seed Overland for the Unreal trial.
INSERT OR IGNORE INTO board_projects (slug, name, kind, repo_path, icon, sort_order, archived, created_at)
VALUES ('overland', 'Overland', 'studio', '', 'unreal', 0, 0, CAST(strftime('%s', 'now') AS INTEGER));
