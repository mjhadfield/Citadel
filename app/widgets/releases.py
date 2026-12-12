"""New releases from the artists you follow, via MusicBrainz Browse and Wikipedia (no keys needed).

Each run checks a batch of followed artists on MusicBrainz via the direct Browse endpoint (no Lucene search-tier
load shedding or date-range quirks), plus a polite once-a-day scan of Wikipedia's album release lists to catch
label-announced albums before volunteers enter them in MusicBrainz. The first look at an artist or source is a
silent baseline — only releases that appear afterwards are flagged New.
"""
from __future__ import annotations

import asyncio
import calendar
import logging
import re
import time
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup

from .. import __version__, config, content, coverart, db, musicbrainz as mb
from .base import Widget

log = logging.getLogger("hub.releases")

SOURCE_PRIORITY = ("musicbrainz", "wikipedia")
WIKI_KEY = "_releases_wiki"
WIKI_API = "https://en.wikipedia.org/w/api.php"
WIKI_GAP = 1.5
BROWSE_MAX_PAGES = 5

FULL_MONTHS = {m.casefold(): i for i, m in enumerate(calendar.month_name) if m}
MONTHS = {**FULL_MONTHS, **{m.casefold(): i for i, m in enumerate(calendar.month_abbr) if m}}
MONTH_DAY_RE = re.compile(r"^\s*([A-Za-z]+)\.?\s+(\d{1,2})\b")
MONTH_ONLY_RE = re.compile(r"^\s*([A-Za-z]+)\.?\s*$")
BARE_DAY_RE = re.compile(r"^\s*(\d{1,2})\s*$")
TRAILING_PAREN_RE = re.compile(r"\s*\(([^()]+)\)\s*$")
FEAT_SPLIT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|with)\s+", re.I)

WIKI_SKIP_TAGS = frozenset({"remix album", "remix", "demo", "mixtape", "reissue", "remaster", "remastered", "deluxe edition", "anniversary edition"})
WIKI_TBA_TITLES = frozenset({"tba", "tbd", "untitled", "to be announced"})


async def attach_art(items: list[dict[str, Any]]) -> None:
    """Best-effort front-cover thumbnail per item, from the Cover Art Archive (keyed by the release-group id
    already in `external_id`). Most release groups have none — that's not an error. Re-fetched every sync
    rather than cached forward, since the actual volume here is tiny (a handful of items at a time, not an
    archive) and this keeps items self-healing if art shows up later, with no extra bookkeeping."""
    for it in items:
        meta = it.setdefault("meta", {})
        try:
            meta["image"] = await coverart.client.front_thumb(it["external_id"])
        except Exception:
            meta["image"] = None       # same shape as "no art found" — a lookup failure isn't different from one
            log.warning("cover art lookup failed for %s (%s)", it.get("title"), it["external_id"], exc_info=True)

TYPES = ("Album", "EP", "Single")
# Never wanted, whatever the settings: not really "music you'd buy".
HARD_EXCLUDE = {"Remix", "DJ-mix", "Mixtape/Street", "Demo", "Interview", "Audiobook", "Audio drama", "Spokenword", "Field recording"}
# Off by default (studio albums only); one switch in Settings turns them on.
EXTRAS = {"Live", "Compilation", "Soundtrack"}


def wanted(primary: str | None, secondary: list[str], types: list[str], include_extras: bool) -> bool:
    return primary in types and not (HARD_EXCLUDE & set(secondary)) and (include_extras or not (EXTRAS & set(secondary)))


def type_label(primary: str, secondary: list[str]) -> str:
    if "Live" in secondary:
        return "Live album" if primary == "Album" else f"Live {primary}"
    if "Compilation" in secondary:
        return "Compilation"
    if "Soundtrack" in secondary:
        return "Soundtrack"
    return primary


