"""Project Board API routes (Unreal / Overland trial, owner-only)."""
from __future__ import annotations

import asyncio

from typing import Any, Literal
from urllib.parse import quote, unquote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import auth, board, board_agents, board_scratch, board_studio, notify

router = APIRouter(prefix="/api/owner/board", dependencies=[Depends(auth.require_owner)])

Stage = Literal["idea", "spec", "ready", "in_progress", "review", "done"]
Assignee = Literal["unassigned", "mike", "claude", "gemini", "codex"]
Priority = Literal["low", "normal", "high", "urgent"]
Author = Literal["mike", "claude", "gemini", "codex"]
ScratchStatus = Literal["request", "review", "revisions", "decided", "archived"]
ScratchSection = Literal["audio", "visual", "mixed"]
ScratchRoundKind = Literal["options", "progress", "reference"]
ScratchPickMode = Literal["single", "multi", "combine"]
ScratchVerdict = Literal["none", "pick", "maybe", "reject"]


class ItemCreateIn(BaseModel):
    project_slug: str = Field("overland", max_length=40)
    title: str = Field(min_length=1, max_length=160)
    stage: Stage = "idea"
    assignee: Assignee = "unassigned"
    priority: Priority = "normal"
    tags: list[str] = Field(default_factory=list, max_length=12)
    body: str = Field("", max_length=200_000)
    files_hint: str = Field("", max_length=500)
    needs_mike: bool = False
    created_by: Author = "mike"


class ItemPatchIn(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=160)
    stage: Stage | None = None
    assignee: Assignee | None = None
    priority: Priority | None = None
    tags: list[str] | None = Field(None, max_length=12)
    body: str | None = Field(None, max_length=200_000)
    files_hint: str | None = Field(None, max_length=500)
    needs_mike: bool | None = None
    archived: bool | None = None
    position: int | None = Field(None, ge=0, le=100_000)


class ToggleCheckIn(BaseModel):
    line_index: int = Field(ge=0, le=50_000)


class CommentIn(BaseModel):
    body: str = Field(min_length=1, max_length=20_000)
    author: Author = "mike"
    needs_mike: bool | None = None


class PromoteIn(BaseModel):
    task_id: str = Field(min_length=2, max_length=41)
    owner: Literal["claude", "gemini", "codex", "mike", "unassigned"] = "claude"
    files: list[str] = Field(min_length=1, max_length=40)
    title: str | None = Field(None, min_length=1, max_length=160)


def _err(exc: Exception, status: int = 400) -> HTTPException:
    msg = str(exc)
    low = msg.lower()
    if "not found" in low:
        status = 404
    elif (
        "already" in low
        or "cannot delete" in low
        or "tools/studio" in low
        or "landed overland tasks" in low
        or "only ready or in progress" in low
        or "only linked citadel cards" in low
        or "cannot move directly" in low
        or "cannot be moved" in low
        or "dropped overland tasks" in low
        or "sent-back overland tasks" in low
    ):
        status = 409
    return HTTPException(status, msg)


@router.get("")
async def get_board(project: str = "overland", archived: bool = False, lite: bool = False):
    try:
        return board.get_board(project, include_archived=archived, lite=lite)
    except board.BoardError as exc:
        raise _err(exc) from None


@router.get("/attention")
async def get_attention():
    return board.attention()


@router.get("/items/{item_id}")
async def get_item(item_id: str, project: str = "overland"):
    try:
        return {"item": board.get_item(item_id, project)}
    except board.BoardError as exc:
        raise _err(exc) from None


@router.post("/items", status_code=201)
async def create_item(data: ItemCreateIn):
    try:
        item = board.create_item(
            title=data.title,
            project_slug=data.project_slug,
            stage=data.stage,
            assignee=data.assignee,
            priority=data.priority,
            tags=data.tags,
            body=data.body,
            files_hint=data.files_hint,
            needs_mike=data.needs_mike,
            created_by=data.created_by,
        )
    except board.BoardError as exc:
        raise _err(exc) from None
    notify.board()
    return {"item": item}


@router.patch("/items/{item_id}")
async def patch_item(item_id: str, data: ItemPatchIn):
    fields = data.model_dump(exclude_unset=True)
    try:
        fields, target_id = await board.apply_studio_patch(item_id, fields)
        item = board.update_item(target_id, **fields) if fields else board.get_item(target_id)
    except (board.BoardError, board_studio.StudioError) as exc:
        raise _err(exc) from None
    notify.board()
    return {"item": item}


@router.delete("/items/{item_id}")
async def remove_item(item_id: str):
    try:
        board.delete_item(item_id)
    except board.BoardError as exc:
        raise _err(exc) from None
    notify.board()
    return {"ok": True}


@router.post("/items/{item_id}/toggle-check")
async def toggle_check(item_id: str, data: ToggleCheckIn):
    try:
        item = board.toggle_check(item_id, data.line_index)
    except board.BoardError as exc:
        raise _err(exc) from None
    notify.board()
    return {"item": item}


