"""The Routines page (#routines, web/js/routines.js): Home Assistant's routines, viewed, scheduled, and edited on the fly.

Mike moves his morning routine's time and switches it on and off with his shifts (2026-11-24), and creates or edits
routines from Citadel (2026-12-04). The schedule and script live in Home Assistant on Probe-1, not here, so a routine
still runs at its last time when Citadel (Gaming) is off or asleep.

A routine is a set of Home Assistant entities sharing one name `X` (HomeLab home-assistant/README.md "Routines"):
- `automation.X`: on/off is the routine's on/off; it triggers at the time helper on the listed days and runs the script,
  unless the skip helper is on, in which case it clears it instead (that run is skipped, the next one isn't).
- `input_datetime.X_time` (time only): the time. Its existence is what makes `automation.X` a routine.
- `input_text.X_days`: the weekdays it runs on, as "mon,tue,…".
- `input_boolean.X_skip`: skip the next run.
- `script.X` (optional for legacy routines, created for all Citadel-managed routines): the steps, for Run now.

Schedule changes (on/off, time, days, skip, run) are ordinary service calls; creating, editing, or deleting a routine's
helpers, script, and automation uses Home Assistant's config REST + WebSocket APIs (requiring admin rights on the
Citadel HA user). Nothing here is cached: the page reads Home Assistant's states when shown, every 30 s while on screen,
and after each change.
"""
from __future__ import annotations

import copy
import re
import unicodedata
from datetime import date, datetime, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from . import controls, homeassistant as ha

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")      # Python's weekday() order
ROUTINE_ID = re.compile(r"^[a-z0-9_]{1,60}$")
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
ACTION_RE = re.compile(r"^[a-z0-9_]{1,40}\.[a-z0-9_]{1,60}$")
ENTITY_RE = re.compile(r"^[a-z0-9_]{1,40}\.[a-z0-9_]{1,80}$")
NOTIFY_ECHO_RE = re.compile(r"^notify\.[a-z0-9_]{1,80}_(announce|speak)$")
LIGHT_RE = re.compile(r"^light\.[a-z0-9_]{1,80}$")
SCENE_RE = re.compile(r"^scene\.[a-z0-9_]{1,80}$")
DEVICE_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
SKILL_RE = re.compile(r"^[a-z0-9_]{1,60}$")

INFO_SKILL_LABELS: dict[str, str] = {
    "fun_fact": "Fun fact",
    "weather": "Weather forecast",
    "good_morning": "Good morning",
    "flash_briefing": "Flash briefing",
    "date": "Today's date",
    "time": "Current time",
    "traffic": "Traffic report",
    "calendar_today": "Today's calendar",
    "calendar_tomorrow": "Tomorrow's calendar",
    "calendar_next": "Next calendar event",
    "national_news": "National news",
    "tell_joke": "Tell a joke",
    "tell_story": "Tell a story",
    "sing_song": "Sing a song",
    "cleanup": "Morning cleanup",
    "im_home": "I'm home",
    "goodnight": "Goodnight",
}


class ConflictError(Exception):
    """A routine with that identifier already exists in Home Assistant."""


def slugify_routine(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "_", ascii_name.lower()).strip("_")[:50].strip("_")


def _skill_label(skill_id: str) -> str:
    return INFO_SKILL_LABELS.get(skill_id) or skill_id.replace("_", " ").capitalize()


class Change(BaseModel):
    """One quick schedule/action change from a routine card. Exactly one field is set."""

    on: bool | None = None
    time: str | None = None
    days: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]] | None = None
    skip: bool | None = None
    run: Literal[True] | None = None

    @field_validator("time")
    @classmethod
    def _hhmm(cls, v: str | None) -> str | None:
        if v is not None and not HHMM.match(v):
            raise ValueError("time must be HH:MM")
        return v

    def which(self) -> str:
        set_ = [k for k, v in self.model_dump().items() if v is not None]
        if len(set_) != 1:
            raise ValueError("send exactly one change")
        return set_[0]


class EchoSayStep(BaseModel):
    type: Literal["echo_say"] = "echo_say"
    entity_id: str
    message: str

    @field_validator("entity_id")
    @classmethod
    def _eid(cls, v: str) -> str:
        v = str(v).strip()
        if not NOTIFY_ECHO_RE.match(v):
            raise ValueError("invalid Echo notify entity_id")
        return v

    @field_validator("message")
    @classmethod
    def _msg(cls, v: str) -> str:
        v = str(v).strip()
        if not 1 <= len(v) <= 500:
            raise ValueError("message must be between 1 and 500 characters")
        return v


