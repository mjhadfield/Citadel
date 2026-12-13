-- Track Mike's retroactive review sign-off for landed Overland studio tasks.
-- Citadel never writes Overland's studio.sqlite, so Done sign-off lives here.

CREATE TABLE board_studio_reviews (
    task_id     TEXT PRIMARY KEY,
    reviewed_at INTEGER NOT NULL
);
