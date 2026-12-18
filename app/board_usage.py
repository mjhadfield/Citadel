"""Agent usage windows for the Unreal header strip (Claude, Gemini/Antigravity, Codex).

Reads each tool's local, sanctioned usage source without touching auth tokens or chat history:
- Claude Code: `~/.cache/citadel/claude-usage.json`, written by the `statusLine` hook (`~/.claude/citadel-usage.py`).
- Codex CLI: tail of the newest `~/.codex/sessions/**/*.jsonl` files, extracting only `payload.rate_limits`.
- Antigravity (Gemini): `agy usage --json` (argv list, never shell), cached on `app.state.board_usage` and refreshed on
  a slow background timer (skipped when `HUB_NO_FETCH=1`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config

log = logging.getLogger("hub.board")

GEMINI_POLL_S = 300.0       # refresh `agy usage --json` every 5 minutes in the background
GEMINI_MIN_REFRESH_S = 15.0 # manual Refresh button cooldown
AGY_TIMEOUT_S = 15.0
CODEX_TAIL_BYTES = 2 * 1024 * 1024
CODEX_MAX_FILES = 8


def _parse_iso(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _parse_epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    if isinstance(value, str):
        return _parse_iso(value)
    return None


def _clamp_pct(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(max(0.0, min(100.0, float(value))), 1)


def _window(used_pct: float | None, resets_at: float | None, now: float) -> dict[str, Any] | None:
    if used_pct is None:
        return None
    reset = bool(resets_at is not None and now >= resets_at)
    return {
        "used_pct": 0.0 if reset else used_pct,
        "resets_at": resets_at,
        "reset": reset,
    }


def read_claude_usage(path: Path | None = None, *, now: float | None = None) -> dict[str, Any]:
    """Read the latest Claude Code rate_limits snapshot written by the statusLine hook."""
    now = time.time() if now is None else now
    target = path or config.CLAUDE_USAGE_FILE
    base = {"id": "claude", "label": "Claude", "status": "waiting", "note": "Waiting for next Claude turn", "updated_at": None, "five_hour": None, "weekly": None}
    if not target.is_file():
        return base
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {**base, "status": "error", "note": "Could not read Claude usage snapshot"}
    rl = data.get("rate_limits") if isinstance(data, dict) else None
    if not isinstance(rl, dict):
        return base
    fh = rl.get("five_hour") if isinstance(rl.get("five_hour"), dict) else {}
    sd = rl.get("seven_day") if isinstance(rl.get("seven_day"), dict) else {}
    five_hour = _window(_clamp_pct(fh.get("used_percentage")), _parse_epoch(fh.get("resets_at")), now)
    weekly = _window(_clamp_pct(sd.get("used_percentage")), _parse_epoch(sd.get("resets_at")), now)
    if five_hour is None and weekly is None:
        return base
    updated = _parse_epoch(data.get("updated_at"))
    if updated is None:
        try:
            updated = target.stat().st_mtime
        except OSError:
            updated = now
    return {
        "id": "claude",
        "label": "Claude",
        "status": "ok",
        "note": "",
        "updated_at": updated,
        "five_hour": five_hour,
        "weekly": weekly,
    }


def _tail_lines(path: Path, max_bytes: int = CODEX_TAIL_BYTES) -> list[bytes]:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # discard partial leading line
            return fh.read().splitlines()
    except OSError:
        return []


def read_codex_usage(sessions_dir: Path | None = None, *, now: float | None = None) -> dict[str, Any]:
    """Extract only the newest non-null rate_limits block from ~/.codex/sessions/**/*.jsonl."""
    now = time.time() if now is None else now
    root = sessions_dir or config.CODEX_SESSIONS_DIR
    base = {"id": "codex", "label": "Codex", "status": "waiting", "note": "No Codex usage snapshot yet", "updated_at": None, "five_hour": None, "weekly": None}
    if not root.is_dir():
        return base
    candidates: list[tuple[float, Path]] = []
    try:
        for p in root.rglob("*.jsonl"):
            try:
                if p.is_file() and not p.is_symlink():
                    candidates.append((p.stat().st_mtime, p))
            except OSError:
                continue
    except OSError:
        return base
    candidates.sort(key=lambda t: t[0], reverse=True)

    best_any: tuple[float, dict[str, Any]] | None = None
    best_codex: tuple[float, dict[str, Any]] | None = None

    for mtime, path in candidates[:CODEX_MAX_FILES]:
        lines = _tail_lines(path)
        for raw in reversed(lines):
            if b"rate_limits" not in raw:
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            payload = d.get("payload") if isinstance(d, dict) else None
            rl = payload.get("rate_limits") if isinstance(payload, dict) else None
            if not isinstance(rl, dict):
                continue
            primary = rl.get("primary") if isinstance(rl.get("primary"), dict) else None
            secondary = rl.get("secondary") if isinstance(rl.get("secondary"), dict) else None
            if primary is None and secondary is None:
                continue
            ts = _parse_iso(d.get("timestamp")) or mtime
            if best_any is None or ts > best_any[0]:
                best_any = (ts, rl)
            if rl.get("limit_id") == "codex":
                if best_codex is None or ts > best_codex[0]:
                    best_codex = (ts, rl)
                break
        if best_codex is not None:
            break

    chosen = best_codex or best_any
    if chosen is None:
        return base
    ts, rl = chosen
    primary = rl.get("primary") if isinstance(rl.get("primary"), dict) else {}
    secondary = rl.get("secondary") if isinstance(rl.get("secondary"), dict) else {}
    five_hour = _window(_clamp_pct(primary.get("used_percent")), _parse_epoch(primary.get("resets_at")), now)
    weekly = _window(_clamp_pct(secondary.get("used_percent")), _parse_epoch(secondary.get("resets_at")), now)
    if five_hour is None and weekly is None:
        return base
    return {
        "id": "codex",
        "label": "Codex",
        "status": "ok",
        "note": "",
        "updated_at": ts,
        "five_hour": five_hour,
        "weekly": weekly,
    }


def parse_agy_usage(raw: str, *, now: float | None = None) -> dict[str, Any]:
    """Parse `agy usage --json` stdout into the shared agent usage shape."""
    now = time.time() if now is None else now
    base = {"id": "gemini", "label": "Gemini", "status": "error", "note": "Could not parse agy usage output", "updated_at": None, "five_hour": None, "weekly": None}
    try:
        data = json.loads(raw)
    except ValueError:
        return base
    cmd = data.get("command") if isinstance(data, dict) else None
    cdata = cmd.get("data") if isinstance(cmd, dict) else None
    groups = cdata.get("groups") if isinstance(cdata, dict) else None
    if not isinstance(groups, list) or not groups:
        return base
    group = next((g for g in groups if isinstance(g, dict) and "gemini" in str(g.get("name") or "").lower()), None)
    if group is None:
        group = next((g for g in groups if isinstance(g, dict)), None)
    if not isinstance(group, dict):
        return base
    buckets = group.get("buckets") if isinstance(group.get("buckets"), list) else []
    five_hour = None
    weekly = None
    for b in buckets:
        if not isinstance(b, dict):
            continue
        rem = b.get("remaining_fraction")
        if isinstance(rem, bool) or not isinstance(rem, (int, float)):
            continue
        used = _clamp_pct((1.0 - float(rem)) * 100.0)
        resets_at = _parse_iso(b.get("reset_time"))
        win = str(b.get("window") or "").lower()
        if win == "5h":
            five_hour = _window(used, resets_at, now)
        elif win == "weekly":
            weekly = _window(used, resets_at, now)
    if five_hour is None and weekly is None:
        return base
    return {
        "id": "gemini",
        "label": "Gemini",
        "status": "ok",
        "note": "",
        "updated_at": now,
        "five_hour": five_hour,
        "weekly": weekly,
    }


async def fetch_agy_usage(agy_bin: str | None = None) -> dict[str, Any]:
    """Run `agy usage --json` in a bounded subprocess (argv list, never shell)."""
    exe = Path(agy_bin or config.AGY_BIN)
    if not exe.is_file():
        return {"id": "gemini", "label": "Gemini", "status": "unavailable", "note": "agy CLI not installed", "updated_at": None, "five_hour": None, "weekly": None}
    try:
        proc = await asyncio.create_subprocess_exec(
            str(exe), "usage", "--json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return {"id": "gemini", "label": "Gemini", "status": "error", "note": f"Could not run agy: {exc}", "updated_at": None, "five_hour": None, "weekly": None}
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=AGY_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        return {"id": "gemini", "label": "Gemini", "status": "error", "note": "agy usage timed out", "updated_at": None, "five_hour": None, "weekly": None}
    if proc.returncode != 0:
        msg = (err or out).decode("utf-8", "replace").strip().splitlines()
        return {"id": "gemini", "label": "Gemini", "status": "error", "note": (msg[0][:140] if msg else f"agy exited {proc.returncode}"), "updated_at": None, "five_hour": None, "weekly": None}
    return parse_agy_usage(out.decode("utf-8", "replace"))


class BoardUsage:
    """Caches Gemini's `agy usage --json` snapshot on app.state and refreshes it on a slow timer."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._gemini: dict[str, Any] = {
            "id": "gemini",
            "label": "Gemini",
            "status": "waiting" if not config.NO_FETCH else "unavailable",
            "note": "Checking Gemini usage…" if not config.NO_FETCH else "Offline in scratch mode",
            "updated_at": None,
            "five_hour": None,
            "weekly": None,
        }
        self._last_gemini_fetch = 0.0

    async def start(self) -> None:
        if config.NO_FETCH:
            return
        self._task = asyncio.create_task(self._loop(), name="board-usage")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await self.refresh_gemini(force=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("board usage refresh failed")
            await asyncio.sleep(GEMINI_POLL_S)

    async def refresh_gemini(self, *, force: bool = False) -> dict[str, Any]:
        if config.NO_FETCH:
            return self._gemini
        async with self._lock:
            now = time.time()
            if not force and (now - self._last_gemini_fetch) < GEMINI_MIN_REFRESH_S:
                return self._gemini
            res = await fetch_agy_usage()
            self._last_gemini_fetch = time.time()
            # Keep the last good Gemini reading if a transient error happens, marking its note.
            if res["status"] == "ok" or self._gemini.get("status") != "ok":
                self._gemini = res
            else:
                self._gemini = {**self._gemini, "note": res.get("note") or "Refresh failed"}
            return self._gemini

    def _gemini_view(self, now: float) -> dict[str, Any]:
        g = dict(self._gemini)
        for key in ("five_hour", "weekly"):
            w = g.get(key)
            if isinstance(w, dict) and w.get("resets_at") is not None:
                g[key] = _window(w.get("used_pct"), w.get("resets_at"), now)
        return g

    async def snapshot(self, *, refresh: bool = False) -> dict[str, Any]:
        if refresh and not config.NO_FETCH:
            await self.refresh_gemini(force=False)
        now = time.time()
        claude, codex = await asyncio.gather(
            asyncio.to_thread(read_claude_usage, now=now),
            asyncio.to_thread(read_codex_usage, now=now),
        )
        return {
            "agents": [claude, self._gemini_view(now), codex],
            "checked_at": now,
        }
