"""Validation for everything the owner can edit in Settings. Nothing here trusts the browser: URLs must be
http(s), icons must exist in the sprite, commands become argument lists (never shell strings), env names are
constrained."""
from __future__ import annotations

import os
import re
import shlex
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, field_validator

# Must match the symbols in web/js/icons.js.
ICONS = ["globe", "film", "router", "disc", "bolt", "play", "term", "chip", "server", "cards", "heart",
         "news", "cal", "grid", "home", "bin", "star", "radar", "alert", "pin", "wave", "spark", "tool", "spade", "printer", "gamepad", "bulb", "lamp", "fan", "alarm", "padd", "unreal", "starship"]
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,60}$")


def http_url(value: str, *, field: str = "url", allow_placeholders: bool = False) -> str:
    probe = value.replace("{host}", "host").replace("{ip}", "0.0.0.0") if allow_placeholders else value
    parts = urlsplit(probe)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"{field} must be a full http:// or https:// address")
    try:
        httpx.URL(probe.strip())                    # catches what urlsplit lets through: http://192.168.0.999/, http://nas:80a/
    except httpx.InvalidURL as exc:
        raise ValueError(f"{field} isn't a usable address ({exc})") from None
    return value.strip()


class OpenLinkIn(BaseModel):
    url: str = Field(max_length=2000)

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        return http_url(v)


class LinkIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    subtitle: str = Field("", max_length=80)
    url: str = Field(max_length=500)
    icon: str = "globe"
    health_url: str | None = Field(None, max_length=500)
    is_primary: bool = False
    show_guest: bool = False
    tier: Literal["main", "more"] = "main"
    pinned: bool | None = None          # None = leave unchanged (so older clients can't accidentally unpin)
    for_media: bool = False             # this link's url is what the Media page embeds — at most one at a time
    for_music: bool = False             # same idea, for the Companion page — independent of for_media
    for_sql: bool = False               # same idea, for the SQL DB page — independent of the other two
    for_ai: bool = False                # same idea, for the Odysseus page — independent of the other three
    for_house: bool = False             # same idea, for the House page (Home Improvements)
    for_casino: bool = False            # same idea, for the Casino page (Casino World)
    for_labels: bool = False            # same idea, for the Labels page (ZebraLab)
    for_holodeck: bool = False          # same idea, for the Holodeck page (retro games emulator)
    for_lab: bool = False               # same idea, for the HomeLab page (Home Assistant)
    for_sensors: bool = False           # same idea, for the Sensors page (Rust Fleet, :8730)
    for_vitals: bool = False            # same idea, for the Vitals page (Vitals, :8740)
    for_mtg: bool = False               # same idea, for the MTG page (MTG Companion, :8750)
    for_starbridge: bool = False        # same idea, for the StarBridge page (Star Citizen telemetry, :8780)

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        return http_url(v)

    @field_validator("health_url")
    @classmethod
    def _health(cls, v: str | None) -> str | None:
        return http_url(v, field="health check address") if v and v.strip() else None

    @field_validator("icon")
    @classmethod
    def _icon(cls, v: str) -> str:
        if v not in ICONS:
            raise ValueError(f"icon must be one of: {', '.join(ICONS)}")
        return v

    @field_validator("name", "subtitle")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    description: str = Field("", max_length=120)
    kind: Literal["web", "desktop"] = "web"
    url: str | None = Field(None, max_length=500)          # may contain {host} / {ip}
    port: int | None = Field(None, ge=1, le=65535)
    cwd: str = Field(min_length=1, max_length=500)
    command: str = Field(min_length=1, max_length=1000)     # parsed with shlex into an argv list; never run through a shell
    env: dict[str, str] = Field(default_factory=dict)
    lan_visible: bool = True
    enabled: bool = True
    pinned: bool | None = None
    for_music: bool | None = None   # the Companion page embeds this project (None = leave unchanged)
    for_sql: bool | None = None     # the SQL DB page embeds this project
    show_projects: bool = True     # the Projects card (start/stop); a standalone app with nothing to "stop" might turn this off
    show_launchpad: bool = False
    autostart: bool = False   # started once per boot, and one of the Services card's Start all / Stop all (app/autostart.py)
    icon: str = ""       # "" = a sensible default for its kind, chosen client-side; otherwise must be a real icon

    @field_validator("url")
    @classmethod
    def _url(cls, v: str | None) -> str | None:
        return http_url(v, allow_placeholders=True) if v and v.strip() else None

    @field_validator("icon")
    @classmethod
    def _icon(cls, v: str) -> str:
        if v and v not in ICONS:
            raise ValueError(f"icon must be one of: {', '.join(ICONS)}")
        return v

    @field_validator("cwd")
    @classmethod
    def _cwd(cls, v: str) -> str:
        if not os.path.isabs(v.strip()):
            raise ValueError("working directory must be an absolute path")
        return v.strip()

    @field_validator("command")
    @classmethod
    def _command(cls, v: str) -> str:
        try:
            argv = shlex.split(v)
        except ValueError as exc:
            raise ValueError(f"can't parse the command: {exc}")
        if not argv or len(argv) > 60:
            raise ValueError("command needs 1–60 arguments")
        return v.strip()

    @field_validator("env")
    @classmethod
    def _env(cls, v: dict[str, str]) -> dict[str, str]:
        if len(v) > 30:
            raise ValueError("too many environment variables")
        for key, val in v.items():
            if not ENV_RE.match(key):
                raise ValueError(f"bad environment variable name: {key!r}")
            if len(val) > 500 or "\n" in val:
                raise ValueError(f"bad value for {key}")
        return v

    def argv(self) -> list[str]:
        return shlex.split(self.command)