class LightStep(BaseModel):
    type: Literal["light"] = "light"
    entity_id: str
    state: Literal["on", "off"] = "on"
    brightness: int | None = Field(None, ge=1, le=100)
    color_mode: Literal["keep", "kelvin", "rgb"] = "keep"
    kelvin: int | None = Field(None, ge=1500, le=9000)
    rgb: list[int] | None = None
    transition: float | None = Field(None, ge=0, le=60)

    @field_validator("entity_id")
    @classmethod
    def _eid(cls, v: str) -> str:
        v = str(v).strip()
        if not LIGHT_RE.match(v):
            raise ValueError("invalid light entity_id")
        return v

    @field_validator("rgb", mode="before")
    @classmethod
    def _rgb(cls, v: Any) -> list[int] | None:
        if v is None:
            return None
        if not isinstance(v, (list, tuple)) or len(v) != 3 or any(
            not isinstance(c, int) or isinstance(c, bool) or not 0 <= c <= 255 for c in v
        ):
            raise ValueError("rgb must be three integers from 0 to 255")
        return list(v)

    @model_validator(mode="after")
    def _consistent(self) -> LightStep:
        if self.state == "off":
            self.brightness = None
            self.color_mode = "keep"
            self.kelvin = None
            self.rgb = None
            return self
        if self.color_mode == "kelvin":
            if self.kelvin is None:
                raise ValueError("kelvin is required when color_mode is kelvin")
            self.rgb = None
        elif self.color_mode == "rgb":
            if self.rgb is None:
                raise ValueError("rgb is required when color_mode is rgb")
            self.kelvin = None
        else:
            self.kelvin = None
            self.rgb = None
        return self


class SceneStep(BaseModel):
    type: Literal["scene"] = "scene"
    entity_id: str
    transition: float | None = Field(None, ge=0, le=60)

    @field_validator("entity_id")
    @classmethod
    def _eid(cls, v: str) -> str:
        v = str(v).strip()
        if not SCENE_RE.match(v):
            raise ValueError("invalid scene entity_id")
        return v


class AlexaCommandStep(BaseModel):
    type: Literal["alexa_command"] = "alexa_command"
    device_id: str
    text_command: str

    @field_validator("device_id")
    @classmethod
    def _dev(cls, v: str) -> str:
        v = str(v).strip()
        if not DEVICE_RE.match(v):
            raise ValueError("invalid Echo device_id")
        return v

    @field_validator("text_command")
    @classmethod
    def _cmd(cls, v: str) -> str:
        v = str(v).strip()
        if not 1 <= len(v) <= 300:
            raise ValueError("command must be between 1 and 300 characters")
        return v


class AlexaInfoStep(BaseModel):
    type: Literal["alexa_info"] = "alexa_info"
    device_id: str
    info_skill: str

    @field_validator("device_id")
    @classmethod
    def _dev(cls, v: str) -> str:
        v = str(v).strip()
        if not DEVICE_RE.match(v):
            raise ValueError("invalid Echo device_id")
        return v

    @field_validator("info_skill")
    @classmethod
    def _skill(cls, v: str) -> str:
        v = str(v).strip()
        if not SKILL_RE.match(v):
            raise ValueError("invalid Alexa info skill")
        return v


class DelayStep(BaseModel):
    type: Literal["delay"] = "delay"
    seconds: int = Field(ge=1, le=3600)


class ServiceStep(BaseModel):
    type: Literal["service"] = "service"
    action: str
    entity_id: str | None = None
    target: dict[str, Any] | None = None
    data: dict[str, Any] = Field(default_factory=dict)

    @field_validator("action")
    @classmethod
    def _act(cls, v: str) -> str:
        v = str(v).strip()
        if not ACTION_RE.match(v):
            raise ValueError("service action must be domain.action")
        return v

    @field_validator("entity_id")
    @classmethod
    def _eid(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = str(v).strip()
        if not v:
            return None
        if not ENTITY_RE.match(v):
            raise ValueError("invalid entity_id")
        return v


class RawStep(BaseModel):
    type: Literal["raw"] = "raw"
    raw: dict[str, Any]


RoutineStep = Annotated[
    EchoSayStep | LightStep | SceneStep | AlexaCommandStep | AlexaInfoStep | DelayStep | ServiceStep | RawStep,
    Field(discriminator="type"),
]


class RoutinePayload(BaseModel):
    """Full routine payload for creating or updating a Home Assistant routine."""

    name: str
    on: bool = True
    time: str
    days: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]]
    steps: list[RoutineStep] = Field(min_length=1, max_length=40)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = str(v).strip()
        if not 1 <= len(v) <= 60:
            raise ValueError("routine name must be between 1 and 60 characters")
        return v

    @field_validator("time")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        if not HHMM.match(str(v)):
            raise ValueError("time must be HH:MM")
        return str(v)

    @field_validator("days")
    @classmethod
    def _order_days(cls, v: list[str]) -> list[str]:
        wanted = set(v)
        return [d for d in DAYS if d in wanted]


def _days(text: str | None) -> list[str]:
    got = {d.strip().lower() for d in (text or "").split(",")}
    return [d for d in DAYS if d in got]


def _time(state: dict[str, Any] | None) -> str | None:
    """HH:MM from an input_datetime's state ("07:45:00"), or None when it's unknown."""
    m = re.match(r"^(\d{2}):(\d{2})", (state or {}).get("state") or "")
    return f"{m.group(1)}:{m.group(2)}" if m else None


def next_runs(now: datetime, on: bool, hhmm: str | None, days: list[str], skip: bool) -> tuple[datetime | None, datetime | None]:
    """(next run, the run being skipped). The skipped one is the first due run while skip is on."""
    if not on or not hhmm or not days:
        return None, None
    h, m = map(int, hhmm.split(":"))
    due = []
    for i in range(15):
        d: date = now.date() + timedelta(days=i)
        at = datetime(d.year, d.month, d.day, h, m, tzinfo=now.tzinfo)
        if DAYS[d.weekday()] in days and at > now:
            due.append(at)
            if len(due) == 2:
                break
    if not due:
        return None, None
    if skip:
        return (due[1] if len(due) > 1 else None), due[0]
    return due[0], None


