"""Application logic shared by the CLI and the web API."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .config import PHOENIX_TZ, Settings
from .listing import Listing, fold
from .matching import group_shows, same_show
from .store import Store, apply_sync
from .ticketmaster import TicketmasterError, fetch_music_feed

ONSALE_SOON = timedelta(hours=72)
# How far back unsent alerts are still worth sending: survives a missed or failed run without
# dumping the whole history on someone who has just turned notifications on.
NOTIFY_WINDOW = timedelta(hours=48)


def sync(store: Store, settings: Settings) -> list[dict]:
    events, complete = fetch_music_feed(
        settings.api_key, settings.lat, settings.lon, settings.radius_miles, settings.max_pages
    )
    if not events and store.listings():
        # A metro area doesn't lose every concert overnight; treat it as a bad response.
        raise TicketmasterError("Ticketmaster returned no events. Keeping the existing listings.")
    return apply_sync(store, events, complete=complete)


def _kind(listing: Listing) -> str:
    if listing.clean.is_addon:
        return "add-on"
    if listing.clean.is_package:
        return "hotel package"
    return "tickets"


def _matches_follow(show_names: set[str], follow_keys: set[str]) -> bool:
    # Exact match on folded names only: a prefix match would make "WAR" follow "War on Drugs".
    return bool(show_names & follow_keys)


def show_to_dict(group: list[Listing], follow_keys: set[str]) -> dict:
    primary = group[0]
    artists: list[str] = []
    for listing in group:
        for a in listing.artists:
            if fold(a) not in {fold(x) for x in artists}:
                artists.append(a)
    priced = [x for x in group if x.price_max is not None]
    names = {fold(a) for a in artists} | {fold(x.headliner) for x in group} | {fold(x.clean.headliner) for x in group}
    ages = sorted({x.clean.min_age for x in group if x.clean.min_age})
    flags = sorted({f for x in group for f in x.clean.flags})
    return {
        "id": primary.id,
        "title": primary.clean.title,
        "headliner": primary.headliner,
        "headliner_key": fold(primary.headliner),  # the follow key, so the UI needn't re-implement fold()
        "artists": artists,
        "venue": primary.venue,
        "city": primary.city,
        "date": primary.local_date,
        "time": primary.local_time[:5] if primary.local_time else None,
        "status": primary.status,
        "onsale_start": primary.onsale_start,
        "price_min": min((x.price_min for x in priced), default=None),
        "price_max": max((x.price_max for x in priced), default=None),
        "ages": ages,
        "flags": flags,
        "genre": next((x.genre for x in group if x.genre), None),
        "url": primary.url,
        "followed": _matches_follow(names, follow_keys),
        "listings": [{"id": x.id, "kind": _kind(x), "url": x.url, "name": x.name} for x in group],
    }


def shows(
    store: Store,
    q: str | None = None,
    followed_only: bool = False,
    genre: str | None = None,
    include_past: bool = False,
    removed: bool = False,
) -> list[dict]:
    follow_keys = {f["key"] for f in store.follows()}
    today = datetime.now(PHOENIX_TZ).date().isoformat()
    out = []
    for group in group_shows(store.listings(removed=removed)):
        s = show_to_dict(group, follow_keys)
        if not include_past and s["date"] and s["date"] < today:
            continue
        out.append(s)
    return filter_shows(out, q=q, followed_only=followed_only, genre=genre)


def filter_shows(
    rows: list[dict], q: str | None = None, followed_only: bool = False, genre: str | None = None
) -> list[dict]:
    out = []
    for s in rows:
        if followed_only and not s["followed"]:
            continue
        if genre and (s["genre"] or "").lower() != genre.lower():
            continue
        if q:
            hay = fold(" ".join([s["title"], s["venue"], *s["artists"]]))
            if not all(term in hay for term in fold(q).split()):
                continue
        out.append(s)
    return out


def alerts(store: Store, limit: int = 100, now: datetime | None = None) -> list[dict]:
    """Changes and upcoming on-sales for shows by artists you follow, newest first."""
    now = now or datetime.now(timezone.utc)
    followed = shows(store, followed_only=True, include_past=True)
    by_listing = {l["id"]: s for s in followed for l in s["listings"]}
    # Shows that have left the feed, so "cancelled" and "removed" alerts outlive the listing.
    gone = {
        l["id"]: s for s in shows(store, followed_only=True, include_past=True, removed=True) for l in s["listings"]
    }
    gone_listings = {x.id: x for x in store.listings(removed=True) if x.id in gone}
    live = store.listings() if gone else []
    feed = []
    for c in store.changes(limit=1000):
        lid = c["listing_id"]
        show = by_listing.get(lid) or gone.get(lid)
        if show is None:
            continue
        # A removal isn't news if the listing came back, or if only a duplicate (e.g. the hotel package) went away.
        if c["kind"] == "removed" and (lid in by_listing or any(same_show(gone_listings[lid], x) for x in live)):
            continue
        feed.append({**c, "show": show})
    for s in followed:
        if not s["onsale_start"]:
            continue
        start = datetime.fromisoformat(s["onsale_start"].replace("Z", "+00:00"))
        if now <= start <= now + ONSALE_SOON:
            feed.append({"kind": "onsale_soon", "detected_at": now.isoformat(), "old": None,
                         "new": s["onsale_start"], "listing_id": s["id"], "show": s})
    feed.sort(key=lambda a: a["detected_at"], reverse=True)
    # One alert per show per kind per sync: duplicate listings would otherwise repeat it.
    seen, unique = set(), []
    for a in feed:
        key = (a["show"]["id"], a["kind"], a["detected_at"])
        if key not in seen:
            seen.add(key)
            unique.append(a)
    return unique[:limit]


def alert_key(alert: dict) -> str:
    """Identity of an alert for "already sent" tracking.

    On-sale reminders are recomputed on every read, so they're keyed by on-sale time instead of detection time.
    """
    s = alert["show"]
    when = alert["new"] if alert["kind"] == "onsale_soon" else alert["detected_at"]
    return "|".join([alert["kind"], s["headliner_key"], fold(s["venue"]), s["date"] or "", when or ""])


def pending_alerts(store: Store, now: datetime | None = None) -> list[dict]:
    """Recent alerts that haven't been sent yet, oldest first."""
    now = now or datetime.now(timezone.utc)
    sent = store.notified()
    recent = [a for a in alerts(store, now=now) if datetime.fromisoformat(a["detected_at"]) >= now - NOTIFY_WINDOW]
    return [a for a in reversed(recent) if alert_key(a) not in sent]


def _when(iso: str | None) -> str:
    """'2030-01-02T17:00:00Z' -> 'Wed Jan 2, 10:00 AM' in Phoenix time."""
    if not iso:
        return "not announced"
    t = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(PHOENIX_TZ)
    return f"{t:%a %b} {t.day}, {t.hour % 12 or 12}:{t:%M %p}"


def describe(alert: dict) -> str:
    s, k = alert["show"], alert["kind"]
    onsale = _when(alert["new"]) if k in ("onsale", "onsale_soon") else ""
    where = f"{s['title']} @ {s['venue']} on {s['date'] or 'a date to be announced'}"
    return {
        "new": f"New show: {where}",
        "status": f"Status {alert['old']} -> {alert['new']}: {where}",
        "onsale": f"On-sale time is now {onsale}: {where}",
        "onsale_soon": f"Tickets go on sale {onsale}: {where}",
        "rescheduled": f"Rescheduled {alert['old']} -> {alert['new']}: {s['title']} @ {s['venue']}",
        "price": f"Price {alert['old'] or 'n/a'} -> {alert['new']}: {where}",
        "removed": f"No longer listed on Ticketmaster: {where}",
    }.get(k, f"{k}: {where}")
