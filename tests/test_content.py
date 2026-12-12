"""Content cards: parsers (against fixtures shaped like the real APIs), curation rules, seeding, and the fetch loops."""
import asyncio
import calendar
import json
import os
import sqlite3
import time
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest

REAL_SLEEP = asyncio.sleep
REAL_CLIENT = httpx.AsyncClient          # captured once: patching must never wrap an already-patched client

from app import config, content, coverart, db, musicbrainz
from app.widgets import gigs, news, radar, releases, vinyl

REAL_WIKI_FETCH = releases.fetch_wikipedia_releases

TODAY = "2026-09-21"
NOW = datetime(2026, 9, 21, 12, tzinfo=config.TZ)


@pytest.fixture(autouse=True)
def _clean(client):
    def wipe():
        with db.db() as con:
            for t in ("feed_items", "followed_artists", "gigs"):
                con.execute(f"DELETE FROM {t}")
    wipe()
    yield
    wipe()


def run(coro):
    return asyncio.run(coro)


def age_checks(hours=2):
    """Pretend every artist was last checked `hours` ago (a 'Sync now' skips anyone looked at within the last hour)."""
    with db.db() as con:
        con.execute("UPDATE followed_artists SET mb_checked_at = mb_checked_at - ?, radar_checked_at = radar_checked_at - ?", (hours * 3600, hours * 3600))


def checked_at(column, name=None):
    with db.db() as con:
        row = con.execute(f"SELECT {column} FROM followed_artists" + (" WHERE name = ?" if name else " LIMIT 1"), (name,) if name else ()).fetchone()
    return row[0]


# =============================================================== parsers

RG = {"count": 7, "release-groups": [
    {"id": "rg-album", "title": "Sample Album", "primary-type": "Album", "secondary-types": [], "first-release-date": "2026-09-25"},
    {"id": "rg-live", "title": "Sample Live", "primary-type": "Album", "secondary-types": ["Live"], "first-release-date": "2026-10-16"},
    {"id": "rg-remix", "title": "Remixed", "primary-type": "Album", "secondary-types": ["Remix"], "first-release-date": "2026-09-30"},
    {"id": "rg-old", "title": "Old One", "primary-type": "Album", "secondary-types": [], "first-release-date": "2019-01-01"},
    {"id": "rg-nodate", "title": "No Date", "primary-type": "Single", "secondary-types": []},
    {"id": "rg-radio", "title": "Radio thing", "primary-type": "Broadcast", "secondary-types": [], "first-release-date": "2026-09-01"},
    {"id": "rg-ep", "title": "Partial EP", "primary-type": "EP", "secondary-types": [], "first-release-date": "2026-11"}]}


def test_release_groups_are_filtered_and_labelled():
    everything = ["Album", "EP", "Single"]
    items = releases.parse_release_groups(RG, "Gojira", cutoff="2026-05", horizon="2027-09-21", types=everything)
    assert [i["external_id"] for i in items] == ["rg-album", "rg-ep"]                     # live albums are out unless asked for; remix, old, undated, broadcast always
    by = {i["external_id"]: i for i in items}
    assert by["rg-album"]["subtitle"] == "Album" and by["rg-ep"]["date"] == "2026-11"
    assert by["rg-album"]["url"] == "https://musicbrainz.org/release-group/rg-album" and by["rg-album"]["artist"] == "Gojira"
    with_extras = releases.parse_release_groups(RG, "G", cutoff="2026-05", horizon="2027-09-21", types=everything, include_extras=True)
    assert [i["external_id"] for i in with_extras] == ["rg-album", "rg-live", "rg-ep"] and {i["external_id"]: i["subtitle"] for i in with_extras}["rg-live"] == "Live album"
    assert [i["external_id"] for i in releases.parse_release_groups(RG, "G", cutoff="2026-05", horizon="2027-09-21", types=["EP"])] == ["rg-ep"]


def test_only_studio_albums_by_default_across_every_kind_of_noise():
    """The complaint: singles, compilations, live albums and soundtracks cluttered Releases. Default = plain albums."""
    noise = {"release-groups": [
        {"id": "a", "title": "Real Album", "primary-type": "Album", "secondary-types": [], "first-release-date": "2026-10-01"},
        {"id": "b", "title": "A Single", "primary-type": "Single", "secondary-types": [], "first-release-date": "2026-10-01"},
        {"id": "c", "title": "Greatest Hits", "primary-type": "Album", "secondary-types": ["Compilation"], "first-release-date": "2026-10-01"},
        {"id": "d", "title": "Live In Paris", "primary-type": "Album", "secondary-types": ["Live"], "first-release-date": "2026-10-01"},
        {"id": "e", "title": "The Film", "primary-type": "Album", "secondary-types": ["Soundtrack"], "first-release-date": "2026-10-01"},
        {"id": "f", "title": "Live Single", "primary-type": "Single", "secondary-types": ["Live"], "first-release-date": "2026-10-01"},
        {"id": "g", "title": "An EP", "primary-type": "EP", "secondary-types": [], "first-release-date": "2026-10-01"}]}
    got = releases.parse_release_groups(noise, "X", cutoff="2026-01", horizon="2027-09-21", types=releases.ReleasesWidget.defaults["types"], include_extras=releases.ReleasesWidget.defaults["include_extras"])
    assert [i["title"] for i in got] == ["Real Album"]


def test_narrowing_the_filter_takes_effect_immediately_without_a_refetch():
    content.upsert_items("release", "musicbrainz", [
        {"external_id": "1", "artist": "X", "title": "Album", "date": "2026-10-01", "meta": {"type": "Album", "secondary": []}},
        {"external_id": "2", "artist": "X", "title": "Live", "date": "2026-10-02", "meta": {"type": "Album", "secondary": ["Live"]}},
        {"external_id": "3", "artist": "X", "title": "Single", "date": "2026-10-03", "meta": {"type": "Single", "secondary": []}}], baseline=True)
    view = lambda **kw: [i["title"] for i in releases.widget.view(None, {"types": kw.get("types", ["Album"]), "include_extras": kw.get("extras", False), "horizon_days": 365, "lookback_days": 31}, NOW)["items"]]
    assert view() == ["Album"]                                            # what's stored from before the filter changed is hidden at once
    assert sorted(view(types=["Album", "Single"])) == ["Album", "Single"]
    assert sorted(view(extras=True)) == ["Album", "Live"]
    assert releases.widget.view(None, {"types": ["Album"], "include_extras": False, "horizon_days": 365, "lookback_days": 31}, NOW)["total"] == 1


def test_releases_look_a_year_ahead_and_ignore_placeholder_dates_further_out():
    rgs = {"release-groups": [
        {"id": "soon", "title": "Soon", "primary-type": "Album", "secondary-types": [], "first-release-date": "2026-10-30"},
        {"id": "next-year", "title": "Next Year", "primary-type": "Album", "secondary-types": [], "first-release-date": "2027-08-01"},
        {"id": "placeholder", "title": "Placeholder", "primary-type": "Album", "secondary-types": [], "first-release-date": "2030-01-01"},
        {"id": "year-only-far", "title": "Someday", "primary-type": "Album", "secondary-types": [], "first-release-date": "2028"},
        {"id": "year-only-near", "title": "This Year", "primary-type": "Album", "secondary-types": [], "first-release-date": "2027"}]}
    got = releases.parse_release_groups(rgs, "X", cutoff="2026-05", horizon="2027-09-21", types=["Album"])
    assert [i["external_id"] for i in got] == ["soon", "next-year", "year-only-near"]        # '2027' could be January, so it is kept; '2028' is too far
    assert releases.earliest("2027") == "2027-01-01" and releases.earliest("2027-03") == "2027-03-01" and releases.earliest("2027-03-09") == "2027-03-09"


def test_releases_ask_musicbrainz_via_browse_for_wanted_types():
    assert releases.browse_params("abc-123", ["Album", "EP"]) == {"artist": "abc-123", "type": "album|ep", "limit": 100}
    assert releases.browse_params("abc-123", ["Album"], offset=200) == {"artist": "abc-123", "type": "album", "limit": 100, "offset": 200}


def test_horizon_is_enforced_when_reading_too_so_shrinking_it_takes_effect_at_once():
    content.upsert_items("release", "musicbrainz", [
        {"external_id": "1", "artist": "X", "title": "Near", "date": "2026-11-01", "meta": {"type": "Album", "secondary": []}},
        {"external_id": "2", "artist": "X", "title": "Far", "date": "2027-06-01", "meta": {"type": "Album", "secondary": []}}], baseline=True)
    view = lambda days: [i["title"] for i in releases.widget.view(None, {"types": ["Album"], "include_extras": False, "horizon_days": days, "lookback_days": 31}, NOW)["items"]]
    assert view(365) == ["Near", "Far"] and view(90) == ["Near"]


def test_releases_settings_validate_the_horizon():
    assert releases.widget.merge_settings({}, {"horizon_days": 180})["horizon_days"] == 180
    for bad in (0, 10, 5000, "365", 1.5):
        with pytest.raises(ValueError):
            releases.widget.merge_settings({}, {"horizon_days": bad})