def routines(states: list[dict[str, Any]], now: datetime) -> list[dict[str, Any]]:
    """Every routine found in Home Assistant's states, in name order, shaped for the page."""
    by_id = {s.get("entity_id"): s for s in states if isinstance(s, dict)}
    out = []
    for eid, s in by_id.items():
        if not eid or not eid.startswith("automation."):
            continue
        rid = eid.split(".", 1)[1]
        time_state = by_id.get(f"input_datetime.{rid}_time")
        if not ROUTINE_ID.match(rid) or not time_state:
            continue
        on = s.get("state") == "on"
        hhmm = _time(time_state)
        days_state = by_id.get(f"input_text.{rid}_days")
        days = _days(days_state.get("state")) if days_state else list(DAYS)
        skip_state = by_id.get(f"input_boolean.{rid}_skip")
        skip = bool(skip_state and skip_state.get("state") == "on")
        nxt, skipped = next_runs(now, on, hhmm, days, skip)
        attrs = s.get("attributes") or {}
        out.append({
            "id": rid,
            "name": attrs.get("friendly_name") or rid.replace("_", " ").capitalize(),
            "on": on,
            "available": s.get("state") in ("on", "off"),
            "time": hhmm,
            "days": days,
            "can_days": days_state is not None,
            "skip": skip,
            "can_skip": skip_state is not None,
            "can_run": f"script.{rid}" in by_id,
            "running": (by_id.get(f"script.{rid}") or {}).get("state") == "on",
            "last_run": attrs.get("last_triggered"),
            "next_run": nxt.isoformat() if nxt else None,
            "skipped_run": skipped.isoformat() if skipped else None,
        })
    return sorted(out, key=lambda r: r["name"].lower())


# ---- HA script sequence <-> editor steps ----------------------------------------------------------------------------

def _parse_delay_seconds(val: Any) -> int | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        secs = round(float(val))
        return secs if 1 <= secs <= 3600 else None
    if isinstance(val, dict):
        allowed = {"hours", "minutes", "seconds", "milliseconds"}
        if not set(val.keys()) <= allowed:
            return None
        try:
            secs = round(
                float(val.get("hours") or 0) * 3600
                + float(val.get("minutes") or 0) * 60
                + float(val.get("seconds") or 0)
                + float(val.get("milliseconds") or 0) / 1000.0
            )
        except (TypeError, ValueError):
            return None
        return secs if 1 <= secs <= 3600 else None
    if isinstance(val, str):
        parts = val.strip().split(":")
        if len(parts) == 3:
            try:
                secs = int(parts[0]) * 3600 + int(parts[1]) * 60 + round(float(parts[2]))
                return secs if 1 <= secs <= 3600 else None
            except ValueError:
                return None
        if len(parts) == 2:
            try:
                secs = int(parts[0]) * 60 + round(float(parts[1]))
                return secs if 1 <= secs <= 3600 else None
            except ValueError:
                return None
    return None


def _single_entity(target: dict[str, Any] | None, data: dict[str, Any], step: dict[str, Any]) -> tuple[str | None, bool]:
    """Return (single_entity_id, has_extra_target_keys)."""
    t = dict(target) if isinstance(target, dict) else {}
    raw_eid = t.pop("entity_id", None)
    if raw_eid is None:
        raw_eid = step.get("entity_id")
    if raw_eid is None:
        raw_eid = data.get("entity_id")
    if t:
        return None, True
    if isinstance(raw_eid, list):
        if len(raw_eid) == 1 and isinstance(raw_eid[0], str):
            return raw_eid[0], False
        return None, bool(raw_eid)
    if isinstance(raw_eid, str) and raw_eid.strip():
        return raw_eid.strip(), False
    return None, False


