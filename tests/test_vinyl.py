"""Vinyl radar (label/shop pre-orders) and the 'Various Artists' clean-up. Fixtures use the real title formats seen on the stores."""
import asyncio
import html
import re
import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from xml.sax.saxutils import escape as xml_escape

import httpx
import pytest

from app import config, content, db
from app.widgets import vinyl
from tests.test_content import REAL_CLIENT, REAL_SLEEP, checked_at, handler_factory, make_music_db, patch_http  # noqa: F401

REAL_COOL_OFF = dict(vinyl.COOL_OFF)      # taken before the autouse fixture empties it
REAL_ATOM_BROWSER = vinyl._AtomBrowser    # real Playwright wrapper, saved before the autouse stub replaces it


class _FakeAtomBrowser:
    """Routes Shopify Atom requests through the patched httpx client so tests never launch Chromium."""

    def __init__(self, client=None):
        self._client = client

    async def get(self, url, *, timeout=30.0):
        return await self._client.get(url, headers={"Accept": "application/atom+xml, application/xml, */*"})

    async def close(self):
        pass

TODAY = date(2026, 9, 22)
NOW = datetime(2026, 9, 22, 12, tzinfo=config.TZ)
FOLLOWED = {vinyl.key(n): n for n in ("Gojira", "Ghost", "Anthrax", "Amon Amarth", "Judas Priest", "Saxon", "System of a Down", "Outer Heaven", "Kiss")}


@pytest.fixture(autouse=True)
def _clean(client, monkeypatch):
    def wipe():
        with db.db() as con:
            for t in ("feed_items", "followed_artists", "gigs"):
                con.execute(f"DELETE FROM {t}")
            con.execute("DELETE FROM widget_settings WHERE widget IN ('vinyl', ?, ?)", (vinyl.REST_KEY, vinyl.ROBOTS_KEY))
    monkeypatch.setattr(vinyl, "asyncio", SimpleNamespace(sleep=lambda s: REAL_SLEEP(0)))     # the politeness pauses are real seconds; tests that check them patch their own
    monkeypatch.setattr(vinyl, "COOL_OFF", {})                                                   # the real cooling-off dates would silence the Juno tests
    monkeypatch.setattr(vinyl, "_AtomBrowser", _FakeAtomBrowser)
    wipe()
    yield
    wipe()


def run(coro):
    return asyncio.run(coro)


def prod(title, *, ptype='12"', tags=(), price="24.99", available=True, published="2026-09-10T10:00:00-04:00", body=""):
    return {"title": title, "handle": re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-"), "product_type": ptype, "tags": list(tags),
            "published_at": published, "variants": [{"price": price, "available": available}], "body_html": body}


# Crash Records' actual description text (trimmed): the release date sits in the first <p>, split across two <strong>
# tags with a non-breaking space, and month/day order and wording vary a little between listings.
CRASH_BODY = "<p><strong>Release Date Friday 25th September</strong><strong>\xa02026<br></strong><strong>All pre-orders will be dispatched/made ready for collection on that day.</strong></p>"
CRASH_BODY_ALT = "<p>Released Friday 22nd January 2027 All pre orders will be fulfilled/made ready for collection on that date.</p>"


SHOP = {"id": "earache", "name": "Earache", "url": "https://earache.example", "collection": "pre-orders", "enabled": True}


# ======================================================= title handling (real strings from the stores)

@pytest.mark.parametrize("title,artist,album", [
    ('Gojira "Magma (10th Anniversary) Red / Black Vinyl - PRE-ORDER', "Gojira", "Magma (10th Anniversary)"),        # unclosed quote: a real typo on Earache
    ('System of a Down "Toxicity (25th Anniversary)" Burgundy Shadow Vinyl & Bonus 7" Vinyl - PRE-ORDER', "System of a Down", "Toxicity (25th Anniversary)"),
    ("Saxon \"Gods of Thunder\" 'Transparent Ghost' Vinyl - PRE-ORDER", "Saxon", "Gods of Thunder"),
    ("Amon Amarth - The Allfather Awakens Oden's Eye Blood Filled - Liquid Vinyl", "Amon Amarth", "The Allfather Awakens Oden's Eye Blood Filled"),
    ("Marilyn Manson - One Assassination Under God - Chapter 2 Ltd. \"The Claymore\" - Colored Vinyl", "Marilyn Manson", "One Assassination Under God"),
    ("Judas Priest - Turbo (Ltd. 40th Anniversary) - Picture Vinyl", "Judas Priest", "Turbo (Ltd. 40th Anniversary)"),
    ("Somebody", "Somebody", ""),
    # Crash Records: '*Pre-Order'/'*Pre Order' (no space, sometimes no hyphen) and a trailing '(The)' instead of a leading 'The'
    ("Gorillaz - Plastic Beach (Colour Blend) *Pre-Order", "Gorillaz", "Plastic Beach (Colour Blend)"),
    ("Sepultura - Roots *Pre Order", "Sepultura", "Roots"),
    ("Sensational Alex Harvey Band (The) - Framed (National Album Day 2026 UK Exclusive) *Pre-Order",
     "Sensational Alex Harvey Band (The)", "Framed (National Album Day 2026 UK Exclusive)"),
    # a ' - ' that sits inside parentheses (a year range, a note) must not be treated as the artist/album separator
    ("Various Artists - Clapton Hymns Vol. 1: 10 Years Of Church Of Sound (2016 - 2026) *Pre-Order",
     "Various Artists", "Clapton Hymns Vol. 1: 10 Years Of Church Of Sound (2016 - 2026)"),
    ("House of Love (The) - THE GIFT (REHEARSALS AND LIVE RECORDINGS 1986 - 1988)   (National Album Day 2026 UK Exclusive) *Pre-Order",
     "House of Love (The)", "THE GIFT (REHEARSALS AND LIVE RECORDINGS 1986 - 1988) (National Album Day 2026 UK Exclusive)"),
])
def test_titles_split_into_artist_and_album(title, artist, album):
    assert vinyl.parse_title(title) == (artist, album)


def test_a_dash_inside_parentheses_is_never_a_split_point():
    assert vinyl.split_top_level("Artist - Album (1986 - 1988) (Reissue) - Gold Vinyl") == ["Artist", "Album (1986 - 1988) (Reissue)", "Gold Vinyl"]
    assert vinyl.split_top_level("No dashes here") == ["No dashes here"]
    assert vinyl.split_top_level("(Only - inside parens)") == ["(Only - inside parens)"]


def test_key_treats_a_trailing_the_the_same_as_a_leading_one():
    assert vinyl.key("The Farm") == vinyl.key("Farm (The)") == vinyl.key("farm") == "farm"
    assert vinyl.key("Sensational Alex Harvey Band (The)") == vinyl.key("The Sensational Alex Harvey Band")
    assert vinyl.key("(The) Weird Case") == content.norm("(The) Weird Case")           # only a *trailing* '(The)' is special-cased


def test_variants_of_one_album_collapse_to_its_real_name():
    albums = ["Cursum Perficio Ltd. Cream White/Yellow/Black", "Cursum Perficio", "Cursum Perficio Transparent Magenta", "Cursum Perficio Ltd.",
              "The Allfather Awakens Oden's Eye Blood Filled", "The Allfather Awakens Plain Raven", "Sad Wings Of Destiny Ltd. Galaxy Yellow/Orange Mix",
              "Turbo (Ltd. 40th Anniversary)", "Live", "Live In Japan"]
    core = vinyl.cluster_albums(albums)
    assert {core[a] for a in albums[:4]} == {"Cursum Perficio"}
    assert {core[a] for a in albums[4:6]} == {"The Allfather Awakens"}
    assert core[albums[6]] == "Sad Wings Of Destiny"                       # a lone item still loses its 'Ltd. <colour>' tail
    assert core[albums[7]] == "Turbo (Ltd. 40th Anniversary)"               # …but a parenthetical edition is kept
    assert len({core[albums[8]], core[albums[9]]}) == 1                     # documented trade-off: 'Live' is a whole-word start of 'Live In Japan'


def test_different_numbered_volumes_are_never_collapsed_into_one():
    """Regression: a themed reissue series ('(Volume 2: …)' vs '(Volume 3: …)', 'Vol. 1' vs 'Vol. 3') shares a long
    leading phrase, but each volume is a genuinely different record — merging them would silently hide one."""
    vols = ["The Traveling Wilburys (Vol. 3) (2016 Remaster)", "The Traveling Wilburys (Vol. 1) (2016 Remaster)"]
    core = vinyl.cluster_albums(vols)
    assert core[vols[0]] == vols[0] and core[vols[1]] == vols[1] and core[vols[0]] != core[vols[1]]
    heart = ["Heart Of Gold: The Songs Of Neil Young (Volume 3: Into the Black)", "Heart Of Gold: The Songs Of Neil Young (Volume 2: Out Of The Blue)"]
    core2 = vinyl.cluster_albums(heart)
    assert len({core2[a] for a in heart}) == 2 and all("(" in v and v.count("(") == v.count(")") for v in core2.values())  # never a truncated, unbalanced '('


# ======================================================= who is it by?

@pytest.mark.parametrize("title,expected", [
    ('Gojira "Magma" Vinyl - PRE-ORDER', "Gojira"),
    ("Ghost - Skeletá - Vinyl", "Ghost"),
    ("The Ghost Inside - Dear Youth Ltd. US-Edition - Vinyl", None),         # a different band: whole names only
    ("Ghostface Killah - Something - Vinyl", None),
    ('Outer Heaven / Temple Of Void "Split" 7"', "Outer Heaven"),           # split release: either side counts
    ('Temple Of Void / Outer Heaven "Split" 7"', "Outer Heaven"),
    ("GOJIRA - Fortitude - Vinyl", "Gojira"),                               # case-insensitive
    ("Somebody Else - Album - Vinyl", None),
])
def test_artist_matching_is_by_whole_name(title, expected):
    assert vinyl.match_artist({"title": title, "tags": []}, FOLLOWED) == expected


def test_tags_are_a_careful_fallback():
    assert vinyl.match_artist({"title": "Compilation Vol. 2 - Vinyl", "tags": ["Aged-15+", "Anthrax", "media"]}, FOLLOWED) == "Anthrax"
    assert vinyl.match_artist({"title": "Compilation - Vinyl", "tags": ["Artists A-Z: Artists A-Z: Saxon"]}, FOLLOWED) == "Saxon"      # Earache style
    followed_kiss = {vinyl.key("Metal"): "Metal", **FOLLOWED}
    assert vinyl.match_artist({"title": "Nobody - Album", "tags": ["metal", "vinyl", "lp"]}, followed_kiss) is None                       # generic genre tags never match


@pytest.mark.parametrize("p,expected", [
    (prod("Anthrax - Cursum Perficio - 2 Vinyl", ptype="Vinyl"), True),
    (prod('Suicide Silence - Graceless - Translucent Tan LP', ptype='12"'), True),
    (prod("Suicide Silence - Graceless - CD", ptype="CD"), False),
    (prod("Band - Album - Cassette", ptype="Cassette"), False),
    (prod("Band Logo T-Shirt", ptype="T-Shirt", tags=["vinyl"]), False),
    (prod('Band "Album" Poster', ptype="Poster"), False),
    (prod("Band Spin Album - Vinyl", ptype="Vinyl"), True),                # 'Spin' is not a 'pin' badge
    (prod("Band - Album - LP + Poster", ptype="Vinyl"), True),               # a record that comes with a poster is still a record
    (prod('Band "Album" T-Shirt', ptype="Artists A-Z"), False),              # Earache's product types are useless: the title decides
])
def test_only_records_count(p, expected):
    assert vinyl.is_vinyl(p) is expected


