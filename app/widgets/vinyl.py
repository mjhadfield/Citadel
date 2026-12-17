"""Vinyl radar: records you can PRE-ORDER by artists you follow, from label and record-shop stores.

Why shops rather than MusicBrainz/Discogs: those are catalogues of pressings that already exist, so they can't tell you
about a record you can still pre-order. Labels list a pressing the moment it goes on pre-order, and many stores run on
Shopify, which publishes its latest collection additions as a public Atom feed (`/collections/<handle>.atom`). Since
late Oct 2026 Shopify's Cloudflare edge aggressively 429-throttles `/products.json`, while `.atom` stays open to polite
readers and carries titles, variants, prices, currencies, artwork, tags and descriptions in one request per store.

Shopify caps `.atom` feeds at the 25 newest entries, so matched items stay on a rolling window rather than wiping
older pre-orders on every sync: `prune_expired()` clears items released over two weeks ago or undated items unseen
for 90 days (pinned and purchased records stay forever). Titles, artists and prices come straight from the store;
release dates are only known where a store exposes one (Earache, Deathwish, Juno and Crash Records do), otherwise we
show when the pre-order was listed.

Juno is not Shopify: it is read from its public pre-order listing pages (metal, rock, punk…), politely — paced by the
Crawl-delay in its robots.txt, only pages robots.txt allows, and at most once a day. Since late Oct 2026 Juno puts a
Cloudflare browser challenge in front of every page, so it gets no requests at all until COOL_OFF ends, then one
robots.txt a week (quietly, after the first report) until it lets us in again.

Every store type honours robots.txt (cached for 7 days; a refused robots.txt = leave the site alone), any fresh
robots.txt read waits at least 10 s before touching the store, Shopify stores are spaced 15 s apart and fetched via a
stateless Playwright Chromium context (Shopify's Cloudflare edge 429-throttles non-browser HTTP clients on `.atom` even
when robots.txt allows it), the whole widget runs once daily overnight (`04:30`), and a store that answers 403/429 or a
browser challenge rests for 1, 2, 4… days (at most a week, never less than its Retry-After) in widget_settings `_vinyl_rest`.

Wix stores (Nesi Media) have no catalogue feed, so the whole shop is watched instead of a pre-order list: the product
sitemap (one request) names every product page; only pages whose address starts with an artist you follow are read,
slowly, and each page's standard schema.org product data gives the title, price, stock and artwork.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import unquote, urljoin, urlparse
from urllib.robotparser import RobotFileParser
from uuid import uuid4

import httpx
from bs4 import BeautifulSoup

from .. import __version__, config, content, db
from ..schemas import http_url
from .base import Widget

log = logging.getLogger("hub.vinyl")
net_log = logging.getLogger("hub.net")

DEFAULT_SHOPS = [   # checked against the live stores; order = priority when the same record is on several
    {"id": "earache", "name": "Earache", "url": "https://earache.com", "collection": "pre-orders", "enabled": True},               # GBP
    {"id": "nuclear-blast", "name": "Nuclear Blast", "url": "https://www.nuclearblast.com", "collection": "pre-order", "enabled": True},   # EUR
    {"id": "century-media", "name": "Century Media", "url": "https://centurymedia.store", "collection": "pre-orders", "enabled": True},
    {"id": "relapse", "name": "Relapse", "url": "https://relapse.com", "collection": "pre-orders", "enabled": True},
    {"id": "deathwish", "name": "Deathwish", "url": "https://www.deathwishinc.com", "collection": "pre-order", "enabled": True},
    {"id": "crash-records", "name": "Crash Records", "url": "https://www.crashrecords.co.uk", "collection": "music-pre-orders", "enabled": True},   # GBP; general record shop (not metal-specific), by far the biggest catalogue here
    {"id": "juno", "name": "Juno", "url": "https://www.juno.co.uk", "kind": "juno", "collection": "metal,rock,punk-hardcore", "enabled": True},   # GBP; HTML listing, not Shopify. Behind a Cloudflare browser challenge since late Oct 2026: see COOL_OFF
    {"id": "nesi-media", "name": "Nesi Media", "url": "https://www.nesimedia.com", "kind": "wix", "collection": "", "enabled": True},   # HKD; Hong Kong label (licensed variants); Wix, whole shop — not just pre-orders
    {"id": "metal-injection", "name": "Metal Injection", "url": "https://store.metalinjection.net", "collection": "preorders", "enabled": True},   # USD; US shop with its own exclusive pressings, reasonable international shipping
    {"id": "backstage-rock-shop", "name": "Backstage Rock Shop", "url": "https://www.backstagerockshop.com", "collection": "children-of-bodom", "enabled": True},   # EUR; Finnish official band store (Shopify; artist in vendor)
    {"id": "svart-records", "name": "Svart Records", "url": "https://www.svartrecords.com", "kind": "svart", "collection": "", "enabled": True},   # EUR; Finnish label/store (EU shop, not AWS-WAF Ochre)
    {"id": "plastic-head", "name": "Plastic Head", "url": "https://www.plastichead.com", "kind": "plastichead", "collection": "", "enabled": True},   # GBP; UK metal specialist pre-orders
    {"id": "nuclear-blast-us", "name": "Nuclear Blast (US)", "url": "https://shop.nuclearblast.com", "collection": "pre-order", "enabled": False},   # mostly the EU catalogue again
]
JUNO_EVERY_HOURS = 24            # a full Juno pass is ~100 polite page requests, so it runs at most this often
JUNO_MAX_PAGES = 60              # per section (50 records a page)
IMAGE_HOSTS = {"cdn.shopify.com", "imagescdn.juno.co.uk", "static.wixstatic.com", "www.svartrecords.com", "www.plastichead.com"}      # artwork is only ever loaded from these (the page's CSP allows just them)
SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€", "CAD": "CA$", "AUD": "A$", "HKD": "HK$"}
VINYL_RE = re.compile(r'vinyl|\bLPs?\b|\b\dx?LP\b|\b12"|\b10"|\b7"|picture ?disc', re.I)
NOT_MUSIC_RE = re.compile(r"\b(?:t-?shirts?|hoodies?|sweatshirts?|longsleeves?|jackets?|posters?|patch(?:es)?|flags?|slipmats?|beanies?|caps?|totes?|mugs?|pins?|stickers?|puzzles?|books?|blankets?|dresses|shorts|socks)\b", re.I)
PREORDER_RE = re.compile(r"pre-?orders?", re.I)
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")   # a full release date, as opposed to a partial/placeholder one — only these get a countdown
GENERIC_TAGS = {"vinyl", "lp", "cd", "music", "media", "metal", "rock", "punk", "hardcore", "new", "limited", "preorder", "colored", "coloured", "men", "women", "apparel", "merch"}
SPLITTERS = re.compile(r"\s+(?:/|&|\+|x|and|feat\.?|ft\.?|vs\.?)\s+", re.I)


def key(name: str) -> str:
    """Comparison key for artist names: case/punctuation-insensitive, ignoring 'The' whichever end it's on
    ('The Farm' and, as Crash Records styles it, 'Farm (The)' must compare equal)."""
    return content.norm(re.sub(r"^the\s+|\s*\(the\)\s*$", "", name.strip(), flags=re.I))


PREORDER_SUFFIX = re.compile(r"[\s*]*(?:[-–—]\s*)?[\(\[]?\s*pre[\s-]?orders?\s*[\)\]]?[\s*]*$", re.I)
FORMAT_WORD = re.compile(r"\b(?:Vinyl|LP|\d*x?12\"|Gatefold|Digipak|Picture|Colou?red|Transparent|Translucent|Clear|Black|White|Red|Blue|Green|Purple|Yellow|Orange|Pink|Silver|Gold|Grey|Gray)\b")
EDITION_CUT = re.compile(r"\s+(?:Ltd\.?|Limited|Indie Exclusive|Exclusive|Digipak|Gatefold|Box ?set|Boxset|Picture)\b", re.I)


def split_top_level(text: str) -> list[str]:
    """Split on ' - ' (or en/em dash), but never inside parentheses — so a year range like '(1986 - 1988)' or an
    exclusive-edition note like '(National Album Day 2026 UK Exclusive)' stays whole instead of being cut apart."""
    parts, depth, last, i = [], 0, 0, 0
    while i < len(text):
        c = text[i]
        if c in "([":
            depth += 1
        elif c in ")]":
            depth = max(0, depth - 1)
        elif depth == 0 and text[i:i + 3] in (" - ", " – ", " — "):
            parts.append(text[last:i])
            last = i = i + 3
            continue
        i += 1
    parts.append(text[last:])
    return parts


def parse_title(title: str) -> tuple[str, str]:
    """('Artist', 'Album') from the styles these stores use: `Artist - Album - Format`, `Artist "Album" Format`, `Artist`."""
    t = re.sub(r"\s{2,}", " ", PREORDER_SUFFIX.sub("", title.strip()))
    quoted = re.search(r'\s["“]([^"”]+)(["”]|$)', t)
    dash = re.search(r"\s[-–—]\s", t)
    if quoted and (not dash or quoted.start() < dash.start()):
        album = quoted.group(1).strip()
        if not quoted.group(2):                                    # an unclosed quote (a typo some stores have): the album is
            if ")" in album:                                       # up to its closing parenthesis, else up to the first format/colour word
                album = album[:album.rindex(")") + 1]
            elif (m := FORMAT_WORD.search(album, 1)):
                album = album[:m.start()].strip()
        return t[:quoted.start()].strip(), album
    if dash:
        parts = split_top_level(t)
        return parts[0].strip(), (parts[1].strip() if len(parts) > 1 else "")
    return t, ""


def cut_edition(album: str) -> str:
    """Drop trailing 'Ltd. <colour>' style text, unless it sits inside parentheses ('Turbo (Ltd. 40th Anniversary)')."""
    m = EDITION_CUT.search(album)
    if m and album[:m.start()].count("(") <= album[:m.start()].count(")"):
        return album[:m.start()].strip(" -–—:,")
    return album.strip()


def _words(text: str) -> list[str]:
    return [w for w in re.split(r"\s+", text.strip()) if w]


def _common(a: list[str], b: list[str]) -> int:
    n = 0
    for x, y in zip(a, b):
        if content.norm(x) != content.norm(y):
            break
        n += 1
    return n


def _balanced_parens(text: str) -> bool:
    return text.count("(") == text.count(")")


def _digit_led(word: str) -> bool:
    return bool(re.match(r"\(?\d", word))


def cluster_albums(albums: list[str]) -> dict[str, str]:
    """Group one artist's album strings that are really one album with different edition/colour text after it
    ('Cursum Perficio Ltd. Cream White…', 'Cursum Perficio Transparent Magenta' -> 'Cursum Perficio').
    Two strings share an album if they begin with the same 2+ words, or one is a whole-word start of the other —
    unless what comes right after is a number ('(Volume 3: …' vs '(Volume 2: …', 'Vol. 1' vs 'Vol. 3'), which means
    different volumes, not a colour variant of the same one."""
    uniq = list(dict.fromkeys(albums))
    parent = {a: a for a in uniq}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    ws = {a: _words(a) for a in uniq}
    for i, a in enumerate(uniq):
        for b in uniq[i + 1:]:
            c = _common(ws[a], ws[b])
            if c < 1 or not _balanced_parens(" ".join(ws[a][:c])) or any(len(ws[x]) > c and _digit_led(ws[x][c]) for x in (a, b)):
                continue
            if c >= 2 or c in (len(ws[a]), len(ws[b])):
                parent[find(a)] = find(b)
    clusters: dict[str, list[str]] = {}
    for a in uniq:
        clusters.setdefault(find(a), []).append(a)
    out: dict[str, str] = {}
    for members in clusters.values():
        if len(members) == 1:
            core = cut_edition(members[0])
        else:
            shared = min(_common(ws[members[0]], ws[m]) for m in members[1:])
            while shared > 1 and not _balanced_parens(" ".join(ws[members[0]][:shared])):    # a defensive backstop: never show a truncated '(…'
                shared -= 1
            core = cut_edition(" ".join(ws[members[0]][:max(shared, 1)]))
        for m in members:
            out[m] = core or m
    return out


def match_artist(p: dict[str, Any], followed: dict[str, str]) -> str | None:
    """The followed artist this product is by, or None. Matching is by the artist part of the title (whole names only,
    so 'The Ghost Inside' is not 'Ghost'), including split releases ('A / B'); vendor and tags are fallbacks."""
    artist_part = p.get("_artist") or parse_title(p.get("title", ""))[0]
    for cand in [artist_part, *SPLITTERS.split(artist_part)]:
        if (k := key(cand)) and k in followed:
            return followed[k]
    if vendor := str(p.get("vendor") or "").strip():
        for cand in [vendor, *SPLITTERS.split(vendor)]:
            if (k := key(cand)) and k in followed:
                return followed[k]
    tags = p.get("tags") or []
    tags = tags if isinstance(tags, list) else str(tags).split(",")
    for t in tags:
        k = key(t.split(":")[-1])
        if len(k) >= 3 and k not in GENERIC_TAGS and k in followed:
            return followed[k]
    return None


def is_vinyl(p: dict[str, Any]) -> bool:
    tags = p.get("tags") or []
    tags = " ".join(tags) if isinstance(tags, list) else str(tags)
    title, ptype = p.get("title", ""), p.get("product_type") or ""
    if NOT_MUSIC_RE.search(ptype) or (NOT_MUSIC_RE.search(title) and not VINYL_RE.search(title)):
        return False                                     # a T-shirt, poster, patch… (a record *with* a poster in the title still counts)
    return bool(VINYL_RE.search(f"{title} {ptype} {tags}"))


def has_preorder_flag(p: dict[str, Any]) -> bool:
    tags = p.get("tags") or []
    tags = " ".join(tags) if isinstance(tags, list) else str(tags)
    return bool(PREORDER_RE.search(f"{p.get('title', '')} {p.get('product_type', '')} {tags}"))


def _plausible(y: int, m: int, d: int, today: date) -> str | None:
    try:
        when = date(y, m, d)
    except ValueError:
        return None
    return when.isoformat() if today - timedelta(days=30) <= when <= today + timedelta(days=800) else None


FULL_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november", "december"], 1)}
BODY_DATE_RE = re.compile(r"Releas(?:e\s*Date|ed)\b[:\s]*(?:[A-Za-z]+\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]+)\s+(\d{4})", re.I)
BODY_DATE_MDY_RE = re.compile(r"Releas(?:e\s*Date|ed)\b[:\s]*(?:[A-Za-z]+,?\s+)?([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})", re.I)
TAG_TEXT = re.compile(r"<[^>]+>")


def release_date(p: dict[str, Any], today: date) -> str | None:
    """Only where a store exposes one: Earache puts it in the product type (2026-11-13B) or description
    ("Release Date: December 4, 2026"), Deathwish in a meta-MM-DD-YY tag, Juno on the listing, and Crash Records in
    the product description ("Release Date Friday 4th December 2026")."""
    if p.get("_date"):
        return p["_date"]
    if m := re.match(r"^(20\d\d)-(\d\d)-(\d\d)[A-Za-z]?$", (p.get("product_type") or "").strip()):
        return _plausible(int(m.group(1)), int(m.group(2)), int(m.group(3)), today)
    tags = p.get("tags") or []
    for t in (tags if isinstance(tags, list) else str(tags).split(",")):
        if m := re.match(r"^meta-(\d\d)-(\d\d)-(\d\d)$", t.strip(), re.I):
            return _plausible(2000 + int(m.group(3)), int(m.group(1)), int(m.group(2)), today)
    body_text = TAG_TEXT.sub(" ", p.get("body_html") or "")
    if m := BODY_DATE_RE.search(body_text):
        if (month := FULL_MONTHS.get(m.group(2).lower())):
            return _plausible(int(m.group(3)), month, int(m.group(1)), today)
    if m := BODY_DATE_MDY_RE.search(body_text):
        if (month := FULL_MONTHS.get(m.group(1).lower())):
            return _plausible(int(m.group(3)), month, int(m.group(2)), today)
    return None


NOT_VINYL_VARIANT_RE = re.compile(r"\b\d*CDs?\b|\bcassette\b|\btapes?\b|\bdigital\b|\bdownloads?\b|\bblu-?ray\b|\bdvds?\b|\bbooks?\b", re.I)


def vinyl_variants(p: dict[str, Any]) -> list[dict[str, Any]]:
    """This product's own variants that are vinyl — not, say, the CD or cassette edition sold as another option on the
    same product page (common on general record shops like Crash Records: one product, a 'Format' option with both a
    Vinyl LP and a CD choice, at different prices). Falls back to every variant when none of their names say anything —
    the product as a whole already passed is_vinyl()."""
    variants = p.get("variants") or []
    named = [v for v in variants if v.get("title") and v["title"] != "Default Title"]
    if not named:
        return variants
    vinyl = [v for v in named if not NOT_VINYL_VARIANT_RE.search(v["title"])]
    return vinyl or variants


def _price(p: dict[str, Any]) -> float | None:
    prices = []
    for v in vinyl_variants(p):
        try:
            prices.append(float(v["price"]))
        except (KeyError, TypeError, ValueError):
            pass
    return min(prices) if prices else None


def safe_image(url: Any) -> str:
    """Artwork we're willing to show: https, from a host the page's CSP allows. Anything else is dropped."""
    u = urlparse(url) if isinstance(url, str) else None
    return url if u and u.scheme == "https" and u.hostname in IMAGE_HOSTS else ""


def format_label(text: str) -> str:
    """A short format name ('LP', '2×LP', '7"', 'Picture disc') from a product's title/format text."""
    if re.search(r"\bpicture ?disc\b", text, re.I):
        return "Picture disc"
    if re.search(r"\bbox ?set\b", text, re.I):
        return "Box set"
    if m := re.search(r"\b(\d)\s?x\s?(?:LP|12\")", text, re.I):
        return f"{m.group(1)}×LP"
    if re.search(r"\b(?:double|2)\s?LP\b", text, re.I):
        return "2×LP"
    if m := re.search(r"\b(7|10|12)\"", text):
        return f'{m.group(1)}"'
    return "LP" if re.search(r"\bLP\b", text) else "Vinyl"


