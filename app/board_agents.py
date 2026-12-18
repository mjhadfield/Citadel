"""Agents tab on the Unreal page (#unreal): what the Overland agents are doing, live, and a record of it afterwards.

Reads two transcript formats strictly read-only, a few lines behind the agent, and keeps its own compact copy in
hub.sqlite (`agent_sessions`, `agent_events`) so the record outlives the agents' own clean-ups (Mike, 2026-12-17):
- Claude Code: `~/.claude/projects/<encoded cwd>/<session>.jsonl` (subagents in `<session>/subagents/agent-*.jsonl`).
- Antigravity (Gemini): `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript_full.jsonl` (or
  `transcript.jsonl`), filtered to Overland sessions and their spawned subagents; never touches `~/.gemini` auth files.

What is kept: Mike's prompts, the agent's narration, its thinking summaries (Claude's API hides raw thinking so empty
blocks are skipped; Antigravity logs summaries directly), each tool step (shortened), task-list updates, and every
image the agent looked at (renders, screenshots), saved under `DATA_DIR/board_agents/` by content hash.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import unquote

from . import config, db, logbook, notify

log = logging.getLogger("hub.board")

MAX_TEXT = 12_000        # narration, thinking, prompts
MAX_BODY = 2_000         # a tool's input
MAX_RESULT = 1_500       # a tool's output
MAX_IMAGE = 12 * 1024 * 1024
LIVE_SECONDS = 120       # a transcript written to this recently is a session at work
INGEST_BUDGET_S = 4.0    # one pass stops after this long and carries on next time (the first pass reads months)
CHUNK = 32 * 1024 * 1024

IMAGE_NAME_RE = re.compile(r"^[0-9a-f]{40}\.(?:png|jpg|webp|gif)$")
CARD_RE = re.compile(r"\bb-[0-9a-f]{8}\b")
CLAIM_RE = re.compile(r"tools/studio\s+(?:claim|new|submit|land)\s+([a-z0-9][a-z0-9-]{1,80})")
STUDIO_CMD_RE = re.compile(
    r"(?:^|[\s;&|/])tools/studio\s+(?:board|claim|new|submit|land|status|reopen|assign|drop|editor|blender|build|test|check|lock|unlock|lease|ask|answer|review|sync)\b"
)
BOARD_CMD_RE = re.compile(
    r"(?:^|[\s;&|])(?:[^\s]*board_cli\.py|board)\s+(?:status|ls|show|add|edit|move|promote|check|comment|scratch)\b"
)
GIT_BRANCH_RE = re.compile(r"\bgit\s+(?:checkout|switch)\s+(?:-[bcC]\s+)?([A-Za-z0-9._/-]{2,80})")
TASK_FILE_RE = re.compile(r"/state/tasks/(?:complete/)?([a-z0-9][a-z0-9-]{1,80})\.md$")
SUBAGENT_ID_RE = re.compile(r'"conversationId"\s*:\s*"([A-Za-z0-9_-]{8,64})"')
USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
STRIP_TAG_RE = re.compile(r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>", re.DOTALL)
EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}
MIME = {v: k for k, v in EXT.items()}
PLAN_TOOLS = {"mcp__ccd_turn__update_plan", "TodoWrite"}
QUIET_TOOLS = {"ToolSearch", "ReadNotifications", "mcp__ccd_session__mark_chapter", "update_focus"}
TOOL_LABELS = {
    "run_command": "Command",
    "read_file": "Read",
    "write_file": "Write",
    "edit_file": "Edit",
    "search_web": "Web search",
    "invoke_subagent": "Subagent",
    "run_workflow": "Workflow",
    "swarm": "Swarm",
    "send_message": "Message",
    "ask_question": "Question",
    "manage_task": "Task",
    "schedule": "Schedule",
    "webview_browser": "Browser",
    "enter_plan_mode": "Plan mode",
    "exit_plan_mode": "Exit plan",
}

_ingest_lock = threading.Lock()
# Cache for checking whether a Gemini brain transcript belongs to Overland: path -> (mtime_ns, size, ov_key, is_overland).
_gemini_probe_cache: dict[str, tuple[int, int, frozenset[str], bool]] = {}


class _Source(NamedTuple):
    path: Path
    sid: str
    parent: str | None
    agent: str
    title: str = ""


def image_dir() -> Path:
    d = config.DATA_DIR / "board_agents"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _encode(path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _overland_bases() -> list[str]:
    bases = [str(config.OVERLAND_DIR)]
    try:
        resolved = config.OVERLAND_DIR.resolve()
        if str(resolved) not in bases:
            bases.append(str(resolved))
        # Also include the ~/Projects/Overland symlink if HUB_OVERLAND_DIR was passed as the resolved /mnt/data path.
        link = config.PROJECTS_DIR / "Overland"
        if str(link) not in bases and link.exists() and link.resolve() == resolved:
            bases.append(str(link))
    except OSError:
        pass
    return bases


def _decode_gemini_args(args: Any) -> dict[str, Any]:
    """Antigravity logs tool_calls[].args as a dict of JSON-encoded strings; decode each value when valid JSON."""
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in args.items():
        if isinstance(v, str):
            try:
                out[k] = json.loads(v)
            except ValueError:
                out[k] = v
        else:
            out[k] = v
    return out


def _gemini_transcript_in(folder: Path) -> Path | None:
    logs = folder / ".system_generated" / "logs"
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        p = logs / name
        if p.is_file():
            return p
    return None


def _is_overland_gemini(path: Path, ov_bases: list[str]) -> bool:
    """True when an Antigravity transcript touches Overland files or runs Overland board/studio commands."""
    try:
        st = path.stat()
    except OSError:
        return False
    ov_key = frozenset(ov_bases)
    cached = _gemini_probe_cache.get(str(path))
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size and cached[2] == ov_key:
        return cached[3]
    needles = [b.encode("utf-8", "ignore") for b in ov_bases] + [b"tools/studio", b"board_cli.py"]
    matched = False
    try:
        with path.open("rb") as fh:
            for raw in fh:
                if b'"tool_calls"' not in raw or not any(n in raw for n in needles):
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                for tc in d.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    name = tc.get("name") or ""
                    inp = _decode_gemini_args(tc.get("args"))
                    if name in ("read_file", "write_file", "edit_file"):
                        p = str(inp.get("Path") or "")
                        if any(p == b or p.startswith(b + "/") for b in ov_bases):
                            matched = True
                            break
                    elif name == "run_command":
                        cmd = str(inp.get("CommandLine") or "")
                        first = cmd.splitlines()[0] if cmd else ""
                        if (
                            STUDIO_CMD_RE.search(cmd)
                            or BOARD_CMD_RE.search(cmd)
                            or any(f"cd {b}" in cmd or f"cd '{b}" in cmd or f'cd "{b}' in cmd or f"{b}/" in first for b in ov_bases)
                        ):
                            matched = True
                            break
                if matched:
                    break
    except OSError:
        return False
    _gemini_probe_cache[str(path)] = (st.st_mtime_ns, st.st_size, ov_key, matched)
    return matched


def transcript_dirs() -> list[Path]:
    """Claude's project folders for Overland and its checkouts (main/, claude/, gemini/ and their worktrees)."""
    root = config.CLAUDE_PROJECTS_DIR
    if not root.is_dir():
        return []
    prefixes = {_encode(Path(b)) for b in _overland_bases()}
    out = []
    for d in root.iterdir():
        if d.is_dir() and any(d.name == p or d.name.startswith(p + "-") for p in prefixes):
            out.append(d)
    return out