def earliest(d: str) -> str:
    """The first day a partial MusicBrainz date could mean ('2027' -> 2027-01-01), so a far-off year is never mistaken for near."""
    return {4: f"{d}-01-01", 7: f"{d}-01"}.get(len(d), d)


def within(d: str, cutoff: str, horizon: str) -> bool:
    """Is this release date inside [cutoff, horizon] (both YYYY-MM-DD)? A partial date counts if any day of it could be
    inside; placeholder dates years out are dropped."""
    return bool(d) and content.sort_date(d) >= cutoff and earliest(d) <= horizon


def parse_release_groups(data: dict[str, Any], artist: str, *, cutoff: str, horizon: str, types: list[str], include_extras: bool = False) -> list[dict[str, Any]]:
    """MusicBrainz release-group response -> feed items. `cutoff`/`horizon` are YYYY-MM-DD; MusicBrainz dates may be partial."""
    out = []
    for rg in data.get("release-groups", []):
        primary, secondary = rg.get("primary-type"), rg.get("secondary-types") or []
        d = rg.get("first-release-date") or ""
        if not wanted(primary, secondary, types, include_extras) or not within(d, cutoff, horizon):
            continue
        out.append({"external_id": rg["id"], "artist": artist, "title": rg["title"], "subtitle": type_label(primary, secondary),
                    "url": f"https://musicbrainz.org/release-group/{rg['id']}", "date": d, "meta": {"type": primary, "secondary": secondary}})
    return out


def browse_params(mbid: str, types: list[str], offset: int = 0) -> dict[str, Any]:
    """Parameters for MusicBrainz's direct release-group Browse endpoint (avoids Lucene search-shedding and date quirks)."""
    params: dict[str, Any] = {"artist": mbid, "type": "|".join(t.lower() for t in types), "limit": 100}
    if offset:
        params["offset"] = offset
    return params


async def fetch_artist_release_groups(mbid: str, name: str, types: list[str]) -> list[dict[str, Any]]:
    """Fetch an artist's release groups via Browse, paging cleanly up to BROWSE_MAX_PAGES."""
    collected: list[dict[str, Any]] = []
    for page in range(BROWSE_MAX_PAGES):
        data = await mb.client.get("release-group", **browse_params(mbid, types, offset=page * 100))
        if page == 0 and "release-groups" not in data:      # MusicBrainz always sends the key (empty list if nothing): its absence means the API changed
            log.warning("MusicBrainz answered without a 'release-groups' list for %s — has its API changed? Keys: %s", name, ", ".join(sorted(data)) or "none")
            return []
        page_rgs = data.get("release-groups") or []
        collected.extend(page_rgs)
        total = int(data.get("release-group-count") or 0)
        if not page_rgs or len(collected) >= total or len(page_rgs) < 100:
            break
    return collected


# ---- Wikipedia upcoming albums -----------------------------------------------------------------------------------

def _clean_text(node: Any) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ", strip=True)).strip() if node is not None else ""


def _parse_wiki_date(text: str, year: int, heading_month: int | None) -> str:
    if (m := MONTH_DAY_RE.match(text)):
        month = MONTHS.get(m.group(1).casefold())
        day = int(m.group(2))
        if month:
            try:
                return date(year, month, day).isoformat()
            except ValueError:
                return f"{year}-{month:02d}"
    if heading_month and (m := BARE_DAY_RE.match(text)):
        try:
            return date(year, heading_month, int(m.group(1))).isoformat()
        except ValueError:
            return f"{year}-{heading_month:02d}"
    if (m := MONTH_ONLY_RE.match(text)) and (month := MONTHS.get(m.group(1).casefold())):
        return f"{year}-{month:02d}"
    if heading_month:
        return f"{year}-{heading_month:02d}"
    return str(year)


