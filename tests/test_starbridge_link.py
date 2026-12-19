"""The StarBridge page embeds one link's url in an iframe (StarBridge, :8780) — for_starbridge marks which one."""
from __future__ import annotations

BASE = "/api/owner"
LINK = {"name": "StarBridge", "subtitle": "Star Citizen cockpit & flight log", "url": "http://192.168.0.66:8780", "icon": "starship"}


def _mk_link(client, name: str, **extra) -> int:
    r = client.post(f"{BASE}/links", json={**LINK, "name": f"pytest {name}", **extra})
    assert r.status_code == 201
    return r.json()["id"]


def _links_cfg(client) -> dict[str, dict]:
    return {l["name"]: l for l in client.get(f"{BASE}/config").json()["links"]}


def test_for_starbridge_create_and_uniqueness(owner_client):
    a = _mk_link(owner_client, "starbridge a", for_starbridge=True)
    b = _mk_link(owner_client, "starbridge b")
    assert _links_cfg(owner_client)["pytest starbridge a"]["for_starbridge"] is True
    assert _links_cfg(owner_client)["pytest starbridge b"]["for_starbridge"] is False

    r = owner_client.put(f"{BASE}/links/{b}", json={**LINK, "name": "pytest starbridge b", "for_starbridge": True})
    assert r.status_code == 200
    cfg = _links_cfg(owner_client)
    assert cfg["pytest starbridge b"]["for_starbridge"] is True
    assert cfg["pytest starbridge a"]["for_starbridge"] is False

    owner_client.put(f"{BASE}/links/{b}", json={**LINK, "name": "pytest starbridge b", "for_starbridge": False})
    assert _links_cfg(owner_client)["pytest starbridge b"]["for_starbridge"] is False
    assert a != b
