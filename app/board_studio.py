"""Read-only bridge to Overland's tools/studio state, plus explicit task promotion via tools/studio CLI.

Data isolation rule: Citadel never opens another project's SQLite database for writing. All reads from
Overland/state/studio.sqlite use SQLite's read-only URI mode (`mode=ro`). Creating an Overland task from an
approved Citadel spec invokes Overland's own `tools/studio new` CLI as a subprocess (argv list, never shell).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from . import config, notify

log = logging.getLogger("hub.board")

STUDIO_TIMEOUT = 15.0
TASK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
CHECK_RE = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+")
QUESTIONS_RE = re.compile(r"^\s*[-*]?\s*\*\*Questions for Mike:\*\*\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
HANDOFF_STATE_RE = re.compile(r"^\s*[-*]?\s*\*\*State:\*\*\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
REVIEW_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.md$")

# Landed tasks merge to main straight away, then sit in Review until Mike marks them Done in Citadel.
STUDIO_TO_STAGE = {
    "open": "ready",
    "active": "in_progress",
    "review": "review",
    "landed": "review",
    "dropped": "done",
}


class StudioError(Exception):
    """User-facing error from the Overland studio bridge."""


def overland_dir() -> Path:
    return config.OVERLAND_DIR.resolve()


def state_dir() -> Path:
    return overland_dir() / "state"


def main_dir() -> Path:
    return overland_dir() / "main"


def studio_bin() -> Path:
    return main_dir() / "tools" / "studio"


def studio_db_path() -> Path:
    return state_dir() / "studio.sqlite"


def count_checks(body: str) -> tuple[int, int]:
    """Count (checked, total) Markdown task checkboxes."""
    done = total = 0
    for line in (body or "").splitlines():
        m = CHECK_RE.match(line)
        if m:
            total += 1
            if m.group(1).lower() == "x":
                done += 1
    return done, total


def _extract_questions(body: str) -> str:
    m = QUESTIONS_RE.search(body or "")
    if not m:
        return ""
    val = m.group(1).strip().rstrip(".")
    if not val or val.lower() in ("none", "n/a", "no", "-", "—", "nothing"):
        return ""
    return m.group(1).strip()


def _extract_handoff_state(body: str) -> str:
    m = HANDOFF_STATE_RE.search(body or "")
    return m.group(1).strip() if m else ""


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_task_file(task_id: str, status: str) -> tuple[str, str]:
    """Read state/tasks/<id>.md or state/tasks/complete/<id>.md. Returns (body, rel_path)."""
    if not TASK_ID_RE.fullmatch(task_id):
        return "", ""
    tasks_root = state_dir() / "tasks"
    candidates = (
        [tasks_root / "complete" / f"{task_id}.md", tasks_root / f"{task_id}.md"]
        if status in ("landed", "dropped")
        else [tasks_root / f"{task_id}.md", tasks_root / "complete" / f"{task_id}.md"]
    )
    for path in candidates:
        try:
            if path.is_file():
                rel = str(path.relative_to(overland_dir()))
                return path.read_text(encoding="utf-8", errors="replace"), rel
        except OSError:
            continue
    return "", ""


def read_review_file(filename: str) -> dict[str, Any]:
    """Safely read a Markdown review file from Overland/state/reviews/."""
    name = Path(filename).name
    if not REVIEW_NAME_RE.fullmatch(name):
        raise StudioError("Invalid review file name.")
    reviews_root = (state_dir() / "reviews").resolve()
    target = (reviews_root / name).resolve()
    try:
        target.relative_to(reviews_root)
    except ValueError:
        raise StudioError("Invalid review path.") from None
    if not target.is_file():
        raise StudioError("Review file not found.")
    try:
        body = target.read_text(encoding="utf-8", errors="replace")
        st = target.stat()
    except OSError as exc:
        raise StudioError(f"Could not read review file: {exc}") from exc
    return {"name": name, "body": body, "updated_at": int(st.st_mtime)}


def snapshot() -> dict[str, Any]:
    """Return a read-only live snapshot of Overland's studio state (tasks, locks, lease, checks, reviews)."""
    db_path = studio_db_path()
    if not db_path.is_file():
        return {
            "available": False,
            "tasks": [],
            "locks": [],
            "lease": None,
            "asks": [],
            "unanswered_reviews": 0,
        }

    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        con.row_factory = sqlite3.Row
        task_rows = con.execute("SELECT * FROM task ORDER BY updated DESC, created DESC").fetchall()
        lock_rows = con.execute("SELECT * FROM lock ORDER BY path ASC").fetchall()
        lease_rows = con.execute("SELECT * FROM lease ORDER BY name ASC").fetchall()
        check_rows = con.execute("SELECT * FROM checks").fetchall()
        review_rows = con.execute("SELECT * FROM review ORDER BY at DESC").fetchall()
        ask_rows = con.execute("SELECT * FROM ask ORDER BY at DESC").fetchall()
        # studio adds this table the first time a version with `reopen` runs.
        has_sent_back = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sent_back'").fetchone()
        sent_back_ids = {r["task"] for r in con.execute("SELECT task FROM sent_back")} if has_sent_back else set()
    except sqlite3.Error as exc:
        log.warning("could not read Overland studio.sqlite: %s", exc)
        return {
            "available": False,
            "error": str(exc),
            "tasks": [],
            "locks": [],
            "lease": None,
            "asks": [],
            "unanswered_reviews": 0,
        }
    finally:
        if con is not None:
            con.close()

    checks_by_sha: dict[str, dict[str, dict[str, Any]]] = {}
    for row in check_rows:
        checks_by_sha.setdefault(row["sha"], {})[row["kind"]] = {
            "ok": bool(row["ok"]),
            "at": int(row["at"] or 0),
        }

    locks_by_task: dict[str, list[dict[str, Any]]] = {}
    locks: list[dict[str, Any]] = []
    for row in lock_rows:
        entry = {"path": row["path"], "task": row["task"], "at": int(row["at"] or 0)}
        locks.append(entry)
        locks_by_task.setdefault(row["task"], []).append(entry)

    reviews_by_task: dict[str, list[dict[str, Any]]] = {}
    unanswered_reviews = 0
    for row in review_rows:
        raw_file = row["file"] or ""
        fname = Path(raw_file).name if raw_file else ""
        entry = {
            "task": row["task"],
            "sha": row["sha"] or "",
            "agent": row["agent"] or "",
            "verdict": row["verdict"] or "",
            "answered": bool(row["answered"]),
            "file": fname if REVIEW_NAME_RE.fullmatch(fname) else "",
            "at": int(row["at"] or 0),
        }
        reviews_by_task.setdefault(row["task"], []).append(entry)
        if not entry["answered"] and entry["verdict"].lower() not in ("", "approve", "approved", "pass", "ok"):
            unanswered_reviews += 1

    now = time.time()
    lease_out: dict[str, Any] | None = None
    for row in lease_rows:
        if row["name"] == "machine" and (_pid_alive(row["pid"]) or (now - float(row["at"] or 0)) < 20):
            lease_out = {
                "name": row["name"],
                "agent": row["agent"] or "",
                "what": row["what"] or "",
                "pid": row["pid"],
                "unit": row["unit"] or "",
                "at": int(row["at"] or 0),
            }
            break

    asks_out: list[dict[str, Any]] = []
    for row in ask_rows:
        if _pid_alive(row["pid"]):
            asks_out.append({
                "target": row["target"] or "",
                "caller": row["caller"] or "",
                "task": row["task"] or "",
                "at": int(row["at"] or 0),
            })

    tasks_out: list[dict[str, Any]] = []
    for row in task_rows:
        tid = row["id"]
        status = row["status"] or "open"
        try:
            files = json.loads(row["files"] or "[]")
            if not isinstance(files, list):
                files = []
        except ValueError:
            files = []
        body, task_file = _read_task_file(tid, status)
        check_done, check_total = count_checks(body)
        questions = _extract_questions(body) if status not in ("landed", "dropped") else ""
        handoff_state = _extract_handoff_state(body)
        task_reviews = reviews_by_task.get(tid, [])
        has_open_review = any(
            not r["answered"] and r["verdict"].lower() not in ("", "approve", "approved", "pass", "ok")
            for r in task_reviews
        )
        sha = row["sha"] or ""
        # Mike moved it back from Review: In Progress straight away, though its agent has not claimed it yet.
        sent_back = status == "open" and tid in sent_back_ids
        tasks_out.append({
            "task_id": tid,
            "title": row["title"],
            "owner": row["owner"] or "unassigned",
            "agent": row["agent"] or "",
            "status": status,
            "stage": "in_progress" if sent_back else STUDIO_TO_STAGE.get(status, "ready"),
            "sent_back": sent_back,
            "files": [str(f) for f in files],
            "branch": row["branch"] or "",
            "sha": sha,
            "checks": checks_by_sha.get(sha, {}) if sha else {},
            "locks": locks_by_task.get(tid, []),
            "reviews": task_reviews,
            "has_open_review": has_open_review,
            "body": body,
            "task_file": task_file,
            "check_done": check_done,
            "check_total": check_total,
            "questions": questions,
            "handoff_state": handoff_state,
            "needs_mike": bool(questions) or (status == "review" and has_open_review),
            "created_at": int(row["created"] or 0),
            "updated_at": int(row["updated"] or 0),
            "completed_at": int(row["updated"] or 0) if status in ("landed", "dropped") else None,
        })

    return {
        "available": True,
        "tasks": tasks_out,
        "locks": locks,
        "lease": lease_out,
        "asks": asks_out,
        "unanswered_reviews": unanswered_reviews,
    }


