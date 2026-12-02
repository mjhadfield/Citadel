"""ListenBrainz: similar artists, an artist's most-played tracks and biggest album, MusicBrainz community tags,
and tag-based track discovery — replacing Last.fm for Discover, Vibes and the "new to you" playlist ingredients.

ListenBrainz asks for no more than one request a second and an identifying User-Agent; Citadel paces calls to
about one a second, honours Retry-After / X-RateLimit-Reset-In headers, and rests for a while on 429 or 5xx.
Answers are cached for 30 days, since none of this changes quickly.

Note: api.listenbrainz.org requires a user token (Authorization: Token <token>) on popularity, metadata and
lb-radio endpoints. labs.api.listenbrainz.org (similar artists) is public.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from ... import __version__, config, musicbrainz
from .. import library, store
from .base import Field, Service, ServiceError

API = "https://api.listenbrainz.org/1"
LABS_SIMILAR = "https://labs.api.listenbrainz.org/similar-artists/json"
SIMILAR_ALGO = "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"
GOJIRA_MBID = "1c5efd53-d6b6-4d63-9d22-a15025cf5f07"
MIN_GAP = 1.05
MONTH = 30 * 86400
REST = 15 * 60                          # after "too many requests" (or ListenBrainz being down), nothing is sent for this long
USER_AGENT = f"Citadel/{__version__} ({config.CONTACT})"


class ListenBrainzService(Service):
    async def test(self) -> str:
        tracks = await top_tracks("Gojira", limit=3, mbid=GOJIRA_MBID)
        sim = await similar("Gojira", limit=3, mbid=GOJIRA_MBID)
        names = [a["name"] for a in sim[:3]]
        if not tracks and not names:
            return "Reachable, but ListenBrainz returned nothing for Gojira"
        bits = []
        if names:
            bits.append(f"like Gojira: {', '.join(names)}")
        if tracks:
            bits.append(f"top tracks: {', '.join(tracks[:2])}")
        return f"Working — {'; '.join(bits)}"


service = ListenBrainzService(
    id="listenbrainz", name="ListenBrainz", order=20,
    blurb="Similar artists, top tracks, albums and tags — powers Discover and the “new to you” ingredients.",
    link="https://listenbrainz.org/settings/",
    fields=(Field("token", "User token", secret=True), Field("username", "Username (optional)", required=False)),
)

_lock = asyncio.Lock()
_last = 0.0
_resting_until = 0.0


def _rest(why: str, seconds: float = REST) -> ServiceError:
    global _resting_until
    wait = max(float(seconds), REST)
    _resting_until = time.time() + wait
    return ServiceError(f"ListenBrainz {why} — Citadel will leave it alone for {int(wait) // 60} minutes")


def _retry_seconds(headers: Any) -> float:
    for hdr in ("Retry-After", "X-RateLimit-Reset-In"):
        val = headers.get(hdr) if hasattr(headers, "get") else None
        if val is not None:
            try:
                return float(val)
            except (TypeError, ValueError):
                pass
    return 0.0


async def _get(url: str, *, params: dict[str, Any] | None = None, auth: bool = True) -> Any:
    global _last
    if not service.enabled():
        raise ServiceError("ListenBrainz is switched off in Settings → Music page")
    cfg = service.cfg()
    token = cfg.get("token") or ""
    if auth and not token:
        raise ServiceError("ListenBrainz needs a user token — Settings → Music page")
    headers = {"User-Agent": USER_AGENT}
    if auth and token:
        headers["Authorization"] = f"Token {token}"
    async with _lock:
        if time.time() < _resting_until:
            raise ServiceError("ListenBrainz asked Citadel to slow down — trying again shortly")
        r = None
        for attempt in range(2):
            wait = _last + MIN_GAP - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                async with httpx.AsyncClient(timeout=25, headers=headers) as http:
                    r = await http.get(url, params=params or {})
            except httpx.TransportError:
                _last = time.monotonic()
                if attempt == 0:
                    await asyncio.sleep(2.0)
                    continue
                raise ServiceError("ListenBrainz couldn't be reached — try again shortly")
            _last = time.monotonic()
            break
        assert r is not None
        if r.status_code == 429 or r.status_code >= 500:
            raise _rest("is busy" if r.status_code >= 500 else "says that's too many requests", _retry_seconds(r.headers))
        if r.status_code == 401:
            raise ServiceError("ListenBrainz says the user token is wrong — Settings → Music page")
        if r.status_code in (204, 404):
            return []
        if r.status_code >= 400:
            detail = ""
            try:
                body = r.json()
                if isinstance(body, dict):
                    detail = body.get("error") or body.get("message") or ""
            except ValueError:
                pass
            raise ServiceError(f"ListenBrainz answered {r.status_code}{': ' + detail if detail else ''}")
        rem = r.headers.get("X-RateLimit-Remaining") if hasattr(r, "headers") else None
        reset_in = _retry_seconds(r.headers) if hasattr(r, "headers") else 0.0
        if rem is not None and str(rem).isdigit() and int(rem) <= 1 and reset_in > 0:
            _last = time.monotonic() + max(0.0, reset_in - MIN_GAP)
    try:
        return r.json()
    except ValueError:
        raise ServiceError(f"ListenBrainz answered {r.status_code}")


async def _artist_mbid(artist: str, mbid: str | None = None) -> str | None:
    """Resolve an artist's MusicBrainz ID: explicit mbid, else local library index (free), else MusicBrainz lookup."""
    if mbid:
        return mbid
    if library.available():
        hit = library.artist_index().get(library.anorm(artist))
        if hit and hit.get("mbid"):
            return hit["mbid"]
    try:
        return await musicbrainz.resolve_artist_id(artist)
    except Exception:
        return None


