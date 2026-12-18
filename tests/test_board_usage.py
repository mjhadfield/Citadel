"""Tests for app/board_usage.py and /api/owner/board/usage* endpoints."""
from __future__ import annotations

import json
from pathlib import Path

from app import board_usage, config


def test_read_claude_usage_missing(tmp_path: Path):
    res = board_usage.read_claude_usage(tmp_path / "missing.json", now=1_700_000_000.0)
    assert res["id"] == "claude"
    assert res["status"] == "waiting"
    assert res["five_hour"] is None
    assert res["weekly"] is None


def test_read_claude_usage_ok_and_reset(tmp_path: Path):
    f = tmp_path / "claude-usage.json"
    f.write_text(json.dumps({
        "updated_at": 1_700_000_000.0,
        "model": "Claude Opus",
        "rate_limits": {
            "five_hour": {"used_percentage": 42.5, "resets_at": 1_700_010_000},
            "seven_day": {"used_percentage": 15.0, "resets_at": 1_700_500_000},
        },
    }), encoding="utf-8")

    active = board_usage.read_claude_usage(f, now=1_700_001_000.0)
    assert active["status"] == "ok"
    assert active["five_hour"] == {"used_pct": 42.5, "resets_at": 1_700_010_000.0, "reset": False}
    assert active["weekly"] == {"used_pct": 15.0, "resets_at": 1_700_500_000.0, "reset": False}

    after_5h = board_usage.read_claude_usage(f, now=1_700_020_000.0)
    assert after_5h["five_hour"]["reset"] is True
    assert after_5h["five_hour"]["used_pct"] == 0.0
    assert after_5h["weekly"]["reset"] is False


def test_read_codex_usage_prefers_codex_limit_id(tmp_path: Path):
    sdir = tmp_path / "2026" / "12" / "18"
    sdir.mkdir(parents=True)
    older = sdir / "rollout-a.jsonl"
    older.write_text(
        json.dumps({
            "timestamp": "2026-12-18T17:01:04.596Z",
            "payload": {
                "rate_limits": {
                    "limit_id": "codex",
                    "primary": {"used_percent": 59.0, "window_minutes": 300, "resets_at": 1_797_629_206},
                    "secondary": {"used_percent": 9.0, "window_minutes": 10080, "resets_at": 1_798_216_006},
                }
            },
        }) + "\n",
        encoding="utf-8",
    )
    newer = sdir / "rollout-b.jsonl"
    newer.write_text(
        json.dumps({
            "timestamp": "2026-12-18T17:52:10.275Z",
            "payload": {
                "rate_limits": {
                    "limit_id": "premium",
                    "primary": None,
                    "secondary": None,
                }
            },
        }) + "\n",
        encoding="utf-8",
    )

    res = board_usage.read_codex_usage(tmp_path, now=1_797_620_000.0)
    assert res["status"] == "ok"
    assert res["five_hour"]["used_pct"] == 59.0
    assert res["five_hour"]["reset"] is False
    assert res["weekly"]["used_pct"] == 9.0


def test_parse_agy_usage():
    sample = json.dumps({
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.232, "reset_time": "2026-12-20T15:34:04Z"},
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.98, "reset_time": "2026-12-18T22:58:17Z"},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1.0},
                        ],
                    },
                ]
            },
        },
    })
    res = board_usage.parse_agy_usage(sample, now=1_797_618_000.0)
    assert res["status"] == "ok"
    assert res["five_hour"]["used_pct"] == 2.0
    assert res["weekly"]["used_pct"] == 76.8
    assert res["five_hour"]["reset"] is False


def test_usage_api_owner_only_and_shape(client, owner_client, monkeypatch, tmp_path: Path):
    r_guest = client.get("/api/owner/board/usage")
    assert r_guest.status_code in (401, 403)

    cfile = tmp_path / "claude.json"
    cfile.write_text(json.dumps({
        "updated_at": 1_797_618_000.0,
        "rate_limits": {"five_hour": {"used_percentage": 25.0, "resets_at": 1_900_000_000}},
    }), encoding="utf-8")
    monkeypatch.setattr(config, "CLAUDE_USAGE_FILE", cfile)

    r = owner_client.get("/api/owner/board/usage")
    assert r.status_code == 200
    body = r.json()
    assert [a["id"] for a in body["agents"]] == ["claude", "gemini", "codex"]
    assert body["agents"][0]["status"] == "ok"
    assert body["agents"][0]["five_hour"]["used_pct"] == 25.0

    r_ref = owner_client.post("/api/owner/board/usage/refresh")
    assert r_ref.status_code == 200
    assert [a["id"] for a in r_ref.json()["agents"]] == ["claude", "gemini", "codex"]
