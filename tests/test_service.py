from datetime import datetime, timezone
from pathlib import Path

import pytest

from showradar import service
from showradar.config import Settings
from showradar.store import apply_sync
from showradar.ticketmaster import TicketmasterError

from .conftest import make_event

T1, T2 = "2030-01-01T00:00:00+00:00", "2030-01-02T00:00:00+00:00"


def test_shows_merge_duplicates_and_search(store):
    apply_sync(store, [
        make_event("WAR", id="a", artists=("WAR",)),
        make_event("WAR  | Official Ticket + Hotel Packages", id="b", artists=("WAR",)),
        make_event("The War on Drugs", id="c", artists=("The War on Drugs",), venue="Arizona Financial Theatre"),
    ], T1)
    rows = service.shows(store)
    assert len(rows) == 2
    war = next(s for s in rows if s["title"] == "WAR")
    assert [x["kind"] for x in war["listings"]] == ["tickets", "hotel package"]
    assert [s["title"] for s in service.shows(store, q="financial")] == ["The War on Drugs"]


def test_follow_is_exact_not_prefix(store):
    apply_sync(store, [
        make_event("WAR", id="a", artists=("WAR",)),
        make_event("The War on Drugs", id="c", artists=("The War on Drugs",)),
    ], T1)
    store.follow("War")
    assert [s["title"] for s in service.shows(store, followed_only=True)] == ["WAR"]


def test_follow_matches_supporting_act_and_accents(store):
    apply_sync(store, [make_event("6LACK Tour", id="a", artists=("6LACK", "Eem Triplin")),
                       make_event("VALÉ", id="b", artists=())], T1)
    store.follow("eem triplin")
    store.follow("Vale")
    assert len(service.shows(store, followed_only=True)) == 2


def test_alerts_only_for_followed_and_once_per_show(store):
    apply_sync(store, [make_event("Kansas", id="k", artists=("Kansas",))], T1)
    store.follow("Kansas")
    apply_sync(store, [
        make_event("Kansas", id="k", artists=("Kansas",), status="cancelled"),
        make_event("Kansas | Official Ticket + Hotel Packages", id="k2", artists=("Kansas",)),
        make_event("Someone Else", id="s", artists=("Someone Else",), time="23:00:00"),
    ], T2)
    feed = service.alerts(store, now=datetime(2030, 1, 2, tzinfo=timezone.utc))
    assert sorted(a["kind"] for a in feed) == ["new", "status"]
    assert all(a["show"]["headliner"] == "Kansas" for a in feed)
    assert "cancelled" in service.describe(next(a for a in feed if a["kind"] == "status"))


def test_onsale_soon_alert(store):
    apply_sync(store, [make_event("Gilla Band", id="g", artists=("Gilla Band",), onsale="2030-01-02T17:00:00Z")], T1)
    store.follow("Gilla Band")
    soon = service.alerts(store, now=datetime(2030, 1, 1, 12, tzinfo=timezone.utc))
    assert [a["kind"] for a in soon] == ["onsale_soon"]
    later = service.alerts(store, now=datetime(2030, 1, 3, tzinfo=timezone.utc))
    assert later == []


def _alert_kinds(store):
    return sorted(a["kind"] for a in service.alerts(store, now=datetime(2030, 1, 2, tzinfo=timezone.utc)))


def test_removed_followed_show_raises_an_alert(store):
    store.follow("Kansas")
    kansas = make_event("Kansas", id="k", artists=("Kansas",))
    other = make_event("Other", id="o", artists=("Other",))
    apply_sync(store, [kansas, other], T1)
    apply_sync(store, [other], T2)
    assert _alert_kinds(store) == ["removed"]
    apply_sync(store, [kansas, other], "2030-01-03T00:00:00+00:00")
    assert _alert_kinds(store) == []  # it came back


def test_cancelled_alert_outlives_the_listing(store):
    store.follow("Kansas")
    other = make_event("Other", id="o", artists=("Other",))
    apply_sync(store, [make_event("Kansas", id="k", artists=("Kansas",)), other], T1)
    apply_sync(store, [make_event("Kansas", id="k", artists=("Kansas",), status="cancelled"), other], T2)
    apply_sync(store, [other], "2030-01-03T00:00:00+00:00")
    assert _alert_kinds(store) == ["removed", "status"]


def test_removing_only_a_duplicate_listing_is_not_an_alert(store):
    store.follow("Kansas")
    ticket = make_event("Kansas", id="k", artists=("Kansas",))
    apply_sync(store, [ticket, make_event("Kansas | Official Ticket + Hotel Packages", id="k2", artists=("Kansas",))], T1)
    apply_sync(store, [ticket], T2)
    assert _alert_kinds(store) == []


def test_empty_feed_keeps_existing_listings(store, monkeypatch):
    apply_sync(store, [make_event(id="a")], T1)
    monkeypatch.setattr(service, "fetch_music_feed", lambda *a: ([], True))
    with pytest.raises(TicketmasterError, match="no events"):
        service.sync(store, Settings("K", Path("x"), 0, 0, 40, 5))
    assert len(store.listings()) == 1


def test_onsale_times_are_readable(store):
    apply_sync(store, [make_event("Gilla Band", artists=("Gilla Band",), onsale="2030-01-02T17:00:00Z")], T1)
    store.follow("Gilla Band")
    alert = service.alerts(store, now=datetime(2030, 1, 1, 12, tzinfo=timezone.utc))[0]
    assert "go on sale Wed Jan 2, 10:00 AM" in service.describe(alert)
    assert "not announced" in service.describe({**alert, "kind": "onsale", "new": None})