def _clean_files(files: list[str]) -> list[str]:
    out: list[str] = []
    for raw in files:
        s = raw.strip()
        if not s:
            continue
        if s.startswith("/") or ".." in Path(s).parts:
            raise StudioError(f"File path must stay inside Overland: {raw}")
        while s.startswith("./"):
            s = s[2:]
        if not s or s.startswith("/") or ".." in Path(s).parts:
            raise StudioError(f"File path must stay inside Overland: {raw}")
        if s not in out:
            out.append(s)
    if not out:
        raise StudioError("Give at least one file or folder scope for the Overland task.")
    return out


async def promote_to_studio(
    task_id: str,
    title: str,
    owner: str,
    files: list[str],
    body: str = "",
) -> dict[str, Any]:
    """Create a real Overland task via `Overland/main/tools/studio new` (never writes studio.sqlite directly)."""
    tid = task_id.strip().lower()
    if not TASK_ID_RE.fullmatch(tid):
        raise StudioError("Task ID must be 2–41 lower-case letters, digits, or dashes (e.g. car-handling).")
    clean_title = title.strip()
    if not clean_title:
        raise StudioError("Task title cannot be empty.")
    if owner not in ("claude", "gemini", "codex", "mike", "unassigned"):
        raise StudioError("Owner must be claude, gemini, codex, mike, or unassigned.")
    clean_files = _clean_files(files)
    studio_owner = "any" if owner == "unassigned" else owner
    stdout = await _run_studio("new", tid, clean_title, "--owner", studio_owner, "--files", *clean_files)

    # Populate state/tasks/<id>.md with the fleshed-out spec when provided, keeping studio's standard header.
    spec_text = (body or "").strip()
    task_path = state_dir() / "tasks" / f"{tid}.md"
    if spec_text and task_path.parent.is_dir():
        if not spec_text.startswith("# "):
            spec_doc = f"# {clean_title}\n\n**Task:** `{tid}` · **For:** {owner}\n\n{spec_text}\n"
        else:
            spec_doc = spec_text + "\n"
        try:
            task_path.write_text(spec_doc, encoding="utf-8")
        except OSError as exc:
            log.warning("promoted %s via studio, but could not write spec body to %s: %s", tid, task_path, exc)

    return {"task_id": tid, "output": stdout, "files": clean_files, "owner": owner}