async def similar(artist: str, limit: int = 30, *, mbid: str | None = None) -> list[dict[str, Any]]:
    """[{name, match 0-1, mbid}] — artists ListenBrainz's listeners link to this one."""
    aid = await _artist_mbid(artist, mbid)
    if not aid:
        return []

    async def fetch():
        data = await _get(LABS_SIMILAR, params={"artist_mbids": aid, "algorithm": SIMILAR_ALGO}, auth=False)
        rows = data if isinstance(data, list) else (data.get("artists") if isinstance(data, dict) else []) or []
        scored = [a for a in rows if a.get("name") and a.get("artist_mbid") and a.get("artist_mbid") != aid]
        top = max((float(a.get("score") or 0) for a in scored), default=0.0) or 1.0
        return [{"name": a["name"], "match": round(float(a.get("score") or 0) / top, 4), "mbid": a["artist_mbid"]}
                for a in scored[:limit]]

    return await store.cached(f"lb:similar:v1:{aid}", MONTH, fetch)


async def top_tracks(artist: str, limit: int = 10, *, mbid: str | None = None) -> list[str]:
    """An artist's most-played track titles on ListenBrainz (stands in for Spotify's withdrawn "top tracks")."""
    aid = await _artist_mbid(artist, mbid)
    if not aid:
        return []

    async def fetch():
        data = await _get(f"{API}/popularity/top-recordings-for-artist/{aid}")
        rows = data if isinstance(data, list) else []
        out, seen = [], set()
        for r in rows:
            name = (r.get("recording_name") or "").strip()
            k = name.lower()
            if not name or k in seen:
                continue
            seen.add(k)
            out.append(name)
            if len(out) >= limit:
                break
        return out

    return await store.cached(f"lb:top:v1:{aid}", MONTH, fetch)


# tags that say nothing about the music
TAG_NOISE = {"seen live", "favorites", "favourites", "favorite", "favourite", "my favorite", "my favourites", "awesome", "albums i own",
             "spotify", "all", "love", "loved", "good", "cool", "beautiful", "amazing", "epic", "best", "under 2000 listeners",
             "male vocalists", "female vocalists", "vocalists", "check out", "to listen", "favorite artists", "favourite artists",
             "usa", "uk", "united states", "united kingdom", "british", "american", "english", "french", "german", "swedish", "finnish", "norwegian"}


async def top_tags(artist: str, n: int = 4, *, mbid: str | None = None) -> list[str]:
    """An artist's genres from ListenBrainz / MusicBrainz community tags ("melodic death metal"), noise left out."""
    aid = await _artist_mbid(artist, mbid)
    if not aid:
        return []

    async def fetch():
        data = await _get(f"{API}/metadata/artist/", params={"artist_mbids": aid, "inc": "tag"})
        rows = data if isinstance(data, list) else []
        raw_tags = (((rows[0].get("tag") or {}).get("artist") or []) if rows and isinstance(rows[0], dict) else [])
        ranked = sorted(raw_tags, key=lambda t: (-int(t.get("count") or 0), not bool(t.get("genre_mbid"))))
        return [t["tag"] for t in ranked if t.get("tag") and int(t.get("count") or 0) >= 1]

    tags = await store.cached(f"lb:tags:v1:{aid}", MONTH, fetch)
    me = artist.lower()
    out = []
    for t in tags:
        k = t.strip().lower()
        if k in TAG_NOISE or k == me or len(k) > 28 or k in out:
            continue
        out.append(k)
        if len(out) == n:
            break
    return out


async def top_album(artist: str, *, mbid: str | None = None) -> str | None:
    """An artist's most-listened album on ListenBrainz ("Biggest album")."""
    aid = await _artist_mbid(artist, mbid)
    if not aid:
        return None

    async def fetch():
        data = await _get(f"{API}/popularity/top-release-groups-for-artist/{aid}")
        rows = data if isinstance(data, list) else []
        albums = [r for r in rows if ((r.get("release_group") or {}).get("type") or "").lower() == "album"]
        pick = next((r for r in albums if (r.get("release_group") or {}).get("name")), None)
        if not pick:
            pick = next((r for r in rows if (r.get("release_group") or {}).get("name")), None)
        return {"name": (pick.get("release_group") or {}).get("name") if pick else None}

    return (await store.cached(f"lb:topalbum:v1:{aid}", MONTH, fetch))["name"]


async def tag_tracks(tag: str, limit: int = 100) -> list[dict[str, str]]:
    """Top recordings for a MusicBrainz / ListenBrainz tag via LB Radio + batched recording metadata."""
    async def fetch():
        count = max(1, min(limit, 100))
        picks = await _get(f"{API}/lb-radio/tags", params={"tag": tag, "pop_begin": 50, "pop_end": 100, "count": count})
        mbids = list(dict.fromkeys(p.get("recording_mbid") for p in (picks if isinstance(picks, list) else []) if p.get("recording_mbid")))
        if not mbids:
            return []
        out = []
        for start in range(0, len(mbids), 50):
            chunk = mbids[start:start + 50]
            meta = await _get(f"{API}/metadata/recording/", params={"recording_mbids": ",".join(chunk), "inc": "artist"})
            if not isinstance(meta, dict):
                continue
            for m in chunk:
                item = meta.get(m) or {}
                title = ((item.get("recording") or {}).get("name") or "").strip()
                artist = ((item.get("artist") or {}).get("name") or "").strip()
                if title and artist:
                    out.append({"title": title, "artist": artist})
        return out

    return await store.cached(f"lb:tag:v1:{tag.lower()}", MONTH, fetch)
