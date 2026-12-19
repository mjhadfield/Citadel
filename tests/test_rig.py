"""Tests for the Rig page backend (app/rig.py, app/openrgb.py, /api/owner/rig*):
cooling presets, manual overrides, AIO pump floor, unified + per-zone RGB, K100 profiles,
guest/CSRF protection, and graceful degradation when daemons are offline. Never hits live hardware."""
from __future__ import annotations

import struct
from typing import Any

import pytest

from app import openrgb, rig


def _fake_olh_data() -> dict[str, Any]:
    return {
        "hub": (
            "HUB123",
            {"Product": "iCUE LINK System Hub", "Firmware": "3.2.571"},
            {
                "firmware": "3.2.571",
                "devices": {
                    "1": {"channelId": 1, "name": "iCUE LINK QX RGB", "description": "Fan", "rpm": 1200, "temperature": 28.5, "profile": "Normal", "rgb": "static", "label": "Set Label", "HasSpeed": True},
                    "2": {"channelId": 2, "name": "iCUE LINK H100i", "description": "AIO", "rpm": 2400, "temperature": 34.2, "profile": "Normal", "rgb": "static", "label": "Set Label", "HasSpeed": True, "AIO": True},
                },
            },
        ),
        "hub_detail": {"DeviceProfile": {"BrightnessSlider": 80, "RGBProfiles": {"1": "static", "2": "static"}}},
        "k100": ("K100ABC", {"Product": "K100", "Firmware": "1.15.61"}),
        "k100_detail": {
            "firmware": "1.15.61",
            "userProfiles": {"default": {}, "gaming": {}},
            "DeviceProfile": {"Profile": "default", "RGBProfile": "static", "BrightnessLevel": 900},
        },
        "temps": {
            "Quiet": {"Hidden": False, "profiles": [{"fans": 30, "pump": 60}]},
            "Normal": {"Hidden": False, "profiles": [{"fans": 50, "pump": 70}]},
            "Performance": {"Hidden": False, "profiles": [{"fans": 80, "pump": 90}]},
            "Manual": {"Hidden": False, "profiles": [{"fans": 55, "pump": 75}]},
            "aioCriticalTemperature": {"Hidden": True},
        },
        "colors": {
            "HUB123": {"profiles": {"static": {"start": {"red": 0, "green": 200, "blue": 255}}, "wave": {}, "gradient": {}, "rainbow": {}, "off": {}}},
            "K100ABC": {"profiles": {"static": {"start": {"red": 0, "green": 200, "blue": 255}}, "wave": {}, "gradient": {}, "keyboard": {}, "off": {}}},
        },
        "macros_count": 3,
    }


def _fake_cc_data() -> dict[str, Any]:
    return {
        "devices": [
            {"type": "GPU", "uid": "gpu-uid-1", "name": "NVIDIA GeForce RTX 3080 Ti", "info": {
                "channels": {"fan1": {"speed_options": {"min_duty": 0, "max_duty": 100}},
                             "fan2": {"speed_options": {"min_duty": 0, "max_duty": 100}}},
                "temps": {"GPU Temp": {}, "GPU Temp Hotspot": {}},
            }},
        ],
        "status": [
            {"type": "CPU", "uid": "cpu-uid-1", "status_history": [{"temps": [{"name": "temp1", "temp": 61.5}], "channels": []}]},
            {"type": "GPU", "uid": "gpu-uid-1", "status_history": [{
                "temps": [{"name": "GPU Temp", "temp": 48.0}, {"name": "GPU Temp Hotspot", "temp": 56.0}],
                "channels": [{"name": "fan1", "rpm": 900, "duty": 45.0}, {"name": "fan2", "rpm": 920, "duty": 45.0}],
            }]},
        ],
        "profiles": [
            {"uid": "0", "name": "Default", "p_type": "Default"},
            {"uid": "p-quiet", "name": "GPU Quiet", "p_type": "Graph"},
            {"uid": "p-bal", "name": "GPU Balanced", "p_type": "Graph"},
            {"uid": "p-perf", "name": "GPU Performance", "p_type": "Graph"},
        ],
        "gpu_dev": {"type": "GPU", "uid": "gpu-uid-1", "name": "NVIDIA GeForce RTX 3080 Ti", "info": {
            "channels": {"fan1": {"speed_options": {"min_duty": 0, "max_duty": 100}},
                         "fan2": {"speed_options": {"min_duty": 0, "max_duty": 100}}},
        }},
        "gpu_settings": [
            {"channel_name": "fan1", "profile_uid": "p-bal"},
            {"channel_name": "fan2", "profile_uid": "p-bal"},
        ],
    }


