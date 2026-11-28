"""Business/lead persistence: upserts, provenance, DNC checks, distances."""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from ..db import jloads
from ..settings_store import get_setting
from .geo import haversine_miles

SOCIAL_DOMAINS = {
    "facebook.com": "Facebook", "fb.com": "Facebook", "instagram.com": "Instagram", "tiktok.com": "TikTok",
    "linktr.ee": "Linktree", "x.com": "X", "twitter.com": "X", "youtube.com": "YouTube",
    "linkedin.com": "LinkedIn", "yelp.com": "Yelp", "nextdoor.com": "Nextdoor", "pinterest.com": "Pinterest",
    "business.site": "Google Business Site",
}


def domain_of(url: str | None) -> str | None:
    if not url:
        return None
    if "://" not in url:
        url = "https://" + url
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host or None


def social_network(url: str | None) -> str | None:
    d = domain_of(url)
    if not d:
        return None
    for dom, name in SOCIAL_DOMAINS.items():
        if d == dom or d.endswith("." + dom):
            return name
    return None


def digits(phone: str | None) -> str | None:
    if not phone:
        return None
    d = re.sub(r"\D", "", phone)
    if len(d) == 11 and d.startswith("1"):
        d = d[1:]
    return d or None


def record_source(db, business_id: int, field: str, value, source: str, verification: str, source_url=None):
    db.execute(
        "INSERT INTO business_data_sources (business_id, field, value, source, source_url, verification, collected_at) "
        "VALUES (?,?,?,?,?,?,datetime('now')) ON CONFLICT(business_id, field, source) DO UPDATE SET "
        "value=excluded.value, source_url=excluded.source_url, verification=excluded.verification, collected_at=excluded.collected_at",
        (business_id, field, None if value is None else str(value)[:1000], source, source_url, verification),
    )


def upsert_from_place(db, place: dict, category: str, search_job_id: int | None) -> tuple[int, bool]:
    """Insert or refresh a business from a normalized Places result. Returns (id, is_new).
    CRM fields are never overwritten."""
    retention = get_setting(db, "retention")
    days = int(retention["provider_cache_days"])
    home = get_setting(db, "home_base")
    dist = None
    if place.get("lat") is not None and place.get("lng") is not None:
        dist = round(haversine_miles(home["lat"], home["lng"], place["lat"], place["lng"]), 1)

    row = db.execute("SELECT id, website_url, website_url_source FROM businesses WHERE place_id = ?",
                     (place["place_id"],)).fetchone()
    is_new = row is None
    if is_new:
        cur = db.execute(
            "INSERT INTO businesses (place_id, category, website_url, website_url_source, distance_miles, search_job_id, last_verified_at) "
            "VALUES (?,?,?,?,?,?,datetime('now'))",
            (place["place_id"], category, place.get("website"), "google_places" if place.get("website") else None,
             dist, search_job_id),
        )
        biz_id = cur.lastrowid
    else:
        biz_id = row["id"]
        # Only refresh website URL if we never had one or it came from Google before.
        if place.get("website") and (not row["website_url"] or row["website_url_source"] == "google_places"):
            db.execute("UPDATE businesses SET website_url = ?, website_url_source = 'google_places' WHERE id = ?",
                       (place["website"], biz_id))
        db.execute("UPDATE businesses SET distance_miles = COALESCE(?, distance_miles), last_verified_at = datetime('now'), "
                   "updated_at = datetime('now') WHERE id = ?", (dist, biz_id))

    db.execute(
        "INSERT INTO provider_place_cache (business_id, provider, payload, fetched_at, expires_at) "
        "VALUES (?, 'google_places', ?, datetime('now'), datetime('now', ?)) "
        "ON CONFLICT(business_id) DO UPDATE SET payload=excluded.payload, fetched_at=excluded.fetched_at, expires_at=excluded.expires_at",
        (biz_id, json.dumps(place), f"+{days} days"),
    )
    for f in ("name", "phone", "website", "address", "rating", "reviews", "business_status"):
        if place.get(f) is not None:
            record_source(db, biz_id, f, place.get(f), "google_places", "provider_reported")
    return biz_id, is_new


def get_lead(db, biz_id: int) -> dict | None:
    row = db.execute("SELECT * FROM lead_view WHERE id = ?", (biz_id,)).fetchone()
    if row is None:
        return None
    lead = dict(row)
    cache = db.execute("SELECT payload FROM provider_place_cache WHERE business_id = ? AND expires_at > datetime('now')",
                       (biz_id,)).fetchone()
    payload = jloads(cache["payload"], {}) if cache else {}
    lead["hours"] = payload.get("hours")
    lead["types"] = payload.get("types") or []
    lead["social_links"] = jloads(lead.get("social_links"), [])
    lead["opportunity_breakdown"] = jloads(lead.get("opportunity_breakdown"), {})
    lead["provider_cache_present"] = bool(cache)
    if not lead.get("maps_url") and lead.get("place_id"):
        # Building a link from a place ID is permitted even after content expiry.
        lead["maps_url"] = f"https://www.google.com/maps/place/?q=place_id:{lead['place_id']}"
    lead["sources"] = [dict(r) for r in db.execute(
        "SELECT field, value, source, source_url, verification, collected_at FROM business_data_sources WHERE business_id = ? ORDER BY field",
        (biz_id,))]
    return lead


def dnc_match(db, lead: dict) -> dict | None:
    """Return the matching do-not-contact record (by business, phone, email or domain), if any."""
    ph = digits(lead.get("phone"))
    em = (lead.get("email") or "").lower() or None
    dom = domain_of(lead.get("website_url"))
    row = db.execute(
        "SELECT * FROM dnc_records WHERE business_id = ? OR (phone IS NOT NULL AND phone = ?) "
        "OR (email IS NOT NULL AND email = ?) OR (domain IS NOT NULL AND domain = ?) LIMIT 1",
        (lead["id"], ph, em, dom),
    ).fetchone()
    return dict(row) if row else None


def recompute_distances(db) -> int:
    home = get_setting(db, "home_base")
    n = 0
    for r in db.execute("SELECT id, lat, lng FROM lead_view WHERE lat IS NOT NULL AND lng IS NOT NULL").fetchall():
        db.execute("UPDATE businesses SET distance_miles = ? WHERE id = ?",
                   (round(haversine_miles(home["lat"], home["lng"], r["lat"], r["lng"]), 1), r["id"]))
        n += 1
    return n


def purge_expired_provider_data(db) -> int:
    """Delete provider-restricted content past its retention window."""
    cur = db.execute("DELETE FROM provider_place_cache WHERE expires_at <= datetime('now')")
    db.execute("DELETE FROM business_data_sources WHERE source = 'google_places' AND business_id NOT IN "
               "(SELECT business_id FROM provider_place_cache)")
    return cur.rowcount