def transcript_files(known_gemini: dict[str, tuple[str, str | None, str]] | None = None) -> list[_Source]:
    """Overland transcripts and explicitly published Codex reports, newest first."""
    found: list[tuple[float, _Source]] = []
    reports = config.OVERLAND_DIR / "codex-reports"
    if not reports.is_symlink():
        for path in reports.glob("*/events.jsonl"):
            folder = path.parent
            if not re.fullmatch(r"[a-z0-9-]{1,80}", folder.name):
                continue
            try:
                if not folder.is_symlink() and not path.is_symlink() and path.is_file():
                    found.append((path.stat().st_mtime, _Source(path, "codex-" + folder.name, None, "codex")))
            except OSError:
                continue
    for d in transcript_dirs():
        for f in d.glob("*.jsonl"):
            try:
                found.append((f.stat().st_mtime, _Source(f, f.stem, None, "claude")))
            except OSError:
                continue
        for f in d.glob("*/subagents/agent-*.jsonl"):
            parent = f.parent.parent.name
            try:
                found.append((f.stat().st_mtime, _Source(f, f"{parent}:{f.stem.removeprefix('agent-')}", parent, "claude")))
            except OSError:
                continue
    brain = config.GEMINI_BRAIN_DIR
    if brain.is_dir():
        ov_bases = _overland_bases()
        seen_paths: set[str] = set()
        known_map = known_gemini or {}
        for d in brain.iterdir():
            if not d.is_dir():
                continue
            p = _gemini_transcript_in(d)
            if p is None:
                continue
            sp = str(p)
            if sp in known_map:
                sid, parent, title = known_map[sp]
                try:
                    found.append((p.stat().st_mtime, _Source(p, sid, parent, "gemini", title)))
                    seen_paths.add(sp)
                except OSError:
                    continue
                continue
            if _is_overland_gemini(p, ov_bases):
                try:
                    found.append((p.stat().st_mtime, _Source(p, d.name, None, "gemini")))
                    seen_paths.add(sp)
                except OSError:
                    continue
        for sp, (sid, parent, title) in known_map.items():
            if sp not in seen_paths:
                p = Path(sp)
                try:
                    if p.is_file():
                        found.append((p.stat().st_mtime, _Source(p, sid, parent, "gemini", title)))
                except OSError:
                    continue
    found.sort(key=lambda t: t[0], reverse=True)
    return [src for _, src in found]


def _ts(value: Any) -> float:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return 0.0
    return 0.0


def _clip(text: Any, limit: int) -> str:
    s = logbook.redact(text if isinstance(text, str) else json.dumps(text, ensure_ascii=False))
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _short_path(p: str) -> str:
    bases = _overland_bases()
    if "/mnt/data/Unreal/Overland" not in bases:
        bases.append("/mnt/data/Unreal/Overland")
    for base in bases:
        if p.startswith(base + "/"):
            rest = p[len(base) + 1:]
            return rest.split("/", 1)[1] if rest.split("/", 1)[0] in ("main", "claude", "gemini") and "/" in rest else rest
    return p.replace(str(Path.home()), "~")