def test_release_dates_only_where_a_store_exposes_them():
    assert vinyl.release_date(prod("x", ptype="2026-11-13B"), TODAY) == "2026-11-13"                          # Earache: product type
    assert vinyl.release_date(prod("x", tags=["Pre-Order", "meta-10-02-26"]), TODAY) == "2026-10-02"          # Deathwish: MM-DD-YY tag
    assert vinyl.release_date(prod("x", ptype="Vinyl"), TODAY) is None
    assert vinyl.release_date(prod("x", ptype="2099-01-01"), TODAY) is None                                  # implausible: ignored
    assert vinyl.release_date(prod("x", ptype="2026-13-45"), TODAY) is None                                  # not a real date
    assert vinyl.release_date(prod("x", ptype="Music", body=CRASH_BODY), TODAY) == "2026-09-25"              # Crash Records: written in the description
    assert vinyl.release_date(prod("x", ptype="Music", body=CRASH_BODY_ALT), TODAY) == "2027-01-22"          # a second wording ('Released ... All pre orders')
    assert vinyl.release_date(prod("x", ptype="Music", body="<p>No date mentioned here at all.</p>"), TODAY) is None
    assert vinyl.release_date(prod("x", ptype="Music", body="<p>Release Date Friday 31st Februark 2026</p>"), TODAY) is None   # not a real month
    assert vinyl.release_date(prod("x", ptype="2026-11-13B", body=CRASH_BODY), TODAY) == "2026-11-13"        # a real product_type date always wins over the description


# ======================================================= pricing: the vinyl variant, never the CD sold alongside it

def variant_prod(title, variants, **kw):
    p = prod(title, **kw)
    p["variants"] = variants
    return p


def test_the_price_is_the_vinyl_variant_not_whichever_is_cheapest():
    """Real Crash Records data: one product, a 'Format' option offering both a vinyl edition and a CD at a different
    (usually lower) price — picking the cheapest of the lot silently reports the CD's price for a vinyl radar entry."""
    p = variant_prod("Judas Priest - Sad Wings Of Destiny (Original 1976 Masters) *Pre-Order", [
        {"title": "Limited Galaxy Yellow/Orange Mix Vinyl LP", "price": "26.99", "available": True},
        {"title": "CD Album", "price": "13.99", "available": True}])
    assert vinyl._price(p) == 26.99


@pytest.mark.parametrize("variant_title", ["CD Album", "2CD Album", "39CD Album Box Set", "Cassette Tape", "Digital Download", "DVD"])
def test_every_non_vinyl_format_word_is_recognised(variant_title):
    p = variant_prod("x", [{"title": "Black Vinyl LP", "price": "20.00", "available": True}, {"title": variant_title, "price": "5.00", "available": True}])
    assert vinyl._price(p) == 20.0


def test_two_vinyl_formats_on_one_product_still_take_the_cheaper_one():
    """Not every multi-variant product is a vinyl/CD split — a 7" single alongside an LP are both genuinely vinyl,
    and the cheaper one is a fair price to show."""
    p = variant_prod("x", [{"title": "Pink Vinyl LP", "price": "22.99", "available": True}, {"title": "Coke Bottle Clear 7\" Single", "price": "11.99", "available": True}])
    assert vinyl._price(p) == 11.99


def test_a_single_unnamed_variant_is_unaffected():
    """Most stores (Earache and friends) give a product one variant with no descriptive title at all — nothing to filter."""
    assert vinyl._price(prod("x", price="24.99")) == 24.99
    assert vinyl.vinyl_variants(prod("x", price="24.99"))[0]["price"] == "24.99"


def test_sold_out_is_judged_by_the_vinyl_variant_not_a_cd_reprint_still_in_stock():
    p = variant_prod("Band - Album", [{"title": "Black Vinyl LP", "price": "20.00", "available": False}, {"title": "CD Album", "price": "10.00", "available": True}])
    items = vinyl.build_items([p], SHOP, {vinyl.key("Band"): "Band"}, currency="GBP", today=TODAY)
    assert items == []                                                             # sold out of vinyl: the CD being available doesn't rescue it
    q = variant_prod("Band - Album", [{"title": "Black Vinyl LP", "price": "20.00", "available": True}, {"title": "CD Album", "price": "10.00", "available": False}])
    assert len(vinyl.build_items([q], SHOP, {vinyl.key("Band"): "Band"}, currency="GBP", today=TODAY)) == 1   # vinyl in stock: the CD being sold out is irrelevant


def test_editions_in_the_expanded_view_also_show_the_vinyl_price_not_the_cd_price():
    products = [
        crash_prod("Judas Priest - Sad Wings Of Destiny (Original 1976 Masters) *Pre-Order", price="26.99",
                   tags=("Vinyl", "LP (Album)", "CD Albums", "Pre-order")),
    ]
    products[0]["variants"] = [{"title": "Limited Galaxy Yellow/Orange Mix Vinyl LP", "price": "26.99", "available": True},
                               {"title": "CD Album", "price": "13.99", "available": True}]
    items = vinyl.build_items(products, CRASH_SHOP, {vinyl.key("Judas Priest"): "Judas Priest"}, currency="GBP", today=TODAY)
    assert items[0]["meta"]["price"] == "£26.99" and items[0]["subtitle"] == "LP · £26.99 · Crash Records"


# ======================================================= turning a store's catalogue into items

def test_build_items_groups_variants_prices_and_filters():
    products = [
        prod('Gojira "Magma (10th Anniversary)" Red / Black Vinyl - PRE-ORDER', ptype="Artists A-Z", price="31.99", published="2026-09-10T09:00:00Z"),
        prod('Amon Amarth "The Allfather Awakens" Black Vinyl - PRE-ORDER', price="25.99", published="2026-09-08T09:00:00Z"),
        prod('Amon Amarth "The Allfather Awakens" \'Wave Ruler\' Blue Marbled Vinyl - PRE-ORDER', price="27.99", published="2026-09-05T09:00:00Z"),
        prod('Amon Amarth "The Allfather Awakens" CD - PRE-ORDER', ptype="CD", price="9.99"),                        # not vinyl
        prod('Amon Amarth "Old Sold Out" Vinyl - PRE-ORDER', price="20.00", available=False),                        # sold out
        prod('Somebody Else "Nope" Vinyl - PRE-ORDER'),                                                              # not followed
        prod("Saxon Logo T-Shirt - PRE-ORDER", ptype="T-Shirt"),                                                      # merch
    ]
    items = {i["artist"]: i for i in vinyl.build_items(products, SHOP, FOLLOWED, currency="GBP", today=TODAY)}
    assert set(items) == {"Gojira", "Amon Amarth"}
    g, a = items["Gojira"], items["Amon Amarth"]
    assert g["title"] == "Magma (10th Anniversary)" and g["subtitle"] == "Vinyl · £31.99 · Earache" and g["date"] is None and g["meta"]["listed"] == "2026-09-10"
    assert a["title"] == "The Allfather Awakens" and a["subtitle"] == '12" · 2 variants · from £25.99 · Earache' and a["meta"]["variants"] == 2
    assert a["url"] == "https://earache.example/products/amon-amarth-the-allfather-awakens-wave-ruler-blue-marbled-vinyl-pre-order"     # earliest-listed variant
    assert a["external_id"].startswith("earache:") and len(a["external_id"]) < 200


def test_a_shop_without_a_preorder_collection_needs_the_preorder_flag():
    shop = {**SHOP, "collection": ""}
    products = [prod('Gojira "Magma" Vinyl', tags=["Pre-Order"]), prod('Ghost "Prequelle" Vinyl', tags=["new"]), prod('Kiss "Destroyer" Vinyl - PRE-ORDER')]
    got = sorted(i["artist"] for i in vinyl.build_items(products, shop, FOLLOWED, currency="USD", today=TODAY))
    assert got == ["Gojira", "Kiss"]                                                    # 'Ghost' has no pre-order flag: it's just a normal product
    assert vinyl.build_items(products[:1], shop, FOLLOWED, currency="USD", today=TODAY)[0]["subtitle"] == '12" · $24.99 · Earache'


def test_preorders_read_newest_to_oldest_by_release_date_else_listing_date_with_pins_first():
    content.upsert_items("vinyl", "s", [
        {"external_id": "a", "artist": "A", "title": "Undated old listing", "date": None, "meta": {"listed": "2026-08-01"}},
        {"external_id": "b", "artist": "B", "title": "Dated soon", "date": "2026-10-01", "meta": {"listed": "2026-09-01"}},
        {"external_id": "c", "artist": "C", "title": "Undated new listing", "date": None, "meta": {"listed": "2026-09-20"}},
        {"external_id": "d", "artist": "D", "title": "Dated later", "date": "2026-12-25", "meta": {"listed": "2026-09-02"}},
        {"external_id": "e", "artist": "E", "title": "Already released", "date": "2026-09-01", "meta": {"listed": "2026-07-01"}},
        {"external_id": "f", "artist": "F", "title": "Nothing known", "date": None, "meta": {}}], baseline=True)
    titles = lambda: [i["title"] for i in content.list_items("vinyl")["items"]]
    assert titles() == ["Dated later", "Dated soon", "Undated new listing", "Already released", "Undated old listing", "Nothing known"]
    content.set_status(next(i["id"] for i in content.list_items("vinyl")["items"] if i["title"] == "Undated old listing"), "pinned")
    assert titles()[0] == "Undated old listing"


# ======================================================= the sync itself (network faked)

def atom_feed(products, *, currency="GBP", base_url="https://earache.example"):
    entries = []
    for i, p in enumerate(products, 1):
        handle = p.get("handle") or f"prod-{i}"
        link = p.get("_url") or f"{base_url}/products/{handle}"
        imgs = "".join(f'<img width="200" src="{html.escape(im["src"], quote=True)}">' for im in p.get("images") or [] if im.get("src"))
        summary = f"<table><tr><td>{imgs}</td><td>{p.get('body_html', '')}</td></tr></table>"
        tags = "".join(f"<s:tag>{xml_escape(str(t))}</s:tag>" for t in p.get("tags") or [])
        variants = "".join(
            f'<s:variant><id>{xml_escape(link)}#v{j}</id><title>{xml_escape(v.get("title") or "Default Title")}</title>'
            f'<s:price currency="{xml_escape(currency)}">{xml_escape(str(v.get("price", "")))}</s:price></s:variant>'
            for j, v in enumerate(p.get("variants") or [{"title": "Default Title", "price": "24.99"}], 1)
        )
        entries.append(
            f"<entry>"
            f"<id>{xml_escape(str(p.get('id') or link))}</id>"
            f"<published>{xml_escape(p.get('published_at') or '')}</published>"
            f"<updated>{xml_escape(p.get('published_at') or '')}</updated>"
            f'<link rel="alternate" type="text/html" href="{html.escape(link, quote=True)}"/>'
            f"<title>{xml_escape(p['title'])}</title>"
            f"<s:type>{xml_escape(p.get('product_type') or '')}</s:type>"
            f"<s:vendor>{xml_escape(p.get('vendor') or '')}</s:vendor>"
            f'<summary type="html">{xml_escape(summary)}</summary>'
            f"{tags}{variants}"
            f"</entry>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:s="http://jadedpixel.com/-/spec/shopify">'
        f"<title>Shop</title>{''.join(entries)}</feed>"
    )


def shop_routes(products_by_shop, currency="GBP", robots=""):
    routes = {}
    for host, data in products_by_shop.items():
        items = [x for p in sorted(data) for x in data[p]] if isinstance(data, dict) else list(data)
        xml = atom_feed(items, currency=currency, base_url=f"https://{host}")
        routes[f"https://{host}/robots.txt"] = httpx.Response(200, text=robots)
        routes[f"https://{host}/collections/"] = httpx.Response(200, text=xml, headers={"content-type": "application/atom+xml; charset=utf-8"})
    return routes


