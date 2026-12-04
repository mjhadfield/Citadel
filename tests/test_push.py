"""Android push notifications: token registration, settings, RS256/OAuth2/FCM v1, and gig ticket triggers."""
import asyncio
import base64
import json
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app import alerts, config, content, db, logbook, push, state


AT = datetime(2026, 12, 3, 9, 0, tzinfo=config.TZ)


@pytest.fixture(autouse=True)
def _clean(client, monkeypatch):
    def wipe():
        with db.db() as con:
            for t in ("push_tokens", "push_sent", "alert_dismissals", "feed_items", "followed_artists"):
                con.execute(f"DELETE FROM {t}")
            con.execute("DELETE FROM widget_settings WHERE widget IN ('push', 'alerts', 'radar')")
    wipe()
    monkeypatch.setattr(push, "TRANSPORT", None)
    client.app.state.push._token = None
    client.app.state.push._token_expires_at = 0.0
    yield
    wipe()


@pytest.fixture()
def rsa_sa_file(tmp_path, monkeypatch):
    """Generate a temporary RSA keypair and service-account JSON file."""
    key_path = tmp_path / "key.pem"
    pub_path = tmp_path / "pub.pem"
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(key_path)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["openssl", "rsa", "-pubout", "-in", str(key_path), "-out", str(pub_path)],
        check=True,
        capture_output=True,
    )
    sa = {
        "type": "service_account",
        "project_id": "citadel-test-proj",
        "private_key_id": "test-key-id",
        "private_key": key_path.read_text(),
        "client_email": "citadel@citadel-test-proj.iam.gserviceaccount.com",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
    sa_path = tmp_path / "fcm-service-account.json"
    sa_path.write_text(json.dumps(sa))
    monkeypatch.setattr(config, "FCM_KEY_FILE", sa_path)
    return sa_path, pub_path, sa


def _fake_transport(handler):
    return httpx.MockTransport(handler)


def _radar_widget(items):
    return {"radar": {"data": {"items": items}}}


def _radar_gig(
    *,
    gid=1,
    artist="Biffy Clyro",
    title="Biffy Clyro Live",
    venue="O2 Apollo",
    city="Manchester",
    gig_date="2027-02-10",
    url="https://www.ticketmaster.co.uk/event/123",
    onsale=None,
    presales=None,
    tribute=False,
    first_seen=None,
):
    return {
        "id": gid,
        "artist": artist,
        "title": title,
        "subtitle": f"{venue}, {city}",
        "url": url,
        "date": gig_date,
        "first_seen": first_seen or int(AT.timestamp()),
        "meta": {
            "venue": venue,
            "city": city,
            "tribute": tribute,
            "onsale": onsale,
            "presales": presales or [],
        },
    }


# ---- API, auth & redaction ------------------------------------------------------------------------

def test_token_registration_requires_owner_and_valid_token(owner_client, guest_client):
    assert guest_client.post("/api/owner/push/register", json={"token": "x" * 30}, headers={"X-Hub": "1"}).status_code == 403
    assert owner_client.post("/api/owner/push/register", json={"token": "short"}).status_code == 422
    assert owner_client.post("/api/owner/push/register", json={"token": "bad token with spaces " + "a" * 20}).status_code == 422

    r = owner_client.post("/api/owner/push/register", json={"token": "fcm_token_secret_value_1234567890"})
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert len(push.active_tokens()) == 1

    # Revoking the device hides it from active_tokens()
    dev_id = push.active_tokens()[0]["device_id"]
    with db.db() as con:
        con.execute("UPDATE devices SET revoked = 1 WHERE id = ?", (dev_id,))
    assert push.active_tokens() == []
    with db.db() as con:
        con.execute("UPDATE devices SET revoked = 0 WHERE id = ?", (dev_id,))
    assert len(push.active_tokens()) == 1

    assert owner_client.delete("/api/owner/push/register").status_code == 200
    assert push.active_tokens() == []


def test_config_and_push_status_redact_tokens_and_secrets(owner_client, rsa_sa_file):
    secret_tok = "fcm_super_secret_token_9876543210"
    owner_client.post("/api/owner/push/register", json={"token": secret_tok})

    cfg = owner_client.get("/api/owner/config").json()
    p = cfg["push"]
    assert p["configured"] is True
    assert len(p["devices"]) == 1
    assert p["devices"][0]["platform"] == "android"
    dumped = json.dumps(cfg)
    assert secret_tok not in dumped
    assert "private_key" not in dumped
    assert "citadel@citadel-test-proj.iam.gserviceaccount.com" not in dumped
    assert "citadel-test-proj" not in dumped


def test_push_settings_roundtrip_and_validation(owner_client):
    r = owner_client.get("/api/owner/push/settings")
    assert r.status_code == 200
    assert r.json()["settings"]["onsale"] is True
    assert r.json()["settings"]["bins"] is False

    bad = owner_client.put("/api/owner/push/settings", json={"onsale_lead_min": 2})
    assert bad.status_code == 422

    updated = owner_client.put(
        "/api/owner/push/settings",
        json={
            "enabled": True,
            "onsale": True,
            "radar_new": False,
            "gig_day": True,
            "bins": True,
            "f1": False,
            "releases": False,
            "vinyl": False,
            "down": True,
            "machines": False,
            "onsale_lead_min": 30,
            "morning_hour": 0,
            "quiet_start": 22,
            "quiet_end": 7,
        },
    )
    assert updated.status_code == 200
    s = updated.json()["settings"]
    assert s["radar_new"] is False
    assert s["gig_day"] is True
    assert s["onsale_lead_min"] == 30
    assert s["morning_hour"] == 0


# ---- RS256 JWT, OAuth2 caching & FCM v1 -----------------------------------------------------------

def test_jwt_rs256_verifies_with_public_key(tmp_path, rsa_sa_file):
    _, pub_path, sa = rsa_sa_file
    jwt_str = asyncio.run(push._build_jwt(sa, now_ts=1_700_000_000))
    h_b64, c_b64, s_b64 = jwt_str.split(".")
    pad = lambda s: s + "=" * (-len(s) % 4)
    claims = json.loads(base64.urlsafe_b64decode(pad(c_b64)))
    assert claims["iss"] == sa["client_email"]
    assert claims["scope"] == push.FCM_SCOPE
    assert claims["exp"] == claims["iat"] + 3600

    sig_path = tmp_path / "sig.bin"
    sig_path.write_bytes(base64.urlsafe_b64decode(pad(s_b64)))
    res = subprocess.run(
        ["openssl", "dgst", "-sha256", "-verify", str(pub_path), "-signature", str(sig_path)],
        input=f"{h_b64}.{c_b64}".encode("ascii"),
        capture_output=True,
    )
    assert res.returncode == 0, res.stderr.decode()


def test_fcm_oauth_caching_payload_and_unregistered_cleanup(client, owner_client, rsa_sa_file, monkeypatch):
    tok = "fcm_registered_device_token_123456"
    owner_client.post("/api/owner/push/register", json={"token": tok})
    assert len(push.active_tokens()) == 1

    calls: list[tuple[str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            calls.append(("oauth", None))
            return httpx.Response(200, json={"access_token": "ya29.super_secret_oauth_token_abc", "expires_in": 3600})
        if request.url.host == "fcm.googleapis.com":
            payload = json.loads(request.content.decode())
            calls.append(("fcm", payload))
            if len([c for c in calls if c[0] == "fcm"]) == 2:
                return httpx.Response(
                    404,
                    json={"error": {"code": 404, "status": "NOT_FOUND", "details": [{"errorCode": "UNREGISTERED"}]}},
                )
            return httpx.Response(200, json={"name": "projects/citadel-test-proj/messages/1"})
        raise AssertionError(f"Unexpected host {request.url}")

    monkeypatch.setattr(push, "TRANSPORT", _fake_transport(handler))
    svc = client.app.state.push

    # First send exchanges JWT -> OAuth2 token, learns secret, and sends string-valued FCM v1 payload
    assert asyncio.run(svc.send_message(
        tok,
        title="Biffy Clyro tickets on sale in 15 min",
        body="Starts 10:00 · O2 Apollo",
        channel="tickets",
        url="https://www.ticketmaster.co.uk/event/123",
        view="#music",
        tag="onsale:1",
    )) is True
    assert logbook.redact("Bearer ya29.super_secret_oauth_token_abc") == "Bearer ***"

    fcm_payload = calls[1][1]
    assert fcm_payload["message"]["token"] == tok
    assert fcm_payload["message"]["android"]["priority"] == "high"
    assert all(isinstance(v, str) for v in fcm_payload["message"]["data"].values())
    assert fcm_payload["message"]["data"]["url"] == "https://www.ticketmaster.co.uk/event/123"

    # Second send reuses cached OAuth token (only 1 oauth call total) and removes UNREGISTERED token
    assert asyncio.run(svc.send_message(tok, title="Second", body="Body")) is False
    assert [c[0] for c in calls] == ["oauth", "fcm", "fcm"]
    assert push.active_tokens() == []


def test_fcm_rate_limit_does_not_retry_in_loop(client, rsa_sa_file, monkeypatch):
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "ya29.tok_1234567890", "expires_in": 3600})
        calls += 1
        return httpx.Response(429, json={"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}})

    monkeypatch.setattr(push, "TRANSPORT", _fake_transport(handler))
    ok = asyncio.run(client.app.state.push.send_message("fcm_token_value_1234567890", title="Hi", body="There"))
    assert ok is False
    assert calls == 1


# ---- Test notification endpoint -------------------------------------------------------------------

def test_send_test_endpoint_validation_and_delivery(owner_client, rsa_sa_file, monkeypatch):
    # No phones registered yet
    r = owner_client.post("/api/owner/push/test")
    assert r.status_code == 400
    assert "No Android phones" in r.json()["detail"]

    # Missing key file
    monkeypatch.setattr(config, "FCM_KEY_FILE", Path("/tmp/definitely-missing-fcm-key.json"))
    r2 = owner_client.post("/api/owner/push/test")
    assert r2.status_code == 400
    assert "service-account" in r2.json()["detail"]

    # Restore key file and register phone
    monkeypatch.setattr(config, "FCM_KEY_FILE", rsa_sa_file[0])
    owner_client.post("/api/owner/push/register", json={"token": "fcm_phone_token_1234567890"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "ya29.test_tok_123456", "expires_in": 3600})
        return httpx.Response(200, json={"name": "projects/p/messages/1"})

    monkeypatch.setattr(push, "TRANSPORT", _fake_transport(handler))
    r3 = owner_client.post("/api/owner/push/test")
    assert r3.status_code == 200
    assert r3.json() == {"sent": 1, "failed": 0}


# ---- Gig ticket timing, dismissals, quiet hours & grouping ----------------------------------------

def test_onsale_morning_and_urgent_predrop_and_dismissal(client, owner_client, rsa_sa_file, monkeypatch):
    owner_client.post("/api/owner/push/register", json={"token": "fcm_phone_token_1234567890"})
    sent_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "ya29.test_tok_123456", "expires_in": 3600})
        sent_payloads.append(json.loads(request.content.decode())["message"]["data"])
        return httpx.Response(200, json={"name": "projects/p/messages/1"})

    monkeypatch.setattr(push, "TRANSPORT", _fake_transport(handler))
    svc = client.app.state.push

    # Sale at 10:00 local time on 2026-12-03 (UTC = GMT in December)
    gig = _radar_gig(gid=42, onsale="2026-12-03T10:00:00Z")
    widgets = _radar_widget([gig])

    # Before morning_hour (07:30): nothing pushed
    assert asyncio.run(svc.tick(datetime(2026, 12, 3, 7, 30, tzinfo=config.TZ), widgets_override=widgets)) == []

    # At 08:05 (after morning_hour=8): morning heads-up fires once
    res1 = asyncio.run(svc.tick(datetime(2026, 12, 3, 8, 5, tzinfo=config.TZ), widgets_override=widgets))
    assert len(res1) == 1
    assert "on sale today" in res1[0]["title"]
    assert res1[0]["url"] == "https://www.ticketmaster.co.uk/event/123"
    assert asyncio.run(svc.tick(datetime(2026, 12, 3, 8, 10, tzinfo=config.TZ), widgets_override=widgets)) == []

    # At 09:46 (14 min before 10:00): urgent pre-drop warning fires once
    res2 = asyncio.run(svc.tick(datetime(2026, 12, 3, 9, 46, tzinfo=config.TZ), widgets_override=widgets))
    assert len(res2) == 1
    assert "in 14 min" in res2[0]["title"]
    assert res2[0]["urgent"] is True
    assert asyncio.run(svc.tick(datetime(2026, 12, 3, 9, 50, tzinfo=config.TZ), widgets_override=widgets)) == []

    # Dismissing the strip alert prevents pushing another gig's sale
    gig2 = _radar_gig(gid=99, artist="Deftones", onsale="2026-12-03T10:00:00Z")
    alerts.dismiss("onsale:99:2026-12-03T10:00:00Z")
    assert asyncio.run(svc.tick(datetime(2026, 12, 3, 9, 48, tzinfo=config.TZ), widgets_override=_radar_widget([gig2]))) == []


def test_presales_grouping_and_quiet_hours_bypass_for_urgent(client, owner_client, rsa_sa_file, monkeypatch):
    owner_client.post("/api/owner/push/register", json={"token": "fcm_phone_token_1234567890"})
    # Set quiet hours 22 -> 08
    owner_client.put("/api/owner/push/settings", json={"quiet_start": 22, "quiet_end": 8, "morning_hour": 8})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "ya29.test_tok_123456", "expires_in": 3600})
        return httpx.Response(200, json={"name": "projects/p/messages/1"})

    monkeypatch.setattr(push, "TRANSPORT", _fake_transport(handler))
    svc = client.app.state.push

    # Presale at 07:30 during quiet hours: pre-drop at 07:20 is urgent and bypasses quiet hours
    gig = _radar_gig(
        gid=55,
        artist="Muse",
        presales=[
            {"at": "2026-12-03T07:30:00Z", "name": "Artist Presale"},
            {"at": "2026-12-03T07:30:00Z", "name": "O2 Priority"},
        ],
    )
    res = asyncio.run(svc.tick(datetime(2026, 12, 3, 7, 20, tzinfo=config.TZ), widgets_override=_radar_widget([gig])))
    assert len(res) == 1
    assert "2 presales in 10 min" in res[0]["title"]


