"""Autostart projects: started once per boot, and the Services card's Start all / Stop all (app/autostart.py).
procs is faked throughout, so nothing here touches systemd."""
import asyncio
import json

import pytest

from app import autostart, db, procs


@pytest.fixture()
def fake_procs(monkeypatch):
    running: set[str] = set()
    calls: list[tuple[str, str]] = []

    async def active_units():
        return {procs.unit(s) for s in running}

    async def start(project):
        if project["slug"] == "broken":
            raise procs.ProcError("no such folder")
        calls.append(("start", project["slug"]))
        running.add(project["slug"])

    async def stop(slug):
        calls.append(("stop", slug))
        running.discard(slug)

    monkeypatch.setattr(procs, "active_units", active_units)
    monkeypatch.setattr(procs, "start", start)
    monkeypatch.setattr(procs, "stop", stop)
    return running, calls


@pytest.fixture()
def projects(client):
    rows = [("auto-a", 1, 1), ("auto-b", 1, 1), ("image-server", 0, 1), ("hidden-auto", 1, 0)]
    with db.db() as con:
        con.execute("UPDATE projects SET autostart = 0")
        for slug, auto, enabled in rows:
            con.execute("INSERT INTO projects (slug, name, kind, cwd, start_argv, autostart, enabled) VALUES (?, ?, 'desktop', '/tmp', ?, ?, ?)",
                        (slug, slug.title(), json.dumps(["true"]), auto, enabled))
    yield
    with db.db() as con:
        con.execute("DELETE FROM projects WHERE slug IN (?, ?, ?, ?, 'broken')", tuple(r[0] for r in rows))
        con.execute("DELETE FROM widget_settings WHERE widget = ?", (autostart.KEY,))


def test_start_and_stop_all_only_touch_autostart_projects(owner_client, projects, fake_procs):
    running, calls = fake_procs
    running.add("image-server")
    r = owner_client.post("/api/owner/projects/start-all")
    assert r.status_code == 200 and r.json() == {"done": ["auto-a", "auto-b"], "errors": []}
    assert owner_client.post("/api/owner/projects/start-all").json()["done"] == []   # already running: nothing to do
    r = owner_client.post("/api/owner/projects/stop-all")
    assert sorted(r.json()["done"]) == ["auto-a", "auto-b"]
    assert running == {"image-server"}                       # left alone by Stop all
    assert ("start", "hidden-auto") not in calls             # hidden projects aren't started


def test_one_failure_does_not_stop_the_rest(owner_client, projects, fake_procs):
    with db.db() as con:
        con.execute("INSERT INTO projects (slug, name, kind, cwd, start_argv, autostart, sort) VALUES ('broken', 'Broken', 'desktop', '/tmp', '[\"true\"]', 1, -1)")
    r = owner_client.post("/api/owner/projects/start-all").json()
    assert r["done"] == ["auto-a", "auto-b"] and r["errors"] == ["Broken: no such folder"]


def test_boot_start_runs_once_per_boot(client, projects, fake_procs):
    running, calls = fake_procs
    assert asyncio.run(autostart.start_for_boot("boot-1")) is True
    assert running == {"auto-a", "auto-b"}
    running.clear()                                          # Mike stops them, then the hub restarts in the same boot
    assert asyncio.run(autostart.start_for_boot("boot-1")) is False
    assert running == set()
    assert asyncio.run(autostart.start_for_boot("boot-2")) is True   # the next boot starts them again
    assert running == {"auto-a", "auto-b"}


def test_autostart_round_trips_through_settings(owner_client, tmp_path):
    body = {"slug": "pytest-auto", "name": "Auto", "kind": "desktop", "cwd": str(tmp_path), "command": "true", "autostart": True}
    assert owner_client.post("/api/owner/projects", json=body).status_code == 201
    try:
        cfg = next(p for p in owner_client.get("/api/owner/config").json()["projects"] if p["slug"] == "pytest-auto")
        assert cfg["autostart"] is True
        assert owner_client.put("/api/owner/projects/pytest-auto", json={**body, "autostart": False}).status_code == 200
        state = next(p for p in owner_client.get("/api/owner/state").json()["projects"] if p["slug"] == "pytest-auto")
        assert state["autostart"] is False
    finally:
        owner_client.delete("/api/owner/projects/pytest-auto")