def parse_sequence(seq: list[Any]) -> list[dict[str, Any]]:
    """Convert a Home Assistant script sequence list into editor step dicts."""
    out: list[dict[str, Any]] = []
    for item in seq or ():
        if not isinstance(item, dict):
            continue
        if "delay" in item and set(item.keys()) <= {"delay", "alias", "enabled"} and item.get("enabled", True) is not False:
            secs = _parse_delay_seconds(item["delay"])
            if secs is not None and "alias" not in item:
                out.append({"type": "delay", "seconds": secs})
                continue
            out.append({"type": "raw", "raw": copy.deepcopy(item)})
            continue

        action = item.get("action") or item.get("service")
        allowed_top = {"action", "service", "target", "data", "entity_id", "metadata"}
        if (
            not isinstance(action, str)
            or not ACTION_RE.match(action)
            or not set(item.keys()) <= allowed_top
            or item.get("metadata") not in (None, {})
        ):
            out.append({"type": "raw", "raw": copy.deepcopy(item)})
            continue

        target = item.get("target") if isinstance(item.get("target"), dict) else None
        data = dict(item.get("data")) if isinstance(item.get("data"), dict) else {}
        eid, complex_target = _single_entity(target, data, item)

        if action == "notify.send_message" and not complex_target and eid and NOTIFY_ECHO_RE.match(eid):
            msg = data.get("message")
            if isinstance(msg, str) and msg.strip() and set(data.keys()) <= {"message", "entity_id"}:
                out.append({"type": "echo_say", "entity_id": eid, "message": msg.strip()})
                continue

        if action == "light.turn_off" and not complex_target and eid and LIGHT_RE.match(eid):
            if set(data.keys()) <= {"transition", "entity_id"}:
                tr = data.get("transition")
                if tr is None or (isinstance(tr, (int, float)) and not isinstance(tr, bool) and 0 <= tr <= 60):
                    out.append({
                        "type": "light", "entity_id": eid, "state": "off",
                        "brightness": None, "color_mode": "keep", "kelvin": None, "rgb": None,
                        "transition": float(tr) if tr is not None else None,
                    })
                    continue

        if action == "light.turn_on" and not complex_target and eid and LIGHT_RE.match(eid):
            allowed_light = {"brightness_pct", "brightness", "color_temp_kelvin", "color_temp", "rgb_color", "transition", "entity_id"}
            if set(data.keys()) <= allowed_light:
                brightness = None
                if isinstance(data.get("brightness_pct"), (int, float)) and not isinstance(data.get("brightness_pct"), bool):
                    brightness = max(1, min(100, round(float(data["brightness_pct"]))))
                elif isinstance(data.get("brightness"), (int, float)) and not isinstance(data.get("brightness"), bool):
                    brightness = max(1, min(100, round(float(data["brightness"]) * 100 / 255)))
                kelvin = None
                if isinstance(data.get("color_temp_kelvin"), (int, float)) and not isinstance(data.get("color_temp_kelvin"), bool):
                    kelvin = max(1500, min(9000, round(float(data["color_temp_kelvin"]))))
                elif isinstance(data.get("color_temp"), (int, float)) and not isinstance(data.get("color_temp"), bool) and data["color_temp"] > 0:
                    kelvin = max(1500, min(9000, round(1_000_000 / float(data["color_temp"]))))
                rgb = None
                raw_rgb = data.get("rgb_color")
                if isinstance(raw_rgb, (list, tuple)) and len(raw_rgb) == 3 and all(
                    isinstance(c, (int, float)) and not isinstance(c, bool) and 0 <= c <= 255 for c in raw_rgb
                ):
                    rgb = [int(round(c)) for c in raw_rgb]
                tr = data.get("transition")
                tr_ok = tr is None or (isinstance(tr, (int, float)) and not isinstance(tr, bool) and 0 <= tr <= 60)
                if tr_ok and not (kelvin is not None and rgb is not None):
                    cmode = "kelvin" if kelvin is not None else ("rgb" if rgb is not None else "keep")
                    out.append({
                        "type": "light", "entity_id": eid, "state": "on",
                        "brightness": brightness, "color_mode": cmode, "kelvin": kelvin, "rgb": rgb,
                        "transition": float(tr) if tr is not None else None,
                    })
                    continue

        if action == "scene.turn_on" and not complex_target and eid and SCENE_RE.match(eid):
            if set(data.keys()) <= {"transition", "entity_id"}:
                tr = data.get("transition")
                if tr is None or (isinstance(tr, (int, float)) and not isinstance(tr, bool) and 0 <= tr <= 60):
                    out.append({
                        "type": "scene", "entity_id": eid,
                        "transition": float(tr) if tr is not None else None,
                    })
                    continue

        if action == "alexa_devices.send_text_command" and not complex_target and not eid:
            dev_id = data.get("device_id")
            cmd = data.get("text_command")
            if isinstance(dev_id, str) and DEVICE_RE.match(dev_id) and isinstance(cmd, str) and cmd.strip() and set(data.keys()) <= {"device_id", "text_command"}:
                out.append({"type": "alexa_command", "device_id": dev_id, "text_command": cmd.strip()})
                continue

        if action == "alexa_devices.send_info_skill" and not complex_target and not eid:
            dev_id = data.get("device_id")
            skill = data.get("info_skill")
            if isinstance(dev_id, str) and DEVICE_RE.match(dev_id) and isinstance(skill, str) and SKILL_RE.match(skill) and set(data.keys()) <= {"device_id", "info_skill"}:
                out.append({"type": "alexa_info", "device_id": dev_id, "info_skill": skill})
                continue

        svc_data = {k: v for k, v in data.items() if k != "entity_id"} if eid and "entity_id" in data and not target else data
        clean_target = {k: v for k, v in target.items() if k != "entity_id"} if target else None
        out.append({
            "type": "service",
            "action": action,
            "entity_id": eid,
            "target": clean_target or None,
            "data": svc_data,
        })
    return out


