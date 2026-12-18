-- Agents tab on #unreal (app/board_agents.py): Citadel's own copy of what the Overland agents did, read from their
-- session transcripts, so the record outlives the agents' own clean-ups.
CREATE TABLE agent_sessions (
    id          TEXT PRIMARY KEY,            -- Claude session uuid, or "<session>:<agent id>" for a subagent
    agent       TEXT NOT NULL,               -- claude | gemini
    kind        TEXT NOT NULL DEFAULT 'session', -- session | subagent
    parent_id   TEXT,
    source_path TEXT NOT NULL UNIQUE,
    read_offset INTEGER NOT NULL DEFAULT 0,  -- bytes of the transcript already read (whole lines only)
    source_size INTEGER NOT NULL DEFAULT 0,
    title       TEXT NOT NULL DEFAULT '',
    cwd         TEXT NOT NULL DEFAULT '',
    branch      TEXT NOT NULL DEFAULT '',
    task_id     TEXT NOT NULL DEFAULT '',    -- Overland tools/studio task
    card_ids    TEXT NOT NULL DEFAULT '[]',  -- Citadel board card ids it mentions (b-xxxxxxxx)
    model       TEXT NOT NULL DEFAULT '',
    plan_json   TEXT NOT NULL DEFAULT '[]',  -- its latest task list
    last_text   TEXT NOT NULL DEFAULT '',
    n_events    INTEGER NOT NULL DEFAULT 0,
    n_images    INTEGER NOT NULL DEFAULT 0,
    started_at  REAL NOT NULL DEFAULT 0,
    updated_at  REAL NOT NULL DEFAULT 0
);
CREATE INDEX idx_agent_sessions_updated ON agent_sessions(updated_at);

CREATE TABLE agent_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES agent_sessions(id) ON DELETE CASCADE,
    ts         REAL NOT NULL DEFAULT 0,
    kind       TEXT NOT NULL,                -- prompt | say | think | tool | plan | image | agent | note | wrap
    tool       TEXT NOT NULL DEFAULT '',
    tool_id    TEXT NOT NULL DEFAULT '',
    title      TEXT NOT NULL DEFAULT '',
    body       TEXT NOT NULL DEFAULT '',
    result     TEXT NOT NULL DEFAULT '',
    is_error   INTEGER NOT NULL DEFAULT 0,
    image      TEXT NOT NULL DEFAULT ''      -- stored file name in DATA_DIR/board_agents
);
CREATE INDEX idx_agent_events_session ON agent_events(session_id, id);
CREATE INDEX idx_agent_events_tool ON agent_events(session_id, tool_id);
CREATE INDEX idx_agent_events_image ON agent_events(image) WHERE image != '';