TM = {"_embedded": {"events": [
    {"id": "e1", "name": "Ghost - Skeletá Tour", "url": "https://www.ticketmaster.co.uk/e1", "dates": {"start": {"localDate": "2026-12-03", "localTime": "19:00:00"}, "status": {"code": "onsale"}},
     "_embedded": {"venues": [{"name": "AO Arena", "city": {"name": "Manchester"}}], "attractions": [{"name": "Ghost"}]}},
    {"id": "e2", "name": "Ghostly Tribute Night", "url": "https://www.ticketmaster.co.uk/e2", "dates": {"start": {"localDate": "2026-11-01"}, "status": {"code": "onsale"}},
     "_embedded": {"venues": [{"name": "Pub", "city": {"name": "Leeds"}}], "attractions": [{"name": "Tribute Band"}]}},
    {"id": "e3", "name": "Ghost", "url": "https://www.ticketmaster.co.uk/e3", "dates": {"start": {"localDate": "2026-12-04"}, "status": {"code": "cancelled"}}, "_embedded": {"venues": [{}]}},
    {"id": "e4", "name": "Ghost live", "url": "javascript:alert(1)", "dates": {"start": {"localDate": "2026-12-05"}, "status": {"code": "onsale"}}},
    {"id": "e5", "name": "Support acts", "url": "https://www.ticketmaster.co.uk/e5", "dates": {"start": {"localDate": "2026-12-06"}, "status": {"code": "onsale"}},
     "_embedded": {"attractions": [{"name": "Openers"}, {"name": "GHOST"}], "venues": [{"name": "Academy", "city": {"name": "Sheffield"}}]}}]}}


def test_ticketmaster_keeps_only_real_matches():
    items = radar.parse_ticketmaster(TM, "Ghost")
    assert [i["external_id"] for i in items] == ["e1", "e5"]           # 'Ghostly Tribute' fuzzy hit, cancelled and javascript: link all rejected
    e1 = items[0]
    assert e1["date"] == "2026-12-03" and e1["subtitle"] == "AO Arena, Manchester" and e1["meta"]["time"] == "19:00"
    assert radar.parse_ticketmaster({}, "Ghost") == [] and radar.parse_ticketmaster({"_embedded": {}}, "Ghost") == []


def _tm(*names):
    return {"_embedded": {"events": [
        {"id": f"p{i}", "name": n, "url": f"https://www.ticketmaster.co.uk/p{i}", "dates": {"start": {"localDate": "2027-01-23"}, "status": {"code": "onsale"}},
         "_embedded": {"venues": [{"name": "Co-op Live", "city": {"name": "Manchester"}}], "attractions": [{"name": "Electric Callboy"}]}} for i, n in enumerate(names)]}}


def test_premium_packages_are_dropped_but_merch_packages_and_normal_shows_stay():
    names = ["Electric Callboy", "Electric Callboy - VIP Guided Tour Experience", "Electric Callboy - Premium Packages", "Electric Callboy - Venue Premium Tickets",
             "Electric Callboy - VIP Merch Package", "Electric Callboy Hospitality", "Electric Callboy - Meet & Greet", "Electric Callboy + T-Shirt Bundle",
             "Electric Callboy - Platinum Upgrade", "Electric Callboy - Soundcheck Party", "Electric Callboy - Lose Yourself Tour 2027"]
    kept = [i["title"] for i in radar.parse_ticketmaster(_tm(*names), "Electric Callboy")]
    assert kept == ["Electric Callboy", "Electric Callboy - VIP Merch Package", "Electric Callboy + T-Shirt Bundle", "Electric Callboy - Lose Yourself Tour 2027"]


def test_premium_words_only_count_as_whole_words():
    for ok in ("Vipers of Doom", "Premiumtown Rock Night", "The Jimi Hendrix Experience", "Ghost - Skeletour", "Sabaton - The Legendary Tour"):
        assert not radar.is_premium_package(ok), ok
    for bad in ("Ghost - VIP Package", "GHOST: PREMIUM TICKETS", "Ghost Hospitality", "Ghost - Meet and Greet Upgrade", "Ghost Fast Lane"):
        assert radar.is_premium_package(bad), bad


TRIBUTE_CLASS = [{"subType": {"name": "Tribute Band"}, "type": {"name": "Group"}}]


def test_tribute_acts_are_flagged_by_ticketmasters_own_classification():
    """Real Ticketmaster data: 'Rumours of Fleetwood Mac' at The Lowry carries a 'Tribute Band' subType but the event
    name itself says nothing about it — text matching alone would miss it."""
    ev = {"name": "Rumours of Fleetwood Mac - 50th Anniversary Tour 2027", "classifications": TRIBUTE_CLASS}
    assert radar.looks_like_tribute(ev, [{"name": "Rumours of Fleetwood Mac"}], "Fleetwood Mac")
    assert not radar.looks_like_tribute({"name": "Fleetwood Mac", "classifications": [{"subType": {"name": "Band"}}]}, [], "Fleetwood Mac")


def test_tribute_acts_are_also_caught_by_the_words_in_their_name():
    """Real Ticketmaster data: 'KISS TRIBUTE - Hotter Than Hell' has an 'Undefined' classification — only the wording
    ('a Tribute To Kiss') gives it away."""
    ev = {"name": "KISS TRIBUTE - HOTTER THAN HELL", "classifications": [{"subType": {"name": "Undefined"}}]}
    assert radar.looks_like_tribute(ev, [{"name": "Hotter Than Hell - a Tribute To Kiss", "classifications": [{"subType": {"name": "Undefined"}}]}], "Kiss")
    for name in ("A Tribute To Queen", "The Music of Fleetwood Mac", "ABBA Tribute Band Live", "We Pay Tribute To The Kings Of Rock"):
        assert radar.looks_like_tribute({"name": name}, [], "Queen"), name
    # a stylised brand name with no telltale word at all ('The Bootleg Beatles') needs the classification signal, not text


def test_a_genuine_act_is_never_flagged():
    for ev in ({"name": "Amon Amarth", "classifications": [{"subType": {"name": "Undefined"}, "genre": {"name": "Metal"}}]},
               {"name": "Electric Callboy - Lose Yourself Tour 2027", "classifications": []},
               {"name": "Judas Priest: Invincible Shield Tour", "classifications": [{"type": {"name": "Group"}}]}):
        assert not radar.looks_like_tribute(ev, [{"name": ev["name"], "classifications": ev.get("classifications", [])}], ev["name"].split(":")[0].split(" - ")[0])


def test_an_unrelated_support_acts_classification_never_flags_the_real_headliner():
    """Real Ticketmaster data: an Eagles of Death Metal show was wrongly flagged tribute because its support act,
    'Yachtley Crew', carries Ticketmaster's own 'Tribute Band' subType — that must never taint the headliner."""
    ev = {"name": "Eagles of Death Metal", "classifications": [{"subType": {"name": "Undefined"}, "genre": {"name": "Rock"}}]}
    attractions = [{"name": "Eagles of Death Metal", "classifications": [{"subType": {"name": "Undefined"}}]},
                   {"name": "Yachtley Crew", "classifications": [{"subType": {"name": "Tribute Band"}}]}]
    assert not radar.looks_like_tribute(ev, attractions, "Eagles of Death Metal")
    # but a bill where the searched act's *own* listed name plainly says so is still caught
    assert radar.looks_like_tribute({"name": "NIN UK + KORN AGAIN + DEAFTONES"},
        [{"name": "Korn Again", "classifications": [{"subType": {"name": "Concert"}}]},
         {"name": "NIN UK - Nine Inch Nails Tribute", "classifications": [{"subType": {"name": "Concert"}}]},
         {"name": "Deaftones (tribute)", "classifications": [{"subType": {"name": "Tribute Band"}}]}], "Korn")


def test_tribute_flag_is_stored_on_the_item():
    tm = {"_embedded": {"events": [
        {"id": "trib1", "name": "Rumours of Fleetwood Mac - 50th Anniversary Tour 2027", "url": "https://www.ticketmaster.co.uk/t1",
         "dates": {"start": {"localDate": "2027-06-20"}, "status": {"code": "onsale"}}, "classifications": TRIBUTE_CLASS,
         "_embedded": {"venues": [{"name": "The Lowry", "city": {"name": "Salford"}}], "attractions": [{"name": "Rumours of Fleetwood Mac", "classifications": TRIBUTE_CLASS}]}},
        {"id": "real1", "name": "Fleetwood Mac", "url": "https://www.ticketmaster.co.uk/r1",
         "dates": {"start": {"localDate": "2027-06-21"}, "status": {"code": "onsale"}}, "classifications": [{"subType": {"name": "Band"}}],
         "_embedded": {"venues": [{"name": "The AO Arena", "city": {"name": "Manchester"}}], "attractions": [{"name": "Fleetwood Mac"}]}}]}}
    items = {i["external_id"]: i for i in radar.parse_ticketmaster(tm, "Fleetwood Mac")}
    assert items["trib1"]["meta"]["tribute"] is True and items["real1"]["meta"]["tribute"] is False


def test_packages_already_stored_are_hidden_when_reading():
    content.upsert_items("radar", "ticketmaster", [
        {"external_id": "a", "artist": "Korn", "title": "Korn", "date": "2026-10-31", "meta": {}},
        {"external_id": "b", "artist": "Korn", "title": "Korn - Venue Premium Tickets", "date": "2026-10-31", "meta": {}},
        {"external_id": "c", "artist": "Korn", "title": "Korn - VIP Merch Package", "date": "2026-10-31", "meta": {}}], baseline=True)
    got = radar.widget.view(None, {"radius_miles": 20}, NOW)
    assert sorted(i["title"] for i in got["items"]) == ["Korn", "Korn - VIP Merch Package"] and got["total"] == 2