def with_shops(*shops):
    return {"shops": list(shops), "max_pages": 5}


def test_sync_finds_preorders_baselines_then_flags_new_and_drops_vanished(monkeypatch):
    for n in ("Gojira", "Ghost"):
        content.add_artist(n)
    live = {"earache.example": [prod('Gojira "Magma" Vinyl - PRE-ORDER')]}
    patch_http(monkeypatch, vinyl, shop_routes(live))
    s = with_shops(SHOP)
    out = run(vinyl.widget.fetch(s))
    assert {k: v for k, v in out.items() if k != "crawled"} == {"stores": 1, "errors": [], "found": 1, "partial": [], "resting": []}
    assert set(out["crawled"]) == {"earache"} and out["crawled"]["earache"]["sig"] == "pre-orders"
    got = content.list_items("vinyl")
    assert [i["title"] for i in got["items"]] == ["Magma"] and got["new"] == 0                     # first sight of a shop: silent baseline

    live["earache.example"] = [prod('Gojira "Magma" Vinyl - PRE-ORDER'), prod('Ghost "Skeletá" Vinyl - PRE-ORDER')]
    patch_http(monkeypatch, vinyl, shop_routes(live))
    assert run(vinyl.widget.fetch(s))["found"] == 2
    got = content.list_items("vinyl")
    assert got["new"] == 1 and [i["title"] for i in got["items"] if i["status"] == "new"] == ["Skeletá"]     # a NEW pre-order appears

    live["earache.example"] = [prod('Ghost "Skeletá" Vinyl - PRE-ORDER')]                            # Magma shipped / sold out
    patch_http(monkeypatch, vinyl, shop_routes(live))
    ghost = next(i["id"] for i in got["items"] if i["title"] == "Skeletá")
    run(vinyl.widget.fetch(s))
    assert [i["title"] for i in content.list_items("vinyl")["items"]] == ["Skeletá"]
    content.set_status(ghost, "pinned")
    live["earache.example"] = []
    patch_http(monkeypatch, vinyl, shop_routes(live))
    run(vinyl.widget.fetch(s))
    assert [i["title"] for i in content.list_items("vinyl")["items"]] == ["Skeletá"]   # a pin outlives the listing


def test_atom_feed_parses_real_store_shapes_currency_and_release_dates(monkeypatch):
    content.add_artist("Karnivool"); content.add_artist("Judas Priest"); content.add_artist("Deathwish Band"); content.add_artist("Crown Lands")
    earache_xml = atom_feed([
        {**prod('Karnivool "Sound Awake" 2x12" Vinyl - PRE-ORDER', ptype="Artists A-Z", price="29.99",
                body='<p><strong>Release Date: December 4, 2026</strong></p>'),
         "images": [{"src": "https://cdn.shopify.com/s/files/1/sound-awake.jpg?v=1"}]},
    ], currency="GBP", base_url="https://earache.example")
    crash_xml = atom_feed([
        {**crash_prod("Judas Priest - Sad Wings Of Destiny *Pre-Order", price="26.99", body=CRASH_BODY),
         "variants": [{"title": "Limited Galaxy Vinyl LP", "price": "26.99"}, {"title": "CD Album", "price": "13.99"}]},
    ], currency="GBP", base_url="https://www.crashrecords.co.uk")
    deathwish_xml = atom_feed([
        prod('Deathwish Band "Cycle" 12" - PRE-ORDER', ptype="Music", tags=["12\"", "meta-12-18-26", "Pre-Order", "Vinyl"], price="24.99"),
    ], currency="USD", base_url="https://deathwish.example")
    cm_xml = atom_feed([
        prod('Crown Lands\t- Apocalypse - Ltd. 2xLP', ptype="2xLP", price="34.99"),
    ], currency="EUR", base_url="https://cm.example")

    ep, ec = vinyl.parse_shopify_atom(earache_xml, SHOP)
    assert ec == "GBP" and len(ep) == 1
    assert ep[0]["images"] == [{"src": "https://cdn.shopify.com/s/files/1/sound-awake.jpg?v=1"}]
    assert vinyl.release_date(ep[0], date(2026, 12, 4)) == "2026-12-04"

    cp, cc = vinyl.parse_shopify_atom(crash_xml, CRASH_SHOP)
    assert cc == "GBP" and vinyl._price(cp[0]) == 26.99
    assert vinyl.release_date(cp[0], TODAY) == "2026-09-25"

    dp, dc = vinyl.parse_shopify_atom(deathwish_xml, SHOP)
    assert dc == "USD" and vinyl.release_date(dp[0], TODAY) == "2026-12-18"

    cmp, cmc = vinyl.parse_shopify_atom(cm_xml, SHOP)
    assert cmc == "EUR" and "\t" not in cmp[0]["title"]
    assert vinyl.parse_title(cmp[0]["title"]) == ("Crown Lands", "Apocalypse")

    with pytest.raises(ValueError, match="Invalid Atom feed"):
        vinyl.parse_shopify_atom("<html>not xml", SHOP)

    patch_http(monkeypatch, vinyl, shop_routes({"earache.example": [prod('Karnivool "Sound Awake" 2x12" Vinyl - PRE-ORDER', price="30.00")]}, currency="EUR"))
    run(vinyl.widget.fetch(with_shops(SHOP)))
    item = content.list_items("vinyl")["items"][0]
    assert item["title"] == "Sound Awake" and item["subtitle"] == '2×LP · €30.00 · Earache'


def test_one_broken_store_does_not_hide_the_others_and_never_empties_its_own_items(monkeypatch):
    content.add_artist("Gojira"); content.add_artist("Ghost")
    other = {**SHOP, "id": "other", "name": "Other", "url": "https://other.example"}
    live = {"earache.example": [prod('Gojira "Magma" Vinyl - PRE-ORDER')], "other.example": [prod('Ghost "Skeletá" Vinyl - PRE-ORDER')]}
    patch_http(monkeypatch, vinyl, shop_routes(live))
    s = with_shops(SHOP, other)
    assert run(vinyl.widget.fetch(s))["found"] == 2

    routes = shop_routes(live)
    routes["https://other.example/collections/"] = httpx.Response(503)                              # Other goes down
    patch_http(monkeypatch, vinyl, routes)
    out = run(vinyl.widget.fetch(s))
    assert out["stores"] == 1 and out["errors"] == ["Other: HTTP 503"]
    titles = sorted(i["title"] for i in content.list_items("vinyl")["items"])
    assert titles == ["Magma", "Skeletá"]                                                           # Other's items are kept through its outage

    patch_http(monkeypatch, vinyl, {**routes, "https://earache.example/collections/": httpx.Response(500)})
    with pytest.raises(RuntimeError, match="Earache: HTTP 500; Other: HTTP 503"):
        run(vinyl.widget.fetch(s))                                                                  # everything down = a real error (stale badge)


def test_muted_artists_are_not_searched_for_and_disabled_shops_hide_at_once(monkeypatch):
    content.add_artist("Gojira"); content.add_artist("Ghost")
    ghost = next(a["id"] for a in content.list_artists() if a["name"] == "Ghost")
    content.set_artist_status(ghost, "mute")
    live = {"earache.example": [prod('Gojira "Magma" Vinyl - PRE-ORDER'), prod('Ghost "Skeletá" Vinyl - PRE-ORDER')]}
    patch_http(monkeypatch, vinyl, shop_routes(live))
    run(vinyl.widget.fetch(with_shops(SHOP)))
    assert [i["title"] for i in content.list_items("vinyl")["items"]] == ["Magma"]
    off = {**SHOP, "enabled": False}
    assert vinyl.widget.view(None, with_shops(off), NOW)["items"] == [] and vinyl.widget.view(None, with_shops(SHOP), NOW)["stores"] == 1


def test_the_same_record_at_two_shops_shows_once_from_the_first_listed():
    for shop, price in (("earache", "£25.00"), ("nuclear-blast", "€28.99")):
        content.upsert_items("vinyl", shop, [{"external_id": shop, "artist": "Anthrax", "title": "Cursum Perficio", "subtitle": price, "date": None, "meta": {}}], baseline=True)
    s = with_shops(SHOP, {**SHOP, "id": "nuclear-blast", "name": "NB"})
    items = vinyl.widget.view(None, s, NOW)["items"]
    assert [(i["source"], i["subtitle"]) for i in items] == [("earache", "£25.00")]


def test_view_splits_out_purchased_items_with_a_countdown_and_excludes_them_from_items():
    content.upsert_items("vinyl", "earache", [{"external_id": "1", "artist": "Ghost", "title": "Skeletá", "date": "2026-09-29", "meta": {"shop": "Earache"}}], baseline=True)
    iid = content.list_items("vinyl")["items"][0]["id"]
    content.set_status(iid, "purchased")
    v = vinyl.widget.view(None, with_shops(SHOP), NOW)                            # NOW = 2026-09-22
    assert all(i["id"] != iid for i in v["items"])
    pre = next(p for p in v["preorders"] if p["id"] == iid)
    assert pre["in_days"] == 7

    content.add_manual_purchase("vinyl", artist="Ghost", title="TBC one", variant="", date=None, image="")
    tbc = next(p for p in vinyl.widget.view(None, with_shops(SHOP), NOW)["preorders"] if p["title"] == "TBC one")
    assert tbc["in_days"] is None


def test_fetch_manual_cover_downloads_saves_locally_and_is_best_effort(monkeypatch, tmp_path):
    monkeypatch.setattr(vinyl, "COVERS_DIR", tmp_path / "covers")
    patch_http(monkeypatch, vinyl, {
        "https://good.example/cover.jpg": httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"\xff\xd8\xff fake jpeg"),
        "https://bad.example/not-an-image": httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html></html>"),
        "https://down.example/x.jpg": httpx.Response(500),
    })
    path = run(vinyl.fetch_manual_cover("https://good.example/cover.jpg"))
    assert path.startswith("/covers/") and path.endswith(".jpg")
    assert (tmp_path / "covers" / path.removeprefix("/covers/")).read_bytes() == b"\xff\xd8\xff fake jpeg"

    assert run(vinyl.fetch_manual_cover("https://bad.example/not-an-image")) == ""            # wrong content-type
    assert run(vinyl.fetch_manual_cover("https://down.example/x.jpg")) == ""                  # HTTP error -> best-effort, no raise


# ======================================================= settings + store check

def test_store_settings_are_validated_and_ids_stay_unique():
    w = vinyl.widget
    ok = w.merge_settings({}, {"shops": [{"name": "Shop", "url": "https://a.example/", "collection": "pre-orders"}, {"name": "Shop", "url": "https://b.example"}]})
    assert [(s["id"], s["url"], s["collection"], s["enabled"]) for s in ok["shops"]] == [("shop", "https://a.example", "pre-orders", True), ("shop-2", "https://b.example", "", True)]
    for bad in ({"shops": [{"name": "", "url": "https://x"}]}, {"shops": [{"name": "x", "url": "javascript:1"}]}, {"shops": [{"name": "x", "url": "https://x", "collection": "../etc"}]},
                {"shops": "nope"}, {"max_pages": 99}, {"bogus": 1}):
        with pytest.raises(ValueError):
            w.merge_settings({}, bad)


