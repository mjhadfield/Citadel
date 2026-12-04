"""Native Android push notifications via Firebase Cloud Messaging (HTTP v1).

Citadel checks cached alerts (principally upcoming Ticketmaster gig on-sales, presales, and new radar gigs) on a light
background loop and pushes matching alerts directly to enrolled Android devices running CitadelAndroid. Signing uses
OpenSSL's RS256 CLI against the Firebase service-account JSON so no extra Python crypto dependencies are needed.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import tempfile
import time
from datetime import date, datetime
from typing import Any

import httpx

from . import __version__, alerts as alert_settings, config, content, db, logbook, state
from .health import Health
from .machines import Machines
from .monitor import Monitor
from .widgets import discover

log = logging.getLogger("hub.push")

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
KEEP_DAYS = 45
TRANSPORT: httpx.AsyncBaseTransport | None = None    # tests swap in a fake; nothing in a test reaches Google

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "onsale": True,
    "radar_new": True,
    "gig_day": False,
    "bins": False,
    "f1": False,
    "releases": False,
    "vinyl": False,
    "down": False,
    "machines": False,
    "onsale_lead_min": 15,
    "morning_hour": 8,
    "quiet_start": 23,
    "quiet_end": 8,
}

ALERT_KIND_MAP = {
    "gig": "gig_day",
    "bin": "bins",
    "f1": "f1",
    "release": "releases",
    "vinyl": "vinyl",
    "down": "down",
    "system": "down",
    "sync": "down",
    "machine": "machines",
}


def settings() -> dict[str, Any]:
    return db.get_settings("push", DEFAULTS)


def in_quiet_hours(hour: int, start: int, end: int) -> bool:
    """True when `hour` falls inside [start, end), handling midnight wrap-around. Equal start/end disables quiet hours."""
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def register_token(device_id: str, token: str, platform: str = "android") -> None:
    with db.db() as con:
        con.execute(
            "INSERT INTO push_tokens (device_id, token, platform, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(device_id) DO UPDATE SET token = excluded.token, platform = excluded.platform, updated_at = excluded.updated_at",
            (device_id, token, platform, int(time.time())),
        )


def unregister_token(device_id: str) -> bool:
    with db.db() as con:
        return con.execute("DELETE FROM push_tokens WHERE device_id = ?", (device_id,)).rowcount > 0


def delete_token_value(token: str) -> int:
    with db.db() as con:
        return con.execute("DELETE FROM push_tokens WHERE token = ?", (token,)).rowcount


def active_tokens() -> list[dict[str, Any]]:
    with db.db() as con:
        rows = con.execute(
            "SELECT p.device_id, p.token, p.platform, p.updated_at, d.name "
            "FROM push_tokens p JOIN devices d ON d.id = p.device_id "
            "WHERE d.revoked = 0 AND d.role = 'owner' "
            "ORDER BY d.created_at, p.updated_at"
        ).fetchall()
    return [dict(r) for r in rows]


def was_sent(key: str) -> bool:
    with db.db() as con:
        return con.execute("SELECT 1 FROM push_sent WHERE key = ?", (key,)).fetchone() is not None


def mark_sent(key: str, at: int | None = None) -> None:
    ts = int(at if at is not None else time.time())
    with db.db() as con:
        con.execute("INSERT INTO push_sent (key, sent_at) VALUES (?, ?) ON CONFLICT(key) DO NOTHING", (key, ts))


def prune(keep_days: int = KEEP_DAYS) -> int:
    with db.db() as con:
        return con.execute("DELETE FROM push_sent WHERE sent_at < ?", (int(time.time()) - keep_days * 86400,)).rowcount


def _load_service_account() -> dict[str, str] | None:
    path = config.FCM_KEY_FILE
    try:
        raw = path.read_text()
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        log.warning("FCM service-account file %s is not valid JSON", path)
        return None
    if not isinstance(data, dict):
        log.warning("FCM service-account file %s must be a JSON object", path)
        return None
    project_id = str(data.get("project_id") or "").strip()
    client_email = str(data.get("client_email") or "").strip()
    private_key = str(data.get("private_key") or "").strip()
    token_uri = str(data.get("token_uri") or DEFAULT_TOKEN_URI).strip()
    if not (project_id and client_email and private_key and token_uri.startswith("https://")):
        log.warning("FCM service-account file %s is missing required fields", path)
        return None
    return {
        "project_id": project_id,
        "client_email": client_email,
        "private_key": private_key,
        "token_uri": token_uri,
    }


def public_status() -> dict[str, Any]:
    """Settings and safe registration status — never exposes raw FCM tokens or service-account credentials."""
    devices = [
        {"device_id": r["device_id"], "name": r["name"], "platform": r["platform"], "updated_at": r["updated_at"]}
        for r in active_tokens()
    ]
    return {
        "configured": _load_service_account() is not None,
        "key_path": str(config.FCM_KEY_FILE),
        "devices": devices,
        "settings": settings(),
    }


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


async def _sign_rs256(signing_input: bytes, private_key_pem: str) -> bytes:
    """Sign JWT bytes with RS256 using OpenSSL so Citadel needs no extra cryptography packages."""
    fd, key_path = tempfile.mkstemp(prefix="citadel-fcm-", suffix=".pem")
    try:
        os.chmod(key_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(private_key_pem)
        proc = await asyncio.create_subprocess_exec(
            "openssl", "dgst", "-sha256", "-sign", key_path,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate(signing_input)
        if proc.returncode != 0:
            raise RuntimeError(f"openssl signing failed: {stderr.decode(errors='replace').strip()}")
        return stdout
    finally:
        try:
            os.unlink(key_path)
        except OSError:
            pass


async def _build_jwt(sa: dict[str, str], now_ts: int | None = None) -> str:
    iat = int(now_ts if now_ts is not None else time.time())
    header = _b64u(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    claims = _b64u(json.dumps({
        "iss": sa["client_email"],
        "scope": FCM_SCOPE,
        "aud": sa["token_uri"],
        "iat": iat,
        "exp": iat + 3600,
    }, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header}.{claims}".encode("ascii")
    sig = await _sign_rs256(signing_input, sa["private_key"])
    return f"{header}.{claims}.{_b64u(sig)}"


def _is_unregistered_error(status_code: int, body: Any) -> bool:
    if status_code == 404:
        return True
    if not isinstance(body, dict):
        return False
    err = body.get("error")
    if not isinstance(err, dict):
        return False
    for d in err.get("details") or []:
        if isinstance(d, dict) and d.get("errorCode") == "UNREGISTERED":
            return True
    if status_code == 400 and err.get("status") == "INVALID_ARGUMENT" and "registration token" in str(err.get("message", "")).lower():
        return True
    return False


async def collect_pushes(
    at: datetime,
    health: Health | None = None,
    monitor: Monitor | None = None,
    machines: Machines | None = None,
    *,
    widgets_override: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Compute candidate push notifications for the given timestamp (before quiet-hours & sent-key filtering)."""
    s = settings()
    if not s["enabled"]:
        return []

    other_keys = ("gig_day", "bins", "f1", "releases", "vinyl", "down", "machines")
    need_other = any(s[k] for k in other_keys)
    if widgets_override is not None:
        widgets = widgets_override
    elif need_other:
        widgets = state.widgets_state()
    elif s["onsale"] or s["radar_new"]:
        all_w = discover()
        widgets = {"radar": state.widget_payload(all_w["radar"], at)} if "radar" in all_w else {}
    else:
        widgets = {}

    dismissed = alert_settings.dismissed()
    out: list[dict[str, Any]] = []
    radar_items = state._items(widgets, "radar")

    # 1) Gig tickets & presales (morning heads-up + pre-drop warning)
    if s["onsale"] and radar_items:
        lead_s = int(s["onsale_lead_min"]) * 60
        morning_hour = int(s["morning_hour"])

        def add_onsale(strip_key: str, when: datetime, label_soon: str, label_morning: str, detail: str, gig: dict[str, Any]) -> None:
            if strip_key in dismissed:
                return
            ahead = (when - at).total_seconds()
            if ahead <= 0:
                return
            soon_key = f"push:{strip_key}:soon"
            morning_key = f"push:{strip_key}:morning"
            if ahead <= lead_s:
                mins = max(1, round(ahead / 60))
                out.append({
                    "key": soon_key,
                    "mark_keys": [soon_key, morning_key],
                    "channel": "tickets",
                    "urgent": True,
                    "title": f"{label_soon} in {mins} min",
                    "body": f"Starts {when:%H:%M}" + (f" · {detail}" if detail else ""),
                    "url": gig.get("url") or "",
                    "view": "#music",
                    "tag": f"onsale:{gig['id']}",
                })
            elif when.date() == at.date() and at.hour >= morning_hour:
                out.append({
                    "key": morning_key,
                    "mark_keys": [morning_key],
                    "channel": "tickets",
                    "urgent": False,
                    "title": label_morning,
                    "body": f"{when:%H:%M}" + (f" · {detail}" if detail else ""),
                    "url": gig.get("url") or "",
                    "view": "#music",
                    "tag": f"onsale:{gig['id']}",
                })

        for g in radar_items:
            meta = g.get("meta") or {}
            if meta.get("tribute"):
                continue
            where = meta.get("venue") or g.get("subtitle") or ""
            gig_day = state._day(date.fromisoformat(g["date"])) if state.FULL_DATE.match(g["date"] or "") else ""
            base_detail = " · ".join(x for x in (where, gig_day) if x)

            if meta.get("onsale"):
                try:
                    when = datetime.fromisoformat(str(meta["onsale"]).replace("Z", "+00:00")).astimezone(config.TZ)
                except (ValueError, AttributeError):
                    when = None
                if when is not None:
                    add_onsale(
                        f"onsale:{g['id']}:{meta['onsale']}",
                        when,
                        f"{g['artist']} tickets on sale",
                        f"{g['artist']} tickets on sale today",
                        base_detail,
                        g,
                    )

            by_day: dict[date, list[tuple[datetime, str]]] = {}
            for p in meta.get("presales") or []:
                try:
                    when = datetime.fromisoformat(str(p["at"]).replace("Z", "+00:00")).astimezone(config.TZ)
                except (ValueError, AttributeError, KeyError):
                    continue
                if when <= at:
                    continue
                by_day.setdefault(when.date(), []).append((when, str(p.get("name") or "Presale").strip()))

            for d, entries in sorted(by_day.items()):
                entries.sort(key=lambda x: (x[0], x[1].lower()))
                first_when = entries[0][0]
                names = list(dict.fromkeys(name for _, name in entries))
                if len(names) == 1:
                    strip_key = f"onsale:{g['id']}:{first_when.isoformat()}"
                    label_soon = f"{g['artist']} — {names[0]}"
                    label_morning = f"{g['artist']} — {names[0]} today"
                    detail = base_detail
                else:
                    strip_key = f"onsale:{g['id']}:presales:{d.isoformat()}"
                    label_soon = f"{g['artist']} — {len(names)} presales"
                    label_morning = f"{g['artist']} — {len(names)} presales today"
                    detail = " · ".join(x for x in (base_detail, ", ".join(names)) if x)
                add_onsale(strip_key, first_when, label_soon, label_morning, detail, g)

    # 2) New gigs discovered on the radar
    if s["radar_new"] and radar_items:
        shown = {i["id"] for i in radar_items}
        top = int(alert_settings.settings().get("top_artists") or 50)
        artists = content.top_artists(top)
        fresh = [i for i in content.fresh_items("radar", int(at.timestamp()) - state.FRESH_FOR, artists) if i["id"] in shown]
        unsent = [i for i in fresh if not was_sent(f"push:radar_new:{i['id']}")]
        if 1 <= len(unsent) <= 2:
            for item in unsent:
                when = state._day(date.fromisoformat(item["date"])) if state.FULL_DATE.match(item["date"] or "") else ""
                venue = (item.get("meta") or {}).get("venue") or item.get("subtitle") or ""
                body = " · ".join(x for x in (venue, when) if x) or "New gig on your radar"
                out.append({
                    "key": f"push:radar_new:{item['id']}",
                    "mark_keys": [f"push:radar_new:{item['id']}"],
                    "channel": "tickets",
                    "urgent": False,
                    "title": f"New gig: {item['artist'] or item['title']}",
                    "body": body,
                    "url": item.get("url") or "",
                    "view": "#music",
                    "tag": f"radar:{item['id']}",
                })
        elif len(unsent) > 2:
            out.append({
                "key": f"push:radar_new:batch:{unsent[0]['first_seen']}",
                "mark_keys": [f"push:radar_new:{i['id']}" for i in unsent],
                "channel": "tickets",
                "urgent": False,
                "title": f"{len(unsent)} new gigs on your radar",
                "body": state._names(unsent),
                "url": "",
                "view": "#music",
                "tag": "radar:batch",
            })

    # 3) Optional general Citadel reminders (evaluated only when at least one toggle is enabled)
    if need_other:
        raw_alerts = list(state.compute_alerts(widgets, at))
        if s["down"]:
            if health is not None:
                active = await state._active_units()
                projects, links = await state.projects_state(health, active), state.links_state(health)
                raw_alerts += state.service_alerts(projects, links, health, monitor, at)
            raw_alerts += state.sync_alerts(widgets, at)
        if s["machines"] and machines is not None:
            raw_alerts += machines.alerts(at)

        for a in alert_settings.visible(raw_alerts):
            sk = ALERT_KIND_MAP.get(a.get("kind", ""))
            if not sk or not s.get(sk):
                continue
            body = " · ".join(x for x in (a.get("chip"), a.get("detail")) if x)
            out.append({
                "key": f"push:alert:{a['key']}",
                "mark_keys": [f"push:alert:{a['key']}"],
                "channel": "alerts",
                "urgent": a.get("level") == "now" and a.get("kind") in ("down", "system", "machine"),
                "title": a["title"],
                "body": body,
                "url": a.get("href") or "",
                "view": "#home",
                "tag": a["key"],
            })

    return out


