"""Tests for Scratchpad rework (b-0b0f74d9): sections, round kinds, pick modes, metadata, combine mix plan, visual thumbs, and CLI batch upload."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from urllib.parse import quote

import pytest


@pytest.fixture(autouse=True)
def _clean_board(owner_client):
    from app import board_scratch, db

    def _wipe():
        with db.db() as con:
            con.execute("DELETE FROM board_scratch_options")
            con.execute("DELETE FROM board_scratch_rounds")
            con.execute("DELETE FROM board_comments")
            con.execute("DELETE FROM board_items")
        sc_dir = board_scratch.scratch_dir()
        for f in sc_dir.iterdir():
            if f.is_file():
                f.unlink(missing_ok=True)

    _wipe()
    yield
    _wipe()


def _create_card(owner_client, title: str = "Zombie Audio") -> str:
    r = owner_client.post(
        "/api/owner/board/items",
        json={"title": title, "stage": "spec", "tags": ["audio"]},
        headers={"X-Hub": "1"},
    )
    assert r.status_code == 201
    return r.json()["item"]["id"]


def test_migration_041_backfills_sections_without_data_loss(tmp_path):
    """Apply migrations 038..040, seed audio/visual/mixed rounds, then apply 041 and verify clean backfill."""
    migrations_dir = Path(__file__).resolve().parents[1] / "app" / "migrations"
    db_path = tmp_path / "mig_test.sqlite"
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    for name in ("038_board.sql", "039_board_studio_review.sql", "040_board_scratchpad.sql"):
        con.executescript((migrations_dir / name).read_text(encoding="utf-8"))

    # Seed three pre-041 rounds: audio-only, visual-only, and mixed
    con.execute(
        "INSERT INTO board_scratch_rounds (id, project_slug, item_id, title, prompt, status, assignee, created_by, feedback, created_at, updated_at) "
        "VALUES ('s-aud', 'overland', '', 'Groans', '', 'review', 'claude', 'claude', '', 100, 100)"
    )
    con.execute(
        "INSERT INTO board_scratch_rounds (id, project_slug, item_id, title, prompt, status, assignee, created_by, feedback, created_at, updated_at) "
        "VALUES ('s-vis', 'overland', '', 'Textures', '', 'review', 'gemini', 'gemini', '', 100, 100)"
    )
    con.execute(
        "INSERT INTO board_scratch_rounds (id, project_slug, item_id, title, prompt, status, assignee, created_by, feedback, created_at, updated_at) "
        "VALUES ('s-mix', 'overland', '', 'Both', '', 'review', 'mike', 'mike', '', 100, 100)"
    )
    con.execute(
        "INSERT INTO board_scratch_options (id, round_id, label, notes, kind, file_name, stored_name, mime_type, size_bytes, verdict, feedback, added_by, position, created_at, updated_at) "
        "VALUES ('o-1', 's-aud', 'Groan 1', '', 'audio', 'g1.wav', 'o-1.wav', 'audio/wav', 12, 'pick', '', 'claude', 0, 100, 100)"
    )
    con.execute(
        "INSERT INTO board_scratch_options (id, round_id, label, notes, kind, file_name, stored_name, mime_type, size_bytes, verdict, feedback, added_by, position, created_at, updated_at) "
        "VALUES ('o-2', 's-vis', 'Render 1', '', 'image', 'r1.png', 'o-2.png', 'image/png', 12, 'none', '', 'gemini', 0, 100, 100)"
    )
    con.execute(
        "INSERT INTO board_scratch_options (id, round_id, label, notes, kind, file_name, stored_name, mime_type, size_bytes, verdict, feedback, added_by, position, created_at, updated_at) "
        "VALUES ('o-3', 's-mix', 'Clip', '', 'audio', 'c.wav', 'o-3.wav', 'audio/wav', 12, 'none', '', 'mike', 0, 100, 100)"
    )
    con.execute(
        "INSERT INTO board_scratch_options (id, round_id, label, notes, kind, file_name, stored_name, mime_type, size_bytes, verdict, feedback, added_by, position, created_at, updated_at) "
        "VALUES ('o-4', 's-mix', 'Pic', '', 'image', 'p.png', 'o-4.png', 'image/png', 12, 'none', '', 'mike', 1, 100, 100)"
    )
    con.commit()

    con.executescript((migrations_dir / "041_board_scratch_sections.sql").read_text(encoding="utf-8"))
    rows = {r["id"]: dict(r) for r in con.execute("SELECT * FROM board_scratch_rounds").fetchall()}
    assert rows["s-aud"]["section"] == "audio"
    assert rows["s-vis"]["section"] == "visual"
    assert rows["s-mix"]["section"] == "mixed"
    assert rows["s-aud"]["round_kind"] == "options"
    assert rows["s-aud"]["pick_mode"] == "single"

    opts = {r["id"]: dict(r) for r in con.execute("SELECT * FROM board_scratch_options").fetchall()}
    assert len(opts) == 4
    assert opts["o-1"]["verdict"] == "pick"
    assert opts["o-1"]["meta_json"] == "{}"
    con.close()


def test_sections_round_kinds_filters_and_counts(owner_client):
    cid = _create_card(owner_client)

    r_aud = owner_client.post(
        "/api/owner/board/scratch",
        json={"title": "Splat SFX", "item_id": cid, "section": "audio", "round_kind": "options", "status": "review"},
        headers={"X-Hub": "1"},
    )
    assert r_aud.status_code == 201
    assert r_aud.json()["round"]["section"] == "audio"

    r_prog = owner_client.post(
        "/api/owner/board/scratch",
        json={"title": "Zombie Texture Pass", "item_id": cid, "section": "visual", "round_kind": "progress", "status": "review"},
        headers={"X-Hub": "1"},
    )
    assert r_prog.status_code == 201
    assert r_prog.json()["round"]["round_kind"] == "progress"

    r_ref = owner_client.post(
        "/api/owner/board/scratch",
        json={"title": "UK Police Gear Refs", "item_id": cid, "section": "visual", "round_kind": "reference", "status": "request"},
        headers={"X-Hub": "1"},
    )
    assert r_ref.status_code == 201

    all_res = owner_client.get("/api/owner/board/scratch").json()
    sc = all_res["section_counts"]
    assert sc["all"]["total"] == 3 and sc["all"]["review"] == 2
    assert sc["audio"]["total"] == 1 and sc["audio"]["review"] == 1
    assert sc["visual"]["total"] == 2 and sc["visual"]["review"] == 1

    aud_only = owner_client.get("/api/owner/board/scratch?section=audio").json()["rounds"]
    assert [r["title"] for r in aud_only] == ["Splat SFX"]

    prog_only = owner_client.get("/api/owner/board/scratch?section=visual&round_kind=progress").json()["rounds"]
    assert [r["title"] for r in prog_only] == ["Zombie Texture Pass"]

    ref_only = owner_client.get("/api/owner/board/scratch?round_kind=reference").json()["rounds"]
    assert [r["title"] for r in ref_only] == ["UK Police Gear Refs"]


def test_option_meta_json_upload_patch_and_validation(owner_client):
    rid = owner_client.post(
        "/api/owner/board/scratch",
        json={"title": "Groan Batch", "section": "audio"},
        headers={"X-Hub": "1"},
    ).json()["round"]["id"]

    meta = {"engine": "tangoflux", "preset": "zombie-shambler", "seed": 412, "duration_s": 2.4, "sample_rate": 48000, "channels": "mono"}
    u = owner_client.post(
        f"/api/owner/board/scratch/{rid}/options/upload",
        content=b"RIFF\x24\x00\x00\x00WAVEfmt ",
        headers={
            "X-Hub": "1",
            "X-Filename": "groan_01.wav",
            "X-Label": "Groan 01",
            "X-Author": "claude",
            "X-Meta-Json": quote(json.dumps(meta)),
        },
    )
    assert u.status_code == 201
    opt = u.json()["option"]
    assert opt["meta"]["engine"] == "tangoflux"
    assert opt["meta"]["seed"] == 412

    # Patch metadata
    p = owner_client.patch(
        f"/api/owner/board/scratch/options/{opt['id']}",
        json={"meta": {**meta, "seed": 999}},
        headers={"X-Hub": "1"},
    )
    assert p.status_code == 200
    assert p.json()["option"]["meta"]["seed"] == 999

    # Reject non-object meta_json
    bad = owner_client.post(
        f"/api/owner/board/scratch/{rid}/options",
        json={"label": "Bad", "meta_json": "[1,2,3]"},
        headers={"X-Hub": "1"},
    )
    assert bad.status_code == 400


def test_incorporate_single_multi_pool_and_combine_mix_plan(owner_client):
    cid = _create_card(owner_client, "Zombie Vocalisations")
    rid = owner_client.post(
        "/api/owner/board/scratch",
        json={"title": "Rooftop Splat", "item_id": cid, "section": "audio", "status": "review"},
        headers={"X-Hub": "1"},
    ).json()["round"]["id"]

    opts = []
    for name in ("Wet Thud", "Bone Crunch", "Heavy Slam"):
        r = owner_client.post(
            f"/api/owner/board/scratch/{rid}/options/upload",
            content=b"RIFF\x24\x00\x00\x00WAVEfmt ",
            headers={"X-Hub": "1", "X-Filename": f"{name.lower().replace(' ', '_')}.wav", "X-Label": name},
        )
        assert r.status_code == 201
        opts.append(r.json()["option"])

    # 1) Single pick
    owner_client.patch(f"/api/owner/board/scratch/options/{opts[0]['id']}", json={"verdict": "pick"}, headers={"X-Hub": "1"})
    inc_single = owner_client.post(
        f"/api/owner/board/scratch/{rid}/incorporate",
        json={"status": "decided", "pick_mode": "single", "post_to_card": True},
        headers={"X-Hub": "1"},
    )
    assert inc_single.status_code == 200
    assert "Picked: Wet Thud (wet_thud.wav)" in inc_single.json()["comment"]["body"]

    # 2) Multi-variant pool
    owner_client.patch(f"/api/owner/board/scratch/options/{opts[1]['id']}", json={"verdict": "pick"}, headers={"X-Hub": "1"})
    owner_client.patch(f"/api/owner/board/scratch/options/{opts[2]['id']}", json={"verdict": "pick"}, headers={"X-Hub": "1"})
    inc_pool = owner_client.post(
        f"/api/owner/board/scratch/{rid}/incorporate",
        json={"status": "decided", "pick_mode": "multi", "feedback": "Randomise across all 3", "post_to_card": True},
        headers={"X-Hub": "1"},
    )
    assert inc_pool.status_code == 200
    body_pool = inc_pool.json()["comment"]["body"]
    assert "Picked pool (3 variants): Wet Thud, Bone Crunch, Heavy Slam" in body_pool
    assert "Randomise across all 3" in body_pool

    # 3) Combine / layer with mix_plan
    inc_comb = owner_client.post(
        f"/api/owner/board/scratch/{rid}/incorporate",
        json={
            "status": "decided",
            "pick_mode": "combine",
            "mix_plan": [
                {"option_id": opts[0]["id"], "volume": 100, "offset_ms": 0},
                {"option_id": opts[1]["id"], "volume": 70, "offset_ms": 120},
            ],
            "feedback": "Layer crunch right after impact",
            "post_to_card": True,
        },
        headers={"X-Hub": "1"},
    )
    assert inc_comb.status_code == 200
    body_comb = inc_comb.json()["comment"]["body"]
    assert "Combine / layer selected: Wet Thud (100%) + Bone Crunch (70%, +120 ms)" in body_comb
    assert "Layer crunch right after impact" in body_comb


def test_board_summary_includes_visual_thumbs_and_audio_counts(owner_client):
    cid = _create_card(owner_client, "Zombie Art & Audio")
    vis_rid = owner_client.post(
        "/api/owner/board/scratch",
        json={"title": "Zombie Progress", "item_id": cid, "section": "visual", "round_kind": "progress", "status": "review"},
        headers={"X-Hub": "1"},
    ).json()["round"]["id"]
    aud_rid = owner_client.post(
        "/api/owner/board/scratch",
        json={"title": "Zombie Groans", "item_id": cid, "section": "audio", "status": "review"},
        headers={"X-Hub": "1"},
    ).json()["round"]["id"]

    # Upload 4 images — card summary should cap visual_thumbs at 3 latest
    for i in range(4):
        r = owner_client.post(
            f"/api/owner/board/scratch/{vis_rid}/options/upload",
            content=b"\x89PNG\r\n\x1a\nfake",
            headers={"X-Hub": "1", "X-Filename": f"pass_{i + 1}.png", "X-Label": f"Pass {i + 1}"},
        )
        assert r.status_code == 201

    owner_client.post(
        f"/api/owner/board/scratch/{aud_rid}/options/upload",
        content=b"RIFF\x24\x00\x00\x00WAVEfmt ",
        headers={"X-Hub": "1", "X-Filename": "groan.wav", "X-Label": "Groan"},
    )

    snap = owner_client.get("/api/owner/board").json()
    card = next(it for it in snap["items"] if it["id"] == cid)
    assert card["scratch_audio_total"] == 1
    assert card["scratch_audio_review"] == 1
    assert card["scratch_visual_total"] == 1
    assert len(card["scratch_visual_thumbs"]) == 3
    assert [t["label"] for t in card["scratch_visual_thumbs"]] == ["Pass 4", "Pass 3", "Pass 2"]
    assert all(t["url"].startswith("/api/owner/board/scratch/files/") for t in card["scratch_visual_thumbs"])


def test_cli_upload_batch_and_show(owner_client, tmp_path, monkeypatch, capsys):
    """Test tools/board_cli.py `scratch new`, `scratch upload-batch`, and `scratch show` against FastAPI TestClient."""
    import tools.board_cli as cli

    # Wire CLI HTTP helpers straight onto owner_client
    monkeypatch.setattr(cli, "load_config", lambda: {"url": "http://test", "cookie": "ok"})

    def fake_api_request(_cfg, method, path, body=None):
        resp = owner_client.request(method, path, json=body, headers={"X-Hub": "1"})
        assert resp.status_code < 400, resp.text
        return resp.json() if resp.text else {}

    def fake_api_upload(_cfg, path, file_path, *, label="", notes="", author="mike", meta_json=""):
        headers = {
            "X-Hub": "1",
            "X-Filename": quote(file_path.name),
            "X-Label": quote(label),
            "X-Notes": quote(notes),
            "X-Author": quote(author),
        }
        if meta_json:
            headers["X-Meta-Json"] = quote(meta_json)
        resp = owner_client.post(path, content=file_path.read_bytes(), headers=headers)
        assert resp.status_code < 400, resp.text
        return resp.json()

    monkeypatch.setattr(cli, "api_request", fake_api_request)
    monkeypatch.setattr(cli, "api_upload", fake_api_upload)

    # Create a gen_sfx.py-style batch folder with 2 WAVs + manifest.json
    batch_dir = tmp_path / "batch"
    batch_dir.mkdir()
    (batch_dir / "splat_01.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
    (batch_dir / "splat_02.wav").write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
    manifest = [
        {
            "name": "splat_01",
            "file": "splat_01.wav",
            "engine": "tangoflux",
            "prompt": "wet heavy body splat on asphalt",
            "seed": 1000,
            "preset": "splat-heavy",
            "duration_s": 1.8,
            "sample_rate": 48000,
            "channels": "mono",
            "loop": False,
            "steps": 50,
        },
        {
            "name": "splat_02",
            "file": "splat_02.wav",
            "engine": "tangoflux",
            "prompt": "wet heavy body splat on asphalt",
            "seed": 1001,
            "preset": "splat-heavy",
            "duration_s": 1.9,
            "sample_rate": 48000,
            "channels": "mono",
            "loop": False,
            "steps": 50,
        },
    ]
    manifest_file = batch_dir / "manifest.json"
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

    # 1) Create audio round via CLI
    cli.main(["scratch", "new", "Rooftop Splat Batch", "--section", "audio", "--kind", "options", "--as", "claude"])
    out_new = capsys.readouterr().out
    rid = out_new.split()[2]
    assert rid.startswith("s-")

    # 2) Upload batch via CLI with --ready
    cli.main(["scratch", "upload-batch", rid, str(manifest_file), "--as", "claude", "--ready"])
    out_batch = capsys.readouterr().out
    assert "Uploaded 2 clips" in out_batch
    assert "marked ready for Mike" in out_batch

    # 3) Show round via CLI and verify metadata + section/kind/pick_mode appear
    cli.main(["scratch", "show", rid])
    out_show = capsys.readouterr().out
    assert "Section: audio | Kind: options | Pick mode: single" in out_show
    assert "engine=tangoflux, preset=splat-heavy, seed=1000" in out_show
    assert "wet heavy body splat on asphalt" in out_show