def test_check_shop_reports_what_it_finds(monkeypatch):
    routes = shop_routes({"good.example": [prod('Gojira "Magma" Vinyl - PRE-ORDER'), prod("Band - CD", ptype="CD"), prod('Ghost "Skeletá" Vinyl')]}, currency="GBP")
    patch_http(monkeypatch, vinyl, routes)
    res = run(vinyl.check_shop("https://good.example", "pre-orders"))
    assert res["ok"] is True and res["products"] == 3 and res["vinyl_preorders"] == 2 and res["currency"] == "GBP" and res["sample"][0].startswith("Gojira")
    res = run(vinyl.check_shop("https://good.example", ""))
    assert res["ok"] and res["vinyl_preorders"] == 1 and "pre-order collection" in res["note"]         # no collection: only flagged products
    patch_http(monkeypatch, vinyl, {"https://bad.example/": httpx.Response(404)})
    res = run(vinyl.check_shop("https://bad.example", ""))
    assert res["ok"] is False and "Couldn't read a Shopify catalogue" in res["error"]


def test_check_shop_endpoint_is_owner_only_and_validated(owner_client, guest_client, monkeypatch):
    async def fake(url, collection, kind="shopify"):
        return {"ok": True, "products": 1, "vinyl_preorders": 1, "currency": "GBP", "sample": ["x"], "note": ""}
    monkeypatch.setattr(vinyl, "check_shop", fake)
    assert owner_client.post("/api/owner/shops/check", json={"url": "https://a.example", "collection": "pre-orders"}).json()["ok"] is True
    assert owner_client.post("/api/owner/shops/check", json={"url": "ftp://x"}).status_code == 422
    assert owner_client.post("/api/owner/shops/check", json={"url": "https://a.example", "collection": "Bad Handle"}).status_code == 422
    assert guest_client.post("/api/owner/shops/check", json={"url": "https://a.example"}, headers={"X-Hub": "1"}).status_code == 403


# ======================================================= "Various" and other placeholder artists

@pytest.mark.parametrize("name", ["Various", "various artists", "VARIOUS ARTISTS", "[unknown]", "Unknown", "[no artist]", "[anonymous]"])
def test_placeholder_artists_are_recognised(name):
    assert content.is_junk_artist(name)


def test_real_artists_are_not_mistaken_for_placeholders():
    for name in ("Gojira", "Kiss", "The Various Arts", "Unknown Mortal Orchestra", "Anonymous Chorus"):
        assert not content.is_junk_artist(name), name
    assert content.is_junk_artist("Some Name", "89ad4ac3-39f7-470e-963a-56509c546377")               # MusicBrainz's Various Artists id


def test_you_cannot_follow_a_placeholder(owner_client):
    for name in ("Various", "Various Artists"):
        r = owner_client.post("/api/owner/artists", json={"name": name})
        assert r.status_code == 422 and "placeholder" in r.json()["detail"]
    with pytest.raises(ValueError):
        content.add_artist("various")
    assert content.list_artists() == []


def test_seeding_from_music_companion_skips_placeholders_even_when_they_rank_top(tmp_path):
    path = tmp_path / "music.sqlite"
    make_music_db(path)
    con = sqlite3.connect(path)
    con.executescript("INSERT INTO artists VALUES (99,'89ad4ac3-39f7-470e-963a-56509c546377','Various'), (98,NULL,'Various Artists');")
    con.executemany("INSERT INTO scrobbles (artist_id) VALUES (?)", [(99,)] * 5000 + [(98,)] * 3000)      # they'd out-rank every real artist
    con.commit(); con.close()
    content.seed_from_music_db(path, limit=3)
    names = [a["name"] for a in content.list_artists()]
    assert "Various" not in names and "Various Artists" not in names and len(names) == 3               # the limit is filled with real artists


def test_existing_placeholder_rows_are_purged_and_hidden():
    with db.db() as con:
        con.execute("INSERT INTO followed_artists (name, mbid, source, created_at) VALUES ('Various', '89ad4ac3-39f7-470e-963a-56509c546377', 'music-companion', 0), ('Gojira', 'g', 'manual', 0)")
    content.upsert_items("release", "musicbrainz", [{"external_id": "v", "artist": "Various", "title": "NOW Yearbook 1971", "date": "2026-10-02"},
                                                    {"external_id": "g", "artist": "Gojira", "title": "Real", "date": "2026-10-03"}], baseline=True)
    assert [i["artist"] for i in content.list_items("release")["items"]] == ["Gojira"]     # hidden even before the purge
    assert content.purge_junk() == 2                                                                                       # one artist + one item
    assert [a["name"] for a in content.list_artists()] == ["Gojira"]
    with db.db() as con:
        assert con.execute("SELECT COUNT(*) c FROM feed_items WHERE artist = 'Various'").fetchone()["c"] == 0
    assert content.purge_junk() == 0                                                                                       # idempotent


# ======================================================= artwork, formats, editions

def test_artwork_is_only_ever_taken_from_hosts_the_page_is_allowed_to_load():
    assert vinyl.safe_image("https://cdn.shopify.com/s/files/1/x/a.jpg?v=1") == "https://cdn.shopify.com/s/files/1/x/a.jpg?v=1"
    assert vinyl.safe_image("https://imagescdn.juno.co.uk/300/CS1-01A-MED.jpg")
    for bad in ("http://cdn.shopify.com/a.jpg", "https://evil.example/a.jpg", "javascript:alert(1)", "https://cdn.shopify.com.evil.example/a.jpg", "", None, 5):
        assert vinyl.safe_image(bad) == "", bad


@pytest.mark.parametrize("text,expected", [
    ("Gojira Magma - Black Vinyl LP", "LP"), ("Band - Album 2xLP", "2×LP"), ("Band Album Double LP Gatefold", "2×LP"), ('Band - Song 7"', '7"'),
    ('Band - Album 12" Vinyl', '12"'), ("Band Album Picture Disc", "Picture disc"), ("Band Album Box Set 3LP", "Box set"), ("Band Album Red Vinyl", "Vinyl"), ("purple vinyl LP", "LP"),
])
def test_format_labels(text, expected):
    assert vinyl.format_label(text) == expected


def test_edition_is_what_is_left_after_the_artist_and_album():
    assert vinyl.edition_of('Anthrax "Cursum Perficio" Ltd. Cream White Vinyl LP - PRE-ORDER') == "Ltd. Cream White Vinyl LP"
    assert vinyl.edition_of("Judas Priest - Turbo (Ltd. 40th Anniversary) - Gold Vinyl") == "Gold Vinyl"
    assert vinyl.edition_of("Gojira - Magma") == ""


def test_edition_is_read_from_the_titles_own_spelling_not_the_followed_artists_stored_name():
    """Crash Records styles a leading 'The' as a trailing '(The)' — 'edition_of' must still recognise its own artist text,
    not the differently-spelled name match_artist resolved it to, or that name is left behind as a fake 'edition'."""
    assert vinyl.edition_of('Sensational Alex Harvey Band (The) - Framed (National Album Day 2026 UK Exclusive) *Pre-Order') == ""


def test_items_carry_format_label_artwork_and_every_edition_with_its_price():
    def art(p, src):
        return {**p, "images": [{"src": src}]}
    products = [
        art(prod('Anthrax "Cursum Perficio" Ltd. Cream White Vinyl LP - PRE-ORDER', price="29.99", published="2026-09-01T00:00:00Z"), "https://cdn.shopify.com/s/files/1/a.jpg?v=1"),
        art(prod('Anthrax "Cursum Perficio" Transparent Magenta Vinyl LP - PRE-ORDER', price="27.99", published="2026-09-02T00:00:00Z"), "https://cdn.shopify.com/s/files/1/b.jpg?v=1"),
        art(prod('Saxon "Hell, Fire" Black Vinyl LP - PRE-ORDER'), "https://evil.example/tracker.png"),
    ]
    products[0]["vendor"] = "Earache Records Ltd"          # the store's own name (however it is spelled): not a label worth showing
    products[2]["vendor"] = "Silver Lining Music"
    items = {i["artist"]: i for i in vinyl.build_items(products, SHOP, FOLLOWED, currency="GBP", today=TODAY)}
    a, sx = items["Anthrax"], items["Saxon"]
    assert a["meta"]["format"] == "LP" and a["meta"]["variants"] == 2 and a["meta"]["price"] == "£27.99" and a["meta"]["label"] == ""
    assert a["meta"]["image"] == "https://cdn.shopify.com/s/files/1/a.jpg?v=1"
    assert [(e["name"], e["price"]) for e in a["meta"]["editions"]] == [("Ltd. Cream White Vinyl LP", "£29.99"), ("Transparent Magenta Vinyl LP", "£27.99")]
    assert all(e["url"].startswith("https://earache.example/products/") for e in a["meta"]["editions"])
    assert sx["meta"]["image"] == "" and sx["meta"]["label"] == "Silver Lining Music"          # an unknown image host is never stored


# ======================================================= Crash Records (a general Shopify record shop)

CRASH_SHOP = {"id": "crash-records", "name": "Crash Records", "url": "https://www.crashrecords.co.uk", "collection": "music-pre-orders", "enabled": True}
CRASH_FOLLOWED = {vinyl.key(n): n for n in ("Gorillaz", "Sam Fender", "The Sensational Alex Harvey Band", "Sepultura")}


def crash_prod(title, *, price, tags=("Vinyl", "LP (Album)", "Pre-order"), body=CRASH_BODY, vendor=None):
    p = prod(title, ptype="Music", tags=tags, price=price, body=body)
    p["vendor"] = vendor or vinyl.parse_title(title)[0]     # Crash Records' 'vendor' field is the artist, not a label
    return p


def test_crash_records_is_in_the_default_stores_and_is_shopify():
    shop = next(s for s in vinyl.DEFAULT_SHOPS if s["id"] == "crash-records")
    assert shop["enabled"] and shop.get("kind", "shopify") == "shopify" and shop["url"] == "https://www.crashrecords.co.uk" and shop["collection"] == "music-pre-orders"


def test_crash_records_products_become_items_with_real_release_dates_and_no_stray_label():
    products = [
        crash_prod("Gorillaz - Plastic Beach (Colour Blend) *Pre-Order", price="25.99"),
        crash_prod("Sam Fender - Seventeen Going Under (Clear) *Pre-Order", price="35.99"),
        crash_prod("Sensational Alex Harvey Band (The) - Framed (National Album Day 2026 UK Exclusive) *Pre-Order", price="33.99"),
        crash_prod("Sepultura - Roots *Pre Order", price="26.99", body=CRASH_BODY_ALT),
        crash_prod("Kate Bush - Hounds Of Love *Pre-Order", price="30.00"),          # not followed: dropped
    ]
    items = {i["artist"]: i for i in vinyl.build_items(products, CRASH_SHOP, CRASH_FOLLOWED, currency="GBP", today=TODAY)}
    assert set(items) == {"Gorillaz", "Sam Fender", "The Sensational Alex Harvey Band", "Sepultura"}
    g, sah, sep = items["Gorillaz"], items["The Sensational Alex Harvey Band"], items["Sepultura"]
    assert g["title"] == "Plastic Beach (Colour Blend)" and g["date"] == "2026-09-25" and g["subtitle"] == "LP · £25.99 · Crash Records"
    assert sah["title"] == "Framed (National Album Day 2026 UK Exclusive)" and sah["meta"]["label"] == ""    # matched despite the title's '(The)' styling, and no fake label left behind
    assert sah["meta"]["editions"] == [] or sah["meta"]["editions"][0]["name"] == "Standard"                  # a single edition, not the mis-parsed artist name
    assert sep["date"] == "2027-01-22"                                                                        # the second real-world wording of the release-date sentence