def compile_sequence(steps: list[RoutineStep]) -> list[dict[str, Any]]:
    """Compile validated editor step models into a Home Assistant script sequence."""
    out: list[dict[str, Any]] = []
    for s in steps:
        if isinstance(s, EchoSayStep):
            out.append({
                "action": "notify.send_message",
                "target": {"entity_id": s.entity_id},
                "data": {"message": s.message},
            })
        elif isinstance(s, LightStep):
            data: dict[str, Any] = {}
            if s.state == "off":
                if s.transition is not None:
                    data["transition"] = s.transition
                block: dict[str, Any] = {"action": "light.turn_off", "target": {"entity_id": s.entity_id}}
                if data:
                    block["data"] = data
                out.append(block)
            else:
                if s.brightness is not None:
                    data["brightness_pct"] = s.brightness
                if s.color_mode == "kelvin" and s.kelvin is not None:
                    data["color_temp_kelvin"] = s.kelvin
                elif s.color_mode == "rgb" and s.rgb is not None:
                    data["rgb_color"] = list(s.rgb)
                if s.transition is not None:
                    data["transition"] = s.transition
                block = {"action": "light.turn_on", "target": {"entity_id": s.entity_id}}
                if data:
                    block["data"] = data
                out.append(block)
        elif isinstance(s, SceneStep):
            block = {"action": "scene.turn_on", "target": {"entity_id": s.entity_id}}
            if s.transition is not None:
                block["data"] = {"transition": s.transition}
            out.append(block)
        elif isinstance(s, AlexaCommandStep):
            out.append({
                "action": "alexa_devices.send_text_command",
                "data": {"device_id": s.device_id, "text_command": s.text_command},
            })
        elif isinstance(s, AlexaInfoStep):
            out.append({
                "action": "alexa_devices.send_info_skill",
                "data": {"device_id": s.device_id, "info_skill": s.info_skill},
            })
        elif isinstance(s, DelayStep):
            out.append({"delay": {"seconds": s.seconds}})
        elif isinstance(s, ServiceStep):
            block = {"action": s.action}
            target = dict(s.target) if s.target else {}
            if s.entity_id and "entity_id" not in target:
                target["entity_id"] = s.entity_id
            if target:
                block["target"] = target
            if s.data:
                block["data"] = dict(s.data)
            out.append(block)
        elif isinstance(s, RawStep):
            out.append(copy.deepcopy(s.raw))
    return out


def _script_config(rid: str, payload: RoutinePayload, *, icon: str | None = None, description: str | None = None, mode: str | None = None) -> dict[str, Any]:
    return {
        "alias": payload.name,
        "description": description or f"The steps of {payload.name}. Managed from Citadel's Routines page.",
        "icon": icon or "mdi:clock-check-outline",
        "mode": mode or "single",
        "sequence": compile_sequence(payload.steps),
    }


def _automation_config(rid: str, payload: RoutinePayload, *, description: str | None = None, mode: str | None = None) -> dict[str, Any]:
    return {
        "id": rid,
        "alias": payload.name,
        "description": description or (
            f"Runs script.{rid} at input_datetime.{rid}_time on the days in input_text.{rid}_days (mon,tue,…). "
            f"If input_boolean.{rid}_skip is on, that one run is skipped and the skip clears itself. Set from Citadel's Routines page."
        ),
        "triggers": [{"trigger": "time", "at": f"input_datetime.{rid}_time"}],
        "conditions": [{
            "condition": "template",
            "value_template": f"{{{{ now().strftime('%a') | lower in states('input_text.{rid}_days').split(',') }}}}",
        }],
        "actions": [{
            "if": [{"condition": "state", "entity_id": f"input_boolean.{rid}_skip", "state": "on"}],
            "then": [{"action": "input_boolean.turn_off", "target": {"entity_id": f"input_boolean.{rid}_skip"}}],
            "else": [{"action": "script.turn_on", "target": {"entity_id": f"script.{rid}"}}],
        }],
        "mode": mode or "single",
    }


