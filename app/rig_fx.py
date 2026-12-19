"""Multi-layer synchronized RGB compositor for Gaming (app.state.rig_fx).

Renders true stacked alpha-blended and additive animation layers (solid backdrops, opposing waves,
twinkling rain/starlight, fast warp streaks, flowing multi-stop gradients, pulses, visors, rainbows)
at ~25 FPS across every RGB LED on Gaming simultaneously:
  - OpenLinkHub OpenRGB target server (127.0.0.1:6743): Corsair K100 (165 LEDs) + iCUE LINK Hub (130 LEDs)
  - OpenRGB server (127.0.0.1:6742): Vengeance RAM (20 LEDs), RTX 3080 Ti (5), ASUS B550-F (5), G903 (2)

All compositing happens in linear light (sRGB colours are gamma-decoded once when loading a scene) so
dark moody backdrops stay deep and vivid additive sparkles never wash out toward white.

Lifecycle: created fresh per FastAPI lifespan and stored on app.state.rig_fx. Never connects to real
hardware under HUB_NO_FETCH=1.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import glob
import logging
import math
import os
import random
import struct
import time
from typing import Any

import httpx

from . import config, openrgb

log = logging.getLogger("hub.rig_fx")

FPS = 15.0
FRAME_DT = 1.0 / FPS

# Precomputed sine lookup table (1024 entries over 0..1 turn) to avoid per-LED math.sin() calls.
_SIN_N = 1024
_SIN_MASK = _SIN_N - 1
_SIN_LUT = [0.5 + 0.5 * math.sin((i / _SIN_N) * math.tau) for i in range(_SIN_N)]

# Per-device minimum write interval (seconds).
# CRITICAL: NVIDIA GPU RGB uses the GPU's slow I2C bus (/dev/i2c-1), which holds a kernel driver lock
# that stalls kwin_wayland and every GPU process if polled continuously. GPU RGB is written ONCE per
# scene/brightness change (None = static once), RAM SMBus is paced gently (~2.5 FPS), USB HID stays smooth.
KIND_INTERVAL: dict[str, float | None] = {
    "fans": 0.066,         # 15 FPS via OpenLinkHub USB HID
    "keyboard": 0.066,     # 15 FPS via OpenLinkHub USB HID
    "motherboard": 0.14,   # ~7 FPS via ASUS AURA USB HID
    "mouse": 0.25,         # 4 FPS via Logitech HID
    "ram": 0.40,           # 2.5 FPS via AMD PIIX4 SMBus (keeps openrgb CPU tiny)
    "gpu": None,           # ONCE per scene/brightness change (never contend with NVIDIA driver I2C lock!)
}


def _srgb_to_lin(rgb: list[int] | tuple[int, int, int]) -> tuple[float, float, float]:
    """Convert 0..255 sRGB to 0..1 LED intensity (gamma 1.8 keeps dark moody hues visible without white-wash)."""
    return (
        (max(0, min(255, int(rgb[0]))) / 255.0) ** 1.8,
        (max(0, min(255, int(rgb[1]))) / 255.0) ** 1.8,
        (max(0, min(255, int(rgb[2]))) / 255.0) ** 1.8,
    )


def _hsv_to_lin(h: float, s: float, v: float) -> tuple[float, float, float]:
    h = (h % 1.0) * 6.0
    i = int(h)
    f = h - i
    p = v * (1.0 - s)
    q = v * (1.0 - f * s)
    t = v * (1.0 - (1.0 - f) * s)
    if i == 0:
        r, g, b = v, t, p
    elif i == 1:
        r, g, b = q, v, p
    elif i == 2:
        r, g, b = p, v, t
    elif i == 3:
        r, g, b = p, q, v
    elif i == 4:
        r, g, b = t, p, v
    else:
        r, g, b = v, p, q
    return (r ** 2.2, g ** 2.2, b ** 2.2)


def _sample_stops(stops: list[tuple[float, float, float]], u: float) -> tuple[float, float, float]:
    n = len(stops)
    if n == 0:
        return (0.0, 0.0, 0.0)
    if n == 1:
        return stops[0]
    pos = (u % 1.0) * n
    i0 = int(pos) % n
    i1 = (i0 + 1) % n
    t = pos - int(pos)
    c0, c1 = stops[i0], stops[i1]
    return (
        c0[0] + (c1[0] - c0[0]) * t,
        c0[1] + (c1[1] - c0[1]) * t,
        c0[2] + (c1[2] - c0[2]) * t,
    )


# Standard Linux EV_KEY keycode -> OpenRGB keyboard LED name (matched case-insensitively on K100).
_EVDEV_TO_ORGB: dict[int, str] = {
    1: "Key: Escape",
    2: "Key: 1", 3: "Key: 2", 4: "Key: 3", 5: "Key: 4", 6: "Key: 5",
    7: "Key: 6", 8: "Key: 7", 9: "Key: 8", 10: "Key: 9", 11: "Key: 0",
    12: "Key: -", 13: "Key: =", 14: "Key: Backspace", 15: "Key: Tab",
    16: "Key: Q", 17: "Key: W", 18: "Key: E", 19: "Key: R", 20: "Key: T",
    21: "Key: Y", 22: "Key: U", 23: "Key: I", 24: "Key: O", 25: "Key: P",
    26: "Key: [", 27: "Key: ]", 28: "Key: Enter", 29: "Key: Left Control",
    30: "Key: A", 31: "Key: S", 32: "Key: D", 33: "Key: F", 34: "Key: G",
    35: "Key: H", 36: "Key: J", 37: "Key: K", 38: "Key: L",
    39: "Key: ;", 40: "Key: '", 41: "Key: `", 42: "Key: Left Shift", 43: "Key: \\",
    44: "Key: Z", 45: "Key: X", 46: "Key: C", 47: "Key: V", 48: "Key: B",
    49: "Key: N", 50: "Key: M", 51: "Key: ,", 52: "Key: .", 53: "Key: /",
    54: "Key: Right Shift", 55: "Key: Number Pad *", 56: "Key: Left Alt",
    57: "Key: Space", 58: "Key: Caps Lock",
    59: "Key: F1", 60: "Key: F2", 61: "Key: F3", 62: "Key: F4", 63: "Key: F5",
    64: "Key: F6", 65: "Key: F7", 66: "Key: F8", 67: "Key: F9", 68: "Key: F10",
    69: "Key: Num Lock", 70: "Key: Scroll Lock",
    71: "Key: Number Pad 7", 72: "Key: Number Pad 8", 73: "Key: Number Pad 9",
    74: "Key: Number Pad -", 75: "Key: Number Pad 4", 76: "Key: Number Pad 5",
    77: "Key: Number Pad 6", 78: "Key: Number Pad +", 79: "Key: Number Pad 1",
    80: "Key: Number Pad 2", 81: "Key: Number Pad 3", 82: "Key: Number Pad 0",
    83: "Key: Number Pad .", 86: "Key: Left Shift",
    87: "Key: F11", 88: "Key: F12",
    96: "Key: Number Pad Enter", 97: "Key: Right Control", 98: "Key: Number Pad /",
    99: "Key: Print Screen", 100: "Key: Right Alt",
    102: "Key: Home", 103: "Key: Up Arrow", 104: "Key: Page Up",
    105: "Key: Left Arrow", 106: "Key: Right Arrow", 107: "Key: End",
    108: "Key: Down Arrow", 109: "Key: Page Down", 110: "Key: Insert", 111: "Key: Delete",
    113: "Key: Media Mute", 119: "Key: Pause/Break",
    125: "Key: Left Windows", 126: "Key: Right Fn", 127: "Key: Menu",
    163: "Key: Media Next", 164: "Key: Media Play/Pause",
    165: "Key: Media Previous", 166: "Key: Media Stop",
}

_INPUT_EVENT_FMT = "llHHI"
_INPUT_EVENT_SZ = struct.calcsize(_INPUT_EVENT_FMT)
_REACTIVE_TYPES = frozenset({"keypress", "keyripple"})


class _KeyInputWatcher:
    """Event-driven non-blocking Linux evdev reader for Corsair K100 key presses (0% CPU when idle).

    Keycodes are mapped strictly in memory to LED coordinates and discarded immediately; never logged or stored.
    """

    def __init__(self, on_key: Any) -> None:
        self._on_key = on_key
        self._fd: int | None = None
        self._last_try: float = 0.0

    @property
    def connected(self) -> bool:
        return self._fd is not None

    def ensure_open(self) -> bool:
        if self._fd is not None:
            return True
        now = time.monotonic()
        if now - self._last_try < 5.0:
            return False
        self._last_try = now
        paths = sorted(glob.glob("/dev/input/by-id/*K100*-event-kbd")) or sorted(glob.glob("/dev/input/by-id/*Corsair*-event-kbd"))
        for p in paths:
            try:
                fd = os.open(p, os.O_RDONLY | os.O_NONBLOCK)
                asyncio.get_running_loop().add_reader(fd, self._read_available)
                self._fd = fd
                return True
            except OSError:
                continue
        return False

    def _read_available(self) -> None:
        fd = self._fd
        if fd is None:
            return
        try:
            data = os.read(fd, _INPUT_EVENT_SZ * 64)
            if not data:
                self.close()
                return
            for off in range(0, len(data) - _INPUT_EVENT_SZ + 1, _INPUT_EVENT_SZ):
                _, _, ev_type, code, value = struct.unpack_from(_INPUT_EVENT_FMT, data, off)
                if ev_type == 1 and value == 1:  # EV_KEY press (ignore repeat/release)
                    self._on_key(code)
        except BlockingIOError:
            return
        except OSError:
            self.close()

    def close(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is not None:
            try:
                asyncio.get_running_loop().remove_reader(fd)
            except Exception:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


@dataclass
class _TargetDevice:
    server: str              # "olh" | "orgb"
    index: int
    kind: str                # "fans" | "keyboard" | "ram" | "gpu" | "motherboard" | "mouse" | "other"
    name: str
    led_count: int
    # Per-LED normalized position (u in 0..1 within its physical zone/fan + phase offset per zone)
    led_u: list[float]
    led_phase: list[float]
    # Optional 2D keyboard geometry & evdev keycode -> LED index mapping for reactive typing layers
    led_xy: list[tuple[float, float] | None] = field(default_factory=list)
    key_to_led: dict[int, int] = field(default_factory=dict)
    # Preallocated packet buffer: 16-byte ORGB hdr + 4-byte data_size + 2-byte count + 4*N RGBA
    pkt: bytearray = field(default_factory=bytearray)
    prev_pkt: bytearray = field(default_factory=bytearray)
    last_sent: float = -1e9
    sent_version: int = -1

    def __post_init__(self) -> None:
        body_len = 4 + 2 + 4 * self.led_count
        self.pkt = bytearray(16 + body_len)
        struct.pack_into("<4sIII", self.pkt, 0, openrgb.MAGIC, self.index, openrgb.PKT_UPDATE_LEDS, body_len)
        struct.pack_into("<IH", self.pkt, 16, body_len, self.led_count)


def _build_key_map(dev: openrgb.OpenRGBDevice) -> tuple[list[tuple[float, float] | None], dict[int, int]]:
    n = max(1, dev.led_count)
    coords = dev.led_coords or {}
    led_xy: list[tuple[float, float] | None] = [coords.get(i) for i in range(n)]
    by_name: dict[str, int] = {}
    for i, nm in enumerate(dev.led_names or []):
        if nm:
            by_name.setdefault(nm.strip().lower(), i)
    key_to_led: dict[int, int] = {}
    for code, orgb_name in _EVDEV_TO_ORGB.items():
        idx = by_name.get(orgb_name.lower())
        if idx is not None and idx < n:
            key_to_led[code] = idx
    return led_xy, key_to_led


@dataclass
class _CompiledLayer:
    ltype: str
    target: str              # "all" or a device kind ("fans", "keyboard", ...)
    blend: str               # "alpha" | "add"
    opacity: float
    speed: float
    direction: float         # +1.0 or -1.0
    width: float
    spread: float
    density: float
    tail: float
    c1: tuple[float, float, float]
    c2: tuple[float, float, float]
    stops: list[tuple[float, float, float]]


def _compile_layer(raw: dict[str, Any]) -> _CompiledLayer:
    ltype = str(raw.get("type") or "solid").lower()
    c1 = _srgb_to_lin(raw.get("color") or [0, 200, 255])
    c2 = _srgb_to_lin(raw.get("color2") or raw.get("tail_color") or raw.get("color") or [0, 200, 255])
    raw_stops = raw.get("stops") or []
    stops = [_srgb_to_lin(s) for s in raw_stops if isinstance(s, (list, tuple)) and len(s) == 3]
    if not stops:
        stops = [c1, c2] if raw.get("color2") else [c1]
    return _CompiledLayer(
        ltype=ltype,
        target=str(raw.get("target") or "all").lower(),
        blend="add" if str(raw.get("blend") or ("add" if ltype in ("rain", "streak", "visor", "matrix", "surge", "keypress", "keyripple") else "alpha")).lower() == "add" else "alpha",
        opacity=max(0.0, min(1.0, float(raw.get("opacity", 1.0)))),
        speed=max(0.05, min(6.0, float(raw.get("speed", 1.0)))),
        direction=-1.0 if float(raw.get("direction", 1.0)) < 0 else 1.0,
        width=max(0.04, min(1.0, float(raw.get("width", 0.35)))),
        spread=max(0.1, min(4.0, float(raw.get("spread", 1.0)))),
        density=max(0.01, min(1.0, float(raw.get("density", 0.25)))),
        tail=max(0.05, min(2.0, float(raw.get("tail", 0.45)))),
        c1=c1,
        c2=c2,
        stops=stops,
    )


def _build_led_coords(dev: openrgb.OpenRGBDevice) -> tuple[list[float], list[float]]:
    """Assign smooth per-LED normalized coordinates u (0..1) and per-zone phase offsets."""
    n = max(1, dev.led_count)
    led_u: list[float] = []
    led_phase: list[float] = []
    zones = [(zn, zc) for zn, zc in (dev.zones or []) if zc > 0]
    if zones and sum(zc for _, zc in zones) == n:
        for z_idx, (_, zc) in enumerate(zones):
            phase = z_idx * 0.17
            denom = max(1, zc - 1) if zc > 1 else 1
            for i in range(zc):
                led_u.append(i / denom)
                led_phase.append(phase)
    else:
        denom = max(1, n - 1) if n > 1 else 1
        for i in range(n):
            led_u.append(i / denom)
            led_phase.append(0.0)
    return led_u, led_phase


def _dev_kind(server: str, dev: openrgb.OpenRGBDevice) -> str:
    if server == "olh":
        return "keyboard" if dev.device_type == "keyboard" or "k100" in dev.name.lower() else "fans"
    return dev.device_type


def render_frame(
    devices: list[_TargetDevice],
    layers: list[_CompiledLayer],
    t: float,
    dt: float,
    brightness: float,
    rain_state: dict[tuple[str, int, int], list[float]],
    streak_state: dict[tuple[str, int, int], list[list[float]]],
    rng: random.Random,
    *,
    key_state: dict[str, Any] | None = None,
    real_dt: float | None = None,
) -> None:
    """Composite all layers into each device's preallocated OpenRGB UPDATELEDS packet."""
    brt = max(0.0, min(1.0, brightness))
    k_dt = dt if real_dt is None else real_dt
    for dev in devices:
        n = dev.led_count
        rr = [0.0] * n
        gg = [0.0] * n
        bb = [0.0] * n
        u_arr = dev.led_u
        ph_arr = dev.led_phase

        for l_idx, L in enumerate(layers):
            if L.target != "all" and L.target != dev.kind:
                continue
            op = L.opacity
            if op <= 0.0:
                continue
            add_mode = L.blend == "add"
            lt = L.ltype

            if lt == "solid":
                sr, sg, sb = L.c1
                if add_mode:
                    sr *= op; sg *= op; sb *= op
                    for i in range(n):
                        rr[i] = min(1.0, rr[i] + sr)
                        gg[i] = min(1.0, gg[i] + sg)
                        bb[i] = min(1.0, bb[i] + sb)
                else:
                    inv = 1.0 - op
                    sr *= op; sg *= op; sb *= op
                    for i in range(n):
                        rr[i] = rr[i] * inv + sr
                        gg[i] = gg[i] * inv + sg
                        bb[i] = bb[i] * inv + sb

            elif lt == "gradient":
                shift = t * L.speed * 0.22 * L.direction
                spread = L.spread
                stops = L.stops
                for i in range(n):
                    sr, sg, sb = _sample_stops(stops, u_arr[i] * spread + ph_arr[i] * 0.5 - shift)
                    if add_mode:
                        rr[i] = min(1.0, rr[i] + sr * op)
                        gg[i] = min(1.0, gg[i] + sg * op)
                        bb[i] = min(1.0, bb[i] + sb * op)
                    else:
                        inv = 1.0 - op
                        rr[i] = rr[i] * inv + sr * op
                        gg[i] = gg[i] * inv + sg * op
                        bb[i] = bb[i] * inv + sb * op

            elif lt == "wave":
                phase = t * L.speed * 0.45 * L.direction
                pow_k = (1.0 / max(0.08, L.width)) * 0.9
                c1, c2 = L.c1, L.c2
                has_two = c1 != c2
                lut = _SIN_LUT
                sin_n = _SIN_N
                mask = _SIN_MASK
                spread = L.spread
                for i in range(n):
                    w = lut[int((u_arr[i] * spread + ph_arr[i] - phase) * sin_n) & mask] ** pow_k
                    if has_two:
                        sr = c1[0] + (c2[0] - c1[0]) * w
                        sg = c1[1] + (c2[1] - c1[1]) * w
                        sb = c1[2] + (c2[2] - c1[2]) * w
                        a = op * (0.25 + 0.75 * w)
                    else:
                        sr, sg, sb = c1
                        a = op * w
                    if add_mode:
                        rr[i] = min(1.0, rr[i] + sr * a)
                        gg[i] = min(1.0, gg[i] + sg * a)
                        bb[i] = min(1.0, bb[i] + sb * a)
                    else:
                        inv = 1.0 - a
                        rr[i] = rr[i] * inv + sr * a
                        gg[i] = gg[i] * inv + sg * a
                        bb[i] = bb[i] * inv + sb * a

            elif lt == "pulse":
                p = 0.5 + 0.5 * math.sin(t * L.speed * 1.4)
                c1, c2 = L.c1, L.c2
                if c1 != c2:
                    sr = c1[0] + (c2[0] - c1[0]) * p
                    sg = c1[1] + (c2[1] - c1[1]) * p
                    sb = c1[2] + (c2[2] - c1[2]) * p
                    a = op
                else:
                    sr, sg, sb = c1
                    a = op * p
                if add_mode:
                    sr *= a; sg *= a; sb *= a
                    for i in range(n):
                        rr[i] = min(1.0, rr[i] + sr)
                        gg[i] = min(1.0, gg[i] + sg)
                        bb[i] = min(1.0, bb[i] + sb)
                else:
                    inv = 1.0 - a
                    sr *= a; sg *= a; sb *= a
                    for i in range(n):
                        rr[i] = rr[i] * inv + sr
                        gg[i] = gg[i] * inv + sg
                        bb[i] = bb[i] * inv + sb

            elif lt == "rain":
                key = (dev.server, dev.index, l_idx)
                buf = rain_state.get(key)
                if buf is None or len(buf) != n:
                    buf = [0.0] * n
                    rain_state[key] = buf
                decay = math.exp(-dt * (2.2 / max(0.12, L.tail)) * (0.5 + 0.5 * L.speed))
                spawn_p = min(0.35, dt * L.density * L.speed * 1.8)
                c1, c2 = L.c1, L.c2
                use_mix = c1 != c2
                for i in range(n):
                    v = buf[i] * decay
                    if v < 0.01:
                        v = 0.0
                    if rng.random() < spawn_p:
                        v = 0.75 + 0.25 * rng.random()
                    buf[i] = v
                    if v > 0.0:
                        a = v * op
                        if use_mix:
                            sr = c2[0] + (c1[0] - c2[0]) * v
                            sg = c2[1] + (c1[1] - c2[1]) * v
                            sb = c2[2] + (c1[2] - c2[2]) * v
                        else:
                            sr, sg, sb = c1
                        if add_mode:
                            rr[i] = min(1.0, rr[i] + sr * a)
                            gg[i] = min(1.0, gg[i] + sg * a)
                            bb[i] = min(1.0, bb[i] + sb * a)
                        else:
                            inv = 1.0 - a
                            rr[i] = rr[i] * inv + sr * a
                            gg[i] = gg[i] * inv + sg * a
                            bb[i] = bb[i] * inv + sb * a

            elif lt == "streak":
                key = (dev.server, dev.index, l_idx)
                bolts = streak_state.get(key)
                if bolts is None:
                    bolts = []
                    streak_state[key] = bolts
                # Advance existing light bolts (pos in -0.3..1.3, vel, length)
                vel = L.speed * 1.35 * L.direction
                alive: list[list[float]] = []
                for b in bolts:
                    b[0] += vel * dt
                    if -0.4 <= b[0] <= 1.4:
                        alive.append(b)
                max_bolts = max(2, int(4 * L.density + 1))
                if len(alive) < max_bolts and rng.random() < dt * L.speed * (1.5 + 3.0 * L.density):
                    start_pos = -0.15 if L.direction > 0 else 1.15
                    alive.append([start_pos, L.width * (0.6 + 0.6 * rng.random()), 0.7 + 0.3 * rng.random()])
                streak_state[key] = alive
                c_head, c_tail = L.c1, L.c2
                for i in range(n):
                    u = u_arr[i]
                    for pos, slen, intensity in alive:
                        dist = (pos - u) * L.direction
                        if 0.0 <= dist <= slen:
                            k = (1.0 - dist / slen) ** 1.6
                            a = k * intensity * op
                            sr = c_tail[0] + (c_head[0] - c_tail[0]) * k
                            sg = c_tail[1] + (c_head[1] - c_tail[1]) * k
                            sb = c_tail[2] + (c_head[2] - c_tail[2]) * k
                            if add_mode:
                                rr[i] = min(1.0, rr[i] + sr * a)
                                gg[i] = min(1.0, gg[i] + sg * a)
                                bb[i] = min(1.0, bb[i] + sb * a)
                            else:
                                inv = 1.0 - a
                                rr[i] = rr[i] * inv + sr * a
                                gg[i] = gg[i] * inv + sg * a
                                bb[i] = bb[i] * inv + sb * a

            elif lt == "visor":
                pos = 0.5 + 0.5 * math.sin(t * L.speed * 1.8)
                half_w = max(0.06, L.width * 0.5)
                sr, sg, sb = L.c1
                for i in range(n):
                    d = abs(u_arr[i] - pos)
                    if d < half_w:
                        k = (1.0 - d / half_w) ** 1.5
                        a = k * op
                        if add_mode:
                            rr[i] = min(1.0, rr[i] + sr * a)
                            gg[i] = min(1.0, gg[i] + sg * a)
                            bb[i] = min(1.0, bb[i] + sb * a)
                        else:
                            inv = 1.0 - a
                            rr[i] = rr[i] * inv + sr * a
                            gg[i] = gg[i] * inv + sg * a
                            bb[i] = bb[i] * inv + sb * a

            elif lt == "matrix":
                # Quantized digital console cells (Borg Unimatrix grid) — crisp snap-in & sharp falloff.
                cells = max(3, int(round(12.0 * L.spread)))
                tick = t * L.speed * 2.2
                t_idx = int(tick)
                frac = tick - t_idx
                thresh = int(L.density * 65535.0)
                c1, c2 = L.c1, L.c2
                use_mix = c1 != c2
                fade = (1.0 - frac) ** 2.5
                rise = min(1.0, frac * 4.5)
                for i in range(n):
                    cid = int(u_arr[i] * cells) + int(ph_arr[i] * 53.0) + i // 4
                    h0 = ((cid * 73856093) ^ (t_idx * 19349663)) & 0xFFFF
                    h1 = ((cid * 73856093) ^ ((t_idx - 1) * 19349663)) & 0xFFFF
                    on0 = h0 < thresh
                    on1 = h1 < thresh
                    if on0 and on1:
                        v = 0.85 + 0.15 * ((h0 & 255) / 255.0)
                    elif on0:
                        v = rise * (0.75 + 0.25 * ((h0 & 255) / 255.0))
                    elif on1:
                        v = fade * 0.85
                    else:
                        continue
                    a = v * op
                    if use_mix:
                        mix = ((h0 >> 8) & 255) / 255.0
                        sr = c1[0] + (c2[0] - c1[0]) * mix
                        sg = c1[1] + (c2[1] - c1[1]) * mix
                        sb = c1[2] + (c2[2] - c1[2]) * mix
                    else:
                        sr, sg, sb = c1
                    if add_mode:
                        rr[i] = min(1.0, rr[i] + sr * a)
                        gg[i] = min(1.0, gg[i] + sg * a)
                        bb[i] = min(1.0, bb[i] + sb * a)
                    else:
                        inv = 1.0 - a
                        rr[i] = rr[i] * inv + sr * a
                        gg[i] = gg[i] * inv + sg * a
                        bb[i] = bb[i] * inv + sb * a

            elif lt == "surge":
                # Travelling reactor double-pulse (primary crest + harmonic echo + brooding dark recharge).
                shift = t * L.speed * 0.35 * L.direction
                w1 = max(0.05, L.width * 0.45)
                w2 = w1 * 0.75
                spread = L.spread
                c1, c2 = L.c1, L.c2
                use_mix = c1 != c2
                for i in range(n):
                    x = (u_arr[i] * spread + ph_arr[i] * 0.8 - shift) % 1.0
                    d1 = abs(x - 0.14)
                    p1 = ((1.0 - d1 / w1) ** 2.2) if d1 < w1 else 0.0
                    d2 = abs(x - 0.30)
                    p2 = (0.58 * ((1.0 - d2 / w2) ** 2.2)) if d2 < w2 else 0.0
                    v = p1 if p1 >= p2 else p2
                    if v <= 0.0:
                        continue
                    a = v * op
                    if use_mix:
                        sr = c2[0] + (c1[0] - c2[0]) * v
                        sg = c2[1] + (c1[1] - c2[1]) * v
                        sb = c2[2] + (c1[2] - c2[2]) * v
                    else:
                        sr, sg, sb = c1
                    if add_mode:
                        rr[i] = min(1.0, rr[i] + sr * a)
                        gg[i] = min(1.0, gg[i] + sg * a)
                        bb[i] = min(1.0, bb[i] + sb * a)
                    else:
                        inv = 1.0 - a
                        rr[i] = rr[i] * inv + sr * a
                        gg[i] = gg[i] * inv + sg * a
                        bb[i] = bb[i] * inv + sb * a

            elif lt == "keypress":
                if not key_state or not dev.key_to_led:
                    continue
                glows: dict[int, float] | None = key_state.get("glows")
                if not glows:
                    continue
                decay = math.exp(-k_dt / max(0.08, L.tail))
                c1, c2 = L.c1, L.c2
                use_mix = c1 != c2
                dead: list[int] = []
                for idx, val in list(glows.items()):
                    nv = val * decay
                    if nv < 0.015:
                        dead.append(idx)
                        continue
                    glows[idx] = nv
                    if 0 <= idx < n:
                        a = nv * op
                        if use_mix:
                            sr = c2[0] + (c1[0] - c2[0]) * nv
                            sg = c2[1] + (c1[1] - c2[1]) * nv
                            sb = c2[2] + (c1[2] - c2[2]) * nv
                        else:
                            sr, sg, sb = c1
                        if add_mode:
                            rr[idx] = min(1.0, rr[idx] + sr * a)
                            gg[idx] = min(1.0, gg[idx] + sg * a)
                            bb[idx] = min(1.0, bb[idx] + sb * a)
                        else:
                            inv = 1.0 - a
                            rr[idx] = rr[idx] * inv + sr * a
                            gg[idx] = gg[idx] * inv + sg * a
                            bb[idx] = bb[idx] * inv + sb * a
                for idx in dead:
                    glows.pop(idx, None)

            elif lt == "keyripple":
                if not key_state or not dev.led_xy:
                    continue
                ripples: list[list[float]] | None = key_state.get("ripples")
                if not ripples:
                    continue
                life = max(0.15, L.tail)
                alive_rip: list[list[float]] = []
                for rp in ripples:
                    rp[2] += k_dt
                    if rp[2] < life:
                        alive_rip.append(rp)
                key_state["ripples"] = alive_rip
                if not alive_rip:
                    continue
                band = max(0.75, L.width * 2.8)
                vel = L.speed * 13.0
                c1, c2 = L.c1, L.c2
                use_mix = c1 != c2
                xy = dev.led_xy
                for i in range(n):
                    pt = xy[i]
                    if pt is None:
                        continue
                    lx, ly = pt
                    best = 0.0
                    for cx, cy, age in alive_rip:
                        rad = age * vel
                        dist = math.hypot(lx - cx, (ly - cy) * 1.15)
                        delta = abs(dist - rad)
                        if delta < band:
                            env = (1.0 - age / life) ** 1.4
                            k = ((1.0 - delta / band) ** 1.6) * env
                            if k > best:
                                best = k
                    if best > 0.0:
                        a = best * op
                        if use_mix:
                            sr = c2[0] + (c1[0] - c2[0]) * best
                            sg = c2[1] + (c1[1] - c2[1]) * best
                            sb = c2[2] + (c1[2] - c2[2]) * best
                        else:
                            sr, sg, sb = c1
                        if add_mode:
                            rr[i] = min(1.0, rr[i] + sr * a)
                            gg[i] = min(1.0, gg[i] + sg * a)
                            bb[i] = min(1.0, bb[i] + sb * a)
                        else:
                            inv = 1.0 - a
                            rr[i] = rr[i] * inv + sr * a
                            gg[i] = gg[i] * inv + sg * a
                            bb[i] = bb[i] * inv + sb * a

            elif lt == "rainbow":
                shift = t * L.speed * 0.25 * L.direction
                spread = L.spread
                for i in range(n):
                    sr, sg, sb = _hsv_to_lin(u_arr[i] * spread + ph_arr[i] * 0.4 - shift, 1.0, 1.0)
                    if add_mode:
                        rr[i] = min(1.0, rr[i] + sr * op)
                        gg[i] = min(1.0, gg[i] + sg * op)
                        bb[i] = min(1.0, bb[i] + sb * op)
                    else:
                        inv = 1.0 - op
                        rr[i] = rr[i] * inv + sr * op
                        gg[i] = gg[i] * inv + sg * op
                        bb[i] = bb[i] * inv + sb * op

        # Pack linear 0..1 floats directly into preallocated UPDATELEDS packet buffer
        pkt = dev.pkt
        off = 22
        scale = 255.0 * brt
        for i in range(n):
            pkt[off] = min(255, int(rr[i] * scale + 0.5))
            pkt[off + 1] = min(255, int(gg[i] * scale + 0.5))
            pkt[off + 2] = min(255, int(bb[i] * scale + 0.5))
            pkt[off + 3] = 0
            off += 4