def test_crash_records_check_and_fetch_use_the_normal_shopify_path(monkeypatch):
    """Crash Records is an ordinary Shopify store (unlike Juno): the existing fetch/check code needs nothing special for it."""
    content.add_artist("Gorillaz")
    routes = {**shop_routes({"www.crashrecords.co.uk": [crash_prod("Gorillaz - Plastic Beach (Colour Blend) *Pre-Order", price="25.99")]})}
    patch_http(monkeypatch, vinyl, routes)
    out = run(vinyl.widget.fetch(with_shops(CRASH_SHOP)))
    assert out["stores"] == 1 and out["found"] == 1
    assert [i["title"] for i in content.list_items("vinyl")["items"]] == ["Plastic Beach (Colour Blend)"]
    res = run(vinyl.check_shop("https://www.crashrecords.co.uk", "music-pre-orders"))
    assert res["ok"] and res["vinyl_preorders"] == 1


# ======================================================= Juno (HTML listing, not Shopify)

JUNO = {"id": "juno", "name": "Juno", "url": "https://www.juno.example", "kind": "juno", "collection": "metal", "enabled": True}
JUNO_FOLLOWED = {vinyl.key(n): n for n in ("Brutal Truth", "Lizzy Borden", "Death Void Terror", "Goetia")}
FIXTURE = (__import__("pathlib").Path(__file__).parent / "fixtures" / "juno_preorders.html").read_text(encoding="utf8")
ROBOTS = "User-agent: *\nCrawl-delay: 5\nDisallow: /cart/\nDisallow: /api/\n"


def test_juno_listing_page_is_parsed_from_real_markup():
    products, last = vinyl.parse_juno_page(FIXTURE, "metal")
    assert last == 3 and len(products) == 4                                     # the record with no price (sold out) is skipped
    by = {p["_artist"]: p for p in products}
    bt = by["BRUTAL TRUTH"]
    assert (bt["_album"], bt["_edition"], bt["_label"], bt["_date"]) == ("Kill Trend Suicide", "purple vinyl LP", "Relapse US", "2026-09-25")
    assert bt["variants"] == [{"price": "18.25", "available": True}] and bt["_url"] == "https://www.juno.co.uk/products/brutal-truth-kill-trend-suicide-vinyl/1174158-01/"
    assert bt["images"] == [{"src": "https://imagescdn.juno.co.uk/300/CS1174158-01A-MED.jpg"}]
    assert by["DEATH VOID TERROR"]["_date"] is None                              # no release date given -> none invented
    assert by["LIZZY BORDEN"]["_edition"] == "'blood moon' swirl vinyl 2xLP" and vinyl.is_vinyl(by["LIZZY BORDEN"])
    assert not vinyl.is_vinyl(by["GOETIA"])                                      # CDs are not vinyl
    assert vinyl.parse_juno_page("<html>nothing here</html>", "metal") == ([], 1)


def test_juno_dates():
    assert vinyl.juno_date("est. release 25 Sep 26") == "2026-09-25" and vinyl.juno_date("Cat: G 006. Rel:\xa025 Sep 26") == "2026-09-25"
    assert vinyl.juno_date("Rel: 31 Feb 26") is None and vinyl.juno_date("Rel: 5 Foo 26") is None and vinyl.juno_date("") is None


def test_juno_products_become_items_like_any_other_store():
    products, _ = vinyl.parse_juno_page(FIXTURE, "metal")
    items = {i["artist"]: i for i in vinyl.build_items(products, JUNO, JUNO_FOLLOWED, currency="GBP", today=TODAY)}
    assert set(items) == {"Brutal Truth", "Lizzy Borden", "Death Void Terror"}      # Goetia is on CD only
    bt = items["Brutal Truth"]
    assert bt["title"] == "Kill Trend Suicide" and bt["date"] == "2026-09-25" and bt["subtitle"] == "LP · £18.25 · Juno"
    assert bt["url"].startswith("https://www.juno.co.uk/products/") and bt["meta"]["label"] == "Relapse US" and bt["meta"]["image"].startswith("https://imagescdn.juno.co.uk/")
    assert items["Lizzy Borden"]["meta"]["format"] == "2×LP" and items["Death Void Terror"]["date"] is None


def juno_routes(pages_by_section, seen=None, robots=ROBOTS):
    def page(req):
        if seen is not None:
            seen.append(req.url.path)
        parts = [x for x in req.url.path.split("/") if x]                           # ['metal', 'preorders', '2']
        n = int(parts[2]) if len(parts) > 2 else 1
        html = pages_by_section.get(parts[0], {}).get(n, "<html></html>")
        return httpx.Response(200, text=html)
    routes = {"https://www.juno.example/robots.txt": httpx.Response(200, text=robots)}
    for section in pages_by_section:
        routes[f"https://www.juno.example/{section}/preorders/"] = page
    return routes


def test_juno_crawl_walks_every_page_of_each_section_obeying_crawl_delay_and_dedupes(monkeypatch):
    seen, sleeps = [], []
    async def nap(seconds):
        sleeps.append(seconds)
    pages = {"metal": {1: FIXTURE, 2: FIXTURE, 3: FIXTURE}, "rock": {1: FIXTURE}}      # rock repeats the same products: one record, not two
    patch_http(monkeypatch, vinyl, juno_routes(pages, seen))

    async def go():
        async with httpx.AsyncClient() as client:
            return await vinyl.fetch_juno(client, {**JUNO, "collection": "metal,rock"}, sleep=nap)
    got = run(go())
    assert seen == ["/metal/preorders/", "/metal/preorders/2/", "/metal/preorders/3/", "/rock/preorders/"]
    assert sleeps == [5.0, 5.0, 5.0]                                                    # robots.txt says Crawl-delay: 5 — between pages, none before the first
    assert len(got) == 4                                                                # 4 distinct products however many pages repeat them


def test_juno_crawl_never_goes_past_max_pages_and_never_hammers_when_robots_is_silent(monkeypatch):
    seen, sleeps = [], []
    async def nap(seconds):
        sleeps.append(seconds)
    patch_http(monkeypatch, vinyl, juno_routes({"metal": {1: FIXTURE, 2: FIXTURE, 3: FIXTURE}}, seen, robots=""))

    async def go():
        async with httpx.AsyncClient() as client:
            return await vinyl.fetch_juno(client, JUNO, max_pages=2, sleep=nap)
    run(go())
    assert seen == ["/metal/preorders/", "/metal/preorders/2/"] and sleeps == [2.0]         # a floor of 2s even with no Crawl-delay


def test_juno_crawl_refuses_pages_robots_txt_disallows(monkeypatch):
    patch_http(monkeypatch, vinyl, juno_routes({"metal": {1: FIXTURE}}, robots="User-agent: *\nDisallow: /metal/\n"))

    async def go():
        async with httpx.AsyncClient() as client:
            return await vinyl.fetch_juno(client, JUNO)
    with pytest.raises(RuntimeError, match="robots.txt"):
        run(go())


def test_juno_is_read_at_most_once_a_day_and_again_when_its_sections_change(monkeypatch):
    for n in ("Brutal Truth", "Lizzy Borden"):
        content.add_artist(n)
    seen = []
    patch_http(monkeypatch, vinyl, juno_routes({"metal": {1: FIXTURE, 2: "<html></html>"}, "rock": {1: FIXTURE}}, seen))
    async def nap(seconds):
        pass
    monkeypatch.setattr(vinyl, "asyncio", SimpleNamespace(sleep=nap))
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(vinyl, "time", SimpleNamespace(time=lambda: clock["now"]))
    cache = {"data": None}
    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": cache["data"]})
    s = with_shops(JUNO)

    out = run(vinyl.widget.fetch(s)); cache["data"] = out
    assert out["stores"] == 1 and out["found"] == 2 and out["crawled"]["juno"] == {"at": 1_800_000_000, "sig": "metal"}
    first = len(seen)
    assert first > 0
    clock["now"] += 3 * 3600                                                            # the scheduler comes round again 3 hours later…
    out = run(vinyl.widget.fetch(s)); cache["data"] = out
    assert len(seen) == first and out["stores"] == 1 and out["found"] == 0             # …Juno is not read again, and nothing is lost
    assert len(content.list_items("vinyl")["items"]) == 2

    clock["now"] += 22 * 3600                                                           # a day on: read again
    run(vinyl.widget.fetch(s)); assert len(seen) == first * 2
    changed = with_shops({**JUNO, "collection": "metal,rock"})                          # sections edited in Settings: read again straight away
    before = len(seen)
    run(vinyl.widget.fetch(changed)); assert len(seen) > before


def test_juno_failure_is_reported_without_touching_other_stores_or_its_own_items(monkeypatch):
    content.add_artist("Brutal Truth"); content.add_artist("Gojira")
    routes = {**shop_routes({"earache.example": [prod('Gojira "Magma" Vinyl - PRE-ORDER')]}), "https://www.juno.example/": httpx.Response(503)}
    patch_http(monkeypatch, vinyl, routes)
    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": None})
    out = run(vinyl.widget.fetch(with_shops(SHOP, JUNO)))
    assert out["stores"] == 1 and out["errors"] == ["Juno: HTTP 503"] and "juno" not in out["crawled"]
    assert [i["title"] for i in content.list_items("vinyl")["items"]] == ["Magma"]


def test_juno_settings_are_validated_and_the_defaults_are_valid():
    ok = vinyl.widget.merge_settings({}, {"shops": [{"name": "Juno", "url": "https://www.juno.co.uk", "kind": "juno", "collection": " metal, rock ,punk-hardcore "}]})
    assert ok["shops"][0]["collection"] == "metal,rock,punk-hardcore" and ok["shops"][0]["kind"] == "juno"
    for bad in ({"url": "https://evil.example", "collection": "metal"}, {"url": "https://www.juno.co.uk", "collection": ""}, {"url": "https://www.juno.co.uk", "collection": "Metal!"},
                {"url": "https://www.juno.co.uk", "collection": ",".join(f"s{i}" for i in range(9))}, {"url": "https://www.juno.co.uk", "collection": "metal", "kind": "wordpress"}):
        with pytest.raises(ValueError):
            vinyl.widget.merge_settings({}, {"shops": [{"name": "Juno", "kind": bad.get("kind", "juno"), **{k: v for k, v in bad.items() if k != "kind"}}]})
    assert vinyl.widget.merge_settings({}, {"shops": vinyl.DEFAULT_SHOPS})["shops"]                 # what ships must itself pass validation
    juno = next(s for s in vinyl.DEFAULT_SHOPS if s["id"] == "juno")
    assert juno["enabled"] and juno["kind"] == "juno" and "metal" in juno["collection"] and juno["id"] in REAL_COOL_OFF      # on, but left alone until its cooling-off ends


def test_check_a_juno_section(monkeypatch):
    patch_http(monkeypatch, vinyl, {"https://www.juno.example/metal/preorders/": httpx.Response(200, text=FIXTURE)})
    res = run(vinyl.check_shop("https://www.juno.example", "metal,rock", "juno"))
    assert res["ok"] and res["products"] == 4 and res["vinyl_preorders"] == 3 and res["currency"] == "GBP" and "3 pages" in res["note"] and res["sample"][0].startswith("BRUTAL TRUTH")
    patch_http(monkeypatch, vinyl, {"https://www.juno.example/": httpx.Response(500)})
    assert run(vinyl.check_shop("https://www.juno.example", "metal", "juno"))["ok"] is False