def _fake_orgb_devices() -> list[openrgb.OpenRGBDevice]:
    direct = openrgb.OpenRGBMode(0, "Direct", b"")
    off = openrgb.OpenRGBMode(1, "Off", b"")
    return [
        openrgb.OpenRGBDevice(0, "ram", "Corsair Vengeance RGB Pro SL DDR4", 10, 0, [direct], [0, 200, 255]),
        openrgb.OpenRGBDevice(1, "ram", "Corsair Vengeance RGB Pro SL DDR4", 10, 0, [direct], [0, 200, 255]),
        openrgb.OpenRGBDevice(2, "gpu", "Gigabyte GeForce RTX 3080 Ti Vision OC", 5, 0, [direct], [0, 200, 255]),
        openrgb.OpenRGBDevice(3, "motherboard", "ASUS ROG STRIX B550-F GAMING WIFI II", 5, 0, [direct, off], [0, 200, 255]),
        openrgb.OpenRGBDevice(4, "mouse", "G903 LIGHTSPEED Wireless Gaming Mouse w/ HERO", 2, 1, [direct, off], [0, 0, 0]),
    ]


@pytest.fixture()
def fake_rig(monkeypatch, owner_client):
    owner_client.app.state.rig.invalidate_cache(olh=True, cc=True, orgb=True)
    calls: dict[str, list[Any]] = {"olh": [], "cc": [], "orgb": []}

    async def fake_read_olh(*_args, **_kwargs):
        return _fake_olh_data()

    async def fake_read_cc(*_args, **_kwargs):
        return _fake_cc_data()

    async def fake_list_orgb(host, port=6742, **kw):
        return _fake_orgb_devices()

    async def fake_olh_req(method, path, *, json_body=None, form_body=None, **_kwargs):
        calls["olh"].append((method, path, json_body, form_body))
        if path == "/api/temperatures/":
            return {"data": _fake_olh_data()["temps"]}
        if path == "/api/temperatures/Manual":
            return {"data": _fake_olh_data()["temps"]["Manual"]}
        return {"code": 200, "status": 1}

    async def fake_cc_req(method, path, *, json_body=None, **_kwargs):
        calls["cc"].append((method, path, json_body))
        return {}

    async def fake_apply_orgb(host, port, indices, rgb, *, off=False, mode_name=None, **kw):
        calls["orgb"].append((list(indices), tuple(rgb), off, mode_name))

    monkeypatch.setattr(rig, "_read_openlinkhub", fake_read_olh)
    monkeypatch.setattr(rig, "_read_coolercontrol", fake_read_cc)
    monkeypatch.setattr(openrgb, "list_devices", fake_list_orgb)
    monkeypatch.setattr(rig, "_olh_request", fake_olh_req)
    monkeypatch.setattr(rig, "_cc_request", fake_cc_req)
    monkeypatch.setattr(openrgb, "apply_color", fake_apply_orgb)

    async def fake_apply_grad(host, port, indices, stops, **kw):
        calls["orgb"].append((list(indices), list(stops), False, "gradient"))

    monkeypatch.setattr(openrgb, "apply_gradient", fake_apply_grad)
    return calls


def test_guest_and_csrf_blocked(guest_client, owner_client):
    assert guest_client.get("/api/owner/rig").status_code == 403
    assert guest_client.post("/api/owner/rig/preset", json={"preset": "quiet"}, headers={"X-Hub": "1"}).status_code == 403
    assert owner_client.post("/api/owner/rig/preset", json={"preset": "quiet"}, headers={"X-Hub": ""}).status_code == 403


