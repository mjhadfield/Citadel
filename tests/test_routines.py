"""The Routines page (app/routines.py, /api/owner/routines). Home Assistant is a fake transport: no test reaches Probe-1."""
from __future__ import annotations

import copy
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from app import config, homeassistant as ha, routines

LONDON = ZoneInfo("Europe/London")
TUESDAY_MORNING = datetime(2026, 11, 24, 6, 0, tzinfo=LONDON)       # Tue 24 Nov 2026, 06:00


def morning(on="on", time="07:45:00", days="mon,tue,wed,thu,fri", skip="off", script="off", extra=()):
    states = [
        {"entity_id": "automation.morning_routine", "state": on,
         "attributes": {"id": "morning_routine", "friendly_name": "Morning routine", "last_triggered": "2026-11-23T07:45:00+00:00"}},
        {"entity_id": "input_datetime.morning_routine_time", "state": time, "attributes": {}},
        {"entity_id": "input_text.morning_routine_days", "state": days, "attributes": {}},
        {"entity_id": "input_boolean.morning_routine_skip", "state": skip, "attributes": {}},
        {"entity_id": "script.morning_routine", "state": script, "attributes": {"icon": "mdi:weather-sunset-up"}},
        # an automation without a time helper is not a routine
        {"entity_id": "automation.something_else", "state": "on", "attributes": {"friendly_name": "Something else"}},
        {"entity_id": "light.bedroom", "state": "on", "attributes": {
            "friendly_name": "Bedroom", "is_hue_group": True, "hue_type": "room",
            "lights": ["Bedroom Main"], "supported_color_modes": ["color_temp", "xy"], "min_color_temp_kelvin": 2000, "max_color_temp_kelvin": 6500,
        }},
        {"entity_id": "light.bedroom_bedroom_main", "state": "on", "attributes": {
            "friendly_name": "Bedroom Main", "supported_color_modes": ["color_temp", "xy"], "min_color_temp_kelvin": 2000, "max_color_temp_kelvin": 6500,
        }},
        {"entity_id": "scene.bedroom_morning", "state": "scening", "attributes": {"friendly_name": "Bedroom Morning", "group_name": "Bedroom", "name": "Morning"}},
        {"entity_id": "notify.bedroom_bedroom_announce", "state": "unknown", "attributes": {"friendly_name": "Bedroom Announce"}},
        {"entity_id": "notify.bedroom_bedroom_speak", "state": "unknown", "attributes": {"friendly_name": "Bedroom Speak"}},
        {"entity_id": "notify.everywhere_announce", "state": "unknown", "attributes": {"friendly_name": "Everywhere Announce"}},
    ]
    return states + list(extra)


def morning_script_config():
    return {
        "alias": "Morning routine",
        "description": "Morning wake up",
        "icon": "mdi:weather-sunset-up",
        "mode": "single",
        "sequence": [
            {"action": "notify.send_message", "target": {"entity_id": "notify.bedroom_bedroom_announce"}, "data": {"message": "Good morning Mike, please wake up."}},
            {"action": "light.turn_on", "target": {"entity_id": "light.bedroom_bedroom_main"}, "data": {"brightness_pct": 75, "color_temp_kelvin": 5500}},
            {"delay": {"seconds": 4}},
            {"action": "alexa_devices.send_info_skill", "data": {"device_id": "dev_bedroom", "info_skill": "fun_fact"}},
            {"delay": {"seconds": 12}},
            {"action": "alexa_devices.send_text_command", "data": {"device_id": "dev_bedroom", "text_command": "play DJ on Spotify"}},
        ],
    }


def morning_auto_config():
    return {
        "id": "morning_routine",
        "alias": "Morning routine",
        "description": "Runs script.morning_routine",
        "triggers": [{"trigger": "time", "at": "input_datetime.morning_routine_time"}],
        "conditions": [{"condition": "template", "value_template": "{{ now().strftime('%a') | lower in states('input_text.morning_routine_days').split(',') }}"}],
        "actions": [{"if": [{"condition": "state", "entity_id": "input_boolean.morning_routine_skip", "state": "on"}],
                     "then": [{"action": "input_boolean.turn_off", "target": {"entity_id": "input_boolean.morning_routine_skip"}}],
                     "else": [{"action": "script.turn_on", "target": {"entity_id": "script.morning_routine"}}]}],
        "mode": "single",
    }


