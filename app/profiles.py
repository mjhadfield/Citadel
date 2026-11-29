"""Device profiles: reusable Home screen layouts, rail side, header chrome, and optional look sync.

Devices stay authenticated by their own signed cookie (`devices` table), while all layout and navigation choices
live in named profiles so clearing cookies, enrolling a new browser, or setting up dual monitors on Gaming never
loses or duplicates configuration.
"""
from __future__ import annotations

import copy
import re
import time
from typing import Any

from . import db, navigation

KEY = "profiles"
LOOK_KEY = "look_sync"
DEFAULT_ID = "default"
MAX_PROFILES = 16
MAX_NAME = 40
MAX_ROWS = 4
MAX_SYNC_GROUP = 32
SYNC_GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
LOOK_MODES = ("day", "night")
LOOK_THEMES = ("citadel", "lcars", "lcars25", "borg")
LOOK_MOTIONS = ("off", "calm", "lively")
LOOK_OVERLAYS = ("scan", "none", "vignette", "dots", "bands", "tint")

# Canonical Home card registry — keep in sync with web/js/cards.js + content-cards.js (verified by test).
HOME_CARDS: tuple[tuple[str, str], ...] = (
    ("now", "Now"),
    ("gigs", "Next gig"),
    ("diary", "Calendar"),
    ("remote", "Remote Access"),
    ("releases", "Releases"),
    ("vinyl", "Vinyl radar"),
    ("radar", "Gig radar"),
    ("projects", "Services"),
    ("launchpad", "Launchpad"),
    ("system", "Storage"),
    ("monitoring", "Monitoring"),
)
HOME_CARD_IDS = {cid for cid, _ in HOME_CARDS}
HOME_CARD_LABELS = dict(HOME_CARDS)

DEFAULT_HEADER: dict[str, bool] = {
    "show_host": True,
    "show_readout": True,
    "show_volume": True,
    "show_bookmarks": True,
}

DEFAULT_HOME: dict[str, Any] = {
    "rows": [
        {
            "height": 1.15,
            "cards": [
                {"id": "now", "span": 3},
                {"id": "gigs", "span": 3},
                {"id": "diary", "span": 3},
                {"id": "remote", "span": 3},
            ],
        },
        {
            "height": 1.0,
            "cards": [
                {"id": "releases", "span": 4},
                {"id": "vinyl", "span": 4},
                {"id": "radar", "span": 4},
            ],
        },
        {
            "height": 0.95,
            "cards": [
                {"id": "projects", "span": 4},
                {"id": "launchpad", "span": 4},
                {"id": "system", "span": 4},
            ],
        },
    ],
    "show_monitoring_card": True,
}

TEMPLATES: dict[str, dict[str, Any]] = {
    "default": {
        "label": "Copy of Default",
        "rail": "left",
        "look_sync_group": "",
        "header": dict(DEFAULT_HEADER),
        "home": copy.deepcopy(DEFAULT_HOME),
    },
    "gaming-left": {
        "label": "Gaming Left (Mirrored)",
        "rail": "right",
        "look_sync_group": "gaming-desk",
        "header": dict(DEFAULT_HEADER),
        "home": {
            "rows": [
                {"height": 1.1, "cards": [{"id": "now", "span": 4}, {"id": "diary", "span": 4}, {"id": "gigs", "span": 4}]},
                {"height": 1.0, "cards": [{"id": "releases", "span": 4}, {"id": "vinyl", "span": 4}, {"id": "radar", "span": 4}]},
            ],
            "show_monitoring_card": False,
        },
    },
    "gaming-right": {
        "label": "Gaming Right",
        "rail": "left",
        "look_sync_group": "gaming-desk",
        "header": dict(DEFAULT_HEADER),
        "home": {
            "rows": [
                {"height": 1.1, "cards": [{"id": "now", "span": 4}, {"id": "remote", "span": 4}, {"id": "monitoring", "span": 4}]},
                {"height": 1.0, "cards": [{"id": "projects", "span": 4}, {"id": "launchpad", "span": 4}, {"id": "system", "span": 4}]},
            ],
            "show_monitoring_card": True,
        },
    },
    "laptop": {
        "label": "Laptop / Runabout",
        "rail": "left",
        "look_sync_group": "",
        "header": {"show_host": False, "show_readout": False, "show_volume": False, "show_bookmarks": True},
        "home": {
            "rows": [
                {"height": 1.1, "cards": [{"id": "now", "span": 4}, {"id": "gigs", "span": 4}, {"id": "diary", "span": 4}]},
                {"height": 1.0, "cards": [{"id": "releases", "span": 4}, {"id": "vinyl", "span": 4}, {"id": "radar", "span": 4}]},
                {"height": 0.95, "cards": [{"id": "projects", "span": 6}, {"id": "remote", "span": 6}]},
            ],
            "show_monitoring_card": False,
        },
    },
    "phone": {
        "label": "Phone",
        "rail": "left",
        "look_sync_group": "",
        "header": {"show_host": False, "show_readout": False, "show_volume": False, "show_bookmarks": True},
        "home": {
            "rows": [
                {"height": 1.0, "cards": [{"id": "now", "span": 6}, {"id": "diary", "span": 6}]},
                {"height": 1.0, "cards": [{"id": "gigs", "span": 6}, {"id": "releases", "span": 6}]},
                {"height": 1.0, "cards": [{"id": "vinyl", "span": 6}, {"id": "radar", "span": 6}]},
                {"height": 1.0, "cards": [{"id": "projects", "span": 6}, {"id": "remote", "span": 6}]},
            ],
            "show_monitoring_card": False,
        },
    },
}

