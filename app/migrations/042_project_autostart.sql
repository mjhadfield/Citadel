-- Autostart: Citadel starts the project once per boot, and the Services card's Start all / Stop all act on these
-- projects (Mike, 2026-12-17). Turned on for every web project in Services except the Odysseus image server, which
-- Mike starts only when he needs it.
ALTER TABLE projects ADD COLUMN autostart INTEGER NOT NULL DEFAULT 0;
UPDATE projects SET autostart = 1 WHERE kind = 'web' AND enabled = 1 AND show_projects = 1 AND slug <> 'odysseus-diffusion';