def edition_of(title: str) -> str:
    """What is left of a product title once its own artist and album (as this title literally spells them — not the
    followed artist's name, which a store can style differently: Crash Records writes 'Sensational Alex Harvey Band
    (The)') are taken out: 'Ltd. Cream White Vinyl LP'."""
    t = re.sub(r"\s{2,}", " ", PREORDER_SUFFIX.sub("", title).strip())   # the same normalisation parse_title applies, or its pieces won't line up for removal
    for part in parse_title(title):
        if part:
            t = re.sub(re.escape(part), "", t, count=1, flags=re.I)
    t = re.sub(r'["“”]', "", t)
    return re.sub(r"^[\s\-–—:,/]+|[\s\-–—:,/]+$", "", t)[:80]


def product_url(shop: dict[str, Any], p: dict[str, Any]) -> str:
    return p.get("_url") or f"{shop['url'].rstrip('/')}/products/{p['handle']}"


def _split_comma_edition(title: str) -> tuple[str, str]:
    """Split 'Album Title, Black 2LP Vinyl' into ('Album Title', 'Black 2LP Vinyl') when the tail is a vinyl/edition note."""
    t = title.strip()
    if ", " in t:
        head, tail = t.rsplit(", ", 1)
        if head.strip() and (VINYL_RE.search(tail) or FORMAT_WORD.search(tail) or EDITION_CUT.search(" " + tail)):
            return head.strip(), tail.strip()
    return t, ""