class ProjectCreate(ProjectIn):
    slug: str

    @field_validator("slug")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not SLUG_RE.match(v):
            raise ValueError("id must be lowercase letters, digits and dashes (it names the systemd unit)")
        return v


# What vncviewer takes as a server (KRDC gets the same, turned into a vnc:// URL by procs.viewer_argv): host, host:display, host::port, or [IPv6] with either. It's passed as one argv
# entry (never through a shell); the leading-character rule stops it being read as one of vncviewer's own -options.
SSH_USER_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,31}$")
VNC_ADDRESS_RE = re.compile(r"^[A-Za-z0-9\[][A-Za-z0-9.\-:\[\]]{0,252}$")


class RemoteHostIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    address: str = Field(min_length=1, max_length=253)
    viewer: Literal["krdc", "tigervnc", "none"] = "krdc"   # KRDC scales to its window; TigerVNC for servers KRDC can't log in to; none = monitoring only
    ssh_user: str = Field("", max_length=32)       # blank = not watched by Monitoring (app/machines.py)
    always_on: bool = False                        # off for a while = a reminder
    mac: str = Field("", max_length=32)            # Wake-on-LAN: blank = the tile can't wake it (app/wol.py)

    @field_validator("mac")
    @classmethod
    def _mac(cls, v: str) -> str:
        digits = re.sub(r"[\s:.-]", "", v).lower()
        if not digits:
            return ""
        if not re.fullmatch(r"[0-9a-f]{12}", digits):
            raise ValueError("MAC address should look like bc:ae:c5:6f:cc:aa")
        return ":".join(digits[i:i + 2] for i in range(0, 12, 2))

    @field_validator("ssh_user")
    @classmethod
    def _ssh_user(cls, v: str) -> str:
        v = v.strip()
        if v and not SSH_USER_RE.match(v):   # goes into ssh's argv as user@host: no spaces, no leading dash
            raise ValueError("SSH user should be a plain account name, like mike or admin")
        return v

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return v.strip()

    @field_validator("address")
    @classmethod
    def _address(cls, v: str) -> str:
        v = v.strip()
        if not VNC_ADDRESS_RE.match(v):
            raise ValueError("address should be a host name or IP address, optionally with :display or ::port")
        return v


class PinIn(BaseModel):
    pinned: bool


class LaunchpadIn(BaseModel):
    show: bool


class IdList(BaseModel):
    ids: list[Any] = Field(max_length=200)


TV_PANELS = ("bins", "diary", "gigs")
TV_DEFAULTS: dict[str, Any] = {"panels": ["bins"], "rotate_seconds": 12, "show_alerts": True}


class AlertKeyIn(BaseModel):
    key: str = Field(min_length=1, max_length=400)


class AlertSettingsIn(BaseModel):
    """Settings → Notifications: which of the newer reminder kinds show, and how many top artists count for 'fresh'."""
    releases: bool = True
    f1: bool = True
    onsale: bool = True
    fresh: bool = True
    down: bool = True
    machines: bool = True
    top_artists: int = Field(50, ge=1, le=500)


