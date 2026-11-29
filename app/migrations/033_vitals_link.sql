-- One link can back the Vitals page's embedded iframe (Vitals health, nutrition & workouts, :8740).

ALTER TABLE links ADD COLUMN for_vitals INTEGER NOT NULL DEFAULT 0;