def test_check_endpoint_accepts_juno_sections_but_not_a_list_for_shopify(owner_client, monkeypatch):
    async def fake(url, collection, kind="shopify"):
        return {"ok": True, "kind": kind, "collection": collection, "products": 0, "vinyl_preorders": 0, "currency": "GBP", "sample": [], "note": ""}
    monkeypatch.setattr(vinyl, "check_shop", fake)
    r = owner_client.post("/api/owner/shops/check", json={"url": "https://www.juno.co.uk", "collection": "metal,rock", "kind": "juno"})
    assert r.status_code == 200 and r.json()["kind"] == "juno" and r.json()["collection"] == "metal,rock"
    assert owner_client.post("/api/owner/shops/check", json={"url": "https://a.example", "collection": "metal,rock"}).status_code == 422
    assert owner_client.post("/api/owner/shops/check", json={"url": "https://a.example", "kind": "wordpress"}).status_code == 422


# ======================================================= Confirmed Pre-orders: a hand-set release date

def test_a_release_date_set_by_hand_survives_the_next_store_sync(owner_client):
    item = {"external_id": "earache:lamb-of-god:sacrament", "artist": "Lamb Of God", "title": "Sacrament", "url": "https://earache.example/x", "date": None, "meta": {}}
    content.upsert_items("vinyl", "earache", [item], baseline=True)
    iid = content.list_items("vinyl")["items"][0]["id"]
    content.set_status(iid, "purchased")
    assert owner_client.patch(f"/api/owner/items/{iid}/date", json={"date": "2026-11-27"}).status_code == 200

    content.upsert_items("vinyl", "earache", [item], baseline=False)            # the store still says TBC
    assert content.list_purchased("vinyl")[0]["date"] == "2026-11-27"            # the hand-set date stays

    owner_client.patch(f"/api/owner/items/{iid}/date", json={"date": None})      # back to TBC by hand…
    content.upsert_items("vinyl", "earache", [{**item, "date": "2026-12-04"}], baseline=False)
    assert content.list_purchased("vinyl")[0]["date"] == "2026-12-04"            # …so a date the store publishes comes through again


def test_store_dates_still_update_when_nobody_has_set_one():
    item = {"external_id": "earache:x:y", "artist": "X", "title": "Y", "url": "https://earache.example/y", "date": None, "meta": {}}
    content.upsert_items("vinyl", "earache", [item], baseline=True)
    content.upsert_items("vinyl", "earache", [{**item, "date": "2027-01-15"}], baseline=False)
    assert content.list_items("vinyl")["items"][0]["date"] == "2027-01-15"


# ======================================================= politeness: pacing, refusals and resting stores

def paced(monkeypatch):
    """Record the pauses instead of taking them."""
    sleeps = []
    async def nap(seconds):
        sleeps.append(seconds)
    monkeypatch.setattr(vinyl, "asyncio", SimpleNamespace(sleep=nap))
    return sleeps


def counting(routes, seen):
    """Wrap every route so each request is recorded (path + page)."""
    def wrap(resp):
        def handler(req):
            seen.append((req.url.host, req.url.path, req.url.params.get("page")))
            return resp(req) if callable(resp) else resp
        return handler
    return {k: wrap(v) for k, v in routes.items()}


def test_shopify_stores_space_out_and_robots_txt_is_cached(monkeypatch):
    content.add_artist("Gojira")
    other = {**SHOP, "id": "other", "name": "Other", "url": "https://other.example"}
    seen = []
    routes = shop_routes({"earache.example": [prod('Gojira "Magma" Vinyl - PRE-ORDER')], "other.example": []})
    patch_http(monkeypatch, vinyl, counting(routes, seen))
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(vinyl, "time", SimpleNamespace(time=lambda: clock["now"]))
    sleeps = paced(monkeypatch)
    run(vinyl.widget.fetch(with_shops(SHOP, other)))
    # Cold run: each store reads robots.txt then pauses ROBOTS_GAP before .atom, and Shopify stores pause SHOPIFY_STORE_GAP between stores
    assert sleeps == [vinyl.ROBOTS_GAP, vinyl.SHOPIFY_STORE_GAP, vinyl.ROBOTS_GAP]
    assert vinyl.ROBOTS_GAP >= 10 and vinyl.SHOPIFY_STORE_GAP >= 15
    assert [p for _, p, _ in seen] == ["/robots.txt", "/collections/pre-orders.atom", "/robots.txt", "/collections/pre-orders.atom"]

    # Subsequent run within 7 days uses cached robots.txt (no /robots.txt requests, no ROBOTS_GAP sleep)
    seen.clear(); sleeps.clear()
    clock["now"] += 12 * 3600
    run(vinyl.widget.fetch(with_shops(SHOP, other)))
    assert [p for _, p, _ in seen] == ["/collections/pre-orders.atom", "/collections/pre-orders.atom"]
    assert sleeps == [vinyl.SHOPIFY_STORE_GAP]

    # After 7 days robots.txt is refreshed once
    seen.clear(); sleeps.clear()
    clock["now"] += vinyl.ROBOTS_TTL + 60
    run(vinyl.widget.fetch(with_shops(SHOP, other)))
    assert [p for _, p, _ in seen] == ["/robots.txt", "/collections/pre-orders.atom", "/robots.txt", "/collections/pre-orders.atom"]
    assert sleeps == [vinyl.ROBOTS_GAP, vinyl.SHOPIFY_STORE_GAP, vinyl.ROBOTS_GAP]


def test_shopify_feed_requests_never_echo_robots_cookies(monkeypatch):
    seen_cookies = []
    def robots(req):
        return httpx.Response(200, text="", headers={"Set-Cookie": "_shopify_essential=abc; Path=/; HttpOnly"})
    def atom(req):
        seen_cookies.append(req.headers.get("cookie"))
        return httpx.Response(200, text=atom_feed([prod('Gojira "Magma" Vinyl - PRE-ORDER')]))
    patch_http(monkeypatch, vinyl, {"https://earache.example/robots.txt": robots, "https://earache.example/collections/": atom})
    paced(monkeypatch)
    out = run(vinyl.widget.fetch(with_shops(SHOP)))
    assert out["stores"] == 1 and seen_cookies == [None]


def test_a_crawl_delay_longer_than_ours_is_obeyed(monkeypatch):
    routes = shop_routes({"earache.example": []}, robots="User-agent: *\nCrawl-delay: 30\n")
    patch_http(monkeypatch, vinyl, routes)
    sleeps = paced(monkeypatch)
    async def go():
        async with httpx.AsyncClient() as client:
            return await vinyl.fetch_shopify_atom(client, SHOP, sleep=lambda s: _rec_sleep(sleeps, s))
    async def _rec_sleep(buf, s):
        buf.append(s)
    run(go())
    assert sleeps == [30.0]


def test_rolling_atom_window_keeps_active_items_and_expires_old_ones(monkeypatch):
    content.add_artist("Gojira"); content.add_artist("Ghost"); content.add_artist("Anthrax")
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(vinyl, "time", SimpleNamespace(time=lambda: clock["now"]))
    old_seen = int(clock["now"]) - (vinyl.EXPIRED_UNDATED_DAYS + 2) * 86400
    with db.db() as con:
        for ext, art, title, d, st, seen_at in [
            ("earache:ghost:old-rel", "Ghost", "Released Long Ago", (date.today() - timedelta(days=vinyl.EXPIRED_RELEASE_DAYS + 5)).isoformat(), "seen", int(clock["now"])),
            ("earache:ghost:recent-rel", "Ghost", "Released Yesterday", (date.today() - timedelta(days=1)).isoformat(), "seen", int(clock["now"])),
            ("earache:ghost:old-undated", "Ghost", "Stale Undated", None, "seen", old_seen),
            ("earache:ghost:fresh-undated", "Ghost", "Fresh Undated", None, "seen", int(clock["now"]) - 5 * 86400),
            ("earache:anthrax:pinned-old", "Anthrax", "Pinned Forever", (date.today() - timedelta(days=60)).isoformat(), "pinned", old_seen),
            ("earache:anthrax:bought-old", "Anthrax", "Purchased Forever", (date.today() - timedelta(days=60)).isoformat(), "purchased", old_seen),
        ]:
            con.execute("INSERT INTO feed_items (kind, source, external_id, artist, title, subtitle, url, date, meta, status, first_seen, last_seen) "
                        "VALUES ('vinyl', 'earache', ?, ?, ?, '', 'https://earache.example/x', ?, '{}', ?, ?, ?)",
                        (ext, art, title, d, st, seen_at, seen_at))

    # Full 25-entry Atom feed (complete=False): active items stay, expired items are pruned, pinned & purchased survive
    page = [prod('Gojira "Magma" Vinyl - PRE-ORDER')] + [prod(f"Filler {i} - Vinyl - PRE-ORDER") for i in range(vinyl.ATOM_LIMIT - 1)]
    patch_http(monkeypatch, vinyl, shop_routes({"earache.example": page}))
    out = run(vinyl.widget.fetch(with_shops(SHOP)))
    assert out["stores"] == 1 and out["found"] == 1
    titles = {i["title"] for i in content.list_items("vinyl")["items"]}
    assert titles == {"Magma", "Released Yesterday", "Fresh Undated", "Pinned Forever"}
    assert [p["title"] for p in content.list_purchased("vinyl")] == ["Purchased Forever"]


def test_a_store_that_refuses_rests_for_longer_each_time_even_through_recheck_and_recovers(monkeypatch, caplog):
    content.add_artist("Gojira")
    seen = []
    state = {"code": 429}
    def atom_resp(req):
        return httpx.Response(state["code"], text="local_rate_limited" if state["code"] == 429 else atom_feed([prod('Gojira "Magma" Vinyl - PRE-ORDER')]),
                              headers={"server": "cloudflare", "retry-after": "60", "cf-ray": "abc123-MAN", "content-type": "text/plain" if state["code"] == 429 else "application/atom+xml"})
    routes = {"https://earache.example/robots.txt": httpx.Response(200, text=""), "https://earache.example/collections/": atom_resp}
    patch_http(monkeypatch, vinyl, counting(routes, seen))
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(vinyl, "time", SimpleNamespace(time=lambda: clock["now"]))
    s = with_shops(SHOP)
    day = 86400

    with pytest.raises(RuntimeError, match="Earache: too many requests"):
        run(vinyl.widget.fetch(s))                                                       # the only store refused: a real error
    assert "server=cloudflare retry-after=60 cf-ray=abc123-MAN body='local_rate_limited'" in caplog.text
    rest = db.get_settings(vinyl.REST_KEY)["earache"]
    assert rest["n"] == 1 and rest["until"] == clock["now"] + day - 7200 and rest["via"] == vinyl.SHOPIFY_REST_VIA
    asked = len(seen)
    clock["now"] += 3600                                                                 # a Recheck (or the scheduler's failure retry) an hour later…
    out = run(vinyl.widget.fetch({**s, "_forced": True}))
    assert len(seen) == asked and out["resting"] == ["Earache"] and out["errors"] == []  # …doesn't ask again

    clock["now"] += day                                                                  # next day: asked again, refused again → 2 days
    with pytest.raises(RuntimeError):
        run(vinyl.widget.fetch(s))
    assert db.get_settings(vinyl.REST_KEY)["earache"] == {"n": 2, "until": int(clock["now"] + 2 * day - 7200), "blocked": False, "via": vinyl.SHOPIFY_REST_VIA}
    for _ in range(4):                                                                   # keeps refusing: capped at a week
        clock["now"] += vinyl.REST_DAYS_MAX * day
        with pytest.raises(RuntimeError):
            run(vinyl.widget.fetch(s))
    assert db.get_settings(vinyl.REST_KEY)["earache"]["until"] == int(clock["now"] + vinyl.REST_DAYS_MAX * day - 7200)

    state["code"] = 200
    clock["now"] += vinyl.REST_DAYS_MAX * day
    assert run(vinyl.widget.fetch(s))["found"] == 1
    assert db.get_settings(vinyl.REST_KEY) == {}                                         # a full read clears the rest