def test_gig_radar_is_soonest_first_pins_lead_and_past_shows_are_hidden():
    content.upsert_items("radar", "ticketmaster", [
        {"external_id": "1", "artist": "A", "title": "Oct", "date": "2026-10-09", "meta": {}}, {"external_id": "2", "artist": "B", "title": "Apr", "date": "2027-04-02", "meta": {}},
        {"external_id": "3", "artist": "C", "title": "Jan", "date": "2027-01-16", "meta": {}}, {"external_id": "4", "artist": "D", "title": "Yesterday", "date": "2026-09-20", "meta": {}}], baseline=True)
    titles = lambda: [i["title"] for i in radar.widget.view(None, {"radius_miles": 20}, NOW)["items"]]
    assert titles() == ["Oct", "Jan", "Apr"]                          # like Next Gig's own countdown: what's coming up soonest, first
    pin = next(i["id"] for i in radar.widget.view(None, {}, NOW)["items"] if i["title"] == "Apr")
    content.set_status(pin, "pinned")
    assert titles() == ["Apr", "Oct", "Jan"]


RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Test Metal</title>
<item><title>Gojira announce <b>huge</b> tour</title><link>https://ex.com/1</link><guid>g1</guid><pubDate>Sat, 19 Sep 2026 10:00:00 GMT</pubDate><description>Tour dates &amp; vinyl</description></item>
<item><title>Very old story</title><link>https://ex.com/2</link><guid>g2</guid><pubDate>Mon, 01 Jan 2024 10:00:00 GMT</pubDate></item>
<item><title>Celebrity gossip</title><link>https://ex.com/3</link><guid>g3</guid><pubDate>Sun, 20 Sep 2026 10:00:00 GMT</pubDate><description>nothing to do with music</description></item>
<item><title>Bad link story</title><link>javascript:alert(1)</link><guid>g4</guid><pubDate>Sun, 20 Sep 2026 11:00:00 GMT</pubDate></item>
<item><title>New vinyl reissue of a classic</title><link>https://ex.com/5</link><guid>g5</guid><pubDate>Sun, 20 Sep 2026 12:00:00 GMT</pubDate></item></channel></rss>"""
FEED = {"id": "t", "name": "Test Metal"}
CUTOFF = calendar.timegm((2026, 8, 22, 0, 0, 0))


def sections(*feeds, sid="music", keep=3650, **extra):
    """News settings with one section holding these feeds."""
    return {"sections": [{"id": sid, "name": sid.title(), "enabled": True, "front": True, "keep_days": keep, "include": [], "exclude": [], "feeds": list(feeds), **extra}]}


def test_rss_dates_html_and_links_are_handled():
    items = news.parse_feed(RSS, FEED, cutoff=CUTOFF)
    assert [i["external_id"] for i in items] == ["ex.com/1", "ex.com/3", "ex.com/5"]     # keyed by address; too old + javascript: link dropped
    assert items[0]["title"] == "Gojira announce huge tour" and items[0]["date"] == "2026-09-19" and items[0]["subtitle"] == "Test Metal"
    m = items[0]["meta"]
    assert m["published"] == calendar.timegm((2026, 9, 19, 10, 0, 0)) and m["summary"] == "Tour dates & vinyl" and m["feed"] == "t"
    assert [i["meta"]["pos"] for i in items] == [0, 2, 4]              # where each sat in the feed (part of the ranking)
    assert ["w", "gojira"] in m["topics"] and ["w", "tour"] in m["topics"]   # a headline's first word could just be grammar, so it's a word, not a name


def test_tabloid_stories_are_dropped_whatever_feed_they_come_through():
    rss = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Aggregator</title>
      <item><title>Fine story</title><link>https://www.bbc.co.uk/news/1</link><guid>a</guid></item>
      <item><title>Sun story</title><link>https://www.thesun.co.uk/news/1</link><guid>b</guid></item>
      <item><title>Mail story</title><link>https://www.dailymail.co.uk/news/2</link><guid>c</guid></item>
      <item><title>Express story</title><link>https://express.co.uk/3</link><guid>d</guid></item></channel></rss>"""
    assert [i["title"] for i in news.parse_feed(rss, FEED, cutoff=0)] == ["Fine story"]
    assert news.is_tabloid("https://www.mirror.co.uk/x") and news.is_tabloid("https://metro.co.uk/x") and not news.is_tabloid("https://www.theguardian.com/x")
    assert not news.is_tabloid("https://notthesun.co.uk.example.com/")


