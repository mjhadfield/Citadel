"""Project Board API routes (Unreal / Overland trial, owner-only)."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from . import auth, board, board_studio, notify

router = APIRouter(prefix="/api/owner/board", dependencies=[Depends(auth.require_owner)])

Stage = Literal["idea", "spec", "ready", "in_progress", "review", "done"]
Assignee = Literal["unassigned", "mike", "claude", "gemini"]
Priority = Literal["low", "normal", "high", "urgent"]
Author = Literal["mike", "claude", "gemini"]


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
    owner: Literal["claude", "gemini", "mike"] = "claude"
    files: list[str] = Field(min_length=1, max_length=40)
    title: str | None = Field(None, min_length=1, max_length=160)


def _err(exc: Exception, status: int = 400) -> HTTPException:
    msg = str(exc)
    if "not found" in msg.lower():
        status = 404
    elif (
        "already" in msg.lower()
        or "cannot delete" in msg.lower()
        or "tools/studio" in msg.lower()
        or "landed overland tasks" in msg.lower()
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
        if await board.move_studio_review(item_id, fields.get("stage")):
            del fields["stage"]
        item = board.update_item(item_id, **fields) if fields else board.get_item(item_id)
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