def test_stale_products_json_rest_entries_are_cleared_for_atom_reader(monkeypatch):
    content.add_artist("Gojira")
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(vinyl, "time", SimpleNamespace(time=lambda: clock["now"]))
    db.put_settings(vinyl.REST_KEY, {"earache": {"n": 5, "until": int(clock["now"] + 5 * 86400), "blocked": False}})
    patch_http(monkeypatch, vinyl, shop_routes({"earache.example": [prod('Gojira "Magma" Vinyl - PRE-ORDER')]}))
    out = run(vinyl.widget.fetch(with_shops(SHOP)))
    assert out["stores"] == 1 and out["found"] == 1 and out["resting"] == []
    assert db.get_settings(vinyl.REST_KEY) == {}


def test_wix_runs_at_most_once_per_day_and_schedule_is_overnight(monkeypatch):
    assert (vinyl.widget.interval, vinyl.widget.daily_at, vinyl.widget.min_interval) == (24 * 3600, "04:30", 6 * 3600)
    content.add_artist("Gojira")
    seen = []
    wix_shop = {"id": "nesi-media", "name": "Nesi Media", "url": "https://www.nesi.example", "kind": "wix", "collection": "", "enabled": True}
    sitemap = '<urlset><url><loc>https://www.nesi.example/product-page/gojira-magma-lp</loc><lastmod>2026-12-01</lastmod></url></urlset>'
    product_html = '<script type="application/ld+json">{"@type":"Product","name":"Gojira - Magma Vinyl LP","offers":{"price":"250","priceCurrency":"HKD","availability":"https://schema.org/InStock"}}</script>'
    routes = {
        "https://www.nesi.example/robots.txt": httpx.Response(200, text=""),
        "https://www.nesi.example/store-products-sitemap.xml": httpx.Response(200, text=sitemap),
        "https://www.nesi.example/product-page/": httpx.Response(200, text=product_html),
    }
    patch_http(monkeypatch, vinyl, counting(routes, seen))
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(vinyl, "time", SimpleNamespace(time=lambda: clock["now"]))
    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": None})
    out = run(vinyl.widget.fetch(with_shops(wix_shop)))
    assert out["stores"] == 1 and out["found"] == 1
    first_calls = len(seen)
    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": out})
    clock["now"] += 12 * 3600
    out2 = run(vinyl.widget.fetch(with_shops(wix_shop)))
    assert out2["stores"] == 1 and len(seen) == first_calls                              # 12h later: Wix skipped without re-crawling
    clock["now"] += 13 * 3600
    run(vinyl.widget.fetch(with_shops(wix_shop)))
    assert len(seen) > first_calls                                                       # >24h later: crawled again


def test_a_long_retry_after_is_honoured_over_the_daily_rest(monkeypatch):
    patch_http(monkeypatch, vinyl, {**shop_routes({"earache.example": []}), "https://earache.example/collections/": httpx.Response(429, headers={"Retry-After": str(3 * 86400)})})
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(vinyl, "time", SimpleNamespace(time=lambda: clock["now"]))
    with pytest.raises(RuntimeError):
        run(vinyl.widget.fetch(with_shops(SHOP)))
    assert db.get_settings(vinyl.REST_KEY)["earache"]["until"] == clock["now"] + 3 * 86400


def test_an_outage_is_not_a_refusal_and_does_not_rest_the_store(monkeypatch):
    patch_http(monkeypatch, vinyl, {**shop_routes({"earache.example": []}), "https://earache.example/collections/": httpx.Response(503)})
    with pytest.raises(RuntimeError, match="Earache: HTTP 503"):
        run(vinyl.widget.fetch(with_shops(SHOP)))
    assert db.get_settings(vinyl.REST_KEY) == {}


@pytest.mark.parametrize("robots", [httpx.Response(403, headers={"cf-mitigated": "challenge"}, text="Just a moment..."), httpx.Response(401), httpx.Response(429)])
def test_a_robots_txt_that_turns_us_away_means_leave_the_site_alone_for_a_week(monkeypatch, robots):
    seen = []
    routes = {"https://www.juno.example/robots.txt": robots, "https://www.juno.example/metal/preorders/": httpx.Response(200, text=FIXTURE)}
    patch_http(monkeypatch, vinyl, counting(routes, seen))
    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": None})
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(vinyl, "time", SimpleNamespace(time=lambda: clock["now"]))
    with pytest.raises(RuntimeError, match="Juno: blocks automated readers"):
        run(vinyl.widget.fetch(with_shops(JUNO)))
    assert [path for _, path, _ in seen] == ["/robots.txt"]                              # never went past robots.txt
    assert db.get_settings(vinyl.REST_KEY)["juno"]["until"] == clock["now"] + vinyl.REST_DAYS_MAX * 86400 - 7200
    assert db.get_settings(vinyl.ROBOTS_KEY) == {}                                       # refused robots.txt is never cached


def test_a_shopify_store_whose_robots_txt_disallows_the_catalogue_is_not_read(monkeypatch):
    seen = []
    routes = {**shop_routes({"earache.example": [prod('Gojira "Magma" Vinyl - PRE-ORDER')]}), "https://earache.example/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /collections/\n")}
    patch_http(monkeypatch, vinyl, counting(routes, seen))
    with pytest.raises(RuntimeError, match="Earache: blocks automated readers"):
        run(vinyl.widget.fetch(with_shops(SHOP)))
    assert [path for _, path, _ in seen] == ["/robots.txt"]
    res = run(vinyl.check_shop("https://earache.example", "pre-orders"))
    assert not res["ok"] and "robots.txt" in res["error"]


def test_a_store_cooling_off_gets_no_requests_at_all_until_its_date(monkeypatch):
    seen = []
    patch_http(monkeypatch, vinyl, counting(juno_routes({"metal": {1: FIXTURE}}), seen))
    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": None})
    monkeypatch.setattr(vinyl, "COOL_OFF", {"juno": date(2999, 1, 1)})
    out = run(vinyl.widget.fetch(with_shops(JUNO)))
    assert seen == [] and out["resting"] == ["Juno"] and out["errors"] == []


def test_a_blocked_store_is_reported_once_then_checked_quietly_each_week_until_it_opens(monkeypatch):
    content.add_artist("Brutal Truth")
    seen = []
    state = {"robots": httpx.Response(403, headers={"cf-mitigated": "challenge"})}
    routes = juno_routes({"metal": {1: FIXTURE}})
    routes["https://www.juno.example/robots.txt"] = lambda req: state["robots"]
    patch_http(monkeypatch, vinyl, counting(routes, seen))
    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": None})
    monkeypatch.setattr(vinyl, "COOL_OFF", {})
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(vinyl, "time", SimpleNamespace(time=lambda: clock["now"]))
    s, week = with_shops(SHOP, JUNO), vinyl.REST_DAYS_MAX * 86400
    patch_routes = {**shop_routes({"earache.example": []}), **routes}
    patch_http(monkeypatch, vinyl, counting(patch_routes, seen))

    assert run(vinyl.widget.fetch(s))["errors"] == ["Juno: blocks automated readers"]      # the first time: said out loud
    for _ in range(3):
        clock["now"] += 86400                                                               # daily passes in between: Juno not asked
        assert run(vinyl.widget.fetch(s))["resting"] == ["Juno"]
    juno_asks = lambda: [p for h, p, _ in seen if h == "www.juno.example"]
    assert juno_asks() == ["/robots.txt"]
    clock["now"] += week
    out = run(vinyl.widget.fetch(s))
    assert out["errors"] == [] and out["resting"] == ["Juno"] and juno_asks() == ["/robots.txt"] * 2   # a week on: one robots.txt, no alert

    state["robots"] = httpx.Response(200, text=ROBOTS)                                      # Juno lets us in
    clock["now"] += week
    out = run(vinyl.widget.fetch(s))
    assert out["errors"] == [] and out["resting"] == [] and "/metal/preorders/" in juno_asks()
    assert db.get_settings(vinyl.REST_KEY) == {}


# ======================================================= Backstage Rock Shop, Svart Records, Plastic Head

def test_backstage_rock_shop_matches_vendor_and_comma_editions(monkeypatch):
    content.add_artist("Children of Bodom")
    backstage = next(s for s in vinyl.DEFAULT_SHOPS if s["id"] == "backstage-rock-shop")
    assert backstage["enabled"] and backstage["collection"] == "children-of-bodom"
    products = [
        {**prod("A Chapter Called Children of Bodom – The Final Show in Helsinki Ice Hall 2019, Black 2LP Vinyl", ptype="Vinyl", price="34.90"),
         "vendor": "Children of Bodom"},
        {**prod("Follow The Reaper, Ltd Blue Vinyl", ptype="Vinyl", price="29.90"),
         "vendor": "Children of Bodom"},
        {**prod("Blooddrunk, Jewel Case CD", ptype="CD", price="15.90"),
         "vendor": "Children of Bodom"},
        {**prod("Death Wants You, T-Shirt", ptype="T-Shirt", price="25.00"),
         "vendor": "Children of Bodom"},
    ]
    patch_http(monkeypatch, vinyl, shop_routes({"www.backstagerockshop.com": products}, currency="EUR"))
    out = run(vinyl.widget.fetch(with_shops(backstage)))
    assert out["stores"] == 1 and out["found"] == 2
    by_title = {i["title"]: i for i in content.list_items("vinyl")["items"]}
    assert set(by_title) == {"A Chapter Called Children of Bodom – The Final Show in Helsinki Ice Hall 2019", "Follow The Reaper"}
    assert by_title["Follow The Reaper"]["meta"]["editions"][0]["name"] == "Ltd Blue Vinyl"
    assert by_title["Follow The Reaper"]["meta"]["price"] == "€29.90"


SVART_HTML = """<html><body>
<div class="product_container_inner">
  <a href="/en/product/children-of-bodom-follow-the-reaper/15099">
    <div class="product_container_image"><img data-src="/pictures/thumbs240b/cob-ftr.jpg" src="/media/kuvatulossa.png"/></div>
    <p class="product_container_format">Children of Bodom<br/>Pre-order item - release date March 25</p>
    <p class="product_container_name">Children of Bodom - Follow The Reaper</p>
  </a>
  <div class="price">From 29,90 €</div>
</div>
<div class="product_container_inner">
  <a href="/en/product/arckanum-fenris-kindir/15074">
    <div class="product_container_image"><img data-src="/media/kuvatulossa.png" src="/media/kuvatulossa.png"/></div>
    <p class="product_container_format">Arckanum<br/>Pre-order item - release date April 2, 2027</p>
    <p class="product_container_name">Arckanum - Fenris Kindir</p>
  </a>
  <div class="price">26,00 €</div>
</div>
<div class="product_container_inner">
  <a href="/en/product/children-of-bodom-t-shirt/15010">
    <p class="product_container_format">Children of Bodom<br/>Pre-order item - release date March 25</p>
    <p class="product_container_name">Children of Bodom - Reaper T-Shirt</p>
  </a>
  <div class="price">25,00 €</div>
</div>
<div class="product_container_inner">
  <a href="/en/product/children-of-bodom-hatebreeder-cd/15011">
    <p class="product_container_format">Children of Bodom<br/>Pre-order item - release date March 25</p>
    <p class="product_container_name">Children of Bodom - Hatebreeder CD</p>
  </a>
  <div class="price">15,00 €</div>
</div>
<div class="product_container_inner">
  <a href="/en/product/gojira-magma/15012">
    <p class="product_container_format">Gojira<br/>LP</p>
    <p class="product_container_name">Gojira - Magma</p>
  </a>
  <div class="price">28,00 €</div>
</div>
</body></html>"""


