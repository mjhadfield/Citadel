-- One link can back the StarBridge page's embedded iframe (StarBridge, Star Citizen telemetry cockpit, :8780).

ALTER TABLE links ADD COLUMN for_starbridge INTEGER NOT NULL DEFAULT 0;