def build_items(products: list[dict[str, Any]], shop: dict[str, Any], followed: dict[str, str], *, currency: str, today: date) -> list[dict[str, Any]]:
    """Store products -> one item per (artist, album): vinyl only, on pre-order, by someone you follow, still available."""
    # a pre-order collection means everything in it is a pre-order; Juno/Svart/Plastic Head read pre-order pages;
    # a Wix shop is watched whole (anything by a followed artist that's for sale, in stock or on pre-order)
    need_flag = (shop.get("kind") or "shopify") == "shopify" and not shop.get("collection")
    matched: list[tuple[str, str, dict[str, Any]]] = []
    for p in products:
        if not is_vinyl(p) or (need_flag and not has_preorder_flag(p)):
            continue
        if p.get("variants") and not any(v.get("available", True) for v in vinyl_variants(p)):
            continue                                     # sold out — of the vinyl edition specifically; a CD reprint being in stock doesn't count
        artist = match_artist(p, followed)
        if artist:
            raw_title = p.get("_album")
            if not raw_title:
                parsed_artist, parsed_album = parse_title(p["title"])
                if parsed_album and any(key(c) == key(artist) for c in [parsed_artist, *SPLITTERS.split(parsed_artist)]):
                    raw_title = parsed_album
                else:
                    raw_title, comma_ed = _split_comma_edition(PREORDER_SUFFIX.sub("", p["title"]))
                    if comma_ed and not p.get("_edition"):
                        p = {**p, "_edition": comma_ed}
            matched.append((artist, raw_title or PREORDER_SUFFIX.sub("", p["title"]), p))

    cores: dict[str, dict[str, str]] = {}
    for artist in {a for a, _, _ in matched}:
        cores[artist] = cluster_albums([alb for a, alb, _ in matched if a == artist])

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for artist, raw, p in matched:
        title = cores[artist][raw]
        g = groups.setdefault((content.norm(artist), content.norm(title)), {"artist": artist, "title": title, "products": []})
        g["products"].append(p)

    sym = SYMBOLS.get(currency, "")
    money = lambda x: f"{sym}{x:.2f}" if x is not None else ""
    items = []
    for (ak, tk), g in groups.items():
        ps = sorted(g["products"], key=lambda p: p.get("published_at") or "")
        prices = [x for x in map(_price, ps) if x is not None]
        price_text = money(min(prices)) if prices else ""
        dates = [d for d in (release_date(p, today) for p in ps) if d]
        n = len(ps)
        fmt = format_label(ps[0].get("title", ""))
        if fmt == "Vinyl":                              # the title didn't say: fall back to the store's own format field (Juno)…
            fmt = format_label(ps[0].get("product_type") or "")
        if fmt == "Vinyl":                              # …or its tags (Crash Records puts the format there, e.g. "LP (Album)")
            t = ps[0].get("tags") or []
            fmt = format_label(" ".join(t) if isinstance(t, list) else str(t))
        stock = ps[0].get("_stock") or ""               # only whole-shop stores say: "in stock" / "pre-order"
        subtitle = " · ".join(x for x in (fmt, f"{n} variants" if n > 1 else "", f"from {price_text}" if n > 1 and price_text else price_text, stock, shop["name"]) if x)
        vendor = str(ps[0].get("_label") or ps[0].get("vendor") or "").strip()
        editions = [{"name": edition_of(p.get("title", "")) or p.get("_edition") or "Standard", "price": money(_price(p)), "url": product_url(shop, p)}
                    for p in ps[:8]]
        items.append({"external_id": f"{shop['id']}:{ak}:{tk}"[:200], "artist": g["artist"], "title": g["title"], "subtitle": subtitle,
                      "url": product_url(shop, ps[0]), "date": min(dates) if dates else None,
                      "meta": {"listed": (ps[0].get("published_at") or "")[:10], "variants": n, "price": price_text, "shop": shop["name"], "format": fmt,
                               "label": "" if content.norm(shop["name"]) in content.norm(vendor) or key(vendor) == key(g["artist"]) else vendor[:60],   # a store's own name isn't the record label; 'key' so 'Farm (The)' still matches 'The Farm'
                               "image": next((img for img in (safe_image(((p.get("images") or [{}])[0]).get("src")) for p in ps) if img), ""),
                               "editions": editions if n > 1 or editions[0]["name"] != "Standard" else []}})
    return items


# ---- Juno (HTML listing pages) ---------------------------------------------------------------------------------------

MONTHS = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}
JUNO_DATE_RE = re.compile(r"(\d{1,2})\s+([A-Z][a-z]{2})\s+(\d{2})\b")
JUNO_PRICE_RE = re.compile(r"([£$€])\s?(\d+(?:\.\d\d)?)")
JUNO_SECTION_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
USER_AGENT = f"Citadel/{__version__} ({config.CONTACT})"


def juno_date(text: str) -> str | None:
    """'25 Sep 26' -> '2026-09-25'."""
    m = JUNO_DATE_RE.search(text or "")
    if not m or m.group(2) not in MONTHS:
        return None
    try:
        return date(2000 + int(m.group(3)), MONTHS[m.group(2)], int(m.group(1))).isoformat()
    except ValueError:
        return None


def parse_juno_page(html: str, section: str, page: int = 1) -> tuple[list[dict[str, Any]], int]:
    """One Juno listing page -> (products in the shape build_items expects, the last page number). Records without a price
    (sold out) are skipped."""
    soup = BeautifulSoup(html, "lxml")
    last = page
    for a in soup.select(f'a[href*="/{section}/preorders/"]'):
        if m := re.search(rf"/{re.escape(section)}/preorders/(\d+)/", a.get("href", "")):
            last = max(last, int(m.group(1)))
    out = []
    for el in soup.select("div.dv-item"):
        artist_a = el.select_one('.pl-info strong a[href^="/artists/"]')
        title_a = el.select_one('.pl-info a.text-md[href^="/products/"]')
        price_el = el.select_one(".pl-big-price .price_lrg")
        price = JUNO_PRICE_RE.search(price_el.get_text(" ", strip=True)) if price_el else None
        if not (artist_a and title_a and price):
            continue
        fmt_el = title_a.find_next_sibling("span", class_="text-primary")
        fmt = re.sub(r"^\((.*?)\)?$", r"\1", fmt_el.get_text(" ", strip=True)) if fmt_el else ""
        label_a = el.select_one('.pl-info a[href^="/labels/"]')
        text = el.select_one(".dvi-info").get_text(" ", strip=True) if el.select_one(".dvi-info") else ""
        est = el.select_one(".pl-big-price em")
        img = el.select_one(".dvi-img img")
        href = title_a["href"]
        out.append({"id": el.get("id") or href, "_artist": artist_a.get_text(strip=True), "_album": title_a.get_text(strip=True), "_edition": fmt or "Vinyl",
                    "title": f"{artist_a.get_text(strip=True)} - {title_a.get_text(strip=True)}", "product_type": fmt, "tags": [], "_label": label_a.get_text(strip=True) if label_a else "",
                    "variants": [{"price": price.group(2), "available": True}], "_currency": {"£": "GBP", "$": "USD", "€": "EUR"}[price.group(1)],
                    "_date": juno_date(est.get_text(" ", strip=True) if est else "") or juno_date(text),
                    "_url": f"https://www.juno.co.uk{href}", "images": [{"src": img["src"]}] if img and img.get("src") else []})
    return out, last


