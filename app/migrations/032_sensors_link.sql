-- One link can back the Sensors page's embedded iframe (Rust Fleet, :8730).

ALTER TABLE links ADD COLUMN for_sensors INTEGER NOT NULL DEFAULT 0;
