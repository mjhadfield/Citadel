"""Project Board store (Unreal / Overland trial, extensible to any project).

Citadel owns planning cards (Ideas & Feature Specs) and comments in hub.sqlite. For studio-backed projects
(Overland), live execution tasks from `board_studio.snapshot()` are merged read-only so there is always one
single board with zero duplicate task lists.
"""
from __future__ import annotations

import json
import re
import secrets
import time
import zlib
from typing import Any

from . import board_studio, db

STAGES = ("idea", "spec", "ready", "in_progress", "review", "done")
ASSIGNEES = ("unassigned", "mike", "claude", "gemini", "codex")
PRIORITIES = ("low", "normal", "high", "urgent")
AUTHORS = ("mike", "claude", "gemini", "codex")

TAG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
CHECK_LINE_RE = re.compile(r"^(\s*[-*]\s+)\[([ xX])\](\s+.*)$")
SLUG_STRIP_RE = re.compile(r"[^a-z0-9]+")


# The board's area filter. Tags win, in this order (a car feature tagged gameplay is gameplay); tasks made straight in
# tools/studio have no tags, so they go by the first file they cover that says something.
AREA_TAGS = (
    ("Zombies", {"zombies"}), ("Interface", {"ui"}), ("Audio", {"audio"}), ("Gameplay", {"gameplay", "weapons"}),
    ("Vehicles", {"vehicles"}), ("Characters", {"character"}), ("World", {"area", "world", "gatwick", "roads", "biome"}),
    ("Core", {"core"}),
)
AREA_FILES = (
    ("Vehicles", ("SourceArt/Vehicles", "Content/Vehicles", "Source/Overland/Vehicles")),
    ("Characters", ("SourceArt/Character", "Content/Character", "Source/Overland/Character")),
    ("Gameplay", ("SourceArt/Weapons", "Content/Weapons", "Source/Overland/Weapons", "Source/Overland/Combat")),
    ("Interface", ("Source/Overland/UI",)),
    ("World", ("Content/Maps", "Content/Greybox", "Content/Cordon", "Content/Surfaces", "SourceArt/Cordon",
               "SourceArt/Surfaces", "Source/Overland/World", "tools/map")),
)
PLEASE_CHECK_RE = re.compile(r"\bplease check\b[ \t]*:?\s*", re.IGNORECASE)
WHATS_NEW_RE = re.compile(r"^\s*what(?:'s|’s| is) new\b[ \t]*:?\s*", re.IGNORECASE)
BULLET_RE = re.compile(r"^\s*[-*]\s+")


class BoardError(Exception):
    """User-facing error for board operations."""


def _now() -> int:
    return int(time.time())


def _clean_tags(tags: list[str] | None) -> list[str]:
    out: list[str] = []
    for raw in tags or []:
        t = str(raw or "").strip().lower().lstrip("#")
        if t and TAG_RE.fullmatch(t) and t not in out:
            out.append(t)
        if len(out) >= 12:
            break
    return out


def _parse_files_hint(raw: str) -> list[str]:
    parts = re.split(r"[\s,]+", (raw or "").strip())
    return [p for p in parts if p]


def area_of(tags: list[str], files: list[str]) -> str:
    for area, names in AREA_TAGS:
        if names & set(tags):
            return area
    for path in files:
        for area, roots in AREA_FILES:
            if path.startswith(roots):
                return area
    return "Project"


def review_summary(comments: list[dict[str, Any]]) -> dict[str, Any] | None:
    """What an agent's latest note says is new, and what it asks Mike to check (the format is in Overland's AGENTS.md)."""
    note = next((c for c in reversed(comments) if c["author"] != "mike"), None)
    if note is None:
        return None
    news, check = note["body"], []
    if m := PLEASE_CHECK_RE.search(news):
        asked, _, rest = news[m.end():].partition("\n\n")
        lines = [ln for ln in asked.splitlines() if ln.strip()]
        check = [BULLET_RE.sub("", ln).strip() for ln in lines] if any(BULLET_RE.match(ln) for ln in lines) else [" ".join(lines)]
        news = news[:m.start()].rstrip() + ("\n\n" + rest.strip() if rest.strip() else "")
    return {"author": note["author"], "at": note["created_at"], "news": WHATS_NEW_RE.sub("", news).strip(),
            "check": [c[0].upper() + c[1:] for c in check if c]}