async def fetch_juno(client: httpx.AsyncClient, shop: dict[str, Any], *, max_pages: int = JUNO_MAX_PAGES, sleep=None) -> list[dict[str, Any]]:
    """Walk Juno's pre-order listing for each chosen section. Obeys robots.txt: only pages it allows, spaced by its Crawl-delay."""
    base = shop["url"].rstrip("/")
    robots, _ = await read_robots(client, base)
    delay = max(float(robots.crawl_delay(USER_AGENT) or 0), 2.0)
    seen: dict[str, dict[str, Any]] = {}
    first = True
    for section in [x.strip() for x in shop.get("collection", "").split(",") if x.strip()]:
        page = last = 1
        while page <= min(last, max_pages):
            url = f"{base}/{section}/preorders/" + (f"{page}/" if page > 1 else "")
            if not robots.can_fetch(USER_AGENT, url):
                raise RuntimeError(f"robots.txt doesn't allow {url}")
            if not first:
                await (sleep or asyncio.sleep)(delay)
            first = False
            r = await client.get(url)
            r.raise_for_status()
            found, last = parse_juno_page(r.text, section, page)
            if not found and page == 1:
                # A pre-order listing with no records at all means the page changed, not that Juno has nothing: say so
                # rather than quietly treating it as "everything sold out" (which would wipe the stored pre-orders).
                raise RuntimeError(f"Juno's {section} pre-order page had no readable records — has its layout changed?")
            for prod in found:
                seen.setdefault(prod["id"], prod)
            if not found:
                break
            page += 1
    return list(seen.values())


# ---- Wix (whole shop, from the product sitemap) ---------------------------------------------------------------------------

WIX_MAX_PAGES = 100             # product pages read per pass, at most (newest first)
SITEMAP_URL_RE = re.compile(r"<url>\s*<loc>([^<]+)</loc>(?:\s*<lastmod>([^<]+)</lastmod>)?", re.S)
LD_JSON_RE = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
FOR_SALE = ("InStock", "PreOrder", "PreSale", "LimitedAvailability", "OnlineOnly")
INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")      # e.g. the left-to-right mark in "Children Of Bodom \u200e- Hatebreeder"
# Nesi titles run the edition straight on from the album: "Will To Power Golden Vinyl LP", "Ategnatos Splatter Vinyl 2LP
# China Version". Cut at the first edition word; a colour/effect/version word only counts when a format word follows it
# later, so an album like "White Pony" (in "White Pony White Vinyl") keeps its name.
WIX_EDITION = re.compile(r"\s+(?:(?:Ltd|Limited)\b|\d*x?LP\b|\d+\"|Vinyl\b|(?:Golden|Gold|Silver|Splatter|Swirl|Smok(?:e|ing|y)|Floating|Liquid|Sand|Clear|"
                         r"Transparent|Colou?r(?:ed)?|Picture|Marble|Black|White|Red|Blue|Green|Purple|Yellow|Orange|Pink|Grey|Gray|"
                         r"Swedish|English|China|Chinese|Japan(?:ese)?)\b(?=.*\b(?:Vinyl|LP|Version)\b))", re.I)


def wix_album(album: str) -> str:
    for m in WIX_EDITION.finditer(album):
        if album[:m.start()].strip():
            return album[:m.start()].strip(" -–—:,/")
    return album.strip()


def slug_of(name: str) -> str:
    """How a shop turns a name into the start of a product address: 'At the Gates' -> 'at-the-gates', 'Bæst' -> 'bæst'."""
    return re.sub(r"[^\w]+", "-", name.lower()).strip("-")


def wix_candidates(sitemap: str, followed: dict[str, str]) -> list[tuple[str, str]]:
    """(product page, last changed) for every product whose address starts with a followed artist's name, newest first.
    Only a first cut: the real title decides (see match_artist), so 'ghost-bath-…' is read but never counted as Ghost."""
    prefixes = set()
    for name in followed.values():
        s = slug_of(name)
        prefixes |= {s, re.sub(r"^the-", "", s)}          # 'The X' is often filed as 'X'
    prefixes.discard("")
    out = []
    for loc, lastmod in SITEMAP_URL_RE.findall(sitemap):
        loc = html.unescape(loc.strip())
        slug = re.sub(r"^(?:copy-of-)+", "", unquote(loc.rstrip("/").rsplit("/", 1)[-1]).lower())   # Wix names duplicated products 'Copy of …'
        if any(slug == p or slug.startswith(p + "-") for p in prefixes):
            out.append((loc, (lastmod or "").strip()))
    return sorted(out, key=lambda x: x[1], reverse=True)


def parse_wix_product(page: str, url: str, lastmod: str = "") -> dict[str, Any] | None:
    """A product page's schema.org Product data -> a product in the shape build_items expects. None if there isn't one."""
    for m in LD_JSON_RE.finditer(page):
        try:
            data = json.loads(m.group(1))
        except ValueError:
            continue
        for d in data if isinstance(data, list) else [data]:
            if not isinstance(d, dict) or d.get("@type") != "Product" or not d.get("name"):
                continue
            offer = d.get("offers") or {}
            offer = (offer[0] if offer else {}) if isinstance(offer, list) else offer
            images = d.get("image") or []
            first = (images[0] if isinstance(images, list) and images else images) or {}
            img = first.get("contentUrl") if isinstance(first, dict) else first
            desc = html.unescape(str(d.get("description") or ""))
            brand = d.get("brand") or {}
            title = re.sub(r"\s+", " ", INVISIBLE.sub("", html.unescape(d["name"]))).strip()
            return {"id": url, "title": title, "_album": wix_album(parse_title(title)[1]), "product_type": "", "tags": [],
                    "_label": brand.get("name", "") if isinstance(brand, dict) else str(brand),
                    "variants": [{"price": str(offer.get("price") or ""), "available": str(offer.get("availability") or "").rsplit("/", 1)[-1] in FOR_SALE}],
                    "_currency": str(offer.get("priceCurrency") or ""), "_url": url, "images": [{"src": img}] if isinstance(img, str) else [],
                    "body_html": desc, "published_at": lastmod,
                    "_stock": "pre-order" if PREORDER_RE.search(f"{title} {desc}") else "in stock"}
    return None


async def fetch_wix(client: httpx.AsyncClient, shop: dict[str, Any], followed: dict[str, str], *, max_pages: int = WIX_MAX_PAGES, sleep=None) -> list[dict[str, Any]]:
    """Read the product sitemap, then (slowly, as robots.txt allows) the product pages of followed artists."""
    base = shop["url"].rstrip("/")
    robots, _ = await read_robots(client, base)
    delay = max(float(robots.crawl_delay(USER_AGENT) or 0), 2.0)
    sitemap_url = f"{base}/store-products-sitemap.xml"
    if not robots.can_fetch(USER_AGENT, sitemap_url):
        raise RuntimeError(f"robots.txt doesn't allow {sitemap_url}")
    r = await client.get(sitemap_url)
    r.raise_for_status()
    if not SITEMAP_URL_RE.search(r.text):
        # an empty product sitemap means the shop changed, not that it sells nothing: don't wipe what was found before
        raise RuntimeError(f"{shop['name']}'s product sitemap had no products — has the shop moved?")
    wanted = wix_candidates(r.text, followed)
    if len(wanted) > max_pages:
        log.warning("%s: %d product pages match followed artists; reading the newest %d", shop["name"], len(wanted), max_pages)
    out = []
    for url, lastmod in wanted[:max_pages]:
        if not robots.can_fetch(USER_AGENT, url):
            continue
        await (sleep or asyncio.sleep)(delay)
        page = await client.get(url)
        if page.status_code in (404, 410):
            continue                                   # the sitemap can lag a deleted product
        page.raise_for_status()
        if p := parse_wix_product(page.text, url, lastmod):
            out.append(p)
    return out


# ---- Svart Records (EU storefront HTML) ------------------------------------------------------------------------------

SVART_EVERY_HOURS = 24
SVART_DATE_RE = re.compile(r"release\s+date\s+([A-Za-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", re.I)
SVART_PRICE_RE = re.compile(r"(\d+)[,.](\d{2})\s*€")
SVART_NON_VINYL_RE = re.compile(r"\b(?:cd|cassette|tape|dvd|blu-?ray)\b", re.I)
SVART_NON_VINYL_HREF_RE = re.compile(r"-(?:cd|mc|cassette|dvd|shirt|t-shirt|hoodie|book)/", re.I)


