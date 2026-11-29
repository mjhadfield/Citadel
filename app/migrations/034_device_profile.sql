-- Assign each enrolled device (and optional enrolment link) to a reusable profile.
-- NULL means the built-in "default" profile.
ALTER TABLE devices ADD COLUMN profile_id TEXT;
ALTER TABLE enrol_tokens ADD COLUMN profile_id TEXT;
