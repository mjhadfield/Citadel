"""SSE bus shutdown and pure-ASGI security-headers middleware tests."""
from __future__ import annotations

import asyncio

from app.bus import Bus


def test_bus_close_ends_active_streams_cleanly():
    async def go():
        b = Bus()
        chunks: list[str] = []

        async def consume():
            async for chunk in b.stream(keepalive=30.0):
                chunks.append(chunk)

        task = asyncio.create_task(consume())
        await asyncio.sleep(0.02)
        b.publish("ping", {"ok": True})
        await asyncio.sleep(0.02)
        b.close()
        await asyncio.wait_for(task, timeout=1.0)
        assert chunks[0] == "retry: 3000\n\n"
        assert 'event: ping\ndata: {"ok": true}\n\n' in chunks
        assert b._subs == set()

        # New streams return immediately while closing, and work again after reopen()
        late = [c async for c in b.stream(keepalive=0.1)]
        assert late == []
        b.reopen()
        b_gen = b.stream(keepalive=0.1)
        assert await anext(b_gen) == "retry: 3000\n\n"
        await b_gen.aclose()

    asyncio.run(go())


def test_security_headers_middleware_sets_defaults_without_overriding(owner_client):
    r = owner_client.get("/healthz")
    assert r.status_code == 200
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "same-origin"