def svart_date(text: str, today: date) -> str | None:
    """'Pre-order item - release date April 2, 2027' or '… March 25' -> ISO date."""
    m = SVART_DATE_RE.search(text or "")
    if not m or not (month := FULL_MONTHS.get(m.group(1).lower())):
        return None
    day = int(m.group(2))
    if m.group(3):
        return _plausible(int(m.group(3)), month, day, today)
    try:
        candidate = date(today.year, month, day)
    except ValueError:
        return None
    year = today.year if candidate >= today - timedelta(days=14) else today.year + 1
    return _plausible(year, month, day, today)


def parse_svart_page(html_text: str, today: date) -> tuple[list[dict[str, Any]], int]:
    """Svart /en/ storefront HTML -> (pre-order vinyl products, total cards seen)."""
    soup = BeautifulSoup(html_text, "lxml")
    cards = soup.select("div.product_container_inner")
    out = []
    for card in cards:
        a = card.select_one('a[href*="/product/"]')
        fmt_el = card.select_one("p.product_container_format")
        name_el = card.select_one("p.product_container_name")
        price_el = card.select_one(".price")
        if not (a and fmt_el and name_el and price_el):
            continue
        fmt_lines = [ln.strip() for ln in fmt_el.get_text("\n", strip=True).splitlines() if ln.strip()]
        fmt_text = " ".join(fmt_lines)
        if "pre-order" not in fmt_text.lower():
            continue
        href = (a.get("href") or "").strip()
        name = re.sub(r"\s+", " ", name_el.get_text(" ", strip=True)).strip()
        if NOT_MUSIC_RE.search(name) or SVART_NON_VINYL_HREF_RE.search(href):
            continue
        if SVART_NON_VINYL_RE.search(name) and not VINYL_RE.search(name):
            continue
        price = SVART_PRICE_RE.search(price_el.get_text(" ", strip=True))
        if not price:
            continue
        parsed_artist, parsed_album = parse_title(name)
        artist = fmt_lines[0] if fmt_lines else parsed_artist
        album = parsed_album if (parsed_album and key(parsed_artist) == key(artist)) else name
        img_el = card.select_one(".product_container_image img")
        raw_img = ((img_el.get("data-src") or img_el.get("src") or "").strip()) if img_el else ""
        img = "" if (not raw_img or "kuvatulossa" in raw_img) else urljoin("https://www.svartrecords.com", raw_img)
        full_url = urljoin("https://www.svartrecords.com", href)
        out.append({
            "id": full_url, "_artist": artist, "_album": album, "_edition": "Vinyl",
            "title": name, "product_type": "Vinyl", "tags": [], "_label": "Svart Records",
            "variants": [{"price": f"{price.group(1)}.{price.group(2)}", "available": True}],
            "_currency": "EUR", "_date": svart_date(fmt_text, today), "_url": full_url,
            "images": [{"src": img}] if img else [],
        })
    return out, len(cards)


async def fetch_svart(client: httpx.AsyncClient, shop: dict[str, Any], *, today: date) -> list[dict[str, Any]]:
    """Read Svart's English storefront once, obeying robots.txt."""
    base = shop["url"].rstrip("/")
    robots, _ = await read_robots(client, base)
    url = f"{base}/en/"
    if not robots.can_fetch(USER_AGENT, url):
        raise Blocked(f"robots.txt doesn't allow {url}")
    resp = await client.get(url)
    resp.raise_for_status()
    products, total = parse_svart_page(resp.text, today)
    if total == 0:
        raise RuntimeError("Svart Records' page had no readable records — has its layout changed?")
    return products


# ---- Plastic Head (ASP.NET pre-order listing) ------------------------------------------------------------------------

PLASTICHEAD_EVERY_HOURS = 24
PLASTICHEAD_MAX_PAGES = 3
PLASTICHEAD_DELAY = 2.0


def parse_plastichead_page(html_text: str) -> tuple[list[dict[str, Any]], int]:
    """One Plastic Head /music/pre-orders page -> (products in build_items shape, total pages)."""
    soup = BeautifulSoup(html_text, "lxml")
    total_el = soup.select_one("#ctl00_ContentPlaceHolder1_lblTotalPages")
    try:
        total_pages = max(1, int(total_el.get_text(strip=True))) if total_el else 1
    except ValueError:
        total_pages = 1
    out = []
    for item in soup.select("div.cat-item"):
        art_el = item.select_one(".artist")
        ttl_el = item.select_one(".title")
        fmt_el = item.select_one(".format")
        lbl_el = item.select_one(".supplier")
        prc_el = item.select_one(".price .amount")
        lnk_el = item.select_one(".cat-link a[href]") or item.select_one("a[href]")
        if not (art_el and ttl_el and prc_el and lnk_el):
            continue
        artist = re.sub(r"\s+", " ", art_el.get_text(" ", strip=True)).strip()
        album = re.sub(r"\s+", " ", ttl_el.get_text(" ", strip=True)).strip()
        price = JUNO_PRICE_RE.search(prc_el.get_text(" ", strip=True))
        if not (artist and album and price):
            continue
        fmt = re.sub(r"\s+", " ", fmt_el.get_text(" ", strip=True)).strip() if fmt_el else ""
        label = re.sub(r"\s+", " ", lbl_el.get_text(" ", strip=True)).strip(" ()") if lbl_el else ""
        href = (lnk_el.get("href") or "").strip()
        full_url = urljoin("https://www.plastichead.com", href)
        img_el = item.select_one(".cat-image img[src]")
        raw_img = (img_el.get("src") or "").strip() if img_el else ""
        img = urljoin("https://www.plastichead.com", raw_img) if raw_img else ""
        out.append({
            "id": full_url, "_artist": artist, "_album": album, "_edition": fmt or "Vinyl",
            "title": f"{artist} - {album}", "product_type": fmt, "tags": [], "_label": label,
            "variants": [{"price": price.group(2), "available": True}],
            "_currency": {"£": "GBP", "$": "USD", "€": "EUR"}[price.group(1)],
            "_url": full_url, "images": [{"src": img}] if img else [],
        })
    return out, total_pages


def _ph_form_data(soup: BeautifulSoup) -> dict[str, str]:
    form = soup.select_one("form") or soup
    data: dict[str, str] = {}
    for el in form.select("input[name], select[name], textarea[name]"):
        t = (el.get("type") or "").lower()
        if t in ("submit", "button", "image", "reset"):
            continue
        if t in ("checkbox", "radio") and not el.has_attr("checked"):
            continue
        if el.name == "select":
            sel = el.select_one("option[selected]") or el.select_one("option")
            data[el["name"]] = sel.get("value", "") if sel else ""
        else:
            data[el["name"]] = el.get("value", "")
    data["ctl00$newsearch"] = "false"
    return data


async def fetch_plastichead(client: httpx.AsyncClient, shop: dict[str, Any], *, max_pages: int = PLASTICHEAD_MAX_PAGES, sleep=None) -> list[dict[str, Any]]:
    """Read Plastic Head's newest pre-orders (LATEST sort, up to `max_pages` pages), politely."""
    base = shop["url"].rstrip("/")
    robots, _ = await read_robots(client, base)
    url = f"{base}/music/pre-orders"
    if not robots.can_fetch(USER_AGENT, url):
        raise Blocked(f"robots.txt doesn't allow {url}")
    delay = max(float(robots.crawl_delay(USER_AGENT) or 0), PLASTICHEAD_DELAY)
    r0 = await client.get(url)
    r0.raise_for_status()
    soup = BeautifulSoup(r0.text, "lxml")
    data = _ph_form_data(soup)
    data["ctl00$ContentPlaceHolder1$DropDownListSort"] = "LATEST"
    data["ctl00$ContentPlaceHolder1$butPage1"] = "1"
    await (sleep or asyncio.sleep)(delay)
    r1 = await client.post(url, data=data, headers={"Referer": url})
    r1.raise_for_status()
    prev_html = r1.text
    found, total_pages = parse_plastichead_page(prev_html)
    if not found:
        raise RuntimeError("Plastic Head's pre-order page had no readable records — has its layout changed?")
    seen: dict[str, dict[str, Any]] = {p["id"]: p for p in found}
    for _page in range(2, min(total_pages, max_pages) + 1):
        soup = BeautifulSoup(prev_html, "lxml")
        data = _ph_form_data(soup)
        data["ctl00$ContentPlaceHolder1$DropDownListSort"] = "LATEST"
        data["ctl00$ContentPlaceHolder1$butNextPageTop"] = "NEXT PAGE"
        await (sleep or asyncio.sleep)(delay)
        rp = await client.post(url, data=data, headers={"Referer": url})
        rp.raise_for_status()
        prev_html = rp.text
        page_items, _ = parse_plastichead_page(prev_html)
        if not page_items:
            break
        for p in page_items:
            seen.setdefault(p["id"], p)
    return list(seen.values())


# ---- politeness shared by every store type --------------------------------------------------------------------------