def describe_tool(name: str, inp: dict[str, Any]) -> tuple[str, str]:
    """A one-line title and a short body for a tool call."""
    def g(k: str) -> str:
        v = inp.get(k)
        return v if isinstance(v, str) else ""
    if name == "Bash":
        cmd = g("command")
        return (g("description") or cmd.splitlines()[0] if cmd else "Shell command"), cmd
    if name == "run_command":
        cmd = g("CommandLine")
        return (g("toolSummary") or (cmd.splitlines()[0] if cmd else "Shell command")), cmd
    if name in ("Read", "Write", "Edit", "NotebookEdit"):
        path = _short_path(g("file_path") or g("notebook_path"))
        if name == "Edit":
            return path, f"- {g('old_string')}\n+ {g('new_string')}"
        return path, g("content") if name == "Write" else ""
    if name in ("read_file", "write_file", "edit_file"):
        path = _short_path(g("Path"))
        if name == "edit_file":
            return path, f"- {g('Target')}\n+ {g('Replacement')}"
        return path, g("Content") if name == "write_file" else ""
    if name in ("Grep", "Glob"):
        return g("pattern"), g("path")
    if name == "search_web":
        return g("query"), g("domain")
    if name in ("Agent", "Task"):
        return g("description") or "Subagent", g("prompt")
    if name == "invoke_subagent":
        return g("Role") or g("TypeName") or "Subagent", g("Prompt")
    if name == "Workflow":
        m = re.search(r"name:\s*['\"]([^'\"]+)", g("script"))
        return (m.group(1) if m else g("name") or "Workflow"), g("script")
    if name == "run_workflow":
        return g("Description") or _short_path(g("ScriptPath")) or "Workflow", g("Script") or g("ScriptPath")
    if name == "swarm":
        label = f"{g('action')} {g('name')}".strip()
        return label or g("title") or "Swarm", g("brief")
    if name == "send_message":
        rec = g("Recipient")
        return (f"To {rec[:8]}" if rec else "Message"), g("Message")
    if name == "ask_question":
        qs = inp.get("questions")
        if isinstance(qs, list) and qs and isinstance(qs[0], dict):
            first = str(qs[0].get("question") or "Question")
            body = "\n".join(f"- {q.get('question', '')}" for q in qs if isinstance(q, dict))
            return first, body
        return "Question", json.dumps(inp, ensure_ascii=False)
    if name == "manage_task":
        return f"{g('Action')} {g('TaskId')}".strip() or "Task", g("Input")
    if name == "schedule":
        dur = inp.get("DurationSeconds")
        head = g("CronExpression") or (f"{dur}s timer" if dur else "Schedule")
        return head, g("Prompt")
    if name == "webview_browser":
        return g("action") or g("url") or "Browser", json.dumps(inp, ensure_ascii=False)
    if name == "Skill":
        return g("skill"), g("args")
    if name.endswith("__browser_batch"):
        acts = [a.get("input", {}) for a in inp.get("actions") or [] if isinstance(a, dict)]
        said = [a.get("action_summary") or a.get("url") for a in acts if isinstance(a, dict) and (a.get("action_summary") or a.get("url"))]
        return "; ".join(said) or f"{len(acts)} browser steps", json.dumps(inp, ensure_ascii=False)
    if name.endswith("__computer") or name.endswith("__navigate"):
        return g("action_summary") or g("url") or g("action"), ""
    for k in ("description", "summary", "title", "query", "url", "path", "name", "Path", "Prompt"):
        if g(k):
            return g(k), json.dumps(inp, ensure_ascii=False)
    return "", json.dumps(inp, ensure_ascii=False)


def tool_label(name: str) -> str:
    if name in TOOL_LABELS:
        return TOOL_LABELS[name]
    if name.startswith("mcp__"):
        parts = name.split("__")
        return f"{parts[1].replace('_', ' ')}: {parts[-1].replace('_', ' ')}" if len(parts) >= 3 else name
    return name


def apply_plan(plan: list[dict[str, Any]], name: str, inp: dict[str, Any]) -> list[dict[str, Any]]:
    """The session's task list after one update_plan / TodoWrite call (update_plan also takes advance/done/start)."""
    if name == "TodoWrite":
        todos = inp.get("todos") or []
        return [{"content": str(t.get("content") or t.get("activeForm") or ""), "status": str(t.get("status") or "pending")}
                for t in todos if isinstance(t, dict)]
    if isinstance(inp.get("items"), list):
        plan = [{"content": str(t.get("content") or ""), "status": str(t.get("status") or "pending")}
                for t in inp["items"] if isinstance(t, dict)]
        if inp.get("intro"):
            plan = [{"content": str(inp["intro"]), "status": "intro"}] + plan
        return plan
    plan = [dict(t) for t in plan]
    steps = [t for t in plan if t.get("status") != "intro"]
    if inp.get("advance"):
        cur = next((t for t in steps if t["status"] == "in_progress"), None)
        if cur:
            cur["status"] = "completed"
        nxt = next((t for t in steps if t["status"] == "pending"), None)
        if nxt:
            nxt["status"] = "in_progress"
    for i in inp.get("done") or []:
        if isinstance(i, int) and 1 <= i <= len(steps):
            steps[i - 1]["status"] = "completed"
    start = inp.get("start")
    if isinstance(start, int) and 1 <= start <= len(steps):
        for t in steps:
            if t["status"] == "in_progress":
                t["status"] = "pending"
        steps[start - 1]["status"] = "in_progress"
    return plan


