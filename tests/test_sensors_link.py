"""The Sensors page embeds one link's url in an iframe (Rust Fleet, :8730) — for_sensors marks which one."""
from __future__ import annotations

BASE = "/api/owner"
LINK = {"name": "Fleet (Rust)", "subtitle": "Sensors, network & disks", "url": "http://192.168.0.66:8730", "icon": "radar"}


def _mk_link(client, name: str, **extra) -> int:
    r = client.post(f"{BASE}/links", json={**LINK, "name": f"pytest {name}", **extra})
    assert r.status_code == 201
    return r.json()["id"]


def _links_cfg(client) -> dict[str, dict]:
    return {l["name"]: l for l in client.get(f"{BASE}/config").json()["links"]}


def test_for_sensors_create_and_uniqueness(owner_client):
    a = _mk_link(owner_client, "sensors a", for_sensors=True)
    b = _mk_link(owner_client, "sensors b")
    assert _links_cfg(owner_client)["pytest sensors a"]["for_sensors"] is True
    assert _links_cfg(owner_client)["pytest sensors b"]["for_sensors"] is False

    r = owner_client.put(f"{BASE}/links/{b}", json={**LINK, "name": "pytest sensors b", "for_sensors": True})
    assert r.status_code == 200
    cfg = _links_cfg(owner_client)
    assert cfg["pytest sensors b"]["for_sensors"] is True
    assert cfg["pytest sensors a"]["for_sensors"] is False

    owner_client.put(f"{BASE}/links/{b}", json={**LINK, "name": "pytest sensors b", "for_sensors": False})
    assert _links_cfg(owner_client)["pytest sensors b"]["for_sensors"] is False
    assert a != b