def test_rig_snapshot_aggregates_all_three_daemons(owner_client, fake_rig):
    r = owner_client.get("/api/owner/rig")
    assert r.status_code == 200
    d = r.json()
    assert d["available"] is True
    assert all(s["ok"] for s in d["services"].values())
    assert d["active_preset"] == "balanced"
    assert d["temps"]["cpu"] == 61.5
    assert d["temps"]["gpu"] == 48.0
    assert d["temps"]["coolant"] == 34.2
    assert len(d["cooling"]["link_hub"]["channels"]) == 2
    assert len(d["cooling"]["gpu"]["channels"]) == 2
    # Two RAM sticks are grouped cleanly into one zone
    zone_ids = [z["id"] for z in d["lighting"]["zones"]]
    assert "olh:HUB123" in zone_ids
    assert "olh:K100ABC" in zone_ids
    assert "orgb:ram" in zone_ids
    ram_zone = next(z for z in d["lighting"]["zones"] if z["id"] == "orgb:ram")
    assert ram_zone["indices"] == [0, 1]
    assert "2×" in ram_zone["name"]
    assert d["keyboard"]["macros_count"] == 3


def test_rig_preset_switches_both_link_and_gpu(owner_client, fake_rig):
    owner_client.get("/api/owner/rig")
    r = owner_client.post("/api/owner/rig/preset", json={"preset": "performance"})
    assert r.status_code == 200 and r.json()["preset"] == "performance"
    assert ("POST", "/api/speed", {"deviceId": "HUB123", "channelId": -1, "profile": "Performance"}, None) in fake_rig["olh"]
    assert ("PUT", "/devices/gpu-uid-1/settings/fan1/profile", {"profile_uid": "p-perf"}) in fake_rig["cc"]
    assert ("PUT", "/devices/gpu-uid-1/settings/fan2/profile", {"profile_uid": "p-perf"}) in fake_rig["cc"]


def test_rig_manual_aio_pump_enforces_50_percent_floor(owner_client, fake_rig):
    owner_client.get("/api/owner/rig")
    r = owner_client.post("/api/owner/rig/cooling/link", json={"channel_id": 2, "duty": 15})
    assert r.status_code == 200
    # Verify pump duty sent to updateGraph was clamped to >= 50
    pump_updates = [b for m, p, b, _ in fake_rig["olh"] if p == "/api/temperatures/updateGraph" and b["updateType"] == 0]
    assert pump_updates and pump_updates[-1]["points"][0]["y"] == 50


def test_rig_gpu_manual_and_reset(owner_client, fake_rig):
    owner_client.get("/api/owner/rig")
    assert owner_client.post("/api/owner/rig/cooling/gpu", json={"channel": "fan1", "duty": 75}).status_code == 200
    assert ("PUT", "/devices/gpu-uid-1/settings/fan1/manual", {"speed_fixed": 75}) in fake_rig["cc"]
    assert owner_client.post("/api/owner/rig/cooling/gpu", json={"channel": "all", "profile_uid": "0"}).status_code == 200
    assert ("PUT", "/devices/gpu-uid-1/settings/fan1/reset", None) in fake_rig["cc"]
    assert ("PUT", "/devices/gpu-uid-1/settings/fan2/reset", None) in fake_rig["cc"]
    assert owner_client.post("/api/owner/rig/cooling/gpu", json={"channel": "nope", "duty": 50}).status_code == 404


def test_rig_rgb_master_and_per_zone(owner_client, fake_rig):
    owner_client.get("/api/owner/rig")
    r = owner_client.post("/api/owner/rig/rgb", json={"target": "all", "on": True, "rgb": [255, 80, 0]})
    assert r.status_code == 200
    expected_full = rig._srgb_to_led([255, 80, 0], 100)
    assert expected_full == (255, 20, 0)
    assert any(p == "/api/color/change" and b["deviceId"] == "HUB123" and b["startColor"]["red"] == 255 and b["startColor"]["green"] == 20 for _, p, b, _ in fake_rig["olh"])
    assert any(p == "/api/color/change" and b["deviceId"] == "K100ABC" for _, p, b, _ in fake_rig["olh"])
    assert any(idxs == [0, 1] and rgb == expected_full and off is False for idxs, rgb, off, _ in fake_rig["orgb"])

    # Brightness scaling on OpenRGB zone preserves saved sRGB base colour and applies linear gamma
    fake_rig["orgb"].clear()
    r = owner_client.post("/api/owner/rig/rgb", json={"target": "orgb:ram", "brightness": 50})
    assert r.status_code == 200
    assert fake_rig["orgb"] == [([0, 1], rig._srgb_to_led([255, 80, 0], 50), False, None)]

    # Unknown target -> 404
    assert owner_client.post("/api/owner/rig/rgb", json={"target": "orgb:unknown", "on": False}).status_code == 404


