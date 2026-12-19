"""Parse Corsair iCUE (.cueprofile) XML files into true multi-layer RigFx lighting scenes.

Corsair iCUE 3/4/5 exports profiles as Boost/Cereal XML with stacked polymorphic lighting layers per
device category (LightingNode, LiquidColler, Keyboard, DRAM, GPU, MotherBoard, Mouse).

Extracts the actual stacked layers (solid/gradient backdrops, opposing dual waves, additive rain/star
twinkle, fast warp streaks, pulses, visors, rainbows) in all three iCUE colour encodings (#AARRGGBB,
32-bit ARGB ints, and normalized rgb(r g b) / rgba(r g b a)) so app/rig_fx.py can render them live
at 25 FPS across all 327+ RGB LEDs on Gaming.
"""
from __future__ import annotations

from collections import Counter
import re
import xml.etree.ElementTree as ET
from typing import Any

MAX_CUE_BYTES = 16 * 1024 * 1024
RGB_FUNC_RE = re.compile(r"^rgba?\(\s*([0-9.]+)[,\s]+([0-9.]+)[,\s]+([0-9.]+)(?:[,\s/]+([0-9.]+))?\s*\)$", re.I)


def _parse_color_str(text: str) -> tuple[int, list[int]] | None:
    """Parse #AARRGGBB, #RRGGBB, rgb(r g b), or rgba(r g b a) -> (alpha_0_255, [r, g, b])."""
    s = (text or "").strip()
    if not s:
        return None
    if s.startswith("#"):
        h = s[1:]
        try:
            if len(h) == 8:
                return int(h[0:2], 16), [int(h[2:4], 16), int(h[4:6], 16), int(h[6:8], 16)]
            if len(h) == 6:
                return 255, [int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)]
        except ValueError:
            return None
        return None
    m = RGB_FUNC_RE.match(s)
    if m:
        vals = [float(m.group(i)) for i in (1, 2, 3)]
        a_raw = float(m.group(4)) if m.group(4) is not None else 1.0
        # iCUE 3/4 writes normalized 0..1 floats in rgb(r g b); handle both 0..1 and 0..255 cleanly.
        if max(vals) <= 1.0:
            rgb = [round(max(0.0, min(1.0, v)) * 255) for v in vals]
        else:
            rgb = [round(max(0.0, min(255.0, v))) for v in vals]
        alpha = round(a_raw * 255) if a_raw <= 1.0 else round(max(0.0, min(255.0, a_raw)))
        return alpha, rgb
    return None


def _parse_argb_int(text: str) -> tuple[int, list[int]] | None:
    try:
        n = int(text.strip()) & 0xFFFFFFFF
    except ValueError:
        return None
    return (n >> 24) & 255, [(n >> 16) & 255, (n >> 8) & 255, n & 255]


def _luma(rgb: list[int]) -> float:
    return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]


def _saturation(rgb: list[int]) -> float:
    hi, lo = max(rgb), min(rgb)
    return 0.0 if hi == 0 else (hi - lo) / hi


def _is_black(rgb: list[int]) -> bool:
    return max(rgb) <= 12


def _is_white(rgb: list[int]) -> bool:
    return min(rgb) >= 240


def _dedupe_colors(colors: list[list[int]], min_dist: int = 24) -> list[list[int]]:
    out: list[list[int]] = []
    for c in colors:
        if all(sum(abs(a - b) for a, b in zip(c, ex)) >= min_dist for ex in out):
            out.append(c)
    return out


def _map_icue_speed(raw_speed: str | None, duration_ms: str | None = None) -> float:
    """Map iCUE speed (1=slow, 2=med, 3=fast) or duration ms -> RigFx speed multiplier."""
    if raw_speed:
        try:
            sp = float(raw_speed)
            if sp <= 1.0:
                return 0.55
            if sp <= 2.0:
                return 0.95
            if sp <= 3.0:
                return 1.45
            # WaveLighting velocity (e.g. 30..100)
            return max(0.5, min(2.2, sp / 45.0))
        except ValueError:
            pass
    if duration_ms:
        try:
            ms = float(duration_ms)
            if ms > 0:
                return max(0.35, min(2.6, 2500.0 / ms))
        except ValueError:
            pass
    return 0.9