# From 26 Oct 2026 Shopify's Cloudflare edge began 429-throttling `/products.json` outright (`local_rate_limited`), and
# Juno put a Cloudflare browser challenge in front of everything, robots.txt included. Shopify also sets
# `_shopify_essential` on `/robots.txt` and 429-rejects non-browser clients that echo it back on subsequent requests,
# so we read `/collections/<handle>.atom` statelessly (`client.cookies.clear()`), cache `robots.txt` for a week (with
# a 10 s pause after any fresh read), space Shopify stores 15 s apart across a 12-hour schedule, and rest any store
# that refuses us.
SHOPIFY_STORE_GAP = 15.0
SHOPIFY_EVERY_HOURS = 24
DAILY_SLACK = 3600              # 1 h slack so the daily 04:30 slot never misses a store due to a few seconds of jitter
SHOPIFY_REST_VIA = "atom-browser"
STORE_GAP = 3.0
WIX_EVERY_HOURS = 24
ROBOTS_KEY = "_vinyl_robots"    # widget_settings row caching robots.txt for 7 days
ROBOTS_TTL = 7 * 86400
ROBOTS_GAP = 10.0               # polite pause after a fresh robots.txt read before fetching the store feed
EXPIRED_RELEASE_DAYS = 14
EXPIRED_UNDATED_DAYS = 90
REST_DAYS_MAX = 7               # a store still refusing is asked at most once a week
REFUSED = (403, 429)
REST_KEY = "_vinyl_rest"        # widget_settings row holding which stores are resting
# Stores left completely alone until a date (no requests at all), then asked as any blocked store is: robots.txt once a
# week, quietly, until it answers. Juno: challenged every request from late Oct 2026; Mike is asking them to let Citadel in.
COOL_OFF = {"juno": date(2026, 12, 16)}


class Blocked(RuntimeError):
    """The site turns automated readers away (robots.txt refused, or a browser challenge): leave it alone."""


def _http_diag(resp: httpx.Response | None) -> str:
    """Compact HTTP diagnostics (status, edge headers, short plain-text body) for 403/429 troubleshooting."""
    if resp is None:
        return ""
    parts = [f"status={resp.status_code}"]
    for h in ("server", "retry-after", "cf-mitigated", "cf-ray"):
        if val := resp.headers.get(h):
            parts.append(f"{h}={val}")
    ctype = resp.headers.get("content-type", "")
    if "text/plain" in ctype.lower():
        body = re.sub(r"\s+", " ", (resp.text or "").strip())[:120]
        if body:
            parts.append(f"body={body!r}")
    return " ".join(parts)


async def read_robots(client: httpx.AsyncClient, base: str, *, use_cache: bool = True) -> tuple[RobotFileParser, bool]:
    """(robots, freshly_fetched) for `base`. Cached 7 days; 404 = no rules; refusal/challenge = Blocked; 5xx raises."""
    cache = db.get_settings(ROBOTS_KEY) if use_cache else {}
    if use_cache and isinstance(entry := cache.get(base), dict) and time.time() - entry.get("at", 0) < ROBOTS_TTL:
        robots = RobotFileParser()
        robots.parse((entry.get("text") or "").splitlines())
        return robots, False
    resp = await client.get(f"{base}/robots.txt")
    client.cookies.clear()
    if resp.status_code in (401, *REFUSED) or resp.headers.get("cf-mitigated"):
        log.warning("%s robots.txt refused (%s)", base, _http_diag(resp))
        raise Blocked(f"{base} turns automated readers away (robots.txt answered {resp.status_code}" + (", a browser challenge)" if resp.headers.get("cf-mitigated") else ")"))
    if resp.status_code >= 500:
        resp.raise_for_status()
    text = resp.text[:65536] if resp.status_code == 200 else ""
    robots = RobotFileParser()
    robots.parse(text.splitlines() if text else [])
    if use_cache:
        cache[base] = {"at": int(time.time()), "text": text}
        db.put_settings(ROBOTS_KEY, cache)
    return robots, True


def retry_after(resp: httpx.Response | None) -> int:
    """Seconds a 429/503 asked us to wait (Retry-After as a number; a date or nothing counts as 0)."""
    try:
        return max(0, int((resp.headers.get("retry-after") if resp is not None else "") or 0))
    except ValueError:
        return 0


def reason(exc: Exception) -> str:
    """What went wrong, in words for the sync summary (the store name goes in front)."""
    if isinstance(exc, Blocked):
        return "blocks automated readers"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return {429: "too many requests", 403: "refused"}.get(code, f"HTTP {code}")
    return type(exc).__name__


# ---- Shopify (collection Atom feed) ----------------------------------------------------------------------------------

ATOM_NS = {"a": "http://www.w3.org/2005/Atom", "s": "http://jadedpixel.com/-/spec/shopify"}
ATOM_LIMIT = 25                 # Shopify caps collection .atom feeds at the 25 newest entries
IMG_SRC_RE = re.compile(r'<img\b[^>]*\bsrc=["\']([^"\']+)["\']', re.I)


def shopify_atom_path(shop: dict[str, Any]) -> str:
    coll = (shop.get("collection") or "").strip()
    return f"/collections/{coll or 'all'}.atom"


def parse_shopify_atom(xml_text: str, shop: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Shopify collection Atom feed -> (products in the shape build_items expects, currency)."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid Atom feed from {shop.get('name', 'store')}: {exc}") from exc
    products, currency = [], ""
    for entry in root.findall("a:entry", ATOM_NS):
        title = re.sub(r"\s+", " ", entry.findtext("a:title", "", ATOM_NS) or "").strip()
        link = ""
        for el in entry.findall("a:link", ATOM_NS):
            if el.attrib.get("rel", "alternate") == "alternate" and el.attrib.get("href"):
                link = el.attrib["href"].strip()
                break
        if not link and (first_link := entry.find("a:link", ATOM_NS)) is not None:
            link = (first_link.attrib.get("href") or "").strip()
        handle = urlparse(link).path.rstrip("/").rsplit("/", 1)[-1] if link else ""
        published = (entry.findtext("a:published", "", ATOM_NS) or entry.findtext("a:updated", "", ATOM_NS) or "").strip()
        ptype = (entry.findtext("s:type", "", ATOM_NS) or "").strip()
        vendor = (entry.findtext("s:vendor", "", ATOM_NS) or "").strip()
        tags = [t.text.strip() for t in entry.findall("s:tag", ATOM_NS) if t.text and t.text.strip()]
        summary = entry.findtext("a:summary", "", ATOM_NS) or ""
        img_m = IMG_SRC_RE.search(summary)
        images = [{"src": html.unescape(img_m.group(1))}] if img_m else []
        variants = []
        for v in entry.findall("s:variant", ATOM_NS):
            vtitle = re.sub(r"\s+", " ", v.findtext("a:title", "", ATOM_NS) or "").strip() or "Default Title"
            price_el = v.find("s:price", ATOM_NS)
            vprice = (price_el.text or "").strip() if price_el is not None else ""
            if not currency and price_el is not None:
                currency = (price_el.attrib.get("currency") or "").strip()
            variants.append({"title": vtitle, "price": vprice, "available": True})
        prod: dict[str, Any] = {
            "id": (entry.findtext("a:id", "", ATOM_NS) or link or title).strip(),
            "title": title,
            "handle": handle,
            "product_type": ptype,
            "vendor": vendor,
            "tags": tags,
            "published_at": published,
            "body_html": summary,
            "variants": variants,
            "images": images,
        }
        if link:
            prod["_url"] = link
        products.append(prod)
    return products, currency