def test_atom_feeds_work_too():
    atom = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"><title>A</title><entry><title>Atom story</title><id>a1</id>
      <link href="https://ex.com/a"/><updated>2026-09-20T10:00:00Z</updated></entry></feed>"""
    assert [i["title"] for i in news.parse_feed(atom, FEED, cutoff=calendar.timegm((2026, 8, 1, 0, 0, 0)))] == ["Atom story"]


# =============================================================== curation rules

def item(eid, date="2026-10-01", artist="Ghost", title=None, **kw):
    return {"external_id": eid, "artist": artist, "title": title or f"Title {eid}", "date": date, **kw}


def test_first_look_is_a_silent_baseline_and_later_finds_are_new():
    assert content.upsert_items("release", "musicbrainz", [item("a"), item("b")], baseline=True) == 2
    assert content.list_items("release")["new"] == 0          # the back catalogue doesn't light up
    assert content.upsert_items("release", "musicbrainz", [item("a"), item("c")], baseline=False) == 1     # only c is genuinely new
    got = content.list_items("release")
    assert got["new"] == 1
    assert sorted(i["title"] for i in got["items"] if i["status"] == "new") == ["Title c"]


def test_a_refresh_updates_details_but_never_the_curation_status():
    content.upsert_items("release", "musicbrainz", [item("a", title="Old title")], baseline=False)
    iid = content.list_items("release")["items"][0]["id"]
    content.set_status(iid, "pinned")
    content.upsert_items("release", "musicbrainz", [item("a", title="Corrected title", date="2026-11-11")], baseline=False)
    got = content.list_items("release")["items"][0]
    assert got["status"] == "pinned" and got["title"] == "Corrected title" and got["date"] == "2026-11-11"
    content.set_status(iid, "dismissed")
    content.upsert_items("release", "musicbrainz", [item("a")], baseline=False)
    both = content.list_items("release")
    assert both["items"] == [] and [i["id"] for i in both["dismissed"]] == [iid]           # still dismissed after another sync
    assert content.set_status(iid, "seen") and content.list_items("release")["items"][0]["status"] == "seen"
    assert content.set_status(999999, "seen") is False
    with pytest.raises(ValueError):
        content.set_status(iid, "bogus")


def test_every_card_reads_newest_to_oldest_and_pins_lead():
    content.upsert_items("release", "mb", [item("far", "2026-12-01"), item("soon", "2026-09-25"), item("recent", "2026-09-10"), item("older", "2026-06-01")], baseline=True)
    titles = lambda: [i["title"] for i in content.list_items("release")["items"]]
    assert titles() == ["Title far", "Title soon", "Title recent", "Title older"]
    pin = next(i["id"] for i in content.list_items("release")["items"] if i["title"] == "Title older")
    content.set_status(pin, "pinned")
    assert titles() == ["Title older", "Title far", "Title soon", "Title recent"]


def test_partial_dates_sort_as_the_end_of_their_period_and_undated_items_go_last():
    content.upsert_items("release", "mb", [item("exact", "2027-03-09"), item("year", "2027"), item("month", "2027-03"), item("none", None), item("later", "2027-12-01")], baseline=True)
    assert [i["title"] for i in content.list_items("release")["items"]] == ["Title year", "Title later", "Title month", "Title exact", "Title none"]
    assert content.sort_date("2027") == "2027-12-31" and content.sort_date("2027-03") == "2027-03-31" and content.sort_date(None) == ""


def test_muted_artists_are_hidden_but_not_deleted():
    content.add_artist("Ghost"); content.add_artist("Sabaton")
    content.upsert_items("release", "mb", [item("g", artist="Ghost"), item("s", artist="Sabaton")], baseline=True)
    ghost = next(a["id"] for a in content.list_artists() if a["name"] == "Ghost")
    content.set_artist_status(ghost, "mute")
    assert [i["artist"] for i in content.list_items("release")["items"]] == ["Sabaton"]
    content.set_artist_status(ghost, "follow")
    assert len(content.list_items("release")["items"]) == 2         # unmuting brings them straight back


def test_the_same_album_from_two_shops_shows_once_preferring_the_first():
    content.upsert_items("vinyl", "shop-b", [item("m", artist="Ghost", title="Skeletá")], baseline=True)
    content.upsert_items("vinyl", "shop-a", [item("d", artist="Ghost", title="Skeleta")], baseline=True)      # accent differs -> different key, both kept
    content.upsert_items("vinyl", "shop-a", [item("d2", artist="ghost", title="Skeletá")], baseline=True)
    got = content.list_items("vinyl", source_priority=("shop-a", "shop-b"))["items"]
    assert sorted(i["source"] for i in got if i["title"] == "Skeletá") == ["shop-a"]        # exact duplicate collapsed to the higher-priority shop


def test_a_leading_the_does_not_make_the_same_record_two_rows():
    content.upsert_items("vinyl", "shop-a", [item("1", artist="Amon Amarth", title="The Allfather Awakens")], baseline=True)
    content.upsert_items("vinyl", "shop-b", [item("2", artist="Amon Amarth", title="Allfather Awakens"), item("3", artist="Amon Amarth", title="Something Else")], baseline=True)
    got = content.list_items("vinyl", source_priority=("shop-a", "shop-b"))["items"]
    assert sorted((i["source"], i["title"]) for i in got) == [("shop-a", "The Allfather Awakens"), ("shop-b", "Something Else")]


def test_a_duplicate_lends_its_release_date_and_shop_name_to_the_preferred_row():
    content.upsert_items("vinyl", "shop-a", [item("1", artist="Saxon", title="Gods of Thunder", date=None, meta={"shop": "Earache", "listed": "2026-09-01"})], baseline=True)
    content.upsert_items("vinyl", "shop-b", [item("2", artist="Saxon", title="Gods Of Thunder", date="2027-01-22",
                         meta={"shop": "Juno"})], baseline=True)                # no editions/price/url -> also falls back to format/"Standard"
    row = content.list_items("vinyl", source_priority=("shop-a", "shop-b"))["items"]
    assert len(row) == 1 and row[0]["source"] == "shop-a" and row[0]["date"] == "2027-01-22"
    assert row[0]["meta"]["also"] == [{"shop": "Juno", "name": "Standard", "price": "", "url": None}]
    dated = content.list_items("vinyl", source_priority=("shop-a", "shop-b"))["items"][0]
    assert dated["meta"]["shop"] == "Earache"                                  # still presented as the preferred store's listing


def test_a_duplicate_stores_own_pressing_and_price_are_kept_in_also_when_present():
    content.upsert_items("vinyl", "shop-a", [item("1", artist="Ghost", title="Skeletá", meta={"shop": "Earache"})], baseline=True)
    content.upsert_items("vinyl", "shop-b", [item("2", artist="Ghost", title="Skeletá", url="https://juno.example/skeleta", meta={
        "shop": "Juno", "editions": [{"name": "Black Vinyl", "price": "£24.99", "url": "https://juno.example/skeleta-black"}]})], baseline=True)
    also = content.list_items("vinyl", source_priority=("shop-a", "shop-b"))["items"][0]["meta"]["also"]
    assert also == [{"shop": "Juno", "name": "Black Vinyl", "price": "£24.99", "url": "https://juno.example/skeleta-black"}]


def test_the_new_badge_only_counts_items_that_are_actually_delivered():
    content.upsert_items("news", "f", [item(f"n{i}", date=f"2026-08-{(i % 28) + 1:02d}", artist=None) for i in range(20)], baseline=True)
    with db.db() as con:
        con.execute("UPDATE feed_items SET status = 'new' WHERE external_id IN ('n0', 'n5')")
    everything = content.list_items("news", limit=100)
    assert everything["new"] == 2 and len(everything["items"]) == 20
    cut = content.list_items("news", limit=3)
    delivered_new = sum(1 for i in cut["items"] if i["status"] == "new")
    assert cut["total"] == 20 and cut["new"] == delivered_new             # never more "new" than the browser can show


def test_mark_all_seen_and_prune():
    content.upsert_items("news", "f", [item("1"), item("2")], baseline=False)
    assert content.list_items("news")["new"] == 2
    assert content.mark_all_seen("news") == 2 and content.list_items("news")["new"] == 0
    iid = content.list_items("news")["items"][0]["id"]
    content.set_status(iid, "pinned")
    with db.db() as con:
        con.execute("UPDATE feed_items SET last_seen = ?", (int(time.time()) - 90 * 86400,))
    assert content.prune("news", older_than_days=45) == 1                                   # the pinned one survives
    assert len(content.list_items("news")["items"]) == 1


def test_purchased_items_leave_the_radar_list_but_survive_prune_and_drop_missing():
    content.upsert_items("vinyl", "shop-a", [item("1"), item("2")], baseline=True)
    items = content.list_items("vinyl")["items"]
    iid = items[0]["id"]
    content.set_status(iid, "purchased")
    remaining = content.list_items("vinyl")["items"]
    assert len(remaining) == 1 and remaining[0]["id"] != iid                                # purchased one is gone from the radar list

    with db.db() as con:
        con.execute("UPDATE feed_items SET last_seen = ? WHERE id = ?", (int(time.time()) - 90 * 86400, iid))
    assert content.prune("vinyl", older_than_days=45) == 0                                   # purchased survives prune, same as pinned
    assert content.drop_missing("vinyl", "shop-a", keep_ids=set()) == 1                       # only the non-purchased one is dropped
    with db.db() as con:
        assert con.execute("SELECT 1 FROM feed_items WHERE id = ?", (iid,)).fetchone()        # still there


def test_list_purchased_orders_soonest_first_undated_last():
    content.upsert_items("vinyl", "shop-a", [item("a", date="2027-03-01"), item("b", date="2027-01-01"), item("c", date=None)], baseline=True)
    for i in content.list_items("vinyl")["items"]:
        content.set_status(i["id"], "purchased")
    dates = [p["date"] for p in content.list_purchased("vinyl")]
    assert dates == ["2027-01-01", "2027-03-01", None]


def test_add_manual_purchase_and_delete_item():
    iid = content.add_manual_purchase("vinyl", artist="Ghost", title="Skeletá", variant="Ltd. clear vinyl", date="2027-04-01", image="/covers/x.jpg")
    p = content.list_purchased("vinyl")[0]
    assert p["id"] == iid and p["source"] == "manual" and p["status"] == "purchased"
    assert p["meta"] == {"variant": "Ltd. clear vinyl", "image": "/covers/x.jpg", "shop": ""}
    assert content.delete_item(iid) is True
    assert content.list_purchased("vinyl") == []
    assert content.delete_item(999999) is False


def test_set_date_updates_a_tbc_release_date():
    iid = content.add_manual_purchase("vinyl", artist="Ghost", title="Skeletá", variant="", date=None, image="")
    assert content.list_purchased("vinyl")[0]["date"] is None
    assert content.set_date(iid, "2027-05-01") is True
    assert content.list_purchased("vinyl")[0]["date"] == "2027-05-01"
    assert content.set_date(999999, "2027-05-01") is False


def test_mark_read_is_independent_of_status():
    content.upsert_items("news", "f", [item("1")], baseline=False)
    iid = content.list_items("news")["items"][0]["id"]
    assert content.list_items("news")["items"][0]["meta"].get("read") is None                # untouched -> no key at all
    assert content.mark_read(iid) is True
    it = content.list_items("news")["items"][0]
    assert it["meta"]["read"] is True and it["status"] == "new"                               # reading never touches status
    content.mark_all_seen("news")
    assert content.list_items("news")["items"][0]["meta"]["read"] is True                     # and marking seen never touches read
    assert content.mark_read(999999) is False                                                 # no such item


# =============================================================== artists + seeding

def test_pick_artists_orders_pinned_first_then_least_recently_checked():
    for n in ("A", "B", "C", "D"):
        content.add_artist(n)
    ids = {a["name"]: a["id"] for a in content.list_artists()}
    content.set_artist_status(ids["D"], "mute")
    content.set_artist_status(ids["C"], "pin")
    content.mark_checked(ids["A"], "mb_checked_at")
    got = [a["name"] for a in content.pick_artists("mb_checked_at", 10)]
    assert got == ["C", "B", "A"]                                # pinned, then never-checked, then checked; muted excluded
    assert [a["name"] for a in content.pick_artists("mb_checked_at", 1)] == ["C"]
    with pytest.raises(ValueError):
        content.pick_artists("name; DROP TABLE x", 5)             # column names are whitelisted (they're interpolated into SQL)


def make_music_db(path):
    con = sqlite3.connect(path)
    con.executescript("""
      CREATE TABLE artists (id INTEGER PRIMARY KEY, mbid TEXT, name TEXT);
      CREATE TABLE albums (id INTEGER PRIMARY KEY, mbid TEXT, artist_id INTEGER, title TEXT);
      CREATE TABLE scrobbles (id INTEGER PRIMARY KEY, artist_id INTEGER);
      CREATE TABLE vinyl_holdings (id INTEGER PRIMARY KEY, album_id INTEGER, discogs_release_id INTEGER);
      CREATE TABLE setlists (id INTEGER PRIMARY KEY, artist_id INTEGER);
      INSERT INTO artists VALUES (1,'mb-gojira','Gojira'),(2,'mb-ghost','Ghost'),(3,NULL,'Barely Played'),(4,'mb-vinylonly','Vinyl Only'),(5,'mb-gig','Gig Only');
      INSERT INTO albums VALUES (10,'rg-fortitude',1,'Fortitude'),(11,NULL,4,'Some LP');
      INSERT INTO vinyl_holdings VALUES (1,10,5551),(2,11,5552);
      INSERT INTO setlists VALUES (1,5),(2,5);
    """)
    con.executemany("INSERT INTO scrobbles (artist_id) VALUES (?)", [(1,)] * 500 + [(2,)] * 80 + [(3,)] * 5)
    con.commit(); con.close()


def test_seeding_from_music_companion_is_read_only_and_respects_your_choices(tmp_path):
    path = tmp_path / "music.sqlite"
    make_music_db(path)
    before = (path.stat().st_mtime_ns, path.stat().st_size)
    assert content.seed_from_music_db(path, limit=10) == {"found": 4, "added": 4, "updated": 0}
    names = {a["name"]: a for a in content.list_artists()}
    assert set(names) == {"Gojira", "Ghost", "Vinyl Only", "Gig Only"}                       # 'Barely Played' (5 plays, no vinyl/gigs) isn't followed
    assert names["Gojira"]["weight"] > names["Ghost"]["weight"] and names["Gojira"]["mbid"] == "mb-gojira" and names["Gojira"]["source"] == "music-companion"
    content.set_artist_status(names["Ghost"]["id"], "mute")
    assert content.seed_from_music_db(path, limit=10) == {"found": 4, "added": 0, "updated": 4}
    assert next(a for a in content.list_artists() if a["name"] == "Ghost")["status"] == "mute"     # a resync never undoes a mute
    assert (path.stat().st_mtime_ns, path.stat().st_size) == before                             # never modifies the other project's data
    assert content.seed_from_music_db(path, limit=2)["found"] == 2 and len(content.list_artists()) == 4        # a smaller limit never un-follows anyone
    assert content.seed_from_music_db(tmp_path / "missing.sqlite") == {"found": 0, "added": 0, "updated": 0}


# =============================================================== fetch loops (network faked)

class FakeMB:
    def __init__(self, responses):
        self.responses, self.calls = responses, []

    async def get(self, path, **params):
        self.calls.append((path, params))
        return self.responses[path]


def test_attach_art_fills_meta_image_and_survives_a_bad_lookup(monkeypatch):
    """One release group's art fails to resolve (network hiccup, bad id, whatever) — that must never lose the
    others', or the whole sync. front_thumb() itself already turns a 404 into None (tested in test_coverart.py);
    this covers attach_art()'s own job: wiring that per-item and not letting one exception stop the batch."""
    async def fake_front_thumb(mbid):
        if mbid == "rg-good":
            return "https://coverartarchive.org/release/x/y-250.jpg"
        if mbid == "rg-bad":
            raise httpx.ConnectError("boom")
        return None
    monkeypatch.setattr(coverart.client, "front_thumb", fake_front_thumb)

    items = [{"external_id": "rg-good", "title": "A"}, {"external_id": "rg-bad", "title": "B"}, {"external_id": "rg-none", "title": "C"}]
    run(releases.attach_art(items))
    assert items[0]["meta"]["image"] == "https://coverartarchive.org/release/x/y-250.jpg"
    assert items[1]["meta"]["image"] is None            # the failed lookup didn't crash attach_art()...
    assert items[2]["meta"]["image"] is None             # ...and didn't stop it reaching the next item either