_DEFAULT_REACTIVE_LAYERS: list[dict[str, Any]] = [
    {"type": "keypress", "target": "keyboard", "blend": "add", "opacity": 0.85, "tail": 0.50,
     "color": [255, 215, 95], "color2": [216, 163, 40]},
    {"type": "keyripple", "target": "keyboard", "blend": "add", "opacity": 0.40, "speed": 0.72, "width": 0.45, "tail": 0.46,
     "color": [94, 255, 145], "color2": [46, 232, 108]},
]


class RigFxEngine:
    """Background multi-layer RGB compositor (lives on app.state.rig_fx)."""

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._scene: dict[str, Any] | None = None
        self._layers: list[_CompiledLayer] = []
        self._default_reactive: list[_CompiledLayer] = [_compile_layer(l) for l in _DEFAULT_REACTIVE_LAYERS]
        self._speed: float = 1.0
        self._brightness: int = 100
        self._reactive: bool = False
        self._running: bool = False
        self._olh_serials: list[str] = []
        self._error: str | None = None
        self._led_count: int = 0
        self._device_count: int = 0
        self._version: int = 0  # bumped on scene/brightness change so once-only targets (GPU) refresh once
        self._pending_keys: deque[int] = deque(maxlen=64)
        self._wake: asyncio.Event | None = None

    @property
    def active(self) -> bool:
        return self._running and self._scene is not None

    def status(self) -> dict[str, Any]:
        if not self._scene:
            return {"active": False, "scene": None, "speed": self._speed, "brightness": self._brightness,
                    "reactive": self._reactive, "leds": 0, "devices": 0, "error": self._error}
        return {
            "active": self._running,
            "scene": {
                "id": self._scene.get("id"),
                "name": self._scene.get("name"),
                "layers": self._scene.get("layers") or [],
                "layer_count": len(self._layers),
            },
            "speed": round(self._speed, 2),
            "brightness": self._brightness,
            "reactive": self._reactive,
            "leds": self._led_count,
            "devices": self._device_count,
            "error": self._error,
        }

    def set_params(self, *, speed: float | None = None, brightness: int | None = None, reactive: bool | None = None) -> None:
        if speed is not None:
            self._speed = max(0.2, min(3.0, float(speed)))
        if brightness is not None:
            self._brightness = max(0, min(100, int(brightness)))
            self._version += 1
        if reactive is not None:
            self._reactive = bool(reactive)
            if not self._reactive:
                self._pending_keys.clear()
            if self._wake is not None:
                self._wake.set()

    def _on_key_press(self, code: int) -> None:
        if self._reactive:
            self._pending_keys.append(code)
            if self._wake is not None:
                self._wake.set()

    async def start(self) -> None:
        """Lifespan hook: engine stays idle until a multi-layer scene is activated."""
        return None

    async def play(self, scene: dict[str, Any], *, olh_serials: list[str] | None = None, brightness: int | None = None, speed: float | None = None) -> None:
        """Start (or swap) a multi-layer animated scene across all RGB controllers."""
        raw_layers = [l for l in (scene.get("layers") or []) if isinstance(l, dict)]
        if not raw_layers:
            raise ValueError("scene has no lighting layers")
        self._scene = dict(scene)
        self._layers = [_compile_layer(l) for l in raw_layers]
        self._reactive = any(l.ltype in _REACTIVE_TYPES for l in self._layers)
        self._pending_keys.clear()
        if speed is not None:
            self._speed = max(0.2, min(3.0, float(speed)))
        elif isinstance(scene.get("speed"), (int, float)):
            self._speed = max(0.2, min(3.0, float(scene["speed"])))
        else:
            self._speed = 1.0
        if brightness is not None:
            self._brightness = max(0, min(100, int(brightness)))
        if olh_serials is not None:
            self._olh_serials = [s for s in olh_serials if s]
        self._error = None
        self._version += 1

        if self._task and not self._task.done():
            # Already running: loop picks up the new compiled layers on the very next frame!
            if self._wake is not None:
                self._wake.set()
            return
        self._running = True
        if config.NO_FETCH:
            return  # tests & scratch instances record state without opening live sockets
        self._task = asyncio.create_task(self._loop(), name="rig-fx")

    async def stop(self, *, release_olh: bool = True) -> None:
        """Stop the animation loop and optionally release OpenLinkHub's OpenRGB bridge."""
        self._running = False
        self._scene = None
        self._layers = []
        self._reactive = False
        self._pending_keys.clear()
        task = self._task
        self._task = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if release_olh and not config.NO_FETCH and self._olh_serials:
            await self._set_olh_openrgb(False)

    async def _set_olh_openrgb(self, enabled: bool) -> None:
        if not config.OPENLINKHUB_URL or not self._olh_serials:
            return
        mode = 1 if enabled else 0
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                for serial in self._olh_serials:
                    await client.post(
                        f"{config.OPENLINKHUB_URL}/api/color/setOpenRgbIntegration",
                        json={"deviceId": serial, "mode": mode},
                    )
        except httpx.HTTPError as exc:
            log.warning("Couldn't toggle OpenLinkHub OpenRGB mode=%s: %s", mode, exc)

    async def _open_targets(self) -> tuple[list[_TargetDevice], dict[str, asyncio.StreamWriter]]:
        targets: list[_TargetDevice] = []
        writers: dict[str, asyncio.StreamWriter] = {}
        endpoints: list[tuple[str, str | None, int]] = [
            ("olh", "127.0.0.1" if config.OPENLINKHUB_URL else None, config.OPENLINKHUB_OPENRGB_PORT),
            ("orgb", config.OPENRGB_HOST, config.OPENRGB_PORT),
        ]
        for tag, host, port in endpoints:
            if not host:
                continue
            try:
                reader, writer, proto = await openrgb._connect(host, port, timeout=2.5)
                devs = await openrgb._fetch_all(reader, writer, proto, timeout=2.5)
                # Ensure OpenRGB devices are in Direct mode once on connect.
                if tag == "orgb":
                    for d in devs:
                        direct = d.find_mode("Direct", "Static", "Custom")
                        if direct and d.active_mode != direct.index:
                            writer.write(openrgb._mode_packet(d.index, direct))
                    await writer.drain()
                writers[tag] = writer
                for d in devs:
                    u_arr, ph_arr = _build_led_coords(d)
                    kind = _dev_kind(tag, d)
                    led_xy, key_to_led = _build_key_map(d) if kind == "keyboard" else ([], {})
                    targets.append(_TargetDevice(
                        server=tag,
                        index=d.index,
                        kind=kind,
                        name=d.name,
                        led_count=max(1, d.led_count),
                        led_u=u_arr,
                        led_phase=ph_arr,
                        led_xy=led_xy,
                        key_to_led=key_to_led,
                    ))
            except Exception as exc:
                log.warning("RigFx couldn't connect to %s (%s:%s): %s", tag, host, port, exc)
        return targets, writers

    async def _close_writers(self, writers: dict[str, asyncio.StreamWriter]) -> None:
        for w in writers.values():
            await openrgb._close(w)
        writers.clear()

    async def _loop(self) -> None:
        rng = random.Random()
        rain_state: dict[tuple[str, int, int], list[float]] = {}
        streak_state: dict[tuple[str, int, int], list[list[float]]] = {}
        key_state: dict[str, Any] = {"glows": {}, "ripples": []}
        key_watcher = _KeyInputWatcher(self._on_key_press)
        self._wake = asyncio.Event()
        writers: dict[str, asyncio.StreamWriter] = {}
        targets: list[_TargetDevice] = []
        sim_t = 0.0
        last_real = time.monotonic()

        try:
            await self._set_olh_openrgb(True)
            await asyncio.sleep(0.2)
            while self._running:
                if not targets:
                    targets, writers = await self._open_targets()
                    self._device_count = len(targets)
                    self._led_count = sum(d.led_count for d in targets)
                    if not targets:
                        self._error = "No OpenRGB / OpenLinkHub target server reachable"
                        await asyncio.sleep(2.0)
                        continue
                    self._error = None
                    last_real = time.monotonic()

                if self._reactive:
                    key_watcher.ensure_open()
                elif key_watcher.connected:
                    key_watcher.close()
                    key_state["glows"].clear()
                    key_state["ripples"].clear()

                now = time.monotonic()
                real_dt = min(0.1, max(0.005, now - last_real))
                last_real = now
                dt = real_dt * self._speed
                sim_t += dt

                layers = self._layers
                if not layers:
                    await asyncio.sleep(0.1)
                    continue

                if self._reactive:
                    if any(l.ltype in _REACTIVE_TYPES for l in layers):
                        active_layers = layers
                    else:
                        active_layers = [*layers, *self._default_reactive]
                else:
                    active_layers = [l for l in layers if l.ltype not in _REACTIVE_TYPES]

                # Ingest any new K100 key presses into reactive glow & 2D ripple state
                had_key = False
                if self._reactive and self._pending_keys:
                    kbd = next((d for d in targets if d.kind == "keyboard" and d.key_to_led), None)
                    while self._pending_keys:
                        code = self._pending_keys.popleft()
                        if kbd is None:
                            continue
                        idx = kbd.key_to_led.get(code)
                        if idx is None:
                            continue
                        had_key = True
                        key_state["glows"][idx] = 1.0
                        pt = kbd.led_xy[idx] if idx < len(kbd.led_xy) else None
                        if pt is not None:
                            rips: list[list[float]] = key_state["ripples"]
                            if len(rips) >= 6:
                                rips.pop(0)
                            rips.append([pt[0], pt[1], 0.0])

                ver = self._version
                due: list[_TargetDevice] = []
                for dev in targets:
                    interval = KIND_INTERVAL.get(dev.kind, 0.25)
                    if interval is None:
                        if dev.sent_version != ver:
                            due.append(dev)
                    elif dev.kind == "keyboard" and had_key and (now - dev.last_sent >= 0.030):
                        due.append(dev)
                    elif now - dev.last_sent >= interval:
                        due.append(dev)

                if due:
                    render_frame(
                        due, active_layers, sim_t, dt, self._brightness / 100.0,
                        rain_state, streak_state, rng,
                        key_state=key_state if self._reactive else None,
                        real_dt=real_dt,
                    )

                    broken = False
                    touched_writers: set[str] = set()
                    for dev in due:
                        w = writers.get(dev.server)
                        if not w:
                            continue
                        # Skip identical frames (saves USB/SMBus writes on static or slow-changing zones)
                        if dev.sent_version == ver and dev.prev_pkt == dev.pkt:
                            dev.last_sent = now
                            continue
                        try:
                            w.write(dev.pkt)
                            dev.prev_pkt[:] = dev.pkt
                            dev.last_sent = now
                            dev.sent_version = ver
                            touched_writers.add(dev.server)
                        except OSError:
                            broken = True
                    for tag in touched_writers:
                        try:
                            await asyncio.wait_for(writers[tag].drain(), timeout=1.0)
                        except (OSError, asyncio.TimeoutError):
                            broken = True
                    if broken:
                        log.warning("RigFx stream interrupted; reconnecting")
                        await self._close_writers(writers)
                        targets = []
                        rain_state.clear()
                        streak_state.clear()
                        await asyncio.sleep(0.8)
                        continue

                elapsed = time.monotonic() - now
                wait = max(0.008, FRAME_DT - elapsed)
                self._wake.clear()
                if not self._pending_keys:
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=wait)
                    except asyncio.TimeoutError:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._error = str(exc)
            log.exception("RigFx loop error")
        finally:
            key_watcher.close()
            self._wake = None
            await self._close_writers(writers)
