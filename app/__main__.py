"""`python -m app` runs the server."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import uvicorn

from . import config
from .bus import bus


class _Server(uvicorn.Server):
    """Close open SSE streams as soon as SIGTERM/SIGINT arrives, before Uvicorn's graceful-shutdown wait."""

    def handle_exit(self, sig: int, frame: Any) -> None:
        try:
            asyncio.get_running_loop().call_soon_threadsafe(bus.close)
        except RuntimeError:
            bus.close()
        super().handle_exit(sig, frame)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = uvicorn.Config("app.main:app", host=config.HOST, port=config.PORT, log_level="info", access_log=False,
                         timeout_graceful_shutdown=3)   # safety net if any non-SSE request hangs during shutdown
    _Server(cfg).run()