def test_releases_fetch_stores_cover_art_in_item_meta(monkeypatch):
    content.add_artist("Gojira")
    aid = content.list_artists()[0]["id"]
    content.set_mbid(aid, "mb-gojira")
    fake = FakeMB({"release-group": RG})
    monkeypatch.setattr(musicbrainz, "client", fake)
    monkeypatch.setattr(releases.mb, "client", fake)
    monkeypatch.setattr(coverart.client, "front_thumb", lambda mbid: _resolved("https://coverartarchive.org/release/x/y-250.jpg"))
    settings = {"batch": 30, "lookback_days": 200, "horizon_days": 365, "types": ["Album", "EP", "Single"]}

    run(releases.widget.fetch(settings))
    got = content.list_items("release")["items"]
    assert got and all(i["meta"]["image"] == "https://coverartarchive.org/release/x/y-250.jpg" for i in got)


async def _resolved(value):
    return value


def test_releases_fetch_baselines_then_flags_only_new(monkeypatch):
    content.add_artist("Gojira")
    aid = content.list_artists()[0]["id"]
    content.set_mbid(aid, "mb-gojira")
    fake = FakeMB({"release-group": RG})
    monkeypatch.setattr(musicbrainz, "client", fake)
    monkeypatch.setattr(releases.mb, "client", fake)
    settings = {"batch": 30, "lookback_days": 200, "horizon_days": 365, "types": ["Album", "EP", "Single"]}       # cutoff 2026-03: the 2019 release is out

    assert run(releases.widget.fetch(settings))["new"] == 2                                          # the album and the EP (the live album is filtered out)
    assert fake.calls[0] == ("release-group", {"artist": "mb-gojira", "type": "album|ep|single", "limit": 100})
    assert content.list_items("release")["new"] == 0                   # first pass = baseline
    assert checked_at("mb_checked_at") is not None

    fake.responses["release-group"] = {"release-groups": RG["release-groups"] + [
        {"id": "rg-fresh", "title": "Fresh Drop", "primary-type": "Single", "secondary-types": [], "first-release-date": "2026-10-02"}]}
    assert run(releases.widget.fetch(settings))["checked"] == 0                    # checked a moment ago: left alone (each artist is looked at about once a day)
    assert run(releases.widget.fetch({**settings, "_forced": True}))["checked"] == 0    # even "Sync now" leaves anyone checked in the last hour alone
    age_checks()
    assert run(releases.widget.fetch({**settings, "_forced": True}))["new"] == 1   # …but an hour on, it looks again
    got = content.list_items("release")
    assert got["new"] == 1 and [i["title"] for i in got["items"] if i["status"] == "new"] == ["Fresh Drop"]
    view = releases.widget.view(None, settings, NOW)
    assert view["following"] == 1 and view["new"] == 1


def test_releases_resolves_a_missing_artist_id_by_exact_name(monkeypatch):
    content.add_artist("Ghost")
    fake = FakeMB({"artist": {"artists": [{"id": "wrong", "name": "Ghostface Killah", "score": 100}, {"id": "mb-ghost", "name": "GHOST", "score": 98}]},
                   "release-group": {"release-groups": []}})
    monkeypatch.setattr(musicbrainz, "client", fake); monkeypatch.setattr(releases.mb, "client", fake)
    run(releases.widget.fetch({"batch": 5, "lookback_days": 90, "horizon_days": 365, "types": ["Album"]}))
    assert content.list_artists()[0]["mbid"] == "mb-ghost"                    # exact name only — not the near miss
    assert fake.calls[0][0] == "artist" and fake.calls[1][1] == {"artist": "mb-ghost", "type": "album", "limit": 100}

    content.add_artist("Nobody Real")
    fake.responses["artist"] = {"artists": [{"id": "x", "name": "Somebody Else", "score": 100}]}
    run(releases.widget.fetch({"batch": 5, "lookback_days": 90, "horizon_days": 365, "types": ["Album"]}))
    nobody = next(a for a in content.list_artists() if a["name"] == "Nobody Real")
    assert nobody["mbid"] is None and checked_at("mb_checked_at", "Nobody Real") is not None      # no wrong artist guessed; not retried every run


def handler_factory(routes):
    def handler(request: httpx.Request) -> httpx.Response:
        for prefix, resp in routes.items():
            if str(request.url).startswith(prefix):
                return resp(request) if callable(resp) else resp
        return httpx.Response(404)
    return handler


def patch_http(monkeypatch, module, routes):
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kw: REAL_CLIENT(transport=httpx.MockTransport(handler_factory(routes)), **kw))


def test_radar_fetch_sends_location_and_key_and_reports_bad_keys(monkeypatch):
    content.add_artist("Ghost")
    seen = {}
    def ok(req):
        seen.update(dict(req.url.params))
        return httpx.Response(200, json=TM)
    patch_http(monkeypatch, radar, {"https://app.ticketmaster.com/": ok})
    monkeypatch.setattr(radar, "asyncio", SimpleNamespace(sleep=lambda s: REAL_SLEEP(0)))         # skip the politeness delay for this widget only
    settings = {"api_key": "K" * 20, "latlong": "53.48,-2.24", "radius_miles": 50, "batch": 10}
    assert run(radar.widget.fetch(settings))["checked"] == 1
    assert seen["keyword"] == "Ghost" and seen["latlong"] == "53.48,-2.24" and seen["radius"] == "50" and seen["unit"] == "miles" and seen["apikey"] == "K" * 20
    assert sorted(i["title"] for i in content.list_items("radar")["items"]) == ["Ghost - Skeletá Tour", "Support acts"]

    forced = {**settings, "_forced": True}
    age_checks()
    patch_http(monkeypatch, radar, {"https://app.ticketmaster.com/": httpx.Response(401)})
    with pytest.raises(RuntimeError, match="rejected the API key"):
        run(radar.widget.fetch(forced))
    patch_http(monkeypatch, radar, {"https://app.ticketmaster.com/": httpx.Response(429)})
    with pytest.raises(RuntimeError, match="rate limit"):
        run(radar.widget.fetch(forced))


def test_radar_view_drops_past_gigs():
    content.upsert_items("radar", "ticketmaster", [item("past", "2026-08-01"), item("future", "2026-12-01")], baseline=True)
    assert [i["date"] for i in radar.widget.view(None, {}, NOW)["items"]] == ["2026-12-01"]


def test_news_fetch_survives_one_broken_feed(monkeypatch):
    patch_http(monkeypatch, news, {"https://good.example/": httpx.Response(200, content=RSS), "https://bad.example/": httpx.Response(500)})
    settings = sections({"id": "good", "name": "Good", "url": "https://good.example/feed", "enabled": True},
                        {"id": "bad", "name": "Bad", "url": "https://bad.example/feed", "enabled": True},
                        {"id": "off", "name": "Off", "url": "https://off.example/feed", "enabled": False})
    out = run(news.widget.fetch(settings))
    assert out["ok"] == 1 and out["errors"] == ["Bad (Music): HTTPStatusError"]
    assert out["feeds"]["good"] == {"ok": True, "items": 4, "last24": 0} and out["feeds"]["bad"]["ok"] is False and "off" not in out["feeds"]
    assert {i["source"] for i in content.list_items("news")["items"]} == {"good"}
    assert content.list_items("news")["new"] == 0                   # stories never arrive as "new" any more

    patch_http(monkeypatch, news, {"https://good.example/": httpx.Response(500), "https://bad.example/": httpx.Response(500)})
    with pytest.raises(RuntimeError, match=r"Good \(Music\): HTTPStatusError; Bad"):
        run(news.widget.fetch(settings))                                                        # everything failing IS an error (stale badge)


def test_news_fetch_prunes_each_section_by_its_own_retention(monkeypatch):
    content.upsert_items("news", "good", [item("old", artist=None)], baseline=True)
    content.upsert_items("news", "gone-feed", [item("orphan", artist=None)], baseline=True)
    with db.db() as con:
        con.execute("UPDATE feed_items SET last_seen = ?", (int(time.time()) - 100 * 86400,))
    patch_http(monkeypatch, news, {"https://good.example/": httpx.Response(200, content=RSS)})
    run(news.widget.fetch(sections({"id": "good", "name": "Good", "url": "https://good.example/feed", "enabled": True}, keep=180)))
    left = {i["title"] for i in content.list_items("news")["items"]}
    assert "Title old" in left                                       # 100 days < the section's 180
    assert "Title orphan" not in left                                     # its feed is in no section any more: gone after 30 days


