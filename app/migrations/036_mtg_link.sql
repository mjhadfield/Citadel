-- One link can back the MTG page's embedded iframe (MTG Companion, :8750).

ALTER TABLE links ADD COLUMN for_mtg INTEGER NOT NULL DEFAULT 0;