def test_svart_records_parses_preorders_dates_and_throttles_daily(monkeypatch):
    dec = date(2026, 12, 4)
    assert vinyl.svart_date("Pre-order item - release date April 2, 2027", dec) == "2027-04-02"
    assert vinyl.svart_date("Pre-order item - release date March 25", dec) == "2027-03-25"
    assert vinyl.svart_date("Pre-order item - release date December 18", dec) == "2026-12-18"

    prods, total = vinyl.parse_svart_page(SVART_HTML, dec)
    assert total == 5 and len(prods) == 2
    assert prods[0]["_artist"] == "Children of Bodom" and prods[0]["_album"] == "Follow The Reaper"
    assert prods[0]["images"] == [{"src": "https://www.svartrecords.com/pictures/thumbs240b/cob-ftr.jpg"}]
    assert prods[1]["images"] == []                                                       # placeholder skipped

    content.add_artist("Children of Bodom")
    svart = next(s for s in vinyl.DEFAULT_SHOPS if s["id"] == "svart-records")
    seen = []
    routes = {"https://www.svartrecords.com/robots.txt": httpx.Response(200, text=""),
              "https://www.svartrecords.com/en/": httpx.Response(200, text=SVART_HTML)}
    patch_http(monkeypatch, vinyl, counting(routes, seen))
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(vinyl, "time", SimpleNamespace(time=lambda: clock["now"]))
    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": None})
    out = run(vinyl.widget.fetch(with_shops(svart)))
    assert out["stores"] == 1 and out["found"] == 1
    assert [i["title"] for i in content.list_items("vinyl")["items"]] == ["Follow The Reaper"]

    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": out})
    clock["now"] += 12 * 3600
    before = len(seen)
    run(vinyl.widget.fetch(with_shops(svart)))
    assert len(seen) == before                                                            # 24h throttle skips second 12h run

    res = run(vinyl.check_shop("https://www.svartrecords.com", "", "svart"))
    assert res["ok"] and res["products"] == 5 and res["vinyl_preorders"] == 2 and res["currency"] == "EUR"

    patch_http(monkeypatch, vinyl, {"https://www.svartrecords.com/robots.txt": httpx.Response(200, text=""),
                                    "https://www.svartrecords.com/en/": httpx.Response(200, text="<html>empty</html>")})
    async def empty_svart():
        async with httpx.AsyncClient() as c:
            return await vinyl.fetch_svart(c, svart, today=dec)
    with pytest.raises(RuntimeError, match="layout changed"):
        run(empty_svart())


def _ph_html(page: int, total_pages: int, items_html: str) -> str:
    return (
        f'<html><body><form action="/music/pre-orders" method="post">'
        f'<input type="hidden" name="__VIEWSTATE" value="vs{page}"/>'
        f'<input type="hidden" name="ctl00$newsearch" value=""/>'
        f'<select name="ctl00$ContentPlaceHolder1$DropDownListSort"><option selected="selected" value=""></option><option value="LATEST">LATEST</option></select>'
        f'<span id="ctl00_ContentPlaceHolder1_lblTotalPages">{total_pages}</span>'
        f'{items_html}</form></body></html>'
    )


PH_P1 = _ph_html(1, 2, """
<div class="cat-item"><div class="cat-image"><img src="https://www.plastichead.com/cat_images/large/COB1.jpg"/></div>
  <div class="cat-meta"><div class="artist">CHILDREN OF BODOM</div><div class="title">FOLLOW THE REAPER (LP)</div>
  <div class="format"><span>Vinyl LP</span></div><div class="supplier"><span>(SPINEFARM)</span></div>
  <div class="price"><span class="amount">£28.00</span></div><div class="cat-link"><a href="/cob-ftr">PRE-ORDER</a></div></div></div>
<div class="cat-item"><div class="cat-image"><img src="https://www.plastichead.com/cat_images/large/COB2.jpg"/></div>
  <div class="cat-meta"><div class="artist">CHILDREN OF BODOM</div><div class="title">HATEBREEDER</div>
  <div class="format"><span>Compact Disc</span></div><div class="supplier"><span>(SPINEFARM)</span></div>
  <div class="price"><span class="amount">£12.00</span></div><div class="cat-link"><a href="/cob-hb">PRE-ORDER</a></div></div></div>
""")
PH_P2 = _ph_html(2, 2, """
<div class="cat-item"><div class="cat-image"><img src="https://www.plastichead.com/cat_images/large/GOJ1.jpg"/></div>
  <div class="cat-meta"><div class="artist">GOJIRA</div><div class="title">MAGMA (CLEAR VINYL)</div>
  <div class="format"><span>Vinyl LP</span></div><div class="supplier"><span>(ROADRUNNER)</span></div>
  <div class="price"><span class="amount">£29.50</span></div><div class="cat-link"><a href="/goj-magma">PRE-ORDER</a></div></div></div>
""")


def test_plastic_head_parses_latest_pages_and_throttles_daily(monkeypatch):
    prods, total = vinyl.parse_plastichead_page(PH_P1)
    assert total == 2 and len(prods) == 2
    assert vinyl.is_vinyl(prods[0]) and not vinyl.is_vinyl(prods[1])
    assert prods[0]["_label"] == "SPINEFARM" and prods[0]["_url"] == "https://www.plastichead.com/cob-ftr"

    content.add_artist("Children of Bodom"); content.add_artist("Gojira")
    ph = next(s for s in vinyl.DEFAULT_SHOPS if s["id"] == "plastic-head")
    posts = []
    def ph_handler(req):
        if req.method == "GET":
            return httpx.Response(200, text=PH_P1)
        body = req.content.decode("utf-8")
        posts.append(body)
        return httpx.Response(200, text=PH_P2 if "butNextPageTop" in body else PH_P1)

    routes = {"https://www.plastichead.com/robots.txt": httpx.Response(404), "https://www.plastichead.com/music/pre-orders": ph_handler}
    patch_http(monkeypatch, vinyl, routes)
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(vinyl, "time", SimpleNamespace(time=lambda: clock["now"]))
    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": None})
    out = run(vinyl.widget.fetch(with_shops(ph)))
    assert out["stores"] == 1 and out["found"] == 2
    assert len(posts) == 2 and "DropDownListSort=LATEST" in posts[0] and "butNextPageTop=NEXT+PAGE" in posts[1]
    assert {i["artist"] for i in content.list_items("vinyl")["items"]} == {"Children of Bodom", "Gojira"}

    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": out})
    clock["now"] += 12 * 3600
    before = len(posts)
    run(vinyl.widget.fetch(with_shops(ph)))
    assert len(posts) == before                                                           # 24h throttle skips second 12h run

    res = run(vinyl.check_shop("https://www.plastichead.com", "", "plastichead"))
    assert res["ok"] and res["products"] == 2 and res["vinyl_preorders"] == 1 and res["currency"] == "GBP"


def test_new_store_kinds_validate_in_settings_and_check_endpoint(owner_client, monkeypatch):
    async def fake(url, collection, kind="shopify"):
        return {"ok": True, "kind": kind, "collection": collection, "products": 1, "vinyl_preorders": 1, "currency": "EUR", "sample": ["x"], "note": ""}
    monkeypatch.setattr(vinyl, "check_shop", fake)
    assert owner_client.post("/api/owner/shops/check", json={"url": "https://www.svartrecords.com", "collection": "", "kind": "svart"}).status_code == 200
    assert owner_client.post("/api/owner/shops/check", json={"url": "https://www.plastichead.com", "collection": "", "kind": "plastichead"}).status_code == 200
    for bad in ({"name": "Svart", "url": "https://evil.example", "kind": "svart"},
                {"name": "PH", "url": "https://evil.example", "kind": "plastichead"}):
        with pytest.raises(ValueError):
            vinyl.widget.merge_settings({}, {"shops": [bad]})


def test_shopify_runs_at_most_once_per_day_and_sends_atom_accept_header(monkeypatch):
    content.add_artist("Gojira")
    seen_accept = []
    def atom(req):
        seen_accept.append(req.headers.get("accept"))
        return httpx.Response(200, text=atom_feed([prod('Gojira "Magma" Vinyl - PRE-ORDER')]))
    patch_http(monkeypatch, vinyl, {"https://earache.example/robots.txt": httpx.Response(200, text=""), "https://earache.example/collections/": atom})
    clock = {"now": 1_800_000_000.0}
    monkeypatch.setattr(vinyl, "time", SimpleNamespace(time=lambda: clock["now"]))
    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": None})
    paced(monkeypatch)

    out = run(vinyl.widget.fetch(with_shops(SHOP)))
    assert out["stores"] == 1 and out["found"] == 1
    assert seen_accept == ["application/atom+xml, application/xml, */*"]
    assert out["crawled"]["earache"] == {"at": 1_800_000_000, "sig": "pre-orders"}

    # 12 h later: skipped without hitting the store again
    monkeypatch.setattr(vinyl.db, "cache_get", lambda widget: {"data": out})
    clock["now"] += 12 * 3600
    out2 = run(vinyl.widget.fetch(with_shops(SHOP)))
    assert out2["stores"] == 1 and len(seen_accept) == 1

    # >24 h later: fetched again
    clock["now"] += 13 * 3600
    out3 = run(vinyl.widget.fetch(with_shops(SHOP)))
    assert out3["stores"] == 1 and len(seen_accept) == 2


def test_atom_browser_uses_fresh_context_per_store_and_stops_on_challenge(monkeypatch):
    events = []
    fake_resp_state = {"status": 200, "headers": {"content-type": "application/atom+xml"}, "body": atom_feed([prod('Gojira "Magma" Vinyl - PRE-ORDER')])}

    class FakeResp:
        def __init__(self, st):
            self.status = st["status"]
            self.headers = dict(st["headers"])
            self._body = st["body"]

        async def text(self):
            return self._body

    class FakePage:
        async def goto(self, url, wait_until="domcontentloaded", timeout=30000):
            events.append(("goto", url))
            return FakeResp(fake_resp_state)

    class FakeCtx:
        async def new_page(self):
            return FakePage()

        async def close(self):
            events.append(("ctx_close",))

    class FakeBrowser:
        async def new_context(self):
            events.append(("new_context",))
            return FakeCtx()

        async def close(self):
            events.append(("browser_close",))

    class FakePW:
        def __init__(self):
            self.chromium = SimpleNamespace(launch=self._launch)

        async def _launch(self, headless=True):
            events.append(("launch", headless))
            return FakeBrowser()

        async def stop(self):
            events.append(("pw_stop",))

    class FakePWStarter:
        async def start(self):
            return FakePW()

    import sys
    fake_mod = SimpleNamespace(async_playwright=lambda: FakePWStarter())
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)
    monkeypatch.setattr(vinyl, "_AtomBrowser", REAL_ATOM_BROWSER)
    patch_http(monkeypatch, vinyl, {"https://earache.example/robots.txt": httpx.Response(200, text="")})

    async def go():
        b = REAL_ATOM_BROWSER()
        try:
            async with httpx.AsyncClient() as client:
                prods, _, _ = await vinyl.fetch_shopify_atom(client, SHOP, browser=b)
                assert len(prods) == 1
                fake_resp_state["status"] = 403
                fake_resp_state["headers"] = {"cf-mitigated": "challenge", "server": "cloudflare"}
                with pytest.raises(vinyl.Blocked):
                    await vinyl.fetch_shopify_atom(client, SHOP, browser=b)
        finally:
            await b.close()

    run(go())
    assert events.count(("launch", True)) == 1
    assert events.count(("new_context",)) == 2
    assert events.count(("ctx_close",)) == 2
    assert ("browser_close",) in events and ("pw_stop",) in events
