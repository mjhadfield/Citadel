"""In-process pub/sub feeding the Server-Sent-Events stream."""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any


class Bus:
    def __init__(self) -> None:
        self._subs: set[asyncio.Queue[tuple[str, Any] | None]] = set()
        self._closing = False

    def publish(self, event: str, data: Any) -> None:
        for q in list(self._subs):
            try:
                q.put_nowait((event, data))
            except asyncio.QueueFull:  # a stalled client must never block the app; it will resync on reconnect
                self._subs.discard(q)

    def close(self) -> None:
        """End every open SSE stream cleanly (called on server shutdown so Uvicorn doesn't force-cancel them)."""
        self._closing = True
        for q in list(self._subs):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(None)
                except asyncio.QueueEmpty:
                    pass

    def reopen(self) -> None:
        """Clear shutdown state on app startup (tests run multiple lifespans in one process)."""
        self._closing = False

    async def stream(self, keepalive: float = 20.0) -> AsyncIterator[str]:
        if self._closing:
            return
        q: asyncio.Queue[tuple[str, Any] | None] = asyncio.Queue(maxsize=200)
        self._subs.add(q)
        try:
            yield "retry: 3000\n\n"
            while not self._closing:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=keepalive)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    return
                event, data = item
                yield f"event: {event}\ndata: {json.dumps(data)}\n\n"
        finally:
            self._subs.discard(q)


bus = Bus()
