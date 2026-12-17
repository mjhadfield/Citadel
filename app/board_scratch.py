"""Board Scratchpad store: design review rounds and media options (audio, renders, video, notes).

Files live under `config.DATA_DIR / "board_scratch"` so rejected iterations never clutter Overland's repo or Git history.
Every option supports per-option verdicts (pick / maybe / reject) and notes, and decisions can post straight back into a
linked board card's comment thread so Claude and Gemini pick them up via `board show` or `board scratch show`.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from . import board, config, db

ROUND_STATUSES = ("request", "review", "revisions", "decided", "archived")
SECTIONS = ("audio", "visual", "mixed")
ROUND_KINDS = ("options", "progress", "reference")
PICK_MODES = ("single", "multi", "combine")
VERDICTS = ("none", "pick", "maybe", "reject")
ASSIGNEES = board.ASSIGNEES
AUTHORS = board.AUTHORS

MAX_FILE_BYTES = 50 * 1024 * 1024  # 50 MiB per option (WAV loops, 4K PNGs, short turntables)
MAX_META_JSON_BYTES = 16 * 1024    # 16 KiB structured metadata per option

# Strict extension -> (kind, safe MIME). SVGs and HTML are intentionally treated as generic downloadable files
# (never rendered inline) as XSS defence in depth alongside CSP sandbox headers.
MEDIA_TYPES: dict[str, tuple[str, str]] = {
    ".png": ("image", "image/png"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".webp": ("image", "image/webp"),
    ".gif": ("image", "image/gif"),
    ".wav": ("audio", "audio/wav"),
    ".mp3": ("audio", "audio/mpeg"),
    ".ogg": ("audio", "audio/ogg"),
    ".flac": ("audio", "audio/flac"),
    ".m4a": ("audio", "audio/mp4"),
    ".aac": ("audio", "audio/aac"),
    ".opus": ("audio", "audio/ogg"),
    ".mp4": ("video", "video/mp4"),
    ".webm": ("video", "video/webm"),
    ".mov": ("video", "video/quicktime"),
    ".pdf": ("file", "application/pdf"),
    ".txt": ("file", "text/plain; charset=utf-8"),
    ".md": ("file", "text/plain; charset=utf-8"),
    ".json": ("file", "application/json"),
}

SAFE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,8}$")
STORED_NAME_RE = re.compile(r"^o-[0-9a-f]{8}(?:\.[a-z0-9]{1,8})?$")


class ScratchError(Exception):
    """User-facing error for scratchpad operations."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _now() -> int:
    return int(time.time())


def scratch_dir() -> Path:
    d = config.DATA_DIR / "board_scratch"
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _clean_filename(raw: str) -> str:
    base = Path(str(raw or "").replace("\\", "/")).name.strip()
    base = re.sub(r"[\x00-\x1f\x7f]+", "", base)
    return (base or "upload.bin")[:160]


def _classify_file(filename: str) -> tuple[str, str, str]:
    ext = Path(filename).suffix.lower()
    if ext in MEDIA_TYPES:
        kind, mime = MEDIA_TYPES[ext]
        return kind, mime, ext
    safe_ext = ext if SAFE_EXT_RE.fullmatch(ext) else ".bin"
    return "file", "application/octet-stream", safe_ext


def _safe_unlink(stored_name: str) -> None:
    if not stored_name or not STORED_NAME_RE.fullmatch(stored_name):
        return
    base = scratch_dir().resolve()
    target = (base / stored_name).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        return
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass


def _resolve_item_ref(raw_item_id: str, project_slug: str = "overland") -> str:
    """Resolve an optional card id, studio:<task>, or bare studio task slug to its canonical board id."""
    ref = (raw_item_id or "").strip()
    if not ref:
        return ""
    try:
        item = board.get_item(ref, project_slug)
        return item["id"]
    except board.BoardError:
        raise ScratchError(f"Linked card '{ref}' was not found.", 404) from None