@router.post("/items/{item_id}/comments", status_code=201)
async def add_comment(item_id: str, data: CommentIn):
    try:
        res = board.add_comment(item_id, data.body, author=data.author, needs_mike=data.needs_mike)
    except board.BoardError as exc:
        raise _err(exc) from None
    notify.board()
    return res


@router.delete("/comments/{comment_id}")
async def delete_comment(comment_id: str):
    try:
        board.delete_comment(comment_id)
    except board.BoardError as exc:
        raise _err(exc) from None
    notify.board()
    return {"ok": True}


@router.post("/items/{item_id}/promote")
async def promote_item(item_id: str, data: PromoteIn):
    try:
        res = await board.promote_item(
            item_id,
            task_id=data.task_id,
            owner=data.owner,
            files=data.files,
            title=data.title,
        )
    except (board.BoardError, board_studio.StudioError) as exc:
        raise _err(exc) from None
    notify.board()
    return res


@router.get("/reviews/{filename}")
async def get_review(filename: str):
    try:
        return board_studio.read_review_file(filename)
    except board_studio.StudioError as exc:
        raise _err(exc) from None


# ---- Scratchpad (design review & option variations) ----------------------------------------------

class ScratchRoundCreateIn(BaseModel):
    project_slug: str = Field("overland", max_length=40)
    title: str = Field(min_length=1, max_length=160)
    prompt: str = Field("", max_length=40_000)
    item_id: str = Field("", max_length=80)
    status: ScratchStatus = "request"
    section: ScratchSection = "visual"
    round_kind: ScratchRoundKind = "options"
    pick_mode: ScratchPickMode = "single"
    assignee: Assignee = "unassigned"
    created_by: Author = "mike"


class ScratchRoundPatchIn(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=160)
    prompt: str | None = Field(None, max_length=40_000)
    item_id: str | None = Field(None, max_length=80)
    status: ScratchStatus | None = None
    section: ScratchSection | None = None
    round_kind: ScratchRoundKind | None = None
    pick_mode: ScratchPickMode | None = None
    assignee: Assignee | None = None
    feedback: str | None = Field(None, max_length=20_000)


class ScratchMixTrackIn(BaseModel):
    option_id: str = Field(min_length=1, max_length=40)
    volume: int = Field(100, ge=0, le=100)
    offset_ms: int = Field(0, ge=0, le=5000)


class ScratchIncorporateIn(BaseModel):
    status: Literal["decided", "revisions"] = "decided"
    feedback: str | None = Field(None, max_length=20_000)
    post_to_card: bool = True
    pick_mode: ScratchPickMode | None = None
    mix_plan: list[ScratchMixTrackIn] | None = Field(None, max_length=16)


class ScratchOptionCreateIn(BaseModel):
    label: str = Field(min_length=1, max_length=160)
    notes: str = Field("", max_length=20_000)
    added_by: Author = "mike"
    meta: dict[str, Any] | None = None
    meta_json: str | None = Field(None, max_length=16_384)


class ScratchOptionPatchIn(BaseModel):
    label: str | None = Field(None, min_length=1, max_length=160)
    notes: str | None = Field(None, max_length=20_000)
    verdict: ScratchVerdict | None = None
    feedback: str | None = Field(None, max_length=10_000)
    position: int | None = Field(None, ge=0, le=10_000)
    meta: dict[str, Any] | None = None
    meta_json: str | None = Field(None, max_length=16_384)


def _scratch_file_headers(filename: str, *, inline: bool) -> dict[str, str]:
    safe_ascii = (
        filename.encode("ascii", "ignore").decode("ascii").replace('"', "").replace("\r", "").replace("\n", "")
        or "file"
    )
    disp = "inline" if inline else "attachment"
    return {
        "Content-Disposition": f'{disp}; filename="{safe_ascii}"; filename*=UTF-8\'\'{quote(filename)}',
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=3600" if inline else "no-store",
    }


@router.get("/scratch")
async def list_scratch_rounds(
    project: str = "overland",
    archived: bool = False,
    item_id: str | None = None,
    status: str | None = None,
    section: ScratchSection | None = None,
    round_kind: ScratchRoundKind | None = None,
):
    try:
        return board_scratch.list_rounds(
            project,
            include_archived=archived,
            item_id=item_id,
            status=status,
            section=section,
            round_kind=round_kind,
        )
    except board_scratch.ScratchError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.get("/scratch/{round_id}")
async def get_scratch_round(round_id: str):
    try:
        return {"round": board_scratch.get_round(round_id)}
    except board_scratch.ScratchError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@router.post("/scratch", status_code=201)
async def create_scratch_round(data: ScratchRoundCreateIn):
    try:
        rnd = board_scratch.create_round(
            project_slug=data.project_slug,
            title=data.title,
            prompt=data.prompt,
            item_id=data.item_id,
            status=data.status,
            section=data.section,
            round_kind=data.round_kind,
            pick_mode=data.pick_mode,
            assignee=data.assignee,
            created_by=data.created_by,
        )
    except board_scratch.ScratchError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    notify.board()
    return {"round": rnd}


