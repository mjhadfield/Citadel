#!/usr/bin/env python3
"""Write Claude's plan usage windows to the file Citadel's #unreal header reads.

Claude Desktop's Code tab runs no statusLine hook, so a Claude session feeds this
instead: it calls the app's usage tool (mcp__ccd_session_mgmt__get_usage) and pipes
the JSON result here on stdin. Decision: Mike, 2026-12-18.

    python3 tools/claude_usage_snapshot.py <<'EOF'
    {"plan": {"status": "ok", "windows": [...]}}
    EOF

Writes HUB_CLAUDE_USAGE_FILE (default ~/.cache/citadel/claude-usage.json) atomically.
Standard library only, so any Python runs it.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any


def default_target() -> Path:
    env = os.environ.get("HUB_CLAUDE_USAGE_FILE")
    return Path(env) if env else Path.home() / ".cache" / "citadel" / "claude-usage.json"


def _window_key(label: str) -> str | None:
    text = label.lower()
    if "5-hour" in text or "five" in text:
        return "five_hour"
    # Only the all-models weekly window; per-model weekly windows are left out.
    if "weekly" in text and "all" in text:
        return "seven_day"
    return None


def build_snapshot(usage: dict[str, Any], *, now: float | None = None) -> dict[str, Any] | None:
    """Map a get_usage result to Citadel's schema. Return None when there is nothing usable."""
    plan = usage.get("plan", usage)
    if not isinstance(plan, dict) or plan.get("status") != "ok":
        return None
    limits: dict[str, Any] = {}
    for win in plan.get("windows") or []:
        if not isinstance(win, dict):
            continue
        key = _window_key(str(win.get("label", "")))
        if key and key not in limits and win.get("percentUsed") is not None:
            limits[key] = {"used_percentage": float(win["percentUsed"]), "resets_at": win.get("resetsAt")}
    if not limits:
        return None
    name = plan.get("plan")
    return {
        "updated_at": time.time() if now is None else now,
        "model": f"Claude ({name})" if name else "Claude",
        "rate_limits": limits,
    }


def write_snapshot(snapshot: dict[str, Any], target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(snapshot), encoding="utf-8")
    os.replace(tmp, target)


def main() -> int:
    try:
        usage = json.loads(sys.stdin.read())
    except ValueError as exc:
        print(f"claude_usage_snapshot: input is not JSON ({exc})", file=sys.stderr)
        return 1
    snapshot = build_snapshot(usage if isinstance(usage, dict) else {})
    if snapshot is None:
        print("claude_usage_snapshot: no usable 5-hour or weekly window; file left as it was", file=sys.stderr)
        return 1
    target = default_target()
    write_snapshot(snapshot, target)
    print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
