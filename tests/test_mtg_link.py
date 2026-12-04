"""The MTG page embeds one link's url in an iframe (MTG Companion, :8750) — for_mtg marks which one."""
from __future__ import annotations

BASE = "/api/owner"
LINK = {"name": "MTG Companion", "subtitle": "MTGA draft & match companion", "url": "http://192.168.0.66:8750", "icon": "cards"}


def _mk_link(client, name: str, **extra) -> int:
    r = client.post(f"{BASE}/links", json={**LINK, "name": f"pytest {name}", **extra})
    assert r.status_code == 201
    return r.json()["id"]


def _links_cfg(client) -> dict[str, dict]:
    return {l["name"]: l for l in client.get(f"{BASE}/config").json()["links"]}


def test_for_mtg_create_and_uniqueness(owner_client):
    a = _mk_link(owner_client, "mtg a", for_mtg=True)
    b = _mk_link(owner_client, "mtg b")
    assert _links_cfg(owner_client)["pytest mtg a"]["for_mtg"] is True
    assert _links_cfg(owner_client)["pytest mtg b"]["for_mtg"] is False

    r = owner_client.put(f"{BASE}/links/{b}", json={**LINK, "name": "pytest mtg b", "for_mtg": True})
    assert r.status_code == 200
    cfg = _links_cfg(owner_client)
    assert cfg["pytest mtg b"]["for_mtg"] is True
    assert cfg["pytest mtg a"]["for_mtg"] is False

    owner_client.put(f"{BASE}/links/{b}", json={**LINK, "name": "pytest mtg b", "for_mtg": False})
    assert _links_cfg(owner_client)["pytest mtg b"]["for_mtg"] is False
    assert a != b