def _classify_wiki_album(raw_album: str) -> tuple[str, str, list[str]] | None:
    """Strip trailing parenthetical type tags ('(EP)', '(live album)') from a Wikipedia album title.
    Returns (title, primary_type, secondary_types), or None if the tag marks a reissue/remix/etc."""
    title = raw_album.strip()
    primary = "Album"
    secondary: list[str] = []
    while (m := TRAILING_PAREN_RE.search(title)):
        tag = m.group(1).strip().casefold()
        if tag in WIKI_SKIP_TAGS:
            return None
        if tag == "ep":
            primary = "EP"
        elif tag in ("live album", "live"):
            if "Live" not in secondary:
                secondary.append("Live")
        elif tag in ("compilation album", "compilation", "greatest hits", "box set"):
            if "Compilation" not in secondary:
                secondary.append("Compilation")
        elif tag == "soundtrack":
            if "Soundtrack" not in secondary:
                secondary.append("Soundtrack")
        else:
            break
        title = title[:m.start()].strip()
    return (title, primary, secondary) if title else None


def parse_wikipedia_html(html: str, year: int, page_title: str) -> list[dict[str, Any]]:
    """Extract candidate album entries from a Wikipedia 'List of YYYY albums' or 'YYYY in heavy metal music' HTML page."""
    soup = BeautifulSoup(html, "html.parser")
    for junk in soup.select("sup.reference, .mw-editsection"):
        junk.decompose()

    out: list[dict[str, Any]] = []
    page_slug = quote(page_title.replace(" ", "_"), safe="/():–-")

    for tbl in soup.select("table.wikitable"):
        prev_h = tbl.find_previous(["h2", "h3", "h4"])
        heading_text = _clean_text(prev_h)
        heading_low = heading_text.casefold()
        heading_month = next((num for tok in re.findall(r"[a-z]+", heading_low) if (num := FULL_MONTHS.get(tok))), None)
        is_tba_section = ("unscheduled" in heading_low) or ("tba" in heading_low)
        hl = prev_h.select_one(".mw-headline") if prev_h else None
        heading_id = (prev_h.get("id") if prev_h else None) or (hl.get("id") if hl else None) or ""

        rows = tbl.select("tr")
        header_idx = date_col = artist_col = album_col = None
        for idx, tr in enumerate(rows[:3]):
            ths = tr.find_all(["th", "td"], recursive=False)
            labels = [_clean_text(c).casefold() for c in ths]
            if any(c.name == "th" for c in ths) and "artist" in labels and "album" in labels:
                header_idx = idx
                artist_col = labels.index("artist")
                album_col = labels.index("album")
                for col_name in ("release date", "day"):
                    if col_name in labels:
                        date_col = labels.index(col_name)
                        break
                break
        if header_idx is None or artist_col is None or album_col is None:
            continue

        cur_date = ""
        rem = 0
        for tr in rows[header_idx + 1:]:
            cells = tr.find_all(["th", "td"], recursive=False)
            if not cells:
                continue
            if all(c.name == "th" for c in cells) and not tr.find("td", recursive=False):
                continue
            try:
                if int(cells[0].get("colspan") or 1) > 1 or len(cells) == 1:
                    continue
            except ValueError:
                pass

            if date_col == 0 and rem > 0:
                rem -= 1
                row_cells = [None, *cells]
                row_texts = [cur_date, *(_clean_text(c) for c in cells)]
            else:
                if date_col == 0:
                    try:
                        rs = int(cells[0].get("rowspan") or 1)
                    except ValueError:
                        rs = 1
                    if rs > 1:
                        cur_date = _clean_text(cells[0])
                        rem = rs - 1
                row_cells = list(cells)
                row_texts = [_clean_text(c) for c in cells]

            if max(artist_col, album_col) >= len(row_texts):
                continue
            raw_artist = row_texts[artist_col]
            raw_album = row_texts[album_col]
            if not raw_artist or not raw_album or raw_album.strip().casefold() in WIKI_TBA_TITLES:
                continue
            classified = _classify_wiki_album(raw_album)
            if classified is None:
                continue
            title, primary, secondary = classified
            if title.strip().casefold() in WIKI_TBA_TITLES:
                continue

            if date_col is None or is_tba_section:
                d = str(year)
            else:
                date_text = row_texts[date_col] if date_col < len(row_texts) else ""
                d = _parse_wiki_date(date_text, year, heading_month)

            album_cell = row_cells[album_col]
            album_link = None
            if album_cell is not None:
                for a in album_cell.find_all("a", href=True):
                    href = a["href"]
                    classes = a.get("class") or []
                    if href.startswith("/wiki/") and "new" not in classes:
                        album_link = href
                        break
            if album_link:
                url = "https://en.wikipedia.org" + album_link
            else:
                anchor = f"#{quote(heading_id, safe='')}" if heading_id else ""
                url = f"https://en.wikipedia.org/wiki/{page_slug}{anchor}"

            out.append({
                "artist": raw_artist, "title": title, "date": d, "type": primary, "secondary": secondary,
                "url": url, "article_url": bool(album_link),
            })
    return out


