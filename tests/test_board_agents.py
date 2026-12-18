"""Agents tab (app/board_agents.py): reading Overland agents' Claude Code and Antigravity (Gemini) transcripts."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 64
PNG = base64.b64encode(PNG_BYTES).decode()


@pytest.fixture()
def transcripts(owner_client, tmp_path, monkeypatch):
    from app import board_agents, config, db

    overland = tmp_path / "Overland"
    root = tmp_path / "claude-projects"
    brain = tmp_path / "gemini-brain"
    monkeypatch.setattr(config, "OVERLAND_DIR", overland)
    monkeypatch.setattr(config, "CLAUDE_PROJECTS_DIR", root)
    monkeypatch.setattr(config, "GEMINI_BRAIN_DIR", brain)
    board_agents._gemini_probe_cache.clear()
    folder = root / board_agents._encode(overland / "claude")
    folder.mkdir(parents=True)
    brain.mkdir(parents=True)
    (root / "-home-mike-Projects-Other").mkdir()   # another project's sessions are never read
    (root / "-home-mike-Projects-Other" / "x.jsonl").write_text(json.dumps({"type": "user", "message": {"content": "secret"}}) + "\n")
    with db.db() as con:
        con.execute("DELETE FROM agent_events")
        con.execute("DELETE FROM agent_sessions")
    yield folder
    with db.db() as con:
        con.execute("DELETE FROM agent_events")
        con.execute("DELETE FROM agent_sessions")
    board_agents._gemini_probe_cache.clear()


def _line(**d) -> str:
    return json.dumps(d) + "\n"


def _write(path: Path, *lines: str) -> None:
    with path.open("a") as fh:
        fh.writelines(lines)


def test_ingest_reads_steps_plans_images_and_links(owner_client, transcripts):
    f = transcripts / "s1.jsonl"
    ts = "2026-12-17T22:29:08.000Z"
    common = {"timestamp": ts, "cwd": "/x/Overland/claude", "gitBranch": "claude/drivable-bronco-m8"}
    _write(f,
           _line(type="custom-title", customTitle="Overland task b-92108010"),
           _line(type="user", origin={"kind": "human"}, message={"content": "Please pick up b-92108010"}, **common),
           _line(type="assistant", message={"model": "claude-opus-5-5", "content": [
               {"type": "thinking", "thinking": "", "signature": "x"},
               {"type": "thinking", "thinking": "Checking the car scale first."},
               {"type": "text", "text": "Found the card."},
               {"type": "tool_use", "id": "t1", "name": "mcp__ccd_turn__update_plan", "input": {"intro": "Build cars", "items": [
                   {"content": "Import", "status": "in_progress"}, {"content": "Test", "status": "pending"}]}},
               {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "tools/studio claim drivable-bronco-m8", "description": "Claim the task"}},
               {"type": "tool_use", "id": "t3", "name": "Read", "input": {"file_path": "/tmp/renders/m8_rear.png"}},
           ]}, **common),
           _line(type="user", message={"content": [
               {"type": "tool_result", "tool_use_id": "t2", "content": "claimed", "is_error": False},
               {"type": "tool_result", "tool_use_id": "t3", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}]},
           ]}, **common),
           _line(type="assistant", message={"content": [{"type": "tool_use", "id": "t4", "name": "mcp__ccd_turn__update_plan", "input": {"advance": True}}]}, **common),
           '{"type":"assistant","message":')   # a line still being written is left for next time

    r = owner_client.get("/api/owner/board/agents/sessions")
    assert r.status_code == 200
    sessions = r.json()["sessions"]
    assert [s["id"] for s in sessions] == ["s1"]
    s = sessions[0]
    assert s["title"] == "Overland task b-92108010"
    assert s["task_id"] == "drivable-bronco-m8" and s["card_ids"] == ["b-92108010"]
    assert s["model"] == "claude-opus-5-5" and s["n_images"] == 1
    assert [t["status"] for t in s["plan"]] == ["intro", "completed", "in_progress"]

    ev = owner_client.get("/api/owner/board/agents/sessions/s1/events").json()["events"]
    kinds = [e["kind"] for e in ev]
    assert kinds == ["prompt", "think", "say", "plan", "tool", "tool", "image"]
    bash = ev[4]
    assert bash["title"] == "Claim the task" and bash["result"] == "claimed"
    img = ev[-1]
    assert img["title"] == "m8_rear.png"
    got = owner_client.get(f"/api/owner/board/agents/images/{img['id']}")
    assert got.status_code == 200 and got.headers["content-type"] == "image/png"
    assert got.headers["x-content-type-options"] == "nosniff"

    # The rest of the half-written line arrives: only the new step is added.
    _write(f, '{"content":[{"type":"text","text":"Done."}]},"timestamp":"2026-12-17T22:40:00.000Z"}\n')
    owner_client.get("/api/owner/board/agents/sessions")
    after = owner_client.get(f"/api/owner/board/agents/sessions/s1/events?after={ev[-1]['id']}").json()["events"]
    assert [(e["kind"], e["body"]) for e in after] == [("say", "Done.")]

    # wrap_up ticks off the step still in progress, so a finished session shows no step as happening.
    _write(f, _line(type="assistant", timestamp="2026-12-17T22:41:00.000Z", message={"content": [
        {"type": "tool_use", "id": "t5", "name": "mcp__ccd_turn__wrap_up", "input": {"recap": "Both cars drive."}}]}))
    s = owner_client.get("/api/owner/board/agents/sessions").json()["sessions"][0]
    assert [t["status"] for t in s["plan"]] == ["intro", "completed", "completed"]


def test_subagents_and_guests(owner_client, guest_client, transcripts):
    _write(transcripts / "s2.jsonl", _line(type="user", origin={"kind": "human"}, timestamp="2026-12-17T10:00:00Z", message={"content": "Go"}))
    sub = transcripts / "s2" / "subagents"
    sub.mkdir(parents=True)
    (sub / "agent-abc.meta.json").write_text(json.dumps({"description": "Read about Blendkit"}))
    _write(sub / "agent-abc.jsonl", _line(type="assistant", timestamp="2026-12-17T10:01:00Z", message={"content": [{"type": "text", "text": "Reading."}]}))

    sessions = owner_client.get("/api/owner/board/agents/sessions").json()["sessions"]
    kid = next(s for s in sessions if s["kind"] == "subagent")
    assert kid["id"] == "s2:abc" and kid["parent_id"] == "s2" and kid["title"] == "Read about Blendkit"
    detail = owner_client.get("/api/owner/board/agents/sessions/s2/events").json()
    assert [c["id"] for c in detail["children"]] == ["s2:abc"]
    assert owner_client.get("/api/owner/board/agents/sessions/nope/events").status_code == 404
    assert guest_client.get("/api/owner/board/agents/sessions").status_code in (401, 403)


def _gargs(**kw) -> dict[str, str]:
    """Encode tool arguments the way Antigravity writes them in transcript_full.jsonl."""
    return {k: json.dumps(v) for k, v in kw.items()}


def test_gemini_ingest_steps_plans_images_filtering_and_subagents(owner_client, transcripts, tmp_path):
    from app import config

    brain = config.GEMINI_BRAIN_DIR
    overland = config.OVERLAND_DIR

    # 1. A non-Overland Gemini session (e.g. Citadel) must be ignored even if prose mentions Overland.
    other_logs = brain / "other-session-0001" / ".system_generated" / "logs"
    other_logs.mkdir(parents=True)
    _write(
        other_logs / "transcript_full.jsonl",
        _line(step_index=0, type="USER_INPUT", status="DONE", created_at="2026-12-17T20:00:00Z",
              content="<USER_REQUEST>\nFix Citadel layout (not Overland)\n</USER_REQUEST>"),
        _line(step_index=1, type="PLANNER_RESPONSE", status="DONE", created_at="2026-12-17T20:00:01Z",
              model="gemini-4-neon-high",
              tool_calls=[{"name": "read_file", "args": _gargs(Path="/home/mike/Projects/Citadel/app/main.py")}]),
    )

    # 2. An Overland Gemini session with renders, plan updates, subagent, compaction, and an outside-root media attempt.
    sid = "gem-session-0001"
    sdir = brain / sid
    logs = sdir / ".system_generated" / "logs"
    media_dir = logs / "media"
    media_dir.mkdir(parents=True)
    render_file = media_dir / "step_5_media_0.png"
    render_file.write_bytes(PNG_BYTES)
    outside_img = tmp_path / "secret.png"
    outside_img.write_bytes(PNG_BYTES)

    # Child subagent transcript (does NOT touch Overland directly; linked via invoke_subagent).
    cid = "gem-subagent-9999"
    clogs = brain / cid / ".system_generated" / "logs"
    clogs.mkdir(parents=True)
    _write(
        clogs / "transcript_full.jsonl",
        _line(step_index=0, type="USER_INPUT", status="DONE", created_at="2026-12-17T22:10:00Z",
              content="Inspect Fab.com listing"),
        _line(step_index=1, type="PLANNER_RESPONSE", status="DONE", created_at="2026-12-17T22:10:05Z",
              model="gemini-flash", content="Listing checked."),
    )

    tf = logs / "transcript_full.jsonl"
    ts0 = "2026-12-17T22:00:00Z"
    _write(
        tf,
        _line(step_index=0, type="USER_INPUT", status="DONE", created_at=ts0,
              content="<USER_REQUEST>\nPick up weapons-gun-models for b-1234abcd\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\ntime\n</ADDITIONAL_METADATA>"),
        _line(step_index=1, type="PLANNER_RESPONSE", status="DONE", created_at="2026-12-17T22:00:05Z",
              model="gemini-4-neon-high",
              thinking="Read the task spec and claim the branch first.",
              content="Starting on weapons-gun-models.",
              tool_calls=[
                  {"name": "update_focus", "args": _gargs(focus="Reading task spec")},
                  {"name": "update_steps", "args": _gargs(steps=[
                      {"title": "Claim task", "status": "in_progress"},
                      {"title": "Render weapon", "status": "pending"},
                  ])},
                  {"name": "run_command", "args": _gargs(
                      CommandLine=f"cd {overland}/gemini && tools/studio claim weapons-gun-models && git checkout -b gemini/weapons-gun-models",
                      toolSummary="Claim weapons-gun-models",
                  )},
                  {"name": "read_file", "args": _gargs(Path=f"{overland}/gemini/renders/rifle_side.png")},
              ]),
        _line(step_index=2, type="GENERIC", status="DONE", created_at="2026-12-17T22:00:06Z", content="OK"),
        _line(step_index=3, type="GENERIC", status="DONE", created_at="2026-12-17T22:00:06Z", content="OK"),
        _line(step_index=4, type="GENERIC", status="DONE", created_at="2026-12-17T22:00:07Z", exit_code=0,
              content="Created At: 2026-12-17T22:00:06Z\nCompleted At: 2026-12-17T22:00:07Z\nClaimed weapons-gun-models"),
        _line(step_index=5, type="GENERIC", status="DONE", created_at="2026-12-17T22:00:08Z",
              content="Created At: 2026-12-17T22:00:07Z\nCompleted At: 2026-12-17T22:00:08Z\nImage loaded.",
              media=[
                  {"mime_type": "image/png", "uri": f"file://{render_file}"},
                  {"mime_type": "image/png", "uri": f"file://{outside_img}"},  # outside session_root: must be ignored
              ]),
        _line(step_index=6, type="PLANNER_RESPONSE", status="DONE", created_at="2026-12-17T22:01:00Z",
              model="gemini-4-neon-high",
              tool_calls=[
                  # Same step titles, only statuses change -> updates session plan without adding a duplicate plan event.
                  {"name": "update_steps", "args": _gargs(steps=[
                      {"title": "Claim task", "status": "done"},
                      {"title": "Render weapon", "status": "in_progress"},
                  ])},
                  {"name": "invoke_subagent", "args": _gargs(Role="Fab Inspector", TypeName="browser", Prompt="Check listing")},
              ]),
        _line(step_index=7, type="GENERIC", status="DONE", created_at="2026-12-17T22:01:01Z", content="OK"),
        _line(step_index=8, type="GENERIC", status="DONE", created_at="2026-12-17T22:01:02Z",
              content='Created At: 2026-12-17T22:01:01Z\nCreated the following subagent:\n{"conversationId": "' + cid + '"}'),
        _line(step_index=9, type="CHECKPOINT", status="DONE", created_at="2026-12-17T22:02:00Z",
              content="# Resuming from a compaction"),
        '{"step_index": 10, "type": "PLANNER_RESPONSE"',  # partial line left for the next pass
    )

    r = owner_client.get("/api/owner/board/agents/sessions")
    assert r.status_code == 200
    sessions = r.json()["sessions"]
    assert {s["id"] for s in sessions} == {sid, cid}
    s = next(x for x in sessions if x["id"] == sid)
    assert s["agent"] == "gemini"
    assert s["kind"] == "session"
    assert s["title"] == "Pick up weapons-gun-models for b-1234abcd"
    assert s["checkout"] == "gemini"
    assert s["branch"] == "gemini/weapons-gun-models"
    assert s["task_id"] == "weapons-gun-models"
    assert s["card_ids"] == ["b-1234abcd"]
    assert s["model"] == "gemini-4-neon-high"
    assert s["n_images"] == 1  # outside_img was rejected
    assert [(t["content"], t["status"]) for t in s["plan"]] == [
        ("Claim task", "completed"),
        ("Render weapon", "in_progress"),
    ]

    detail = owner_client.get(f"/api/owner/board/agents/sessions/{sid}/events").json()
    assert [c["id"] for c in detail["children"]] == [cid]
    assert detail["children"][0]["title"] == "Fab Inspector"
    assert detail["children"][0]["agent"] == "gemini"

    evs = detail["events"]
    assert [e["kind"] for e in evs] == ["prompt", "think", "say", "plan", "tool", "tool", "image", "agent", "note"]
    cmd_ev = evs[4]
    assert cmd_ev["label"] == "Command"
    assert cmd_ev["title"] == "Claim weapons-gun-models"
    assert cmd_ev["result"] == "Claimed weapons-gun-models"
    assert not cmd_ev["is_error"]
    img_ev = evs[6]
    assert img_ev["title"] == "rifle_side.png"
    got = owner_client.get(f"/api/owner/board/agents/images/{img_ev['id']}")
    assert got.status_code == 200
    assert got.headers["content-type"] == "image/png"
    assert got.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in got.headers["content-security-policy"]

    # Finish the partial line and also test error exit_code on a new tool step.
    _write(
        tf,
        ', "status": "DONE", "created_at": "2026-12-17T22:03:00Z", "content": "Renders ready.", '
        '"tool_calls": [{"name": "run_command", "args": {"CommandLine": "\\"false\\"", "toolSummary": "\\"Fail check\\""}}]}\n',
        _line(step_index=11, type="GENERIC", status="ERROR", created_at="2026-12-17T22:03:01Z",
              exit_code=1, content="Command exited with code 1"),
    )
    owner_client.get("/api/owner/board/agents/sessions")
    after = owner_client.get(f"/api/owner/board/agents/sessions/{sid}/events?after={evs[-1]['id']}").json()["events"]
    assert [(e["kind"], e["title"], e["is_error"]) for e in after] == [
        ("say", "", False),
        ("tool", "Fail check", True),
    ]


def test_codex_published_updates(transcripts, owner_client):
    from app import config

    folder = config.OVERLAND_DIR / "codex-reports" / "night"
    folder.mkdir(parents=True)
    image = "a" * 40 + ".png"
    (folder / image).write_bytes(PNG_BYTES)
    outside = "b" * 40 + ".png"
    (folder / outside).symlink_to(transcripts / "private.png")
    (transcripts / "private.png").write_bytes(PNG_BYTES)
    log = folder / "events.jsonl"
    from datetime import datetime, timezone
    ts = datetime.now(timezone.utc).isoformat()
    _write(log, _line(timestamp=ts, note="Lighting b-50316fa2", image=image))
    api = "/api/owner/board/agents"
    sessions = api + "/sessions"
    session, = owner_client.get(sessions).json()["sessions"]
    assert session["agent"] == "codex" and session["card_ids"] == ["b-50316fa2"]
    assert session["n_images"] == 1 and session["thumbs"]
    _write(log, _line(timestamp=ts, note="Follow-up", image=outside), _line(timestamp=ts, thinking="ignore"))
    owner_client.get(sessions)
    events = owner_client.get(sessions + "/codex-night/events").json()["events"]
    assert [e["kind"] for e in events] == ["say", "image", "say"]
    assert owner_client.get(f"{api}/images/{events[1]['id']}").content == PNG_BYTES