def test_rig_keyboard_profile(owner_client, fake_rig):
    owner_client.get("/api/owner/rig")
    r = owner_client.post("/api/owner/rig/keyboard/profile", json={"profile": "gaming"})
    assert r.status_code == 200
    assert ("POST", "/api/keyboard/profile/change", {"deviceId": "K100ABC", "keyboardProfileName": "gaming"}, None) in fake_rig["olh"]


def test_rig_decoupled_lighting_and_cooling_profiles(owner_client, fake_rig):
    # Save a lighting profile and a cooling profile independently
    r_l = owner_client.post("/api/owner/rig/profiles", json={"kind": "lighting", "name": "Cyberpunk"})
    assert r_l.status_code == 200 and r_l.json()["profile"]["id"] == "cyberpunk"
    r_c = owner_client.post("/api/owner/rig/profiles", json={"kind": "cooling", "name": "Quiet AI"})
    assert r_c.status_code == 200 and r_c.json()["profile"]["id"] == "quiet-ai"

    snap = owner_client.get("/api/owner/rig").json()
    assert snap["active_lighting_profile"] == "cyberpunk" and snap["lighting_profile_dirty"] is False
    assert snap["active_cooling_profile"] == "quiet-ai" and snap["cooling_profile_dirty"] is False

    # Changing cooling marks ONLY cooling dirty, NOT lighting
    assert owner_client.post("/api/owner/rig/preset", json={"preset": "quiet"}).status_code == 200
    snap = owner_client.get("/api/owner/rig").json()
    assert snap["cooling_profile_dirty"] is True
    assert snap["lighting_profile_dirty"] is False

    # Changing RGB marks ONLY lighting dirty
    assert owner_client.post("/api/owner/rig/rgb", json={"target": "all", "on": True, "rgb": [255, 0, 210]}).status_code == 200
    assert owner_client.get("/api/owner/rig").json()["lighting_profile_dirty"] is True

    # Updating lighting profile clears lighting dirty while leaving cooling dirty untouched
    r_upd = owner_client.put("/api/owner/rig/profiles/lighting/cyberpunk", json={"name": "Neon"})
    assert r_upd.status_code == 200 and r_upd.json()["profile"]["name"] == "Neon"
    snap = owner_client.get("/api/owner/rig").json()
    assert snap["lighting_profile_dirty"] is False
    assert snap["cooling_profile_dirty"] is True

    # Applying lighting profile ONLY touches RGB — NEVER cooling (/api/speed or CoolerControl)
    fake_rig["olh"].clear()
    fake_rig["cc"].clear()
    fake_rig["orgb"].clear()
    assert owner_client.post("/api/owner/rig/profiles/lighting/cyberpunk/apply").status_code == 200
    assert not any(p == "/api/speed" for _, p, _, _ in fake_rig["olh"])
    assert fake_rig["cc"] == []
    assert len(fake_rig["orgb"]) == 4

    # Applying cooling profile ONLY touches fans — NEVER RGB (OpenRGB or /api/color)
    fake_rig["olh"].clear()
    fake_rig["cc"].clear()
    fake_rig["orgb"].clear()
    assert owner_client.post("/api/owner/rig/profiles/cooling/quiet-ai/apply").status_code == 200
    assert any(p == "/api/speed" for _, p, _, _ in fake_rig["olh"])
    assert not any(p.startswith("/api/color") for _, p, _, _ in fake_rig["olh"])
    assert fake_rig["orgb"] == []
    assert any("/devices/gpu-uid-1/settings/fan1/profile" in p for _, p, _ in fake_rig["cc"])

    # Delete both
    assert owner_client.delete("/api/owner/rig/profiles/lighting/cyberpunk").status_code == 200
    assert owner_client.delete("/api/owner/rig/profiles/cooling/quiet-ai").status_code == 200
    assert owner_client.delete("/api/owner/rig/profiles/lighting/cyberpunk").status_code == 404