def test_news_fetch_keeps_what_you_set_on_a_story_through_a_refresh(monkeypatch):
    patch_http(monkeypatch, news, {"https://good.example/": httpx.Response(200, content=RSS)})
    settings = sections({"id": "good", "name": "Good", "url": "https://good.example/feed", "enabled": True})
    run(news.widget.fetch(settings))
    with db.db() as con:
        con.execute("UPDATE feed_items SET meta = json_set(meta, '$.read', json('true'), '$.vote', 1, '$.revealed', json('true')) WHERE external_id = 'ex.com/1'")
    run(news.widget.fetch(settings))                                 # the same story comes round again
    meta = next(i for i in content.list_items("news")["items"] if i["title"] == "Gojira announce huge tour")["meta"]
    assert meta["read"] is True and meta["vote"] == 1 and meta["revealed"] is True and meta["summary"] == "Tour dates & vinyl"


def test_match_artist_tags_prefers_longest_name_and_ignores_partial_words():
    assert news.match_artist_tags("Ghost B.C. announces a tour", ["Ghost", "Ghost B.C."]) == ["Ghost B.C."]
    assert news.match_artist_tags("A ghostwriter's tale", ["Ghost"]) == []                # not part of a larger word
    assert news.match_artist_tags("No mention here", ["Gojira"]) == []
    assert news.match_artist_tags("Mastodon and Gojira co-headline", ["Gojira", "Mastodon"]) == ["Mastodon", "Gojira"]  # order of appearance in the title
    assert news.match_artist_tags("", ["Gojira"]) == [] and news.match_artist_tags("Gojira tour", []) == []


def test_news_fetch_tags_music_stories_with_mentioned_followed_artists(monkeypatch):
    content.add_artist("Gojira")
    patch_http(monkeypatch, news, {"https://good.example/": httpx.Response(200, content=RSS)})
    run(news.widget.fetch(sections({"id": "good", "name": "Good", "url": "https://good.example/feed", "enabled": True})))
    items = {i["title"]: i for i in content.list_items("news")["items"]}
    assert items["Gojira announce huge tour"]["meta"]["artists"] == ["Gojira"]
    assert items["Celebrity gossip"]["meta"]["artists"] == []                             # no follow mentioned -> tagged, but empty


def test_only_the_music_section_tags_bands(monkeypatch):
    content.add_artist("Gojira")
    patch_http(monkeypatch, news, {"https://good.example/": httpx.Response(200, content=RSS)})
    run(news.widget.fetch(sections({"id": "good", "name": "Good", "url": "https://good.example/feed", "enabled": True}, sid="world")))
    assert all("artists" not in i["meta"] for i in content.list_items("news")["items"])


# =============================================================== booked gigs + settings validation

def test_gigs_view_counts_down_and_splits_past_from_upcoming(client):
    with db.db() as con:
        for a, d in (("Old Band", "2026-08-01"), ("Gojira", "2026-09-26"), ("Mastodon", "2026-10-30"), ("Tonight", "2026-09-21")):
            con.execute("INSERT INTO gigs (artist, venue, city, date, doors, created_at) VALUES (?, 'V', 'C', ?, '19:00', 0)", (a, d))
    v = gigs.widget.view(None, {}, NOW)
    assert v["next"]["artist"] == "Tonight" and v["next"]["in_days"] == 0
    assert [(g["artist"], g["in_days"]) for g in v["upcoming"]] == [("Tonight", 0), ("Gojira", 5), ("Mastodon", 39)]
    assert [g["artist"] for g in v["past"]] == ["Old Band"] and v["count"] == 3


def test_content_settings_are_validated_and_secrets_stay_secret():
    r = radar.widget
    assert r.merge_settings({"api_key": "OLDKEYOLDKEYOLDKEY1"}, {"api_key": ""})["api_key"] == "OLDKEYOLDKEYOLDKEY1"        # blank keeps the stored key
    assert r.public_settings({"api_key": "SECRETSECRETSECRET1", "radius_miles": 50}) == {"radius_miles": 50, "has_api_key": True}
    assert r.merge_settings({}, {"latlong": " 53.48 , -2.24 "})["latlong"] == "53.48,-2.24"
    for bad in ({"latlong": "nowhere"}, {"latlong": "95,0"}, {"radius_miles": 2}, {"api_key": "too short"}, {"batch": 1}):
        with pytest.raises(ValueError):
            r.merge_settings({}, bad)
    for w, bad in ((releases.widget, {"types": ["Podcast"]}), (releases.widget, {"lookback_days": 1}), (vinyl.widget, {"max_pages": 0}), (vinyl.widget, {"shops": [{"name": "x", "url": "ftp://x"}]}), (vinyl.widget, {"shops": [{"name": "x", "url": "https://x", "collection": "Not A Handle!"}]}),
                   (news.widget, {"feeds": []}), (news.widget, {"latest_hours": 1}), (news.widget, {"f1_watched": "17"}),
                   (news.widget, {"sections": [{"name": "x", "feeds": [{"name": "x", "url": "ftp://x"}]}]}),
                   (news.widget, {"sections": [{"name": "x", "exclude": "vinyl"}]}), (news.widget, {"sections": [{"name": "x", "keep_days": 1}]}),
                   (news.widget, {"sections": []})):
        with pytest.raises(ValueError):
            w.merge_settings({}, bad)
    secs = news.widget.merge_settings({}, {"sections": [{"name": "A", "feeds": [{"name": "Same", "url": "https://a/f"}, {"name": "Same", "url": "https://b/f"}]},
                                                       {"name": "A", "feeds": [{"id": "a-same", "name": "Again", "url": "https://c/f"}]}, {"name": "Archive"}]})["sections"]
    assert [s["id"] for s in secs] == ["a", "a-2", "archive-2"]                            # section ids unique, and never one of the page's own tabs
    assert [f["id"] for s in secs for f in s["feeds"]] == ["a-same", "a-same-2", "a-same-2-2"]   # feed ids unique across every section


# =============================================================== catch-up backlog

def test_a_backlog_makes_the_widget_ask_for_an_early_rerun(monkeypatch):
    for n in ("A", "B", "C"):
        content.add_artist(n)
    assert content.count_unchecked("mb_checked_at") == 3
    fake = FakeMB({"artist": {"artists": []}, "release-group": {"release-groups": []}})
    monkeypatch.setattr(musicbrainz, "client", fake); monkeypatch.setattr(releases.mb, "client", fake)
    settings = {"batch": 2, "lookback_days": 31, "horizon_days": 365, "types": ["Album"]}
    out = run(releases.widget.fetch(settings))
    assert out["checked"] == 2 and out["pending"] == 1                                   # one artist still unvisited
    assert releases.widget.retry_after(out) == 20                                        # so: come back shortly…
    out = run(releases.widget.fetch(settings))
    assert out["pending"] == 0 and releases.widget.retry_after(out) is None              # …until everyone has had a look, then wait for the schedule


def test_artists_are_only_rechecked_once_they_are_a_day_stale():
    for n in ("A", "B", "C"):
        content.add_artist(n)
    ids = {a["name"]: a["id"] for a in content.list_artists()}
    now = int(time.time())
    with db.db() as con:
        con.execute("UPDATE followed_artists SET mb_checked_at = ? WHERE name = 'A'", (now - 2 * 3600,))          # 2 hours ago
        con.execute("UPDATE followed_artists SET mb_checked_at = ? WHERE name = 'B'", (now - 30 * 3600,))         # yesterday
    names = lambda age: sorted(a["name"] for a in content.pick_artists("mb_checked_at", 10, min_age=age))
    assert names(content.FRESH_SECONDS) == ["B", "C"] and names(content.FORCED_SECONDS) == ["A", "B", "C"] and names(60) == ["A", "B", "C"] and names(0) == ["A", "B", "C"]
    assert content.count_stale("mb_checked_at", content.FRESH_SECONDS) == 2 and content.count_stale("mb_checked_at", 60) == 3


# =============================================================== scheduler: runs never overlap

def test_a_manual_refresh_never_overlaps_a_running_fetch():
    """Regression: a scheduled run and a 'sync now' used to run concurrently, and the one finishing last overwrote the other's result."""
    from app.scheduler import Scheduler
    from app.widgets.base import Widget

    class Slow(Widget):
        id, title, interval, defaults = "slowtest", "Slow", 3600, {}
        active = peak = runs = 0

        async def fetch(self, settings):
            Slow.active += 1; Slow.peak = max(Slow.peak, Slow.active); Slow.runs += 1
            await asyncio.sleep(0.05)
            Slow.active -= 1
            return {"n": Slow.runs}

    w = Slow()
    events = []

    async def scenario():
        sched = Scheduler({"slowtest": w}, events.append)
        first = asyncio.create_task(sched.run_once(w))            # e.g. the scheduled run…
        await asyncio.sleep(0.01)
        for _ in range(5):
            sched.refresh("slowtest")                             # …while the user hammers "Sync now"
        await first
        await asyncio.sleep(0.3)                                  # let the queued run finish
    from app import config as cfg
    saved = cfg.NO_FETCH
    cfg.NO_FETCH = False
    try:
        asyncio.run(scenario())
    finally:
        cfg.NO_FETCH = saved
    assert Slow.peak == 1                                         # never two at once
    assert Slow.runs == 2                                         # the running one + ONE coalesced follow-up (not five)