def _map_icue_dir(raw_dir: str | None) -> float:
    # iCUE directions: 1=Left/CCW, 2=Right/CW, 3=Up, 4=Down
    return -1.0 if str(raw_dir or "").strip() in ("1", "3") else 1.0


def _extract_section_raw(entry: ET.Element, poly_map: dict[int, str]) -> list[dict[str, Any]]:
    """Extract unique raw lighting layer records from one iCUE device section."""
    seen: set[Any] = set()
    records: list[dict[str, Any]] = []
    for elem in entry.iter("lighting"):
        pid_txt = elem.findtext("polymorphic_id")
        if not pid_txt:
            continue
        try:
            pname = poly_map.get(int(pid_txt) & 0x7FFFFFFF, "")
        except ValueError:
            continue
        if not pname or pname in ("BasicNoneLighting", "LightingLink", "WidgetLighting"):
            continue
        data = elem.find("ptr_wrapper/data")
        if data is None:
            continue
        sp_txt = data.findtext("speed") or data.findtext("velocity")
        dur_txt = data.findtext("base/duration") or data.findtext("base/base/duration") or data.findtext("value0/duration")
        dir_txt = data.findtext("direction")

        pair: list[list[int]] = []
        for tag in ("colors/first", "colors/second"):
            txt = data.findtext(tag)
            if txt:
                p = _parse_argb_int(txt)
                if p and p[0] >= 64:
                    pair.append(p[1])

        transitions: list[tuple[float, int, list[int]]] = []
        for tnode in data.findall(".//transitions/*"):
            ct = _parse_color_str(tnode.findtext("color") or "")
            if not ct:
                continue
            try:
                tm = float(tnode.findtext("time") or 0.0)
            except ValueError:
                tm = 0.0
            transitions.append((tm, ct[0], ct[1]))

        direct_colors: list[list[int]] = []
        if not transitions:
            for cnode in data.iter("color"):
                ct = _parse_color_str(cnode.text or "")
                if ct and ct[0] >= 64:
                    direct_colors.append(ct[1])

        sig = (
            pname,
            tuple(tuple(c) for c in pair),
            tuple((round(tm, 2), a, tuple(c)) for tm, a, c in transitions[:6]),
            tuple(tuple(c) for c in direct_colors[:4]),
            sp_txt,
            dur_txt,
            dir_txt,
        )
        if sig in seen:
            continue
        seen.add(sig)
        records.append({
            "class": pname,
            "pair": pair,
            "transitions": transitions,
            "colors": direct_colors,
            "speed_raw": sp_txt,
            "duration_raw": dur_txt,
            "dir_raw": dir_txt,
        })
    return records


def _is_flash_streak(transitions: list[tuple[float, int, list[int]]], duration_ms: str | None) -> list[int] | None:
    """Detect short dark->bright->dark pulse/streak transitions (like Warp Drive 800-1600ms white streaks)."""
    if len(transitions) < 3:
        return None
    try:
        ms = float(duration_ms or 5000)
    except ValueError:
        ms = 5000.0
    if ms > 2600:
        return None
    first_dark = transitions[0][1] < 64 or _is_black(transitions[0][2])
    last_dark = transitions[-1][1] < 64 or _is_black(transitions[-1][2])
    mids = [c for _, a, c in transitions[1:-1] if a >= 128 and not _is_black(c)]
    if first_dark and last_dark and mids:
        return max(mids, key=_luma)
    return None