def test_radar_new_respects_quiet_hours_and_groups_more_than_two(client, owner_client, rsa_sa_file, monkeypatch):
    owner_client.post("/api/owner/push/register", json={"token": "fcm_phone_token_1234567890"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "ya29.test_tok_123456", "expires_in": 3600})
        return httpx.Response(200, json={"name": "projects/p/messages/1"})

    monkeypatch.setattr(push, "TRANSPORT", _fake_transport(handler))
    svc = client.app.state.push

    content.add_artist("Biffy Clyro", status="pin")
    items = [
        {"external_id": f"e{i}", "artist": "Biffy Clyro", "title": f"Night {i}", "subtitle": "Apollo, Manchester",
         "url": f"https://www.ticketmaster.co.uk/e{i}", "date": "2027-03-01", "meta": {"venue": "Apollo"}}
        for i in range(3)
    ]
    content.upsert_items("radar", "ticketmaster", items, baseline=False)
    seen_ts = int(datetime(2026, 12, 3, 23, 0, tzinfo=config.TZ).timestamp())
    with db.db() as con:
        con.execute("UPDATE feed_items SET first_seen = ? WHERE kind = 'radar'", (seen_ts,))
    stored = content.list_items("radar")["items"]
    widgets = _radar_widget(stored)

    # During quiet hours (23:30): non-urgent new radar items wait
    assert asyncio.run(svc.tick(datetime(2026, 12, 3, 23, 30, tzinfo=config.TZ), widgets_override=widgets)) == []

    # Next morning (09:00): >2 items grouped into 1 push, and all 3 individual keys are marked sent
    res = asyncio.run(svc.tick(datetime(2026, 12, 4, 9, 0, tzinfo=config.TZ), widgets_override=widgets))
    assert len(res) == 1
    assert res[0]["title"] == "3 new gigs on your radar"
    assert all(push.was_sent(f"push:radar_new:{i['id']}") for i in stored)
    # Subsequent tick sends nothing
    assert asyncio.run(svc.tick(datetime(2026, 12, 4, 9, 5, tzinfo=config.TZ), widgets_override=widgets)) == []