class PushRegisterIn(BaseModel):
    """Enrolled Android app registering or refreshing its FCM device token."""
    token: str = Field(min_length=20, max_length=512)
    platform: Literal["android"] = "android"

    @field_validator("token")
    @classmethod
    def _token(cls, v: str) -> str:
        s = v.strip()
        if len(s) < 20 or any(ord(c) < 32 or c.isspace() for c in s):
            raise ValueError("Invalid push token.")
        return s


class PushSettingsIn(BaseModel):
    """Settings → Widgets → Android push notifications."""
    enabled: bool = True
    onsale: bool = True
    radar_new: bool = True
    gig_day: bool = False
    bins: bool = False
    f1: bool = False
    releases: bool = False
    vinyl: bool = False
    down: bool = False
    machines: bool = False
    onsale_lead_min: int = Field(15, ge=5, le=120)
    morning_hour: int = Field(8, ge=0, le=23)
    quiet_start: int = Field(23, ge=0, le=23)
    quiet_end: int = Field(8, ge=0, le=23)


class NavPageIn(BaseModel):
    id: str = Field(min_length=1, max_length=20)
    label: str = Field("", max_length=16)
    phone: bool = True
    rail: bool = True
    group: str | None = Field(None, max_length=20)      # "" = no group; None = keep its default


class NavGroupIn(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9-]{1,20}$")
    label: str = Field(min_length=1, max_length=16)


class NavigationIn(BaseModel):
    """Settings → Navigation: every page in its new order, with its name ("" = the default), whether phones get a tab,
    whether the desktop rail shows it and its rail group; and the rail's groups in order (None = leave them as they are).
    `profile_id` saves it for that profile; `device` saves it as this device's own legacy set instead."""
    pages: list[NavPageIn] = Field(max_length=30)
    groups: list[NavGroupIn] | None = Field(None, max_length=8)
    device: bool = False
    profile_id: str | None = Field(None, max_length=40)

    @field_validator("pages")
    @classmethod
    def _unique(cls, v: list[NavPageIn]) -> list[NavPageIn]:
        seen: set[str] = set()
        return [p for p in v if not (p.id in seen or seen.add(p.id))]


class HomeCardSlotIn(BaseModel):
    id: str = Field(min_length=1, max_length=24)
    span: int = Field(0, ge=0, le=12)


class HomeRowIn(BaseModel):
    height: float = Field(1.0, ge=0.5, le=2.5)
    cards: list[HomeCardSlotIn] = Field(min_length=1, max_length=6)


class ProfileHeaderIn(BaseModel):
    show_host: bool = True
    show_readout: bool = True
    show_volume: bool = True
    show_bookmarks: bool = True


class ProfileHomeIn(BaseModel):
    rows: list[HomeRowIn] = Field(min_length=1, max_length=4)
    show_monitoring_card: bool = True


class ProfileIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    rail: Literal["left", "right"] = "left"
    header: ProfileHeaderIn = Field(default_factory=ProfileHeaderIn)
    home: ProfileHomeIn
    look_sync_group: str = Field("", max_length=32)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("Profile name is required.")
        return s


class ProfileCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    template: str | None = Field(None, max_length=32)
    copy_from: str | None = Field(None, max_length=40)
    rail: Literal["left", "right"] | None = None
    header: ProfileHeaderIn | None = None
    home: ProfileHomeIn | None = None
    look_sync_group: str | None = Field(None, max_length=32)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("Profile name is required.")
        return s


class SyncLookIn(BaseModel):
    mode: Literal["day", "night"]
    theme: Literal["citadel", "lcars", "lcars25", "borg"]
    style: str = Field("standard", min_length=1, max_length=40)
    motion: Literal["off", "calm", "lively"] | None = None
    overlay: Literal["scan", "none", "vignette", "dots", "bands", "tint"] | None = None


class ScreensIn(BaseModel):
    panels: list[Literal["bins", "diary", "gigs"]] = Field(default_factory=list, max_length=6)
    rotate_seconds: int = Field(12, ge=5, le=300)
    show_alerts: bool = True

    @field_validator("panels")
    @classmethod
    def _unique(cls, v: list[str]) -> list[str]:
        return list(dict.fromkeys(v))