async def reopen_task(task_id: str, *, undo: bool = False) -> None:
    """Send a landed task back to its agent, or undo that, via `tools/studio reopen`."""
    if not TASK_ID_RE.fullmatch(task_id):
        raise StudioError("Invalid Overland task ID.")
    await _run_studio("reopen", task_id, *(["--undo"] if undo else []))


async def assign_task(task_id: str, owner: str) -> None:
    """Re-assign an open or active Overland task to another owner via `tools/studio assign`."""
    if not TASK_ID_RE.fullmatch(task_id):
        raise StudioError("Invalid Overland task ID.")
    studio_owner = "any" if owner == "unassigned" else owner
    if studio_owner not in ("claude", "gemini", "codex", "mike", "any"):
        raise StudioError("Owner must be claude, gemini, codex, mike, or unassigned.")
    try:
        await _run_studio("assign", task_id, studio_owner)
    except StudioError as exc:
        if "invalid choice: 'assign'" in str(exc):
            raise StudioError("Overland tools/studio needs the 'assign' command before tasks can be reassigned.") from None
        raise


async def set_task_status(task_id: str, status: str) -> None:
    """Manually change an Overland task's status (`open` or `in_progress`) via `tools/studio status`."""
    if not TASK_ID_RE.fullmatch(task_id):
        raise StudioError("Invalid Overland task ID.")
    if status not in ("open", "in_progress"):
        raise StudioError("Status must be open or in_progress.")
    try:
        await _run_studio("status", task_id, status)
    except StudioError as exc:
        if "invalid choice: 'status'" in str(exc):
            raise StudioError("Overland tools/studio needs the 'status' command for this stage change.") from None
        raise


