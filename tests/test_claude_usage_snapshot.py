"""Tests for tools/claude_usage_snapshot.py (get_usage result -> Citadel's claude-usage.json)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from app import board_usage

_spec = importlib.util.spec_from_file_location("claude_usage_snapshot", Path(__file__).parent.parent / "tools" / "claude_usage_snapshot.py")
snap = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(snap)

USAGE = {"plan": {"status": "ok", "plan": "Pro", "windows": [
    {"label": "5-hour limit", "percentUsed": 4, "resetsAt": "2026-12-18T23:20:00.000Z"},
    {"label": "Weekly · all models", "percentUsed": 62, "resetsAt": "2026-12-22T13:00:00.000Z"},
    {"label": "Weekly · Opus", "percentUsed": 90, "resetsAt": "2026-12-22T13:00:00.000Z"},
]}}


def test_snapshot_round_trips_through_reader(tmp_path: Path):
    target = tmp_path / "claude-usage.json"
    s = snap.build_snapshot(USAGE, now=1_797_600_000.0)
    assert s["model"] == "Claude (Pro)"
    assert s["rate_limits"]["seven_day"]["used_percentage"] == 62.0  # all-models window, not the per-model one
    snap.write_snapshot(s, target)
    res = board_usage.read_claude_usage(target, now=1_797_600_100.0)
    assert res["status"] == "ok"
    assert res["five_hour"]["used_pct"] == 4.0
    assert res["weekly"]["used_pct"] == 62.0
    assert [p.name for p in tmp_path.iterdir()] == ["claude-usage.json"]


def test_snapshot_skips_unusable_input():
    assert snap.build_snapshot({"plan": {"status": "unavailable"}}) is None
    assert snap.build_snapshot({"plan": {"status": "ok", "windows": []}}) is None
    assert snap.build_snapshot({}) is None


def test_main_leaves_file_alone_on_bad_input(tmp_path: Path, monkeypatch, capsys):
    target = tmp_path / "claude-usage.json"
    target.write_text(json.dumps({"keep": 1}))
    monkeypatch.setenv("HUB_CLAUDE_USAGE_FILE", str(target))
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO('{"plan": {"status": "unavailable"}}'))
    assert snap.main() == 1
    assert json.loads(target.read_text()) == {"keep": 1}