def apply_gemini_plan(inp: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalise Antigravity's update_steps payload into the shared [{content, status}] checklist format."""
    steps = inp.get("steps")
    if not isinstance(steps, list):
        return []
    out: list[dict[str, Any]] = []
    for item in steps:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        raw_status = str(item.get("status") or "pending")
        status = "completed" if raw_status == "done" else raw_status
        out.append({"content": title, "status": status})
    return out


def _store_image_bytes(raw: bytes, ext: str) -> str:
    if not raw or len(raw) > MAX_IMAGE:
        return ""
    name = f"{hashlib.sha1(raw).hexdigest()}.{ext}"
    path = image_dir() / name
    if not path.exists():
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(raw)
        tmp.replace(path)
    return name


def _save_image(block: dict[str, Any]) -> str:
    src = block.get("source") or {}
    if src.get("type") != "base64":
        return ""
    ext = EXT.get(str(src.get("media_type")))
    if not ext:
        return ""
    try:
        raw = base64.b64decode(src.get("data") or "", validate=False)
    except (binascii.Error, ValueError):
        return ""
    return _store_image_bytes(raw, ext)


def _save_image_file(uri: str, mime: str, session_root: Path) -> str:
    """Copy a Gemini transcript media file into the content-hash store; strictly confined inside session_root."""
    ext = EXT.get(str(mime))
    if not ext or not uri:
        return ""
    raw_path = unquote(uri.removeprefix("file://")) if uri.startswith("file://") else uri
    try:
        target = Path(raw_path).resolve()
        target.relative_to(session_root.resolve())
        if not target.is_file():
            return ""
        size = target.stat().st_size
        if size <= 0 or size > MAX_IMAGE:
            return ""
        raw = target.read_bytes()
    except (OSError, ValueError):
        return ""
    return _store_image_bytes(raw, ext)


class _Session:
    """In-memory state for one transcript while new lines are read into it."""

    def __init__(self, row: Any) -> None:
        self.id = row["id"]
        self.plan = json.loads(row["plan_json"] or "[]")
        self.cards: list[str] = json.loads(row["card_ids"] or "[]")
        self.fields = {k: row[k] for k in ("title", "cwd", "branch", "task_id", "model", "last_text", "started_at", "updated_at")}
        self.n_events = row["n_events"]
        self.n_images = row["n_images"]
        self.tool_names: dict[str, str] = {}
        self.new_children: list[_Source] = []

    def cards_from(self, text: str) -> None:
        for c in CARD_RE.findall(text or ""):
            if c not in self.cards:
                self.cards.append(c)


def _add(con, s: _Session, ts: float, kind: str, **kw: Any) -> int:
    cur = con.execute(
        "INSERT INTO agent_events (session_id, ts, kind, tool, tool_id, title, body, result, is_error, image) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (s.id, ts, kind, kw.get("tool", ""), kw.get("tool_id", ""), kw.get("title", ""), kw.get("body", ""),
         kw.get("result", ""), int(bool(kw.get("is_error"))), kw.get("image", "")))
    s.n_events += 1
    if kw.get("image"):
        s.n_images += 1
    return int(cur.lastrowid)


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _codex_line(con, s: _Session, d: dict[str, Any], folder: Path) -> None:
    """Only explicit project updates. Never read Codex chat history."""
    ts = _ts(d.get("timestamp"))
    body = d.get("note")
    if not ts or not isinstance(body, str) or not body.strip():
        return
    text = _clip(body.strip(), MAX_TEXT)
    if not s.fields["title"]:
        s.fields["title"] = text.splitlines()[0][:200]
        s.fields["cwd"] = str(config.OVERLAND_DIR)
    s.fields["started_at"] = s.fields["started_at"] or ts
    s.fields["updated_at"] = max(s.fields["updated_at"], ts)
    s.fields["last_text"] = text[:400]
    s.cards_from(text)
    _add(con, s, ts, "say", body=text)
    name = d.get("image")
    if isinstance(name, str) and IMAGE_NAME_RE.fullmatch(name):
        mime = next(k for k, ext in EXT.items() if name.endswith("." + ext))
        image = _save_image_file(str(folder / name), mime, folder)
        if image:
            _add(con, s, ts, "image", title=text[:200], image=image)


