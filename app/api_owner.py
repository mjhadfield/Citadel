"""Owner-only API: live state, project control, and everything editable from Settings."""
from __future__ import annotations

import asyncio
import io
import json
import os
import shlex
import socket
import sqlite3
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from . import __version__, alerts, appearance, auth, autostart, config, db, navigation, notify, procs, profiles, push, schemas, state, wol
from .bus import bus
from .health import Health
from .widgets import discover
from . import maintenance
from .widgets.bins import STREAMS

router = APIRouter(prefix="/api/owner", dependencies=[Depends(auth.require_owner)])

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


# ---- live state + events ------------------------------------------------------------------------

@router.get("/state")
async def owner_state(request: Request, profile: str | None = None):
    return await state.owner_state(request.app.state.health, auth.current_device(request), maintenance.attention(request.app.state.scheduler),
                                   request.app.state.monitor, request.app.state.machines, profile_override=profile)


@router.get("/events")
async def owner_events():
    return StreamingResponse(bus.stream(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.get("/machines")
async def machines(request: Request):
    """The other machines' latest stats (app/machines.py). Cached by its own 30 s loop: nothing fetched in the request path."""
    return {"machines": request.app.state.machines.view()}


@router.get("/stats/machines")
async def stats_machines(request: Request):
    """The Stats page's machines (Gaming + the monitored devices), their latest readings and the collector's own state."""
    m = request.app.state.machines
    return {"machines": m.stats_machines(), "collector": m.collector}


@router.get("/stats/{kind}")
async def stats_history(request: Request, kind: Literal["series", "disks", "spikes"], machine: str, start: int, end: int):
    """One machine's history from the stats collector on NZXT (app/machines.py `history`)."""
    from .machines import HistoryError
    try:
        return await request.app.state.machines.history(kind, machine, start, end)
    except HistoryError as exc:
        raise HTTPException(503, str(exc)) from None


@router.get("/monitoring")
async def monitoring(request: Request):
    """CPU/GPU/memory stats — the latest reading from a background loop (app/monitor.py), polled directly by
    the frontend, deliberately outside the widget/state/SSE machinery."""
    return await request.app.state.monitor.snapshot()


# ---- the reminder strip --------------------------------------------------------------------------

@router.post("/alerts/dismiss")
async def dismiss_alert(body: schemas.AlertKeyIn):
    """Hide one reminder everywhere (TVs too). Its key names one occurrence, so next time's comes back by itself."""
    alerts.dismiss(body.key)
    notify.config()
    return {"ok": True}


@router.post("/alerts/restore")
async def restore_alert(body: schemas.AlertKeyIn):
    """Undo a dismissal."""
    alerts.undismiss(body.key)
    notify.config()
    return {"ok": True}


@router.get("/alerts/settings")
async def get_alert_settings():
    return alerts.settings()


@router.put("/alerts/settings")
async def put_alert_settings(body: schemas.AlertSettingsIn):
    db.put_settings("alerts", body.model_dump())
    notify.config()
    return alerts.settings()


# ---- Android push notifications ------------------------------------------------------------------

@router.post("/push/register")
async def register_push_token(body: schemas.PushRegisterIn, request: Request):
    dev = auth.current_device(request)
    push.register_token(dev["id"], body.token, body.platform)
    return {"ok": True}


@router.delete("/push/register")
async def unregister_push_token(request: Request):
    dev = auth.current_device(request)
    push.unregister_token(dev["id"])
    return {"ok": True}


@router.get("/push/settings")
async def get_push_settings():
    return push.public_status()


@router.put("/push/settings")
async def put_push_settings(body: schemas.PushSettingsIn):
    db.put_settings("push", body.model_dump())
    notify.config()
    return push.public_status()


@router.post("/push/test")
async def test_push_notification(request: Request):
    try:
        return await request.app.state.push.send_test()
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except RuntimeError as exc:
        raise HTTPException(502, str(exc)) from None


@router.get("/navigation")
async def get_navigation(request: Request):
    pids = [p["id"] for p in profiles.list_profiles()]
    return navigation.for_settings(auth.current_device(request)["id"], pids)


@router.put("/navigation")
async def put_navigation(body: schemas.NavigationIn, request: Request):
    me = auth.current_device(request)["id"]
    if body.profile_id and not profiles.get_profile(body.profile_id):
        raise HTTPException(404, "no such profile")
    groups = None if body.groups is None else [g.model_dump() for g in body.groups]
    if body.profile_id:
        navigation.save([p.model_dump() for p in body.pages], None, groups, profile_id=body.profile_id)
    else:
        navigation.save([p.model_dump() for p in body.pages], me if body.device else None, groups)
    notify.config()
    return navigation.for_settings(me, [p["id"] for p in profiles.list_profiles()])


@router.delete("/navigation/device")
async def forget_device_navigation(request: Request):
    """This device goes back to every device's set."""
    me = auth.current_device(request)["id"]
    navigation.forget(me)
    notify.config()
    return navigation.for_settings(me, [p["id"] for p in profiles.list_profiles()])


@router.delete("/navigation/profile/{profile_id}")
async def forget_profile_navigation(profile_id: str, request: Request):
    """This profile goes back to every device's set."""
    if not profiles.get_profile(profile_id):
        raise HTTPException(404, "no such profile")
    me = auth.current_device(request)["id"]
    navigation.forget_profile(profile_id)
    notify.config()
    return navigation.for_settings(me, [p["id"] for p in profiles.list_profiles()])


# ---- GoXLR volume (the header's Line out / Vinyl buttons, app/volume.py) -------------------------

class VolumeIn(BaseModel):
    volume: int = Field(ge=0, le=100)


class MuteIn(BaseModel):
    muted: bool


def _volume_channel(cid: str) -> str:
    from .volume import CHANNELS
    if cid not in CHANNELS:
        raise HTTPException(404, "no such volume")
    return cid


@router.get("/volume")
async def get_volume(request: Request):
    return await request.app.state.volume.view()


@router.put("/volume/{cid}")
async def put_volume(cid: str, body: VolumeIn, request: Request):
    from .volume import Unavailable
    try:
        return await request.app.state.volume.set(_volume_channel(cid), body.volume)
    except Unavailable:
        raise HTTPException(503, "The GoXLR isn't answering")


@router.put("/volume/{cid}/mute")
async def put_volume_mute(cid: str, body: MuteIn, request: Request):
    from .volume import Unavailable
    try:
        return await request.app.state.volume.mute(_volume_channel(cid), body.muted)
    except Unavailable:
        raise HTTPException(503, "The GoXLR isn't answering")


# ---- Audio page (app/audio.py; the daemon connection is app/goxlr.py) ---------------------------

@router.get("/audio")
async def get_audio(request: Request):
    from . import audio
    from .goxlr import Unavailable
    gx = request.app.state.goxlr
    try:
        serial, mixer, status = await gx.mixer()
    except Unavailable:
        return {"available": False, "configured": gx.configured}
    return {**audio.view(serial, mixer, status), "configured": True, "live": gx.live,
            "unsaved": request.app.state.audio_unsaved.observe(mixer)}


@router.post("/audio")
async def post_audio(request: Request):
    """One page action ({"cmd": …}), checked against the whitelist in app/audio.py, sent to the daemon (one or more
    commands, in order)."""
    from pydantic import ValidationError
    from . import audio
    from .goxlr import Unavailable
    try:
        action = audio.parse(await request.json())
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Not a GoXLR action: {e}") from None
    gx = request.app.state.goxlr
    try:
        serial, mixer, status = await gx.mixer()
        for cmd in audio.commands(action, mixer, status):  # most actions are one command; Apply to all / Match my theme are several
            await gx.command(serial, cmd)
        if action.cmd in ("save", "save_as"):           # what's on the device now is what the file holds
            _, now, _ = await gx.fresh_mixer()
            request.app.state.audio_unsaved.saved(action.which, now)
    except audio.Refused as e:
        raise HTTPException(422, str(e)) from None
    except Unavailable:
        raise HTTPException(503, "The GoXLR isn't answering") from None
    return {"ok": True}


@router.get("/audio/level")
async def get_audio_level(request: Request):
    """The mic's live level in dBFS (the Microphone tab's meter, polled while it's on screen)."""
    from .goxlr import Unavailable
    gx = request.app.state.goxlr
    try:
        serial, _, _ = await gx.mixer()
        return {"level": await gx.mic_level(serial)}
    except Unavailable:
        raise HTTPException(503, "The GoXLR isn't answering") from None


# ---- Routines page (app/routines.py; Home Assistant on Probe-1 holds the schedules) -------------------

@router.get("/routines")
async def get_routines():
    from . import routines
    from .homeassistant import Unavailable
    try:
        return await routines.view()
    except Unavailable as e:
        return {"configured": True, "available": False, "error": str(e), "routines": []}


@router.get("/routines/catalog")
async def get_routines_catalog():
    """Home Assistant Echos, lights, scenes, info skills, and admin status for the routine editor."""
    from . import routines
    from .homeassistant import Unavailable
    try:
        return await routines.catalog()
    except Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.get("/routines/{rid}")
async def get_routine_detail(rid: str):
    """One routine's metadata and parsed script steps for editing."""
    from . import routines
    from .homeassistant import Unavailable
    try:
        return await routines.detail(rid)
    except LookupError as e:
        raise HTTPException(404, str(e).capitalize()) from None
    except Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.post("/routines")
async def create_routine(request: Request):
    """Create a new routine (helpers, script, and automation) in Home Assistant."""
    from pydantic import ValidationError
    from . import routines
    from .homeassistant import Unavailable
    try:
        payload = routines.RoutinePayload.model_validate(await request.json())
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Invalid routine: {e}") from None
    try:
        return await routines.create(payload)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    except routines.ConflictError as e:
        raise HTTPException(409, str(e)) from None
    except Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.put("/routines/{rid}")
async def update_routine(rid: str, request: Request):
    """Update an existing routine's name, schedule, and steps in Home Assistant."""
    from pydantic import ValidationError
    from . import routines
    from .homeassistant import Unavailable
    try:
        payload = routines.RoutinePayload.model_validate(await request.json())
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Invalid routine: {e}") from None
    try:
        return await routines.update(rid, payload)
    except LookupError as e:
        raise HTTPException(404, str(e).capitalize()) from None
    except Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.delete("/routines/{rid}")
async def delete_routine(rid: str):
    """Delete a routine's automation, script, and helpers from Home Assistant."""
    from . import routines
    from .homeassistant import Unavailable
    try:
        return await routines.delete(rid)
    except LookupError as e:
        raise HTTPException(404, str(e).capitalize()) from None
    except Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.post("/routines/{rid}")
async def post_routine(rid: str, request: Request):
    """One change to one routine ({"on": …} | {"time": "HH:MM"} | {"days": [...]} | {"skip": …} | {"run": true})."""
    from pydantic import ValidationError
    from . import routines
    from .homeassistant import Unavailable
    try:
        change = routines.Change.model_validate(await request.json())
        change.which()
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Not a routine change: {e}") from None
    try:
        await routines.change(rid, change)
    except LookupError as e:
        raise HTTPException(404, str(e).capitalize()) from None
    except Unavailable as e:
        raise HTTPException(503, str(e)) from None
    return {"ok": True}


# ---- Controls page (app/controls.py; Home Assistant lights & scenes on Probe-1) -----------------------

@router.get("/controls")
async def get_controls(request: Request):
    from . import controls
    from .homeassistant import Unavailable
    cache = getattr(request.app.state, "controls", None)
    try:
        return await controls.view(cache)
    except Unavailable as e:
        return {"configured": True, "available": False, "error": str(e),
                "summary": {"on": 0, "total": 0, "rooms_on": 0, "rooms_total": 0}, "rooms": [], "zones": []}


@router.post("/controls/light/{entity_id}")
async def post_controls_light(entity_id: str, request: Request):
    """Change one light or room group (on/off, brightness 1..100, kelvin, rgb, optional transition)."""
    from pydantic import ValidationError
    from . import controls
    from .homeassistant import Unavailable
    try:
        change = controls.LightChange.model_validate(await request.json())
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Not a light command: {e}") from None
    cache = getattr(request.app.state, "controls", None)
    try:
        await controls.set_light(entity_id, change, cache)
    except LookupError as e:
        raise HTTPException(404, str(e).capitalize()) from None
    except Unavailable as e:
        raise HTTPException(503, str(e)) from None
    return {"ok": True}


@router.post("/controls/scene/{entity_id}")
async def post_controls_scene(entity_id: str, request: Request):
    """Activate one Hue scene in Home Assistant."""
    from . import controls
    from .homeassistant import Unavailable
    cache = getattr(request.app.state, "controls", None)
    try:
        await controls.activate_scene(entity_id, cache)
    except LookupError as e:
        raise HTTPException(404, str(e).capitalize()) from None
    except Unavailable as e:
        raise HTTPException(503, str(e)) from None
    return {"ok": True}


@router.post("/controls/all-off")
async def post_controls_all_off(request: Request):
    """Turn off every currently-on managed room/light in Home Assistant."""
    from . import controls
    from .homeassistant import Unavailable
    cache = getattr(request.app.state, "controls", None)
    try:
        return await controls.all_off(cache)
    except Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.put("/controls/order")
async def put_controls_order(request: Request):
    """Save the owner's preferred display order for rooms on the Controls page."""
    from pydantic import ValidationError
    from . import controls
    try:
        body = controls.OrderIn.model_validate(await request.json())
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Not a room order: {e}") from None
    return {"ok": True, "order": controls.save_order(body.order)}


# ---- Rig page (app/rig.py; PC cooling & RGB via OpenLinkHub, CoolerControl, and OpenRGB) --------------

@router.get("/rig")
async def get_rig(request: Request):
    """Live snapshot of Corsair iCUE LINK fans/pump, GPU fans, RGB zones, live FX engine, and K100 profiles."""
    from . import rig
    return await rig.snapshot(request.app.state.rig, fx=request.app.state.rig_fx)


@router.post("/rig/preset")
async def post_rig_preset(request: Request):
    """Apply a unified cooling preset (Quiet, Balanced, Performance) across iCUE LINK and GPU."""
    from pydantic import ValidationError
    from . import rig
    try:
        body = rig.PresetIn.model_validate(await request.json())
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Not a cooling preset: {e}") from None
    try:
        return await rig.apply_preset(request.app.state.rig, body)
    except rig.Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.post("/rig/cooling/link")
async def post_rig_link_cooling(request: Request):
    """Switch a Corsair iCUE LINK channel (or all channels) to a profile or manual duty %."""
    from pydantic import ValidationError
    from . import rig
    try:
        body = rig.LinkCoolingIn.model_validate(await request.json())
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Not a LINK cooling command: {e}") from None
    try:
        return await rig.set_link_cooling(request.app.state.rig, body)
    except rig.Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.post("/rig/cooling/gpu")
async def post_rig_gpu_cooling(request: Request):
    """Switch a GPU fan channel (or all GPU fans) to a CoolerControl profile or manual fixed duty %."""
    from pydantic import ValidationError
    from . import rig
    try:
        body = rig.GpuCoolingIn.model_validate(await request.json())
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Not a GPU cooling command: {e}") from None
    try:
        return await rig.set_gpu_cooling(request.app.state.rig, body)
    except LookupError as e:
        raise HTTPException(404, str(e).capitalize()) from None
    except rig.Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.post("/rig/rgb")
async def post_rig_rgb(request: Request):
    """Set colour, brightness, mode, or power on all RGB devices or one specific zone."""
    from pydantic import ValidationError
    from . import rig
    try:
        body = rig.RgbIn.model_validate(await request.json())
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Not an RGB command: {e}") from None
    try:
        return await rig.set_rgb(request.app.state.rig, body, fx=request.app.state.rig_fx)
    except LookupError as e:
        raise HTTPException(404, str(e).capitalize()) from None
    except rig.Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.post("/rig/fx")
async def post_rig_fx(request: Request):
    """Adjust speed/brightness or stop the active multi-layer RGB compositor."""
    from pydantic import ValidationError
    from . import rig
    try:
        body = rig.FxCommandIn.model_validate(await request.json())
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Not an FX command: {e}") from None
    return await rig.control_fx(request.app.state.rig_fx, body)


@router.post("/rig/keyboard/profile")
async def post_rig_keyboard_profile(request: Request):
    """Switch the active Corsair K100 keyboard profile in OpenLinkHub."""
    from pydantic import ValidationError
    from . import rig
    try:
        body = rig.KeyboardProfileIn.model_validate(await request.json())
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Not a keyboard profile: {e}") from None
    try:
        return await rig.set_keyboard_profile(request.app.state.rig, body)
    except rig.Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.post("/rig/profiles")
async def post_rig_profile(request: Request):
    """Save the current live lighting OR cooling state as a named profile."""
    from pydantic import ValidationError
    from . import rig
    try:
        body = rig.RigProfileCreateIn.model_validate(await request.json())
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Not a Rig profile: {e}") from None
    try:
        return await rig.create_profile(request.app.state.rig, body)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    except rig.Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.post("/rig/profiles/{kind}/{pid}/apply")
async def post_rig_profile_apply(kind: Literal["lighting", "cooling"], pid: str, request: Request):
    """Apply a saved lighting or cooling profile without touching the other."""
    from . import rig
    try:
        return await rig.apply_profile(request.app.state.rig, kind, pid, fx=request.app.state.rig_fx)
    except LookupError as e:
        raise HTTPException(404, str(e).capitalize()) from None
    except rig.Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.put("/rig/profiles/{kind}/{pid}")
async def put_rig_profile(kind: Literal["lighting", "cooling"], pid: str, request: Request):
    """Update a saved lighting or cooling profile with the current live state."""
    from pydantic import ValidationError
    from . import rig
    try:
        raw = await request.body()
        body = rig.RigProfileUpdateIn.model_validate(await request.json() if raw.strip() else {})
    except (ValidationError, ValueError) as e:
        raise HTTPException(422, f"Not a Rig profile update: {e}") from None
    try:
        return await rig.update_profile(request.app.state.rig, kind, pid, body)
    except LookupError as e:
        raise HTTPException(404, str(e).capitalize()) from None
    except rig.Unavailable as e:
        raise HTTPException(503, str(e)) from None


@router.delete("/rig/profiles/{kind}/{pid}")
async def delete_rig_profile(kind: Literal["lighting", "cooling"], pid: str):
    """Delete a saved lighting or cooling profile."""
    from . import rig
    try:
        return rig.delete_profile(kind, pid)
    except LookupError as e:
        raise HTTPException(404, str(e).capitalize()) from None


@router.post("/rig/profiles/import-cue")
async def post_rig_import_cue(request: Request):
    """Import a Corsair iCUE .cueprofile XML file as a saved Lighting profile (never touches cooling)."""
    from . import rig
    ctype = (request.headers.get("content-type") or "").lower()
    filename = "iCUE Theme"
    if "multipart/form-data" in ctype:
        form = await request.form()
        up = form.get("file")
        if up is None or not hasattr(up, "read"):
            raise HTTPException(422, "Attach a .cueprofile file")
        filename = str(getattr(up, "filename", None) or filename)
        raw = await up.read()
    else:
        from urllib.parse import unquote
        raw = await request.body()
        filename = unquote(request.headers.get("x-filename") or filename)
    try:
        return await rig.import_cueprofile(request.app.state.rig, raw, filename=filename, fx=request.app.state.rig_fx)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    except rig.Unavailable as e:
        raise HTTPException(503, str(e)) from None


# ---- project control ---------------------------------------------------------------------------

def _project(slug: str, *, enabled_only: bool = True) -> dict[str, Any]:
    with db.db() as con:
        row = con.execute("SELECT * FROM projects WHERE slug = ?" + (" AND enabled = 1" if enabled_only else ""), (slug,)).fetchone()
    if not row:
        raise HTTPException(404, "no such project")
    return dict(row)


async def _project_action(request: Request, slug: str, action: Literal["start", "stop"]) -> dict[str, bool]:
    project = _project(slug)
    health: Health = request.app.state.health
    try:
        await (procs.start(project) if action == "start" else procs.stop(slug))
    except procs.ProcError as exc:
        raise HTTPException(502, str(exc))
    notify.projects()
    if project["port"]:
        asyncio.create_task(health.recheck_project(slug, project["port"], expect_up=action == "start"))
    return {"ok": True}


@router.post("/projects/start-all")
async def start_all_projects(request: Request):
    """Start every Autostart project that isn't running (the Services card's Start all)."""
    return await autostart.run_all("start", request.app.state.health)


@router.post("/projects/stop-all")
async def stop_all_projects(request: Request):
    """Stop every Autostart project that is running (the Services card's Stop all). Others, like the image server, are left alone."""
    return await autostart.run_all("stop", request.app.state.health)


@router.post("/projects/{slug}/start")
async def start_project(slug: str, request: Request):
    return await _project_action(request, slug, "start")


@router.post("/projects/{slug}/stop")
async def stop_project(slug: str, request: Request):
    return await _project_action(request, slug, "stop")


@router.get("/projects/{slug}/logs")
async def project_logs(slug: str, n: int = 200):
    _project(slug)
    return {"lines": await procs.logs(slug, n)}


# ---- everything the Settings page shows ---------------------------------------------------------

def _link_cfg(r: sqlite3.Row) -> dict[str, Any]:
    return {"id": r["id"], "name": r["name"], "subtitle": r["subtitle"], "url": r["url"], "icon": r["icon"],
            "health_url": r["health_url"] or "", "is_primary": bool(r["is_primary"]), "show_guest": bool(r["show_guest"]), "tier": r["tier"],
            "pinned": r["pin_order"] is not None, "for_media": bool(r["for_media"]), "for_music": bool(r["for_music"]), "for_sql": bool(r["for_sql"]),
            "for_ai": bool(r["for_ai"]), "for_house": bool(r["for_house"]),
            "for_casino": bool(r["for_casino"]), "for_labels": bool(r["for_labels"]),
            "for_holodeck": bool(r["for_holodeck"]), "for_lab": bool(r["for_lab"]),
            "for_sensors": bool(r["for_sensors"]), "for_vitals": bool(r["for_vitals"]),
            "for_mtg": bool(r["for_mtg"]), "for_starbridge": bool(r["for_starbridge"])}


def _project_cfg(r: sqlite3.Row) -> dict[str, Any]:
    return {"slug": r["slug"], "name": r["name"], "description": r["description"], "kind": r["kind"], "url": r["url"] or "",
            "port": r["port"], "cwd": r["cwd"], "command": shlex.join(json.loads(r["start_argv"])), "env": json.loads(r["env"]),
            "lan_visible": bool(r["lan_visible"]), "enabled": bool(r["enabled"]), "pinned": r["pin_order"] is not None, "cwd_exists": os.path.isdir(r["cwd"]),
            "show_projects": bool(r["show_projects"]), "show_launchpad": bool(r["show_launchpad"]), "icon": r["icon"] or "",
            "autostart": bool(r["autostart"]), "for_music": bool(r["for_music"]), "for_sql": bool(r["for_sql"])}


@router.get("/config")
async def get_config(request: Request):
    with db.db() as con:
        links = [_link_cfg(r) for r in con.execute("SELECT * FROM links ORDER BY pin_order IS NULL, pin_order, sort, name")]
        projects = [_project_cfg(r) for r in con.execute("SELECT * FROM projects ORDER BY pin_order IS NULL, pin_order, sort, name")]
        remote = [{"id": r["id"], "name": r["name"], "address": r["address"], "viewer": r["viewer"], "ssh_user": r["ssh_user"],
                   "always_on": bool(r["always_on"]), "mac": r["mac"]} for r in con.execute("SELECT * FROM remote_hosts ORDER BY sort, id")]
    me = auth.current_device(request)["id"]
    profs = profiles.list_profiles()
    return {
        "version": __version__, "host": socket.gethostname(), "ip": config.lan_ip(), "public_url": config.public_url(),
        "paths": {"database": str(config.DB_PATH), "data": str(config.DATA_DIR), "projects": str(config.PROJECTS_DIR)},
        "links": links, "projects": projects, "remote": remote,
        "widgets": {wid: {"title": w.title, "settings": w.public_settings(db.get_settings(w.id, w.defaults))} for wid, w in discover().items()},
        "devices": [{**d, "current": d["id"] == me} for d in auth.list_devices() if not d["revoked"]],
        "profiles": profs,
        "home_cards": [{"id": i, "label": l} for i, l in profiles.HOME_CARDS],
        "profile_templates": profiles.TEMPLATE_META,
        "screens": state.tv_settings(), "tv_panels": list(schemas.TV_PANELS), "alerts": alerts.settings(), "push": push.public_status(),
        "navigation": navigation.for_settings(me, [p["id"] for p in profs]),
        "icons": schemas.ICONS, "streams": {k: v["title"] for k, v in STREAMS.items()}, "colours": ["violet", "silver", "indigo"],
        "appearance": {"styles": appearance.styles(), "migrated_presets": appearance.migrated_presets(),
                       "themes": list(appearance.THEMES), "families": list(appearance.FAMILIES), "modes": list(appearance.MODES),
                       "base_panel": appearance.BASE_PANEL, "base_accent": appearance.BASE_ACCENT, "base": appearance.BASE,
                       "builtin_styles": appearance.BUILTIN_STYLES,
                       "fits": list(appearance.FITS), "max_background_mb": appearance.MAX_BACKGROUND // 1_000_000},
    }


def _reorder(table: str, key: str, ids: list[Any]) -> None:
    """A manual up/down move in Settings. `ids` is the whole list in its new order — pinned items are kept
    contiguous at the front by the UI (it only lets you swap within the same pinned/unpinned group), so we
    renumber pin_order 1..k for that pinned prefix, in the order given; sort orders everyone else as before."""
    with db.db() as con:
        pinned = {r[key] for r in con.execute(f"SELECT {key} FROM {table} WHERE pin_order IS NOT NULL")}
        pin_i = 0
        for i, ident in enumerate(ids):
            if ident in pinned:
                pin_i += 1
                con.execute(f"UPDATE {table} SET sort = ?, pin_order = ? WHERE {key} = ?", (i * 10, pin_i, ident))
            else:
                con.execute(f"UPDATE {table} SET sort = ? WHERE {key} = ?", (i * 10, ident))


# ---- links ---------------------------------------------------------------------------------------

def _next_pin_order(con: sqlite3.Connection) -> int:
    """Pin order is one sequence shared by links and projects, so a merged view (the Launchpad) can sort by
    it directly and get the real pin order across both, regardless of which kind of thing was pinned when."""
    m1 = con.execute("SELECT MAX(pin_order) m FROM links").fetchone()["m"] or 0
    m2 = con.execute("SELECT MAX(pin_order) m FROM projects").fetchone()["m"] or 0
    return max(m1, m2) + 1


def _apply_pin(con: sqlite3.Connection, table: str, key: str, ident: Any, pinned: bool | None) -> None:
    """None = leave unchanged. True on something already pinned is a no-op — it keeps its position, it
    doesn't jump to the front. False always clears it, freeing nothing else (later pins just count higher)."""
    if pinned is None:
        return
    if not pinned:
        con.execute(f"UPDATE {table} SET pin_order = NULL WHERE {key} = ?", (ident,))
        return
    cur = con.execute(f"SELECT pin_order FROM {table} WHERE {key} = ?", (ident,)).fetchone()
    if cur and cur["pin_order"] is not None:
        return
    con.execute(f"UPDATE {table} SET pin_order = ? WHERE {key} = ?", (_next_pin_order(con), ident))


def _link_values(b: schemas.LinkIn) -> tuple:
    return (b.name, b.subtitle, b.url, b.icon, b.health_url, int(b.is_primary), int(b.show_guest), b.tier)


def _apply_for_media(con: sqlite3.Connection, link_id: Any, for_media: bool) -> None:
    """At most one link at a time — the Media page has exactly one iframe. Setting this one clears it on
    every other link first, same transaction, so there's never a moment with two (or the wrong one)."""
    if not for_media:
        con.execute("UPDATE links SET for_media = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_media = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_media = 1 WHERE id = ?", (link_id,))


def _apply_for_music(con: sqlite3.Connection, link_id: Any, for_music: bool) -> None:
    """Same idea as _apply_for_media, for the Companion page's iframe — a separate column, so setting one
    never touches the other."""
    if not for_music:
        con.execute("UPDATE links SET for_music = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_music = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_music = 1 WHERE id = ?", (link_id,))
    con.execute("UPDATE projects SET for_music = 0")


def _apply_for_sql(con: sqlite3.Connection, link_id: Any, for_sql: bool) -> None:
    """Same idea as _apply_for_media, for the SQL DB page's iframe — a separate column, so setting one
    never touches the others."""
    if not for_sql:
        con.execute("UPDATE links SET for_sql = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_sql = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_sql = 1 WHERE id = ?", (link_id,))
    con.execute("UPDATE projects SET for_sql = 0")


def _apply_for_ai(con: sqlite3.Connection, link_id: Any, for_ai: bool) -> None:
    """Same idea as _apply_for_media, for the Odysseus page's iframe — a separate column, so setting one
    never touches the others. Link-only, like Media: Odysseus runs under Docker, not as a Citadel project."""
    if not for_ai:
        con.execute("UPDATE links SET for_ai = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_ai = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_ai = 1 WHERE id = ?", (link_id,))


def _apply_for_house(con: sqlite3.Connection, link_id: Any, for_house: bool) -> None:
    """Same idea as _apply_for_ai, for the House page's iframe (Home Improvements). Link-only too: the app itself is a
    project (home-improvements), but the page embeds whatever link is marked."""
    if not for_house:
        con.execute("UPDATE links SET for_house = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_house = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_house = 1 WHERE id = ?", (link_id,))


def _apply_for_casino(con: sqlite3.Connection, link_id: Any, for_casino: bool) -> None:
    """Same idea as _apply_for_house, for the Casino page's iframe (Casino World). Link-only too: the server itself is
    a project (casino-world), but the page embeds whatever link is marked."""
    if not for_casino:
        con.execute("UPDATE links SET for_casino = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_casino = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_casino = 1 WHERE id = ?", (link_id,))


def _apply_for_labels(con: sqlite3.Connection, link_id: Any, for_labels: bool) -> None:
    """Same idea as _apply_for_house, for the Labels page's iframe (ZebraLab)."""
    if not for_labels:
        con.execute("UPDATE links SET for_labels = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_labels = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_labels = 1 WHERE id = ?", (link_id,))


def _apply_for_holodeck(con: sqlite3.Connection, link_id: Any, for_holodeck: bool) -> None:
    """Same idea as _apply_for_labels, for the Holodeck page's iframe (retro games emulator)."""
    if not for_holodeck:
        con.execute("UPDATE links SET for_holodeck = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_holodeck = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_holodeck = 1 WHERE id = ?", (link_id,))


def _apply_for_lab(con: sqlite3.Connection, link_id: Any, for_lab: bool) -> None:
    """Same idea as _apply_for_labels, for the HomeLab page's iframe (Home Assistant)."""
    if not for_lab:
        con.execute("UPDATE links SET for_lab = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_lab = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_lab = 1 WHERE id = ?", (link_id,))


def _apply_for_sensors(con: sqlite3.Connection, link_id: Any, for_sensors: bool) -> None:
    """Same idea as _apply_for_labels, for the Sensors page's iframe (Rust Fleet, :8730)."""
    if not for_sensors:
        con.execute("UPDATE links SET for_sensors = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_sensors = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_sensors = 1 WHERE id = ?", (link_id,))


def _apply_for_vitals(con: sqlite3.Connection, link_id: Any, for_vitals: bool) -> None:
    """Same idea as _apply_for_labels, for the Vitals page's iframe (Vitals, :8740)."""
    if not for_vitals:
        con.execute("UPDATE links SET for_vitals = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_vitals = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_vitals = 1 WHERE id = ?", (link_id,))


def _apply_for_mtg(con: sqlite3.Connection, link_id: Any, for_mtg: bool) -> None:
    """Same idea as _apply_for_labels, for the MTG page's iframe (MTG Companion, :8750)."""
    if not for_mtg:
        con.execute("UPDATE links SET for_mtg = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_mtg = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_mtg = 1 WHERE id = ?", (link_id,))


def _apply_for_starbridge(con: sqlite3.Connection, link_id: Any, for_starbridge: bool) -> None:
    """Same idea as _apply_for_labels, for the StarBridge page's iframe (StarBridge, :8780)."""
    if not for_starbridge:
        con.execute("UPDATE links SET for_starbridge = 0 WHERE id = ?", (link_id,))
        return
    con.execute("UPDATE links SET for_starbridge = 0 WHERE id != ?", (link_id,))
    con.execute("UPDATE links SET for_starbridge = 1 WHERE id = ?", (link_id,))


def _apply_page(con: sqlite3.Connection, slug: str, column: str, on: bool | None) -> None:
    """A project as the Companion (for_music) or SQL DB (for_sql) page's source. One source per page across links
    and projects together, so choosing a project here takes the job from whichever link or project had it."""
    if on is None:
        return
    if not on:
        con.execute(f"UPDATE projects SET {column} = 0 WHERE slug = ?", (slug,))
        return
    con.execute(f"UPDATE projects SET {column} = 0 WHERE slug != ?", (slug,))
    con.execute(f"UPDATE links SET {column} = 0")
    con.execute(f"UPDATE projects SET {column} = 1 WHERE slug = ?", (slug,))


@router.post("/links", status_code=201)
async def create_link(body: schemas.LinkIn, request: Request):
    with db.db() as con:
        sort = con.execute("SELECT COALESCE(MAX(sort), 0) m FROM links").fetchone()["m"] + 10
        cur = con.execute("INSERT INTO links (name, subtitle, url, icon, health_url, is_primary, show_guest, tier, sort) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                          (*_link_values(body), sort))
        _apply_pin(con, "links", "id", cur.lastrowid, body.pinned)
        _apply_for_media(con, cur.lastrowid, body.for_media)
        _apply_for_music(con, cur.lastrowid, body.for_music)
        _apply_for_sql(con, cur.lastrowid, body.for_sql)
        _apply_for_ai(con, cur.lastrowid, body.for_ai)
        _apply_for_house(con, cur.lastrowid, body.for_house)
        _apply_for_casino(con, cur.lastrowid, body.for_casino)
        _apply_for_labels(con, cur.lastrowid, body.for_labels)
        _apply_for_holodeck(con, cur.lastrowid, body.for_holodeck)
        _apply_for_lab(con, cur.lastrowid, body.for_lab)
        _apply_for_sensors(con, cur.lastrowid, body.for_sensors)
        _apply_for_vitals(con, cur.lastrowid, body.for_vitals)
        _apply_for_mtg(con, cur.lastrowid, body.for_mtg)
        _apply_for_starbridge(con, cur.lastrowid, body.for_starbridge)
    notify.config()
    asyncio.create_task(request.app.state.health.sweep_now())
    return {"id": cur.lastrowid}


@router.post("/links/reorder")
async def reorder_links(body: schemas.IdList):
    _reorder("links", "id", [int(i) for i in body.ids])
    notify.config()
    return {"ok": True}


@router.put("/links/{link_id}")
async def update_link(link_id: int, body: schemas.LinkIn, request: Request):
    with db.db() as con:
        n = con.execute("UPDATE links SET name=?, subtitle=?, url=?, icon=?, health_url=?, is_primary=?, show_guest=?, tier=? WHERE id=?",
                        (*_link_values(body), link_id)).rowcount
        if n:
            _apply_pin(con, "links", "id", link_id, body.pinned)
            _apply_for_media(con, link_id, body.for_media)
            _apply_for_music(con, link_id, body.for_music)
            _apply_for_sql(con, link_id, body.for_sql)
            _apply_for_ai(con, link_id, body.for_ai)
            _apply_for_house(con, link_id, body.for_house)
            _apply_for_casino(con, link_id, body.for_casino)
            _apply_for_labels(con, link_id, body.for_labels)
            _apply_for_holodeck(con, link_id, body.for_holodeck)
            _apply_for_lab(con, link_id, body.for_lab)
            _apply_for_sensors(con, link_id, body.for_sensors)
            _apply_for_vitals(con, link_id, body.for_vitals)
            _apply_for_mtg(con, link_id, body.for_mtg)
            _apply_for_starbridge(con, link_id, body.for_starbridge)
    if not n:
        raise HTTPException(404, "no such link")
    notify.config()
    asyncio.create_task(request.app.state.health.sweep_now())
    return {"ok": True}


@router.delete("/links/{link_id}")
async def delete_link(link_id: int, request: Request):
    with db.db() as con:
        n = con.execute("DELETE FROM links WHERE id = ?", (link_id,)).rowcount
    if not n:
        raise HTTPException(404, "no such link")
    notify.config()
    asyncio.create_task(request.app.state.health.sweep_now())
    return {"ok": True}


# ---- projects (configuration) --------------------------------------------------------------------

def _project_values(b: schemas.ProjectIn) -> tuple:
    return (b.name, b.description, b.kind, b.url, b.port if b.kind == "web" else None, b.cwd,
            json.dumps(b.argv()), json.dumps(b.env), int(b.lan_visible), int(b.enabled), int(b.show_projects), int(b.show_launchpad), b.icon, int(b.autostart))


def _warnings(b: schemas.ProjectIn) -> list[str]:
    out = []
    if not os.path.isdir(b.cwd):
        out.append("That working directory doesn't exist on this machine (yet), so Start will fail until it does.")
    if b.kind == "web" and not b.port:
        out.append("A web project needs a port, otherwise its status can't be checked.")
    if b.show_launchpad and b.kind == "web" and not b.url:
        out.append("A web project needs a url to be a useful Launchpad tile — otherwise there's nothing to link to.")
    return out


@router.post("/projects/reorder")
async def reorder_projects(body: schemas.IdList):
    _reorder("projects", "slug", [str(i) for i in body.ids])
    notify.config()
    return {"ok": True}


@router.post("/projects", status_code=201)
async def create_project(body: schemas.ProjectCreate, request: Request):
    try:
        with db.db() as con:
            sort = con.execute("SELECT COALESCE(MAX(sort), 0) m FROM projects").fetchone()["m"] + 10
            con.execute("INSERT INTO projects (slug, name, description, kind, url, port, cwd, start_argv, env, lan_visible, enabled, show_projects, show_launchpad, icon, autostart, sort) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (body.slug, *_project_values(body), sort))
            _apply_pin(con, "projects", "slug", body.slug, body.pinned)
            _apply_page(con, body.slug, "for_music", body.for_music)
            _apply_page(con, body.slug, "for_sql", body.for_sql)
    except sqlite3.IntegrityError:
        raise HTTPException(409, f"a project with id '{body.slug}' already exists")
    notify.config()
    notify.projects()
    asyncio.create_task(request.app.state.health.sweep_now())
    return {"ok": True, "warnings": _warnings(body)}


@router.put("/projects/{slug}")
async def update_project(slug: str, body: schemas.ProjectIn, request: Request):
    before = _project(slug, enabled_only=False)
    with db.db() as con:
        con.execute("UPDATE projects SET name=?, description=?, kind=?, url=?, port=?, cwd=?, start_argv=?, env=?, lan_visible=?, enabled=?, show_projects=?, show_launchpad=?, icon=?, autostart=? WHERE slug=?",
                    (*_project_values(body), slug))
        _apply_pin(con, "projects", "slug", slug, body.pinned)
        _apply_page(con, slug, "for_music", body.for_music)
        _apply_page(con, slug, "for_sql", body.for_sql)
    if before["enabled"] and not body.enabled:          # hiding a project shouldn't leave it running unseen
        try:
            await procs.stop(slug)
        except procs.ProcError:
            pass
    notify.config()
    notify.projects()
    asyncio.create_task(request.app.state.health.sweep_now())
    warnings = _warnings(body)
    if procs.unit(slug) in await procs.active_units():
        warnings.append("It's running now — changes to the command, folder or environment apply the next time you start it.")
    return {"ok": True, "warnings": warnings}


@router.delete("/projects/{slug}")
async def delete_project(slug: str, request: Request):
    _project(slug, enabled_only=False)
    try:
        await procs.stop(slug)
    except procs.ProcError as exc:
        raise HTTPException(502, f"couldn't stop it first: {exc}")
    with db.db() as con:
        con.execute("DELETE FROM projects WHERE slug = ?", (slug,))
    notify.config()
    notify.projects()
    asyncio.create_task(request.app.state.health.sweep_now())
    return {"ok": True}


# ---- Remote Access (VNC viewers opened on this PC) ------------------------------------------------

def _remote(host_id: int) -> dict[str, Any]:
    with db.db() as con:
        row = con.execute("SELECT * FROM remote_hosts WHERE id = ?", (host_id,)).fetchone()
    if not row:
        raise HTTPException(404, "no such device")
    return dict(row)


@router.post("/remote", status_code=201)
async def create_remote(body: schemas.RemoteHostIn, request: Request):
    with db.db() as con:
        sort = con.execute("SELECT COALESCE(MAX(sort), 0) + 10 FROM remote_hosts").fetchone()[0]
        cur = con.execute("INSERT INTO remote_hosts (name, address, viewer, ssh_user, always_on, mac, sort) VALUES (?, ?, ?, ?, ?, ?, ?)",
                          (body.name, body.address, body.viewer, body.ssh_user, int(body.always_on), body.mac, sort))
    notify.config()
    asyncio.create_task(request.app.state.health.sweep_now())
    return {"id": cur.lastrowid}


@router.post("/remote/reorder")
async def reorder_remote(body: schemas.IdList):
    with db.db() as con:
        for i, ident in enumerate(body.ids):
            con.execute("UPDATE remote_hosts SET sort = ? WHERE id = ?", (i * 10, ident))
    notify.config()
    return {"ok": True}


@router.put("/remote/{host_id}")
async def update_remote(host_id: int, body: schemas.RemoteHostIn, request: Request):
    _remote(host_id)
    with db.db() as con:
        con.execute("UPDATE remote_hosts SET name = ?, address = ?, viewer = ?, ssh_user = ?, always_on = ?, mac = ? WHERE id = ?",
                    (body.name, body.address, body.viewer, body.ssh_user, int(body.always_on), body.mac, host_id))
    notify.config()
    asyncio.create_task(request.app.state.health.sweep_now())
    return {"ok": True}


@router.delete("/remote/{host_id}")
async def delete_remote(host_id: int, request: Request):
    _remote(host_id)
    with db.db() as con:
        con.execute("DELETE FROM remote_hosts WHERE id = ?", (host_id,))
    notify.config()
    asyncio.create_task(request.app.state.health.sweep_now())
    return {"ok": True}


@router.post("/remote/{host_id}/open")
async def open_remote(host_id: int):
    """Opens the viewer on this PC's own screen, whichever device asked (like a desktop project)."""
    host = _remote(host_id)
    if host["viewer"] == "none":
        raise HTTPException(400, f"{host['name']} has no remote desktop")
    try:
        opened = await procs.open_viewer(host)
    except procs.ProcError as exc:
        raise HTTPException(502, f"Couldn't open the viewer: {exc}")
    notify.projects()
    return {"ok": True, "already_open": not opened}


@router.get("/browser")
async def browser_here(request: Request):
    """Whether this device can hand links to Brave on this PC: only a page open on this PC itself (Gaming's wallpaper)."""
    return {"here": procs.is_this_pc(request.client.host if request.client else None)}


@router.post("/browser/open")
async def browser_open(body: schemas.OpenLinkIn, request: Request):
    """Open a link in Mike's own Brave on this PC. Gaming's wallpaper runs in a Brave profile of its own, without his
    logins, so its new-window links come here instead. Refused for any other machine: it would open on Gaming's screen."""
    if not procs.is_this_pc(request.client.host if request.client else None):
        raise HTTPException(409, "Links can only be passed to Brave from this PC itself.")
    try:
        await procs.open_in_browser(body.url)
    except procs.ProcError as exc:
        raise HTTPException(502, f"Couldn't open the link in Brave: {exc}")
    return {"ok": True}


@router.post("/remote/{host_id}/wake")
async def wake_remote(host_id: int, request: Request):
    """Send the device a Wake-on-LAN packet, then ping it quickly until it answers so its tile turns green promptly."""
    host = _remote(host_id)
    if not host["mac"]:
        raise HTTPException(422, f"{host['name']} has no MAC address for Wake-on-LAN (Settings → Remote access)")
    await asyncio.to_thread(wol.wake, host["mac"])
    asyncio.create_task(request.app.state.health.recheck_remote(host_id, procs.vnc_port(host["address"])[0]))
    return {"ok": True}


@router.post("/remote/{host_id}/close")
async def close_remote(host_id: int):
    _remote(host_id)
    try:
        await procs.close_viewer(host_id)
    except procs.ProcError as exc:
        raise HTTPException(502, f"Couldn't close the viewer: {exc}")
    notify.projects()
    return {"ok": True}


# ---- pinning (one click from the dashboard or Settings) ------------------------------------------

@router.post("/links/{link_id}/pin")
async def pin_link(link_id: int, body: schemas.PinIn):
    with db.db() as con:
        row = con.execute("SELECT id FROM links WHERE id = ?", (link_id,)).fetchone()
        if not row:
            raise HTTPException(404, "no such link")
        _apply_pin(con, "links", "id", link_id, body.pinned)
    notify.config()
    return {"ok": True, "pinned": body.pinned}


@router.post("/projects/{slug}/pin")
async def pin_project(slug: str, body: schemas.PinIn):
    _project(slug, enabled_only=False)
    with db.db() as con:
        _apply_pin(con, "projects", "slug", slug, body.pinned)
    notify.config()
    notify.projects()
    return {"ok": True, "pinned": body.pinned}


@router.post("/projects/{slug}/launchpad")
async def project_launchpad(slug: str, body: schemas.LaunchpadIn):
    """Settings → Projects' one-click "Launchpad" toggle (the same flag the Edit form's "Show in Launchpad" sets)."""
    _project(slug, enabled_only=False)
    with db.db() as con:
        con.execute("UPDATE projects SET show_launchpad = ? WHERE slug = ?", (int(body.show), slug))
    notify.config()
    notify.projects()
    return {"ok": True, "show_launchpad": body.show}


# ---- appearance (custom styles, background pictures) ---------------------------------------------

@router.post("/appearance/styles", status_code=201)
async def create_style(body: dict[str, Any]):
    try:
        style = appearance.save_style(body)
    except appearance.AppearanceError as exc:
        raise HTTPException(422, str(exc).capitalize())
    notify.config()
    return style


@router.put("/appearance/styles/{style_id}")
async def update_style(style_id: str, body: dict[str, Any]):
    try:
        style = appearance.save_style(body, style_id)
    except LookupError:
        raise HTTPException(404, "no such style")
    except appearance.AppearanceError as exc:
        raise HTTPException(422, str(exc).capitalize())
    notify.config()
    return style


@router.delete("/appearance/styles/{style_id}")
async def remove_style(style_id: str):
    try:
        appearance.delete_style(style_id)
    except LookupError:
        raise HTTPException(404, "no such style")
    notify.config()
    return {"ok": True}


@router.post("/appearance/backgrounds", status_code=201)
async def upload_background(request: Request):
    """The picture itself is the request body (no form encoding): checked by its bytes, capped in size as it arrives."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > appearance.MAX_BACKGROUND:
            raise HTTPException(413, f"Pictures up to {appearance.MAX_BACKGROUND // 1_000_000} MB, please")
    try:
        return {"file": appearance.store_background(bytes(data))}
    except appearance.AppearanceError as exc:
        raise HTTPException(422, str(exc).capitalize())


# ---- widgets -------------------------------------------------------------------------------------

@router.post("/widgets/{widget_id}/refresh", status_code=202)
async def refresh_widget(widget_id: str, request: Request):
    if widget_id not in discover():
        raise HTTPException(404, "no such widget")
    request.app.state.scheduler.refresh(widget_id)
    return {"ok": True}


@router.get("/widgets/{widget_id}/settings")
async def get_widget_settings(widget_id: str):
    if not (w := discover().get(widget_id)):
        raise HTTPException(404, "no such widget")
    return w.public_settings(db.get_settings(w.id, w.defaults))


@router.put("/widgets/{widget_id}/settings")
async def put_widget_settings(widget_id: str, values: dict[str, Any], request: Request):
    if not (w := discover().get(widget_id)):
        raise HTTPException(404, "no such widget")
    try:
        merged = w.merge_settings(db.get_settings(w.id, w.defaults), values)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    db.put_settings(w.id, merged)
    from . import logbook
    logbook.learn(w.secrets(merged))
    notify.widget(w.id)                    # screens redraw with the new settings now, not only once the refresh has finished
    request.app.state.scheduler.refresh(w.id)
    return w.public_settings(merged)


# ---- Google Calendar OAuth (app/google_calendar.py) ----------------------------------------------

@router.post("/diary/google/login")
async def diary_google_login():
    from . import google_calendar as gcal
    try:
        return {"url": gcal.login_url(), "redirect_uri": gcal.redirect_uri()}
    except gcal.GoogleCalendarError as exc:
        raise HTTPException(422, str(exc))


@router.post("/diary/google/logout")
async def diary_google_logout(request: Request):
    from . import google_calendar as gcal
    gcal.disconnect()
    notify.config()
    request.app.state.scheduler.refresh("diary")
    return {"ok": True}


@router.post("/diary/google/calendars/refresh")
async def diary_google_calendars_refresh():
    from . import google_calendar as gcal
    try:
        await gcal.refresh_calendar_list()
    except gcal.GoogleCalendarError as exc:
        raise HTTPException(502, str(exc))
    notify.config()
    return gcal.public_status()


# ---- Unified Schedule page (app/schedule.py) -----------------------------------------------------

@router.get("/schedule")
async def get_schedule(start: str | None = None, end: str | None = None):
    from . import schedule
    try:
        return schedule.build(start, end)
    except ValueError as exc:
        raise HTTPException(422, str(exc))


# ---- devices, profiles, screens, pairing ----------------------------------------------------------

class EnrolIn(BaseModel):
    role: Literal["owner", "kiosk"] = "owner"
    name: str = Field("New device", max_length=60)
    profile_id: str | None = Field(None, max_length=40)


class DeviceUpdateIn(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=60)
    profile_id: str | None = Field(None, max_length=40)


class PairIn(BaseModel):
    code: str = Field(min_length=4, max_length=12)
    name: str = Field("TV", max_length=60)


def _qr_svg(url: str) -> str:
    import qrcode
    import qrcode.image.svg
    img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage, box_size=10, border=1)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode()


@router.get("/profiles")
async def get_profiles():
    return profiles.list_profiles()


@router.post("/profiles")
async def create_profile(body: schemas.ProfileCreateIn):
    data = {k: v for k, v in {
        "rail": body.rail,
        "header": body.header.model_dump() if body.header is not None else None,
        "home": body.home.model_dump() if body.home is not None else None,
        "look_sync_group": body.look_sync_group,
    }.items() if v is not None}
    try:
        prof = profiles.create_profile(body.name, template=body.template, copy_from=body.copy_from, data=data or None)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    notify.config()
    return prof


@router.put("/profiles/look/{group}")
async def put_sync_look(group: str, body: schemas.SyncLookIn):
    try:
        saved = profiles.set_sync_look(
            group,
            body.mode,
            body.theme,
            body.style,
            motion=body.motion,
            overlay=body.overlay,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    notify.config()
    return saved


class _ThemeHardwareSyncIn(BaseModel):
    family: Literal["citadel", "lcars", "borg"]


_THEME_AUDIO_PROFILE: dict[str, str] = {
    "citadel": "Citadel",
    "lcars": "LCARS",
    "borg": "Borg",
}


@router.post("/theme/sync-hardware")
async def post_theme_sync_hardware(body: _ThemeHardwareSyncIn, request: Request):
    """Switch Rig lighting and GoXLR audio profiles to match the chosen Citadel theme family."""
    import asyncio
    from . import rig
    from .goxlr import Unavailable as GoXlrUnavailable

    fam = body.family

    async def _sync_rig() -> str | None:
        try:
            return await rig.sync_theme_lighting(request.app.state.rig, fam, fx=request.app.state.rig_fx)
        except (LookupError, rig.Unavailable) as e:
            log.debug("theme hardware sync (rig %s): %s", fam, e)
            return None

    async def _sync_audio() -> str | None:
        gx = request.app.state.goxlr
        if not gx.configured:
            return None
        want = _THEME_AUDIO_PROFILE.get(fam)
        if not want:
            return None
        try:
            serial, mixer, status = await gx.mixer()
            known = (status.get("files") or {}).get("profiles") or []
            target = next((p for p in known if p.lower() == want.lower()), None)
            if not target:
                return None
            # LoadProfileColours copies only LED colours/styles from the profile file on disk,
            # leaving motorized faders, volumes, routing, and mic settings untouched.
            await gx.command(serial, {"LoadProfileColours": target})
            return target
        except GoXlrUnavailable as e:
            log.debug("theme hardware sync (audio %s): %s", fam, e)
            return None

    rig_res, audio_res = await asyncio.gather(_sync_rig(), _sync_audio(), return_exceptions=True)
    rig_pid = None if isinstance(rig_res, Exception) else rig_res
    audio_prof = None if isinstance(audio_res, Exception) else audio_res
    return {"ok": True, "family": fam, "rig": rig_pid, "audio": audio_prof}


@router.put("/profiles/{profile_id}")
async def update_profile(profile_id: str, body: schemas.ProfileIn):
    prof = profiles.update_profile(profile_id, body.model_dump())
    if not prof:
        raise HTTPException(404, "no such profile")
    notify.config()
    return prof


@router.delete("/profiles/{profile_id}")
async def delete_profile(profile_id: str):
    try:
        ok = profiles.delete_profile(profile_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not ok:
        raise HTTPException(404, "no such profile")
    notify.config()
    return {"ok": True}


@router.get("/devices")
async def get_devices(request: Request):
    me = auth.current_device(request)["id"]
    return [{**d, "current": d["id"] == me} for d in auth.list_devices()]


@router.post("/devices/enrol")
async def new_enrolment(body: EnrolIn):
    pid = (body.profile_id or "").strip() or None
    if pid and pid != profiles.DEFAULT_ID and not profiles.get_profile(pid):
        raise HTTPException(404, "no such profile")
    token = auth.create_enrol_token(body.role, body.name, profile_id=pid)
    url = f"{config.public_url()}/enrol/{token}"
    return {"url": url, "qr_svg": _qr_svg(url), "expires_in": auth.TOKEN_TTL}


@router.patch("/devices/{device_id}")
async def rename_device(device_id: str, body: DeviceUpdateIn):
    fields: list[str] = []
    params: list[Any] = []
    if "name" in body.model_fields_set and body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(422, "Device name can't be empty")
        fields.append("name = ?")
        params.append(name)
    profile_changed = "profile_id" in body.model_fields_set
    if profile_changed:
        pid = (body.profile_id or "").strip() or None
        if pid == profiles.DEFAULT_ID:
            pid = None
        if pid and not profiles.get_profile(pid):
            raise HTTPException(404, "no such profile")
        fields.append("profile_id = ?")
        params.append(pid)
    if not fields:
        return {"ok": True}
    with db.db() as con:
        n = con.execute(f"UPDATE devices SET {', '.join(fields)} WHERE id = ? AND revoked = 0", (*params, device_id)).rowcount
    if not n:
        raise HTTPException(404, "no such device")
    if profile_changed:
        notify.config()
    return {"ok": True}


@router.delete("/devices/{device_id}")
async def delete_device(device_id: str, request: Request):
    if device_id == auth.current_device(request)["id"]:
        raise HTTPException(400, "You can't revoke the device you're using.")
    if not auth.revoke_device(device_id):
        raise HTTPException(404, "no such device")
    if navigation.forget(device_id):                   # its own navigation, if it had one, goes with it
        notify.config()
    return {"ok": True}


@router.post("/pair")
async def approve_pairing(body: PairIn):
    if not auth.pair_approve(body.code, body.name):
        raise HTTPException(404, "No screen is waiting with that code (it may have expired — refresh the TV and try again).")
    return {"ok": True}


@router.get("/screens")
async def get_screens():
    return state.tv_settings()


@router.put("/screens")
async def put_screens(body: schemas.ScreensIn):
    db.put_settings("tv", body.model_dump())
    notify.config()
    return state.tv_settings()