# =============================================================== 200 followed artists, the re-check migration, the CSP

def test_the_top_three_hundred_artists_are_followed_by_default_and_plays_beat_one_off_gigs(tmp_path):
    assert content.SEED_LIMIT == 300 and content.seed_from_music_db.__kwdefaults__["limit"] == 300
    path = tmp_path / "many.sqlite"
    con = sqlite3.connect(path)
    con.executescript("""CREATE TABLE artists (id INTEGER PRIMARY KEY, name TEXT, mbid TEXT);
      CREATE TABLE scrobbles (id INTEGER PRIMARY KEY, artist_id INTEGER);
      CREATE TABLE albums (id INTEGER PRIMARY KEY, artist_id INTEGER);
      CREATE TABLE vinyl_holdings (id INTEGER PRIMARY KEY, album_id INTEGER, discogs_release_id INTEGER);
      CREATE TABLE setlists (id INTEGER PRIMARY KEY, artist_id INTEGER);""")
    con.executemany("INSERT INTO artists (id, name) VALUES (?, ?)", [(i, f"Band {i}") for i in range(1, 351)])
    con.executemany("INSERT INTO scrobbles (artist_id) VALUES (?)", [(i,) for i in range(1, 351) for _ in range(60 + i)])
    con.execute("INSERT INTO artists (id, name) VALUES (900, 'One Gig Support')")
    con.execute("INSERT INTO setlists (id, artist_id) VALUES (1, 900)")
    con.commit(); con.close()
    assert content.seed_from_music_db(path)["found"] == 300 and len(content.list_artists()) == 300
    by_name = {a["name"]: a for a in content.list_artists()}
    assert by_name["Band 350"]["weight"] > 4.0 and "One Gig Support" not in by_name     # 410 plays (~8.2) beats 1 gig (1.0)


def test_the_recheck_migration_sends_every_artist_back_through_the_new_releases_query():
    content.add_artist("Ghost"); content.add_artist("Sabaton")
    for a in content.list_artists():
        content.mark_checked(a["id"], "mb_checked_at"); content.mark_checked(a["id"], "radar_checked_at")
    assert content.count_unchecked("mb_checked_at") == 0
    with db.db() as con:
        con.executescript((db.MIGRATIONS / "006_recheck_releases.sql").read_text())
    assert content.count_unchecked("mb_checked_at") == 2 and content.count_unchecked("radar_checked_at") == 0        # only releases is redone


def test_artwork_hosts_are_the_only_images_the_csp_lets_through(client):
    csp = client.get("/guest").headers["content-security-policy"]
    img = next(part for part in csp.split(";") if part.strip().startswith("img-src"))
    assert set(img.split()[1:]) == {"'self'", "data:", "https://cdn.shopify.com", "https://imagescdn.juno.co.uk", "https://static.wixstatic.com", "https://www.svartrecords.com", "https://www.plastichead.com", "https://coverartarchive.org", "https://archive.org", "https://*.archive.org",
                                     "https://i.scdn.co",                                         # Spotify artwork, for the Music page's player bar
                                     *(f"https://{h}" for h in news.IMAGE_HOSTS)}                # the News page's story pictures — the same list ingest keeps
    assert "script-src 'self'" in [part.strip() for part in csp.split(";")]                    # scripts are still first-party only


# =============================================================== releases: last month + everything announced, oldest to newest

def test_releases_read_oldest_to_newest_only_a_month_back_pins_first():
    """The one card that runs oldest -> newest: last month's releases, then what's announced, furthest away last."""
    cfg = {**releases.widget.defaults}                                            # NOW = 21 Sep 2026: the window opens 21 Aug
    assert cfg["lookback_days"] == 31
    content.upsert_items("release", "mb", [
        {"external_id": "1", "artist": "X", "title": "Far", "date": "2027-02-05", "meta": {"type": "Album", "secondary": []}},
        {"external_id": "2", "artist": "X", "title": "Soon", "date": "2026-10-02", "meta": {"type": "Album", "secondary": []}},
        {"external_id": "3", "artist": "X", "title": "Last week", "date": "2026-09-14", "meta": {"type": "Album", "secondary": []}},
        {"external_id": "4", "artist": "X", "title": "Five weeks ago", "date": "2026-08-14", "meta": {"type": "Album", "secondary": []}},
        {"external_id": "5", "artist": "X", "title": "Ages ago", "date": "2026-03-01", "meta": {"type": "Album", "secondary": []}},
        {"external_id": "6", "artist": "X", "title": "This year, day unknown", "date": "2026", "meta": {"type": "Album", "secondary": []}}], baseline=True)
    titles = lambda: [i["title"] for i in releases.widget.view(None, cfg, NOW)["items"]]
    assert titles() == ["Last week", "Soon", "This year, day unknown", "Far"]     # ascending; '2026' (no day) sorts as the end of 2026; older than a month is gone
    pin = next(i["id"] for i in releases.widget.view(None, cfg, NOW)["items"] if i["title"] == "Far")
    content.set_status(pin, "pinned")
    assert titles() == ["Far", "Last week", "Soon", "This year, day unknown"]      # pinned first, the rest still oldest to newest
    assert [i["title"] for i in releases.widget.view(None, {**cfg, "lookback_days": 60}, NOW)["items"]][1] == "Five weeks ago"       # the window is a setting (after the pin)


def test_releases_lookback_is_validated_and_defaults_to_a_month():
    assert releases.widget.merge_settings({}, {"lookback_days": 45})["lookback_days"] == 45
    for bad in (0, 3, 400, "31"):
        with pytest.raises(ValueError):
            releases.widget.merge_settings({}, {"lookback_days": bad})


def test_the_musicbrainz_window_keeps_partial_current_year_dates():
    rgs = {"release-groups": [
        {"id": "a", "title": "Edge", "primary-type": "Album", "secondary-types": [], "first-release-date": "2026-08-21"},
        {"id": "b", "title": "Just out", "primary-type": "Album", "secondary-types": [], "first-release-date": "2026-08-20"},
        {"id": "c", "title": "Year only", "primary-type": "Album", "secondary-types": [], "first-release-date": "2026"},
        {"id": "d", "title": "Month only", "primary-type": "Album", "secondary-types": [], "first-release-date": "2026-11"}]}
    got = [i["title"] for i in releases.parse_release_groups(rgs, "X", cutoff="2026-08-21", horizon="2027-09-21", types=["Album"])]
    assert got == ["Edge", "Year only", "Month only"]


def test_musicbrainz_browse_paginates_up_to_cap(monkeypatch):
    calls = []

    class PagedMB:
        async def get(self, path, **params):
            calls.append((path, params))
            off = params.get("offset", 0)
            rgs = [{"id": f"rg-{off + i}", "title": f"Album {off + i}", "primary-type": "Album", "secondary-types": [], "first-release-date": "2027-01-01"} for i in range(100)]
            return {"release-group-count": 650, "release-groups": rgs}

    monkeypatch.setattr(releases.mb, "client", PagedMB())
    got = run(releases.fetch_artist_release_groups("mb-x", "Gojira", ["Album"]))
    assert len(got) == releases.BROWSE_MAX_PAGES * 100
    assert [c[1].get("offset", 0) for c in calls] == [0, 100, 200, 300, 400]


WIKI_LIST_HTML = """
<h2><span class="mw-headline" id="January">January</span><span class="mw-editsection">[edit]</span></h2>
<table class="wikitable">
  <tr><th>Release date</th><th>Artist</th><th>Album</th><th>Genre</th><th>Label</th><th>Ref.</th></tr>
  <tr><td colspan="6">Go to: January | February</td></tr>
  <tr><th rowspan="2">January 22</th><td><a href="/wiki/Clutch_(band)">Clutch</a></td><td><i><a href="/wiki/Wasted_Lands">Wasted Lands</a></i></td><td>Rock</td><td>Weathermaker</td><td><sup class="reference">[1]</sup></td></tr>
  <tr><td>Saxon</td><td><i>Gods of Thunder</i></td><td>Metal</td><td>Silver</td><td></td></tr>
</table>
<h2><span class="mw-headline" id="February">February</span></h2>
<table class="wikitable">
  <tr><th>Release date</th><th>Artist</th><th>Album</th><th>Genre</th><th>Label</th><th>Ref.</th></tr>
  <tr><th>February 26</th><td>Slash featuring Myles Kennedy and the Conspirators</td><td><i><a href="/wiki/Flying_Blind_(Slash_album)">Flying Blind</a></i><sup class="reference">[2]</sup></td><td>Hard rock</td><td>Gibson</td><td></td></tr>
</table>
<h2><span class="mw-headline" id="March">March</span></h2>
<table class="wikitable">
  <tr><th>Release date</th><th>Artist</th><th>Album</th><th>Genre</th><th>Label</th><th>Ref.</th></tr>
  <tr><th>March 5</th><td>Tesseract</td><td><i>Arc_One: Obscura</i></td><td>Prog metal</td><td>Nuclear Blast</td><td></td></tr>
  <tr><th>March 19</th><td>The DragonForce</td><td><i><a class="new" href="/w/index.php?title=Red&action=edit&redlink=1">DragonForce</a></i></td><td>Power metal</td><td>Napalm</td><td></td></tr>
</table>
<h2><span class="mw-headline" id="Unscheduled_and_TBA">Unscheduled and TBA</span></h2>
<table class="wikitable">
  <tr><th>Artist</th><th>Album</th><th>Genre</th><th>Label</th><th>Ref.</th></tr>
  <tr><td>Ghost</td><td><i>TBA</i></td><td>Metal</td><td>Loma Vista</td><td></td></tr>
  <tr><td>Gojira</td><td><i>Future Echo</i></td><td>Metal</td><td>Roadrunner</td><td></td></tr>
</table>
"""

