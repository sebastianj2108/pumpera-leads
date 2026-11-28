"""Google Places API (New) client — official API only, field-masked requests.

Docs: https://developers.google.com/maps/documentation/places/web-service/text-search
Billing is per request and depends on the most expensive field in the field mask
(see settings → api_costs). We request the website/phone/rating fields up front
because qualification needs them, so Text Search is billed at the Enterprise SKU
(one request returns up to 20 places). Geocoding the starting address uses a
minimal Pro-SKU field mask.
"""
from __future__ import annotations

import requests

from . import usage

BASE = "https://places.googleapis.com/v1"
TIMEOUT = (6, 20)

SEARCH_FIELDS = [
    "places.id", "places.displayName", "places.formattedAddress", "places.addressComponents",
    "places.location", "places.types", "places.primaryType", "places.primaryTypeDisplayName",
    "places.businessStatus", "places.googleMapsUri",
    # Enterprise-SKU fields:
    "places.nationalPhoneNumber", "places.websiteUri", "places.rating", "places.userRatingCount",
    "places.regularOpeningHours.weekdayDescriptions",
    "nextPageToken",
]
DETAILS_FIELDS = [f.replace("places.", "") for f in SEARCH_FIELDS if f != "nextPageToken"]
GEOCODE_FIELDS = ["places.location", "places.formattedAddress", "places.addressComponents"]


class PlacesError(Exception):
    def __init__(self, message, status=None, retryable=False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class PlacesClient:
    def __init__(self, api_key: str, db, costs: dict, user_id=None, session: requests.Session | None = None):
        if not api_key:
            raise PlacesError("GOOGLE_PLACES_API_KEY is not configured. See Settings → Integrations.")
        self.key = api_key
        self.db = db
        self.costs = costs
        self.user_id = user_id
        self.http = session or requests.Session()
        self.requests_made = 0
        self.cost = 0.0

    # -- low level ---------------------------------------------------------
    def _call(self, method: str, url: str, field_mask: list[str], sku: str, body: dict | None = None, ref=None) -> dict:
        est = float(self.costs.get(sku, 0))
        usage.check_allowed(self.db, "google_places", est)   # raises LimitReached
        headers = {"X-Goog-Api-Key": self.key, "X-Goog-FieldMask": ",".join(field_mask),
                   "Content-Type": "application/json"}
        try:
            resp = self.http.request(method, url, json=body, headers=headers, timeout=TIMEOUT)
        except requests.RequestException as exc:
            # No billable event if the request never reached Google, but we record the attempt (cost 0).
            usage.record(self.db, "google_places", sku, 0.0, ok=False, user_id=self.user_id, ref=ref)
            raise PlacesError(f"Network error calling Google Places: {exc}", retryable=True) from exc
        self.requests_made += 1
        ok = resp.status_code == 200
        billed = est if ok else 0.0
        self.cost += billed
        usage.record(self.db, "google_places", sku, billed, ok=ok, user_id=self.user_id, ref=ref)
        if ok:
            return resp.json()
        try:
            err = resp.json().get("error", {})
            msg = err.get("message") or resp.text[:300]
        except ValueError:
            msg = resp.text[:300]
        if resp.status_code == 429:
            raise PlacesError(f"Google Places quota exceeded (429): {msg}", 429, retryable=True)
        if resp.status_code in (401, 403):
            raise PlacesError(f"Google Places rejected the API key ({resp.status_code}): {msg}. "
                              "Check that 'Places API (New)' is enabled and billing is active.", resp.status_code)
        raise PlacesError(f"Google Places error {resp.status_code}: {msg}", resp.status_code,
                          retryable=resp.status_code >= 500)

    # -- public ------------------------------------------------------------
    def geocode(self, text: str) -> dict | None:
        data = self._call("POST", f"{BASE}/places:searchText", GEOCODE_FIELDS, "places_text_search_pro",
                          {"textQuery": text, "pageSize": 1}, ref="geocode")
        places = data.get("places") or []
        if not places:
            return None
        p = places[0]
        loc = p.get("location") or {}
        return {"lat": loc.get("latitude"), "lng": loc.get("longitude"), "label": p.get("formattedAddress") or text}

    def text_search_page(self, query: str, rectangle: dict, page_token: str | None = None,
                         min_rating: float | None = None) -> tuple[list[dict], str | None]:
        body = {"textQuery": query, "pageSize": 20, "locationRestriction": {"rectangle": rectangle}}
        if min_rating:
            body["minRating"] = max(0.0, min(5.0, int(float(min_rating) * 2) / 2))  # API accepts 0.5 steps
        if page_token:
            body["pageToken"] = page_token
        data = self._call("POST", f"{BASE}/places:searchText", SEARCH_FIELDS,
                          "places_text_search_enterprise", body, ref=f"search:{query}")
        return [normalize_place(p) for p in data.get("places") or []], data.get("nextPageToken")

    def details(self, place_id: str) -> dict:
        data = self._call("GET", f"{BASE}/places/{requests.utils.quote(place_id, safe='')}", DETAILS_FIELDS,
                          "places_details_enterprise", None, ref=f"details:{place_id}")
        return normalize_place(data)


def _component(components: list, kind: str, short=False):
    for c in components or []:
        if kind in (c.get("types") or []):
            return c.get("shortText" if short else "longText")
    return None


def normalize_place(p: dict) -> dict:
    comps = p.get("addressComponents") or []
    loc = p.get("location") or {}
    hours = (p.get("regularOpeningHours") or {}).get("weekdayDescriptions")
    return {
        "place_id": p.get("id"),
        "name": (p.get("displayName") or {}).get("text"),
        "primary_type": p.get("primaryType"),
        "primary_type_label": (p.get("primaryTypeDisplayName") or {}).get("text"),
        "types": p.get("types") or [],
        "address": p.get("formattedAddress"),
        "city": _component(comps, "locality") or _component(comps, "sublocality") or _component(comps, "postal_town"),
        "state": _component(comps, "administrative_area_level_1", short=True),
        "zip": _component(comps, "postal_code"),
        "lat": loc.get("latitude"),
        "lng": loc.get("longitude"),
        "maps_url": p.get("googleMapsUri"),
        "phone": p.get("nationalPhoneNumber"),
        "website": p.get("websiteUri"),
        "rating": p.get("rating"),
        "reviews": p.get("userRatingCount"),
        "business_status": p.get("businessStatus"),
        "hours": hours,
    }