def test_rig_graceful_degradation_when_daemons_offline(owner_client, monkeypatch):
    owner_client.app.state.rig.invalidate_cache(olh=True, cc=True, orgb=True)
    async def fail(*a, **kw):
        raise rig.Unavailable("offline")
    async def fail_orgb(*a, **kw):
        raise openrgb.Unavailable("offline")
    monkeypatch.setattr(rig, "_read_openlinkhub", fail)
    monkeypatch.setattr(rig, "_read_coolercontrol", fail)
    monkeypatch.setattr(openrgb, "list_devices", fail_orgb)

    r = owner_client.get("/api/owner/rig")
    assert r.status_code == 200
    d = r.json()
    assert d["available"] is False
    assert all(not s["ok"] for s in d["services"].values())


def test_openrgb_binary_parser():
    """Verify openrgb.parse_controller_data decodes a v4 controller packet cleanly."""
    def pack_str(s: str) -> bytes:
        b = s.encode() + b"\x00"
        return struct.pack("<H", len(b)) + b

    mode_raw = pack_str("Direct") + struct.pack("<iIIIIIIIIIII", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1) + struct.pack("<H", 0)
    body = bytearray()
    body += struct.pack("<Ii", 0, 2)  # data_size placeholder + type=2 (GPU)
    for s in ("Test GPU", "Vendor", "Desc", "1.0", "SN1", "I2C"):
        body += pack_str(s)
    body += struct.pack("<Hi", 1, 0) + mode_raw
    body += struct.pack("<H", 0)  # 0 zones
    body += struct.pack("<H", 2)  # 2 LEDs
    body += pack_str("LED 0") + struct.pack("<I", 0) + pack_str("LED 1") + struct.pack("<I", 0)
    body += struct.pack("<H", 2) + struct.pack("<BBBBBBBB", 12, 34, 56, 0, 12, 34, 56, 0)
    dev = openrgb.parse_controller_data(2, bytes(body), 4)
    assert dev.index == 2 and dev.device_type == "gpu" and dev.name == "Test GPU"
    assert dev.led_count == 2 and dev.active_mode_name == "Direct" and dev.sample_rgb == [12, 34, 56]


def test_openrgb_gradient_interpolation():
    stops = [(0, 0, 0), (100, 0, 200)]
    res = openrgb.interpolate_gradient(stops, 5)
    assert res == [(0, 0, 0), (25, 0, 50), (50, 0, 100), (75, 0, 150), (100, 0, 200)]