def _build_layers_from_records(
    records: list[dict[str, Any]],
    *,
    target: str = "all",
    fallback_accent: list[int] | None = None,
) -> list[dict[str, Any]]:
    """Compile deduplicated iCUE records into an ordered multi-layer RigFx stack (bottom -> top)."""
    static_cols: list[list[int]] = []
    wave_layers: list[dict[str, Any]] = []
    rain_layers: list[dict[str, Any]] = []
    streak_layers: list[dict[str, Any]] = []
    grad_layers: list[dict[str, Any]] = []
    pulse_layers: list[dict[str, Any]] = []
    other_layers: list[dict[str, Any]] = []

    for rec in records:
        cls = rec["class"]
        pair = rec["pair"]
        trans = rec["transitions"]
        cols = rec["colors"]
        sp = _map_icue_speed(rec["speed_raw"], rec["duration_raw"])
        direction = _map_icue_dir(rec["dir_raw"])

        if cls == "StaticLighting":
            for c in cols:
                static_cols.append(c)
            for _, a, c in trans:
                if a >= 64:
                    static_cols.append(c)

        elif cls in ("ColorWaveLighting", "WaveLighting"):
            if pair:
                c1, c2 = pair[0], pair[-1]
                if not (_is_black(c1) and _is_black(c2)):
                    white_wave = (_is_white(c1) and _is_black(c2)) or (_is_white(c2) and _is_black(c1))
                    wave_layers.append({
                        "type": "wave", "target": target, "color": c1, "color2": c2,
                        "speed": sp, "direction": direction, "width": 0.28 if white_wave else 0.42, "spread": 1.0,
                        "opacity": 0.35 if white_wave else 0.85, "blend": "add" if white_wave else "alpha",
                    })
            elif trans:
                bright = [c for _, a, c in trans if a >= 128 and not _is_black(c)]
                if bright:
                    c1 = bright[0]
                    c2 = bright[-1]
                    wave_layers.append({
                        "type": "wave", "target": target, "color": c1, "color2": c2,
                        "speed": sp, "direction": direction, "width": 0.28, "spread": 1.0,
                        "opacity": 0.55 if _is_white(c1) else 0.8, "blend": "add" if _is_white(c1) else "alpha",
                    })

        elif cls == "RainLighting":
            if pair:
                c1, c2 = pair[0], pair[-1]
                if not (_is_black(c1) and _is_black(c2)):
                    rain_layers.append({
                        "type": "rain", "target": target, "color": c1, "color2": c2,
                        "speed": sp, "density": 0.30, "tail": 0.48, "opacity": 0.95, "blend": "add",
                    })

        elif cls == "GradientLighting":
            peak = _is_flash_streak(trans, rec["duration_raw"])
            if peak is not None:
                streak_layers.append({
                    "type": "streak", "target": target, "color": peak,
                    "tail_color": fallback_accent or peak,
                    "speed": max(1.4, min(2.8, sp)), "density": 0.55, "width": 0.26,
                    "direction": direction, "opacity": 0.95, "blend": "add",
                })
            else:
                stops = _dedupe_colors([c for _, a, c in trans if a >= 80 and not _is_black(c)], min_dist=20)
                if len(stops) >= 2:
                    grad_layers.append({
                        "type": "gradient", "target": target, "stops": stops[:5],
                        "speed": max(0.3, min(1.5, sp)), "spread": 1.0, "direction": direction,
                        "opacity": 0.75, "blend": "alpha",
                    })

        elif cls in ("ColorShiftLighting",):
            if pair and not (_is_black(pair[0]) and _is_black(pair[-1])):
                grad_layers.append({
                    "type": "gradient", "target": target, "stops": [pair[0], pair[-1]],
                    "speed": sp * 0.8, "spread": 0.7, "direction": 1.0, "opacity": 0.8, "blend": "alpha",
                })

        elif cls in ("ColorPulseLighting", "SingleColorPulseLighting"):
            c = pair[0] if pair else (cols[0] if cols else None)
            c2 = pair[-1] if len(pair) > 1 else c
            if c and not _is_black(c):
                pulse_layers.append({
                    "type": "pulse", "target": target, "color": c, "color2": c2,
                    "speed": sp, "opacity": 0.75, "blend": "alpha",
                })

        elif cls in ("RainbowWaveLighting", "SpiralRainbowLighting", "RainbowLighting"):
            other_layers.append({
                "type": "rainbow", "target": target, "speed": sp, "spread": 1.0,
                "direction": direction, "opacity": 0.9, "blend": "alpha",
            })

        elif cls in ("SingleColorVisorLighting", "RippleLighting"):
            c = pair[0] if pair else (cols[0] if cols else fallback_accent)
            if c and not _is_black(c):
                other_layers.append({
                    "type": "visor", "target": target, "color": c, "speed": sp,
                    "width": 0.28, "opacity": 0.9, "blend": "add",
                })

    out: list[dict[str, Any]] = []

    # 1. Backdrop layer from StaticLighting (single dark fill OR rich multi-stop static nebula gradient!)
    uniq_static = _dedupe_colors(static_cols, min_dist=24)
    vivid_static = [c for c in uniq_static if not _is_black(c) and not _is_white(c)]
    if len(vivid_static) >= 3:
        # Multi-colour static landscape (like Carina Nebula's blue-to-gold nebula static stops)
        vivid_static.sort(key=_luma)
        out.append({
            "type": "gradient", "target": target, "stops": vivid_static[:5],
            "speed": 0.22, "spread": 0.85, "direction": 1.0, "opacity": 1.0, "blend": "alpha",
        })
    elif uniq_static:
        base = min(uniq_static, key=_luma)
        out.append({"type": "solid", "target": target, "color": base, "opacity": 1.0, "blend": "alpha"})

    # 2. Flowing gradients / shifts
    for g in grad_layers[:1]:
        out.append(g)

    # 3. Waves (keep up to 2 so opposing dual waves like Cherry FX01+FX02 / Celestial FX01+FX02 work!)
    if len(wave_layers) >= 2 and out and out[0]["type"] == "gradient":
        # Over a rich nebula gradient, keep wave layers translucent so the nebula shines through.
        for w in wave_layers[:2]:
            w["opacity"] = min(w["opacity"], 0.48)
            out.append(w)
    else:
        for w in wave_layers[:2]:
            out.append(w)

    # 4. Pulse / rainbow / visor
    for p in pulse_layers[:1]:
        out.append(p)
    for o in other_layers[:1]:
        out.append(o)

    # 5. Additive starlight rain (keep up to 2 distinct rain colours!)
    seen_rain_cols: list[list[int]] = []
    for r in rain_layers:
        if all(sum(abs(a - b) for a, b in zip(r["color"], ex)) >= 28 for ex in seen_rain_cols):
            seen_rain_cols.append(r["color"])
            out.append(r)
            if len(seen_rain_cols) >= 2:
                break

    # 6. Fast additive warp streaks (ensure a moody coloured backdrop underneath bright white streaks)
    if streak_layers:
        s = streak_layers[0]
        has_colored_bg = any(l["type"] in ("solid", "gradient") for l in out)
        if not has_colored_bg and fallback_accent:
            bg = [round(c * 0.32) for c in fallback_accent]
            out.insert(0, {
                "type": "pulse", "target": target, "color": bg, "color2": [round(c * 0.65) for c in fallback_accent],
                "speed": 0.55, "opacity": 0.55, "blend": "alpha",
            })
            out.insert(0, {"type": "solid", "target": target, "color": bg, "opacity": 1.0, "blend": "alpha"})
        out.append(s)

    return out