@pytest.fixture
def fake(client, tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("test-token\n")
    monkeypatch.setattr(config, "HA_TOKEN_FILE", token)
    monkeypatch.setattr(config, "HA_URL", "http://ha.test")
    monkeypatch.setattr(ha, "_now", lambda: TUESDAY_MORNING)

    box = {
        "states": morning(),
        "sent": [],
        "ws_sent": [],
        "status": 200,
        "down": False,
        "is_admin": True,
        "fail_post_auto": False,
        "scripts": {"morning_routine": morning_script_config()},
        "autos": {"morning_routine": morning_auto_config()},
        "helpers": {
            "input_datetime": [{"id": "morning_routine_time", "name": "Morning routine time", "has_date": False, "has_time": True}],
            "input_text": [{"id": "morning_routine_days", "name": "Morning routine days", "min": 0, "max": 40, "mode": "text"}],
            "input_boolean": [{"id": "morning_routine_skip", "name": "Morning routine skip"}],
        },
        "devices": [
            {"id": "dev_bedroom", "name": "Bedroom", "name_by_user": None, "model": "Echo Dot"},
            {"id": "dev_everywhere", "name": "Everywhere", "name_by_user": None, "model": "Speaker Group"},
            {"id": "dev_account", "name": "private@example.com", "name_by_user": None, "model": None},
        ],
        "entities": [
            {"entity_id": "notify.bedroom_bedroom_announce", "platform": "alexa_devices", "device_id": "dev_bedroom"},
            {"entity_id": "notify.bedroom_bedroom_speak", "platform": "alexa_devices", "device_id": "dev_bedroom"},
            {"entity_id": "notify.everywhere_announce", "platform": "alexa_devices", "device_id": "dev_everywhere"},
            {"entity_id": "notify.mobile", "platform": "mobile_app", "device_id": "dev_phone"},
        ],
        "services": [
            {"domain": "alexa_devices", "services": {
                "send_info_skill": {"fields": {"info_skill": {"selector": {"select": {"options": ["fun_fact", "weather", "good_morning"]}}}}}
            }}
        ],
    }

    def set_state(eid: str, state: str, attrs: dict | None = None) -> None:
        for s in box["states"]:
            if s["entity_id"] == eid:
                s["state"] = state
                if attrs:
                    s.setdefault("attributes", {}).update(attrs)
                return
        box["states"].append({"entity_id": eid, "state": state, "attributes": attrs or {}})

    def del_state(eid: str) -> None:
        box["states"] = [s for s in box["states"] if s["entity_id"] != eid]

    def handler(request: httpx.Request) -> httpx.Response:
        if box["down"]:
            raise httpx.ConnectError("no route to host")
        assert request.headers["Authorization"] == "Bearer test-token"
        p = request.url.path
        if request.method == "GET" and p == "/api/states":
            return httpx.Response(box["status"], json=box["states"])
        if request.method == "GET" and p == "/api/services":
            return httpx.Response(box["status"], json=box["services"])
        if p.startswith("/api/config/script/config/"):
            sid = p.split("/")[-1]
            if request.method == "GET":
                if sid not in box["scripts"]:
                    return httpx.Response(404, json={"message": "Not found"})
                return httpx.Response(box["status"], json=box["scripts"][sid])
            if request.method == "POST":
                body = json.loads(request.content)
                box["sent"].append((p, body))
                box["scripts"][sid] = body
                set_state(f"script.{sid}", "off", {"friendly_name": body.get("alias", sid), "icon": body.get("icon")})
                return httpx.Response(box["status"], json={"result": "ok"})
            if request.method == "DELETE":
                box["sent"].append((p, {}))
                if sid not in box["scripts"]:
                    return httpx.Response(404, json={"message": "Not found"})
                box["scripts"].pop(sid, None)
                del_state(f"script.{sid}")
                return httpx.Response(box["status"], json={"result": "ok"})
        if p.startswith("/api/config/automation/config/"):
            aid = p.split("/")[-1]
            if request.method == "GET":
                if aid not in box["autos"]:
                    return httpx.Response(404, json={"message": "Not found"})
                return httpx.Response(box["status"], json=box["autos"][aid])
            if request.method == "POST":
                if box["fail_post_auto"]:
                    return httpx.Response(500, json={"message": "boom"})
                body = json.loads(request.content)
                box["sent"].append((p, body))
                box["autos"][aid] = body
                rid = body.get("id") or aid
                existing = next((s for s in box["states"] if s["entity_id"] == f"automation.{rid}"), None)
                set_state(f"automation.{rid}", existing["state"] if existing else "on", {"id": aid, "friendly_name": body.get("alias", rid)})
                return httpx.Response(box["status"], json={"result": "ok"})
            if request.method == "DELETE":
                box["sent"].append((p, {}))
                cfg = box["autos"].pop(aid, None)
                if not cfg:
                    return httpx.Response(404, json={"message": "Not found"})
                del_state(f"automation.{cfg.get('id', aid)}")
                return httpx.Response(box["status"], json={"result": "ok"})

        body = json.loads(request.content) if request.content else {}
        box["sent"].append((p, body))
        if p == "/api/services/automation/turn_on":
            set_state(body["entity_id"], "on")
        elif p == "/api/services/automation/turn_off":
            set_state(body["entity_id"], "off")
        elif p == "/api/services/input_datetime/set_datetime":
            set_state(body["entity_id"], body["time"])
        elif p == "/api/services/input_text/set_value":
            set_state(body["entity_id"], body["value"])
        elif p == "/api/services/input_boolean/turn_on":
            set_state(body["entity_id"], "on")
        elif p == "/api/services/input_boolean/turn_off":
            set_state(body["entity_id"], "off")
        return httpx.Response(box["status"], json=[])

    async def ws_handler(commands: list[dict]) -> list:
        if box["down"]:
            raise ha.Unavailable("Home Assistant isn't answering (Probe-1)")
        out = []
        for c in commands:
            box["ws_sent"].append(copy.deepcopy(c))
            t = c["type"]
            if t == "auth/current_user":
                out.append({"id": "citadel", "name": "Citadel", "is_admin": box["is_admin"], "is_owner": False})
                continue
            if not box["is_admin"] and t in (
                "config/device_registry/list", "config/entity_registry/list",
                "input_datetime/create", "input_datetime/update", "input_datetime/delete",
                "input_text/create", "input_text/update", "input_text/delete",
                "input_boolean/create", "input_boolean/update", "input_boolean/delete",
            ):
                raise ha.AdminRequired("Citadel's Home Assistant user needs admin rights to create or edit routines")
            if t == "config/device_registry/list":
                out.append(copy.deepcopy(box["devices"]))
            elif t == "config/entity_registry/list":
                out.append(copy.deepcopy(box["entities"]))
            elif t.endswith("/list"):
                dom = t.split("/")[0]
                out.append(copy.deepcopy(box["helpers"][dom]))
            elif t.endswith("/create"):
                dom = t.split("/")[0]
                hid = c["name"]
                item = {k: v for k, v in c.items() if k != "type"}
                item["id"] = hid
                box["helpers"][dom].append(item)
                set_state(f"{dom}.{hid}", "00:00:00" if dom == "input_datetime" else ("" if dom == "input_text" else "off"))
                out.append(copy.deepcopy(item))
            elif t.endswith("/update"):
                dom = t.split("/")[0]
                hid = c[f"{dom}_id"]
                for item in box["helpers"][dom]:
                    if item["id"] == hid:
                        item.update({k: v for k, v in c.items() if k not in ("type", f"{dom}_id")})
                        out.append(copy.deepcopy(item))
                        break
                else:
                    raise ha.WsError("not found", code="not_found")
            elif t.endswith("/delete"):
                dom = t.split("/")[0]
                hid = c[f"{dom}_id"]
                box["helpers"][dom] = [h for h in box["helpers"][dom] if h["id"] != hid]
                del_state(f"{dom}.{hid}")
                out.append(None)
            else:
                out.append(None)
        return out

    monkeypatch.setattr(ha, "TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setattr(ha, "WS_HANDLER", ws_handler)
    return box


# ---- reading -------------------------------------------------------------------------------------------------------

def test_a_routine_is_an_automation_with_a_time_helper(owner_client, fake):
    got = owner_client.get("/api/owner/routines").json()
    assert got["available"] and got["configured"]
    [r] = got["routines"]
    assert r["id"] == "morning_routine" and r["name"] == "Morning routine"
    assert r["on"] and r["time"] == "07:45" and r["days"] == ["mon", "tue", "wed", "thu", "fri"]
    assert r["can_days"] and r["can_skip"] and r["can_run"] and not r["skip"] and not r["running"]
    assert r["next_run"] == "2026-11-24T07:45:00+00:00" and r["skipped_run"] is None
    assert r["last_run"] == "2026-11-23T07:45:00+00:00"


def test_skip_moves_the_next_run_on_and_names_the_skipped_one(owner_client, fake):
    fake["states"] = morning(skip="on")
    [r] = owner_client.get("/api/owner/routines").json()["routines"]
    assert r["skipped_run"] == "2026-11-24T07:45:00+00:00" and r["next_run"] == "2026-11-25T07:45:00+00:00"


def test_next_run_follows_the_days_and_the_time_of_day():
    at = lambda h, m: datetime(2026, 11, 27, h, m, tzinfo=LONDON)        # Friday 27 Nov
    nxt, _ = routines.next_runs(at(8, 0), True, "07:45", ["mon", "tue", "wed", "thu", "fri"], False)
    assert nxt == datetime(2026, 11, 30, 7, 45, tzinfo=LONDON)             # past Friday's time: Monday, over the weekend
    nxt, _ = routines.next_runs(at(7, 44), True, "07:45", ["fri"], False)
    assert nxt == at(7, 45)
    nxt, skipped = routines.next_runs(at(8, 0), True, "07:45", ["fri"], True)
    assert skipped == datetime(2026, 12, 4, 7, 45, tzinfo=LONDON) and nxt == datetime(2026, 12, 11, 7, 45, tzinfo=LONDON)
    assert routines.next_runs(at(8, 0), False, "07:45", ["fri"], False) == (None, None)       # off
    assert routines.next_runs(at(8, 0), True, "07:45", [], False) == (None, None)             # no days
    assert routines.next_runs(at(8, 0), True, None, ["fri"], False) == (None, None)           # time unknown


def test_missing_helpers_mean_every_day_and_no_skip_or_run(owner_client, fake):
    fake["states"] = [s for s in morning() if not s["entity_id"].startswith(("input_text.", "input_boolean.", "script."))]
    [r] = owner_client.get("/api/owner/routines").json()["routines"]
    assert r["days"] == list(routines.DAYS) and not r["can_days"] and not r["can_skip"] and not r["can_run"]


def test_no_token_is_not_set_up(owner_client, fake, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "HA_TOKEN_FILE", tmp_path / "missing")
    assert owner_client.get("/api/owner/routines").json() == {"configured": False, "available": False, "routines": []}


def test_home_assistant_down_or_refusing_says_so(owner_client, fake):
    fake["down"] = True
    got = owner_client.get("/api/owner/routines").json()
    assert not got["available"] and "isn't answering" in got["error"]
    fake["down"], fake["status"] = False, 401
    got = owner_client.get("/api/owner/routines").json()
    assert not got["available"] and "refused" in got["error"]


def test_guests_cant_see_or_change_routines(guest_client, fake):
    assert guest_client.get("/api/owner/routines").status_code in (401, 403)
    assert guest_client.get("/api/owner/routines/catalog").status_code in (401, 403)
    assert guest_client.get("/api/owner/routines/morning_routine").status_code in (401, 403)
    assert guest_client.post("/api/owner/routines/morning_routine", json={"on": False}, headers={"X-Hub": "1"}).status_code in (401, 403)
    assert guest_client.post("/api/owner/routines", json={"name": "X", "time": "08:00", "days": ["mon"], "steps": [{"type": "delay", "seconds": 2}]}, headers={"X-Hub": "1"}).status_code in (401, 403)
    assert guest_client.put("/api/owner/routines/morning_routine", json={"name": "X", "time": "08:00", "days": ["mon"], "steps": [{"type": "delay", "seconds": 2}]}, headers={"X-Hub": "1"}).status_code in (401, 403)
    assert guest_client.delete("/api/owner/routines/morning_routine", headers={"X-Hub": "1"}).status_code in (401, 403)
    assert fake["sent"] == []


# ---- changing ------------------------------------------------------------------------------------------------------

def post(client, body, rid="morning_routine"):
    return client.post(f"/api/owner/routines/{rid}", json=body, headers={"X-Hub": "1"})


@pytest.mark.parametrize("body, call", [
    ({"on": False}, ("/api/services/automation/turn_off", {"entity_id": "automation.morning_routine"})),
    ({"on": True}, ("/api/services/automation/turn_on", {"entity_id": "automation.morning_routine"})),
    ({"time": "06:15"}, ("/api/services/input_datetime/set_datetime", {"entity_id": "input_datetime.morning_routine_time", "time": "06:15:00"})),
    ({"days": ["sat", "mon"]}, ("/api/services/input_text/set_value", {"entity_id": "input_text.morning_routine_days", "value": "mon,sat"})),
    ({"days": []}, ("/api/services/input_text/set_value", {"entity_id": "input_text.morning_routine_days", "value": ""})),
    ({"skip": True}, ("/api/services/input_boolean/turn_on", {"entity_id": "input_boolean.morning_routine_skip"})),
    ({"run": True}, ("/api/services/script/turn_on", {"entity_id": "script.morning_routine"})),
])
def test_each_change_is_one_service_call(owner_client, fake, body, call):
    resp = post(owner_client, body)
    assert resp.status_code == 200, resp.text
    assert fake["sent"] == [call]


@pytest.mark.parametrize("body", [{}, {"on": True, "skip": True}, {"time": "7:45"}, {"time": "24:00"}, {"days": ["monday"]},
                                  {"run": False}, {"name": "x"}])
def test_bad_changes_are_refused_before_home_assistant_is_asked(owner_client, fake, body):
    assert post(owner_client, body).status_code == 422
    assert fake["sent"] == []


def test_only_routines_can_be_changed(owner_client, fake):
    assert post(owner_client, {"on": False}, rid="something_else").status_code == 404      # an automation, not a routine
    assert post(owner_client, {"on": False}, rid="Bad-Id").status_code == 404
    assert post(owner_client, {"on": False}, rid="nope").status_code == 404
    assert fake["sent"] == []


def test_a_change_the_routine_has_no_helper_for_is_refused(owner_client, fake):
    fake["states"] = [s for s in morning() if not s["entity_id"].startswith(("input_boolean.", "script."))]
    assert post(owner_client, {"skip": True}).status_code == 404
    assert post(owner_client, {"run": True}).status_code == 404
    assert fake["sent"] == []


def test_home_assistant_refusing_a_change_is_a_503_with_its_reason(owner_client, fake):
    fake["down"] = True
    resp = post(owner_client, {"on": False})
    assert resp.status_code == 503 and "isn't answering" in resp.json()["detail"]


# ---- catalog, detail, create, update, delete -----------------------------------------------------------------------

def test_catalog_filters_account_device_and_reports_capabilities(owner_client, fake):
    res = owner_client.get("/api/owner/routines/catalog")
    assert res.status_code == 200
    cat = res.json()
    assert cat["configured"] and cat["available"] and cat["can_manage"]
    echo_names = [e["name"] for e in cat["echos"]]
    assert echo_names == ["Bedroom", "Everywhere"]
    assert "private@example.com" not in json.dumps(cat)
    bedroom, everywhere = cat["echos"]
    assert bedroom["supports_commands"] is True and bedroom["speak_entity"] == "notify.bedroom_bedroom_speak"
    assert everywhere["supports_commands"] is False and everywhere["speak_entity"] is None
    assert any(l["entity_id"] == "light.bedroom" and l["is_group"] for l in cat["lights"])
    assert any(l["entity_id"] == "light.bedroom_bedroom_main" and not l["is_group"] for l in cat["lights"])
    assert any(sc["entity_id"] == "scene.bedroom_morning" for sc in cat["scenes"])
    assert cat["info_skills"][0] == {"id": "fun_fact", "label": "Fun fact"}


def test_catalog_falls_back_gracefully_when_not_admin(owner_client, fake):
    fake["is_admin"] = False
    res = owner_client.get("/api/owner/routines/catalog")
    assert res.status_code == 200
    cat = res.json()
    assert cat["can_manage"] is False
    assert [e["name"] for e in cat["echos"]] == ["Bedroom", "Everywhere"]


def test_detail_parses_morning_routine_and_passthrough_steps(owner_client, fake):
    res = owner_client.get("/api/owner/routines/morning_routine")
    assert res.status_code == 200
    d = res.json()
    assert d["id"] == "morning_routine" and d["name"] == "Morning routine"
    assert [s["type"] for s in d["steps"]] == ["echo_say", "light", "delay", "alexa_info", "delay", "alexa_command"]
    assert d["steps"][0]["message"] == "Good morning Mike, please wake up."
    assert d["steps"][1]["brightness"] == 75 and d["steps"][1]["kelvin"] == 5500

    # Lossless round-trip of scene, custom service, and raw control-flow step
    fake["scripts"]["morning_routine"]["sequence"].extend([
        {"action": "scene.turn_on", "target": {"entity_id": "scene.bedroom_morning"}, "data": {"transition": 2}},
        {"action": "switch.turn_on", "target": {"entity_id": "switch.kettle"}, "data": {"foo": "bar"}},
        {"if": [{"condition": "state", "entity_id": "light.bedroom", "state": "on"}], "then": []},
    ])
    d2 = owner_client.get("/api/owner/routines/morning_routine").json()
    assert [s["type"] for s in d2["steps"][-3:]] == ["scene", "service", "raw"]
    assert d2["steps"][-2] == {"type": "service", "action": "switch.turn_on", "entity_id": "switch.kettle", "target": None, "data": {"foo": "bar"}}
    assert d2["steps"][-1]["raw"]["if"][0]["entity_id"] == "light.bedroom"


def test_create_routine_creates_helpers_script_and_automation(owner_client, fake):
    body = {
        "name": "Bedtime Wind-Down!",
        "on": False,
        "time": "22:30",
        "days": ["fri", "mon", "mon"],
        "steps": [
            {"type": "echo_say", "entity_id": "notify.bedroom_bedroom_speak", "message": "Time for bed"},
            {"type": "light", "entity_id": "light.bedroom_bedroom_main", "state": "on", "brightness": 30, "color_mode": "rgb", "rgb": [255, 120, 40], "transition": 2},
            {"type": "delay", "seconds": 5},
            {"type": "scene", "entity_id": "scene.bedroom_morning"},
            {"type": "service", "action": "switch.turn_off", "entity_id": "switch.fan", "data": {}},
        ],
    }
    res = owner_client.post("/api/owner/routines", json=body, headers={"X-Hub": "1"})
    assert res.status_code == 200, res.text
    assert res.json() == {"ok": True, "id": "bedtime_wind_down"}

    assert any(h["id"] == "bedtime_wind_down_time" and h["name"] == "Bedtime Wind-Down! time" for h in fake["helpers"]["input_datetime"])
    assert any(h["id"] == "bedtime_wind_down_days" and h["name"] == "Bedtime Wind-Down! days" for h in fake["helpers"]["input_text"])
    assert any(h["id"] == "bedtime_wind_down_skip" and h["name"] == "Bedtime Wind-Down! skip" for h in fake["helpers"]["input_boolean"])
    assert fake["scripts"]["bedtime_wind_down"]["alias"] == "Bedtime Wind-Down!"
    assert fake["autos"]["bedtime_wind_down"]["alias"] == "Bedtime Wind-Down!"

    view = owner_client.get("/api/owner/routines").json()["routines"]
    created = next(r for r in view if r["id"] == "bedtime_wind_down")
    assert created["on"] is False
    assert created["time"] == "22:30"
    assert created["days"] == ["mon", "fri"]


def test_create_rejects_duplicate_and_bad_payloads(owner_client, fake):
    dup = {
        "name": "Morning routine",
        "on": True,
        "time": "08:00",
        "days": ["mon"],
        "steps": [{"type": "delay", "seconds": 4}],
    }
    assert owner_client.post("/api/owner/routines", json=dup, headers={"X-Hub": "1"}).status_code == 409

    no_steps = {**dup, "name": "Other", "steps": []}
    assert owner_client.post("/api/owner/routines", json=no_steps, headers={"X-Hub": "1"}).status_code == 422

    bad_slug = {**dup, "name": "!!!"}
    assert owner_client.post("/api/owner/routines", json=bad_slug, headers={"X-Hub": "1"}).status_code == 422


def test_create_rolls_back_helpers_and_script_on_failure(owner_client, fake):
    fake["fail_post_auto"] = True
    body = {
        "name": "Temp Routine",
        "on": True,
        "time": "09:00",
        "days": ["sat"],
        "steps": [{"type": "delay", "seconds": 3}],
    }
    res = owner_client.post("/api/owner/routines", json=body, headers={"X-Hub": "1"})
    assert res.status_code == 503
    assert not any(h["id"].startswith("temp_routine_") for h in fake["helpers"]["input_datetime"])
    assert "temp_routine" not in fake["scripts"]


def test_update_and_delete_routine(owner_client, fake):
    upd = {
        "name": "Early Shift",
        "on": True,
        "time": "05:30",
        "days": ["mon", "wed"],
        "steps": [
            {"type": "light", "entity_id": "light.bedroom_bedroom_main", "state": "off", "transition": 1},
            {"type": "delay", "seconds": 10},
        ],
    }
    res = owner_client.put("/api/owner/routines/morning_routine", json=upd, headers={"X-Hub": "1"})
    assert res.status_code == 200, res.text
    assert fake["scripts"]["morning_routine"]["icon"] == "mdi:weather-sunset-up"  # preserved
    assert fake["scripts"]["morning_routine"]["alias"] == "Early Shift"
    assert fake["autos"]["morning_routine"]["alias"] == "Early Shift"
    assert fake["helpers"]["input_datetime"][0]["name"] == "Early Shift time"

    detail = owner_client.get("/api/owner/routines/morning_routine").json()
    assert detail["name"] == "Early Shift"
    assert detail["time"] == "05:30"
    assert detail["days"] == ["mon", "wed"]
    assert [s["type"] for s in detail["steps"]] == ["light", "delay"]

    dres = owner_client.delete("/api/owner/routines/morning_routine", headers={"X-Hub": "1"})
    assert dres.status_code == 200
    assert owner_client.get("/api/owner/routines").json()["routines"] == []
    assert fake["helpers"]["input_datetime"] == []
    assert owner_client.delete("/api/owner/routines/morning_routine", headers={"X-Hub": "1"}).status_code == 404


def test_non_admin_ws_returns_503_never_403(owner_client, fake):
    fake["is_admin"] = False
    body = {
        "name": "New One",
        "on": True,
        "time": "08:00",
        "days": ["mon"],
        "steps": [{"type": "delay", "seconds": 4}],
    }
    res = owner_client.post("/api/owner/routines", json=body, headers={"X-Hub": "1"})
    assert res.status_code == 503
    assert "admin" in res.json()["detail"].lower()