def test_cueprofile_import_creates_and_plays_multilayer_scene(owner_client, fake_rig):
    sample_xml = b"""<?xml version="1.0" encoding="utf-8"?>
    <cereal><value0><profile>
      <name>Dark Cherry Test</name>
      <iconColor>#ffff5a85</iconColor>
      <properties size="dynamic">
        <value0>
          <key>LightingNode</key>
          <value>
            <lighting>
              <polymorphic_id>2147483650</polymorphic_id>
              <polymorphic_name>ColorWaveLighting</polymorphic_name>
              <ptr_wrapper><data>
                <speed>1</speed><direction>2</direction>
                <colors><first>4281930782</first><second>4281930782</second></colors>
              </data></ptr_wrapper>
            </lighting>
            <lighting>
              <polymorphic_id>2147483651</polymorphic_id>
              <polymorphic_name>RainLighting</polymorphic_name>
              <ptr_wrapper><data>
                <speed>1</speed>
                <colors><first>4294924933</first><second>4294924933</second></colors>
              </data></ptr_wrapper>
            </lighting>
          </value>
        </value0>
      </properties>
    </profile></value0></cereal>"""
    r = owner_client.post(
        "/api/owner/rig/profiles/import-cue",
        content=sample_xml,
        headers={"Content-Type": "application/xml", "X-Filename": "DarkCherry.cueprofile"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["profile"]["name"] == "Dark Cherry Test"
    assert body["profile"]["layered"] is True
    assert body["profile"]["layer_count"] == 2
    # Never touches fan cooling when importing a lighting theme
    assert not any(p == "/api/speed" for _, p, _, _ in fake_rig["olh"])
    assert fake_rig["cc"] == []

    # Live FX engine is active with both Wave and Rain layers
    snap = owner_client.get("/api/owner/rig").json()
    fx = snap["lighting"]["fx"]
    assert fx["active"] is True
    assert [l["type"] for l in fx["scene"]["layers"]] == ["wave", "rain"]

    # Adjust speed & stop cleanly
    assert owner_client.post("/api/owner/rig/fx", json={"action": "params", "speed": 1.75, "brightness": 80}).status_code == 200
    fx2 = owner_client.get("/api/owner/rig").json()["lighting"]["fx"]
    assert fx2["speed"] == 1.75 and fx2["brightness"] == 80
    assert owner_client.post("/api/owner/rig/fx", json={"action": "stop"}).status_code == 200
    assert owner_client.get("/api/owner/rig").json()["lighting"]["fx"]["active"] is False


def test_rig_fx_frame_compositor_renders_multilayer_pixels():
    from app import rig_fx
    import random
    dev = rig_fx._TargetDevice("olh", 0, "fans", "Test Fan", 10, [i / 9 for i in range(10)], [0.0] * 10)
    layers = [
        rig_fx._compile_layer({"type": "solid", "color": [57, 20, 30], "opacity": 1.0, "blend": "alpha"}),
        rig_fx._compile_layer({"type": "wave", "color": [255, 90, 133], "speed": 1.0, "direction": 1.0, "opacity": 0.8, "blend": "add"}),
        rig_fx._compile_layer({"type": "rain", "color": [255, 255, 255], "density": 0.8, "speed": 1.0, "opacity": 0.9, "blend": "add"}),
    ]
    rain_s, streak_s = {}, {}
    rig_fx.render_frame([dev], layers, 0.5, 0.04, 1.0, rain_s, streak_s, random.Random(42))
    # Verify non-zero LED RGB values were written into packet buffer past the 22-byte header
    pixels = [tuple(dev.pkt[22 + i * 4 : 22 + i * 4 + 3]) for i in range(10)]
    assert any(r > 20 for r, g, b in pixels)
    assert len(set(pixels)) > 1  # per-LED spatial variation across the fan ring


def test_builtin_borg_lighting_variations_render_and_respect_deletion(owner_client, fake_rig):
    from app import rig_fx
    import random

    snap = owner_client.get("/api/owner/rig").json()
    by_id = {p["id"]: p for p in snap["lighting_profiles"]}
    assert "borg-unimatrix" in by_id and by_id["borg-unimatrix"]["layered"] is True
    assert "borg-alcove" in by_id and by_id["borg-alcove"]["layered"] is True
    assert "borg-assimilation" in by_id and by_id["borg-assimilation"]["layered"] is True

    # Apply Borg variations and verify live multi-layer scenes render across every device kind
    for pid, expected_layer in (("borg-unimatrix", "matrix"), ("borg-alcove", "matrix"), ("borg-assimilation", "surge")):
        r = owner_client.post(f"/api/owner/rig/profiles/lighting/{pid}/apply")
        assert r.status_code == 200
        fx = owner_client.get("/api/owner/rig").json()["lighting"]["fx"]
        assert fx["active"] is True and fx["scene"]["id"] == pid
        layer_types = [l["type"] for l in fx["scene"]["layers"]]
        assert expected_layer in layer_types

        compiled = [rig_fx._compile_layer(l) for l in fx["scene"]["layers"]]
        devs = [
            rig_fx._TargetDevice("olh", 0, "fans", "QX Fan", 12, [i / 11 for i in range(12)], [0.0] * 12),
            rig_fx._TargetDevice("olh", 1, "keyboard", "K100", 20, [i / 19 for i in range(20)], [0.0] * 20),
            rig_fx._TargetDevice("orgb", 2, "gpu", "3080 Ti", 5, [i / 4 for i in range(5)], [0.0] * 5),
        ]
        rig_fx.render_frame(devs, compiled, 0.75, 0.066, 1.0, {}, {}, random.Random(7))
        for dev in devs:
            pixels = [tuple(dev.pkt[22 + i * 4 : 22 + i * 4 + 3]) for i in range(dev.led_count)]
            assert any(g > 40 for r, g, b in pixels), f"{pid} produced dark green channel on {dev.kind}"
            assert len(set(pixels)) > 1, f"{pid} had flat output on {dev.kind}"

    # Deleting a built-in profile must stay deleted (never re-seeded)
    assert owner_client.delete("/api/owner/rig/profiles/lighting/borg-assimilation").status_code == 200
    snap2 = owner_client.get("/api/owner/rig").json()
    assert "borg-assimilation" not in {p["id"] for p in snap2["lighting_profiles"]}
    assert "borg-unimatrix" in {p["id"] for p in snap2["lighting_profiles"]}


def test_reactive_keypress_and_keyripple_layers_and_toggle(owner_client, fake_rig):
    from app import rig_fx
    import random

    # Borg: Alcove starts with reactive typing enabled; toggling it via /fx updates status cleanly
    assert owner_client.post("/api/owner/rig/profiles/lighting/borg-alcove/apply").status_code == 200
    fx = owner_client.get("/api/owner/rig").json()["lighting"]["fx"]
    assert fx["active"] is True and fx["reactive"] is True
    assert owner_client.post("/api/owner/rig/fx", json={"action": "params", "reactive": False}).status_code == 200
    assert owner_client.get("/api/owner/rig").json()["lighting"]["fx"]["reactive"] is False
    assert owner_client.post("/api/owner/rig/fx", json={"action": "params", "reactive": True}).status_code == 200
    assert owner_client.get("/api/owner/rig").json()["lighting"]["fx"]["reactive"] is True

    # Simulate a 3x3 keyboard LED grid where center key (idx=4, x=1, y=1) is pressed
    coords = [(float(i % 3), float(i // 3)) for i in range(9)]
    dev = rig_fx._TargetDevice(
        "olh", 0, "keyboard", "K100", 9,
        [i / 8 for i in range(9)], [0.0] * 9,
        led_xy=coords, key_to_led={30: 4},
    )
    layers = [
        rig_fx._compile_layer({"type": "keypress", "target": "keyboard", "opacity": 0.9, "tail": 0.5, "color": [255, 215, 95], "color2": [216, 163, 40]}),
        rig_fx._compile_layer({"type": "keyripple", "target": "keyboard", "opacity": 0.6, "speed": 0.8, "width": 0.5, "tail": 0.5, "color": [94, 255, 145], "color2": [46, 232, 108]}),
    ]
    kstate = {"glows": {4: 1.0}, "ripples": [[1.0, 1.0, 0.08]]}
    rig_fx.render_frame([dev], layers, 0.1, 0.05, 1.0, {}, {}, random.Random(1), key_state=kstate, real_dt=0.05)
    pixels = [tuple(dev.pkt[22 + i * 4 : 22 + i * 4 + 3]) for i in range(9)]
    # Pressed center key glows bright gold (high R and G), and neighbouring keys catch the emerald ripple
    assert pixels[4][0] > 150 and pixels[4][1] > 100
    assert pixels[1][1] > 20 and pixels[3][1] > 20 and pixels[5][1] > 20 and pixels[7][1] > 20


def test_builtin_lcars_lighting_variations_render_with_reactive_keys(owner_client, fake_rig):
    from app import rig_fx
    import random

    snap = owner_client.get("/api/owner/rig").json()
    by_id = {p["id"]: p for p in snap["lighting_profiles"]}
    assert "lcars-starfield" in by_id and by_id["lcars-starfield"]["layered"] is True
    assert "lcars-subspace" in by_id and by_id["lcars-subspace"]["layered"] is True
    assert "citadel-obsidian" in by_id and by_id["citadel-obsidian"]["layered"] is True
    assert "citadel-aether" in by_id and by_id["citadel-aether"]["layered"] is True

    coords = [(float(i % 3), float(i // 3)) for i in range(9)]
    for pid, expected_fan_layer in (
        ("lcars-starfield", "rain"),
        ("lcars-subspace", "surge"),
        ("citadel-obsidian", "streak"),
        ("citadel-aether", "surge"),
    ):
        r = owner_client.post(f"/api/owner/rig/profiles/lighting/{pid}/apply")
        assert r.status_code == 200
        fx = owner_client.get("/api/owner/rig").json()["lighting"]["fx"]
        assert fx["active"] is True and fx["reactive"] is True and fx["scene"]["id"] == pid
        layer_types = [l["type"] for l in fx["scene"]["layers"]]
        assert expected_fan_layer in layer_types
        assert "keypress" in layer_types and "keyripple" in layer_types

        compiled = [rig_fx._compile_layer(l) for l in fx["scene"]["layers"]]
        devs = [
            rig_fx._TargetDevice("olh", 0, "fans", "QX Fan", 12, [i / 11 for i in range(12)], [0.0] * 12),
            rig_fx._TargetDevice("olh", 1, "keyboard", "K100", 9, [i / 8 for i in range(9)], [0.0] * 9, led_xy=coords, key_to_led={30: 4}),
            rig_fx._TargetDevice("orgb", 2, "gpu", "3080 Ti", 5, [i / 4 for i in range(5)], [0.0] * 5),
        ]
        kstate = {"glows": {4: 1.0}, "ripples": [[1.0, 1.0, 0.08]]}
        rig_fx.render_frame(devs, compiled, 0.75, 0.066, 1.0, {}, {}, random.Random(11), key_state=kstate, real_dt=0.066)
        for dev in devs:
            pixels = [tuple(dev.pkt[22 + i * 4 : 22 + i * 4 + 3]) for i in range(dev.led_count)]
            assert any(b > 40 for r, g, b in pixels), f"{pid} produced dark blue/violet channel on {dev.kind}"
            assert len(set(pixels)) > 1, f"{pid} had flat output on {dev.kind}"


def test_theme_hardware_sync_switches_rig_and_goxlr_profiles(guest_client, owner_client, fake_rig):
    # Guest and missing CSRF header must be rejected
    assert guest_client.post("/api/owner/theme/sync-hardware", json={"family": "borg"}, headers={"X-Hub": "1"}).status_code == 403
    assert owner_client.post("/api/owner/theme/sync-hardware", json={"family": "borg"}, headers={"X-Hub": ""}).status_code == 403

    # Clear any remembered family overrides from earlier tests in the shared session DB
    prefs = rig._prefs()
    prefs.pop("theme_lighting", None)
    rig._save_prefs(prefs)

    # Stub GoXLR client on app.state.goxlr
    audio_cmds: list[tuple[str, dict[str, Any]]] = []
    state_holder = {"profile": "Default"}

    class FakeGoXLR:
        configured = True

        async def mixer(self):
            return (
                "SER123",
                {"profile_name": state_holder["profile"]},
                {"files": {"profiles": ["Default", "LCARS", "Borg", "Citadel"]}},
            )

        async def fresh_mixer(self):
            return await self.mixer()

        async def command(self, serial: str, cmd: dict[str, Any]):
            audio_cmds.append((serial, cmd))
            if "LoadProfile" in cmd:
                state_holder["profile"] = cmd["LoadProfile"][0]

    old_gx = owner_client.app.state.goxlr
    owner_client.app.state.goxlr = FakeGoXLR()
    try:
        for fam, exp_rig, exp_audio in (
            ("citadel", "citadel-obsidian", "Citadel"),
            ("lcars", "lcars-starfield", "LCARS"),
            ("borg", "borg-alcove", "Borg"),
        ):
            r = owner_client.post("/api/owner/theme/sync-hardware", json={"family": fam})
            assert r.status_code == 200
            body = r.json()
            assert body == {"ok": True, "family": fam, "rig": exp_rig, "audio": exp_audio}
            assert owner_client.get("/api/owner/rig").json()["active_lighting_profile"] == exp_rig

        assert [c[1] for c in audio_cmds] == [
            {"LoadProfileColours": "Citadel"},
            {"LoadProfileColours": "LCARS"},
            {"LoadProfileColours": "Borg"},
        ]

        # Manually applying LCARS: Subspace remembers it as the preferred LCARS rig profile
        assert owner_client.post("/api/owner/rig/profiles/lighting/lcars-subspace/apply").status_code == 200
        r2 = owner_client.post("/api/owner/theme/sync-hardware", json={"family": "lcars"})
        assert r2.status_code == 200 and r2.json()["rig"] == "lcars-subspace" and r2.json()["audio"] == "LCARS"
    finally:
        owner_client.app.state.goxlr = old_gx