class _AtomBrowser:
    """Lazy headless Chromium session shared across one vinyl sync pass for Shopify `.atom` feeds.

    Shopify's Cloudflare edge returns `429 local_rate_limited` to non-browser HTTP clients on `.atom` feeds even after
    days of silence, while a standard browser GET returns 200 OK XML directly. Each store gets a fresh stateless
    context (no cookies carried between stores), and any challenge (`cf-mitigated`) or 403/429 stops immediately.
    """

    def __init__(self, client: httpx.AsyncClient | None = None) -> None:
        self._client = client
        self._pw: Any = None
        self._browser: Any = None

    async def get(self, url: str, *, timeout: float = 30.0) -> httpx.Response:
        if self._browser is None:
            from playwright.async_api import async_playwright
            self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.launch(headless=True)
        ctx = await self._browser.new_context()
        try:
            page = await ctx.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout * 1000))
            if resp is None:
                raise httpx.ConnectError(f"No response for {url}")
            body = await resp.text()
            headers = dict(resp.headers)
            status = resp.status
        finally:
            await ctx.close()
        u = urlparse(url)
        net_log.info("GET %s%s -> %d (browser)", u.hostname or "", u.path or "/", status)
        return httpx.Response(status, headers=headers, text=body, request=httpx.Request("GET", url))

    async def close(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            finally:
                self._browser = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            finally:
                self._pw = None


async def fetch_shopify_atom(client: httpx.AsyncClient, shop: dict[str, Any], *, sleep=None, use_robots_cache: bool = True, browser: Any = None) -> tuple[list[dict[str, Any]], str, bool]:
    """Read a Shopify store's collection Atom feed statelessly, respecting cached robots.txt. Returns (products, currency, complete)."""
    base = shop["url"].rstrip("/")
    path = shopify_atom_path(shop)
    robots, fetched_robots = await read_robots(client, base, use_cache=use_robots_cache)
    if not robots.can_fetch(USER_AGENT, base + path):
        raise Blocked(f"robots.txt doesn't allow {base + path}")
    if fetched_robots:
        delay = max(float(robots.crawl_delay(USER_AGENT) or 0), ROBOTS_GAP)
        await (sleep or asyncio.sleep)(delay)
    client.cookies.clear()
    owned = browser is None
    b = _AtomBrowser(client) if owned else browser
    try:
        resp = await b.get(base + path)
    finally:
        if owned:
            await b.close()
    if resp.headers.get("cf-mitigated"):
        log.warning("%s atom feed challenged (%s)", base, _http_diag(resp))
        raise Blocked(f"{base} turns automated readers away (browser challenge on {path})")
    resp.raise_for_status()
    products, currency = parse_shopify_atom(resp.text, shop)
    return products, currency, len(products) < ATOM_LIMIT


def prune_expired(source: str, today: date, *, released_days: int = EXPIRED_RELEASE_DAYS, undated_days: int = EXPIRED_UNDATED_DAYS) -> int:
    """Drop rolling-feed items that are over (released more than `released_days` ago, or undated and unseen for
    `undated_days` days), while keeping pinned and purchased items forever."""
    rel_cutoff = (today - timedelta(days=released_days)).isoformat()
    seen_cutoff = int(time.time()) - undated_days * 86400
    with db.db() as con:
        return con.execute(
            "DELETE FROM feed_items WHERE kind = 'vinyl' AND source = ? AND status NOT IN ('pinned', 'purchased') "
            "AND ((date IS NOT NULL AND date != '' AND length(date) = 10 AND date < ?) "
            "OR ((date IS NULL OR date = '') AND last_seen < ?))",
            (source, rel_cutoff, seen_cutoff),
        ).rowcount


async def check_shop(url: str, collection: str, kind: str = "shopify") -> dict[str, Any]:
    """For Settings → 'Check this store': is it a store we can read, and what does its pre-order list look like?"""
    shop = {"url": url, "collection": collection or "", "id": "check", "name": "check", "kind": kind}
    async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=60, follow_redirects=True) as client:
        if kind == "wix":                                             # the sitemap alone says how much would be read
            try:
                r = await client.get(f"{url.rstrip('/')}/store-products-sitemap.xml")
                r.raise_for_status()
            except httpx.HTTPError as exc:
                return {"ok": False, "error": f"Couldn't read a Wix product sitemap there ({type(exc).__name__})."}
            followed = {key(a["name"]): a["name"] for a in content.list_artists() if a["status"] != "mute"}
            total, wanted = len(SITEMAP_URL_RE.findall(r.text)), wix_candidates(r.text, followed)
            return {"ok": bool(total), "products": total, "vinyl_preorders": len(wanted), "currency": "", "sample": [u.rsplit("/", 1)[-1][:70] for u, _ in wanted[:4]],
                    "note": f"Whole shop, not just pre-orders: {min(len(wanted), WIX_MAX_PAGES)} product pages by artists you follow would be read, a couple of seconds apart, once a day.",
                    **({} if total else {"error": "That sitemap lists no products."})}
        if kind == "juno":                                            # one page of the first section is enough to tell
            section = (collection.split(",")[0].strip() if collection else "") or "metal"
            try:
                r = await client.get(f"{url.rstrip('/')}/{section}/preorders/")
                r.raise_for_status()
                products, last = parse_juno_page(r.text, section)
            except httpx.HTTPError as exc:
                return {"ok": False, "error": f"Couldn't read Juno's {section} pre-orders ({type(exc).__name__})."}
            vinyl = [p for p in products if is_vinyl(p)]
            return {"ok": True, "products": len(products), "vinyl_preorders": len(vinyl), "currency": "GBP", "sample": [p["title"][:70] for p in vinyl[:4]],
                    "note": f"{last} pages in “{section}” (about {last * 5 // 60 + 1} min at the pace Juno asks for); each section is read slowly, and only once a day."}
        if kind == "svart":
            try:
                r = await client.get(f"{url.rstrip('/')}/en/")
                r.raise_for_status()
                products, total = parse_svart_page(r.text, datetime.now(config.TZ).date())
            except httpx.HTTPError as exc:
                return {"ok": False, "error": f"Couldn't read Svart Records ({type(exc).__name__})."}
            vinyl = [p for p in products if is_vinyl(p)]
            return {"ok": bool(total), "products": total, "vinyl_preorders": len(vinyl), "currency": "EUR", "sample": [p["title"][:70] for p in vinyl[:4]],
                    "note": "Checked once a day from Svart's EU storefront.",
                    **({} if total else {"error": "That page listed no products."})}
        if kind == "plastichead":
            try:
                r = await client.get(f"{url.rstrip('/')}/music/pre-orders")
                r.raise_for_status()
                products, total_pages = parse_plastichead_page(r.text)
            except httpx.HTTPError as exc:
                return {"ok": False, "error": f"Couldn't read Plastic Head's pre-orders ({type(exc).__name__})."}
            vinyl = [p for p in products if is_vinyl(p)]
            return {"ok": bool(products), "products": len(products), "vinyl_preorders": len(vinyl), "currency": "GBP", "sample": [p["title"][:70] for p in vinyl[:4]],
                    "note": f"{total_pages} pages available; newest {PLASTICHEAD_MAX_PAGES} pages read once a day.",
                    **({} if products else {"error": "That page listed no pre-orders."})}
        try:
            products, currency, _ = await fetch_shopify_atom(client, shop, use_robots_cache=True)
        except Blocked:
            return {"ok": False, "error": "That store turns automated readers away (its robots.txt says no), so the radar won't read it."}
        except (httpx.HTTPError, ValueError) as exc:
            return {"ok": False, "error": f"Couldn't read a Shopify catalogue there ({type(exc).__name__}). Check the address" + (" and collection name." if collection else ".")}
    vinyl = [p for p in products if is_vinyl(p) and (collection or has_preorder_flag(p))]
    return {"ok": True, "products": len(products), "vinyl_preorders": len(vinyl), "currency": currency,
            "sample": [p["title"][:70] for p in vinyl[:4]],
            "note": "" if collection else "No collection given: only products flagged as pre-order in the latest 25 will be found — a pre-order collection (e.g. “pre-orders”) is better."}


COVER_MAX_BYTES = 8_000_000
COVERS_DIR = config.DATA_DIR / "covers"


async def fetch_manual_cover(url: str) -> str:
    """Best-effort: an owner-pasted image URL for a manually-added purchase, fetched and saved once rather than
    hotlinked — the page's CSP only allows img-src from a fixed, curated set of CDNs (see main.py), so an arbitrary
    URL would just be silently blocked in the browser. A failure here isn't different from "no picture given" —
    same stance as attach_art elsewhere in this app — so this never raises, it just returns "" on any problem."""
    try:
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=15, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "")
            if not ctype.startswith("image/") or len(resp.content) > COVER_MAX_BYTES:
                return ""
            ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}.get(ctype.split(";")[0].strip(), "jpg")
            COVERS_DIR.mkdir(parents=True, exist_ok=True)
            name = f"{uuid4().hex}.{ext}"
            (COVERS_DIR / name).write_bytes(resp.content)
            return f"/covers/{name}"
    except Exception:
        log.warning("Couldn't fetch manual cover image from %s", url, exc_info=True)
        return ""


