"""Minimal async TCP client for the OpenRGB SDK server (127.0.0.1:6742).

Zero third-party dependencies: implements just the OpenRGB binary SDK framing (protocol v4) needed by
app/rig.py to list RGB controllers, switch modes, and push uniform LED colours. Uses short-lived
connections with tight timeouts so an openrgb.service restart recovers on the next call automatically.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import struct
from typing import Any

MAGIC = b"ORGB"
MAX_PROTOCOL = 4
CLIENT_NAME = b"Citadel\x00"

PKT_REQUEST_CONTROLLER_COUNT = 0
PKT_REQUEST_CONTROLLER_DATA = 1
PKT_REQUEST_PROTOCOL_VERSION = 40
PKT_SET_CLIENT_NAME = 50
PKT_UPDATE_LEDS = 1050
PKT_UPDATE_MODE = 1100

DEVICE_TYPES: dict[int, str] = {
    0: "motherboard",
    1: "ram",
    2: "gpu",
    3: "cooler",
    4: "ledstrip",
    5: "keyboard",
    6: "mouse",
    7: "mousemat",
    8: "headset",
    9: "headset_stand",
    10: "gamepad",
    11: "light",
    12: "speaker",
    13: "virtual",
    14: "storage",
    15: "case",
    16: "microphone",
    17: "accessory",
    18: "keypad",
}


class Unavailable(RuntimeError):
    """The OpenRGB SDK server is not configured, unreachable, or returned an invalid reply."""


@dataclass
class OpenRGBMode:
    index: int
    name: str
    raw: bytes


@dataclass
class OpenRGBDevice:
    index: int
    device_type: str
    name: str
    led_count: int
    active_mode: int
    modes: list[OpenRGBMode]
    sample_rgb: list[int]
    zones: list[tuple[str, int]] = None  # type: ignore[assignment]
    led_names: list[str] = None  # type: ignore[assignment]
    led_coords: dict[int, tuple[float, float]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.zones is None:
            self.zones = []
        if self.led_names is None:
            self.led_names = []
        if self.led_coords is None:
            self.led_coords = {}

    @property
    def active_mode_name(self) -> str:
        if 0 <= self.active_mode < len(self.modes):
            return self.modes[self.active_mode].name
        return "Direct"

    def find_mode(self, *names: str) -> OpenRGBMode | None:
        wanted = [n.lower() for n in names]
        for w in wanted:
            for m in self.modes:
                if m.name.lower() == w:
                    return m
        return None


def _pack(dev_idx: int, pkt_id: int, data: bytes = b"") -> bytes:
    return MAGIC + struct.pack("<III", dev_idx, pkt_id, len(data)) + data


async def _recv(reader: asyncio.StreamReader, timeout: float) -> tuple[int, int, bytes]:
    hdr = await asyncio.wait_for(reader.readexactly(16), timeout=timeout)
    magic, dev_idx, pkt_id, length = struct.unpack("<4sIII", hdr)
    if magic != MAGIC or length > 4 * 1024 * 1024:
        raise Unavailable("OpenRGB returned a malformed packet")
    body = await asyncio.wait_for(reader.readexactly(length), timeout=timeout) if length else b""
    return dev_idx, pkt_id, body


def _read_str(buf: bytes, off: int) -> tuple[str, int]:
    n = struct.unpack_from("<H", buf, off)[0]
    off += 2
    return buf[off:off + n].rstrip(b"\x00").decode("utf-8", "replace"), off + n


def parse_controller_data(index: int, data: bytes, proto_ver: int) -> OpenRGBDevice:
    """Decode one NET_PACKET_ID_REQUEST_CONTROLLER_DATA payload (protocol v2..v4)."""
    off = 4  # skip data_size
    dev_type_id = struct.unpack_from("<i", data, off)[0]
    off += 4
    name, off = _read_str(data, off)
    if proto_ver >= 1:
        _vendor, off = _read_str(data, off)
    _desc, off = _read_str(data, off)
    _ver, off = _read_str(data, off)
    _serial, off = _read_str(data, off)
    _loc, off = _read_str(data, off)

    num_modes = struct.unpack_from("<H", data, off)[0]
    off += 2
    active_mode = struct.unpack_from("<i", data, off)[0]
    off += 4
    modes: list[OpenRGBMode] = []
    for m_idx in range(num_modes):
        start = off
        m_name, off = _read_str(data, off)
        # value(i), flags(I), speed_min(I), speed_max(I), [brightness_min(I), brightness_max(I) if v>=3],
        # colors_min(I), colors_max(I), speed(I), [brightness(I) if v>=3], direction(I), color_mode(I)
        off += 48 if proto_ver >= 3 else 36
        num_mcols = struct.unpack_from("<H", data, off)[0]
        off += 2 + num_mcols * 4
        modes.append(OpenRGBMode(index=m_idx, name=m_name, raw=data[start:off]))

    num_zones = struct.unpack_from("<H", data, off)[0]
    off += 2
    zones: list[tuple[str, int]] = []
    led_coords: dict[int, tuple[float, float]] = {}
    zone_led_off = 0
    for _ in range(num_zones):
        zname, off = _read_str(data, off)
        _ztype, _zmin, _zmax, zcnt = struct.unpack_from("<iIII", data, off)
        off += 16
        mlen = struct.unpack_from("<H", data, off)[0]
        if mlen >= 8 and off + 2 + mlen <= len(data):
            mh, mw = struct.unpack_from("<II", data, off + 2)
            if mh > 1 and mw > 0 and mlen >= 8 + mh * mw * 4:
                cells = struct.unpack_from(f"<{mh * mw}I", data, off + 10)
                for row in range(mh):
                    base = row * mw
                    for col in range(mw):
                        v = cells[base + col]
                        if v != 0xFFFFFFFF and v < zcnt:
                            led_coords[zone_led_off + int(v)] = (float(col), float(row))
        off += 2 + mlen
        if proto_ver >= 4:
            num_segs = struct.unpack_from("<H", data, off)[0]
            off += 2
            for _ in range(num_segs):
                _sname, off = _read_str(data, off)
                off += 12  # type(i), start_idx(I), leds_count(I)
        zones.append((zname, int(zcnt)))
        zone_led_off += int(zcnt)

    num_leds = struct.unpack_from("<H", data, off)[0]
    off += 2
    led_names: list[str] = []
    for _ in range(num_leds):
        lname, off = _read_str(data, off)
        led_names.append(lname)
        off += 4  # value(I)

    num_cols = struct.unpack_from("<H", data, off)[0]
    off += 2
    sample = [0, 0, 0]
    if num_cols > 0 and off + 4 <= len(data):
        r, g, b, _ = struct.unpack_from("<BBBB", data, off)
        sample = [r, g, b]

    return OpenRGBDevice(
        index=index,
        device_type=DEVICE_TYPES.get(dev_type_id, "other"),
        name=name,
        led_count=num_leds,
        active_mode=active_mode,
        modes=modes,
        sample_rgb=sample,
        zones=zones,
        led_names=led_names,
        led_coords=led_coords,
    )


async def _connect(host: str, port: int, timeout: float = 2.5) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, int]:
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    except (OSError, asyncio.TimeoutError) as exc:
        raise Unavailable(f"OpenRGB isn't reachable on {host}:{port}") from exc
    try:
        writer.write(_pack(0, PKT_REQUEST_PROTOCOL_VERSION, struct.pack("<I", MAX_PROTOCOL)))
        await writer.drain()
        _, _, ver_body = await _recv(reader, timeout)
        server_ver = struct.unpack("<I", ver_body[:4])[0]
        proto_ver = min(MAX_PROTOCOL, server_ver)
        writer.write(_pack(0, PKT_SET_CLIENT_NAME, CLIENT_NAME))
        await writer.drain()
        return reader, writer, proto_ver
    except Exception as exc:
        writer.close()
        raise Unavailable("OpenRGB handshake failed") from exc


async def _close(writer: asyncio.StreamWriter) -> None:
    try:
        writer.close()
        await writer.wait_closed()
    except OSError:
        pass


async def _fetch_all(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, proto_ver: int, timeout: float) -> list[OpenRGBDevice]:
    writer.write(_pack(0, PKT_REQUEST_CONTROLLER_COUNT))
    await writer.drain()
    _, _, cnt_body = await _recv(reader, timeout)
    count = struct.unpack("<I", cnt_body[:4])[0]
    out: list[OpenRGBDevice] = []
    for idx in range(count):
        writer.write(_pack(idx, PKT_REQUEST_CONTROLLER_DATA, struct.pack("<I", proto_ver)))
        await writer.drain()
        _, _, data = await _recv(reader, timeout)
        out.append(parse_controller_data(idx, data, proto_ver))
    return out


async def list_devices(host: str | None, port: int = 6742, *, timeout: float = 2.5) -> list[OpenRGBDevice]:
    if not host:
        raise Unavailable("OpenRGB is disabled")
    reader, writer, proto_ver = await _connect(host, port, timeout)
    try:
        return await _fetch_all(reader, writer, proto_ver, timeout)
    except Unavailable:
        raise
    except (OSError, asyncio.TimeoutError, struct.error, asyncio.IncompleteReadError) as exc:
        raise Unavailable(f"OpenRGB read failed: {exc}") from exc
    finally:
        await _close(writer)


def _mode_packet(dev_idx: int, mode: OpenRGBMode) -> bytes:
    payload_body = struct.pack("<i", mode.index) + mode.raw
    payload = struct.pack("<I", 4 + len(payload_body)) + payload_body
    return _pack(dev_idx, PKT_UPDATE_MODE, payload)


def _leds_packet(dev_idx: int, led_count: int, rgb: tuple[int, int, int]) -> bytes:
    return _leds_array_packet(dev_idx, [rgb] * max(1, led_count))


def _leds_array_packet(dev_idx: int, colors: list[tuple[int, int, int]]) -> bytes:
    n = max(1, len(colors))
    leds = b"".join(
        struct.pack("<BBBB", max(0, min(255, int(r))), max(0, min(255, int(g))), max(0, min(255, int(b))), 0)
        for r, g, b in (colors or [(0, 0, 0)])
    )
    payload_body = struct.pack("<H", n) + leds
    payload = struct.pack("<I", 4 + len(payload_body)) + payload_body
    return _pack(dev_idx, PKT_UPDATE_LEDS, payload)


def interpolate_gradient(stops: list[tuple[int, int, int]], count: int) -> list[tuple[int, int, int]]:
    """Sample a multi-stop colour gradient smoothly across `count` LEDs."""
    if count <= 0:
        return []
    if not stops:
        return [(0, 0, 0)] * count
    if len(stops) == 1 or count == 1:
        return [stops[0]] * count
    segs = len(stops) - 1
    out: list[tuple[int, int, int]] = []
    for i in range(count):
        pos = (i / (count - 1)) * segs
        lo = min(segs - 1, int(pos))
        t = pos - lo
        c0, c1 = stops[lo], stops[lo + 1]
        out.append((
            round(c0[0] + (c1[0] - c0[0]) * t),
            round(c0[1] + (c1[1] - c0[1]) * t),
            round(c0[2] + (c1[2] - c0[2]) * t),
        ))
    return out


async def apply_gradient(
    host: str | None,
    port: int,
    indices: list[int],
    stops: list[tuple[int, int, int]],
    *,
    timeout: float = 2.5,
) -> None:
    """Paint a smooth multi-stop per-LED gradient onto one or more OpenRGB controllers in Direct mode."""
    if not host:
        raise Unavailable("OpenRGB is disabled")
    reader, writer, proto_ver = await _connect(host, port, timeout)
    try:
        devs = await _fetch_all(reader, writer, proto_ver, timeout)
        by_idx = {d.index: d for d in devs}
        for idx in indices:
            dev = by_idx.get(idx)
            if not dev:
                continue
            direct = dev.find_mode("Direct", "Static", "Custom")
            if direct and dev.active_mode != direct.index:
                writer.write(_mode_packet(idx, direct))
            leds = interpolate_gradient(stops, max(1, dev.led_count))
            writer.write(_leds_array_packet(idx, leds))
            await writer.drain()
    except Unavailable:
        raise
    except (OSError, asyncio.TimeoutError, struct.error, asyncio.IncompleteReadError) as exc:
        raise Unavailable(f"OpenRGB gradient failed: {exc}") from exc
    finally:
        await _close(writer)


async def apply_color(
    host: str | None,
    port: int,
    indices: list[int],
    rgb: tuple[int, int, int],
    *,
    off: bool = False,
    mode_name: str | None = None,
    timeout: float = 2.5,
) -> None:
    """Apply a colour, off state, or named hardware mode to one or more OpenRGB controller indices."""
    if not host:
        raise Unavailable("OpenRGB is disabled")
    reader, writer, proto_ver = await _connect(host, port, timeout)
    try:
        devs = await _fetch_all(reader, writer, proto_ver, timeout)
        by_idx = {d.index: d for d in devs}
        for idx in indices:
            dev = by_idx.get(idx)
            if not dev:
                continue
            if off:
                off_mode = dev.find_mode("Off")
                if off_mode:
                    writer.write(_mode_packet(idx, off_mode))
                    await writer.drain()
                else:
                    direct = dev.find_mode("Direct", "Static", "Custom")
                    if direct and dev.active_mode != direct.index:
                        writer.write(_mode_packet(idx, direct))
                    writer.write(_leds_packet(idx, dev.led_count, (0, 0, 0)))
                    await writer.drain()
                continue

            if mode_name:
                chosen = dev.find_mode(mode_name)
                if chosen:
                    writer.write(_mode_packet(idx, chosen))
                    await writer.drain()
                    if chosen.name.lower() in ("direct", "static", "custom"):
                        writer.write(_leds_packet(idx, dev.led_count, rgb))
                        await writer.drain()
                    continue

            direct = dev.find_mode("Direct", "Static", "Custom")
            if direct and dev.active_mode != direct.index:
                writer.write(_mode_packet(idx, direct))
            writer.write(_leds_packet(idx, dev.led_count, rgb))
            await writer.drain()
    except Unavailable:
        raise
    except (OSError, asyncio.TimeoutError, struct.error, asyncio.IncompleteReadError) as exc:
        raise Unavailable(f"OpenRGB command failed: {exc}") from exc
    finally:
        await _close(writer)
