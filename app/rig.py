"""The Rig page (#rig, web/js/rig.js): unified PC fan cooling & RGB lighting control.

Talks to three localhost daemons so Citadel itself stays unprivileged and no two tools ever fight over USB or I2C:
  1. OpenLinkHub (http://127.0.0.1:27003) — Corsair iCUE LINK System Hub (case/radiator fans, AIO pump, fan RGB)
     and Corsair K100 keyboard (RGB, profiles, macros, control dial).
  2. CoolerControl (http://127.0.0.1:11987) — NVIDIA RTX 3080 Ti fan curves & manual overrides via NVML
     (works natively on Wayland) plus CPU/GPU temperature telemetry.
  3. OpenRGB SDK server (127.0.0.1:6742, app/openrgb.py) — ASUS B550-F motherboard, Gigabyte 3080 Ti RGB,
     Corsair Vengeance RGB PRO SL RAM, and Logitech G903 mouse.

All three daemons are queried in parallel with graceful degradation: if one daemon is restarting or unavailable,
the rest of the Rig page still works normally.

Saved preferences (last-chosen base RGB colour and brightness per zone, so OpenRGB brightness scaling keeps true
colour saturation) live in Citadel's widget_settings under key "rig".
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field, field_validator, model_validator

from . import config, cueprofile, db, openrgb, rig_fx

log = logging.getLogger("hub.rig")

SETTINGS_KEY = "rig"
TIMEOUT = 4.0
MANUAL_LINK_PROFILE = "Manual"
MIN_PUMP_DUTY = 50  # never let a stray slider drag stall the H100i AIO pump

# Unified presets map one button onto both OpenLinkHub (iCUE LINK) and CoolerControl (GPU).
PRESETS: list[dict[str, str]] = [
    {"id": "quiet", "label": "Quiet", "link_profile": "Quiet", "gpu_profile": "GPU Quiet"},
    {"id": "balanced", "label": "Balanced", "link_profile": "Normal", "gpu_profile": "GPU Balanced"},
    {"id": "performance", "label": "Performance", "link_profile": "Performance", "gpu_profile": "GPU Performance"},
]
PRESET_BY_ID = {p["id"]: p for p in PRESETS}

# Curated OpenLinkHub RGB modes surfaced cleanly in Citadel (full list stays editable in OpenLinkHub).
OLH_CURATED_MODES = ["static", "rainbow", "colorpulse", "colorshift", "wave", "cpu-temperature", "gpu-temperature", "liquid-temperature", "off"]


class Unavailable(RuntimeError):
    """Raised when a required hardware daemon is not reachable or rejects a request."""


class PresetIn(BaseModel):
    preset: Literal["quiet", "balanced", "performance"]


class LinkCoolingIn(BaseModel):
    """Switch an iCUE LINK channel (or all channels via channel_id=-1) to a profile or manual duty %."""

    channel_id: int = Field(-1, ge=-1, le=64)
    profile: str | None = Field(None, min_length=1, max_length=60)
    duty: int | None = Field(None, ge=0, le=100)

    @model_validator(mode="after")
    def _one_of(self) -> LinkCoolingIn:
        if (self.profile is None) == (self.duty is None):
            raise ValueError("send either profile or duty")
        return self


class GpuCoolingIn(BaseModel):
    """Switch a GPU fan channel (or 'all') to a CoolerControl profile UID or manual fixed duty %."""

    channel: str = Field("all", min_length=1, max_length=32)
    profile_uid: str | None = Field(None, min_length=1, max_length=80)
    duty: int | None = Field(None, ge=0, le=100)

    @model_validator(mode="after")
    def _one_of(self) -> GpuCoolingIn:
        if (self.profile_uid is None) == (self.duty is None):
            raise ValueError("send either profile_uid or duty")
        return self


class RgbIn(BaseModel):
    """Unified RGB command targeting 'all' or one specific zone id (olh:<serial> or orgb:<kind>)."""

    target: str = Field("all", min_length=1, max_length=80)
    on: bool | None = None
    rgb: list[int] | None = None
    brightness: int | None = Field(None, ge=0, le=100)
    mode: str | None = Field(None, min_length=1, max_length=48)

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
    def _has_action(self) -> RgbIn:
        if self.on is None and self.rgb is None and self.brightness is None and self.mode is None:
            raise ValueError("send at least one of on, rgb, brightness or mode")
        return self


class KeyboardProfileIn(BaseModel):
    profile: str = Field(min_length=1, max_length=60)


ProfileKind = Literal["lighting", "cooling"]


class RigProfileCreateIn(BaseModel):
    kind: ProfileKind
    name: str = Field(min_length=1, max_length=40)

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("profile name cannot be empty")
        return s


class RigProfileUpdateIn(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=40)

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = v.strip()
        if not s:
            raise ValueError("profile name cannot be empty")
        return s


class FxCommandIn(BaseModel):
    action: Literal["stop", "params"] = "params"
    speed: float | None = Field(None, ge=0.2, le=3.0)
    brightness: int | None = Field(None, ge=0, le=100)
    reactive: bool | None = None


MAX_PROFILES = 20
PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")

# Default Rig lighting profile fallback order per Citadel theme family (remembered per family when Mike picks another).
THEME_LIGHTING_DEFAULTS: dict[str, tuple[str, ...]] = {
    "citadel": ("citadel-obsidian", "citadel-aether"),
    "lcars": ("lcars-starfield", "lcars-subspace", "void"),
    "borg": ("borg-alcove", "borg-unimatrix", "borg-assimilation"),
}


def _family_for_lighting_profile(pid: str, name: str = "") -> str | None:
    low_id = pid.lower()
    low_name = name.lower()
    for fam in ("citadel", "lcars", "borg"):
        if low_id == fam or low_id.startswith(f"{fam}-") or low_name.startswith(f"{fam}:") or low_name == fam:
            return fam
    if low_id == "void" or low_name == "void":
        return "lcars"
    return None


def resolve_theme_lighting_profile(family: str) -> str | None:
    """Pick the best available Rig lighting profile for a Citadel theme family ('citadel' | 'lcars' | 'borg')."""
    fam = family.strip().lower()
    if fam not in THEME_LIGHTING_DEFAULTS:
        return None
    prefs = _prefs()
    _ensure_builtin_lighting_profiles(prefs)
    profiles = [p for p in (prefs.get("lighting_profiles") or []) if isinstance(p, dict) and p.get("id")]
    avail = {str(p["id"]) for p in profiles}
    saved = prefs.get("theme_lighting")
    if isinstance(saved, dict) and saved.get(fam) in avail:
        return str(saved[fam])
    for cand in THEME_LIGHTING_DEFAULTS[fam]:
        if cand in avail:
            return cand
    for p in profiles:
        pid = str(p["id"])
        if _family_for_lighting_profile(pid, str(p.get("name") or "")) == fam:
            return pid
    return None


async def sync_theme_lighting(
    rig_state: RigState, family: str, *, fx: rig_fx.RigFxEngine | None = None
) -> str | None:
    """Apply the matching Rig lighting profile for a Citadel theme family. Returns the applied profile id or None."""
    pid = resolve_theme_lighting_profile(family)
    if not pid:
        return None
    await apply_profile(rig_state, "lighting", pid, fx=fx)
    return pid

# Built-in Citadel theme lighting scenes (seeded once into lighting_profiles; deleting one stays deleted).
BUILTIN_LIGHTING_THEMES: list[dict[str, Any]] = [
    {
        "id": "borg-unimatrix",
        "name": "Borg: Unimatrix",
        "lighting": {
            "master_rgb": [46, 232, 108],
            "master_brightness": 100,
            "gradient": [[4, 28, 13], [13, 74, 34], [46, 232, 108], [216, 163, 40]],
            "speed": 1.0,
            "layers": [
                {"type": "solid", "target": "all", "blend": "alpha", "opacity": 1.0, "color": [4, 28, 13]},
                {"type": "gradient", "target": "all", "blend": "alpha", "opacity": 0.72, "speed": 0.45, "direction": 1, "spread": 0.85,
                 "stops": [[3, 24, 10], [13, 82, 36], [24, 152, 68], [16, 78, 74], [6, 36, 18]]},
                {"type": "matrix", "target": "all", "blend": "add", "opacity": 0.78, "speed": 0.9, "spread": 1.1, "density": 0.30,
                 "color": [46, 232, 108], "color2": [94, 255, 145]},
                {"type": "wave", "target": "fans", "blend": "add", "opacity": 0.65, "speed": 0.85, "direction": 1, "width": 0.24, "spread": 1.0,
                 "color": [0, 235, 78], "color2": [94, 255, 145]},
                {"type": "streak", "target": "all", "blend": "add", "opacity": 0.92, "speed": 1.15, "direction": 1, "width": 0.20, "density": 0.14,
                 "color": [255, 210, 84], "color2": [216, 163, 40]},
                {"type": "rain", "target": "keyboard", "blend": "add", "opacity": 0.82, "speed": 1.0, "density": 0.20, "tail": 0.16,
                 "color": [134, 247, 169], "color2": [46, 232, 108]},
                {"type": "gradient", "target": "gpu", "blend": "alpha", "opacity": 1.0, "speed": 0.05, "direction": 1, "spread": 0.85,
                 "stops": [[13, 74, 34], [46, 232, 108], [94, 255, 145], [46, 232, 108], [216, 163, 40]]},
            ],
        },
    },
    {
        "id": "borg-alcove",
        "name": "Borg: Alcove",
        "builtin_rev": 2,
        "lighting": {
            "master_rgb": [46, 232, 108],
            "master_brightness": 100,
            "gradient": [[4, 28, 13], [13, 74, 34], [46, 232, 108], [216, 163, 40]],
            "speed": 1.0,
            "layers": [
                {"type": "solid", "target": "all", "blend": "alpha", "opacity": 1.0, "color": [4, 28, 13]},
                {"type": "gradient", "target": "all", "blend": "alpha", "opacity": 0.78, "speed": 0.28, "direction": 1, "spread": 0.8,
                 "stops": [[4, 28, 13], [13, 82, 36], [26, 148, 68], [16, 76, 70], [6, 36, 18]]},
                {"type": "matrix", "target": "fans", "blend": "add", "opacity": 0.72, "speed": 0.60, "spread": 1.05, "density": 0.26,
                 "color": [46, 232, 108], "color2": [94, 255, 145]},
                {"type": "wave", "target": "fans", "blend": "add", "opacity": 0.62, "speed": 0.65, "direction": 1, "width": 0.28, "spread": 1.0,
                 "color": [0, 235, 78], "color2": [94, 255, 145]},
                {"type": "streak", "target": "fans", "blend": "add", "opacity": 0.88, "speed": 0.95, "direction": 1, "width": 0.22, "density": 0.14,
                 "color": [255, 210, 84], "color2": [216, 163, 40]},
                {"type": "wave", "target": "ram", "blend": "add", "opacity": 0.65, "speed": 0.45, "direction": 1, "width": 0.40, "spread": 0.9,
                 "color": [46, 232, 108], "color2": [216, 163, 40]},
                {"type": "wave", "target": "keyboard", "blend": "add", "opacity": 0.40, "speed": 0.24, "direction": 1, "width": 0.52, "spread": 0.75,
                 "color": [46, 232, 108], "color2": [216, 163, 40]},
                {"type": "rain", "target": "keyboard", "blend": "add", "opacity": 0.26, "speed": 0.40, "density": 0.02, "tail": 1.3,
                 "color": [134, 247, 169], "color2": [46, 232, 108]},
                {"type": "keypress", "target": "keyboard", "blend": "add", "opacity": 0.85, "tail": 0.50,
                 "color": [255, 215, 95], "color2": [216, 163, 40]},
                {"type": "keyripple", "target": "keyboard", "blend": "add", "opacity": 0.40, "speed": 0.72, "width": 0.45, "tail": 0.46,
                 "color": [94, 255, 145], "color2": [46, 232, 108]},
                {"type": "gradient", "target": "gpu", "blend": "alpha", "opacity": 1.0, "speed": 0.05, "direction": 1, "spread": 0.85,
                 "stops": [[13, 74, 34], [46, 232, 108], [94, 255, 145], [46, 232, 108], [216, 163, 40]]},
            ],
        },
    },
    {
        "id": "borg-assimilation",
        "name": "Borg: Assimilation",
        "lighting": {
            "master_rgb": [0, 255, 68],
            "master_brightness": 100,
            "gradient": [[2, 16, 6], [0, 255, 68], [134, 255, 160], [255, 20, 36]],
            "speed": 1.0,
            "layers": [
                {"type": "solid", "target": "all", "blend": "alpha", "opacity": 1.0, "color": [2, 16, 6]},
                {"type": "surge", "target": "all", "blend": "add", "opacity": 0.92, "speed": 0.95, "direction": 1, "width": 0.34, "spread": 0.9,
                 "color": [94, 255, 130], "color2": [0, 220, 58]},
                {"type": "wave", "target": "fans", "blend": "add", "opacity": 0.72, "speed": 1.35, "direction": -1, "width": 0.18, "spread": 1.0,
                 "color": [0, 255, 68], "color2": [140, 255, 80]},
                {"type": "streak", "target": "all", "blend": "add", "opacity": 0.95, "speed": 1.65, "direction": 1, "width": 0.18, "density": 0.34,
                 "color": [180, 255, 200], "color2": [0, 230, 95]},
                {"type": "visor", "target": "keyboard", "blend": "add", "opacity": 1.0, "speed": 0.9, "width": 0.14,
                 "color": [255, 20, 36]},
                {"type": "rain", "target": "fans", "blend": "add", "opacity": 0.95, "speed": 1.1, "density": 0.09, "tail": 0.14,
                 "color": [255, 24, 42], "color2": [175, 0, 18]},
                {"type": "gradient", "target": "gpu", "blend": "alpha", "opacity": 1.0, "speed": 0.05, "direction": 1, "spread": 0.82,
                 "stops": [[0, 180, 48], [0, 255, 68], [94, 255, 145], [0, 230, 60], [255, 20, 36]]},
            ],
        },
    },
    {
        "id": "lcars-starfield",
        "name": "LCARS: Starfield",
        "lighting": {
            "master_rgb": [167, 139, 250],
            "master_brightness": 100,
            "gradient": [[94, 82, 255], [151, 0, 255], [226, 0, 255], [240, 225, 255], [242, 180, 90]],
            "speed": 1.0,
            "layers": [
                {"type": "solid", "target": "all", "blend": "alpha", "opacity": 1.0, "color": [16, 8, 38]},
                {"type": "gradient", "target": "all", "blend": "alpha", "opacity": 0.78, "speed": 0.42, "direction": 1, "spread": 0.95,
                 "stops": [[128, 18, 245], [226, 0, 255], [94, 82, 255], [196, 181, 253], [151, 0, 255]]},
                {"type": "wave", "target": "fans", "blend": "add", "opacity": 0.48, "speed": 0.55, "direction": -1, "width": 0.34, "spread": 1.0,
                 "color": [167, 139, 250], "color2": [226, 0, 255]},
                {"type": "rain", "target": "fans", "blend": "add", "opacity": 0.72, "speed": 0.65, "density": 0.14, "tail": 0.95,
                 "color": [245, 232, 255], "color2": [167, 139, 250]},
                {"type": "streak", "target": "fans", "blend": "add", "opacity": 0.62, "speed": 0.95, "direction": 1, "width": 0.24, "density": 0.10,
                 "color": [245, 232, 255], "color2": [151, 0, 255]},
                {"type": "wave", "target": "ram", "blend": "add", "opacity": 0.50, "speed": 0.38, "direction": 1, "width": 0.45, "spread": 0.85,
                 "color": [196, 181, 253], "color2": [94, 82, 255]},
                {"type": "rain", "target": "keyboard", "blend": "add", "opacity": 0.38, "speed": 0.45, "density": 0.035, "tail": 1.25,
                 "color": [245, 232, 255], "color2": [196, 181, 253]},
                {"type": "keypress", "target": "keyboard", "blend": "add", "opacity": 0.88, "tail": 0.48,
                 "color": [255, 210, 115], "color2": [242, 165, 60]},
                {"type": "keyripple", "target": "keyboard", "blend": "add", "opacity": 0.34, "speed": 0.68, "width": 0.42, "tail": 0.42,
                 "color": [240, 225, 255], "color2": [167, 139, 250]},
                {"type": "gradient", "target": "gpu", "blend": "alpha", "opacity": 1.0, "speed": 0.05, "direction": 1, "spread": 0.88,
                 "stops": [[94, 82, 255], [151, 0, 255], [226, 0, 255], [240, 225, 255], [133, 119, 224]]},
            ],
        },
    },
    {
        "id": "lcars-subspace",
        "name": "LCARS: Subspace",
        "lighting": {
            "master_rgb": [226, 0, 255],
            "master_brightness": 100,
            "gradient": [[151, 0, 255], [226, 0, 255], [108, 92, 231], [240, 225, 255], [111, 134, 214]],
            "speed": 1.0,
            "layers": [
                {"type": "solid", "target": "all", "blend": "alpha", "opacity": 1.0, "color": [14, 6, 32]},
                {"type": "gradient", "target": "all", "blend": "alpha", "opacity": 0.74, "speed": 0.58, "direction": 1, "spread": 0.90,
                 "stops": [[151, 0, 255], [226, 0, 255], [108, 92, 231], [211, 164, 234], [94, 82, 255]]},
                {"type": "surge", "target": "fans", "blend": "add", "opacity": 0.58, "speed": 0.62, "direction": 1, "width": 0.34, "spread": 0.95,
                 "color": [226, 0, 255], "color2": [108, 92, 231]},
                {"type": "matrix", "target": "fans", "blend": "add", "opacity": 0.42, "speed": 0.55, "spread": 1.0, "density": 0.16,
                 "color": [196, 181, 253], "color2": [111, 134, 214]},
                {"type": "rain", "target": "fans", "blend": "add", "opacity": 0.68, "speed": 0.80, "density": 0.12, "tail": 0.70,
                 "color": [245, 232, 255], "color2": [242, 180, 90]},
                {"type": "streak", "target": "fans", "blend": "add", "opacity": 0.65, "speed": 1.15, "direction": -1, "width": 0.22, "density": 0.12,
                 "color": [245, 232, 255], "color2": [226, 0, 255]},
                {"type": "wave", "target": "ram", "blend": "add", "opacity": 0.55, "speed": 0.50, "direction": -1, "width": 0.36, "spread": 0.95,
                 "color": [226, 0, 255], "color2": [133, 119, 224]},
                {"type": "visor", "target": "keyboard", "blend": "add", "opacity": 0.24, "speed": 0.48, "width": 0.34,
                 "color": [226, 0, 255]},
                {"type": "rain", "target": "keyboard", "blend": "add", "opacity": 0.30, "speed": 0.52, "density": 0.025, "tail": 1.10,
                 "color": [245, 232, 255], "color2": [167, 139, 250]},
                {"type": "keypress", "target": "keyboard", "blend": "add", "opacity": 0.92, "tail": 0.44,
                 "color": [255, 250, 255], "color2": [196, 181, 253]},
                {"type": "keyripple", "target": "keyboard", "blend": "add", "opacity": 0.44, "speed": 0.82, "width": 0.36, "tail": 0.48,
                 "color": [235, 70, 255], "color2": [108, 92, 231]},
                {"type": "gradient", "target": "gpu", "blend": "alpha", "opacity": 1.0, "speed": 0.05, "direction": 1, "spread": 0.85,
                 "stops": [[108, 92, 231], [226, 0, 255], [240, 225, 255], [151, 0, 255], [242, 180, 90]]},
            ],
        },
    },
    {
        "id": "citadel-obsidian",
        "name": "Citadel: Obsidian",
        "lighting": {
            "master_rgb": [139, 92, 246],
            "master_brightness": 100,
            "gradient": [[22, 12, 48], [76, 29, 149], [139, 92, 246], [103, 232, 249], [230, 233, 238]],
            "speed": 1.0,
            "layers": [
                {"type": "solid", "target": "all", "blend": "alpha", "opacity": 1.0, "color": [10, 6, 22]},
                {"type": "gradient", "target": "all", "blend": "alpha", "opacity": 0.82, "speed": 0.34, "direction": 1, "spread": 0.90,
                 "stops": [[22, 12, 48], [76, 29, 149], [139, 92, 246], [36, 48, 86], [28, 16, 62]]},
                {"type": "wave", "target": "fans", "blend": "add", "opacity": 0.58, "speed": 0.48, "direction": 1, "width": 0.30, "spread": 1.0,
                 "color": [168, 85, 247], "color2": [76, 29, 149]},
                {"type": "streak", "target": "fans", "blend": "add", "opacity": 0.86, "speed": 1.05, "direction": -1, "width": 0.22, "density": 0.14,
                 "color": [103, 232, 249], "color2": [42, 145, 215]},
                {"type": "rain", "target": "fans", "blend": "add", "opacity": 0.62, "speed": 0.58, "density": 0.10, "tail": 0.95,
                 "color": [230, 233, 238], "color2": [139, 92, 246]},
                {"type": "wave", "target": "ram", "blend": "add", "opacity": 0.60, "speed": 0.42, "direction": 1, "width": 0.38, "spread": 0.90,
                 "color": [139, 92, 246], "color2": [103, 232, 249]},
                {"type": "wave", "target": "keyboard", "blend": "add", "opacity": 0.26, "speed": 0.22, "direction": 1, "width": 0.55, "spread": 0.80,
                 "color": [139, 92, 246], "color2": [76, 29, 149]},
                {"type": "rain", "target": "keyboard", "blend": "add", "opacity": 0.28, "speed": 0.38, "density": 0.022, "tail": 1.35,
                 "color": [230, 233, 238], "color2": [196, 181, 253]},
                {"type": "keypress", "target": "keyboard", "blend": "add", "opacity": 0.94, "tail": 0.46,
                 "color": [140, 245, 255], "color2": [65, 200, 245]},
                {"type": "keyripple", "target": "keyboard", "blend": "add", "opacity": 0.42, "speed": 0.78, "width": 0.38, "tail": 0.46,
                 "color": [192, 132, 252], "color2": [103, 232, 249]},
                {"type": "gradient", "target": "gpu", "blend": "alpha", "opacity": 1.0, "speed": 0.05, "direction": 1, "spread": 0.85,
                 "stops": [[42, 18, 92], [139, 92, 246], [192, 132, 252], [103, 232, 249], [76, 29, 149]]},
            ],
        },
    },
    {
        "id": "citadel-aether",
        "name": "Citadel: Aether",
        "lighting": {
            "master_rgb": [103, 232, 249],
            "master_brightness": 100,
            "gradient": [[76, 29, 149], [139, 92, 246], [103, 232, 249], [230, 233, 238], [192, 132, 252]],
            "speed": 1.0,
            "layers": [
                {"type": "solid", "target": "all", "blend": "alpha", "opacity": 1.0, "color": [8, 12, 26]},
                {"type": "gradient", "target": "all", "blend": "alpha", "opacity": 0.78, "speed": 0.48, "direction": 1, "spread": 0.95,
                 "stops": [[76, 29, 149], [139, 92, 246], [56, 189, 248], [192, 132, 252], [28, 72, 128]]},
                {"type": "surge", "target": "fans", "blend": "add", "opacity": 0.62, "speed": 0.56, "direction": 1, "width": 0.36, "spread": 0.95,
                 "color": [103, 232, 249], "color2": [139, 92, 246]},
                {"type": "matrix", "target": "fans", "blend": "add", "opacity": 0.38, "speed": 0.48, "spread": 1.05, "density": 0.16,
                 "color": [230, 233, 238], "color2": [168, 85, 247]},
                {"type": "rain", "target": "fans", "blend": "add", "opacity": 0.74, "speed": 0.72, "density": 0.14, "tail": 0.80,
                 "color": [235, 248, 255], "color2": [103, 232, 249]},
                {"type": "streak", "target": "fans", "blend": "add", "opacity": 0.72, "speed": 1.10, "direction": -1, "width": 0.24, "density": 0.12,
                 "color": [230, 233, 238], "color2": [192, 132, 252]},
                {"type": "wave", "target": "ram", "blend": "add", "opacity": 0.58, "speed": 0.46, "direction": -1, "width": 0.34, "spread": 1.0,
                 "color": [103, 232, 249], "color2": [168, 85, 247]},
                {"type": "wave", "target": "keyboard", "blend": "add", "opacity": 0.30, "speed": 0.28, "direction": -1, "width": 0.48, "spread": 0.85,
                 "color": [56, 189, 248], "color2": [139, 92, 246]},
                {"type": "rain", "target": "keyboard", "blend": "add", "opacity": 0.34, "speed": 0.44, "density": 0.03, "tail": 1.15,
                 "color": [235, 248, 255], "color2": [103, 232, 249]},
                {"type": "keypress", "target": "keyboard", "blend": "add", "opacity": 0.95, "tail": 0.45,
                 "color": [245, 248, 255], "color2": [192, 132, 252]},
                {"type": "keyripple", "target": "keyboard", "blend": "add", "opacity": 0.48, "speed": 0.86, "width": 0.34, "tail": 0.50,
                 "color": [103, 232, 249], "color2": [56, 189, 248]},
                {"type": "gradient", "target": "gpu", "blend": "alpha", "opacity": 1.0, "speed": 0.05, "direction": 1, "spread": 0.85,
                 "stops": [[76, 29, 149], [103, 232, 249], [230, 233, 238], [168, 85, 247], [56, 189, 248]]},
            ],
        },
    },
]


class RigState:
    """Per-lifespan cache of discovered daemon IDs, shared HTTP client, and slow metadata (lives on app.state.rig)."""

    META_TTL = 60.0  # seconds to cache static/large metadata (600 KB K100 keymap, 140 KB RGB catalog, OpenRGB list)

    def __init__(self) -> None:
        self.hub_serial: str | None = None
        self.k100_serial: str | None = None
        self.gpu_uid: str | None = None
        self.gpu_channels: list[str] = []
        self.gpu_profiles: dict[str, str] = {}   # name -> uid
        self.aio_channels: set[int] = set()
        self.orgb_zones: dict[str, list[int]] = {}  # zone_id -> controller indices
        self.lock = asyncio.Lock()
        self.olh_lock = asyncio.Lock()  # OpenLinkHub's Go handlers aren't safe for concurrent writes (map panic)
        self._http: httpx.AsyncClient | None = None
        self._cc_tok: str | None = None
        self._cc_tok_mtime: float = -1.0
        # Cached slow-changing payloads to keep 5 s telemetry polls lightweight
        self._olh_meta_at: float = 0.0
        self._olh_meta: dict[str, Any] = {}
        self._cc_meta_at: float = 0.0
        self._cc_meta: dict[str, Any] = {}
        self._orgb_at: float = 0.0
        self._orgb_devs: list[openrgb.OpenRGBDevice] | None = None

    def http(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(timeout=TIMEOUT)
        return self._http

    async def close(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
        self._http = None

    def invalidate_cache(self, *, olh: bool = False, cc: bool = False, orgb: bool = False) -> None:
        if olh:
            self._olh_meta_at = 0.0
            self._olh_meta = {}
        if cc:
            self._cc_meta_at = 0.0
            self._cc_meta = {}
        if orgb:
            self._orgb_at = 0.0
            self._orgb_devs = None

    def cc_token(self) -> str | None:
        try:
            st = config.COOLERCONTROL_TOKEN_FILE.stat()
            if st.st_mtime != self._cc_tok_mtime:
                self._cc_tok = config.COOLERCONTROL_TOKEN_FILE.read_text().strip() or None
                self._cc_tok_mtime = st.st_mtime
            return self._cc_tok
        except OSError:
            self._cc_tok = None
            self._cc_tok_mtime = -1.0
            return None


def _prefs() -> dict[str, Any]:
    raw = db.get_settings(SETTINGS_KEY, {})
    return raw if isinstance(raw, dict) else {}


def _save_prefs(prefs: dict[str, Any]) -> None:
    db.put_settings(SETTINGS_KEY, prefs)


def _profile_keys(kind: ProfileKind) -> tuple[str, str, str]:
    if kind == "lighting":
        return ("lighting_profiles", "active_lighting_profile", "lighting_profile_dirty")
    return ("cooling_profiles", "active_cooling_profile", "cooling_profile_dirty")


def _mark_profile_dirty(kind: ProfileKind) -> None:
    prefs = _prefs()
    _, active_k, dirty_k = _profile_keys(kind)
    if prefs.get(active_k) and not prefs.get(dirty_k):
        prefs[dirty_k] = True
        _save_prefs(prefs)


def _slug_profile(name: str, existing: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")[:36] or "profile"
    cand = base
    n = 2
    while cand in existing:
        cand = f"{base}-{n}"
        n += 1
    return cand


def _cooling_summary(prof: dict[str, Any]) -> str:
    cooling = prof.get("cooling") or {}
    preset = cooling.get("active_preset")
    if preset:
        return str(preset).capitalize()
    return "Custom"


def _lighting_summary(prof: dict[str, Any]) -> str:
    lighting = prof.get("lighting") or {}
    layers = lighting.get("layers")
    if isinstance(layers, list) and layers:
        types = []
        for L in layers:
            t = str(L.get("type") or "").capitalize()
            if t and t not in types:
                types.append(t)
        return f"{len(layers)} layers · {' + '.join(types[:3])}"
    zones = lighting.get("zones") or []
    on_zones = [z for z in zones if z.get("on")]
    if not zones:
        return "Saved"
    if not on_zones:
        return "All off"
    modes = {str(z.get("mode") or "").lower() for z in on_zones}
    if len(on_zones) == len(zones) and modes <= {"static", "direct"}:
        return f"Static · {int(lighting.get('master_brightness', 100))}%"
    if len(modes) == 1:
        return f"{next(iter(modes)).replace('-', ' ').title()} · {len(on_zones)}/{len(zones)}"
    return f"{len(on_zones)}/{len(zones)} on"


def _ensure_builtin_lighting_profiles(prefs: dict[str, Any]) -> None:
    """Seed any new built-in Citadel theme lighting profiles once without resurrecting deleted ones."""
    seeded = set(prefs.get("seeded_builtins") or []) if isinstance(prefs.get("seeded_builtins"), list) else set()
    profiles = prefs.get("lighting_profiles") if isinstance(prefs.get("lighting_profiles"), list) else []
    by_id = {p.get("id"): p for p in profiles if isinstance(p, dict) and p.get("id")}
    changed = False
    now_ts = int(time.time())
    for theme in BUILTIN_LIGHTING_THEMES:
        tid = theme["id"]
        rev = int(theme.get("builtin_rev", 1))
        if tid in seeded:
            existing = by_id.get(tid)
            if existing is not None and int(existing.get("builtin_rev", 1)) < rev:
                existing["lighting"] = json.loads(json.dumps(theme["lighting"]))
                existing["builtin_rev"] = rev
                existing["updated_at"] = now_ts
                changed = True
            continue
        if tid not in by_id and len(profiles) < MAX_PROFILES:
            entry = json.loads(json.dumps(theme))
            entry["updated_at"] = now_ts
            profiles.append(entry)
            by_id[tid] = entry
        seeded.add(tid)
        changed = True
    if changed:
        prefs["lighting_profiles"] = profiles
        prefs["seeded_builtins"] = sorted(seeded)
        _save_prefs(prefs)


def _list_saved_profiles(prefs: dict[str, Any], kind: ProfileKind) -> list[dict[str, Any]]:
    if kind == "lighting":
        _ensure_builtin_lighting_profiles(prefs)
    list_k, _, _ = _profile_keys(kind)
    raw = prefs.get(list_k)
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for p in raw:
        if not isinstance(p, dict) or not p.get("id") or not p.get("name"):
            continue
        item: dict[str, Any] = {
            "id": str(p["id"]),
            "name": str(p["name"]),
            "updated_at": int(p.get("updated_at") or 0),
            "summary": _lighting_summary(p) if kind == "lighting" else _cooling_summary(p),
        }
        if kind == "lighting":
            lighting = p.get("lighting") or {}
            layers = lighting.get("layers")
            is_layered = isinstance(layers, list) and len(layers) > 0
            zones = lighting.get("zones") or []
            any_on = is_layered or any(z.get("on") for z in zones)
            rgb = lighting.get("master_rgb") if isinstance(lighting.get("master_rgb"), list) and len(lighting["master_rgb"]) == 3 else None
            grad = lighting.get("gradient") if isinstance(lighting.get("gradient"), list) and len(lighting["gradient"]) >= 2 else None
            item["rgb"] = rgb if any_on else None
            item["gradient"] = grad if any_on else None
            item["layered"] = is_layered
        out.append(item)
    return out


def _srgb_to_led(rgb: list[int], brightness: int = 100) -> tuple[int, int, int]:
    """Convert sRGB (0..255) to linear PWM LED values (gamma 2.2) scaled by brightness %.

    PC RGB LEDs (Corsair iCUE LINK, K100, RAM, GPU, Aura) drive diodes linearly, so raw sRGB
    minor channels (e.g. G=62 in a screen magenta) look ~50% bright and wash colours out toward white.
    """
    pct = max(0, min(100, brightness)) / 100.0
    out = []
    for c in rgb:
        lin = (max(0, min(255, int(c))) / 255.0) ** 2.2
        out.append(round(lin * pct * 255))
    return (out[0], out[1], out[2])


def _led_to_srgb(rgb: list[int]) -> list[int]:
    """Approximate inverse of _srgb_to_led so UI pickers display the perceptual colour."""
    return [round(((max(0, min(255, int(c))) / 255.0) ** (1.0 / 2.2)) * 255) for c in rgb]


def _cc_token() -> str | None:
    try:
        tok = config.COOLERCONTROL_TOKEN_FILE.read_text().strip()
        return tok or None
    except OSError:
        return None


def _cc_headers() -> dict[str, str]:
    tok = _cc_token()
    return {"Authorization": f"Bearer {tok}"} if tok else {}


# ---- Low-level daemon helpers --------------------------------------------------------------------------------

async def _olh_request(
    method: str,
    path: str,
    *,
    json_body: Any = None,
    form_body: dict[str, str] | None = None,
    rig_state: RigState | None = None,
) -> dict[str, Any]:
    if not config.OPENLINKHUB_URL:
        raise Unavailable("OpenLinkHub is disabled")
    url = f"{config.OPENLINKHUB_URL}{path}"
    try:
        if rig_state is not None:
            client = rig_state.http()
            if form_body is not None:
                resp = await client.request(method, url, data=form_body)
            elif json_body is not None:
                resp = await client.request(method, url, json=json_body)
            else:
                resp = await client.request(method, url)
        else:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                if form_body is not None:
                    resp = await client.request(method, url, data=form_body)
                elif json_body is not None:
                    resp = await client.request(method, url, json=json_body)
                else:
                    resp = await client.request(method, url)
    except httpx.HTTPError as exc:
        raise Unavailable(f"OpenLinkHub isn't answering ({exc})") from exc
    if resp.status_code >= 400:
        raise Unavailable(f"OpenLinkHub returned HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError as exc:
        raise Unavailable("OpenLinkHub returned invalid JSON") from exc


async def _cc_request(
    method: str,
    path: str,
    *,
    json_body: Any = None,
    rig_state: RigState | None = None,
) -> Any:
    if not config.COOLERCONTROL_URL:
        raise Unavailable("CoolerControl is disabled")
    tok = rig_state.cc_token() if rig_state is not None else _cc_token()
    if not tok:
        raise Unavailable("CoolerControl token is not set up")
    headers = {"Authorization": f"Bearer {tok}"}
    url = f"{config.COOLERCONTROL_URL}{path}"
    try:
        if rig_state is not None:
            resp = await rig_state.http().request(method, url, headers=headers, json=json_body)
        else:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.request(method, url, headers=headers, json=json_body)
    except httpx.HTTPError as exc:
        raise Unavailable(f"CoolerControl isn't answering ({exc})") from exc
    if resp.status_code == 401:
        raise Unavailable("CoolerControl rejected the API token")
    if resp.status_code >= 400:
        raise Unavailable(f"CoolerControl returned HTTP {resp.status_code}")
    return resp.json() if resp.content else None


# ---- Snapshot builders ---------------------------------------------------------------------------------------

async def _read_openlinkhub(rig_state: RigState | None = None) -> dict[str, Any]:
    now = time.monotonic()
    need_meta = rig_state is None or not rig_state._olh_meta or (now - rig_state._olh_meta_at) >= RigState.META_TTL

    if need_meta:
        devices_res, temps_res, color_res = await asyncio.gather(
            _olh_request("GET", "/api/devices/", rig_state=rig_state),
            _olh_request("GET", "/api/temperatures/", rig_state=rig_state),
            _olh_request("GET", "/api/color/", rig_state=rig_state),
        )
        macros_count = 0
        try:
            macros_res = await _olh_request("GET", "/api/macro/", rig_state=rig_state)
            mdata = macros_res.get("data")
            if isinstance(mdata, dict):
                macros_count = len(mdata)
        except Unavailable:
            pass
        raw_temps = temps_res.get("data") or {}
        raw_colors = color_res.get("data") or {}
    else:
        devices_res = await _olh_request("GET", "/api/devices/", rig_state=rig_state)
        raw_temps = rig_state._olh_meta["temps"]
        raw_colors = rig_state._olh_meta["colors"]
        macros_count = rig_state._olh_meta["macros_count"]

    raw_devs = devices_res.get("devices") or {}
    hub = None
    k100 = None
    for serial, entry in raw_devs.items():
        if serial == "cluster" or entry.get("Hidden"):
            continue
        product = str(entry.get("Product") or "")
        gd = entry.get("GetDevice") or {}
        if "LINK System Hub" in product or (isinstance(gd.get("devices"), dict) and any(
            isinstance(v, dict) and v.get("HasSpeed") for v in (gd.get("devices") or {}).values()
        )):
            hub = (serial, entry, gd)
        elif "K100" in product or entry.get("ProductType") == 109 or "keyboard" in str(entry.get("Image") or "").lower():
            k100 = (serial, entry)

    if need_meta:
        hub_detail: dict[str, Any] = {}
        k100_detail: dict[str, Any] = {}
        detail_tasks = []
        if hub:
            detail_tasks.append(("hub", _olh_request("GET", f"/api/devices/{hub[0]}", rig_state=rig_state)))
        if k100:
            detail_tasks.append(("k100", _olh_request("GET", f"/api/devices/{k100[0]}", rig_state=rig_state)))
        if detail_tasks:
            results = await asyncio.gather(*(t[1] for t in detail_tasks), return_exceptions=True)
            for (tag, _), res in zip(detail_tasks, results):
                if isinstance(res, dict):
                    if tag == "hub":
                        hub_detail = res.get("device") or {}
                    elif tag == "k100":
                        k100_detail = res.get("device") or {}
        if rig_state is not None:
            rig_state._olh_meta = {
                "temps": raw_temps,
                "colors": raw_colors,
                "macros_count": macros_count,
                "hub_detail": hub_detail,
                "k100_detail": k100_detail,
            }
            rig_state._olh_meta_at = now
    else:
        hub_detail = rig_state._olh_meta.get("hub_detail") or {}
        k100_detail = rig_state._olh_meta.get("k100_detail") or {}

    return {
        "hub": hub,
        "hub_detail": hub_detail,
        "k100": k100,
        "k100_detail": k100_detail,
        "temps": raw_temps,
        "colors": raw_colors,
        "macros_count": macros_count,
    }


async def _read_coolercontrol(rig_state: RigState | None = None) -> dict[str, Any]:
    now = time.monotonic()
    need_meta = rig_state is None or not rig_state._cc_meta or (now - rig_state._cc_meta_at) >= RigState.META_TTL

    if need_meta:
        devs_res, status_res, profs_res = await asyncio.gather(
            _cc_request("GET", "/devices", rig_state=rig_state),
            _cc_request("GET", "/status", rig_state=rig_state),
            _cc_request("GET", "/profiles", rig_state=rig_state),
        )
        devices = devs_res.get("devices") or []
        profiles = profs_res.get("profiles") or []
        gpu_dev = next((d for d in devices if d.get("type") == "GPU"), None)
        if rig_state is not None:
            rig_state._cc_meta = {"devices": devices, "profiles": profiles, "gpu_dev": gpu_dev}
            rig_state._cc_meta_at = now
    else:
        status_res = await _cc_request("GET", "/status", rig_state=rig_state)
        devices = rig_state._cc_meta["devices"]
        profiles = rig_state._cc_meta["profiles"]
        gpu_dev = rig_state._cc_meta["gpu_dev"]

    gpu_settings = []
    if gpu_dev:
        sres = await _cc_request("GET", f"/devices/{gpu_dev['uid']}/settings", rig_state=rig_state)
        gpu_settings = (sres or {}).get("settings") or []
    return {
        "devices": devices,
        "status": status_res.get("devices") or [],
        "profiles": profiles,
        "gpu_dev": gpu_dev,
        "gpu_settings": gpu_settings,
    }


def _extract_olh_static_rgb(colors: dict[str, Any], serial: str, fallback: list[int]) -> list[int]:
    cdev = colors.get(serial) or {}
    static = (cdev.get("profiles") or {}).get("static") or {}
    start = static.get("start") or {}
    if all(isinstance(start.get(k), (int, float)) for k in ("red", "green", "blue")):
        return [int(start["red"]), int(start["green"]), int(start["blue"])]
    return list(fallback)


def _friendly_openrgb_name(kind: str, names: list[str]) -> str:
    base = names[0] if names else kind.title()
    if kind == "ram":
        return f"Corsair Vengeance RAM ({len(names)}×)" if len(names) > 1 else base
    if kind == "gpu":
        return base.replace("Gigabyte GeForce ", "")
    if kind == "motherboard":
        return base.replace(" GAMING WIFI II", "")
    if kind == "mouse":
        return base.replace(" LIGHTSPEED Wireless Gaming Mouse w/ HERO", " Mouse")
    return base


def _curate_modes(available: list[str], preferred: list[str]) -> list[str]:
    lower_map = {m.lower(): m for m in available}
    out = [lower_map[p.lower()] for p in preferred if p.lower() in lower_map]
    for m in available:
        if m not in out and len(out) < 10:
            out.append(m)
    return out


async def _read_openrgb(rig_state: RigState) -> list[openrgb.OpenRGBDevice]:
    now = time.monotonic()
    if rig_state._orgb_devs is not None and (now - rig_state._orgb_at) < RigState.META_TTL:
        return rig_state._orgb_devs
    devs = await openrgb.list_devices(config.OPENRGB_HOST, config.OPENRGB_PORT)
    rig_state._orgb_devs = devs
    rig_state._orgb_at = now
    return devs


async def snapshot(rig_state: RigState, fx: rig_fx.RigFxEngine | None = None) -> dict[str, Any]:
    """Read live state from OpenLinkHub, CoolerControl, and OpenRGB in parallel."""
    olh_task = _read_openlinkhub(rig_state)
    cc_task = _read_coolercontrol(rig_state)
    orgb_task = _read_openrgb(rig_state)
    olh_res, cc_res, orgb_res = await asyncio.gather(olh_task, cc_task, orgb_task, return_exceptions=True)

    prefs = _prefs()
    saved_zones = prefs.get("zones") if isinstance(prefs.get("zones"), dict) else {}
    default_rgb = prefs.get("master_rgb") if isinstance(prefs.get("master_rgb"), list) and len(prefs["master_rgb"]) == 3 else [0, 200, 255]
    master_brightness = int(prefs.get("master_brightness", 100)) if isinstance(prefs.get("master_brightness"), (int, float)) else 100

    services: dict[str, Any] = {
        "openlinkhub": {"ok": not isinstance(olh_res, Exception), "url": config.OPENLINKHUB_URL or None,
                        "error": str(olh_res) if isinstance(olh_res, Exception) else None},
        "coolercontrol": {"ok": not isinstance(cc_res, Exception), "url": config.COOLERCONTROL_URL or None,
                          "error": str(cc_res) if isinstance(cc_res, Exception) else None},
        "openrgb": {"ok": not isinstance(orgb_res, Exception),
                    "error": str(orgb_res) if isinstance(orgb_res, Exception) else None},
    }

    temps: dict[str, Any] = {"cpu": None, "gpu": None, "gpu_hotspot": None, "coolant": None, "probes": []}
    link_hub: dict[str, Any] | None = None
    gpu_cooling: dict[str, Any] | None = None
    keyboard: dict[str, Any] | None = None
    rgb_zones: list[dict[str, Any]] = []

    # ---- 1. OpenLinkHub (iCUE LINK Hub + K100) ---------------------------------------------------------------
    if not isinstance(olh_res, Exception):
        raw_temps = olh_res["temps"]
        manual_data = raw_temps.get(MANUAL_LINK_PROFILE) or {}
        manual_row = (manual_data.get("profiles") or [{}])[0] if isinstance(manual_data.get("profiles"), list) and manual_data.get("profiles") else {}
        manual_fan_duty = int(manual_row.get("fans", 50))
        manual_pump_duty = max(MIN_PUMP_DUTY, int(manual_row.get("pump", 70)))

        visible_profiles = [
            name for name, pdata in raw_temps.items()
            if isinstance(pdata, dict) and not pdata.get("Hidden") and name != "aioCriticalTemperature"
        ]
        # Keep familiar order first: Quiet, Normal, Performance, Manual, then any custom profiles.
        order_pref = ["Quiet", "Normal", "Performance", MANUAL_LINK_PROFILE]
        visible_profiles.sort(key=lambda n: (order_pref.index(n) if n in order_pref else 99, n.lower()))

        if olh_res["hub"]:
            hub_serial, hub_entry, hub_gd = olh_res["hub"]
            hub_dp = (olh_res["hub_detail"].get("DeviceProfile") or {}) if olh_res["hub_detail"] else {}
            rig_state.hub_serial = hub_serial
            rig_state.aio_channels = set()

            channels: list[dict[str, Any]] = []
            subs = hub_gd.get("devices") or {}
            for _, sv in sorted(subs.items(), key=lambda kv: int(kv[0]) if str(kv[0]).isdigit() else 999):
                if not isinstance(sv, dict) or not sv.get("HasSpeed"):
                    continue
                ch_id = int(sv.get("channelId", 0))
                desc = str(sv.get("description") or "")
                is_aio = desc.upper() == "AIO" or bool(sv.get("AIO")) or "H100" in str(sv.get("name") or "") or "H150" in str(sv.get("name") or "")
                if is_aio:
                    rig_state.aio_channels.add(ch_id)
                label = str(sv.get("label") or "").strip()
                if not label or label.lower() == "set label":
                    label = f"{sv.get('name', 'Device')} #{ch_id}"
                temp_val = sv.get("temperature")
                temp_f = round(float(temp_val), 1) if isinstance(temp_val, (int, float)) and temp_val > 0 else None
                if is_aio and temp_f is not None:
                    temps["coolant"] = temp_f
                elif temp_f is not None:
                    temps["probes"].append({"label": label, "temp": temp_f})
                prof = str(sv.get("profile") or "Normal")
                is_manual = prof == MANUAL_LINK_PROFILE
                channels.append({
                    "channel_id": ch_id,
                    "name": str(sv.get("name") or "Fan"),
                    "label": label,
                    "kind": "aio" if is_aio else "fan",
                    "rpm": int(sv.get("rpm") or 0),
                    "temp": temp_f,
                    "profile": prof,
                    "is_manual": is_manual,
                    "duty": (manual_pump_duty if is_aio else manual_fan_duty) if is_manual else None,
                    "min_duty": MIN_PUMP_DUTY if is_aio else 0,
                })

            link_hub = {
                "serial": hub_serial,
                "name": str(hub_entry.get("Product") or "iCUE LINK System Hub"),
                "firmware": str(hub_entry.get("Firmware") or hub_gd.get("firmware") or ""),
                "profiles": visible_profiles,
                "manual_fan_duty": manual_fan_duty,
                "manual_pump_duty": manual_pump_duty,
                "channels": channels,
            }

            # Hub RGB zone
            hub_rgb_modes_all = list(((olh_res["colors"].get(hub_serial) or {}).get("profiles") or {}).keys())
            hub_rgb_profs = hub_dp.get("RGBProfiles") or {}
            active_hub_mode = next(iter(hub_rgb_profs.values()), "static") if isinstance(hub_rgb_profs, dict) and hub_rgb_profs else "static"
            hub_bright = hub_dp.get("BrightnessSlider")
            hub_bright_pct = int(hub_bright) if isinstance(hub_bright, (int, float)) else 100
            hub_zid = f"olh:{hub_serial}"
            hub_saved = saved_zones.get(hub_zid) if isinstance(saved_zones.get(hub_zid), dict) else {}
            hub_rgb = (
                hub_saved["rgb"]
                if isinstance(hub_saved.get("rgb"), list) and len(hub_saved["rgb"]) == 3
                else _led_to_srgb(_extract_olh_static_rgb(olh_res["colors"], hub_serial, default_rgb))
            )
            rgb_zones.append({
                "id": hub_zid,
                "source": "openlinkhub",
                "serial": hub_serial,
                "name": "Corsair Fans & AIO",
                "kind": "fans",
                "on": active_hub_mode != "off" and hub_bright_pct > 0,
                "mode": active_hub_mode,
                "modes": _curate_modes(hub_rgb_modes_all, OLH_CURATED_MODES),
                "brightness": hub_bright_pct,
                "rgb": hub_rgb,
            })

        if olh_res["k100"]:
            k_serial, k_entry = olh_res["k100"]
            k_det = olh_res["k100_detail"]
            k_dp = k_det.get("DeviceProfile") or {}
            rig_state.k100_serial = k_serial
            k_profiles = list((k_det.get("userProfiles") or {}).keys()) or [str(k_dp.get("Profile") or "default")]
            active_k_prof = str(k_dp.get("Profile") or k_profiles[0])
            keyboard = {
                "serial": k_serial,
                "name": f"Corsair {k_entry.get('Product') or 'K100'}",
                "firmware": str(k_entry.get("Firmware") or k_det.get("firmware") or ""),
                "active_profile": active_k_prof,
                "profiles": k_profiles,
                "macros_count": olh_res["macros_count"],
                "macros_url": f"{config.OPENLINKHUB_URL}/macros" if config.OPENLINKHUB_URL else None,
            }
            k_modes_all = list(((olh_res["colors"].get(k_serial) or {}).get("profiles") or {}).keys())
            active_k_mode = str(k_dp.get("RGBProfile") or "static")
            k_blevel = k_dp.get("BrightnessLevel")
            k_bright_pct = round(int(k_blevel) / 10) if isinstance(k_blevel, (int, float)) else 100
            k_zid = f"olh:{k_serial}"
            k_saved = saved_zones.get(k_zid) if isinstance(saved_zones.get(k_zid), dict) else {}
            k_rgb = (
                k_saved["rgb"]
                if isinstance(k_saved.get("rgb"), list) and len(k_saved["rgb"]) == 3
                else _led_to_srgb(_extract_olh_static_rgb(olh_res["colors"], k_serial, default_rgb))
            )
            rgb_zones.append({
                "id": k_zid,
                "source": "openlinkhub",
                "serial": k_serial,
                "name": "Corsair K100 Keyboard",
                "kind": "keyboard",
                "on": active_k_mode != "off" and k_bright_pct > 0,
                "mode": active_k_mode,
                "modes": _curate_modes(k_modes_all, ["static", "keyboard", "rainbow", "wave", "colorpulse", "colorshift", "off"]),
                "brightness": max(0, min(100, k_bright_pct)),
                "rgb": k_rgb,
            })

    # ---- 2. CoolerControl (RTX 3080 Ti fans + CPU/GPU temps) -------------------------------------------------
    if not isinstance(cc_res, Exception):
        for sdev in cc_res["status"]:
            hist = sdev.get("status_history") or []
            latest = hist[-1] if hist else {}
            if sdev.get("type") == "CPU":
                tlist = latest.get("temps") or []
                if tlist and isinstance(tlist[0].get("temp"), (int, float)):
                    temps["cpu"] = round(float(tlist[0]["temp"]), 1)
            elif sdev.get("type") == "GPU":
                for t in latest.get("temps") or []:
                    tname = str(t.get("name") or "")
                    tval = t.get("temp")
                    if not isinstance(tval, (int, float)):
                        continue
                    if "hotspot" in tname.lower():
                        temps["gpu_hotspot"] = round(float(tval), 1)
                    elif temps["gpu"] is None:
                        temps["gpu"] = round(float(tval), 1)

        gpu_dev = cc_res["gpu_dev"]
        if gpu_dev:
            gpu_uid = gpu_dev["uid"]
            rig_state.gpu_uid = gpu_uid
            profs = cc_res["profiles"]
            prof_by_uid = {p["uid"]: p for p in profs if isinstance(p, dict) and p.get("uid")}
            rig_state.gpu_profiles = {p["name"]: p["uid"] for p in profs if isinstance(p, dict) and p.get("uid") and p.get("name")}

            settings_by_ch = {s.get("channel_name"): s for s in cc_res["gpu_settings"] if isinstance(s, dict)}
            gpu_status = next((s for s in cc_res["status"] if s.get("uid") == gpu_uid), {})
            latest_gpu = (gpu_status.get("status_history") or [{}])[-1]
            ch_status = {c.get("name"): c for c in (latest_gpu.get("channels") or []) if isinstance(c, dict)}

            info_ch = (gpu_dev.get("info") or {}).get("channels") or {}
            gpu_ch_names = sorted(k for k, v in info_ch.items() if isinstance(v, dict) and v.get("speed_options"))
            rig_state.gpu_channels = gpu_ch_names

            g_channels: list[dict[str, Any]] = []
            for cname in gpu_ch_names:
                st = ch_status.get(cname) or {}
                cfg = settings_by_ch.get(cname) or {}
                p_uid = cfg.get("profile_uid")
                fixed = cfg.get("speed_fixed")
                is_manual = fixed is not None
                p_name = "Manual" if is_manual else (prof_by_uid.get(p_uid, {}).get("name") if p_uid else "Auto (VBIOS)")
                g_channels.append({
                    "name": cname,
                    "label": f"GPU {cname.replace('fan', 'Fan ')}",
                    "rpm": int(st["rpm"]) if isinstance(st.get("rpm"), (int, float)) else None,
                    "duty": round(float(st["duty"])) if isinstance(st.get("duty"), (int, float)) else (int(fixed) if fixed is not None else None),
                    "profile_uid": p_uid or "0",
                    "profile_name": p_name,
                    "speed_fixed": int(fixed) if fixed is not None else None,
                    "is_manual": is_manual,
                })

            gpu_cooling = {
                "uid": gpu_uid,
                "name": str(gpu_dev.get("name") or "NVIDIA GPU"),
                "profiles": [
                    {"uid": p["uid"], "name": ("Auto (VBIOS)" if p["uid"] == "0" else p["name"]), "p_type": p.get("p_type", "")}
                    for p in profs if isinstance(p, dict) and p.get("uid")
                ],
                "channels": g_channels,
            }

    # ---- 3. OpenRGB (RAM, GPU, Motherboard, Mouse) -----------------------------------------------------------
    if not isinstance(orgb_res, Exception):
        grouped: dict[str, list[openrgb.OpenRGBDevice]] = {}
        for dev in orgb_res:
            key = dev.device_type
            grouped.setdefault(key, []).append(dev)
        rig_state.orgb_zones = {}
        kind_order = ["gpu", "ram", "motherboard", "mouse", "ledstrip", "cooler", "case"]
        for kind in sorted(grouped.keys(), key=lambda k: (kind_order.index(k) if k in kind_order else 99, k)):
            devs = grouped[kind]
            zid = f"orgb:{kind}"
            rig_state.orgb_zones[zid] = [d.index for d in devs]
            first = devs[0]
            saved = saved_zones.get(zid) if isinstance(saved_zones.get(zid), dict) else {}
            live_mode = first.active_mode_name
            live_rgb = first.sample_rgb
            is_off = live_mode.lower() == "off" or (live_mode.lower() == "direct" and live_rgb == [0, 0, 0] and saved.get("on") is False)
            shown_rgb = saved.get("rgb") if isinstance(saved.get("rgb"), list) and len(saved["rgb"]) == 3 else (live_rgb if any(live_rgb) else default_rgb)
            shown_bright = int(saved.get("brightness", master_brightness)) if isinstance(saved.get("brightness"), (int, float)) else master_brightness
            rgb_zones.append({
                "id": zid,
                "source": "openrgb",
                "indices": [d.index for d in devs],
                "name": _friendly_openrgb_name(kind, [d.name for d in devs]),
                "kind": kind,
                "on": not is_off,
                "mode": live_mode,
                "modes": _curate_modes([m.name for m in first.modes], ["Direct", "Static", "Rainbow", "Spectrum Cycle", "Breathing", "Pulse", "Color Cycle", "Off"]),
                "brightness": max(0, min(100, shown_bright)),
                "rgb": shown_rgb,
            })

    # ---- 4. Active unified preset detection ------------------------------------------------------------------
    active_preset = _detect_active_preset(link_hub, gpu_cooling)

    any_on = any(z["on"] for z in rgb_zones)
    all_on = bool(rgb_zones) and all(z["on"] for z in rgb_zones)

    return {
        "available": any(s["ok"] for s in services.values()),
        "services": services,
        "presets": [{"id": p["id"], "label": p["label"], "link_profile": p["link_profile"], "gpu_profile": p["gpu_profile"]} for p in PRESETS],
        "active_preset": active_preset,
        "cooling_profiles": _list_saved_profiles(prefs, "cooling"),
        "active_cooling_profile": prefs.get("active_cooling_profile") if isinstance(prefs.get("active_cooling_profile"), str) else None,
        "cooling_profile_dirty": bool(prefs.get("cooling_profile_dirty")),
        "lighting_profiles": _list_saved_profiles(prefs, "lighting"),
        "active_lighting_profile": prefs.get("active_lighting_profile") if isinstance(prefs.get("active_lighting_profile"), str) else None,
        "lighting_profile_dirty": bool(prefs.get("lighting_profile_dirty")),
        "temps": temps,
        "cooling": {"link_hub": link_hub, "gpu": gpu_cooling},
        "lighting": {
            "master": {"on": all_on, "any_on": any_on or bool(fx and fx.active), "brightness": (fx.status()["brightness"] if fx and fx.active else master_brightness), "rgb": default_rgb},
            "zones": rgb_zones,
            "fx": fx.status() if fx else {"active": False, "scene": None, "speed": 1.0, "brightness": master_brightness, "leds": 0, "devices": 0, "error": None},
        },
        "keyboard": keyboard,
        "links": {
            "openlinkhub": config.OPENLINKHUB_URL or None,
            "coolercontrol": config.COOLERCONTROL_URL or None,
        },
    }


def _detect_active_preset(link_hub: dict[str, Any] | None, gpu: dict[str, Any] | None) -> str | None:
    link_profs = {c["profile"] for c in (link_hub or {}).get("channels", [])}
    gpu_profs = {c["profile_name"] for c in (gpu or {}).get("channels", [])}
    any_manual = (MANUAL_LINK_PROFILE in link_profs) or ("Manual" in gpu_profs)
    if any_manual:
        return "manual"
    for p in PRESETS:
        link_ok = (not link_profs) or link_profs == {p["link_profile"]}
        gpu_ok = (not gpu_profs) or gpu_profs == {p["gpu_profile"]}
        if link_ok and gpu_ok and (link_profs or gpu_profs):
            return p["id"]
    if link_profs or gpu_profs:
        return "custom"
    return None


# ---- Write operations ----------------------------------------------------------------------------------------

async def _ensure_hydrated(rig_state: RigState) -> None:
    if rig_state.hub_serial or rig_state.gpu_uid or rig_state.orgb_zones:
        return
    await snapshot(rig_state)


async def _ensure_manual_link_profile() -> None:
    temps = (await _olh_request("GET", "/api/temperatures/")).get("data") or {}
    if MANUAL_LINK_PROFILE not in temps:
        await _olh_request("POST", "/api/temperatures/new", json_body={
            "profile": MANUAL_LINK_PROFILE, "sensor": 2, "static": True, "zeroRpm": False, "linear": False,
        })


async def _set_manual_link_duty(fans_duty: int | None = None, pump_duty: int | None = None) -> None:
    await _ensure_manual_link_profile()
    cur = (await _olh_request("GET", f"/api/temperatures/{MANUAL_LINK_PROFILE}")).get("data") or {}
    row = (cur.get("profiles") or [{}])[0] if isinstance(cur.get("profiles"), list) and cur.get("profiles") else {}
    cur_fans = int(row.get("fans", 50))
    cur_pump = max(MIN_PUMP_DUTY, int(row.get("pump", 70)))
    new_fans = max(0, min(100, fans_duty)) if fans_duty is not None else cur_fans
    new_pump = max(MIN_PUMP_DUTY, min(100, pump_duty)) if pump_duty is not None else cur_pump

    # Sequential writes: OpenLinkHub's Go temperature-graph handler panics on concurrent map writes.
    await _olh_request("PUT", "/api/temperatures/update", form_body={
        "profile": MANUAL_LINK_PROFILE,
        "data": json.dumps({"1": {"fans": new_fans, "pump": new_pump}}),
    })
    await _olh_request("PUT", "/api/temperatures/updateGraph", json_body={
        "profile": MANUAL_LINK_PROFILE, "updateType": 1, "points": [{"x": 0, "y": new_fans}, {"x": 60, "y": new_fans}],
    })
    await _olh_request("PUT", "/api/temperatures/updateGraph", json_body={
        "profile": MANUAL_LINK_PROFILE, "updateType": 0, "points": [{"x": 0, "y": new_pump}, {"x": 60, "y": new_pump}],
    })


async def apply_preset(rig_state: RigState, body: PresetIn) -> dict[str, Any]:
    await _ensure_hydrated(rig_state)
    p = PRESET_BY_ID[body.preset]
    tasks: list[Any] = []
    if rig_state.hub_serial:
        async def _apply_olh() -> None:
            async with rig_state.olh_lock:
                await _olh_request("POST", "/api/speed", json_body={
                    "deviceId": rig_state.hub_serial, "channelId": -1, "profile": p["link_profile"],
                })
        tasks.append(_apply_olh())
    if rig_state.gpu_uid:
        gpu_prof_uid = rig_state.gpu_profiles.get(p["gpu_profile"])
        if gpu_prof_uid:
            for ch in rig_state.gpu_channels:
                tasks.append(_cc_request("PUT", f"/devices/{rig_state.gpu_uid}/settings/{ch}/profile", json_body={
                    "profile_uid": gpu_prof_uid,
                }))
    if not tasks:
        raise Unavailable("No cooling daemon is connected")
    results = await asyncio.gather(*tasks, return_exceptions=True)
    errors = [str(r) for r in results if isinstance(r, Exception)]
    if errors and len(errors) == len(results):
        raise Unavailable(errors[0])
    rig_state.invalidate_cache(olh=True, cc=True)
    _mark_profile_dirty("cooling")
    return {"ok": True, "preset": body.preset, "warnings": errors}


async def set_link_cooling(rig_state: RigState, body: LinkCoolingIn) -> dict[str, Any]:
    await _ensure_hydrated(rig_state)
    if not rig_state.hub_serial:
        raise Unavailable("Corsair iCUE LINK System Hub isn't connected")
    async with rig_state.olh_lock:
        if body.profile is not None:
            await _olh_request("POST", "/api/speed", json_body={
                "deviceId": rig_state.hub_serial, "channelId": body.channel_id, "profile": body.profile,
            })
            _mark_profile_dirty("cooling")
            return {"ok": True}
        assert body.duty is not None
        is_aio = body.channel_id in rig_state.aio_channels
        if is_aio:
            await _set_manual_link_duty(pump_duty=max(MIN_PUMP_DUTY, body.duty))
        elif body.channel_id == -1:
            await _set_manual_link_duty(fans_duty=body.duty, pump_duty=max(MIN_PUMP_DUTY, body.duty))
        else:
            await _set_manual_link_duty(fans_duty=body.duty)
        await _olh_request("POST", "/api/speed", json_body={
            "deviceId": rig_state.hub_serial, "channelId": body.channel_id, "profile": MANUAL_LINK_PROFILE,
        })
    _mark_profile_dirty("cooling")
    rig_state.invalidate_cache(olh=True)
    return {"ok": True}


async def set_gpu_cooling(rig_state: RigState, body: GpuCoolingIn) -> dict[str, Any]:
    await _ensure_hydrated(rig_state)
    if not rig_state.gpu_uid or not rig_state.gpu_channels:
        raise Unavailable("GPU cooling via CoolerControl isn't available")
    channels = rig_state.gpu_channels if body.channel == "all" else [body.channel]
    for ch in channels:
        if ch not in rig_state.gpu_channels:
            raise LookupError(f"unknown GPU fan channel: {ch}")
    tasks = []
    for ch in channels:
        if body.profile_uid is not None:
            if body.profile_uid == "0":
                tasks.append(_cc_request("PUT", f"/devices/{rig_state.gpu_uid}/settings/{ch}/reset"))
            else:
                tasks.append(_cc_request("PUT", f"/devices/{rig_state.gpu_uid}/settings/{ch}/profile", json_body={
                    "profile_uid": body.profile_uid,
                }))
        else:
            tasks.append(_cc_request("PUT", f"/devices/{rig_state.gpu_uid}/settings/{ch}/manual", json_body={
                "speed_fixed": body.duty,
            }))
    await asyncio.gather(*tasks)
    _mark_profile_dirty("cooling")
    rig_state.invalidate_cache(cc=True)
    return {"ok": True}


def _rgb_hex(rgb: tuple[int, int, int]) -> str:
    return f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"


async def _set_olh_effect(
    serial: str,
    *,
    mode: str,
    start_rgb: list[int] | None = None,
    end_rgb: list[int] | None = None,
    gradient: list[list[int]] | None = None,
    speed: float = 4,
    brightness: int | None = None,
) -> None:
    """Apply a multi-colour animated or gradient effect to an OpenLinkHub device."""
    if brightness is not None:
        await _olh_request("POST", "/api/brightness/gradual", json_body={"deviceId": serial, "brightness": brightness})
    m = mode.lower()
    if m == "off":
        await _olh_request("POST", "/api/color", json_body={"deviceId": serial, "channelId": -1, "profile": "off"})
        return

    if m == "gradient" and gradient and len(gradient) >= 2:
        stops = gradient[:5]
        # Loop back to start colour so the gradient animation cycles seamlessly without a hard seam.
        if stops[0] != stops[-1]:
            stops = [*stops, stops[0]]
        color_zones = {}
        denom = max(1, len(stops) - 1)
        for idx, c in enumerate(stops):
            lr, lg, lb = _srgb_to_led(c, 100)
            color_zones[str(idx)] = {
                "red": lr, "green": lg, "blue": lb, "brightness": 1,
                "position": round(idx / denom, 2), "Hex": _rgb_hex((lr, lg, lb)),
            }
        sr, sg, sb = _srgb_to_led(stops[0], 100)
        er, eg, eb = _srgb_to_led(stops[-2], 100)
        await _olh_request("PUT", "/api/color/change", json_body={
            "deviceId": serial,
            "profile": "gradient",
            "startColor": {"red": sr, "green": sg, "blue": sb, "brightness": 1},
            "endColor": {"red": er, "green": eg, "blue": eb, "brightness": 1},
            "middleColor": {"red": sr, "green": sg, "blue": sb, "brightness": 1},
            "colorZones": color_zones,
            "speed": max(1, min(10, float(speed))),
            "alternateColors": False,
            "rgbDirection": 0,
        })
        await _olh_request("POST", "/api/color", json_body={"deviceId": serial, "channelId": -1, "profile": "gradient"})
        return

    if start_rgb and m in ("static", "wave", "colorshift", "colorpulse", "rain", "marquee", "colorwarp", "rotator", "spinner"):
        sr, sg, sb = _srgb_to_led(start_rgb, 100)
        er, eg, eb = _srgb_to_led(end_rgb or start_rgb, 100)
        start_obj = {"red": sr, "green": sg, "blue": sb, "brightness": 1}
        end_obj = {"red": er, "green": eg, "blue": eb, "brightness": 1}
        await _olh_request("PUT", "/api/color/change", json_body={
            "deviceId": serial,
            "profile": m,
            "startColor": start_obj,
            "endColor": end_obj,
            "middleColor": start_obj,
            "speed": max(1, min(10, float(speed))),
            "alternateColors": False,
            "rgbDirection": 0,
        })
    await _olh_request("POST", "/api/color", json_body={"deviceId": serial, "channelId": -1, "profile": m})


async def _set_olh_rgb(serial: str, body: RgbIn) -> None:
    if body.on is False:
        await _olh_request("POST", "/api/color", json_body={"deviceId": serial, "channelId": -1, "profile": "off"})
        return
    if body.brightness is not None:
        await _olh_request("POST", "/api/brightness/gradual", json_body={"deviceId": serial, "brightness": body.brightness})
    if body.rgb is not None:
        r, g, b = _srgb_to_led(body.rgb, 100)
        color_obj = {"red": r, "green": g, "blue": b, "brightness": 1}
        await _olh_request("PUT", "/api/color/change", json_body={
            "deviceId": serial,
            "profile": "static",
            "startColor": color_obj,
            "endColor": color_obj,
            "middleColor": color_obj,
            "speed": 4,
            "alternateColors": False,
            "rgbDirection": 0,
        })
        await _olh_request("POST", "/api/color", json_body={"deviceId": serial, "channelId": -1, "profile": "static"})
    elif body.mode is not None:
        await _olh_request("POST", "/api/color", json_body={"deviceId": serial, "channelId": -1, "profile": body.mode})
    elif body.on is True:
        await _olh_request("POST", "/api/color", json_body={"deviceId": serial, "channelId": -1, "profile": "static"})


async def set_rgb(rig_state: RigState, body: RgbIn, fx: rig_fx.RigFxEngine | None = None) -> dict[str, Any]:
    await _ensure_hydrated(rig_state)
    # If a multi-layer scene is playing and the user only drags master brightness, scale the live scene smoothly.
    if fx and fx.active and body.target == "all" and body.brightness is not None and body.rgb is None and body.on is None and body.mode is None:
        fx.set_params(brightness=body.brightness)
        prefs = _prefs()
        prefs["master_brightness"] = body.brightness
        _save_prefs(prefs)
        return {"ok": True, "warnings": []}
    # Any explicit static colour, off, or per-zone manual edit stops the live compositor and releases OpenLinkHub.
    if fx and fx.active:
        await fx.stop(release_olh=True)

    prefs = _prefs()
    zones_pref = prefs.setdefault("zones", {})
    if not isinstance(zones_pref, dict):
        zones_pref = {}
        prefs["zones"] = zones_pref
    master_rgb = prefs.get("master_rgb") if isinstance(prefs.get("master_rgb"), list) and len(prefs["master_rgb"]) == 3 else [0, 200, 255]
    master_brightness = int(prefs.get("master_brightness", 100)) if isinstance(prefs.get("master_brightness"), (int, float)) else 100

    if body.target == "all":
        if body.rgb is not None:
            prefs["master_rgb"] = body.rgb
            master_rgb = body.rgb
        if body.brightness is not None:
            prefs["master_brightness"] = body.brightness
            master_brightness = body.brightness

    tasks: list[Any] = []
    olh_targets: list[str] = []
    orgb_targets: list[tuple[str, list[int]]] = []

    if body.target == "all":
        if rig_state.hub_serial:
            olh_targets.append(rig_state.hub_serial)
        if rig_state.k100_serial:
            olh_targets.append(rig_state.k100_serial)
        for zid, idxs in rig_state.orgb_zones.items():
            orgb_targets.append((zid, idxs))
    elif body.target.startswith("olh:"):
        serial = body.target.split(":", 1)[1]
        if serial not in {rig_state.hub_serial, rig_state.k100_serial}:
            raise LookupError(f"unknown OpenLinkHub device: {serial}")
        olh_targets.append(serial)
    elif body.target.startswith("orgb:"):
        idxs = rig_state.orgb_zones.get(body.target)
        if not idxs:
            raise LookupError(f"unknown OpenRGB zone: {body.target}")
        orgb_targets.append((body.target, idxs))
    else:
        raise LookupError(f"unknown RGB target: {body.target}")

    for serial in olh_targets:
        zid = f"olh:{serial}"
        zpref = zones_pref.setdefault(zid, {})
        if body.rgb is not None:
            zpref["rgb"] = body.rgb
        if body.brightness is not None:
            zpref["brightness"] = body.brightness

    if olh_targets:
        async def _run_olh() -> None:
            async with rig_state.olh_lock:
                for serial in olh_targets:
                    await _set_olh_rgb(serial, body)
        tasks.append(_run_olh())

    # Apply OpenRGB zones sequentially in one connection group (serialized by rig_state.lock).
    async def _run_orgb() -> None:
        async with rig_state.lock:
            for zid, idxs in orgb_targets:
                zpref = zones_pref.setdefault(zid, {})
                if body.rgb is not None:
                    zpref["rgb"] = body.rgb
                if body.brightness is not None:
                    zpref["brightness"] = body.brightness
                if body.on is not None:
                    zpref["on"] = body.on
                elif body.rgb is not None or (body.mode and body.mode.lower() != "off"):
                    zpref["on"] = True
                elif body.mode and body.mode.lower() == "off":
                    zpref["on"] = False
                base_rgb = zpref.get("rgb") if isinstance(zpref.get("rgb"), list) and len(zpref["rgb"]) == 3 else master_rgb
                brt = int(zpref.get("brightness", master_brightness)) if isinstance(zpref.get("brightness"), (int, float)) else master_brightness
                off = body.on is False or (body.mode is not None and body.mode.lower() == "off") or brt == 0
                scaled = _srgb_to_led(base_rgb, brt)
                mode_arg = body.mode if (body.target != "all" and body.mode) else None
                await openrgb.apply_color(
                    config.OPENRGB_HOST, config.OPENRGB_PORT, idxs, scaled, off=off, mode_name=mode_arg,
                )

    if orgb_targets:
        tasks.append(_run_orgb())

    if not tasks:
        raise Unavailable("No RGB controller is connected")
    results = await asyncio.gather(*tasks, return_exceptions=True)
    rig_state.invalidate_cache(olh=bool(olh_targets), orgb=bool(orgb_targets))
    if prefs.get("active_lighting_profile"):
        prefs["lighting_profile_dirty"] = True
    _save_prefs(prefs)
    errors = [str(r) for r in results if isinstance(r, Exception)]
    if errors and len(errors) == len(results):
        raise Unavailable(errors[0])
    return {"ok": True, "warnings": errors}


async def set_keyboard_profile(rig_state: RigState, body: KeyboardProfileIn) -> dict[str, Any]:
    await _ensure_hydrated(rig_state)
    if not rig_state.k100_serial:
        raise Unavailable("Corsair K100 keyboard isn't connected")
    async with rig_state.olh_lock:
        await _olh_request("POST", "/api/keyboard/profile/change", json_body={
            "deviceId": rig_state.k100_serial, "keyboardProfileName": body.profile,
        })
    rig_state.invalidate_cache(olh=True)
    return {"ok": True, "profile": body.profile}


# ---- Saved Rig profiles (decoupled: lighting profiles vs cooling profiles) -----------------------------------

def _capture_cooling(snap: dict[str, Any]) -> dict[str, Any]:
    hub = (snap.get("cooling") or {}).get("link_hub")
    gpu = (snap.get("cooling") or {}).get("gpu")
    return {
        "cooling": {
            "active_preset": snap.get("active_preset"),
            "link_hub": (
                {
                    "manual_fan_duty": int(hub.get("manual_fan_duty", 50)),
                    "manual_pump_duty": max(MIN_PUMP_DUTY, int(hub.get("manual_pump_duty", 70))),
                    "channels": [
                        {"channel_id": int(c["channel_id"]), "profile": str(c["profile"])}
                        for c in (hub.get("channels") or [])
                    ],
                }
                if hub
                else None
            ),
            "gpu": (
                {
                    "channels": [
                        {
                            "name": str(c["name"]),
                            "profile_uid": None if c.get("is_manual") else str(c.get("profile_uid") or "0"),
                            "speed_fixed": int(c["speed_fixed"]) if c.get("is_manual") and c.get("speed_fixed") is not None else None,
                        }
                        for c in (gpu.get("channels") or [])
                    ],
                }
                if gpu
                else None
            ),
        },
    }


def _capture_lighting(snap: dict[str, Any]) -> dict[str, Any]:
    lighting = snap.get("lighting") or {}
    master = lighting.get("master") or {}
    return {
        "lighting": {
            "master_rgb": list(master.get("rgb") or [0, 200, 255]),
            "master_brightness": int(master.get("brightness", 100)),
            "zones": [
                {
                    "id": str(z["id"]),
                    "source": str(z["source"]),
                    "on": bool(z.get("on")),
                    "mode": str(z.get("mode") or "static"),
                    "rgb": list(z.get("rgb") or master.get("rgb") or [0, 200, 255]),
                    "brightness": int(z.get("brightness", 100)),
                }
                for z in (lighting.get("zones") or [])
            ],
        },
    }


def _capture_by_kind(kind: ProfileKind, snap: dict[str, Any]) -> dict[str, Any]:
    return _capture_lighting(snap) if kind == "lighting" else _capture_cooling(snap)


def _summary_by_kind(kind: ProfileKind, entry: dict[str, Any]) -> str:
    return _lighting_summary(entry) if kind == "lighting" else _cooling_summary(entry)


async def create_profile(rig_state: RigState, body: RigProfileCreateIn) -> dict[str, Any]:
    snap = await snapshot(rig_state)
    if not snap["available"]:
        raise Unavailable("No Rig daemon is connected")
    list_k, active_k, dirty_k = _profile_keys(body.kind)
    prefs = _prefs()
    profiles = prefs.get(list_k) if isinstance(prefs.get(list_k), list) else []
    if len(profiles) >= MAX_PROFILES:
        raise ValueError(f"maximum of {MAX_PROFILES} {body.kind} profiles reached")
    existing_ids = {str(p.get("id")) for p in profiles if isinstance(p, dict)}
    pid = _slug_profile(body.name, existing_ids)
    captured = _capture_by_kind(body.kind, snap)
    entry = {"id": pid, "name": body.name, "updated_at": int(time.time()), **captured}
    profiles.append(entry)
    prefs[list_k] = profiles
    prefs[active_k] = pid
    prefs[dirty_k] = False
    _save_prefs(prefs)
    return {"ok": True, "profile": {"id": pid, "kind": body.kind, "name": body.name, "updated_at": entry["updated_at"], "summary": _summary_by_kind(body.kind, entry)}}


async def update_profile(rig_state: RigState, kind: ProfileKind, pid: str, body: RigProfileUpdateIn) -> dict[str, Any]:
    if not PROFILE_ID_RE.match(pid):
        raise LookupError(f"unknown {kind} profile: {pid}")
    list_k, active_k, dirty_k = _profile_keys(kind)
    prefs = _prefs()
    if kind == "lighting":
        _ensure_builtin_lighting_profiles(prefs)
    profiles = prefs.get(list_k) if isinstance(prefs.get(list_k), list) else []
    target = next((p for p in profiles if isinstance(p, dict) and p.get("id") == pid), None)
    if not target:
        raise LookupError(f"unknown {kind} profile: {pid}")
    snap = await snapshot(rig_state)
    if not snap["available"]:
        raise Unavailable("No Rig daemon is connected")
    captured = _capture_by_kind(kind, snap)
    target["name"] = body.name or str(target["name"])
    target["updated_at"] = int(time.time())
    target.update(captured)
    prefs[list_k] = profiles
    prefs[active_k] = pid
    prefs[dirty_k] = False
    _save_prefs(prefs)
    return {"ok": True, "profile": {"id": pid, "kind": kind, "name": target["name"], "updated_at": target["updated_at"], "summary": _summary_by_kind(kind, target)}}


def delete_profile(kind: ProfileKind, pid: str) -> dict[str, Any]:
    if not PROFILE_ID_RE.match(pid):
        raise LookupError(f"unknown {kind} profile: {pid}")
    list_k, active_k, dirty_k = _profile_keys(kind)
    prefs = _prefs()
    if kind == "lighting":
        _ensure_builtin_lighting_profiles(prefs)
    profiles = prefs.get(list_k) if isinstance(prefs.get(list_k), list) else []
    kept = [p for p in profiles if not (isinstance(p, dict) and p.get("id") == pid)]
    if len(kept) == len(profiles):
        raise LookupError(f"unknown {kind} profile: {pid}")
    prefs[list_k] = kept
    if prefs.get(active_k) == pid:
        prefs[active_k] = None
        prefs[dirty_k] = False
    _save_prefs(prefs)
    return {"ok": True}


async def apply_profile(rig_state: RigState, kind: ProfileKind, pid: str, fx: rig_fx.RigFxEngine | None = None) -> dict[str, Any]:
    if not PROFILE_ID_RE.match(pid):
        raise LookupError(f"unknown {kind} profile: {pid}")
    list_k, active_k, dirty_k = _profile_keys(kind)
    prefs = _prefs()
    if kind == "lighting":
        _ensure_builtin_lighting_profiles(prefs)
    profiles = prefs.get(list_k) if isinstance(prefs.get(list_k), list) else []
    prof = next((p for p in profiles if isinstance(p, dict) and p.get("id") == pid), None)
    if not prof:
        raise LookupError(f"unknown {kind} profile: {pid}")
    await _ensure_hydrated(rig_state)

    tasks: list[Any] = []

    if kind == "cooling":
        cooling = prof.get("cooling") or {}

        async def _apply_olh_cooling() -> None:
            async with rig_state.olh_lock:
                link_cfg = cooling.get("link_hub")
                if rig_state.hub_serial and isinstance(link_cfg, dict):
                    chs = [c for c in (link_cfg.get("channels") or []) if isinstance(c, dict)]
                    if any(c.get("profile") == MANUAL_LINK_PROFILE for c in chs):
                        await _set_manual_link_duty(
                            fans_duty=int(link_cfg.get("manual_fan_duty", 50)),
                            pump_duty=max(MIN_PUMP_DUTY, int(link_cfg.get("manual_pump_duty", 70))),
                        )
                    distinct = {str(c.get("profile")) for c in chs if c.get("profile")}
                    if len(distinct) == 1:
                        await _olh_request("POST", "/api/speed", json_body={
                            "deviceId": rig_state.hub_serial, "channelId": -1, "profile": next(iter(distinct)),
                        })
                    else:
                        for c in chs:
                            if c.get("profile"):
                                await _olh_request("POST", "/api/speed", json_body={
                                    "deviceId": rig_state.hub_serial, "channelId": int(c["channel_id"]), "profile": str(c["profile"]),
                                })

        async def _apply_cc_cooling() -> None:
            gpu_cfg = cooling.get("gpu")
            if not rig_state.gpu_uid or not isinstance(gpu_cfg, dict):
                return
            for c in (gpu_cfg.get("channels") or []):
                if not isinstance(c, dict):
                    continue
                cname = str(c.get("name") or "")
                if cname not in rig_state.gpu_channels:
                    continue
                if c.get("speed_fixed") is not None:
                    await _cc_request("PUT", f"/devices/{rig_state.gpu_uid}/settings/{cname}/manual", json_body={
                        "speed_fixed": int(c["speed_fixed"]),
                    })
                elif c.get("profile_uid") in (None, "0"):
                    await _cc_request("PUT", f"/devices/{rig_state.gpu_uid}/settings/{cname}/reset")
                else:
                    await _cc_request("PUT", f"/devices/{rig_state.gpu_uid}/settings/{cname}/profile", json_body={
                        "profile_uid": str(c["profile_uid"]),
                    })

        if rig_state.hub_serial:
            tasks.append(_apply_olh_cooling())
        if rig_state.gpu_uid:
            tasks.append(_apply_cc_cooling())
    else:
        lighting = prof.get("lighting") or {}
        layers = lighting.get("layers")
        # True multi-layer animated scene -> run via RigFxEngine across ALL 327+ LEDs!
        if isinstance(layers, list) and layers and fx is not None:
            olh_serials = [s for s in (rig_state.hub_serial, rig_state.k100_serial) if s]
            brt = int(lighting.get("master_brightness", prefs.get("master_brightness", 100)))
            spd = float(lighting.get("speed", 1.0))
            await fx.play(
                {"id": pid, "name": prof["name"], "layers": layers, "speed": spd},
                olh_serials=olh_serials,
                brightness=brt,
                speed=spd,
            )
            prefs[active_k] = pid
            prefs[dirty_k] = False
            fam = _family_for_lighting_profile(pid, str(prof.get("name") or ""))
            if fam:
                tl = prefs.setdefault("theme_lighting", {})
                if isinstance(tl, dict):
                    tl[fam] = pid
            _save_prefs(prefs)
            return {"ok": True, "profile": {"id": pid, "kind": kind, "name": prof["name"]}, "warnings": []}

        if fx and fx.active:
            await fx.stop(release_olh=True)

        zones_pref = prefs.setdefault("zones", {})
        if not isinstance(zones_pref, dict):
            zones_pref = {}
            prefs["zones"] = zones_pref
        if isinstance(lighting.get("master_rgb"), list) and len(lighting["master_rgb"]) == 3:
            prefs["master_rgb"] = list(lighting["master_rgb"])
        if isinstance(lighting.get("master_brightness"), (int, float)):
            prefs["master_brightness"] = int(lighting["master_brightness"])
        saved_zones = [z for z in (lighting.get("zones") or []) if isinstance(z, dict) and z.get("id")]

        async def _apply_olh_rgb() -> None:
            async with rig_state.olh_lock:
                for z in saved_zones:
                    zid = str(z["id"])
                    if not zid.startswith("olh:"):
                        continue
                    serial = zid.split(":", 1)[1]
                    if serial not in {rig_state.hub_serial, rig_state.k100_serial}:
                        continue
                    zpref = zones_pref.setdefault(zid, {})
                    z_rgb = list(z["rgb"]) if isinstance(z.get("rgb"), list) and len(z["rgb"]) == 3 else None
                    z_end = list(z["end_rgb"]) if isinstance(z.get("end_rgb"), list) and len(z["end_rgb"]) == 3 else None
                    z_grad = [list(c) for c in z["gradient"] if isinstance(c, list) and len(c) == 3] if isinstance(z.get("gradient"), list) else None
                    z_brt = int(z.get("brightness", 100))
                    z_mode = str(z.get("mode") or "static")
                    z_speed = float(z.get("speed") or 4)
                    z_on = bool(z.get("on"))
                    if z_rgb:
                        zpref["rgb"] = z_rgb
                    zpref["brightness"] = z_brt
                    if not z_on or z_mode.lower() == "off":
                        await _set_olh_rgb(serial, RgbIn(target=zid, on=False))
                    elif z_end or (z_grad and len(z_grad) >= 2):
                        await _set_olh_effect(
                            serial, mode=z_mode, start_rgb=z_rgb, end_rgb=z_end, gradient=z_grad, speed=z_speed, brightness=z_brt,
                        )
                    elif z_mode.lower() == "static" and z_rgb:
                        await _set_olh_rgb(serial, RgbIn(target=zid, on=True, rgb=z_rgb, brightness=z_brt))
                    else:
                        await _set_olh_rgb(serial, RgbIn(target=zid, on=True, mode=z_mode, brightness=z_brt))

        async def _apply_orgb() -> None:
            async with rig_state.lock:
                for z in saved_zones:
                    zid = str(z["id"])
                    if not zid.startswith("orgb:"):
                        continue
                    idxs = rig_state.orgb_zones.get(zid)
                    if not idxs:
                        continue
                    z_rgb = list(z["rgb"]) if isinstance(z.get("rgb"), list) and len(z["rgb"]) == 3 else list(prefs.get("master_rgb") or [0, 200, 255])
                    z_grad = [list(c) for c in z["gradient"] if isinstance(c, list) and len(c) == 3] if isinstance(z.get("gradient"), list) else None
                    z_brt = int(z.get("brightness", 100))
                    z_on = bool(z.get("on"))
                    z_mode = str(z.get("mode") or "Direct")
                    zpref = zones_pref.setdefault(zid, {})
                    zpref["rgb"] = z_rgb
                    zpref["brightness"] = z_brt
                    zpref["on"] = z_on
                    off = (not z_on) or z_mode.lower() == "off" or z_brt == 0
                    if not off and z_grad and len(z_grad) >= 2 and z_mode.lower() in ("direct", "static", "wave", "gradient"):
                        stops = [_srgb_to_led(c, z_brt) for c in z_grad]
                        await openrgb.apply_gradient(config.OPENRGB_HOST, config.OPENRGB_PORT, idxs, stops)
                    else:
                        scaled = _srgb_to_led(z_rgb, z_brt)
                        await openrgb.apply_color(
                            config.OPENRGB_HOST, config.OPENRGB_PORT, idxs, scaled, off=off, mode_name=None if off else z_mode,
                        )

        if rig_state.hub_serial or rig_state.k100_serial:
            tasks.append(_apply_olh_rgb())
        if rig_state.orgb_zones:
            tasks.append(_apply_orgb())

    if not tasks:
        raise Unavailable(f"No {kind} daemon is connected")
    results = await asyncio.gather(*tasks, return_exceptions=True)
    errors = [str(r) for r in results if isinstance(r, Exception)]
    if errors and len(errors) == len(results):
        raise Unavailable(errors[0])
    prefs[active_k] = pid
    prefs[dirty_k] = False
    if kind == "lighting":
        fam = _family_for_lighting_profile(pid, str(prof.get("name") or ""))
        if fam:
            tl = prefs.setdefault("theme_lighting", {})
            if isinstance(tl, dict):
                tl[fam] = pid
    _save_prefs(prefs)
    rig_state.invalidate_cache(olh=True, cc=(kind == "cooling"), orgb=(kind == "lighting"))
    return {"ok": True, "profile": {"id": pid, "kind": kind, "name": prof["name"]}, "warnings": errors}


async def control_fx(fx: rig_fx.RigFxEngine, body: FxCommandIn) -> dict[str, Any]:
    if body.action == "stop":
        await fx.stop(release_olh=True)
        return {"ok": True, "fx": fx.status()}
    fx.set_params(speed=body.speed, brightness=body.brightness, reactive=body.reactive)
    prefs = _prefs()
    if body.brightness is not None:
        prefs["master_brightness"] = body.brightness
    if body.speed is not None and prefs.get("active_lighting_profile"):
        for p in prefs.get("lighting_profiles") or []:
            if isinstance(p, dict) and p.get("id") == prefs["active_lighting_profile"] and isinstance(p.get("lighting"), dict):
                p["lighting"]["speed"] = body.speed
    _save_prefs(prefs)
    return {"ok": True, "fx": fx.status()}


async def import_cueprofile(
    rig_state: RigState,
    raw_xml: bytes,
    *,
    filename: str = "iCUE Theme",
    apply_now: bool = True,
    fx: rig_fx.RigFxEngine | None = None,
) -> dict[str, Any]:
    """Import a Corsair .cueprofile XML file as a true multi-layer Lighting profile (never touches cooling)."""
    fallback = re.sub(r"\.cueprofile$|\.xml$", "", filename.strip(), flags=re.I)[:40] or "iCUE Theme"
    parsed = cueprofile.parse_cueprofile(raw_xml, fallback_name=fallback)
    await _ensure_hydrated(rig_state)

    list_k, active_k, dirty_k = _profile_keys("lighting")
    prefs = _prefs()
    profiles = prefs.get(list_k) if isinstance(prefs.get(list_k), list) else []

    # Re-importing the same theme name upgrades it in place instead of cluttering duplicates.
    base_slug = re.sub(r"[^a-z0-9]+", "-", parsed["name"].strip().lower()).strip("-")[:36] or "profile"
    existing_idx = next((i for i, p in enumerate(profiles) if isinstance(p, dict) and p.get("id") == base_slug), None)
    if existing_idx is None and len(profiles) >= MAX_PROFILES:
        raise ValueError(f"maximum of {MAX_PROFILES} lighting profiles reached")
    pid = base_slug
    entry = {
        "id": pid,
        "name": parsed["name"],
        "updated_at": int(time.time()),
        "lighting": {
            "master_rgb": list(parsed["master_rgb"]),
            "master_brightness": int(prefs.get("master_brightness", 100)),
            "gradient": [list(c) for c in parsed["gradient"]],
            "layers": parsed["layers"],
            "speed": 1.0,
        },
    }
    if existing_idx is not None:
        profiles[existing_idx] = entry
    else:
        profiles.append(entry)
    prefs[list_k] = profiles
    _save_prefs(prefs)

    warnings: list[str] = []
    if apply_now and fx is not None:
        res = await apply_profile(rig_state, "lighting", pid, fx=fx)
        warnings = res.get("warnings") or []
    else:
        prefs[active_k] = pid
        prefs[dirty_k] = False
        _save_prefs(prefs)
    return {
        "ok": True,
        "profile": {
            "id": pid, "kind": "lighting", "name": parsed["name"],
            "summary": _lighting_summary(entry), "gradient": parsed["gradient"], "layered": True,
            "layer_count": len(parsed["layers"]),
        },
        "warnings": warnings,
    }
