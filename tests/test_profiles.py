"""Device profiles, custom Home screen layouts, look sync, and /desk/{slot}."""
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import auth, db, navigation, profiles
from app.main import app

BASE = "/api/owner"
WEB = Path(__file__).resolve().parents[1] / "web"


@pytest.fixture(autouse=True)
def _reset(client):
    db.put_settings(profiles.KEY, {})
    db.put_settings(profiles.LOOK_KEY, {})
    db.put_settings(navigation.KEY, {})
    with db.db() as con:
        con.execute("UPDATE devices SET profile_id = NULL")
    yield
    db.put_settings(profiles.KEY, {})
    db.put_settings(profiles.LOOK_KEY, {})
    db.put_settings(navigation.KEY, {})
    with db.db() as con:
        con.execute("UPDATE devices SET profile_id = NULL")


def test_home_cards_registry_matches_frontend():
    cards_js = (WEB / "js" / "cards.js").read_text()
    content_js = (WEB / "js" / "content-cards.js").read_text()
    reg_block = cards_js.split("export const cards = [", 1)[1]
    direct_ids = re.findall(r"\{\s*id:\s*'([a-z]+)'", reg_block)
    content_ids = re.findall(r"\{\s*id:\s*'([a-z]+)'", content_js.split("export const contentCards = [", 1)[1])
    js_ids = set(direct_ids) | set(content_ids)
    assert js_ids == profiles.HOME_CARD_IDS


def test_default_profile_is_always_present_and_cannot_be_deleted(owner_client):
    r = owner_client.get(f"{BASE}/profiles")
    assert r.status_code == 200
    profs = r.json()
    assert len(profs) == 1
    p = profs[0]
    assert p["id"] == "default" and p["is_default"] is True and p["rail"] == "left"
    assert [c["id"] for row in p["home"]["rows"] for c in row["cards"]] == [
        "now", "gigs", "diary", "remote", "releases", "vinyl", "radar", "projects", "launchpad", "system"
    ]
    assert p["home"]["show_monitoring_card"] is True

    d = owner_client.delete(f"{BASE}/profiles/default")
    assert d.status_code == 400


def test_create_update_duplicate_and_delete_profile(owner_client):
    r = owner_client.post(f"{BASE}/profiles", json={"name": "Gaming Left", "template": "gaming-left"})
    assert r.status_code == 200
    p = r.json()
    assert p["id"] == "gaming-left"
    assert p["rail"] == "right"
    assert p["look_sync_group"] == "gaming-desk"
    assert [c["id"] for row in p["home"]["rows"] for c in row["cards"]] == [
        "now", "diary", "gigs", "releases", "vinyl", "radar"
    ]

    # Duplicate
    dup = owner_client.post(f"{BASE}/profiles", json={"name": "Gaming Left Copy", "copy_from": "gaming-left"})
    assert dup.status_code == 200
    assert dup.json()["rail"] == "right"

    # Update layout + header
    upd = owner_client.put(f"{BASE}/profiles/gaming-left", json={
        "name": "Gaming Left",
        "rail": "right",
        "header": {"show_host": False, "show_readout": True, "show_volume": False, "show_bookmarks": True},
        "home": {
            "rows": [
                {"height": 1.2, "cards": [{"id": "now", "span": 0}, {"id": "diary", "span": 0}]},
                {"height": 0.9, "cards": [{"id": "gigs", "span": 4}, {"id": "releases", "span": 4}]},
            ],
            "show_monitoring_card": False,
        },
        "look_sync_group": "Desk One",
    })
    assert upd.status_code == 200
    up = upd.json()
    assert up["header"]["show_host"] is False and up["header"]["show_volume"] is False
    assert up["look_sync_group"] == "desk-one"
    # Spans auto-normalised to sum to 12 in every row
    for row in up["home"]["rows"]:
        assert sum(c["computed_span"] for c in row["cards"]) == 12

    assert owner_client.delete(f"{BASE}/profiles/gaming-left-copy").status_code == 200
    assert owner_client.delete(f"{BASE}/profiles/gaming-left").status_code == 200


def test_layout_normalisation_drops_unknown_and_duplicate_cards(owner_client):
    r = owner_client.post(f"{BASE}/profiles", json={
        "name": "Normalised",
        "home": {
            "rows": [
                {"height": 1.0, "cards": [{"id": "bogus", "span": 4}, {"id": "now", "span": 5}, {"id": "now", "span": 3}, {"id": "gigs", "span": 0}]},
                {"height": 1.0, "cards": [{"id": "bogus2", "span": 6}]},
            ],
            "show_monitoring_card": False,
        },
    })
    assert r.status_code == 200
    rows = r.json()["home"]["rows"]
    assert len(rows) == 1
    assert [c["id"] for c in rows[0]["cards"]] == ["now", "gigs"]
    assert sum(c["computed_span"] for c in rows[0]["cards"]) == 12