async def drop_task(task_id: str) -> None:
    """Abandon an unfinished Overland task and release its locks via `tools/studio drop`."""
    if not TASK_ID_RE.fullmatch(task_id):
        raise StudioError("Invalid Overland task ID.")
    await _run_studio("drop", task_id)


async def _run_studio(*args: str) -> str:
    """Run Overland's own tools/studio from main/ (so it acts as Mike) and return what it printed."""
    tool = studio_bin()
    cwd = main_dir()
    if not tool.is_file() or not cwd.is_dir():
        raise StudioError("Overland tools/studio was not found on this machine.")
    cmd = [str(tool), *args]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=STUDIO_TIMEOUT)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()         # or it could still finish, after Mike was told it failed
        await proc.wait()
        raise StudioError("Overland tools/studio timed out.") from None
    except OSError as exc:
        raise StudioError(f"Could not run Overland tools/studio: {exc}") from exc

    stdout = stdout_b.decode("utf-8", errors="replace").strip()
    stderr = stderr_b.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        raise StudioError(stderr or stdout or f"tools/studio exited with code {proc.returncode}.")
    return stdout


class BoardWatcher:
    """Watches Overland's studio state mtimes and emits trigger-only SSE events when tasks or locks change.

    Lives on `app.state.board_watcher` (never a module-level global), started/stopped by lifespan().
    """

    def __init__(self, interval: float = 5.0) -> None:
        self._interval = interval
        self._task: asyncio.Task[None] | None = None
        self._sig: tuple[int, ...] | None = None

    def _signature(self) -> tuple[int, ...] | None:
        sdir = state_dir()
        if not sdir.is_dir():
            return None
        paths = [
            sdir / "studio.sqlite",
            sdir / "studio.sqlite-wal",
            sdir / "tasks",
            sdir / "tasks" / "complete",
            sdir / "reviews",
        ]
        vals: list[int] = []
        for p in paths:
            try:
                st = p.stat()
                vals.append(st.st_mtime_ns)
                vals.append(st.st_size)
            except OSError:
                vals.append(0)
                vals.append(0)
        return tuple(vals)

    async def start(self) -> None:
        if config.NO_FETCH or self._task is not None:
            return
        self._sig = self._signature()
        self._task = asyncio.create_task(self._loop(), name="board-watcher")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._interval)
                sig = self._signature()
                if sig != self._sig:
                    self._sig = sig
                    notify.board()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("board watcher failed")