def _artist_key(name: str) -> str:
    return content.norm(re.sub(r"^the\s+", "", name.strip(), flags=re.I))


def match_wikipedia_releases(entries: list[dict[str, Any]], artists: list[dict[str, Any]], *, cutoff: str, horizon: str, types: list[str], include_extras: bool = False) -> list[dict[str, Any]]:
    """Match Wikipedia table rows against followed artists, merge duplicates across pages, and filter to the card window."""
    by_key = {_artist_key(a["name"]): a["name"] for a in artists}
    merged: dict[tuple[str, str], dict[str, Any]] = {}

    for e in entries:
        raw_artist = e["artist"]
        followed = by_key.get(_artist_key(raw_artist))
        if not followed:
            base = FEAT_SPLIT_RE.split(raw_artist, maxsplit=1)[0]
            followed = by_key.get(_artist_key(base))
        if not followed:
            continue

        album_k = content.norm(re.sub(r"^the\s+", "", e["title"], flags=re.I))
        if not album_k:
            continue
        mkey = (_artist_key(followed), album_k)
        existing = merged.get(mkey)
        if existing is None:
            merged[mkey] = {**e, "followed": followed, "raw_artist": raw_artist}
            continue

        # Prefer more specific type/secondary (e.g. heavy-metal page '(EP)' over untagged 'List of YYYY albums' row).
        cur_spec = (existing["type"] != "Album") or bool(existing["secondary"])
        new_spec = (e["type"] != "Album") or bool(e["secondary"])
        if new_spec and not cur_spec:
            existing["type"] = e["type"]
            existing["secondary"] = list(e["secondary"])
        if len(e["date"]) > len(existing["date"]):
            existing["date"] = e["date"]
        if e.get("article_url") and not existing.get("article_url"):
            existing["url"] = e["url"]
            existing["article_url"] = True

    out: list[dict[str, Any]] = []
    for e in merged.values():
        primary, secondary, d = e["type"], e["secondary"], e["date"]
        if not wanted(primary, secondary, types, include_extras) or not within(d, cutoff, horizon):
            continue
        followed = e["followed"]
        raw_artist = e["raw_artist"]
        album_k = content.norm(re.sub(r"^the\s+", "", e["title"], flags=re.I))
        meta: dict[str, Any] = {"type": primary, "secondary": secondary}
        if content.norm(raw_artist) != content.norm(followed):
            meta["credit"] = raw_artist
        out.append({
            "external_id": f"wiki:{content.norm(followed)}:{album_k}",
            "artist": followed,
            "title": e["title"],
            "subtitle": type_label(primary, secondary),
            "url": e["url"],
            "date": d,
            "meta": meta,
        })
    return out


async def _wiki_get(client: httpx.AsyncClient, page: str, gap_state: dict[str, bool]) -> dict[str, Any]:
    if gap_state["sent"]:
        await asyncio.sleep(WIKI_GAP)
    gap_state["sent"] = True
    resp = await client.get(WIKI_API, params={"action": "parse", "page": page, "prop": "text", "format": "json", "formatversion": "2"})
    resp.raise_for_status()
    return resp.json()


