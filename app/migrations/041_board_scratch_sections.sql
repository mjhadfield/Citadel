-- Board Scratchpad rework (b-0b0f74d9): dedicated Audio/Visual sections, round kinds, pick modes, and option metadata.

ALTER TABLE board_scratch_rounds ADD COLUMN section TEXT NOT NULL DEFAULT 'visual';
ALTER TABLE board_scratch_rounds ADD COLUMN round_kind TEXT NOT NULL DEFAULT 'options';
ALTER TABLE board_scratch_rounds ADD COLUMN pick_mode TEXT NOT NULL DEFAULT 'single';

ALTER TABLE board_scratch_options ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}';

-- Backfill section from existing option media kinds so existing audio rounds land in 'audio' (or 'mixed').
UPDATE board_scratch_rounds
SET section = CASE
    WHEN EXISTS (SELECT 1 FROM board_scratch_options o WHERE o.round_id = board_scratch_rounds.id AND o.kind = 'audio')
     AND EXISTS (SELECT 1 FROM board_scratch_options o WHERE o.round_id = board_scratch_rounds.id AND o.kind IN ('image', 'video'))
        THEN 'mixed'
    WHEN EXISTS (SELECT 1 FROM board_scratch_options o WHERE o.round_id = board_scratch_rounds.id AND o.kind = 'audio')
        THEN 'audio'
    ELSE 'visual'
END;

CREATE INDEX idx_board_scratch_rounds_section ON board_scratch_rounds (project_slug, section, status, updated_at DESC);