class VinylWidget(Widget):
    id = "vinyl"
    title = "Vinyl radar"
    interval = 24 * 3600
    daily_at = "04:30"                 # overnight once a day, clear of 03:30 backups and 04:00 releases
    min_interval = 6 * 3600
    timeout = 1800                     # Juno/Wix + spaced Shopify checks can take a few minutes
    defaults = {"shops": DEFAULT_SHOPS, "max_pages": 5}

    def merge_settings(self, old: dict[str, Any], new: dict[str, Any]) -> dict[str, Any]:
        merged = super().merge_settings(old, new)
        if "max_pages" in new and not (isinstance(new["max_pages"], int) and 1 <= new["max_pages"] <= 10):
            raise ValueError("max_pages must be a whole number from 1 to 10")
        if "shops" in new:
            shops = new["shops"]
            if not isinstance(shops, list) or len(shops) > 20:
                raise ValueError("shops must be a list of at most 20")
            seen, clean = set(), []
            for s in shops:
                name, url, coll = str(s.get("name", "")).strip()[:40], str(s.get("url", "")).strip(), str(s.get("collection", "")).strip()
                kind = s.get("kind") or "shopify"
                if kind not in ("shopify", "juno", "wix", "svart", "plastichead"):
                    raise ValueError("unknown store type")
                if not name:
                    raise ValueError("every store needs a name")
                http_url(url, field="store address")
                if kind == "juno":
                    sections = [x.strip() for x in coll.split(",") if x.strip()]
                    if not (urlparse(url).hostname or "").endswith("juno.co.uk"):
                        raise ValueError("a Juno store must be on juno.co.uk")
                    if not sections or len(sections) > 8 or not all(JUNO_SECTION_RE.fullmatch(x) for x in sections):
                        raise ValueError("Juno sections are genre names from its address, e.g. metal,rock,punk-hardcore")
                    coll = ",".join(sections)
                elif kind == "svart":
                    if not (urlparse(url).hostname or "").endswith("svartrecords.com"):
                        raise ValueError("a Svart Records store must be on svartrecords.com")
                    coll = ""
                elif kind == "plastichead":
                    if not (urlparse(url).hostname or "").endswith("plastichead.com"):
                        raise ValueError("a Plastic Head store must be on plastichead.com")
                    coll = ""
                elif kind == "wix":
                    coll = ""                                     # a Wix shop is watched whole
                elif coll and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,80}", coll):
                    raise ValueError("collection must be the handle from the store's address, e.g. pre-orders")
                sid = re.sub(r"[^a-z0-9-]+", "-", str(s.get("id") or name).lower()).strip("-")[:40] or "shop"
                while sid in seen:
                    sid += "-2"
                seen.add(sid)
                clean.append({"id": sid, "name": name, "url": url.rstrip("/"), "kind": kind, "collection": coll, "enabled": bool(s.get("enabled", True))})
            merged["shops"] = clean
        return merged

    async def fetch(self, settings: dict[str, Any]) -> dict[str, Any]:
        today = datetime.now(config.TZ).date()
        followed = {key(a["name"]): a["name"] for a in content.list_artists() if a["status"] != "mute"}
        before = db.cache_get(self.id)["data"] or {}
        crawled = dict(before.get("crawled") or {})        # when each slow store was last read
        rest = db.get_settings(REST_KEY)                   # stores that refused us: {id: {"n": refusals in a row, "until": epoch}}; kept apart from the cache so a failed pass still remembers
        ok, errors, found, partial, resting = 0, [], 0, [], []
        now = time.time()

        def refused(shop: dict[str, Any], exc: Exception) -> None:
            """Rest a store that turned us away: 1, 2, 4… days (a block: a week), and never less than its Retry-After."""
            via = SHOPIFY_REST_VIA if (shop.get("kind") or "shopify") == "shopify" else shop.get("kind")
            n = int((rest.get(shop["id"]) or {}).get("n", 0)) + 1
            days = REST_DAYS_MAX if isinstance(exc, Blocked) else min(2 ** (n - 1), REST_DAYS_MAX)
            wait = max(days * 86400 - 2 * 3600, retry_after(getattr(exc, "response", None)))   # 2 h slack so the daily slot still lands on the right day
            rest[shop["id"]] = {"n": n, "until": int(now + wait), "blocked": isinstance(exc, Blocked), "via": via}

        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=60, follow_redirects=True) as client:
            atom_browser = _AtomBrowser(client)
            first, had_shopify = True, False
            try:
                for shop in [s for s in settings["shops"] if s.get("enabled")]:
                    kind = shop.get("kind") or "shopify"
                    if kind == "shopify" and (r_entry := rest.get(shop["id"])) and r_entry.get("via") != SHOPIFY_REST_VIA:
                        rest.pop(shop["id"], None)                # stale httpx rest entry: let the browser Atom reader start fresh
                    if (rest.get(shop["id"]) or {}).get("until", 0) > now or today < COOL_OFF.get(shop["id"], date.min):
                        resting.append(shop["name"])              # asked us to go away recently: not even a "Recheck" asks again yet
                        continue
                    if kind == "juno":
                        seen = crawled.get(shop["id"]) or {}
                        if seen.get("sig") == shop["collection"] and now - seen.get("at", 0) < JUNO_EVERY_HOURS * 3600 - DAILY_SLACK:
                            ok += 1                               # read recently: keep what we have, don't crawl again yet
                            continue
                    elif kind in ("shopify", "wix", "svart", "plastichead"):
                        seen = crawled.get(shop["id"]) or {}
                        every = {"shopify": SHOPIFY_EVERY_HOURS, "wix": WIX_EVERY_HOURS, "svart": SVART_EVERY_HOURS, "plastichead": PLASTICHEAD_EVERY_HOURS}[kind]
                        if not settings.get("_forced") and seen.get("sig", shop.get("collection", "")) == shop.get("collection", "") and now - seen.get("at", 0) < every * 3600 - DAILY_SLACK:
                            ok += 1                               # read within the last day: keep what we have
                            continue
                    if kind == "shopify" and had_shopify:
                        await asyncio.sleep(SHOPIFY_STORE_GAP)
                    elif not first:
                        await asyncio.sleep(STORE_GAP)
                    first = False
                    if kind == "shopify":
                        had_shopify = True
                    complete = True
                    was_blocked = bool((rest.get(shop["id"]) or {}).get("blocked"))
                    try:
                        if kind == "juno":
                            products = await fetch_juno(client, shop)
                            currency = "GBP"
                        elif kind == "wix":
                            products = await fetch_wix(client, shop, followed)
                            currency = next((p["_currency"] for p in products if p.get("_currency")), "")
                        elif kind == "svart":
                            products = await fetch_svart(client, shop, today=today)
                            currency, complete = "EUR", False
                        elif kind == "plastichead":
                            products = await fetch_plastichead(client, shop)
                            currency, complete = "GBP", False
                        else:
                            products, currency, complete = await fetch_shopify_atom(client, shop, browser=atom_browser)
                            if not products:                      # a store that suddenly lists nothing: renamed collection? keep what we have
                                log.warning("%s returned no products for '%s' — the collection may have been renamed or emptied; keeping what was found before", shop["name"], shop.get("collection") or "all products")
                                crawled[shop["id"]] = {"at": int(now), "sig": shop.get("collection", "")}
                                ok += 1
                                continue
                        items = build_items(products, shop, followed, currency=currency, today=today)
                        content.upsert_items("vinyl", shop["id"], items, baseline=not content.has_source("vinyl", shop["id"]))
                        if complete:
                            content.drop_missing("vinyl", shop["id"], {i["external_id"] for i in items})   # only after a full, non-truncated look
                        elif kind in ("shopify", "svart", "plastichead"):
                            prune_expired(shop["id"], today)
                        if rest.pop(shop["id"], None) and was_blocked:
                            log.info("%s is letting the radar read it again", shop["name"])
                        if kind in ("shopify", "juno", "wix", "svart", "plastichead"):
                            crawled[shop["id"]] = {"at": int(now), "sig": shop.get("collection", "")}
                        ok += 1
                        found += len(items)
                    except Exception as exc:
                        if isinstance(exc, Blocked) or (isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in REFUSED):
                            refused(shop, exc)
                        if isinstance(exc, Blocked) and was_blocked:      # still blocked: said once already, now just the weekly look
                            resting.append(shop["name"])
                            log.info("%s still turns automated readers away; asking again in a week", shop["name"])
                            continue
                        errors.append(f"{shop['name']}: {reason(exc)}")
                        diag = f" [{_http_diag(exc.response)}]" if isinstance(exc, httpx.HTTPStatusError) else ""
                        log.warning("%s couldn't be read: %s: %s%s", shop["name"], type(exc).__name__, exc, diag)
            finally:
                await atom_browser.close()
        db.put_settings(REST_KEY, rest)
        if errors and not ok:
            raise RuntimeError("; ".join(errors))
        return {"stores": ok, "errors": errors, "found": found, "crawled": crawled, "partial": partial, "resting": resting}

    def summarise(self, data: dict[str, Any] | None) -> str:
        d = data or {}
        return (f"{d.get('stores', 0)} stores read, {d.get('found', 0)} pre-orders matched"
                + (f"; couldn't read {', '.join(d['errors'])}" if d.get("errors") else "")
                + (f"; only partly read {', '.join(d['partial'])}" if d.get("partial") else "")
                + (f"; resting {', '.join(d['resting'])} (they turned us away)" if d.get("resting") else ""))

    def view(self, data: dict[str, Any] | None, settings: dict[str, Any], now: datetime) -> dict[str, Any]:
        enabled = {s["id"]: s["name"] for s in settings["shops"] if s.get("enabled")}
        out = content.list_items("vinyl", source_priority=tuple(s["id"] for s in settings["shops"]),
                                 keep=lambda i: i["source"] in enabled)
        today = now.date()
        preorders = []
        for p in content.list_purchased("vinyl"):
            in_days = (date.fromisoformat(p["date"]) - today).days if p["date"] and DATE_RE.match(p["date"]) else None
            preorders.append({**p, "in_days": in_days})
        return {**out, "stores": len(enabled), "following": len(content.list_artists()), "errors": (data or {}).get("errors", []), "preorders": preorders}


widget = VinylWidget()