def test_optional_alert_toggles_and_prune(client, owner_client, rsa_sa_file, monkeypatch):
    owner_client.post("/api/owner/push/register", json={"token": "fcm_phone_token_1234567890"})

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "ya29.test_tok_123456", "expires_in": 3600})
        return httpx.Response(200, json={"name": "projects/p/messages/1"})

    monkeypatch.setattr(push, "TRANSPORT", _fake_transport(handler))
    svc = client.app.state.push

    widgets = {
        "bins": {
            "data": {
                "next": {
                    "recycling": {"stream": "blue", "date": "2026-12-03", "in_days": 0},
                    "domestic": None,
                }
            }
        }
    }

    # Bins disabled by default -> no push
    assert asyncio.run(svc.tick(AT, widgets_override=widgets)) == []

    # Enable bins -> pushes once
    owner_client.put("/api/owner/push/settings", json={"bins": True})
    res = asyncio.run(svc.tick(AT, widgets_override=widgets))
    assert len(res) == 1
    assert "Blue bin" in res[0]["title"]

    # Prune keeps recent keys and drops old ones
    push.mark_sent("old:key", at=int(time.time()) - 50 * 86400)
    push.mark_sent("recent:key", at=int(time.time()))
    assert push.prune() == 1
    assert push.was_sent("old:key") is False
    assert push.was_sent("recent:key") is True