WIKI_METAL_HTML = """
<h2><span class="mw-headline" id="February">February</span></h2>
<table class="wikitable">
  <tr><th>Day</th><th>Artist</th><th>Album</th></tr>
  <tr><td>5</td><td>As I Lay Dying</td><td>As I Lay Dying<sup class="reference">[10]</sup></td></tr>
  <tr><td>12</td><td>Extreme</td><td>Paris Rising (live album)</td></tr>
  <tr><td>19</td><td>Megadeth</td><td>Rust (reissue)</td></tr>
  <tr><td>26</td><td>Anthrax</td><td>Old Best (compilation album)</td></tr>
</table>
<h2><span class="mw-headline" id="March">March</span></h2>
<table class="wikitable">
  <tr><th>Day</th><th>Artist</th><th>Album</th></tr>
  <tr><td>5</td><td>Tesseract</td><td>Arc_One: Obscura (EP)</td></tr>
</table>
"""


def test_wikipedia_html_parser_and_cross_page_artist_matching():
    entries = releases.parse_wikipedia_html(WIKI_LIST_HTML, 2027, "List of 2027 albums")
    metal_entries = releases.parse_wikipedia_html(WIKI_METAL_HTML, 2027, "2027 in heavy metal music")

    assert any(e["artist"] == "Saxon" and e["date"] == "2027-01-22" and e["url"] == "https://en.wikipedia.org/wiki/List_of_2027_albums#January" for e in entries)
    assert any(e["artist"] == "Clutch" and e["url"] == "https://en.wikipedia.org/wiki/Wasted_Lands" for e in entries)
    assert any(e["artist"] == "Gojira" and e["title"] == "Future Echo" and e["date"] == "2027" for e in entries)
    assert not any(e["artist"] == "Ghost" for e in entries)                                      # 'TBA' album skipped
    assert not any(e["artist"] == "Megadeth" for e in metal_entries)                             # '(reissue)' skipped

    artists = [{"name": n} for n in ("Clutch", "Slash", "TesseracT", "DragonForce", "As I Lay Dying", "Extreme", "Anthrax", "Gojira")]
    matched = releases.match_wikipedia_releases(entries + metal_entries, artists, cutoff="2026-11-01", horizon="2027-12-31", types=["Album"])
    by_artist = {i["artist"]: i for i in matched}
    assert set(by_artist) == {"Clutch", "Slash", "As I Lay Dying", "DragonForce", "Gojira"}
    assert by_artist["Slash"]["meta"]["credit"] == "Slash featuring Myles Kennedy and the Conspirators"
    assert by_artist["DragonForce"]["url"] == "https://en.wikipedia.org/wiki/List_of_2027_albums#March"     # redlink ignored -> section anchor
    assert "TesseracT" not in by_artist                                                          # '(EP)' from metal page overrides untagged List row

    with_ep = releases.match_wikipedia_releases(entries + metal_entries, artists, cutoff="2026-11-01", horizon="2027-12-31", types=["Album", "EP"], include_extras=True)
    by_artist_all = {i["artist"]: i for i in with_ep}
    assert by_artist_all["TesseracT"]["subtitle"] == "EP"
    assert by_artist_all["Extreme"]["subtitle"] == "Live album"
    assert by_artist_all["Anthrax"]["subtitle"] == "Compilation"


def test_wikipedia_fetcher_handles_split_years_missing_pages_and_freshness_gate(monkeypatch):
    content.add_artist("Clutch")
    content.add_artist("Gojira")
    pages_called = []

    def handler(req):
        page = req.url.params["page"]
        pages_called.append(page)
        if page == "2026 in heavy metal music":
            return httpx.Response(200, json={"parse": {"text": "<h2><span class='mw-headline' id='December'>December</span></h2><table class='wikitable'><tr><th>Day</th><th>Artist</th><th>Album</th></tr><tr><td>4</td><td>Gojira</td><td>WinterLP</td></tr></table>"}})
        if page == "List of 2026 albums":
            return httpx.Response(200, json={"parse": {"text": "<p>Split into half years</p>"}})
        if page == "List of 2026 albums (July–December)":
            return httpx.Response(200, json={"parse": {"text": ""}})
        if page == "2027 in heavy metal music":
            return httpx.Response(200, json={"error": {"code": "missingtitle"}})
        if page == "List of 2027 albums":
            return httpx.Response(200, json={"parse": {"text": WIKI_LIST_HTML}})
        return httpx.Response(404)

    db.put_settings(releases.WIKI_KEY, {"checked_at": 0})
    monkeypatch.setattr(releases, "fetch_wikipedia_releases", REAL_WIKI_FETCH)
    monkeypatch.setattr(releases, "WIKI_GAP", 0)
    patch_http(monkeypatch, releases, {"https://en.wikipedia.org/": handler})
    from datetime import date
    got = run(releases.fetch_wikipedia_releases(date(2026, 11, 3), date(2027, 12, 4), settings={"types": ["Album"], "include_extras": False}, min_age=content.FRESH_SECONDS))
    assert sorted((i["artist"], i["title"], i["date"]) for i in got) == [
        ("Clutch", "Wasted Lands", "2027-01-22"),
        ("Gojira", "Future Echo", "2027"),
        ("Gojira", "WinterLP", "2026-12-04"),
    ]
    assert "List of 2026 albums (July–December)" in pages_called and "List of 2026 albums (January–June)" not in pages_called
    # Second batch inside min_age skips Wikipedia completely
    pages_called.clear()
    assert run(releases.fetch_wikipedia_releases(date(2026, 11, 3), date(2027, 12, 4), settings={"types": ["Album"], "include_extras": False}, min_age=content.FRESH_SECONDS)) is None
    assert pages_called == []

    # HTTP failure returns None gracefully
    db.put_settings(releases.WIKI_KEY, {"checked_at": 0})
    patch_http(monkeypatch, releases, {"https://en.wikipedia.org/": httpx.Response(503)})
    assert run(releases.fetch_wikipedia_releases(date(2026, 11, 3), date(2027, 12, 4), settings={"types": ["Album"], "include_extras": False}, min_age=content.FRESH_SECONDS)) is None


def test_releases_cross_source_dedup_inherits_curation_and_upgrades_partial_date():
    # 1. Wikipedia discovers the album first; owner pins one and dismisses another
    content.upsert_items("release", "wikipedia", [
        {"external_id": "wiki:clutch:wastedlands", "artist": "Clutch", "title": "Wasted Lands", "subtitle": "Album",
         "url": "https://en.wikipedia.org/wiki/Wasted_Lands", "date": "2027-01-22", "meta": {"type": "Album", "secondary": []}},
        {"external_id": "wiki:saxon:godsofthunder", "artist": "Saxon", "title": "Gods of Thunder", "subtitle": "Album",
         "url": "https://en.wikipedia.org/wiki/Gods", "date": "2027-01-22", "meta": {"type": "Album", "secondary": []}},
    ], baseline=False, inherit_status=True)
    items_before = {i["artist"]: i for i in content.list_items("release")["items"]}
    content.set_status(items_before["Clutch"]["id"], "pinned")
    content.set_status(items_before["Saxon"]["id"], "dismissed")

    # 2. MusicBrainz later adds both (with a partial year-only date for Clutch)
    content.upsert_items("release", "musicbrainz", [
        {"external_id": "mb-clutch", "artist": "Clutch", "title": "Wasted Lands", "subtitle": "Album",
         "url": "https://musicbrainz.org/release-group/mb-clutch", "date": "2027", "meta": {"type": "Album", "secondary": []}},
        {"external_id": "mb-saxon", "artist": "Saxon", "title": "Gods of Thunder", "subtitle": "Album",
         "url": "https://musicbrainz.org/release-group/mb-saxon", "date": "2027-01-22", "meta": {"type": "Album", "secondary": []}},
    ], baseline=False, inherit_status=True)

    view = releases.widget.view(None, releases.widget.defaults, NOW)
    assert view["new"] == 0                                                                      # neither re-flagged new
    assert [i["title"] for i in view["items"]] == ["Wasted Lands"]
    assert view["items"][0]["source"] == "musicbrainz" and view["items"][0]["status"] == "pinned"
    assert view["items"][0]["date"] == "2027-01-22"                                              # upgraded from Wikipedia's full date
    assert [i["artist"] for i in view["dismissed"]] == ["Saxon"] and view["dismissed"][0]["source"] == "musicbrainz"


def test_the_same_record_at_another_store_merges_and_disappears_once_bought():
    content.upsert_items("vinyl", "earache", [{"external_id": "e1", "artist": "Trivium", "title": "Crown In The Grave", "meta": {"shop": "Earache"}}], baseline=True)
    content.upsert_items("vinyl", "metal-injection", [{"external_id": "m1", "artist": "Trivium", "title": "Crown In The Grave (Metal Injection Exclusive)",
                                                      "meta": {"shop": "Metal Injection", "format": "2×LP", "price": "$24.98"}}], baseline=True)
    items = content.list_items("vinyl", source_priority=("earache", "metal-injection"))["items"]
    assert len(items) == 1 and items[0]["source"] == "earache" and items[0]["meta"]["also"][0]["shop"] == "Metal Injection"
    content.set_status(items[0]["id"], "purchased")
    assert content.list_items("vinyl", source_priority=("earache", "metal-injection"))["items"] == []     # bought from one: no longer on the radar from the other
