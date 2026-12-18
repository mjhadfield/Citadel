"""Tests for the Unreal / Project Board API, Overland read-only studio bridge, and explicit promotion."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from pathlib import Path

import pytest

from app import board, board_studio, config, db


@pytest.fixture(autouse=True)
def _clean_board():
    with db.db() as con:
        con.execute("DELETE FROM board_scratch_options")
        con.execute("DELETE FROM board_scratch_rounds")
        con.execute("DELETE FROM board_comments")
        con.execute("DELETE FROM board_items")
        con.execute("DELETE FROM board_studio_reviews")
    yield


def _make_fake_overland(tmp_path: Path) -> Path:
    """Create an isolated temporary Overland folder with a real SQLite studio schema and fake tools/studio."""
    root = tmp_path / "Overland"
    state = root / "state"
    (state / "tasks" / "complete").mkdir(parents=True)
    (state / "reviews").mkdir(parents=True)
    main_tools = root / "main" / "tools"
    main_tools.mkdir(parents=True)

    db_path = state / "studio.sqlite"
    con = sqlite3.connect(db_path)
    con.executescript(
        """
        CREATE TABLE task(
          id TEXT PRIMARY KEY, title TEXT NOT NULL, owner TEXT NOT NULL, files TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'open', agent TEXT, branch TEXT, sha TEXT,
          created REAL NOT NULL, updated REAL NOT NULL);
        CREATE TABLE lock(path TEXT PRIMARY KEY, task TEXT NOT NULL, at REAL NOT NULL);
        CREATE TABLE lease(
          name TEXT PRIMARY KEY, agent TEXT, what TEXT, pid INTEGER, started TEXT, unit TEXT, at REAL);
        CREATE TABLE checks(sha TEXT, kind TEXT, ok INTEGER, at REAL, PRIMARY KEY(sha, kind));
        CREATE TABLE review(
          task TEXT, sha TEXT, agent TEXT, verdict TEXT, answered INTEGER DEFAULT 0, file TEXT, at REAL);
        CREATE TABLE ask(
          target TEXT, caller TEXT, task TEXT, pid INTEGER, started TEXT, at REAL);
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        """
    )
    now = time.time()
    con.execute(
        "INSERT INTO task VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("gatwick-rebuild", "Rebuild Gatwick grey box", "claude", json.dumps(["tools/map", "Content/Greybox"]),
         "active", "claude", "claude/gatwick-rebuild", "abc12345deadbeef", now - 300, now - 30),
    )
    con.execute(
        "INSERT INTO task VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("cordon-kit", "Police cordon props", "gemini", json.dumps(["Content/Cordon"]),
         "review", "gemini", "gemini/cordon-kit", "fedcba9876543210", now - 600, now - 60),
    )
    con.execute(
        "INSERT INTO task VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("first-car", "Drive a car", "claude", json.dumps(["Source/Overland/Vehicles"]),
         "landed", "claude", "claude/first-car", "1111222233334444", now - 3600, now - 1800),
    )
    con.execute("INSERT INTO lock VALUES (?,?,?)", ("Content/Greybox", "gatwick-rebuild", now - 25))
    con.execute(
        "INSERT INTO lease VALUES (?,?,?,?,?,?,?)",
        ("machine", "claude", "Unreal Editor", os.getpid(), "now", "overland-editor", now - 5),
    )
    con.execute("INSERT INTO checks VALUES (?,?,?,?)", ("abc12345deadbeef", "build", 1, now - 20))
    con.execute("INSERT INTO checks VALUES (?,?,?,?)", ("abc12345deadbeef", "test", 0, now - 15))
    con.execute(
        "INSERT INTO review VALUES (?,?,?,?,?,?,?)",
        ("cordon-kit", "fedcba9876543210", "claude", "changes", 0, "state/reviews/2026-12-13-claude-cordon-kit.md", now - 40),
    )
    con.commit()
    con.close()

    (state / "tasks" / "gatwick-rebuild.md").write_text(
        "# Rebuild Gatwick grey box\n\n## Done when\n- [x] Layout drawn\n- [ ] Built in editor\n\n"
        "## Handoff\n- **State:** layout drawn, waiting for approval.\n- **Questions for Mike:** is the layout right?\n",
        encoding="utf-8",
    )
    (state / "tasks" / "cordon-kit.md").write_text(
        "# Police cordon props\n\n- [x] Cones built\n- **Questions for Mike:** None.\n",
        encoding="utf-8",
    )
    (state / "tasks" / "complete" / "first-car.md").write_text(
        "# Drive a car\n\n- [x] Enter and exit car\n",
        encoding="utf-8",
    )
    (state / "reviews" / "2026-12-13-claude-cordon-kit.md").write_text(
        "# Review: cordon-kit\n\n- Check LODs on barriers.\n",
        encoding="utf-8",
    )

    # Fake executable tools/studio supporting `new <id> <title> --owner <o> --files <f...>`
    fake_studio = main_tools / "studio"
    fake_studio.write_text(
        "#!/usr/bin/env python3\n"
        "import argparse, json, sqlite3, sys, time\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "sub = p.add_subparsers(dest='cmd', required=True)\n"
        "n = sub.add_parser('new')\n"
        "n.add_argument('id')\n"
        "n.add_argument('title')\n"
        "n.add_argument('--owner', required=True)\n"
        "n.add_argument('--files', nargs='+', required=True)\n"
        "r = sub.add_parser('reopen')\n"
        "r.add_argument('id')\n"
        "r.add_argument('--undo', action='store_true')\n"
        "asg = sub.add_parser('assign')\n"
        "asg.add_argument('id')\n"
        "asg.add_argument('owner')\n"
        "st = sub.add_parser('status')\n"
        "st.add_argument('id')\n"
        "st.add_argument('target')\n"
        "dr = sub.add_parser('drop')\n"
        "dr.add_argument('id')\n"
        "a = p.parse_args()\n"
        "state = Path(__file__).resolve().parents[2] / 'state'\n"
        "con = sqlite3.connect(state / 'studio.sqlite')\n"
        "if a.cmd == 'reopen':\n"
        "    con.execute('CREATE TABLE IF NOT EXISTS sent_back(task TEXT PRIMARY KEY, at REAL)')\n"
        "    con.execute('INSERT OR REPLACE INTO sent_back VALUES(?,?)', (a.id, time.time()))\n"
        "    con.execute('UPDATE task SET status=?, updated=? WHERE id=?',\n"
        "                ('landed' if a.undo else 'open', time.time(), a.id))\n"
        "    con.commit()\n"
        "    raise SystemExit(0)\n"
        "if a.cmd == 'assign':\n"
        "    con.execute('UPDATE task SET status=?, agent=NULL, owner=?, updated=? WHERE id=?',\n"
        "                ('open', a.owner, time.time(), a.id))\n"
        "    con.commit()\n"
        "    raise SystemExit(0)\n"
        "if a.cmd == 'status':\n"
        "    con.execute('CREATE TABLE IF NOT EXISTS sent_back(task TEXT PRIMARY KEY, at REAL)')\n"
        "    if a.target == 'open':\n"
        "        con.execute('DELETE FROM sent_back WHERE task=?', (a.id,))\n"
        "        con.execute('UPDATE task SET status=?, agent=NULL, updated=? WHERE id=?', ('open', time.time(), a.id))\n"
        "    else:\n"
        "        con.execute('INSERT OR REPLACE INTO sent_back VALUES(?,?)', (a.id, time.time()))\n"
        "        con.execute('UPDATE task SET status=?, agent=NULL, updated=? WHERE id=?', ('open', time.time(), a.id))\n"
        "    con.commit()\n"
        "    raise SystemExit(0)\n"
        "if a.cmd == 'drop':\n"
        "    con.execute('UPDATE task SET status=?, updated=? WHERE id=?', ('dropped', time.time(), a.id))\n"
        "    con.execute('DELETE FROM lock WHERE task=?', (a.id,))\n"
        "    con.commit()\n"
        "    raise SystemExit(0)\n"
        "if con.execute('SELECT 1 FROM task WHERE id=?', (a.id,)).fetchone():\n"
        "    print(f\"Task '{a.id}' already exists.\", file=sys.stderr)\n"
        "    raise SystemExit(1)\n"
        "now = time.time()\n"
        "con.execute('INSERT INTO task(id,title,owner,files,created,updated) VALUES(?,?,?,?,?,?)',\n"
        "            (a.id, a.title, a.owner, json.dumps(a.files), now, now))\n"
        "con.commit()\n"
        "con.close()\n"
        "(state / 'tasks' / f'{a.id}.md').write_text(f'# {a.title}\\n')\n"
        "print(f\"Created '{a.id}' for {a.owner}.\")\n",
        encoding="utf-8",
    )
    fake_studio.chmod(fake_studio.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return root


def test_guest_cannot_access_board(guest_client):
    assert guest_client.get("/api/owner/board").status_code == 403
    assert guest_client.post("/api/owner/board/items", json={"title": "Nope"}, headers={"X-Hub": "1"}).status_code == 403
    assert guest_client.get("/api/owner/board/reviews/test.md").status_code == 403
    assert guest_client.get("/api/owner/board/attention").status_code == 403


def test_card_crud_checklists_and_comments(owner_client):
    # Create an idea
    r = owner_client.post("/api/owner/board/items", json={
        "title": "Night zombie waves",
        "stage": "idea",
        "assignee": "claude",
        "priority": "high",
        "tags": ["#Zombies", "Gameplay", "zombies"],
        "body": "## Done when\n- [ ] Spawn manager\n- [ ] Sound cues",
        "files_hint": "Source/Overland/AI",
        "needs_mike": True,
    })
    assert r.status_code == 201, r.text
    item = r.json()["item"]
    assert item["stage"] == "idea"
    assert item["tags"] == ["zombies", "gameplay"]
    assert item["check_done"] == 0 and item["check_total"] == 2
    assert item["needs_mike"] is True
    assert item["suggested_task_id"] == "night-zombie-waves"

    # Toggle first checkbox
    t = owner_client.post(f"/api/owner/board/items/{item['id']}/toggle-check", json={"line_index": 1})
    assert t.status_code == 200
    assert t.json()["item"]["check_done"] == 1

    # Update to spec & done
    u = owner_client.patch(f"/api/owner/board/items/{item['id']}", json={"stage": "spec", "needs_mike": False})
    assert u.status_code == 200
    assert u.json()["item"]["stage"] == "spec"
    assert u.json()["item"]["needs_mike"] is False

    # Add comment as Gemini
    cm = owner_client.post(f"/api/owner/board/items/{item['id']}/comments", json={
        "body": "Fleshed out night lighting mood in spec.",
        "author": "gemini",
        "needs_mike": True,
    })
    assert cm.status_code == 201
    assert cm.json()["item"]["comment_count"] == 1
    assert cm.json()["item"]["needs_mike"] is True
    cid = cm.json()["comment"]["id"]

    # Delete comment & card
    assert owner_client.delete(f"/api/owner/board/comments/{cid}").status_code == 200
    assert owner_client.delete(f"/api/owner/board/items/{item['id']}").status_code == 200
    assert owner_client.get(f"/api/owner/board/items/{item['id']}").status_code == 404


def test_overland_studio_readonly_bridge_and_reviews(owner_client, tmp_path, monkeypatch):
    fake_root = _make_fake_overland(tmp_path)
    monkeypatch.setattr(config, "OVERLAND_DIR", fake_root)

    res = owner_client.get("/api/owner/board?project=overland")
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["studio"]["available"] is True
    assert data["studio"]["lease"]["agent"] == "claude"
    assert len(data["studio"]["locks"]) == 1
    assert data["studio"]["unanswered_reviews"] == 1

    by_task = {i["linked_task_id"]: i for i in data["items"] if i["linked_task_id"]}
    assert by_task["gatwick-rebuild"]["stage"] == "in_progress"
    assert by_task["gatwick-rebuild"]["needs_mike"] is True
    assert by_task["gatwick-rebuild"]["check_done"] == 1
    assert by_task["gatwick-rebuild"]["check_total"] == 2
    assert by_task["gatwick-rebuild"]["studio"]["checks"]["build"]["ok"] is True
    assert by_task["gatwick-rebuild"]["studio"]["checks"]["test"]["ok"] is False

    assert by_task["cordon-kit"]["stage"] == "review"
    assert by_task["cordon-kit"]["needs_mike"] is True
    assert by_task["first-car"]["stage"] == "review"
    assert by_task["first-car"]["studio"]["status"] == "landed"
    assert by_task["first-car"]["studio"]["reviewed_at"] is None

    # Comments work on studio-originated tasks (via studio:<id> or bare task id)
    cm = owner_client.post("/api/owner/board/items/studio:gatwick-rebuild/comments", json={
        "body": "Layout approved — build it!",
        "author": "mike",
    })
    assert cm.status_code == 201
    assert cm.json()["item"]["comment_count"] == 1

    # Direct title edit / moving studio-only task to planning / deleting studio tasks are blocked cleanly
    assert owner_client.patch("/api/owner/board/items/studio:gatwick-rebuild", json={"title": "Renamed"}).status_code == 409
    assert owner_client.patch("/api/owner/board/items/studio:gatwick-rebuild", json={"stage": "spec"}).status_code == 409
    assert owner_client.delete("/api/owner/board/items/studio:gatwick-rebuild").status_code == 409

    # Review file read works and blocks path traversal / invalid names
    rev = owner_client.get("/api/owner/board/reviews/2026-12-13-claude-cordon-kit.md")
    assert rev.status_code == 200
    assert "Check LODs" in rev.json()["body"]
    assert owner_client.get("/api/owner/board/reviews/not-markdown.txt").status_code == 400
    assert owner_client.get("/api/owner/board/reviews/..%2F..%2Fetc%2Fpasswd").status_code in (400, 404)


@pytest.mark.parametrize("agent", ["gemini", "codex", "unassigned"])
def test_explicit_promote_to_overland_creates_single_linked_card(owner_client, tmp_path, monkeypatch, agent):
    fake_root = _make_fake_overland(tmp_path)
    monkeypatch.setattr(config, "OVERLAND_DIR", fake_root)

    # Create a spec in Citadel
    created = owner_client.post("/api/owner/board/items", json={
        "title": "Dynamic weather system",
        "stage": "spec",
        "assignee": agent,
        "files_hint": "Content/Weather, Source/Overland/Weather",
        "body": "## Goal\nRain and fog transitions.\n\n## Done when\n- [ ] Fog density curve",
    }).json()["item"]

    # Reject path traversal in files
    bad = owner_client.post(f"/api/owner/board/items/{created['id']}/promote", json={
        "task_id": "dynamic-weather",
        "owner": agent,
        "files": ["../outside"],
    })
    assert bad.status_code == 400

    # Promote cleanly via fake tools/studio
    prom = owner_client.post(f"/api/owner/board/items/{created['id']}/promote", json={
        "task_id": "dynamic-weather",
        "owner": agent,
        "files": ["Content/Weather", "Source/Overland/Weather"],
    })
    assert prom.status_code == 200, prom.text
    merged = prom.json()["item"]
    assert merged["source"] == "linked"
    assert merged["linked_task_id"] == "dynamic-weather"
    assert merged["stage"] == "ready"

    # Spec body was written to state/tasks/dynamic-weather.md
    task_md = (fake_root / "state" / "tasks" / "dynamic-weather.md").read_text(encoding="utf-8")
    assert "Rain and fog transitions." in task_md
    assert "**Task:** `dynamic-weather`" in task_md

    # Board shows ONE merged card for dynamic-weather (no duplicate!)
    all_items = owner_client.get("/api/owner/board?project=overland").json()["items"]
    matches = [i for i in all_items if i["linked_task_id"] == "dynamic-weather"]
    assert len(matches) == 1
    assert matches[0]["id"] == created["id"]

    # The card shows the task file now, so changing Citadel's hidden copy is refused; the rest of the card still changes
    url = f"/api/owner/board/items/{created['id']}"
    for refused in (owner_client.patch(url, json={"body": "New spec"}), owner_client.post(f"{url}/toggle-check", json={"line_index": 4})):
        assert refused.status_code == 400
        assert "state/tasks/dynamic-weather.md" in refused.json()["detail"]
    assert owner_client.patch(url, json={"priority": "high"}).json()["item"]["priority"] == "high"

    # Double promotion refused
    again = owner_client.post(f"/api/owner/board/items/{created['id']}/promote", json={
        "task_id": "dynamic-weather-2",
        "owner": agent,
        "files": ["Content/Weather"],
    })
    assert again.status_code == 409


def test_a_timed_out_studio_command_is_stopped(owner_client, tmp_path, monkeypatch):
    fake_root = _make_fake_overland(tmp_path)
    monkeypatch.setattr(config, "OVERLAND_DIR", fake_root)
    monkeypatch.setattr(board_studio, "STUDIO_TIMEOUT", 0.3)
    late = tmp_path / "late"
    (fake_root / "main" / "tools" / "studio").write_text(f"#!/usr/bin/env python3\nimport time\ntime.sleep(1)\nopen({str(late)!r}, 'w')\n")
    card = owner_client.post("/api/owner/board/items", json={"title": "Slow", "stage": "spec"}).json()["item"]
    res = owner_client.post(f"/api/owner/board/items/{card['id']}/promote", json={"task_id": "slow-one", "owner": "claude", "files": ["Docs"]})
    assert "timed out" in res.json()["detail"]
    time.sleep(1.2)
    assert not late.exists()


def test_landed_studio_tasks_wait_in_review_until_marked_done(owner_client, tmp_path, monkeypatch):
    fake_root = _make_fake_overland(tmp_path)
    monkeypatch.setattr(config, "OVERLAND_DIR", fake_root)

    # 1) Studio-only landed task (`first-car`) starts in Review, not Done.
    item = owner_client.get("/api/owner/board/items/studio:first-car").json()["item"]
    assert item["stage"] == "review"
    assert item["studio"]["status"] == "landed"
    assert item["studio"]["reviewed_at"] is None

    # Moving a landed studio task back to planning or editing other fields is refused.
    assert owner_client.patch("/api/owner/board/items/studio:first-car", json={"stage": "ready"}).status_code == 409
    assert owner_client.patch("/api/owner/board/items/studio:first-car", json={"title": "Renamed"}).status_code == 409

    # Mike marks it Done (works via studio:<id> or bare task id) and can move it back to Review.
    done_res = owner_client.patch("/api/owner/board/items/first-car", json={"stage": "done"})
    assert done_res.status_code == 200, done_res.text
    assert done_res.json()["item"]["stage"] == "done"
    assert done_res.json()["item"]["studio"]["reviewed_at"] is not None

    back_res = owner_client.patch("/api/owner/board/items/studio:first-car", json={"stage": "review"})
    assert back_res.status_code == 200, back_res.text
    assert back_res.json()["item"]["stage"] == "review"
    assert back_res.json()["item"]["studio"]["reviewed_at"] is None

    # 2) Linked Citadel card promoted to Overland: blocked while active/open, allowed Review <-> Done once landed.
    created = owner_client.post("/api/owner/board/items", json={
        "title": "Police siren audio",
        "stage": "spec",
        "assignee": "gemini",
        "files_hint": "Content/Audio",
        "needs_mike": True,
    }).json()["item"]
    owner_client.post(f"/api/owner/board/items/{created['id']}/promote", json={
        "task_id": "police-siren",
        "owner": "gemini",
        "files": ["Content/Audio"],
    })
    # Moving an open studio task straight to Review is refused; once landed, Review <-> Done works cleanly.
    assert owner_client.patch(f"/api/owner/board/items/{created['id']}", json={"stage": "review"}).status_code == 409

    # Simulate `tools/studio land police-siren` in Overland's studio.sqlite.
    con = sqlite3.connect(fake_root / "state" / "studio.sqlite")
    con.execute("UPDATE task SET status = 'landed' WHERE id = 'police-siren'")
    con.commit()
    con.close()

    landed = owner_client.get(f"/api/owner/board/items/{created['id']}").json()["item"]
    assert landed["source"] == "linked"
    assert landed["stage"] == "review"
    assert landed["studio"]["status"] == "landed"

    assert owner_client.patch(f"/api/owner/board/items/{created['id']}", json={"stage": "ready"}).status_code == 409
    signed = owner_client.patch(f"/api/owner/board/items/{created['id']}", json={"stage": "done"})
    assert signed.status_code == 200, signed.text
    assert signed.json()["item"]["stage"] == "done"
    assert signed.json()["item"]["needs_mike"] is False

    reopened = owner_client.patch(f"/api/owner/board/items/{created['id']}", json={"stage": "review"})
    assert reopened.status_code == 200
    assert reopened.json()["item"]["stage"] == "review"

    # 3) Dropped tasks stay Done (archived), not Review.
    con = sqlite3.connect(fake_root / "state" / "studio.sqlite")
    con.execute("UPDATE task SET status = 'dropped' WHERE id = 'cordon-kit'")
    con.commit()
    con.close()
    dropped = owner_client.get("/api/owner/board/items/studio:cordon-kit").json()["item"]
    assert dropped["stage"] == "done"
    assert dropped["archived"] is True


def test_landed_task_goes_back_to_in_progress(owner_client, tmp_path, monkeypatch):
    fake_root = _make_fake_overland(tmp_path)
    monkeypatch.setattr(config, "OVERLAND_DIR", fake_root)
    url = "/api/owner/board/items/studio:first-car"

    def move(stage):
        return owner_client.patch(url, json={"stage": stage})

    # Sent back from Done: shows In Progress although nobody has claimed it yet, and can be undone.
    assert move("done").status_code == 200
    res = move("in_progress")
    assert res.status_code == 200, res.text
    assert res.json()["item"]["stage"] == "in_progress"
    assert res.json()["item"]["studio"]["sent_back"] is True
    assert move("done").status_code == 409
    assert move("review").json()["item"]["stage"] == "review"
    assert move("in_progress").status_code == 200

    # Once claimed it is the agent's, and Citadel cannot move it.
    def studio_sql(sql, *args):
        con = sqlite3.connect(fake_root / "state" / "studio.sqlite")
        con.execute(sql, args)
        con.commit()
        con.close()

    studio_sql("UPDATE task SET status = 'active' WHERE id = 'first-car'")
    assert move("review").status_code == 409

    # Landed again after an old sign-off: it needs a new review, so it must not jump to Done.
    with db.db() as con:
        con.execute("INSERT INTO board_studio_reviews VALUES ('first-car', ?)", (int(time.time()) - 60,))
    studio_sql("UPDATE task SET status = 'landed', updated = ? WHERE id = 'first-car'", time.time())
    assert owner_client.get(url).json()["item"]["stage"] == "review"


def test_review_needs_mike_and_alerts_once_per_landing(owner_client, tmp_path, monkeypatch):
    fake_root = _make_fake_overland(tmp_path)
    monkeypatch.setattr(config, "OVERLAND_DIR", fake_root)

    def waiting():
        return {i["id"]: i for i in owner_client.get("/api/owner/board/attention").json()["items"]}

    owner_client.post("/api/owner/board/items/studio:first-car/comments", json={
        "author": "claude", "body": "What's new: you can drive.\n\nPlease check:\n- Steering\n- Brakes\n\nThe horn is silent."})
    item = owner_client.get("/api/owner/board/items/studio:first-car").json()["item"]
    assert item["needs_mike"] is True and item["area"] == "Vehicles"
    assert item["review"]["news"] == "you can drive.\n\nThe horn is silent."
    assert item["review"]["check"] == ["Steering", "Brakes"]

    first = waiting()
    assert first["studio:first-car"]["alert"] is True
    assert first["studio:first-car"]["text"] == "Steering; Brakes"
    assert first["studio:gatwick-rebuild"]["kind"] == "question"

    # Submitted but not on main: it counts as waiting, without an alert.
    con = sqlite3.connect(fake_root / "state" / "studio.sqlite")
    con.execute("DELETE FROM review")
    con.commit()
    assert waiting()["studio:cordon-kit"]["alert"] is False

    # Landing again is a new occasion; signing it off ends it.
    con.execute("UPDATE task SET updated = updated + 600 WHERE id = 'first-car'")
    con.commit()
    con.close()
    assert waiting()["studio:first-car"]["key"] != first["studio:first-car"]["key"]
    con = sqlite3.connect(fake_root / "state" / "studio.sqlite")
    con.execute("UPDATE task SET updated = updated - 600 WHERE id = 'first-car'")
    con.commit()
    con.close()
    owner_client.patch("/api/owner/board/items/studio:first-car", json={"stage": "done"})
    assert "studio:first-car" not in waiting()

    # The page's own board leaves completed specs out; opening one fetches it whole.
    lite = {i["id"]: i for i in owner_client.get("/api/owner/board?lite=1").json()["items"]}["studio:first-car"]
    assert lite["trimmed"] and not lite["body"] and lite["check_total"] == 1
    assert "Enter and exit" in owner_client.get("/api/owner/board/items/studio:first-car").json()["item"]["body"]


def test_summary_in_one_line_and_areas():
    note = [{"author": "claude", "created_at": 1, "body": "On main. Press Play. Please check: the reload, and the sway."},
            {"author": "mike", "created_at": 2, "body": "Thanks"}]
    assert board.review_summary(note)["check"] == ["The reload, and the sway."]
    assert board.review_summary(note[1:]) is None
    assert board.area_of(["feature", "gameplay", "vehicles"], []) == "Gameplay"
    assert board.area_of([], ["docs/assets.md", "Content/Maps"]) == "World"
    assert board.area_of([], ["tools/studio"]) == "Project"


def test_scratchpad_guest_blocked(guest_client):
    assert guest_client.get("/api/owner/board/scratch").status_code == 403
    assert guest_client.post("/api/owner/board/scratch", json={"title": "Nope"}, headers={"X-Hub": "1"}).status_code == 403


def test_scratchpad_round_media_verdicts_attention_and_incorporate(owner_client):
    from app import board_scratch

    # Create a board card to link against
    card = owner_client.post("/api/owner/board/items", json={
        "title": "Audio: Vehicles & UK Ambience",
        "stage": "in_progress",
        "assignee": "gemini",
        "tags": ["audio"],
    }).json()["item"]

    # Create a scratchpad round linked to that card
    r = owner_client.post("/api/owner/board/scratch", json={
        "title": "Car engine loop & UK horn options",
        "item_id": card["id"],
        "prompt": "Need 2 warmer engine loops and 1 horn.",
        "assignee": "gemini",
        "status": "request",
        "created_by": "mike",
    })
    assert r.status_code == 201, r.text
    rnd = r.json()["round"]
    rid = rnd["id"]
    assert rnd["item_id"] == card["id"]
    assert rnd["item_title"] == "Audio: Vehicles & UK Ambience"
    assert rnd["status"] == "request"

    # Upload an audio option (WAV) and an image option (PNG) and a text option
    wav_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 28
    u1 = owner_client.post(
        f"/api/owner/board/scratch/{rid}/options/upload",
        content=wav_bytes,
        headers={
            "X-Filename": "engine_warm_a.wav",
            "X-Label": "Option A: Warm 4-cyl idle",
            "X-Notes": "Freesound CC0 loop",
            "X-Author": "gemini",
        },
    )
    assert u1.status_code == 201, u1.text
    opt_a = u1.json()["option"]
    assert opt_a["kind"] == "audio"
    assert opt_a["mime_type"] == "audio/wav"
    assert opt_a["file_url"] == f"/api/owner/board/scratch/files/{opt_a['id']}"

    # SVG must never be served inline (XSS defence in depth)
    u_svg = owner_client.post(
        f"/api/owner/board/scratch/{rid}/options/upload",
        content=b"<svg><script>alert(1)</script></svg>",
        headers={"X-Filename": "sketch.svg", "X-Label": "Vector sketch", "X-Author": "claude"},
    )
    assert u_svg.status_code == 201
    opt_svg = u_svg.json()["option"]
    assert opt_svg["kind"] == "file"
    f_svg = owner_client.get(opt_svg["file_url"])
    assert f_svg.status_code == 200
    assert "attachment" in f_svg.headers["content-disposition"]
    assert "sandbox" in f_svg.headers["content-security-policy"]
    assert f_svg.headers["x-content-type-options"] == "nosniff"

    # Empty upload rejected
    assert owner_client.post(
        f"/api/owner/board/scratch/{rid}/options/upload",
        content=b"",
        headers={"X-Filename": "empty.wav"},
    ).status_code == 400

    # Audio serves inline cleanly
    f_wav = owner_client.get(opt_a["file_url"])
    assert f_wav.status_code == 200
    assert f_wav.content == wav_bytes
    assert "inline" in f_wav.headers["content-disposition"]

    # Add a text/design option
    u2 = owner_client.post(f"/api/owner/board/scratch/{rid}/options", json={
        "label": "Option B: Deeper dual-tone horn",
        "notes": "Classic UK hatchback horn",
        "added_by": "gemini",
    })
    assert u2.status_code == 201
    opt_b = u2.json()["option"]
    assert opt_b["kind"] == "text"

    # Mark ready for Mike -> appears in board.attention() and board card scratch_review count
    ready = owner_client.patch(f"/api/owner/board/scratch/{rid}", json={"status": "review"})
    assert ready.status_code == 200
    assert ready.json()["round"]["status"] == "review"

    att = owner_client.get("/api/owner/board/attention").json()["items"]
    sc_att = [a for a in att if a["kind"] == "scratch" and a["id"] == rid]
    assert len(sc_att) == 1
    assert sc_att[0]["alert"] is True

    board_snap = owner_client.get("/api/owner/board").json()
    assert board_snap["scratch_counts"]["review"] == 1
    card_row = next(i for i in board_snap["items"] if i["id"] == card["id"])
    assert card_row["scratch_review"] == 1 and card_row["scratch_open"] == 1

    # Multi-pick verdicts + per-option notes
    p1 = owner_client.patch(f"/api/owner/board/scratch/options/{opt_a['id']}", json={
        "verdict": "pick", "feedback": "Great warm idle loop",
    })
    assert p1.status_code == 200
    p2 = owner_client.patch(f"/api/owner/board/scratch/options/{opt_b['id']}", json={
        "verdict": "pick", "feedback": "Spot on for the horn",
    })
    assert p2.status_code == 200
    p3 = owner_client.patch(f"/api/owner/board/scratch/options/{opt_svg['id']}", json={
        "verdict": "reject", "feedback": "Not needed",
    })
    assert p3.status_code == 200
    assert p3.json()["round"]["pick_count"] == 2
    assert p3.json()["round"]["reject_count"] == 1

    # Incorporate picks -> marks decided, clears attention alert, and posts structured summary to linked card
    inc = owner_client.post(f"/api/owner/board/scratch/{rid}/incorporate", json={
        "status": "decided",
        "feedback": "Go ahead and wire both picks into AOverlandCar.",
        "post_to_card": True,
    })
    assert inc.status_code == 200, inc.text
    assert inc.json()["round"]["status"] == "decided"
    assert inc.json()["comment"] is not None
    assert "Option A: Warm 4-cyl idle" in inc.json()["comment"]["body"]
    assert "Option B: Deeper dual-tone horn" in inc.json()["comment"]["body"]
    assert "Go ahead and wire both picks" in inc.json()["comment"]["body"]

    att_after = owner_client.get("/api/owner/board/attention").json()["items"]
    assert not any(a["id"] == rid for a in att_after)

    # Deleting the linked board card unlinks the scratchpad round without deleting it
    assert owner_client.delete(f"/api/owner/board/items/{card['id']}").status_code == 200
    assert owner_client.get(f"/api/owner/board/scratch/{rid}").json()["round"]["item_id"] == ""

    # Deleting the round cleans up stored media files on disk
    stored_files = list(board_scratch.scratch_dir().glob("o-*"))
    assert len(stored_files) >= 2
    assert owner_client.delete(f"/api/owner/board/scratch/{rid}").status_code == 200
    assert owner_client.get(f"/api/owner/board/scratch/{rid}").status_code == 404
    assert not any(f.exists() for f in stored_files)


def test_reassign_and_manual_stage_on_ready_and_in_progress_studio_tasks(owner_client, tmp_path, monkeypatch):
    fake_root = _make_fake_overland(tmp_path)
    monkeypatch.setattr(config, "OVERLAND_DIR", fake_root)

    # 1) Active studio-only task (`gatwick-rebuild`, claude) can be reassigned to gemini and moved back to Ready.
    reassigned = owner_client.patch(
        "/api/owner/board/items/studio:gatwick-rebuild",
        json={"assignee": "gemini"},
    )
    assert reassigned.status_code == 200, reassigned.text
    assert reassigned.json()["item"]["assignee"] == "gemini"
    assert reassigned.json()["item"]["stage"] == "ready"

    # Reassigning to unassigned maps cleanly to studio's `any`.
    unassigned = owner_client.patch(
        "/api/owner/board/items/studio:gatwick-rebuild",
        json={"assignee": "unassigned"},
    )
    assert unassigned.status_code == 200, unassigned.text
    assert unassigned.json()["item"]["assignee"] == "unassigned"

    # Ready -> In progress -> Ready via `tools/studio status`.
    to_prog = owner_client.patch("/api/owner/board/items/studio:gatwick-rebuild", json={"stage": "in_progress"})
    assert to_prog.status_code == 200, to_prog.text
    assert to_prog.json()["item"]["stage"] == "in_progress"

    back_ready = owner_client.patch("/api/owner/board/items/studio:gatwick-rebuild", json={"stage": "ready"})
    assert back_ready.status_code == 200, back_ready.text
    assert back_ready.json()["item"]["stage"] == "ready"

    # Landed tasks cannot be reassigned.
    assert owner_client.patch("/api/owner/board/items/studio:first-car", json={"assignee": "gemini"}).status_code == 409

    # 2) Linked card promoted to Ready can be reassigned, then demoted back to Spec preserving task body & notes.
    card = owner_client.post("/api/owner/board/items", json={
        "title": "Airfield props",
        "stage": "spec",
        "assignee": "gemini",
        "files_hint": "Content/Gatwick",
        "body": "## Goal\nInitial spec.\n",
    }).json()["item"]
    prom = owner_client.post(f"/api/owner/board/items/{card['id']}/promote", json={
        "task_id": "airfield-props",
        "owner": "gemini",
        "files": ["Content/Gatwick"],
    })
    assert prom.status_code == 200, prom.text

    # Simulate an edit to state/tasks/airfield-props.md and a note on studio:airfield-props before demoting.
    (fake_root / "state" / "tasks" / "airfield-props.md").write_text("# Airfield props\n\nUpdated details.\n", encoding="utf-8")
    cm_res = owner_client.post("/api/owner/board/items/studio:airfield-props/comments", json={"body": "Hold for piers", "author": "mike"})
    assert cm_res.status_code == 201, cm_res.text

    reass_linked = owner_client.patch(f"/api/owner/board/items/{card['id']}", json={"assignee": "claude"})
    assert reass_linked.status_code == 200, reass_linked.text
    assert reass_linked.json()["item"]["assignee"] == "claude"

    # Demote via bare task slug back to Spec -> returns the unlinked Citadel card with preserved body & comment!
    demoted = owner_client.patch("/api/owner/board/items/airfield-props", json={"stage": "spec"})
    assert demoted.status_code == 200, demoted.text
    item = demoted.json()["item"]
    assert item["id"] == card["id"]
    assert item["source"] == "board"
    assert item["stage"] == "spec"
    assert item["linked_task_id"] == ""
    assert "Updated details." in item["body"]
    assert any(c["body"] == "Hold for piers" for c in item["comments"])
    # Dropped studio duplicate is hidden from default board view.
    board_ids = [i["id"] for i in owner_client.get("/api/owner/board?project=overland").json()["items"]]
    assert card["id"] in board_ids
    assert "studio:airfield-props" not in board_ids