async def fetch_wikipedia_releases(cutoff: date, horizon: date, *, settings: dict[str, Any], min_age: int) -> list[dict[str, Any]] | None:
    """Fetch Wikipedia's annual album lists once per sync cycle and match against active followed artists."""
    last = int((db.get_settings(WIKI_KEY) or {}).get("checked_at") or 0)
    if time.time() - last < min_age:
        return None
    artists = [a for a in content.list_artists() if a["status"] in ("follow", "pin")]
    if not artists:
        return None

    headers = {"User-Agent": f"Citadel/{__version__} ({config.CONTACT})"}
    gap_state = {"sent": False}
    entries: list[dict[str, Any]] = []
    any_ok = False
    try:
        async with httpx.AsyncClient(headers=headers, timeout=20, follow_redirects=True) as client:
            for year in range(cutoff.year, horizon.year + 1):
                metal_page = f"{year} in heavy metal music"
                data = await _wiki_get(client, metal_page, gap_state)
                if "parse" in data:
                    any_ok = True
                    entries.extend(parse_wikipedia_html(data["parse"].get("text", ""), year, metal_page))
                elif (data.get("error") or {}).get("code") == "missingtitle":
                    any_ok = True

                list_page = f"List of {year} albums"
                data = await _wiki_get(client, list_page, gap_state)
                if "parse" in data:
                    any_ok = True
                    html_text = data["parse"].get("text", "")
                    parsed = parse_wikipedia_html(html_text, year, list_page)
                    if parsed or BeautifulSoup(html_text, "html.parser").select("table.wikitable"):
                        entries.extend(parsed)
                    else:
                        half_pages = []
                        if cutoff <= date(year, 6, 30) and horizon >= date(year, 1, 1):
                            half_pages.append(f"List of {year} albums (January–June)")
                        if cutoff <= date(year, 12, 31) and horizon >= date(year, 7, 1):
                            half_pages.append(f"List of {year} albums (July–December)")
                        for hp in half_pages:
                            hdata = await _wiki_get(client, hp, gap_state)
                            if "parse" in hdata:
                                any_ok = True
                                entries.extend(parse_wikipedia_html(hdata["parse"].get("text", ""), year, hp))
                            elif (hdata.get("error") or {}).get("code") == "missingtitle":
                                any_ok = True
                elif (data.get("error") or {}).get("code") == "missingtitle":
                    any_ok = True
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Wikipedia release check failed: %s", exc)
        return None

    if not any_ok:
        return None
    db.put_settings(WIKI_KEY, {"checked_at": int(time.time())})
    return match_wikipedia_releases(entries, artists, cutoff=cutoff.isoformat(), horizon=horizon.isoformat(),
                                    types=settings["types"], include_extras=settings.get("include_extras", False))