def parse_cueprofile(raw_xml: bytes, *, fallback_name: str = "Imported iCUE") -> dict[str, Any]:
    """Parse raw .cueprofile XML bytes into a multi-layer RigFx scene + palette metadata."""
    if not raw_xml or len(raw_xml) > MAX_CUE_BYTES:
        raise ValueError("cueprofile file is empty or too large (max 16 MB)")
    head = raw_xml[:4096]
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise ValueError("XML DTD/entity declarations are not allowed")
    try:
        root = ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        raise ValueError(f"invalid XML in cueprofile: {exc}") from None

    name = (root.findtext(".//profile/name") or fallback_name).strip()[:40] or fallback_name
    icon_parsed = _parse_color_str(root.findtext(".//profile/iconColor") or "")
    icon_rgb = icon_parsed[1] if icon_parsed and icon_parsed[0] > 0 else None

    poly_map: dict[int, str] = {}
    for elem in root.iter():
        pid = elem.findtext("polymorphic_id")
        pname = elem.findtext("polymorphic_name")
        if pid and pname:
            try:
                poly_map[int(pid) & 0x7FFFFFFF] = pname
            except ValueError:
                pass

    sections: dict[str, list[dict[str, Any]]] = {}
    all_colors: list[list[int]] = []
    props = root.find(".//profile/properties")
    if props is not None:
        for entry in props:
            sec = (entry.findtext("key") or "").strip()
            if not sec:
                continue
            recs = _extract_section_raw(entry, poly_map)
            if recs:
                sections[sec] = recs
                for r in recs:
                    all_colors.extend(r["pair"])
                    all_colors.extend(r["colors"])
                    all_colors.extend(c for _, a, c in r["transitions"] if a >= 80)

    vivid_all = [c for c in all_colors if not _is_black(c) and not _is_white(c)]
    if icon_rgb and not _is_black(icon_rgb) and not _is_white(icon_rgb):
        vivid_all.append(icon_rgb)
    accent = None
    if vivid_all:
        counts = Counter(tuple(c) for c in vivid_all)
        top_vivid = _dedupe_colors([list(k) for k, _ in counts.most_common(12)])
        accent = max(top_vivid[:5], key=lambda c: _saturation(c) * 0.6 + (_luma(c) / 255.0) * 0.4)
    elif icon_rgb:
        accent = icon_rgb

    # Primary system-wide layers come from LightingNode -> LiquidColler -> DRAM -> Keyboard -> first non-empty section.
    primary_recs: list[dict[str, Any]] = []
    for sec in ("LightingNode", "LiquidColler", "DRAM", "MotherBoard", "Keyboard", "GPU", "Mouse"):
        if sections.get(sec):
            primary_recs = sections[sec]
            break

    layers = _build_layers_from_records(primary_recs, target="all", fallback_accent=accent)

    # Add a subtle keyboard-only accent layer if Keyboard defines a distinct shimmer/wave/visor not in LightingNode.
    if sections.get("Keyboard") and primary_recs is not sections["Keyboard"]:
        kb_layers = _build_layers_from_records(sections["Keyboard"], target="keyboard", fallback_accent=accent)
        # Pick one signature top highlight (e.g. white topo shimmer or visor) if present
        for kl in kb_layers:
            if kl["type"] in ("visor", "streak") or (kl["type"] == "wave" and kl.get("blend") == "add"):
                kl["opacity"] = min(kl.get("opacity", 0.6), 0.55)
                layers.append(kl)
                break

    if not layers:
        if not accent:
            raise ValueError("no lighting layers or colours found in this .cueprofile")
        layers = [{"type": "solid", "target": "all", "color": accent, "opacity": 1.0, "blend": "alpha"}]

    # Collect clean 2..4 swatch gradient for UI preview pill
    swatch_pool: list[list[int]] = []
    for L in layers:
        if L.get("stops"):
            swatch_pool.extend(L["stops"])
        if L.get("color"):
            swatch_pool.append(L["color"])
        if L.get("color2"):
            swatch_pool.append(L["color2"])
    swatch_pool = _dedupe_colors([c for c in swatch_pool if not _is_black(c)], min_dist=28)
    if not swatch_pool and accent:
        swatch_pool = [accent]
    swatch_pool.sort(key=_luma)
    gradient_preview = swatch_pool[:4] if len(swatch_pool) >= 2 else (swatch_pool + [accent] if accent and swatch_pool else [[0, 200, 255]])
    master_rgb = accent or gradient_preview[-1]

    return {
        "name": name,
        "master_rgb": master_rgb,
        "gradient": gradient_preview,
        "layers": layers,
    }