@router.patch("/scratch/{round_id}")
async def patch_scratch_round(round_id: str, data: ScratchRoundPatchIn):
    fields = data.model_dump(exclude_unset=True)
    try:
        rnd = board_scratch.update_round(round_id, **fields) if fields else board_scratch.get_round(round_id)
    except board_scratch.ScratchError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    notify.board()
    return {"round": rnd}


@router.post("/scratch/{round_id}/incorporate")
async def incorporate_scratch_round(round_id: str, data: ScratchIncorporateIn):
    try:
        res = board_scratch.incorporate_round(
            round_id,
            status=data.status,
            feedback=data.feedback,
            post_to_card=data.post_to_card,
            pick_mode=data.pick_mode,
            mix_plan=[t.model_dump() for t in data.mix_plan] if data.mix_plan is not None else None,
        )
    except board_scratch.ScratchError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    notify.board()
    return res


@router.delete("/scratch/{round_id}")
async def delete_scratch_round(round_id: str):
    try:
        board_scratch.delete_round(round_id)
    except board_scratch.ScratchError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    notify.board()
    return {"ok": True}


@router.post("/scratch/{round_id}/options", status_code=201)
async def add_scratch_text_option(round_id: str, data: ScratchOptionCreateIn):
    try:
        res = board_scratch.add_text_option(
            round_id,
            label=data.label,
            notes=data.notes,
            added_by=data.added_by,
            meta=data.meta,
            meta_json=data.meta_json,
        )
    except board_scratch.ScratchError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    notify.board()
    return res


@router.post("/scratch/{round_id}/options/upload", status_code=201)
async def upload_scratch_option_file(round_id: str, request: Request):
    """Raw streaming upload (matches PADD / appearance — no multipart dependency)."""
    raw_name = unquote(request.headers.get("x-filename", "")).strip() or "upload.bin"
    label = unquote(request.headers.get("x-label", "")).strip()
    notes = unquote(request.headers.get("x-notes", "")).strip()
    author = unquote(request.headers.get("x-author", "")).strip() or "mike"
    meta_json = unquote(request.headers.get("x-meta-json", "")).strip() or None
    try:
        res = await board_scratch.save_option_file(
            round_id,
            request.stream(),
            filename=raw_name,
            label=label,
            notes=notes,
            added_by=author,
            meta_json=meta_json,
        )
    except board_scratch.ScratchError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    notify.board()
    return res


@router.patch("/scratch/options/{option_id}")
async def patch_scratch_option(option_id: str, data: ScratchOptionPatchIn):
    fields = data.model_dump(exclude_unset=True)
    try:
        res = board_scratch.update_option(option_id, **fields)
    except board_scratch.ScratchError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    notify.board()
    return res


@router.delete("/scratch/options/{option_id}")
async def delete_scratch_option(option_id: str):
    try:
        res = board_scratch.delete_option(option_id)
    except board_scratch.ScratchError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    notify.board()
    return res


@router.get("/scratch/files/{option_id}")
async def get_scratch_option_file(option_id: str, download: bool = False):
    try:
        path, filename, mime, inline = board_scratch.resolve_option_file(option_id)
    except board_scratch.ScratchError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return FileResponse(
        path,
        media_type=mime,
        headers=_scratch_file_headers(filename, inline=inline and not download),
    )


# ---- Agents tab (app/board_agents.py): Overland agents' sessions, read from their transcripts ----

@router.get("/agents/sessions")
async def get_agent_sessions(days: int = 30):
    res = await asyncio.to_thread(board_agents.ingest)   # catch up first, so a scratch copy without the watcher works
    sessions = await asyncio.to_thread(board_agents.list_sessions, max(1, min(days, 3650)))
    return {"sessions": sessions, "behind": res["behind"]}


@router.get("/agents/sessions/{session_id}/events")
async def get_agent_events(session_id: str, after: int = 0, before: int = 0, limit: int = 300):
    try:
        return await asyncio.to_thread(board_agents.get_events, session_id, after=after, before=before, limit=limit)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from None


@router.get("/agents/images")
async def get_agent_images(limit: int = 60):
    return {"images": await asyncio.to_thread(board_agents.recent_images, limit)}


@router.get("/agents/images/{event_id}")
async def get_agent_image(event_id: int):
    try:
        path, mime = board_agents.resolve_image(event_id)
    except (LookupError, ValueError):
        raise HTTPException(404, "That image was not found.") from None
    return FileResponse(path, media_type=mime, headers=_scratch_file_headers(path.name, inline=True))


# ---- Agent usage windows (app/board_usage.py): Claude, Gemini (agy), Codex ----

@router.get("/usage")
async def get_agent_usage(request: Request):
    return await request.app.state.board_usage.snapshot(refresh=False)


@router.post("/usage/refresh")
async def refresh_agent_usage(request: Request):
    return await request.app.state.board_usage.snapshot(refresh=True)
