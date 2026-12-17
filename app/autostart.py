"""Projects marked Autostart (Settings → Projects): Citadel starts them once per boot, and the Services card's
Start all / Stop all act on them (Mike, 2026-12-17).

The project units are transient (`hub-proj-<slug>`, app/procs.py), so they survive a hub restart but not a reboot.
Starting them only once per *boot* (keyed by the kernel's boot id, like the GoXLR mute in app/volume.py) means a hub
restart never brings back a project Mike stopped on purpose. Leaving a project unticked (the Odysseus image server)
keeps it out of both the boot start and Start all / Stop all.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from . import config, db, notify, procs
from .volume import boot_id

log = logging.getLogger(__name__)

KEY = "autostart"          # widget_settings: {"boot": <boot id the projects were started for>}


def projects() -> list[dict[str, Any]]:
    """Enabled projects marked Autostart, in the Settings order."""
    with db.db() as con:
        return [dict(r) for r in con.execute("SELECT * FROM projects WHERE autostart = 1 AND enabled = 1 ORDER BY sort, name")]


async def run_all(action: str, health: Any = None) -> dict[str, Any]:
    """Start (or stop) every Autostart project that isn't already in that state. One at a time: each is a quick
    systemd-run, and a failure in one doesn't stop the rest. Returns the slugs acted on and the errors by name."""
    active = await procs.active_units()
    done: list[str] = []
    errors: list[str] = []
    for p in projects():
        running = procs.unit(p["slug"]) in active
        if running == (action == "start"):
            continue
        try:
            await (procs.start(p) if action == "start" else procs.stop(p["slug"]))
        except procs.ProcError as exc:
            errors.append(f"{p['name']}: {exc}")
            continue
        done.append(p["slug"])
        if health is not None and p["port"]:
            asyncio.create_task(health.recheck_project(p["slug"], p["port"], expect_up=action == "start"))
    if done:
        notify.projects()
    return {"done": done, "errors": errors}


async def start_for_boot(boot: str | None = None, health: Any = None) -> bool:
    """Start the Autostart projects if that hasn't been done yet this boot. True if it did so now."""
    boot = boot if boot is not None else boot_id()
    if not boot or db.get_settings(KEY).get("boot") == boot:
        return False
    db.put_settings(KEY, {"boot": boot})       # before starting, so a crash part-way never loops on restart
    result = await run_all("start", health)
    log.info("autostart for this boot: started %s", ", ".join(result["done"]) or "nothing (all already running)")
    for err in result["errors"]:
        log.warning("autostart couldn't start %s", err)
    return True


class Autostart:
    """Runs start_for_boot once, in the background, when the hub starts. Off under HUB_NO_FETCH (tests and scratch
    copies), so only the live hub ever starts the real projects."""

    def __init__(self, health: Any = None):
        self.health = health
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if config.NO_FETCH or self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="autostart")

    async def _run(self) -> None:
        try:
            await start_for_boot(health=self.health)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("autostart failed")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