def _parse_meta(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        return {}


def _normalize_meta(meta: dict[str, Any] | None = None, meta_json: str | None = None) -> str:
    if meta is not None:
        if not isinstance(meta, dict):
            raise ScratchError("Option metadata must be a JSON object.")
        obj = meta
    elif meta_json is not None:
        text = str(meta_json).strip()
        if not text:
            return "{}"
        try:
            obj = json.loads(text)
        except ValueError:
            raise ScratchError("Option meta_json must be valid JSON.") from None
        if not isinstance(obj, dict):
            raise ScratchError("Option meta_json must be a JSON object.")
    else:
        return "{}"
    dumped = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    if len(dumped.encode("utf-8")) > MAX_META_JSON_BYTES:
        raise ScratchError("Option metadata exceeds 16 KB limit.")
    return dumped


def _option_row_to_dict(row: Any) -> dict[str, Any]:
    stored = row["stored_name"] or ""
    keys = row.keys()
    meta_raw = row["meta_json"] if "meta_json" in keys else "{}"
    return {
        "id": row["id"],
        "round_id": row["round_id"],
        "label": row["label"],
        "notes": row["notes"] or "",
        "kind": row["kind"] or "text",
        "file_name": row["file_name"] or "",
        "mime_type": row["mime_type"] or "",
        "size_bytes": int(row["size_bytes"] or 0),
        "file_url": f"/api/owner/board/scratch/files/{row['id']}" if stored else "",
        "verdict": row["verdict"] or "none",
        "feedback": row["feedback"] or "",
        "added_by": row["added_by"] or "mike",
        "position": int(row["position"] or 0),
        "meta": _parse_meta(meta_raw),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


def _round_row_to_dict(
    row: Any,
    options: list[dict[str, Any]],
    item_titles: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    item_id = row["item_id"] or ""
    linked = (item_titles or {}).get(item_id) if item_id else None
    keys = row.keys()
    pick_count = sum(1 for o in options if o["verdict"] == "pick")
    maybe_count = sum(1 for o in options if o["verdict"] == "maybe")
    reject_count = sum(1 for o in options if o["verdict"] == "reject")
    return {
        "id": row["id"],
        "project_slug": row["project_slug"],
        "item_id": item_id,
        "item_title": linked["title"] if linked else "",
        "item_task_id": linked["linked_task_id"] if linked else "",
        "item_stage": linked["stage"] if linked else "",
        "title": row["title"],
        "prompt": row["prompt"] or "",
        "status": row["status"],
        "section": (row["section"] if "section" in keys and row["section"] else "visual"),
        "round_kind": (row["round_kind"] if "round_kind" in keys and row["round_kind"] else "options"),
        "pick_mode": (row["pick_mode"] if "pick_mode" in keys and row["pick_mode"] else "single"),
        "assignee": row["assignee"] or "unassigned",
        "created_by": row["created_by"] or "mike",
        "feedback": row["feedback"] or "",
        "decided_at": row["decided_at"],
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
        "option_count": len(options),
        "pick_count": pick_count,
        "maybe_count": maybe_count,
        "reject_count": reject_count,
        "options": options,
    }


def _board_item_lookup(project_slug: str = "overland") -> dict[str, dict[str, Any]]:
    try:
        items = board.get_board(project_slug, include_archived=True, lite=True)["items"]
    except board.BoardError:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for it in items:
        out[it["id"]] = it
        if it.get("linked_task_id"):
            out[f"studio:{it['linked_task_id']}"] = it
            out[it["linked_task_id"]] = it
    return out


def _options_by_round(round_ids: list[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    with db.db() as con:
        if round_ids is None:
            rows = con.execute(
                "SELECT * FROM board_scratch_options ORDER BY position ASC, created_at ASC"
            ).fetchall()
        elif not round_ids:
            return {}
        else:
            marks = ",".join("?" * len(round_ids))
            rows = con.execute(
                f"SELECT * FROM board_scratch_options WHERE round_id IN ({marks}) ORDER BY position ASC, created_at ASC",
                round_ids,
            ).fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r["round_id"], []).append(_option_row_to_dict(r))
    return out


def _matches_section(round_section: str, wanted: str | None) -> bool:
    if not wanted:
        return True
    if wanted == "audio":
        return round_section in ("audio", "mixed")
    if wanted == "visual":
        return round_section in ("visual", "mixed")
    return round_section == wanted


def list_rounds(
    project_slug: str = "overland",
    *,
    include_archived: bool = False,
    item_id: str | None = None,
    status: str | None = None,
    section: str | None = None,
    round_kind: str | None = None,
) -> dict[str, Any]:
    if section and section not in SECTIONS:
        raise ScratchError(f"Invalid section '{section}'.")
    if round_kind and round_kind not in ROUND_KINDS:
        raise ScratchError(f"Invalid round_kind '{round_kind}'.")
    with db.db() as con:
        rows = con.execute(
            "SELECT * FROM board_scratch_rounds WHERE project_slug = ? ORDER BY updated_at DESC",
            (project_slug,),
        ).fetchall()

    lookup = _board_item_lookup(project_slug)
    opts_map = _options_by_round([r["id"] for r in rows])

    canonical_filter = ""
    if item_id:
        ref = item_id.strip()
        linked = lookup.get(ref)
        canonical_filter = linked["id"] if linked else ref

    counts = {s: 0 for s in ROUND_STATUSES}
    section_counts = {
        "all": {"total": 0, "open": 0, "review": 0},
        "audio": {"total": 0, "open": 0, "review": 0},
        "visual": {"total": 0, "open": 0, "review": 0},
        "mixed": {"total": 0, "open": 0, "review": 0},
    }
    rounds: list[dict[str, Any]] = []
    for r in rows:
        st = r["status"]
        sec = r["section"] or "visual"
        rk = r["round_kind"] or "options"
        if st in counts:
            counts[st] += 1
        if st != "archived":
            is_open = st in ("request", "review", "revisions")
            is_rev = st == "review"
            for bucket in ("all", *(("audio", "visual", "mixed") if sec == "mixed" else (sec,))):
                if bucket in section_counts:
                    section_counts[bucket]["total"] += 1
                    if is_open:
                        section_counts[bucket]["open"] += 1
                    if is_rev:
                        section_counts[bucket]["review"] += 1
        if not include_archived and st == "archived":
            continue
        if status and st != status:
            continue
        if section and not _matches_section(sec, section):
            continue
        if round_kind and rk != round_kind:
            continue
        if canonical_filter and (r["item_id"] or "") != canonical_filter:
            continue
        rounds.append(_round_row_to_dict(r, opts_map.get(r["id"], []), lookup))

    counts["open"] = counts["request"] + counts["review"] + counts["revisions"]
    return {"rounds": rounds, "counts": counts, "section_counts": section_counts}


def summary_by_item(project_slug: str = "overland") -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """Lightweight per-item scratchpad counts, latest visual thumbnails, and project totals for `board.get_board()`."""
    with db.db() as con:
        rows = con.execute(
            "SELECT id, item_id, status, section, round_kind FROM board_scratch_rounds WHERE project_slug = ? AND status != 'archived'",
            (project_slug,),
        ).fetchall()
        img_rows = con.execute(
            """SELECT o.id, o.round_id, o.label, r.item_id, r.round_kind
               FROM board_scratch_options o
               JOIN board_scratch_rounds r ON r.id = o.round_id
               WHERE r.project_slug = ? AND r.status != 'archived' AND r.item_id != ''
                 AND o.kind = 'image' AND o.stored_name != ''
               ORDER BY o.created_at DESC, o.rowid DESC""",
            (project_slug,),
        ).fetchall()
    by_item: dict[str, dict[str, Any]] = {}
    counts = {s: 0 for s in ROUND_STATUSES if s != "archived"}
    for r in rows:
        st = r["status"]
        sec = r["section"] or "visual"
        if st in counts:
            counts[st] += 1
        iid = r["item_id"] or ""
        if iid:
            entry = by_item.setdefault(iid, {
                "total": 0,
                "open": 0,
                "review": 0,
                "audio_total": 0,
                "audio_review": 0,
                "visual_total": 0,
                "visual_thumbs": [],
            })
            entry["total"] += 1
            if st in ("request", "review", "revisions"):
                entry["open"] += 1
            if st == "review":
                entry["review"] += 1
            if sec in ("audio", "mixed"):
                entry["audio_total"] += 1
                if st == "review":
                    entry["audio_review"] += 1
            if sec in ("visual", "mixed"):
                entry["visual_total"] += 1
    for ir in img_rows:
        iid = ir["item_id"] or ""
        if not iid or iid not in by_item:
            continue
        thumbs = by_item[iid]["visual_thumbs"]
        if len(thumbs) >= 3:
            continue
        thumbs.append({
            "option_id": ir["id"],
            "round_id": ir["round_id"],
            "label": ir["label"],
            "url": f"/api/owner/board/scratch/files/{ir['id']}",
            "round_kind": ir["round_kind"] or "options",
        })
    counts["open"] = counts["request"] + counts["review"] + counts["revisions"]
    return by_item, counts


def attention_items(project_slug: str = "overland") -> list[dict[str, Any]]:
    """Scratchpad rounds waiting for Mike's review, formatted for `board.attention()`."""
    with db.db() as con:
        rows = con.execute(
            "SELECT * FROM board_scratch_rounds WHERE project_slug = ? AND status = 'review' ORDER BY updated_at DESC",
            (project_slug,),
        ).fetchall()
    if not rows:
        return []
    opts_map = _options_by_round([r["id"] for r in rows])
    out: list[dict[str, Any]] = []
    for r in rows:
        opts = opts_map.get(r["id"], [])
        who = opts[-1]["added_by"] if opts else (r["assignee"] if r["assignee"] != "unassigned" else r["created_by"])
        n = len(opts)
        text = f"{n} option{'s' if n != 1 else ''} ready to compare" if n else "Ready for your review"
        out.append({
            "key": f"scratch:{r['id']}:{r['updated_at']}",
            "id": r["id"],
            "title": r["title"],
            "assignee": who or "unassigned",
            "kind": "scratch",
            "text": text,
            "alert": True,
        })
    return out


def get_round(round_id: str) -> dict[str, Any]:
    with db.db() as con:
        row = con.execute("SELECT * FROM board_scratch_rounds WHERE id = ?", (round_id,)).fetchone()
    if not row:
        raise ScratchError("Scratchpad round not found.", 404)
    opts = _options_by_round([round_id]).get(round_id, [])
    lookup = _board_item_lookup(row["project_slug"])
    return _round_row_to_dict(row, opts, lookup)


def create_round(
    *,
    title: str,
    project_slug: str = "overland",
    item_id: str = "",
    prompt: str = "",
    status: str = "request",
    section: str = "visual",
    round_kind: str = "options",
    pick_mode: str = "single",
    assignee: str = "unassigned",
    created_by: str = "mike",
) -> dict[str, Any]:
    clean_title = (title or "").strip()
    if not clean_title:
        raise ScratchError("Title cannot be empty.")
    if status not in ROUND_STATUSES:
        raise ScratchError(f"Invalid status '{status}'.")
    if section not in SECTIONS:
        raise ScratchError(f"Invalid section '{section}'.")
    if round_kind not in ROUND_KINDS:
        raise ScratchError(f"Invalid round_kind '{round_kind}'.")
    if pick_mode not in PICK_MODES:
        raise ScratchError(f"Invalid pick_mode '{pick_mode}'.")
    if assignee not in ASSIGNEES:
        raise ScratchError(f"Invalid assignee '{assignee}'.")
    if created_by not in AUTHORS:
        created_by = "mike"

    # Validate project exists
    try:
        board._ensure_project(project_slug)
    except board.BoardError as exc:
        raise ScratchError(str(exc), 404) from None

    canonical_item = _resolve_item_ref(item_id, project_slug) if item_id else ""
    now = _now()
    rid = f"s-{secrets.token_hex(4)}"
    decided_at = now if status == "decided" else None

    with db.db() as con:
        con.execute(
            """INSERT INTO board_scratch_rounds
               (id, project_slug, item_id, title, prompt, status, section, round_kind, pick_mode,
                assignee, created_by, feedback, decided_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?)""",
            (rid, project_slug, canonical_item, clean_title, (prompt or "").strip(), status,
             section, round_kind, pick_mode, assignee, created_by, decided_at, now, now),
        )
    return get_round(rid)


def update_round(round_id: str, **fields: Any) -> dict[str, Any]:
    with db.db() as con:
        row = con.execute("SELECT * FROM board_scratch_rounds WHERE id = ?", (round_id,)).fetchone()
        if not row:
            raise ScratchError("Scratchpad round not found.", 404)

        updates: dict[str, Any] = {}
        if "title" in fields and fields["title"] is not None:
            t = str(fields["title"]).strip()
            if not t:
                raise ScratchError("Title cannot be empty.")
            updates["title"] = t
        if "prompt" in fields and fields["prompt"] is not None:
            updates["prompt"] = str(fields["prompt"])
        if "item_id" in fields and fields["item_id"] is not None:
            raw = str(fields["item_id"]).strip()
            updates["item_id"] = _resolve_item_ref(raw, row["project_slug"]) if raw else ""
        if "status" in fields and fields["status"] is not None:
            st = str(fields["status"])
            if st not in ROUND_STATUSES:
                raise ScratchError(f"Invalid status '{st}'.")
            updates["status"] = st
            if st == "decided":
                updates["decided_at"] = _now()
            elif row["decided_at"] is not None:
                updates["decided_at"] = None
        if "section" in fields and fields["section"] is not None:
            sec = str(fields["section"])
            if sec not in SECTIONS:
                raise ScratchError(f"Invalid section '{sec}'.")
            updates["section"] = sec
        if "round_kind" in fields and fields["round_kind"] is not None:
            rk = str(fields["round_kind"])
            if rk not in ROUND_KINDS:
                raise ScratchError(f"Invalid round_kind '{rk}'.")
            updates["round_kind"] = rk
        if "pick_mode" in fields and fields["pick_mode"] is not None:
            pm = str(fields["pick_mode"])
            if pm not in PICK_MODES:
                raise ScratchError(f"Invalid pick_mode '{pm}'.")
            updates["pick_mode"] = pm
        if "assignee" in fields and fields["assignee"] is not None:
            a = str(fields["assignee"])
            if a not in ASSIGNEES:
                raise ScratchError(f"Invalid assignee '{a}'.")
            updates["assignee"] = a
        if "feedback" in fields and fields["feedback"] is not None:
            updates["feedback"] = str(fields["feedback"])

        if updates:
            updates["updated_at"] = _now()
            cols = ", ".join(f"{k} = ?" for k in updates)
            con.execute(f"UPDATE board_scratch_rounds SET {cols} WHERE id = ?", (*updates.values(), round_id))

    return get_round(round_id)


def _format_decision_comment(
    rnd: dict[str, Any],
    status: str,
    mix_plan: list[dict[str, Any]] | None = None,
) -> str:
    verb = "Decided" if status == "decided" else "More options requested"
    lines = [f"Scratchpad ({rnd['id']}) — {rnd['title']}: {verb}."]
    picks = [o for o in rnd["options"] if o["verdict"] == "pick"]
    maybes = [o for o in rnd["options"] if o["verdict"] == "maybe"]
    rejects = [o for o in rnd["options"] if o["verdict"] == "reject"]
    mode = rnd.get("pick_mode") or "single"

    def _fmt(opt: dict[str, Any]) -> str:
        name = opt["label"]
        if opt["file_name"]:
            name += f" ({opt['file_name']})"
        if opt["feedback"]:
            name += f" — {opt['feedback']}"
        return name

    if status == "decided" and mode == "combine":
        opt_by_id = {o["id"]: o for o in rnd["options"]}
        layers: list[tuple[dict[str, Any], int, int]] = []
        if mix_plan:
            for item in mix_plan:
                oid = str(item.get("option_id") or "")
                opt = opt_by_id.get(oid)
                if not opt:
                    continue
                vol = max(0, min(100, int(item.get("volume", 100))))
                off = max(0, min(5000, int(item.get("offset_ms", 0))))
                layers.append((opt, vol, off))
        if not layers and picks:
            layers = [(o, 100, 0) for o in picks]
        if layers:
            parts = []
            for o, vol, off in layers:
                tag = f"{vol}%, +{off} ms" if off > 0 else f"{vol}%"
                parts.append(f"{o['label']} ({tag})")
            lines.append(f"Combine / layer selected: {' + '.join(parts)}")
            for o, vol, off in layers:
                tag = f"{vol}%, +{off} ms" if off > 0 else f"{vol}%"
                lines.append(f"- {_fmt(o)} [mix: {tag}]")
    elif status == "decided" and mode == "multi" and picks:
        names = ", ".join(o["label"] for o in picks)
        lines.append(f"Picked pool ({len(picks)} variant{'s' if len(picks) != 1 else ''}): {names}")
        for o in picks:
            lines.append(f"- {_fmt(o)}")
    elif picks:
        if len(picks) == 1 and mode == "single":
            lines.append(f"Picked: {_fmt(picks[0])}")
        else:
            lines.append("Picked:")
            for o in picks:
                lines.append(f"- {_fmt(o)}")

    if maybes:
        lines.append("Maybe:")
        for o in maybes:
            lines.append(f"- {_fmt(o)}")
    if rejects:
        lines.append("Rejected:")
        for o in rejects:
            lines.append(f"- {_fmt(o)}")
    if rnd["feedback"].strip():
        lines.append(f"\nNote: {rnd['feedback'].strip()}")
    return "\n".join(lines)


def incorporate_round(
    round_id: str,
    *,
    status: str = "decided",
    feedback: str | None = None,
    post_to_card: bool = True,
    pick_mode: str | None = None,
    mix_plan: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Finalise or request revisions on a scratchpad round and optionally post the summary to its linked card."""
    if status not in ("decided", "revisions"):
        raise ScratchError("Incorporate status must be 'decided' or 'revisions'.")
    patch: dict[str, Any] = {"status": status}
    if feedback is not None:
        patch["feedback"] = feedback
    if pick_mode is not None:
        patch["pick_mode"] = pick_mode
    rnd = update_round(round_id, **patch)
    comment = None
    if post_to_card and rnd["item_id"]:
        body = _format_decision_comment(rnd, status, mix_plan=mix_plan)
        try:
            res = board.add_comment(rnd["item_id"], body, author="mike")
            comment = res["comment"]
        except board.BoardError:
            comment = None
    return {"round": rnd, "comment": comment}


def delete_round(round_id: str) -> None:
    with db.db() as con:
        row = con.execute("SELECT id FROM board_scratch_rounds WHERE id = ?", (round_id,)).fetchone()
        if not row:
            raise ScratchError("Scratchpad round not found.", 404)
        files = [
            r["stored_name"]
            for r in con.execute(
                "SELECT stored_name FROM board_scratch_options WHERE round_id = ? AND stored_name != ''",
                (round_id,),
            ).fetchall()
        ]
        con.execute("DELETE FROM board_scratch_options WHERE round_id = ?", (round_id,))
        con.execute("DELETE FROM board_scratch_rounds WHERE id = ?", (round_id,))
    for f in files:
        _safe_unlink(f)


def add_text_option(
    round_id: str,
    *,
    label: str,
    notes: str = "",
    added_by: str = "mike",
    meta: dict[str, Any] | None = None,
    meta_json: str | None = None,
) -> dict[str, Any]:
    clean_label = (label or "").strip()
    if not clean_label:
        raise ScratchError("Option label cannot be empty.")
    if added_by not in AUTHORS:
        added_by = "mike"
    meta_str = _normalize_meta(meta, meta_json)
    now = _now()
    oid = f"o-{secrets.token_hex(4)}"
    with db.db() as con:
        if not con.execute("SELECT 1 FROM board_scratch_rounds WHERE id = ?", (round_id,)).fetchone():
            raise ScratchError("Scratchpad round not found.", 404)
        pos_row = con.execute(
            "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM board_scratch_options WHERE round_id = ?",
            (round_id,),
        ).fetchone()
        pos = int(pos_row["next_pos"]) if pos_row else 0
        con.execute(
            """INSERT INTO board_scratch_options
               (id, round_id, label, notes, kind, file_name, stored_name, mime_type, size_bytes,
                verdict, feedback, added_by, position, meta_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'text', '', '', '', 0, 'none', '', ?, ?, ?, ?, ?)""",
            (oid, round_id, clean_label, (notes or "").strip(), added_by, pos, meta_str, now, now),
        )
        con.execute("UPDATE board_scratch_rounds SET updated_at = ? WHERE id = ?", (now, round_id))
        opt_row = con.execute("SELECT * FROM board_scratch_options WHERE id = ?", (oid,)).fetchone()
    return {"option": _option_row_to_dict(opt_row), "round": get_round(round_id)}


async def save_option_file(
    round_id: str,
    chunks: AsyncIterator[bytes],
    *,
    filename: str,
    label: str = "",
    notes: str = "",
    added_by: str = "mike",
    meta: dict[str, Any] | None = None,
    meta_json: str | None = None,
) -> dict[str, Any]:
    """Stream an uploaded media file safely into DATA_DIR/board_scratch and register an option."""
    with db.db() as con:
        if not con.execute("SELECT 1 FROM board_scratch_rounds WHERE id = ?", (round_id,)).fetchone():
            raise ScratchError("Scratchpad round not found.", 404)

    clean_name = _clean_filename(filename)
    kind, mime, ext = _classify_file(clean_name)
    clean_label = (label or "").strip() or Path(clean_name).stem.replace("_", " ").replace("-", " ").strip() or clean_name
    if added_by not in AUTHORS:
        added_by = "mike"
    meta_str = _normalize_meta(meta, meta_json)

    oid = f"o-{secrets.token_hex(4)}"
    stored_name = f"{oid}{ext}"
    base = scratch_dir()
    tmp_path = base / f".tmp-{oid}"
    final_path = base / stored_name

    total = 0
    try:
        with tmp_path.open("wb") as fh:
            async for chunk in chunks:
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_FILE_BYTES:
                    raise ScratchError(f"File exceeds {MAX_FILE_BYTES // (1024 * 1024)} MB limit.", 413)
                fh.write(chunk)
        if total == 0:
            raise ScratchError("Uploaded file is empty.", 400)
        os.chmod(tmp_path, 0o600)
        tmp_path.replace(final_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        final_path.unlink(missing_ok=True)
        raise

    now = _now()
    try:
        with db.db() as con:
            if not con.execute("SELECT 1 FROM board_scratch_rounds WHERE id = ?", (round_id,)).fetchone():
                raise ScratchError("Scratchpad round not found.", 404)
            pos_row = con.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 AS next_pos FROM board_scratch_options WHERE round_id = ?",
                (round_id,),
            ).fetchone()
            pos = int(pos_row["next_pos"]) if pos_row else 0
            con.execute(
                """INSERT INTO board_scratch_options
                   (id, round_id, label, notes, kind, file_name, stored_name, mime_type, size_bytes,
                    verdict, feedback, added_by, position, meta_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'none', '', ?, ?, ?, ?, ?)""",
                (oid, round_id, clean_label[:160], (notes or "").strip(), kind, clean_name, stored_name, mime, total, added_by, pos, meta_str, now, now),
            )
            con.execute("UPDATE board_scratch_rounds SET updated_at = ? WHERE id = ?", (now, round_id))
            opt_row = con.execute("SELECT * FROM board_scratch_options WHERE id = ?", (oid,)).fetchone()
    except Exception:
        _safe_unlink(stored_name)
        raise

    return {"option": _option_row_to_dict(opt_row), "round": get_round(round_id)}


def update_option(option_id: str, **fields: Any) -> dict[str, Any]:
    with db.db() as con:
        row = con.execute("SELECT * FROM board_scratch_options WHERE id = ?", (option_id,)).fetchone()
        if not row:
            raise ScratchError("Option not found.", 404)
        updates: dict[str, Any] = {}
        if "label" in fields and fields["label"] is not None:
            lbl = str(fields["label"]).strip()
            if not lbl:
                raise ScratchError("Option label cannot be empty.")
            updates["label"] = lbl
        if "notes" in fields and fields["notes"] is not None:
            updates["notes"] = str(fields["notes"])
        if "verdict" in fields and fields["verdict"] is not None:
            v = str(fields["verdict"])
            if v not in VERDICTS:
                raise ScratchError(f"Invalid verdict '{v}'.")
            updates["verdict"] = v
        if "feedback" in fields and fields["feedback"] is not None:
            updates["feedback"] = str(fields["feedback"])
        if "position" in fields and fields["position"] is not None:
            updates["position"] = int(fields["position"])
        if ("meta" in fields and fields["meta"] is not None) or ("meta_json" in fields and fields["meta_json"] is not None):
            updates["meta_json"] = _normalize_meta(fields.get("meta"), fields.get("meta_json"))

        if updates:
            now = _now()
            updates["updated_at"] = now
            cols = ", ".join(f"{k} = ?" for k in updates)
            con.execute(f"UPDATE board_scratch_options SET {cols} WHERE id = ?", (*updates.values(), option_id))
            con.execute("UPDATE board_scratch_rounds SET updated_at = ? WHERE id = ?", (now, row["round_id"]))
            row = con.execute("SELECT * FROM board_scratch_options WHERE id = ?", (option_id,)).fetchone()
        round_id = row["round_id"]

    return {"option": _option_row_to_dict(row), "round": get_round(round_id)}


def delete_option(option_id: str) -> dict[str, Any]:
    with db.db() as con:
        row = con.execute("SELECT round_id, stored_name FROM board_scratch_options WHERE id = ?", (option_id,)).fetchone()
        if not row:
            raise ScratchError("Option not found.", 404)
        round_id = row["round_id"]
        stored_name = row["stored_name"] or ""
        con.execute("DELETE FROM board_scratch_options WHERE id = ?", (option_id,))
        con.execute("UPDATE board_scratch_rounds SET updated_at = ? WHERE id = ?", (_now(), round_id))
    _safe_unlink(stored_name)
    return {"round": get_round(round_id)}


def resolve_option_file(option_id: str) -> tuple[Path, str, str, bool]:
    """Return (path, download_name, mime_type, inline) for safe streaming by api_board."""
    with db.db() as con:
        row = con.execute(
            "SELECT kind, file_name, stored_name, mime_type FROM board_scratch_options WHERE id = ?",
            (option_id,),
        ).fetchone()
    if not row or not row["stored_name"]:
        raise ScratchError("Option file not found.", 404)
    stored = row["stored_name"]
    if not STORED_NAME_RE.fullmatch(stored):
        raise ScratchError("Option file not found.", 404)
    base = scratch_dir().resolve()
    path = (base / stored).resolve()
    try:
        path.relative_to(base)
    except ValueError:
        raise ScratchError("Option file not found.", 404) from None
    if not path.is_file():
        raise ScratchError("Option file is missing on disk.", 404)
    inline = row["kind"] in ("image", "audio", "video")
    return path, row["file_name"] or stored, row["mime_type"] or "application/octet-stream", inline