def _line(con, s: _Session, d: dict[str, Any]) -> None:
    typ = d.get("type")
    if typ == "custom-title" and d.get("customTitle"):
        s.fields["title"] = str(d["customTitle"])[:200]
        s.cards_from(s.fields["title"])
        return
    if typ not in ("user", "assistant"):
        return
    ts = _ts(d.get("timestamp"))
    if ts:
        s.fields["started_at"] = s.fields["started_at"] or ts
        s.fields["updated_at"] = max(s.fields["updated_at"], ts)
    if d.get("cwd"):
        s.fields["cwd"] = str(d["cwd"])
    br = d.get("gitBranch")
    if br and br != "HEAD":
        s.fields["branch"] = str(br)
        if not s.fields["task_id"] or "/" in br:
            tail = br.split("/", 1)[1] if "/" in br else ""
            if tail and br.split("/", 1)[0] in ("claude", "gemini"):
                s.fields["task_id"] = tail
    msg = d.get("message") or {}
    content = msg.get("content")
    if typ == "assistant":
        if msg.get("model") and not str(msg["model"]).startswith("<"):
            s.fields["model"] = str(msg["model"])
        for b in content if isinstance(content, list) else []:
            bt = b.get("type")
            if bt == "text" and b.get("text", "").strip():
                text = _clip(b["text"].strip(), MAX_TEXT)
                _add(con, s, ts, "say", body=text)
                s.fields["last_text"] = text[:400]
            elif bt == "thinking" and (b.get("thinking") or "").strip():
                _add(con, s, ts, "think", body=_clip(b["thinking"].strip(), MAX_TEXT))
            elif bt == "tool_use":
                name, inp, tid = str(b.get("name") or ""), b.get("input") or {}, str(b.get("id") or "")
                if not isinstance(inp, dict):
                    inp = {}
                s.tool_names[tid] = name
                if name in QUIET_TOOLS:
                    continue
                if name in PLAN_TOOLS:
                    s.plan = apply_plan(s.plan, name, inp)
                    if "items" in inp or "todos" in inp:
                        _add(con, s, ts, "plan", tool=name, tool_id=tid, title=_clip(inp.get("intro") or "Task list", 300),
                             body=json.dumps(s.plan, ensure_ascii=False))
                    continue
                if name == "mcp__ccd_turn__wrap_up":
                    # wrap_up checks off the task list in the app: the step still in progress is done.
                    s.plan = [dict(t, status="completed") if t.get("status") == "in_progress" else t for t in s.plan]
                    body = "\n\n".join(x for x in (inp.get("recap"), inp.get("ask") and f"Asks: {inp['ask']}") if x)
                    _add(con, s, ts, "wrap", tool=name, tool_id=tid, title="Wrap-up", body=_clip(body, MAX_TEXT))
                    continue
                title, body = describe_tool(name, inp)
                if name == "Bash":
                    m = CLAIM_RE.search(inp.get("command") or "")
                    if m:
                        s.fields["task_id"] = m.group(1)
                    s.cards_from(inp.get("command") or "")
                kind = "agent" if name in ("Agent", "Task", "Workflow") else "tool"
                _add(con, s, ts, kind, tool=name, tool_id=tid, title=_clip(title, 300), body=_clip(body, MAX_BODY))
        return
    # user line: Mike's prompt, a tool's result, or Claude Code's own bookkeeping
    if d.get("isMeta"):
        return
    if d.get("isCompactSummary"):
        _add(con, s, ts, "note", title="Context compacted: the session carried on from a summary")
        return
    if isinstance(content, str):
        text = content.strip()
        if text and not text.startswith("<") and d.get("origin", {}).get("kind", "human") == "human":
            _add(con, s, ts, "prompt", body=_clip(text, MAX_TEXT))
            s.cards_from(text)
        elif text.startswith("<command-name>"):
            m = re.search(r"<command-name>([^<]+)</command-name>", text)
            if m:
                _add(con, s, ts, "prompt", body=_clip(m.group(1), 200))
        return
    for b in content if isinstance(content, list) else []:
        if b.get("type") == "text" and isinstance(b.get("text"), str) and not b["text"].startswith("<") and d.get("origin", {}).get("kind") == "human":
            _add(con, s, ts, "prompt", body=_clip(b["text"].strip(), MAX_TEXT))
            s.cards_from(b["text"])
        if b.get("type") != "tool_result":
            continue
        tid = str(b.get("tool_use_id") or "")
        name = s.tool_names.get(tid, "")
        inner = b.get("content")
        text = _text_of(inner)
        is_err = bool(b.get("is_error"))
        if name and name not in QUIET_TOOLS and name not in PLAN_TOOLS and name != "mcp__ccd_turn__wrap_up" and (text or is_err):
            con.execute("UPDATE agent_events SET result=?, is_error=? WHERE session_id=? AND tool_id=?",
                        (_clip(text.strip(), MAX_RESULT), int(is_err), s.id, tid))
        for blk in inner if isinstance(inner, list) else []:
            if isinstance(blk, dict) and blk.get("type") == "image":
                stored = _save_image(blk)
                if stored:
                    row = con.execute("SELECT title FROM agent_events WHERE session_id=? AND tool_id=? ORDER BY id DESC LIMIT 1",
                                      (s.id, tid)).fetchone()
                    cap = (row["title"] if row else "") or tool_label(name)
                    if name == "Read" and "/" in cap:
                        cap = cap.rsplit("/", 1)[1]
                    _add(con, s, ts, "image", tool=name, tool_id=tid, title=cap, image=stored)


def _clean_gemini_prompt(content: str) -> str:
    m = USER_REQ_RE.search(content)
    if m:
        return m.group(1).strip()
    return STRIP_TAG_RE.sub("", content).strip()


def _clean_gemini_result(content: str) -> str:
    lines = content.splitlines()
    i = 0
    while i < len(lines) and (lines[i].startswith("Created At: ") or lines[i].startswith("Completed At: ")):
        i += 1
    return "\n".join(lines[i:]).strip()


def _gemini_infer_context(s: _Session, name: str, inp: dict[str, Any], ov_bases: list[str]) -> None:
    """Infer Overland checkout (cwd), branch, task_id, and card links from Gemini's tool arguments."""
    if name in ("read_file", "write_file", "edit_file"):
        p = str(inp.get("Path") or "")
        for base in ov_bases:
            if p.startswith(base + "/"):
                seg = p[len(base) + 1:].split("/", 1)[0]
                if seg in ("main", "claude", "gemini"):
                    s.fields["cwd"] = str(config.OVERLAND_DIR / seg)
                break
        if not s.fields["task_id"]:
            m = TASK_FILE_RE.search(p)
            if m:
                s.fields["task_id"] = m.group(1)
        return
    if name == "run_command":
        cmd = str(inp.get("CommandLine") or "")
        for base in ov_bases:
            for co in ("gemini", "claude", "main"):
                if f"{base}/{co}" in cmd:
                    s.fields["cwd"] = str(config.OVERLAND_DIR / co)
                    break
        m = CLAIM_RE.search(cmd)
        if m:
            s.fields["task_id"] = m.group(1)
        bm = GIT_BRANCH_RE.search(cmd)
        if bm:
            br = bm.group(1)
            if br not in ("HEAD", "--") and not br.startswith("-"):
                s.fields["branch"] = br
                if "/" in br and br.split("/", 1)[0] in ("claude", "gemini"):
                    s.fields["task_id"] = br.split("/", 1)[1]
        s.cards_from(cmd)