class ReleasesWidget(Widget):
    id = "releases"
    title = "Releases"
    interval = 24 * 3600
    daily_at = "04:00"
    min_interval = 6 * 3600
    timeout = 600
    defaults = {"batch": 50, "lookback_days": 31, "horizon_days": 365, "types": ["Album"], "include_extras": False}

    def merge_settings(self, old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
        merged = super().merge_settings(old, new)
        if "batch" in new and not (isinstance(new["batch"], int) and 5 <= new["batch"] <= 80):
            raise ValueError("batch must be a whole number from 5 to 80")
        if "lookback_days" in new and not (isinstance(new["lookback_days"], int) and 7 <= new["lookback_days"] <= 365):
            raise ValueError("lookback_days must be a whole number from 7 to 365")
        if "horizon_days" in new and not (isinstance(new["horizon_days"], int) and 30 <= new["horizon_days"] <= 730):
            raise ValueError("horizon_days must be a whole number from 30 to 730")
        if "types" in new and not (isinstance(new["types"], list) and new["types"] and set(new["types"]) <= set(TYPES)):
            raise ValueError(f"types must be a non-empty list drawn from {', '.join(TYPES)}")
        if "include_extras" in new and not isinstance(new["include_extras"], bool):
            raise ValueError("include_extras must be true or false")
        return merged

    async def fetch(self, settings: dict[str, Any]) -> dict[str, Any]:
        today = datetime.now(config.TZ).date()
        cutoff_d = today - timedelta(days=settings["lookback_days"])
        horizon_d = today + timedelta(days=settings["horizon_days"])
        cutoff = cutoff_d.isoformat()
        horizon = horizon_d.isoformat()
        min_age = content.FORCED_SECONDS if settings.get("_forced") else content.FRESH_SECONDS
        checked = added = skipped = busy_run = 0
        for a in content.pick_artists("mb_checked_at", settings["batch"], min_age=min_age):
            try:
                mbid = a["mbid"]
                if not mbid and (mbid := await mb.resolve_artist_id(a["name"])):
                    content.set_mbid(a["id"], mbid)
                if mbid:
                    rgs = await fetch_artist_release_groups(mbid, a["name"], settings["types"])
                    items = parse_release_groups({"release-groups": rgs}, a["name"], cutoff=cutoff, horizon=horizon,
                                                 types=settings["types"], include_extras=settings.get("include_extras", False))
                    await attach_art(items)
                    added += content.upsert_items("release", "musicbrainz", items, baseline=a["mb_checked_at"] is None, inherit_status=True)
            except mb.MusicBrainzBusy:                              # left unchecked, so it's first in line next time
                skipped += 1
                busy_run += 1
                if busy_run >= 3:                                   # three artists in a row: it's properly down, stop for now
                    break
                continue
            busy_run = 0
            content.mark_checked(a["id"], "mb_checked_at")        # committed per artist: a timeout loses nothing already done
            checked += 1
        wiki_items = await fetch_wikipedia_releases(cutoff_d, horizon_d, settings=settings, min_age=min_age)
        if wiki_items is not None:
            added += content.upsert_items("release", "wikipedia", wiki_items, baseline=not content.has_source("release", "wikipedia"), inherit_status=True)
        if skipped and not checked and wiki_items is None:
            raise mb.MusicBrainzBusy("MusicBrainz is busy — will try again next sync")
        content.prune("release", older_than_days=400)
        if skipped:
            log.info("Releases: MusicBrainz was too busy for %d artist(s) — they'll be first next sync", skipped)
        return {"checked": checked, "new": added, "skipped": skipped, "pending": content.count_stale("mb_checked_at", min_age)}

    def summarise(self, data: dict[str, Any] | None) -> str:
        d = data or {}
        return f"checked {d.get('checked', 0)} artists, {d.get('new', 0)} new" + (f", {d['pending']} still to do" if d.get("pending") else "")

    def retry_after(self, data: dict[str, Any] | None) -> int | None:
        return 20 if data and data.get("pending") else None          # still working through the artists: next batch shortly

    def view(self, data: dict[str, Any] | None, settings: dict[str, Any], now: datetime) -> dict[str, Any]:
        # Judged against the *current* settings at read time, so narrowing the filter takes effect at once (no re-fetch).
        cutoff = (now.date() - timedelta(days=settings["lookback_days"])).isoformat()
        horizon = (now.date() + timedelta(days=settings["horizon_days"])).isoformat()
        keep = lambda i: wanted(i["meta"].get("type"), i["meta"].get("secondary") or [], settings["types"], settings.get("include_extras", False)) \
            and within(i["date"] or "", cutoff, horizon)
        # The one card that reads oldest to newest: last month's releases first, then everything announced, furthest away last.
        return {**content.list_items("release", keep=keep, oldest_first=True, source_priority=SOURCE_PRIORITY), "following": len(content.list_artists()), "horizon": horizon}


widget = ReleasesWidget()