def _echo_fallback_from_states(states: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fallback Echo list from notify.*_(announce|speak) states when WebSocket registry access isn't available."""
    grouped: dict[str, dict[str, Any]] = {}
    for s in states:
        if not isinstance(s, dict):
            continue
        eid = str(s.get("entity_id") or "")
        m = NOTIFY_ECHO_RE.match(eid)
        if not m:
            continue
        kind = m.group(1)
        base = eid[len("notify."):-(len(kind) + 1)]
        attrs = s.get("attributes") or {}
        fname = str(attrs.get("friendly_name") or base.replace("_", " ").capitalize()).strip()
        label = re.sub(r"\s+(Announce|Speak)$", "", fname, flags=re.IGNORECASE).strip() or base.replace("_", " ").capitalize()
        row = grouped.setdefault(base, {
            "device_id": None,
            "name": label,
            "announce_entity": None,
            "speak_entity": None,
            "supports_commands": False,
        })
        row[f"{kind}_entity"] = eid
    return sorted(grouped.values(), key=lambda e: (e["name"].lower() == "everywhere", e["name"].lower()))


def _build_echos(dev_reg: list[Any], ent_reg: list[Any], states: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Join alexa_devices notify entities with device_registry; never exposes devices without a notify entity."""
    devices_by_id = {
        str(d["id"]): d for d in dev_reg
        if isinstance(d, dict) and d.get("id")
    }
    state_by_id = {str(s.get("entity_id") or ""): s for s in states if isinstance(s, dict)}
    by_dev: dict[str, dict[str, Any]] = {}
    for e in ent_reg:
        if not isinstance(e, dict) or e.get("platform") != "alexa_devices" or e.get("disabled_by"):
            continue
        eid = str(e.get("entity_id") or "")
        m = NOTIFY_ECHO_RE.match(eid)
        if not m:
            continue
        dev_id = str(e.get("device_id") or "").strip()
        if not dev_id:
            continue
        kind = m.group(1)
        dev = devices_by_id.get(dev_id) or {}
        st = state_by_id.get(eid) or {}
        fname = str((st.get("attributes") or {}).get("friendly_name") or "").strip()
        fallback_name = re.sub(r"\s+(Announce|Speak)$", "", fname, flags=re.IGNORECASE).strip()
        name = str(dev.get("name_by_user") or dev.get("name") or fallback_name or dev_id).strip()
        model = dev.get("model")
        row = by_dev.setdefault(dev_id, {
            "device_id": dev_id,
            "name": name,
            "announce_entity": None,
            "speak_entity": None,
            "supports_commands": False,
            "_model": model,
        })
        row[f"{kind}_entity"] = eid
    out: list[dict[str, Any]] = []
    for row in by_dev.values():
        model = row.pop("_model")
        row["supports_commands"] = bool(row["speak_entity"] and model != "Speaker Group")
        out.append(row)
    return sorted(out, key=lambda e: (e["name"].lower() == "everywhere", e["name"].lower()))


def _extract_info_skills(services: list[Any]) -> list[dict[str, str]]:
    options: list[str] = []
    for d in services or ():
        if not isinstance(d, dict) or d.get("domain") != "alexa_devices":
            continue
        fields = ((d.get("services") or {}).get("send_info_skill") or {}).get("fields") or {}
        sel = ((fields.get("info_skill") or {}).get("selector") or {}).get("select") or {}
        raw_opts = sel.get("options") or ()
        options = [str(o) for o in raw_opts if isinstance(o, str) and SKILL_RE.match(o)]
        break
    if not options:
        options = list(INFO_SKILL_LABELS.keys())
    return [{"id": s, "label": _skill_label(s)} for s in options]


def _build_lights_and_scenes(states: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    shaped, _, _ = controls.parse_states(states, controls.saved_order())
    lights: list[dict[str, Any]] = []
    seen_lights: set[str] = set()
    scenes: list[dict[str, Any]] = []
    seen_scenes: set[str] = set()

    for r in shaped["rooms"]:
        if r["entity_id"] not in seen_lights:
            seen_lights.add(r["entity_id"])
            lights.append({
                "entity_id": r["entity_id"],
                "name": r["name"],
                "is_group": bool(r["is_group"]),
                "room_name": r["name"] if r["is_group"] else None,
                "min_kelvin": r["min_kelvin"],
                "max_kelvin": r["max_kelvin"],
                "supports": r["supports"],
            })
        for child in r.get("lights") or ():
            if child["entity_id"] in seen_lights:
                continue
            seen_lights.add(child["entity_id"])
            lights.append({
                "entity_id": child["entity_id"],
                "name": child["name"],
                "is_group": False,
                "room_name": r["name"],
                "min_kelvin": child["min_kelvin"],
                "max_kelvin": child["max_kelvin"],
                "supports": child["supports"],
            })
        for sc in r.get("scenes") or ():
            if sc["entity_id"] in seen_scenes:
                continue
            seen_scenes.add(sc["entity_id"])
            scenes.append({
                "entity_id": sc["entity_id"],
                "name": f"{r['name']} — {sc['name']}",
                "room_name": r["name"],
                "scene_name": sc["name"],
            })

    for z in shaped.get("zones") or ():
        if z["entity_id"] not in seen_lights:
            seen_lights.add(z["entity_id"])
            lights.append({
                "entity_id": z["entity_id"],
                "name": z["name"],
                "is_group": True,
                "room_name": "Zones",
                "min_kelvin": controls.DEFAULT_MIN_K,
                "max_kelvin": controls.DEFAULT_MAX_K,
                "supports": z["supports"],
            })
        for sc in z.get("scenes") or ():
            if sc["entity_id"] in seen_scenes:
                continue
            seen_scenes.add(sc["entity_id"])
            scenes.append({
                "entity_id": sc["entity_id"],
                "name": f"{z['name']} — {sc['name']}",
                "room_name": z["name"],
                "scene_name": sc["name"],
            })

    return lights, scenes


async def view() -> dict[str, Any]:
    if not ha.token():
        return {"configured": False, "available": False, "routines": []}
    states = await ha.request("GET", "/api/states")
    return {"configured": True, "available": True, "routines": routines(states, ha._now())}


async def catalog() -> dict[str, Any]:
    """Read Echos, Hue lights/scenes, Alexa info skills, and whether Citadel's HA user is an admin."""
    if not ha.token():
        return {
            "configured": False, "available": False, "can_manage": False,
            "echos": [], "lights": [], "scenes": [], "info_skills": [],
        }
    states = await ha.request("GET", "/api/states")
    services = await ha.request("GET", "/api/services")
    lights, scenes = _build_lights_and_scenes(states)
    info_skills = _extract_info_skills(services)

    can_manage = False
    echos: list[dict[str, Any]]
    try:
        user, dev_reg, ent_reg = await ha.ws_commands([
            {"type": "auth/current_user"},
            {"type": "config/device_registry/list"},
            {"type": "config/entity_registry/list"},
        ])
        can_manage = bool((user or {}).get("is_admin"))
        echos = _build_echos(dev_reg or [], ent_reg or [], states)
    except ha.AdminRequired:
        can_manage = False
        echos = _echo_fallback_from_states(states)

    return {
        "configured": True,
        "available": True,
        "can_manage": can_manage,
        "echos": echos,
        "lights": lights,
        "scenes": scenes,
        "info_skills": info_skills,
    }


def _require_routine_state(states: list[dict[str, Any]], rid: str) -> tuple[dict[str, Any], dict[str, Any], str]:
    if not ROUTINE_ID.match(rid):
        raise LookupError("no such routine")
    found = {r["id"]: r for r in routines(states, ha._now())}.get(rid)
    if not found:
        raise LookupError("no such routine")
    by_id = {s.get("entity_id"): s for s in states if isinstance(s, dict)}
    auto_state = by_id.get(f"automation.{rid}") or {}
    auto_cfg_id = str((auto_state.get("attributes") or {}).get("id") or rid)
    return found, by_id, auto_cfg_id


async def detail(rid: str) -> dict[str, Any]:
    """Return one routine's metadata and parsed script steps for editing."""
    if not ROUTINE_ID.match(rid):
        raise LookupError("no such routine")
    states = await ha.request("GET", "/api/states")
    found, by_id, _ = _require_routine_state(states, rid)
    script_cfg = await ha.request("GET", f"/api/config/script/config/{rid}", allow_404=True)
    script_attrs = (by_id.get(f"script.{rid}") or {}).get("attributes") or {}
    return {
        **found,
        "icon": (script_cfg or {}).get("icon") or script_attrs.get("icon"),
        "steps": parse_sequence((script_cfg or {}).get("sequence") or []),
    }


async def _delete_helpers_for(rid: str) -> None:
    dt_list, txt_list, bool_list = await ha.ws_commands([
        {"type": "input_datetime/list"},
        {"type": "input_text/list"},
        {"type": "input_boolean/list"},
    ])
    cmds: list[dict[str, Any]] = []
    if any(isinstance(h, dict) and h.get("id") == f"{rid}_time" for h in (dt_list or ())):
        cmds.append({"type": "input_datetime/delete", "input_datetime_id": f"{rid}_time"})
    if any(isinstance(h, dict) and h.get("id") == f"{rid}_days" for h in (txt_list or ())):
        cmds.append({"type": "input_text/delete", "input_text_id": f"{rid}_days"})
    if any(isinstance(h, dict) and h.get("id") == f"{rid}_skip" for h in (bool_list or ())):
        cmds.append({"type": "input_boolean/delete", "input_boolean_id": f"{rid}_skip"})
    if cmds:
        await ha.ws_commands(cmds)


async def create(payload: RoutinePayload) -> dict[str, Any]:
    """Create a new routine (helpers, script, and automation) in Home Assistant."""
    rid = slugify_routine(payload.name)
    if not rid or not ROUTINE_ID.match(rid):
        raise ValueError("Routine name must include at least one letter or number")

    states = await ha.request("GET", "/api/states")
    existing = {s.get("entity_id") for s in states if isinstance(s, dict)}
    needed = {
        f"automation.{rid}",
        f"script.{rid}",
        f"input_datetime.{rid}_time",
        f"input_text.{rid}_days",
        f"input_boolean.{rid}_skip",
    }
    if existing & needed:
        raise ConflictError(f'A routine named "{payload.name}" already exists')

    created_helpers = False
    created_script = False
    created_auto = False
    try:
        await ha.ws_commands([
            {"type": "input_datetime/create", "name": f"{rid}_time", "has_date": False, "has_time": True, "icon": "mdi:clock-outline"},
            {"type": "input_text/create", "name": f"{rid}_days", "min": 0, "max": 40, "mode": "text", "icon": "mdi:calendar-week"},
            {"type": "input_boolean/create", "name": f"{rid}_skip", "icon": "mdi:debug-step-over"},
        ])
        created_helpers = True

        await ha.ws_commands([
            {"type": "input_datetime/update", "input_datetime_id": f"{rid}_time", "name": f"{payload.name} time", "has_date": False, "has_time": True, "icon": "mdi:clock-outline"},
            {"type": "input_text/update", "input_text_id": f"{rid}_days", "name": f"{payload.name} days", "min": 0, "max": 40, "mode": "text", "icon": "mdi:calendar-week"},
            {"type": "input_boolean/update", "input_boolean_id": f"{rid}_skip", "name": f"{payload.name} skip", "icon": "mdi:debug-step-over"},
        ])

        await ha.service("input_datetime", "set_datetime", {"entity_id": f"input_datetime.{rid}_time", "time": f"{payload.time}:00"})
        await ha.service("input_text", "set_value", {"entity_id": f"input_text.{rid}_days", "value": ",".join(payload.days)})
        await ha.service("input_boolean", "turn_off", {"entity_id": f"input_boolean.{rid}_skip"})

        await ha.request("POST", f"/api/config/script/config/{rid}", _script_config(rid, payload))
        created_script = True

        auto_cfg = _automation_config(rid, payload)
        if payload.name != rid:
            await ha.request("POST", f"/api/config/automation/config/{rid}", {**auto_cfg, "alias": rid})
            created_auto = True
        await ha.request("POST", f"/api/config/automation/config/{rid}", auto_cfg)
        created_auto = True

        if not payload.on:
            await ha.service("automation", "turn_off", {"entity_id": f"automation.{rid}"})
    except Exception:
        if created_auto:
            try:
                await ha.request("DELETE", f"/api/config/automation/config/{rid}", allow_404=True)
            except Exception:
                pass
        if created_script:
            try:
                await ha.request("DELETE", f"/api/config/script/config/{rid}", allow_404=True)
            except Exception:
                pass
        if created_helpers:
            try:
                await _delete_helpers_for(rid)
            except Exception:
                pass
        raise

    return {"ok": True, "id": rid}


async def update(rid: str, payload: RoutinePayload) -> dict[str, Any]:
    """Update an existing routine's name, schedule, enabled state, and script steps."""
    if not ROUTINE_ID.match(rid):
        raise LookupError("no such routine")
    states = await ha.request("GET", "/api/states")
    found, _, auto_cfg_id = _require_routine_state(states, rid)

    existing_script = await ha.request("GET", f"/api/config/script/config/{rid}", allow_404=True)
    existing_auto = await ha.request("GET", f"/api/config/automation/config/{auto_cfg_id}", allow_404=True)

    script_cfg = _script_config(
        rid,
        payload,
        icon=(existing_script or {}).get("icon"),
        description=(existing_script or {}).get("description"),
        mode=(existing_script or {}).get("mode"),
    )
    await ha.request("POST", f"/api/config/script/config/{rid}", script_cfg)

    if isinstance(existing_auto, dict) and existing_auto:
        auto_cfg = {**existing_auto, "id": auto_cfg_id, "alias": payload.name}
    else:
        auto_cfg = _automation_config(rid, payload)
        auto_cfg["id"] = auto_cfg_id
    await ha.request("POST", f"/api/config/automation/config/{auto_cfg_id}", auto_cfg)

    dt_list, txt_list, bool_list = await ha.ws_commands([
        {"type": "input_datetime/list"},
        {"type": "input_text/list"},
        {"type": "input_boolean/list"},
    ])
    upd_cmds: list[dict[str, Any]] = []
    if any(isinstance(h, dict) and h.get("id") == f"{rid}_time" for h in (dt_list or ())):
        upd_cmds.append({"type": "input_datetime/update", "input_datetime_id": f"{rid}_time", "name": f"{payload.name} time", "has_date": False, "has_time": True, "icon": "mdi:clock-outline"})
    if any(isinstance(h, dict) and h.get("id") == f"{rid}_days" for h in (txt_list or ())):
        upd_cmds.append({"type": "input_text/update", "input_text_id": f"{rid}_days", "name": f"{payload.name} days", "min": 0, "max": 40, "mode": "text", "icon": "mdi:calendar-week"})
    if any(isinstance(h, dict) and h.get("id") == f"{rid}_skip" for h in (bool_list or ())):
        upd_cmds.append({"type": "input_boolean/update", "input_boolean_id": f"{rid}_skip", "name": f"{payload.name} skip", "icon": "mdi:debug-step-over"})
    if upd_cmds:
        await ha.ws_commands(upd_cmds)

    await ha.service("input_datetime", "set_datetime", {"entity_id": f"input_datetime.{rid}_time", "time": f"{payload.time}:00"})
    if found["can_days"]:
        await ha.service("input_text", "set_value", {"entity_id": f"input_text.{rid}_days", "value": ",".join(payload.days)})
    if payload.on != found["on"]:
        await ha.service("automation", "turn_on" if payload.on else "turn_off", {"entity_id": f"automation.{rid}"})

    return {"ok": True, "id": rid}


async def delete(rid: str) -> dict[str, Any]:
    """Delete a routine's automation, script, and helpers from Home Assistant."""
    if not ROUTINE_ID.match(rid):
        raise LookupError("no such routine")
    states = await ha.request("GET", "/api/states")
    _, _, auto_cfg_id = _require_routine_state(states, rid)

    await ha.request("DELETE", f"/api/config/automation/config/{auto_cfg_id}", allow_404=True)
    await ha.request("DELETE", f"/api/config/script/config/{rid}", allow_404=True)
    await _delete_helpers_for(rid)
    return {"ok": True, "id": rid}


async def change(rid: str, ch: Change) -> None:
    """Apply one change to routine `rid`, which must exist (checked against Home Assistant first)."""
    what = ch.which()
    if not ROUTINE_ID.match(rid):
        raise LookupError("no such routine")
    states = await ha.request("GET", "/api/states")
    found = {r["id"]: r for r in routines(states, ha._now())}.get(rid)
    if not found:
        raise LookupError("no such routine")
    if what == "on":
        await ha.service("automation", "turn_on" if ch.on else "turn_off", {"entity_id": f"automation.{rid}"})
    elif what == "time":
        await ha.service("input_datetime", "set_datetime", {"entity_id": f"input_datetime.{rid}_time", "time": f"{ch.time}:00"})
    elif what == "days":
        if not found["can_days"]:
            raise LookupError("this routine has no days setting in Home Assistant")
        await ha.service("input_text", "set_value", {"entity_id": f"input_text.{rid}_days", "value": ",".join(d for d in DAYS if d in ch.days)})
    elif what == "skip":
        if not found["can_skip"]:
            raise LookupError("this routine has no skip setting in Home Assistant")
        await ha.service("input_boolean", "turn_on" if ch.skip else "turn_off", {"entity_id": f"input_boolean.{rid}_skip"})
    elif what == "run":
        if not found["can_run"]:
            raise LookupError("this routine has no script to run")
        await ha.service("script", "turn_on", {"entity_id": f"script.{rid}"})