TEMPLATE_META: list[dict[str, str]] = [{"id": k, "label": v["label"]} for k, v in TEMPLATES.items()]


def _normalise_row_spans(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute exact 12-column grid spans (`computed_span`) so every 1440p row fills without gaps,
    while preserving each card's saved `span` (`0` = auto or `2..12`) for the Settings editor."""
    if not cards:
        return []
    n = len(cards)
    saved = [0 if int(c.get("span") or 0) == 0 else max(2, min(12, int(c["span"]))) for c in cards]
    auto_idx = [i for i, s in enumerate(saved) if s == 0]

    if auto_idx:
        fixed_idx = [i for i, s in enumerate(saved) if s > 0]
        fixed_sum = sum(saved[i] for i in fixed_idx)
        min_auto = len(auto_idx) * 2
        computed = list(saved)
        if fixed_idx and fixed_sum > 12 - min_auto:
            budget = max(len(fixed_idx), 12 - min_auto)
            scaled = [max(1, round(saved[i] * budget / fixed_sum)) for i in fixed_idx]
            diff = budget - sum(scaled)
            idx_order = sorted(range(len(scaled)), key=lambda k: (-scaled[k], k))
            for k in range(abs(diff)):
                j = idx_order[k % len(idx_order)]
                if diff > 0:
                    scaled[j] += 1
                elif scaled[j] > 1:
                    scaled[j] -= 1
            for k, i in enumerate(fixed_idx):
                computed[i] = scaled[k]
            fixed_sum = sum(computed[i] for i in fixed_idx)
        rem = max(len(auto_idx), 12 - fixed_sum)
        base, extra = divmod(rem, len(auto_idx))
        for k, i in enumerate(auto_idx):
            computed[i] = base + (1 if k < extra else 0)
    else:
        total = sum(saved)
        if total == 12:
            computed = list(saved)
        else:
            computed = [max(1, round(s * 12 / total)) for s in saved]
            diff = 12 - sum(computed)
            if diff != 0:
                order = sorted(range(n), key=lambda k: (-computed[k], k)) if diff < 0 else list(range(n))
                step = 1 if diff > 0 else -1
                rem = abs(diff)
                guard = 0
                while rem > 0 and guard < 48:
                    for j in order:
                        if rem == 0:
                            break
                        if step > 0 or computed[j] > 1:
                            computed[j] += step
                            rem -= 1
                    guard += 1

    return [{"id": cards[i]["id"], "span": saved[i], "computed_span": computed[i]} for i in range(n)]


def _resolve_home(home: dict[str, Any] | None) -> dict[str, Any]:
    src = home if isinstance(home, dict) else DEFAULT_HOME
    raw_rows = src.get("rows")
    if not isinstance(raw_rows, list):
        raw_rows = DEFAULT_HOME["rows"]

    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for r in raw_rows[:MAX_ROWS]:
        if not isinstance(r, dict):
            continue
        raw_cards = r.get("cards") or []
        if not isinstance(raw_cards, list):
            continue
        row_cards = []
        for c in raw_cards:
            cid = c.get("id") if isinstance(c, dict) else (c if isinstance(c, str) else None)
            if not cid or cid not in HOME_CARD_IDS or cid in seen:
                continue
            seen.add(cid)
            span = int(c.get("span") or 0) if isinstance(c, dict) else 0
            row_cards.append({"id": cid, "span": 0 if span == 0 else max(2, min(12, span))})
        if row_cards:
            try:
                height = round(max(0.5, min(2.5, float(r.get("height", 1.0)))), 2)
            except (TypeError, ValueError):
                height = 1.0
            rows.append({"height": height, "cards": _normalise_row_spans(row_cards)})

    if not rows:
        return _resolve_home(DEFAULT_HOME)

    return {
        "rows": rows,
        "show_monitoring_card": bool(src.get("show_monitoring_card", True)),
    }


def _resolve_header(header: dict[str, Any] | None) -> dict[str, bool]:
    src = header if isinstance(header, dict) else {}
    return {k: bool(src.get(k, default)) for k, default in DEFAULT_HEADER.items()}


def _normalise_sync_group(group: Any) -> str:
    g = re.sub(r"[^a-z0-9-]+", "-", str(group or "").strip().lower()).strip("-")[:MAX_SYNC_GROUP]
    return g if g and SYNC_GROUP_RE.match(g) else ""


def _resolve_profile(pid: str, raw: dict[str, Any] | None, *, default_name: str = "Default") -> dict[str, Any]:
    src = raw if isinstance(raw, dict) else {}
    name = str(src.get("name") or "").strip()[:MAX_NAME] or default_name
    rail = "right" if src.get("rail") == "right" else "left"
    return {
        "id": pid,
        "name": name,
        "is_default": pid == DEFAULT_ID,
        "rail": rail,
        "header": _resolve_header(src.get("header")),
        "home": _resolve_home(src.get("home")),
        "look_sync_group": _normalise_sync_group(src.get("look_sync_group")),
    }


def _raw_store() -> dict[str, dict[str, Any]]:
    raw = db.get_settings(KEY, {})
    return raw if isinstance(raw, dict) else {}


def list_profiles() -> list[dict[str, Any]]:
    raw = _raw_store()
    out = [_resolve_profile(DEFAULT_ID, raw.get(DEFAULT_ID), default_name="Default")]
    for pid, data in raw.items():
        if pid == DEFAULT_ID or not isinstance(data, dict):
            continue
        out.append(_resolve_profile(pid, data, default_name=pid))
    return out


def get_profile(profile_id: str | None) -> dict[str, Any] | None:
    if not profile_id:
        return None
    raw = _raw_store()
    if profile_id == DEFAULT_ID:
        return _resolve_profile(DEFAULT_ID, raw.get(DEFAULT_ID), default_name="Default")
    data = raw.get(profile_id)
    if not isinstance(data, dict):
        return None
    return _resolve_profile(profile_id, data, default_name=profile_id)


def get_sync_look(group: str) -> dict[str, Any] | None:
    g = _normalise_sync_group(group)
    if not g:
        return None
    raw = db.get_settings(LOOK_KEY, {})
    entry = raw.get(g) if isinstance(raw, dict) else None
    if not isinstance(entry, dict):
        return None
    if entry.get("mode") not in LOOK_MODES or entry.get("theme") not in LOOK_THEMES:
        return None
    motion = entry.get("motion") if entry.get("motion") in LOOK_MOTIONS else None
    overlay = entry.get("overlay") if entry.get("overlay") in LOOK_OVERLAYS else None
    return {
        "mode": entry["mode"],
        "theme": entry["theme"],
        "style": str(entry.get("style") or "standard")[:40],
        "motion": motion,
        "overlay": overlay,
        "updated_at": float(entry.get("updated_at") or 0),
    }


def set_sync_look(
    group: str,
    mode: str,
    theme: str,
    style: str,
    *,
    motion: str | None = None,
    overlay: str | None = None,
) -> dict[str, Any]:
    g = _normalise_sync_group(group)
    if not g:
        raise ValueError("Invalid look sync group name")
    if mode not in LOOK_MODES:
        raise ValueError("mode must be 'day' or 'night'")
    if theme not in LOOK_THEMES:
        raise ValueError(f"theme must be one of {LOOK_THEMES}")
    if motion is not None and motion not in LOOK_MOTIONS:
        raise ValueError(f"motion must be one of {LOOK_MOTIONS}")
    if overlay is not None and overlay not in LOOK_OVERLAYS:
        raise ValueError(f"overlay must be one of {LOOK_OVERLAYS}")
    st = str(style or "standard").strip()[:40] or "standard"
    raw = db.get_settings(LOOK_KEY, {})
    if not isinstance(raw, dict):
        raw = {}
    prev = raw.get(g) if isinstance(raw.get(g), dict) else {}
    resolved_motion = motion if motion is not None else (prev.get("motion") if prev.get("motion") in LOOK_MOTIONS else None)
    resolved_overlay = overlay if overlay is not None else (prev.get("overlay") if prev.get("overlay") in LOOK_OVERLAYS else None)
    entry: dict[str, Any] = {"mode": mode, "theme": theme, "style": st, "updated_at": time.time()}
    if resolved_motion is not None:
        entry["motion"] = resolved_motion
    if resolved_overlay is not None:
        entry["overlay"] = resolved_overlay
    raw[g] = entry
    db.put_settings(LOOK_KEY, raw)
    return {**entry, "motion": resolved_motion, "overlay": resolved_overlay}


def resolve_for_device(device: dict[str, Any] | None, override_id: str | None = None) -> dict[str, Any]:
    """Resolve the active profile for a request: `?profile=` override -> device's assigned profile -> 'default'."""
    prof = None
    if override_id:
        prof = get_profile(override_id)
    if prof is None and device and device.get("profile_id"):
        prof = get_profile(device["profile_id"])
    if prof is None:
        prof = get_profile(DEFAULT_ID)
    assert prof is not None
    result = copy.deepcopy(prof)
    if result["look_sync_group"]:
        result["look_sync"] = get_sync_look(result["look_sync_group"])
    else:
        result["look_sync"] = None
    return result


def _slugify(name: str, existing: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:28] or "profile"
    if base == DEFAULT_ID:
        base = "custom"
    slug = base
    n = 2
    while slug in existing or slug == DEFAULT_ID:
        slug = f"{base[:24]}-{n}"
        n += 1
    return slug


def _clean_for_save(data: dict[str, Any], *, pid: str, default_name: str) -> dict[str, Any]:
    resolved = _resolve_profile(pid, data, default_name=default_name)
    return {
        "name": resolved["name"],
        "rail": resolved["rail"],
        "header": resolved["header"],
        "home": {
            "rows": [
                {"height": r["height"], "cards": [{"id": c["id"], "span": c["span"]} for c in r["cards"]]}
                for r in resolved["home"]["rows"]
            ],
            "show_monitoring_card": resolved["home"]["show_monitoring_card"],
        },
        "look_sync_group": resolved["look_sync_group"],
    }


def create_profile(name: str, *, template: str | None = None, copy_from: str | None = None, data: dict[str, Any] | None = None) -> dict[str, Any]:
    raw = _raw_store()
    if len(raw) >= MAX_PROFILES:
        raise ValueError(f"At most {MAX_PROFILES} profiles are supported.")
    clean_name = str(name or "").strip()[:MAX_NAME]
    if not clean_name:
        raise ValueError("Profile name is required.")

    pid = _slugify(clean_name, set(raw))
    seed: dict[str, Any] = {}
    if copy_from:
        src = get_profile(copy_from)
        if not src:
            raise ValueError(f"Unknown source profile {copy_from!r}")
        seed = copy.deepcopy(src)
    elif template:
        if template not in TEMPLATES:
            raise ValueError(f"Unknown template {template!r}")
        seed = copy.deepcopy(TEMPLATES[template])
    if data:
        seed.update({k: v for k, v in data.items() if v is not None})
    seed["name"] = clean_name

    raw[pid] = _clean_for_save(seed, pid=pid, default_name=clean_name)
    db.put_settings(KEY, raw)
    return get_profile(pid)  # type: ignore[return-value]


def update_profile(profile_id: str, data: dict[str, Any]) -> dict[str, Any] | None:
    raw = _raw_store()
    if profile_id != DEFAULT_ID and not isinstance(raw.get(profile_id), dict):
        return None
    raw[profile_id] = _clean_for_save(data, pid=profile_id, default_name="Default" if profile_id == DEFAULT_ID else profile_id)
    db.put_settings(KEY, raw)
    return get_profile(profile_id)


def delete_profile(profile_id: str) -> bool:
    if profile_id == DEFAULT_ID:
        raise ValueError("The default profile can't be deleted.")
    raw = _raw_store()
    if raw.pop(profile_id, None) is None:
        return False
    db.put_settings(KEY, raw)
    with db.db() as con:
        con.execute("UPDATE devices SET profile_id = NULL WHERE profile_id = ?", (profile_id,))
        con.execute("UPDATE enrol_tokens SET profile_id = NULL WHERE profile_id = ?", (profile_id,))
    navigation.forget_profile(profile_id)
    return True
