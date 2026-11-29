"""The Vitals page embeds one link's url in an iframe (Vitals, :8740) — for_vitals marks which one."""
from __future__ import annotations

BASE = "/api/owner"
LINK = {"name": "Vitals", "subtitle": "Weight, nutrition, prep & gym", "url": "http://192.168.0.66:8740", "icon": "heart"}


def _mk_link(client, name: str, **extra) -> int:
    r = client.post(f"{BASE}/links", json={**LINK, "name": f"pytest {name}", **extra})
    assert r.status_code == 201
    return r.json()["id"]


def _links_cfg(client) -> dict[str, dict]:
    return {l["name"]: l for l in client.get(f"{BASE}/config").json()["links"]}


def test_for_vitals_create_and_uniqueness(owner_client):
    a = _mk_link(owner_client, "vitals a", for_vitals=True)
    b = _mk_link(owner_client, "vitals b")
    assert _links_cfg(owner_client)["pytest vitals a"]["for_vitals"] is True
    assert _links_cfg(owner_client)["pytest vitals b"]["for_vitals"] is False

    r = owner_client.put(f"{BASE}/links/{b}", json={**LINK, "name": "pytest vitals b", "for_vitals": True})
    assert r.status_code == 200
    cfg = _links_cfg(owner_client)
    assert cfg["pytest vitals b"]["for_vitals"] is True
    assert cfg["pytest vitals a"]["for_vitals"] is False

    owner_client.put(f"{BASE}/links/{b}", json={**LINK, "name": "pytest vitals b", "for_vitals": False})
    assert _links_cfg(owner_client)["pytest vitals b"]["for_vitals"] is False
    assert a != b