def suggest_task_id(title: str) -> str:
    slug = SLUG_STRIP_RE.sub("-", (title or "").lower()).strip("-")[:36].strip("-")
    if len(slug) < 2:
        slug = "overland-task"
    return slug


def _ensure_project(slug: str) -> dict[str, Any]:
    with db.db() as con:
        row = con.execute("SELECT * FROM board_projects WHERE slug = ?", (slug,)).fetchone()
    if not row:
        raise BoardError(f"Unknown project '{slug}'.")
    return dict(row)


def list_projects() -> list[dict[str, Any]]:
    with db.db() as con:
        rows = con.execute(
            "SELECT * FROM board_projects WHERE archived = 0 ORDER BY sort_order ASC, name ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def _studio_reviews_map() -> dict[str, int]:
    with db.db() as con:
        rows = con.execute("SELECT task_id, reviewed_at FROM board_studio_reviews").fetchall()
    return {r["task_id"]: int(r["reviewed_at"]) for r in rows}


def _set_studio_review(con: Any, task_id: str, *, done: bool) -> int | None:
    if done:
        now = _now()
        con.execute(
            "INSERT OR REPLACE INTO board_studio_reviews (task_id, reviewed_at) VALUES (?, ?)",
            (task_id, now),
        )
        return now
    con.execute("DELETE FROM board_studio_reviews WHERE task_id = ?", (task_id,))
    return None


def _comments_map(item_ids: list[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    with db.db() as con:
        if item_ids is None:
            rows = con.execute("SELECT * FROM board_comments ORDER BY created_at ASC").fetchall()
        elif not item_ids:
            return {}
        else:
            marks = ",".join("?" * len(item_ids))
            rows = con.execute(
                f"SELECT * FROM board_comments WHERE item_id IN ({marks}) ORDER BY created_at ASC",
                item_ids,
            ).fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["item_id"], []).append({
            "id": r["id"],
            "item_id": r["item_id"],
            "author": r["author"],
            "body": r["body"],
            "created_at": r["created_at"],
        })
    return out


def _row_to_item(row: Any, comments: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    try:
        tags = json.loads(row["tags"] or "[]")
        if not isinstance(tags, list):
            tags = []
    except ValueError:
        tags = []
    body = row["body"] or ""
    check_done, check_total = board_studio.count_checks(body)
    return {
        "id": row["id"],
        "project_slug": row["project_slug"],
        "source": "board",
        "title": row["title"],
        "stage": row["stage"],
        "assignee": row["assignee"],
        "priority": row["priority"],
        "tags": tags,
        "body": body,
        "files_hint": row["files_hint"] or "",
        "files": _parse_files_hint(row["files_hint"] or ""),
        "linked_task_id": row["linked_task_id"] or "",
        "needs_mike": bool(row["needs_mike"]),
        "position": row["position"],
        "archived": bool(row["archived"]),
        "created_by": row["created_by"] or "mike",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "completed_at": row["completed_at"],
        "check_done": check_done,
        "check_total": check_total,
        "comment_count": len(comments or []),
        "comments": comments if comments is not None else [],
        "studio": None,
        "suggested_task_id": suggest_task_id(row["title"]),
    }


def _merge_studio_task(
    base: dict[str, Any] | None,
    task: dict[str, Any],
    comments: list[dict[str, Any]],
    *,
    reviewed_at: int | None = None,
) -> dict[str, Any]:
    """Merge a live Overland studio task with its optional linked Citadel card."""
    tid = task["task_id"]
    is_landed = task["status"] == "landed"
    if reviewed_at and reviewed_at < task["updated_at"]:
        reviewed_at = None      # signed off before it was sent back and landed again: the new work needs its own review
    stage = ("done" if reviewed_at else "review") if is_landed else task["stage"]
    studio_meta = {
        "task_id": tid,
        "status": task["status"],
        "sent_back": task["sent_back"],
        "landed_at": task["updated_at"] if is_landed else None,
        "owner": task["owner"],
        "agent": task["agent"],
        "branch": task["branch"],
        "sha": task["sha"],
        "files": task["files"],
        "checks": task["checks"],
        "locks": task["locks"],
        "reviews": task["reviews"],
        "has_open_review": task["has_open_review"],
        "task_file": task["task_file"],
        "questions": task["questions"],
        "handoff_state": task["handoff_state"],
        "reviewed_at": reviewed_at,
    }
    assignee = task["agent"] or task["owner"] or "unassigned"
    if assignee not in ASSIGNEES:
        assignee = "unassigned"

    if base is not None:
        merged = dict(base)
        merged["source"] = "linked"
        merged["stage"] = stage
        merged["assignee"] = assignee
        merged["files"] = task["files"] or base["files"]
        merged["files_hint"] = ", ".join(task["files"]) if task["files"] else base["files_hint"]
        if task["body"]:
            merged["body"] = task["body"]
            merged["check_done"] = task["check_done"]
            merged["check_total"] = task["check_total"]
        merged["needs_mike"] = bool(base["needs_mike"] or task["needs_mike"])
        merged["updated_at"] = max(base["updated_at"], task["updated_at"], reviewed_at or 0)
        merged["completed_at"] = reviewed_at if is_landed else (task["completed_at"] or base["completed_at"])
        merged["comments"] = comments
        merged["comment_count"] = len(comments)
        merged["studio"] = studio_meta
        return merged

    return {
        "id": f"studio:{tid}",
        "project_slug": "overland",
        "source": "studio",
        "title": task["title"],
        "stage": stage,
        "assignee": assignee,
        "priority": "normal",
        "tags": ["dropped"] if task["status"] == "dropped" else [],
        "body": task["body"],
        "files_hint": ", ".join(task["files"]),
        "files": task["files"],
        "linked_task_id": tid,
        "needs_mike": bool(task["needs_mike"]),
        "position": 0,
        "archived": task["status"] == "dropped",
        "created_by": task["owner"] or "mike",
        "created_at": task["created_at"],
        "updated_at": max(task["updated_at"], reviewed_at or 0),
        "completed_at": reviewed_at if is_landed else task["completed_at"],
        "check_done": task["check_done"],
        "check_total": task["check_total"],
        "comment_count": len(comments),
        "comments": comments,
        "studio": studio_meta,
        "suggested_task_id": tid,
    }


def get_board(project_slug: str = "overland", *, include_archived: bool = False, lite: bool = False) -> dict[str, Any]:
    """The whole board. `lite` leaves out completed cards' specs and notes: there will be hundreds of them, and the page
    re-fetches the board on every change. It fetches one in full when it is opened."""
    proj = _ensure_project(project_slug)
    with db.db() as con:
        rows = con.execute(
            "SELECT * FROM board_items WHERE project_slug = ? ORDER BY position ASC, updated_at DESC",
            (project_slug,),
        ).fetchall()

    all_comments = _comments_map()
    studio_snap: dict[str, Any] = {"available": False, "locks": [], "lease": None, "asks": [], "unanswered_reviews": 0}
    studio_tasks_by_id: dict[str, dict[str, Any]] = {}
    studio_reviews: dict[str, int] = {}

    if proj["kind"] == "studio":
        studio_snap = board_studio.snapshot()
        studio_tasks_by_id = {t["task_id"]: t for t in studio_snap.get("tasks", [])}
        studio_reviews = _studio_reviews_map()

    items: list[dict[str, Any]] = []
    consumed_tasks: set[str] = set()

    for row in rows:
        item_comments = list(all_comments.get(row["id"], []))
        tid = row["linked_task_id"] or ""
        if tid and tid in studio_tasks_by_id:
            studio_comments = all_comments.get(f"studio:{tid}", [])
            combined = sorted(item_comments + studio_comments, key=lambda c: c["created_at"])
            item = _merge_studio_task(
                _row_to_item(row, combined),
                studio_tasks_by_id[tid],
                combined,
                reviewed_at=studio_reviews.get(tid),
            )
            consumed_tasks.add(tid)
        else:
            item = _row_to_item(row, item_comments)
        if not include_archived and item["archived"]:
            continue
        items.append(item)

    for tid, task in studio_tasks_by_id.items():
        if tid in consumed_tasks:
            continue
        comments = list(all_comments.get(f"studio:{tid}", []))
        item = _merge_studio_task(None, task, comments, reviewed_at=studio_reviews.get(tid))
        if not include_archived and item["archived"]:
            continue
        items.append(item)

    from . import board_scratch
    scratch_by_item, scratch_counts = board_scratch.summary_by_item(project_slug)

    for item in items:
        item["area"] = area_of(item["tags"], item["files"])
        item["review"] = None
        sc = scratch_by_item.get(item["id"])
        item["scratch_open"] = sc["open"] if sc else 0
        item["scratch_review"] = sc["review"] if sc else 0
        item["scratch_total"] = sc["total"] if sc else 0
        item["scratch_audio_total"] = sc["audio_total"] if sc else 0
        item["scratch_audio_review"] = sc["audio_review"] if sc else 0
        item["scratch_visual_total"] = sc["visual_total"] if sc else 0
        item["scratch_visual_thumbs"] = sc["visual_thumbs"] if sc else []
        if item["stage"] == "review":       # reaching Review is what asks for Mike, whatever the card's own flag says
            item["needs_mike"] = True
            item["review"] = review_summary(item["comments"])
        if lite and item["stage"] == "done":
            item.update(body="", comments=[], trimmed=True)

    counts = {s: 0 for s in STAGES}
    needs_mike_count = 0
    for item in items:
        if item["stage"] in counts:
            counts[item["stage"]] += 1
        if item["needs_mike"] and item["stage"] != "done":
            needs_mike_count += 1

    return {
        "project": proj,
        "projects": list_projects(),
        "items": items,
        "counts": counts,
        "needs_mike": needs_mike_count,
        "scratch_counts": scratch_counts,
        "studio": {
            "available": bool(studio_snap.get("available")),
            "error": studio_snap.get("error"),
            "lease": studio_snap.get("lease"),
            "locks": studio_snap.get("locks", []),
            "asks": studio_snap.get("asks", []),
            "unanswered_reviews": studio_snap.get("unanswered_reviews", 0),
        },
    }


def attention() -> dict[str, Any]:
    """What is waiting for Mike, for the count on the menu and the alerts on every page. `key` names one occasion, so a
    card that goes back and lands again alerts again."""
    out: list[dict[str, Any]] = []
    for item in get_board()["items"]:
        if not item["needs_mike"] or item["stage"] == "done":
            continue
        studio = item["studio"] or {}
        question = studio.get("questions") or ""
        if question:
            kind, key, text = "question", f"question:{zlib.crc32(question.encode())}", question
        elif item["stage"] == "review":
            check = (item["review"] or {}).get("check") or []
            kind, key, text = "review", f"review:{studio.get('landed_at') or ''}", "; ".join(check)
        else:
            kind, key, text = "flag", "flag", item["comments"][-1]["body"] if item["comments"] else ""
        out.append({
            "key": f"{item['id']}:{key}", "id": item["id"], "title": item["title"], "assignee": item["assignee"],
            "kind": kind, "text": text if len(text) <= 240 else text[:239].rstrip() + "…",
            # Submitted but not on main yet: the agent is about to land it, so there is nothing to play.
            "alert": kind != "review" or studio.get("status") in (None, "landed"),
        })
    from . import board_scratch
    out.extend(board_scratch.attention_items())
    return {"count": len(out), "items": out}


def get_item(item_id: str, project_slug: str = "overland") -> dict[str, Any]:
    board = get_board(project_slug, include_archived=True)
    bare_id = item_id[len("studio:"):] if item_id.startswith("studio:") else item_id
    for item in board["items"]:
        if item["id"] == item_id or (item["linked_task_id"] and item["linked_task_id"] == bare_id):
            return item
    raise BoardError("Card not found.")


def create_item(
    *,
    title: str,
    project_slug: str = "overland",
    stage: str = "idea",
    assignee: str = "unassigned",
    priority: str = "normal",
    tags: list[str] | None = None,
    body: str = "",
    files_hint: str = "",
    needs_mike: bool = False,
    created_by: str = "mike",
) -> dict[str, Any]:
    _ensure_project(project_slug)
    clean_title = title.strip()
    if not clean_title:
        raise BoardError("Title cannot be empty.")
    if stage not in STAGES:
        raise BoardError(f"Invalid stage '{stage}'.")
    if assignee not in ASSIGNEES:
        raise BoardError(f"Invalid assignee '{assignee}'.")
    if priority not in PRIORITIES:
        raise BoardError(f"Invalid priority '{priority}'.")
    if created_by not in AUTHORS:
        created_by = "mike"

    now = _now()
    item_id = f"b-{secrets.token_hex(4)}"
    clean_tags = _clean_tags(tags)
    completed_at = now if stage == "done" else None

    with db.db() as con:
        pos_row = con.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM board_items WHERE project_slug = ? AND stage = ?",
            (project_slug, stage),
        ).fetchone()
        pos = int(pos_row["next_pos"]) if pos_row else 0
        con.execute(
            """INSERT INTO board_items
               (id, project_slug, title, stage, assignee, priority, tags, body, files_hint, linked_task_id,
                needs_mike, position, archived, created_by, created_at, updated_at, completed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, 0, ?, ?, ?, ?)""",
            (
                item_id, project_slug, clean_title, stage, assignee, priority, json.dumps(clean_tags),
                body, files_hint.strip(), int(bool(needs_mike)), pos, created_by, now, now, completed_at,
            ),
        )
        row = con.execute("SELECT * FROM board_items WHERE id = ?", (item_id,)).fetchone()
    return _row_to_item(row, [])


def update_item(item_id: str, **fields: Any) -> dict[str, Any]:
    with db.db() as con:
        row = con.execute("SELECT * FROM board_items WHERE id = ?", (item_id,)).fetchone()
        if not row:
            tid = item_id[len("studio:"):] if item_id.startswith("studio:") else item_id
            row = con.execute("SELECT * FROM board_items WHERE linked_task_id = ?", (tid,)).fetchone()
            if row:
                item_id = row["id"]

        if not row:
            tid = item_id[len("studio:"):] if item_id.startswith("studio:") else item_id
            studio_tasks = {t["task_id"]: t for t in board_studio.snapshot().get("tasks", [])}
            task = studio_tasks.get(tid)
            if not task:
                if item_id.startswith("studio:"):
                    raise BoardError("Overland studio tasks are updated via tools/studio, not edited directly here.")
                raise BoardError("Card not found.")
            if task["status"] != "landed":
                raise BoardError("Overland studio tasks are updated via tools/studio, not edited directly here.")
            provided = {k: v for k, v in fields.items() if v is not None}
            if provided:
                if set(provided) != {"stage"} or provided["stage"] not in ("review", "done"):
                    raise BoardError("Landed Overland tasks can only be moved to in progress, review or done.")
                _set_studio_review(con, tid, done=(provided["stage"] == "done"))
            studio_return_id = f"studio:{tid}"
        else:
            studio_return_id = None

        if studio_return_id is None:
            linked_task: dict[str, Any] | None = None
            if row["linked_task_id"]:
                studio_tasks = {t["task_id"]: t for t in board_studio.snapshot().get("tasks", [])}
                linked_task = studio_tasks.get(row["linked_task_id"])

            if fields.get("body") is not None:
                _refuse_task_text(linked_task)

            updates: dict[str, Any] = {}
            if "title" in fields and fields["title"] is not None:
                t = str(fields["title"]).strip()
                if not t:
                    raise BoardError("Title cannot be empty.")
                updates["title"] = t
            if "stage" in fields and fields["stage"] is not None:
                st = str(fields["stage"])
                if st not in STAGES:
                    raise BoardError(f"Invalid stage '{st}'.")
                if linked_task is not None:
                    if linked_task["status"] != "landed":
                        raise BoardError("Overland studio tasks are updated via tools/studio, not edited directly here.")
                    if st not in ("review", "done"):
                        raise BoardError("Landed Overland tasks can only be moved to in progress, review or done.")
                    _set_studio_review(con, row["linked_task_id"], done=(st == "done"))
                    if st == "done" and "needs_mike" not in fields:
                        updates["needs_mike"] = 0
                updates["stage"] = st
                if st == "done" and not row["completed_at"]:
                    updates["completed_at"] = _now()
                elif st != "done" and row["completed_at"]:
                    updates["completed_at"] = None
            if "assignee" in fields and fields["assignee"] is not None:
                a = str(fields["assignee"])
                if a not in ASSIGNEES:
                    raise BoardError(f"Invalid assignee '{a}'.")
                updates["assignee"] = a
            if "priority" in fields and fields["priority"] is not None:
                p = str(fields["priority"])
                if p not in PRIORITIES:
                    raise BoardError(f"Invalid priority '{p}'.")
                updates["priority"] = p
            if "tags" in fields and fields["tags"] is not None:
                updates["tags"] = json.dumps(_clean_tags(fields["tags"]))
            if "body" in fields and fields["body"] is not None:
                updates["body"] = str(fields["body"])
            if "files_hint" in fields and fields["files_hint"] is not None:
                updates["files_hint"] = str(fields["files_hint"]).strip()
            if "needs_mike" in fields and fields["needs_mike"] is not None:
                updates["needs_mike"] = int(bool(fields["needs_mike"]))
            if "archived" in fields and fields["archived"] is not None:
                updates["archived"] = int(bool(fields["archived"]))
            if "position" in fields and fields["position"] is not None:
                updates["position"] = int(fields["position"])

            if updates:
                updates["updated_at"] = _now()
                cols = ", ".join(f"{k} = ?" for k in updates)
                con.execute(f"UPDATE board_items SET {cols} WHERE id = ?", (*updates.values(), item_id))
                row = con.execute("SELECT * FROM board_items WHERE id = ?", (item_id,)).fetchone()
            project_slug = row["project_slug"]

    if studio_return_id is not None:
        return get_item(studio_return_id, "overland")
    return get_item(item_id, project_slug)


def _refuse_task_text(task: dict[str, Any] | None) -> None:
    """A promoted card shows its Overland task file. A change to Citadel's own copy would report success and never be seen."""
    if task and task["body"]:
        raise BoardError(f"This card is an Overland task now. Edit {task['task_file']} in Overland instead.")


async def apply_studio_patch(item_id: str, fields: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Handle studio-backed `assignee` and `stage` changes via `tools/studio` before normal DB updates.

    Returns `(remaining_fields, canonical_item_id)` so callers still resolve the right card after unlinking.
    """
    if "assignee" not in fields and "stage" not in fields:
        return fields, item_id
    try:
        item = get_item(item_id)
    except BoardError:
        return fields, item_id
    studio = item.get("studio")
    if not studio:
        return fields, item["id"]

    remaining = dict(fields)
    canonical_id = item["id"]
    tid = studio["task_id"]
    status = studio["status"]
    sent_back = bool(studio.get("sent_back"))
    is_linked = item["source"] == "linked"

    if "assignee" in remaining:
        new_assignee = str(remaining.pop("assignee"))
        if new_assignee not in ASSIGNEES:
            raise BoardError(f"Invalid assignee '{new_assignee}'.")
        if new_assignee != item["assignee"]:
            if status not in ("open", "active"):
                raise BoardError("Only Ready or In progress Overland tasks can be reassigned.")
            await board_studio.assign_task(tid, new_assignee)
            if is_linked:
                with db.db() as con:
                    con.execute(
                        "UPDATE board_items SET assignee = ?, updated_at = ? WHERE id = ?",
                        (new_assignee, _now(), canonical_id),
                    )

    if "stage" in remaining:
        new_stage = str(remaining.pop("stage"))
        if new_stage not in STAGES:
            raise BoardError(f"Invalid stage '{new_stage}'.")
        if new_stage != item["stage"]:
            if status == "landed":
                if new_stage == "in_progress":
                    await board_studio.reopen_task(tid)
                    with db.db() as con:
                        _set_studio_review(con, tid, done=False)
                        if is_linked:
                            con.execute(
                                "UPDATE board_items SET stage = 'in_progress', needs_mike = 0, completed_at = NULL, updated_at = ? WHERE id = ?",
                                (_now(), canonical_id),
                            )
                elif new_stage in ("review", "done"):
                    with db.db() as con:
                        _set_studio_review(con, tid, done=(new_stage == "done"))
                        if is_linked:
                            now = _now()
                            completed_at = now if new_stage == "done" else None
                            if new_stage == "done" and "needs_mike" not in remaining:
                                con.execute(
                                    "UPDATE board_items SET stage = ?, needs_mike = 0, completed_at = ?, updated_at = ? WHERE id = ?",
                                    (new_stage, completed_at, now, canonical_id),
                                )
                            else:
                                con.execute(
                                    "UPDATE board_items SET stage = ?, completed_at = ?, updated_at = ? WHERE id = ?",
                                    (new_stage, completed_at, now, canonical_id),
                                )
                else:
                    raise BoardError("Landed Overland tasks can only be moved to in progress, review or done.")
            elif status == "dropped":
                raise BoardError("Dropped Overland tasks cannot be moved here.")
            elif sent_back and new_stage == "review":
                await board_studio.reopen_task(tid, undo=True)
                with db.db() as con:
                    _set_studio_review(con, tid, done=False)
                    if is_linked:
                        con.execute(
                            "UPDATE board_items SET stage = 'review', needs_mike = 0, completed_at = NULL, updated_at = ? WHERE id = ?",
                            (_now(), canonical_id),
                        )
            elif new_stage in ("idea", "spec"):
                if not is_linked:
                    raise BoardError("Only linked Citadel cards can move back to Ideas or Specs.")
                if sent_back or status not in ("open", "active"):
                    raise BoardError("Only Ready or In progress Overland tasks can move back to Ideas or Specs.")
                await board_studio.drop_task(tid)
                now = _now()
                kept_body = item["body"] or ""
                with db.db() as con:
                    _set_studio_review(con, tid, done=False)
                    con.execute("UPDATE board_comments SET item_id = ? WHERE item_id = ?", (canonical_id, f"studio:{tid}"))
                    con.execute(
                        """UPDATE board_items
                           SET stage = ?, linked_task_id = '', body = ?, completed_at = NULL, updated_at = ?
                           WHERE id = ?""",
                        (new_stage, kept_body, now, canonical_id),
                    )
            elif new_stage == "ready":
                if status not in ("open", "active", "review"):
                    raise BoardError("This Overland task cannot be moved back to Ready.")
                await board_studio.set_task_status(tid, "open")
                if is_linked:
                    with db.db() as con:
                        con.execute(
                            "UPDATE board_items SET stage = 'ready', completed_at = NULL, updated_at = ? WHERE id = ?",
                            (_now(), canonical_id),
                        )
            elif new_stage == "in_progress":
                if status != "open":
                    raise BoardError("Only Ready or landed Overland tasks can be moved to In progress.")
                await board_studio.set_task_status(tid, "in_progress")
                if is_linked:
                    with db.db() as con:
                        con.execute(
                            "UPDATE board_items SET stage = 'in_progress', completed_at = NULL, updated_at = ? WHERE id = ?",
                            (_now(), canonical_id),
                        )
            elif new_stage == "done":
                if sent_back:
                    raise BoardError("Sent-back Overland tasks must return to Review before marking Done.")
                if status not in ("open", "active", "review"):
                    raise BoardError("This Overland task cannot be completed from here.")
                await board_studio.drop_task(tid)
                if is_linked:
                    now = _now()
                    with db.db() as con:
                        con.execute(
                            "UPDATE board_items SET stage = 'done', needs_mike = 0, completed_at = ?, updated_at = ? WHERE id = ?",
                            (now, now, canonical_id),
                        )
            else:
                raise BoardError("Overland studio tasks cannot move directly to Review here.")

    return remaining, canonical_id


async def move_studio_review(item_id: str, stage: str | None) -> bool:
    """Backwards-compatible wrapper for moving a landed task back to In Progress or undoing it."""
    if stage not in ("in_progress", "review"):
        return False
    after, _ = await apply_studio_patch(item_id, {"stage": stage})
    return "stage" not in after


def delete_item(item_id: str) -> None:
    if item_id.startswith("studio:"):
        raise BoardError("Cannot delete a live Overland studio task from Citadel.")
    with db.db() as con:
        cur = con.execute("DELETE FROM board_items WHERE id = ?", (item_id,))
        if cur.rowcount == 0:
            raise BoardError("Card not found.")
        con.execute("DELETE FROM board_comments WHERE item_id = ?", (item_id,))
        con.execute("UPDATE board_scratch_rounds SET item_id = '' WHERE item_id = ?", (item_id,))


def toggle_check(item_id: str, line_index: int) -> dict[str, Any]:
    if item_id.startswith("studio:"):
        raise BoardError("Overland studio task checklists are managed in state/tasks/.")
    with db.db() as con:
        row = con.execute("SELECT * FROM board_items WHERE id = ?", (item_id,)).fetchone()
        if not row:
            raise BoardError("Card not found.")
        if row["linked_task_id"]:
            _refuse_task_text(next((t for t in board_studio.snapshot().get("tasks", []) if t["task_id"] == row["linked_task_id"]), None))
        lines = (row["body"] or "").split("\n")
        if line_index < 0 or line_index >= len(lines):
            raise BoardError("Checklist line out of range.")
        m = CHECK_LINE_RE.match(lines[line_index])
        if not m:
            raise BoardError("Line is not a checklist item.")
        mark = " " if m.group(2).lower() == "x" else "x"
        lines[line_index] = f"{m.group(1)}[{mark}]{m.group(3)}"
        now = _now()
        con.execute("UPDATE board_items SET body = ?, updated_at = ? WHERE id = ?", ("\n".join(lines), now, item_id))
        proj = row["project_slug"]
    return get_item(item_id, proj)


def add_comment(item_id: str, body: str, *, author: str = "mike", needs_mike: bool | None = None) -> dict[str, Any]:
    clean_body = (body or "").strip()
    if not clean_body:
        raise BoardError("Comment cannot be empty.")
    if author not in AUTHORS:
        raise BoardError(f"Invalid author '{author}'.")

    # Resolve item_id (supports Citadel card id, 'studio:<task_id>', or bare studio task_id).
    item = get_item(item_id)
    target_id = item["id"]
    now = _now()
    cid = f"c-{secrets.token_hex(4)}"

    with db.db() as con:
        con.execute(
            "INSERT INTO board_comments (id, item_id, author, body, created_at) VALUES (?, ?, ?, ?, ?)",
            (cid, target_id, author, clean_body, now),
        )
        if not target_id.startswith("studio:"):
            if needs_mike is not None:
                con.execute(
                    "UPDATE board_items SET needs_mike = ?, updated_at = ? WHERE id = ?",
                    (int(bool(needs_mike)), now, target_id),
                )
            else:
                con.execute("UPDATE board_items SET updated_at = ? WHERE id = ?", (now, target_id))

    return {
        "comment": {"id": cid, "item_id": target_id, "author": author, "body": clean_body, "created_at": now},
        "item": get_item(target_id, item["project_slug"]),
    }


def delete_comment(comment_id: str) -> None:
    with db.db() as con:
        cur = con.execute("DELETE FROM board_comments WHERE id = ?", (comment_id,))
        if cur.rowcount == 0:
            raise BoardError("Comment not found.")


async def promote_item(
    item_id: str,
    *,
    task_id: str,
    owner: str,
    files: list[str],
    title: str | None = None,
) -> dict[str, Any]:
    """Promote an approved Citadel spec into a real Overland task via `tools/studio new`."""
    if item_id.startswith("studio:"):
        raise BoardError("This card is already an Overland studio task.")
    with db.db() as con:
        row = con.execute("SELECT * FROM board_items WHERE id = ?", (item_id,)).fetchone()
    if not row:
        raise BoardError("Card not found.")
    if row["linked_task_id"]:
        raise BoardError(f"Card is already promoted to Overland task '{row['linked_task_id']}'.")

    final_title = (title or row["title"]).strip()
    result = await board_studio.promote_to_studio(
        task_id=task_id,
        title=final_title,
        owner=owner,
        files=files,
        body=row["body"] or "",
    )

    now = _now()
    with db.db() as con:
        con.execute(
            """UPDATE board_items
               SET title = ?, stage = 'ready', assignee = ?, files_hint = ?, linked_task_id = ?,
                   needs_mike = 0, updated_at = ?
               WHERE id = ?""",
            (final_title, result["owner"], ", ".join(result["files"]), result["task_id"], now, item_id),
        )
    return {"promoted": result, "item": get_item(item_id, row["project_slug"])}