class PushService:
    """Periodic watcher and FCM HTTP v1 sender, kept on `app.state.push`."""

    def __init__(self, health: Health, monitor: Monitor, machines: Machines, interval: float = 60.0) -> None:
        self.health = health
        self.monitor = monitor
        self.machines = machines
        self.interval = interval
        self._task: asyncio.Task | None = None
        self._token: str | None = None
        self._token_expires_at: float = 0.0

    async def start(self) -> None:
        if not config.NO_FETCH:
            self._task = asyncio.create_task(self._loop(), name="push-watcher")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _loop(self) -> None:
        await asyncio.sleep(15)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("push watcher tick failed")
            await asyncio.sleep(self.interval)

    async def _access_token(self, sa: dict[str, str]) -> str:
        if self._token and time.monotonic() < self._token_expires_at - 120:
            return self._token
        assertion = await _build_jwt(sa)
        async with httpx.AsyncClient(timeout=15, transport=TRANSPORT) as client:
            resp = await client.post(
                sa["token_uri"],
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
                headers={"User-Agent": f"Citadel/{__version__}"},
            )
        if resp.status_code >= 400:
            raise RuntimeError(f"Google OAuth token exchange failed ({resp.status_code})")
        body = resp.json()
        access = str(body.get("access_token") or "")
        if not access:
            raise RuntimeError("Google OAuth response had no access_token")
        logbook.learn([access])
        expires_in = max(60, int(body.get("expires_in") or 3600))
        self._token = access
        self._token_expires_at = time.monotonic() + expires_in
        return access

    async def send_message(
        self,
        token: str,
        *,
        title: str,
        body: str,
        channel: str = "alerts",
        url: str = "",
        view: str = "#home",
        tag: str = "",
    ) -> bool:
        sa = _load_service_account()
        if not sa:
            return False
        access = await self._access_token(sa)
        payload = {
            "message": {
                "token": token,
                "android": {"priority": "high"},
                "data": {
                    "title": str(title),
                    "body": str(body),
                    "channel": str(channel),
                    "url": str(url or ""),
                    "view": str(view or "#home"),
                    "tag": str(tag or ""),
                },
            }
        }
        endpoint = f"https://fcm.googleapis.com/v1/projects/{sa['project_id']}/messages:send"
        async with httpx.AsyncClient(timeout=15, transport=TRANSPORT) as client:
            resp = await client.post(
                endpoint,
                json=payload,
                headers={"Authorization": f"Bearer {access}", "User-Agent": f"Citadel/{__version__}"},
            )
        if resp.status_code == 200:
            return True
        if resp.status_code == 401:
            self._token = None
            self._token_expires_at = 0.0
            log.warning("FCM rejected access token (401)")
            return False
        try:
            err_body = resp.json()
        except ValueError:
            err_body = None
        if _is_unregistered_error(resp.status_code, err_body):
            delete_token_value(token)
            log.info("Removed unregistered Android push token")
            return False
        log.warning("FCM send failed with HTTP %s", resp.status_code)
        return False

    async def tick(self, at: datetime | None = None, *, widgets_override: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        now = at or state.now()
        s = settings()
        if not s["enabled"] or _load_service_account() is None:
            return []
        tokens = active_tokens()
        if not tokens:
            return []

        quiet = in_quiet_hours(now.hour, int(s["quiet_start"]), int(s["quiet_end"]))
        candidates = await collect_pushes(now, self.health, self.monitor, self.machines, widgets_override=widgets_override)
        sent_items: list[dict[str, Any]] = []
        now_ts = int(now.timestamp())

        for item in candidates:
            if was_sent(item["key"]):
                continue
            if quiet and not item.get("urgent"):
                continue
            delivered = 0
            for t in tokens:
                try:
                    ok = await self.send_message(
                        t["token"],
                        title=item["title"],
                        body=item["body"],
                        channel=item["channel"],
                        url=item.get("url", ""),
                        view=item.get("view", "#home"),
                        tag=item.get("tag", ""),
                    )
                except Exception:
                    log.exception("Failed sending push notification %s", item["key"])
                    ok = False
                if ok:
                    delivered += 1
            if delivered > 0:
                for mk in item.get("mark_keys") or [item["key"]]:
                    mark_sent(mk, at=now_ts)
                sent_items.append(item)
        return sent_items

    async def send_test(self) -> dict[str, int]:
        if _load_service_account() is None:
            raise ValueError(f"Firebase service-account JSON not found at {config.FCM_KEY_FILE}")
        tokens = active_tokens()
        if not tokens:
            raise ValueError("No Android phones are registered yet. Open Citadel on your phone while on home Wi-Fi.")
        sent = failed = 0
        for t in tokens:
            ok = await self.send_message(
                t["token"],
                title="Citadel test notification",
                body="Push notifications are working on this phone.",
                channel="tickets",
                view="#home",
                tag="citadel:test",
            )
            if ok:
                sent += 1
            else:
                failed += 1
        return {"sent": sent, "failed": failed}