def _gemini_line(con, s: _Session, d: dict[str, Any], session_root: Path, ov_bases: list[str]) -> None:
    typ = d.get("type")
    ts = _ts(d.get("created_at"))
    if ts:
        s.fields["started_at"] = s.fields["started_at"] or ts
        s.fields["updated_at"] = max(s.fields["updated_at"], ts)

    if typ == "USER_INPUT":
        text = _clean_gemini_prompt(str(d.get("content") or ""))
        if text:
            _add(con, s, ts, "prompt", body=_clip(text, MAX_TEXT))
            s.cards_from(text)
            if not s.fields["title"]:
                first = " ".join(text.splitlines()[0].split())
                s.fields["title"] = first[:120]
        for m in d.get("media") or []:
            if isinstance(m, dict):
                stored = _save_image_file(str(m.get("uri") or ""), str(m.get("mime_type") or ""), session_root)
                if stored:
                    cap = Path(unquote(str(m.get("uri") or "").removeprefix("file://"))).name or "Uploaded image"
                    _add(con, s, ts, "image", title=cap, image=stored)
        return

    if typ == "CHECKPOINT":
        _add(con, s, ts, "note", title="Context compacted: the session carried on from a summary")
        return

    if typ == "PLANNER_RESPONSE":
        if d.get("model"):
            s.fields["model"] = str(d["model"])
        thinking = (d.get("thinking") or "").strip()
        if thinking:
            _add(con, s, ts, "think", body=_clip(thinking, MAX_TEXT))
        say = (d.get("content") or "").strip()
        if say:
            text = _clip(say, MAX_TEXT)
            _add(con, s, ts, "say", body=text)
            s.fields["last_text"] = text[:400]
            s.cards_from(text)
        p_idx = d.get("step_index")
        for k, tc in enumerate(d.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            name = str(tc.get("name") or "")
            inp = _decode_gemini_args(tc.get("args"))
            # Tool call k in PLANNER_RESPONSE step P produces GENERIC step P + 1 + k.
            tid = f"step-{p_idx + 1 + k}" if isinstance(p_idx, int) else ""
            if tid:
                s.tool_names[tid] = name
            _gemini_infer_context(s, name, inp, ov_bases)
            if name in QUIET_TOOLS:
                continue
            if name == "update_steps":
                new_plan = apply_gemini_plan(inp)
                if new_plan:
                    old_titles = [t.get("content") for t in s.plan if t.get("status") != "intro"]
                    new_titles = [t.get("content") for t in new_plan]
                    s.plan = new_plan
                    if new_titles != old_titles:
                        _add(con, s, ts, "plan", tool=name, tool_id=tid, title=_clip(f"{len(new_plan)} steps", 300),
                             body=json.dumps(s.plan, ensure_ascii=False))
                continue
            title, body = describe_tool(name, inp)
            kind = "agent" if name in ("Agent", "Task", "Workflow", "invoke_subagent", "run_workflow", "swarm") else "tool"
            _add(con, s, ts, kind, tool=name, tool_id=tid, title=_clip(title, 300), body=_clip(body, MAX_BODY))
        return

    if typ != "GENERIC":
        return

    g_idx = d.get("step_index")
    tid = f"step-{g_idx}" if isinstance(g_idx, int) else ""
    name = s.tool_names.get(tid, "")
    cleaned = _clean_gemini_result(str(d.get("content") or ""))
    err_txt = str(d.get("error") or "").strip()
    is_err = (d.get("status") == "ERROR") or bool(err_txt) or (isinstance(d.get("exit_code"), int) and d["exit_code"] != 0)
    result_text = cleaned or err_txt
    ev_row = None
    if tid:
        # Match the latest event with this tool_id in case Antigravity rewound and reused step_index values.
        ev_row = con.execute(
            "SELECT id, title FROM agent_events WHERE session_id=? AND tool_id=? ORDER BY id DESC LIMIT 1",
            (s.id, tid),
        ).fetchone()
    if ev_row and name and name not in QUIET_TOOLS and name != "update_steps" and (result_text or is_err):
        con.execute("UPDATE agent_events SET result=?, is_error=? WHERE id=?",
                    (_clip(result_text, MAX_RESULT), int(is_err), ev_row["id"]))

    if name == "invoke_subagent" and result_text:
        m = SUBAGENT_ID_RE.search(result_text)
        if m:
            child_id = m.group(1)
            child_dir = config.GEMINI_BRAIN_DIR / child_id
            child_path = _gemini_transcript_in(child_dir)
            if child_path is not None:
                role = (ev_row["title"] if ev_row else "") or "Subagent"
                con.execute(
                    "INSERT OR IGNORE INTO agent_sessions (id, agent, kind, parent_id, source_path, title) VALUES (?,?,?,?,?,?)",
                    (child_id, "gemini", "subagent", s.id, str(child_path), role[:200]),
                )
                con.execute(
                    "UPDATE agent_sessions SET kind='subagent', parent_id=?, title=CASE WHEN ? != '' THEN ? ELSE title END WHERE id=? AND parent_id IS NULL",
                    (s.id, role[:200], role[:200], child_id),
                )
                s.new_children.append(_Source(child_path, child_id, s.id, "gemini", role[:200]))

    for m in d.get("media") or []:
        if not isinstance(m, dict):
            continue
        stored = _save_image_file(str(m.get("uri") or ""), str(m.get("mime_type") or ""), session_root)
        if stored:
            cap = (ev_row["title"] if ev_row else "") or tool_label(name)
            if name in ("Read", "read_file") and "/" in cap:
                cap = cap.rsplit("/", 1)[1]
            if not cap:
                cap = Path(unquote(str(m.get("uri") or "").removeprefix("file://"))).name or "Image"
            _add(con, s, ts, "image", tool=name, tool_id=tid, title=cap, image=stored)


def _subagent_title(path: Path) -> str:
    meta = path.with_name(path.name.replace(".jsonl", ".meta.json"))
    try:
        m = json.loads(meta.read_text())
        return str(m.get("description") or m.get("agentType") or "Subagent")[:200]
    except (OSError, ValueError):
        return "Subagent"


def ingest(budget_s: float = INGEST_BUDGET_S) -> dict[str, Any]:
    """Read new transcript lines into hub.sqlite. Returns {"changed": n sessions, "behind": bool}."""
    if not _ingest_lock.acquire(blocking=False):
        return {"changed": 0, "behind": True}
    try:
        return _ingest(budget_s)
    finally:
        _ingest_lock.release()


def _ingest(budget_s: float) -> dict[str, Any]:
    t0 = time.monotonic()
    changed, behind = 0, False
    ov_bases = _overland_bases()
    with db.db() as con:
        rows = con.execute("SELECT id, agent, parent_id, source_path, title, read_offset, source_size FROM agent_sessions").fetchall()
        known = {r["source_path"]: (r["read_offset"], r["source_size"]) for r in rows}
        known_gemini = {r["source_path"]: (r["id"], r["parent_id"], r["title"]) for r in rows if r["agent"] == "gemini"}
    queue: list[_Source] = list(transcript_files(known_gemini))
    queued_paths = {str(src.path) for src in queue}
    idx = 0
    while idx < len(queue):
        src = queue[idx]
        idx += 1
        path, sid, parent, agent = src.path, src.sid, src.parent, src.agent
        try:
            size = path.stat().st_size
        except OSError:
            continue
        offset, _ = known.get(str(path), (0, 0))
        if str(path) in known and size == offset:
            continue
        if time.monotonic() - t0 > budget_s:
            behind = True
            break
        with db.db() as con:
            row = con.execute("SELECT * FROM agent_sessions WHERE source_path=?", (str(path),)).fetchone()
            if row is None:
                init_title = src.title or (_subagent_title(path) if (agent == "claude" and parent) else "")
                con.execute("INSERT OR IGNORE INTO agent_sessions (id, agent, kind, parent_id, source_path, title) VALUES (?,?,?,?,?,?)",
                            (sid, agent, "subagent" if parent else "session", parent, str(path), init_title))
                row = con.execute("SELECT * FROM agent_sessions WHERE source_path=?", (str(path),)).fetchone()
                if row is None:  # same session id under another folder: skip the duplicate
                    continue
            offset = row["read_offset"]
            if size < offset:  # rewritten from scratch: start again
                con.execute("DELETE FROM agent_events WHERE session_id=?", (row["id"],))
                con.execute("UPDATE agent_sessions SET read_offset=0, n_events=0, n_images=0, plan_json='[]' WHERE id=?", (row["id"],))
                row = con.execute("SELECT * FROM agent_sessions WHERE id=?", (row["id"],)).fetchone()
                offset = 0
            s = _Session(row)
            # Tool results arrive after their calls: remember the names of calls already read.
            for r in con.execute("SELECT tool_id, tool FROM agent_events WHERE session_id=? AND tool_id != ''", (s.id,)):
                s.tool_names[r["tool_id"]] = r["tool"]
            with path.open("rb") as fh:
                fh.seek(offset)
                data = fh.read(CHUNK)
            end = data.rfind(b"\n")
            if end < 0:
                if len(data) >= CHUNK:  # one line bigger than a chunk: skip it rather than stall
                    offset += len(data)
                    con.execute("UPDATE agent_sessions SET read_offset=?, source_size=? WHERE id=?", (offset, size, s.id))
                continue
            session_root = path.parents[2] if agent == "gemini" and len(path.parents) >= 3 else path.parent
            for raw in data[: end + 1].splitlines():
                if not raw:
                    continue
                if agent == "claude" and (raw.startswith(b'{"type":"api-request') or raw.startswith(b'{"type":"data-flow')):
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(d, dict):
                    if agent == "codex":
                        _codex_line(con, s, d, path.parent)
                    elif agent == "gemini":
                        _gemini_line(con, s, d, session_root, ov_bases)
                    else:
                        _line(con, s, d)
            offset += end + 1
            if offset < size:
                behind = True
            f = s.fields
            con.execute(
                """UPDATE agent_sessions SET read_offset=?, source_size=?, title=?, cwd=?, branch=?, task_id=?, card_ids=?, model=?,
                   plan_json=?, last_text=?, n_events=?, n_images=?, started_at=?, updated_at=? WHERE id=?""",
                (offset, size, f["title"], f["cwd"], f["branch"], f["task_id"], json.dumps(s.cards[-12:]), f["model"],
                 json.dumps(s.plan, ensure_ascii=False), f["last_text"], s.n_events, s.n_images, f["started_at"], f["updated_at"], s.id))
            changed += 1
            known[str(path)] = (offset, size)
            for child in s.new_children:
                if str(child.path) not in queued_paths:
                    queued_paths.add(str(child.path))
                    queue.append(child)
    return {"changed": changed, "behind": behind}


# ---- reading ----

def _state(row: Any, mtimes: dict[str, float]) -> str:
    mt = mtimes.get(row["source_path"], 0)
    age = time.time() - max(mt, row["updated_at"] or 0)
    if age < LIVE_SECONDS:
        return "working"
    return "recent" if age < 3600 else "ended"


def _session_out(row: Any, mtimes: dict[str, float], thumbs: list[str] | None = None) -> dict[str, Any]:
    title = row["title"] or ""
    if not title:
        title = (row["last_text"] or "").split("\n", 1)[0][:80] or f"Session {row['id'][:8]}"
    return {
        "id": row["id"], "agent": row["agent"], "kind": row["kind"], "parent_id": row["parent_id"], "title": title,
        "checkout": Path(row["cwd"]).name if row["cwd"] else "", "branch": row["branch"], "task_id": row["task_id"],
        "card_ids": json.loads(row["card_ids"] or "[]"), "model": row["model"], "plan": json.loads(row["plan_json"] or "[]"),
        "last_text": row["last_text"], "n_events": row["n_events"], "n_images": row["n_images"],
        "started_at": row["started_at"], "updated_at": row["updated_at"], "state": _state(row, mtimes),
        "thumbs": thumbs or [],
    }


def _mtimes(rows: list[Any]) -> dict[str, float]:
    out = {}
    for r in rows:
        try:
            out[r["source_path"]] = Path(r["source_path"]).stat().st_mtime
        except OSError:
            pass
    return out


def list_sessions(days: int = 30) -> list[dict[str, Any]]:
    since = time.time() - days * 86400
    with db.db() as con:
        rows = con.execute("SELECT * FROM agent_sessions WHERE updated_at >= ? AND n_events > 0 ORDER BY updated_at DESC LIMIT 400", (since,)).fetchall()
        thumbs: dict[str, list[str]] = {}
        for r in con.execute(
            """SELECT session_id, id FROM (SELECT session_id, id, ROW_NUMBER() OVER (PARTITION BY session_id ORDER BY id DESC) AS n
               FROM agent_events WHERE image != '' AND ts >= ?) WHERE n <= 4""", (since,)):
            thumbs.setdefault(r["session_id"], []).append(str(r["id"]))
    mt = _mtimes(rows)
    return [_session_out(r, mt, thumbs.get(r["id"])) for r in rows]


def get_events(session_id: str, *, after: int = 0, before: int = 0, limit: int = 300) -> dict[str, Any]:
    limit = max(1, min(limit, 1000))
    with db.db() as con:
        row = con.execute("SELECT * FROM agent_sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise LookupError("That agent session was not found.")
        if after:
            evs = con.execute("SELECT * FROM agent_events WHERE session_id=? AND id>? ORDER BY id LIMIT ?", (session_id, after, limit)).fetchall()
        else:
            q = "SELECT * FROM agent_events WHERE session_id=?" + (" AND id<?" if before else "") + " ORDER BY id DESC LIMIT ?"
            evs = list(reversed(con.execute(q, (session_id, before, limit) if before else (session_id, limit)).fetchall()))
        has_more = bool(evs) and con.execute("SELECT 1 FROM agent_events WHERE session_id=? AND id<? LIMIT 1", (session_id, evs[0]["id"])).fetchone() is not None
        children = con.execute("SELECT * FROM agent_sessions WHERE parent_id=? ORDER BY started_at", (session_id,)).fetchall()
    mt = _mtimes([row, *children])
    return {
        "session": _session_out(row, mt),
        "children": [_session_out(c, mt) for c in children],
        "events": [{
            "id": e["id"], "ts": e["ts"], "kind": e["kind"], "tool": e["tool"], "label": tool_label(e["tool"]) if e["tool"] else "",
            "title": e["title"], "body": e["body"], "result": e["result"], "is_error": bool(e["is_error"]),
            "image": bool(e["image"]),
        } for e in evs],
        "has_more": has_more,
    }


def recent_images(limit: int = 60) -> list[dict[str, Any]]:
    with db.db() as con:
        rows = con.execute(
            """SELECT e.id, e.ts, e.title, e.session_id, s.title AS session_title, s.agent FROM agent_events e
               JOIN agent_sessions s ON s.id = e.session_id WHERE e.image != '' ORDER BY e.id DESC LIMIT ?""", (max(1, min(limit, 300)),)).fetchall()
    return [dict(r) for r in rows]


def resolve_image(event_id: int) -> tuple[Path, str]:
    with db.db() as con:
        row = con.execute("SELECT image FROM agent_events WHERE id=?", (event_id,)).fetchone()
    name = row["image"] if row else ""
    if not name or not IMAGE_NAME_RE.fullmatch(name):
        raise LookupError("That image was not found.")
    path = (image_dir() / name).resolve()
    path.relative_to(image_dir().resolve())
    if not path.is_file():
        raise LookupError("That image was not found.")
    return path, MIME[name.rsplit(".", 1)[1]]


class AgentWatcher:
    """Reads new transcript lines every few seconds and sends a trigger-only `agents` event when any arrive.

    Lives on `app.state.agent_watcher` (started/stopped by lifespan(), skipped when HUB_NO_FETCH=1; the API also
    reads new lines whenever the Agents tab asks, so a scratch copy still works).
    """

    def __init__(self, interval: float = 4.0) -> None:
        self._interval = interval
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if config.NO_FETCH or self._task is not None:
            return
        self._task = asyncio.create_task(self._loop(), name="agent-watcher")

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
                res = await asyncio.to_thread(ingest)
                if res["changed"]:
                    notify.agents()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("agent watcher failed")
                await asyncio.sleep(30)