def test_device_assignment_enrolment_override_and_delete_resets_device(owner_client):
    p = owner_client.post(f"{BASE}/profiles", json={"name": "Runabout", "template": "laptop"}).json()

    # Enrol a second device pre-assigned to Runabout
    tok = auth.create_enrol_token("owner", "Runabout browser", profile_id=p["id"])
    dev_id = auth.redeem_enrol_token(tok).split(".")[0]
    devs = {d["id"]: d for d in owner_client.get(f"{BASE}/devices").json()}
    assert devs[dev_id]["profile_id"] == p["id"]

    # Enrol endpoint via API validates unknown profile
    assert owner_client.post(f"{BASE}/devices/enrol", json={"role": "owner", "name": "Bad", "profile_id": "nope"}).status_code == 404
    ok_enrol = owner_client.post(f"{BASE}/devices/enrol", json={"role": "owner", "name": "Phone", "profile_id": p["id"]})
    assert ok_enrol.status_code == 200

    # Assign current device via PATCH without changing its name
    me = owner_client.get(f"{BASE}/state").json()["device"]
    assert owner_client.patch(f"{BASE}/devices/{me['id']}", json={"profile_id": p["id"]}).status_code == 200
    st = owner_client.get(f"{BASE}/state").json()
    assert st["profile"]["id"] == p["id"]
    assert st["device"]["name"] == me["name"]
    assert st["device"]["profile_id"] == p["id"]

    # Query ?profile= override works on demand
    ov = owner_client.get(f"{BASE}/state?profile=default").json()
    assert ov["profile"]["id"] == "default"

    # Profile-scoped navigation applies and is dropped when profile is deleted
    nav_put = owner_client.put(f"{BASE}/navigation", json={
        "pages": [{"id": "house", "label": "Repairs", "phone": True, "rail": False}],
        "profile_id": p["id"],
    })
    assert nav_put.status_code == 200
    assert nav_put.json()["profiles"][p["id"]] is not None
    st2 = owner_client.get(f"{BASE}/state").json()
    assert st2["navigation"]["scope"] == "profile"
    house = next(x for x in st2["navigation"]["pages"] if x["id"] == "house")
    assert house["label"] == "Repairs" and house["rail"] is False

    # Deleting the profile resets device back to default and removes its navigation override
    assert owner_client.delete(f"{BASE}/profiles/{p['id']}").status_code == 200
    st3 = owner_client.get(f"{BASE}/state").json()
    assert st3["profile"]["id"] == "default"
    assert st3["device"]["profile_id"] is None
    assert st3["navigation"]["scope"] == "shared"


def test_look_sync_persists_per_group_and_surfaces_in_state(owner_client):
    p = owner_client.post(f"{BASE}/profiles", json={"name": "Mirror", "template": "gaming-left"}).json()
    r = owner_client.put(
        f"{BASE}/profiles/look/{p['look_sync_group']}",
        json={"mode": "day", "theme": "lcars25", "style": "sci", "motion": "lively", "overlay": "vignette"},
    )
    assert r.status_code == 200
    saved = r.json()
    assert saved["mode"] == "day" and saved["theme"] == "lcars25" and saved["style"] == "sci"
    assert saved["motion"] == "lively" and saved["overlay"] == "vignette"

    st = owner_client.get(f"{BASE}/state?profile={p['id']}").json()
    assert st["profile"]["look_sync"]["theme"] == "lcars25"
    assert st["profile"]["look_sync"]["mode"] == "day"
    assert st["profile"]["look_sync"]["motion"] == "lively"
    assert st["profile"]["look_sync"]["overlay"] == "vignette"

    # Omitting motion/overlay preserves the previous values
    r2 = owner_client.put(
        f"{BASE}/profiles/look/{p['look_sync_group']}",
        json={"mode": "night", "theme": "borg", "style": "standard"},
    )
    assert r2.status_code == 200
    saved2 = r2.json()
    assert saved2["theme"] == "borg" and saved2["mode"] == "night"
    assert saved2["motion"] == "lively" and saved2["overlay"] == "vignette"

    # Invalid motion/overlay are rejected
    bad_motion = owner_client.put(
        f"{BASE}/profiles/look/{p['look_sync_group']}",
        json={"mode": "night", "theme": "borg", "style": "standard", "motion": "turbo"},
    )
    assert bad_motion.status_code == 422
    bad_overlay = owner_client.put(
        f"{BASE}/profiles/look/{p['look_sync_group']}",
        json={"mode": "night", "theme": "borg", "style": "standard", "overlay": "crt"},
    )
    assert bad_overlay.status_code == 422


def test_desk_slot_route_and_auth_isolation(owner_client, guest_client):
    assert owner_client.get("/desk/left").status_code == 200
    assert 'id="grid"' in owner_client.get("/desk/left").text
    assert owner_client.get("/desk/INVALID!").status_code == 404

    g = guest_client.get("/desk/left")
    assert g.status_code == 200
    assert 'id="grid"' not in g.text
    assert guest_client.get(f"{BASE}/profiles").status_code == 403
    assert guest_client.post(f"{BASE}/profiles", json={"name": "Nope"}).status_code == 403

    tok = auth.create_enrol_token("kiosk", "TV")
    with TestClient(app, base_url="http://testserver") as kc:
        kc.post(f"/enrol/{tok}", follow_redirects=False)
        tv = kc.get("/desk/left")
        assert tv.status_code == 200
        assert 'id="grid"' not in tv.text
        assert kc.get(f"{BASE}/profiles").status_code == 403
