"""Search job execution: staged, budget-guarded discovery via Google Places API (New)."""
from __future__ import annotations

import json

from ..db import jloads
from ..settings_store import CATEGORIES, get_setting
from .geo import bounding_box, haversine_miles, valid_coords
from .leads import upsert_from_place
from .places import PlacesClient, PlacesError
from .scoring import recompute_business
from .usage import LimitReached

MAX_PAGES_PER_QUERY = 3          # Text Search returns at most 60 results (3 × 20) per query


def validate_search_params(form: dict, home: dict) -> tuple[dict, list[str]]:
    errors = []
    p = {}
    mode = form.get("origin_mode", "home")
    p["origin_mode"] = mode if mode in ("home", "address", "coords") else "home"
    p["address"] = (form.get("address") or "").strip()[:200]
    p["city"] = (form.get("city") or "").strip()[:80]
    p["state"] = (form.get("state") or "").strip()[:40]
    if p["origin_mode"] == "coords":
        if not valid_coords(form.get("lat"), form.get("lng")):
            errors.append("Enter a valid latitude (−90..90) and longitude (−180..180).")
        else:
            p["lat"], p["lng"] = float(form["lat"]), float(form["lng"])
    if p["origin_mode"] == "address" and not (p["address"] or p["city"]):
        errors.append("Enter a starting address, ZIP code or city.")
    try:
        p["radius_miles"] = float(form.get("radius_miles") or 10)
        if not 0.5 <= p["radius_miles"] <= 100:
            raise ValueError
    except ValueError:
        errors.append("Radius must be between 0.5 and 100 miles.")
        p["radius_miles"] = 10
    cats = [c for c in (form.get("categories") or []) if c in CATEGORIES]
    custom = [c.strip()[:60] for c in (form.get("custom_categories") or "").split(",") if c.strip()][:10]
    keywords = [k.strip()[:60] for k in (form.get("keywords") or "").split(",") if k.strip()][:10]
    p["categories"], p["custom_categories"], p["keywords"] = cats, custom, keywords
    if not (cats or custom or keywords):
        errors.append("Choose at least one category or enter a keyword.")
    for name, lo, hi, cast in (("min_rating", 0, 5, float), ("min_reviews", 0, 100000, int), ("max_results", 1, 500, int)):
        raw = form.get(name)
        if raw in (None, ""):
            p[name] = None if name != "max_results" else None
            continue
        try:
            v = cast(raw)
            if not lo <= v <= hi:
                raise ValueError
            p[name] = v
        except ValueError:
            errors.append(f"{name.replace('_', ' ').capitalize()} must be between {lo} and {hi}.")
    p["website_filter"] = form.get("website_filter") if form.get("website_filter") in ("any", "has", "none") else "any"
    p["status_filter"] = form.get("status_filter") if form.get("status_filter") in ("operational", "any") else "operational"
    return p, errors


def estimate_cost(params: dict, limits: dict, costs: dict) -> dict:
    n_queries = len(params["categories"]) + len(params["custom_categories"]) + len(params["keywords"])
    max_results = min(params.get("max_results") or limits["max_results_per_search"], limits["max_results_per_search"])
    pages = min(n_queries * MAX_PAGES_PER_QUERY, max(n_queries, -(-max_results // 20) + n_queries))
    geocode = 1 if params["origin_mode"] == "address" else 0
    est = pages * costs["places_text_search_enterprise"] + geocode * costs["places_text_search_pro"]
    return {"queries": n_queries, "max_requests": pages + geocode, "max_cost": round(est, 3)}


def run_search_job(db, job_id: int, api_key: str, enqueue) -> None:
    job = db.execute("SELECT * FROM search_jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None or job["status"] not in ("queued", "running"):
        return
    params = jloads(job["params"], {})
    db.execute("UPDATE search_jobs SET status = 'running' WHERE id = ?", (job_id,))
    limits, costs = get_setting(db, "limits"), get_setting(db, "api_costs")
    max_results = min(params.get("max_results") or limits["max_results_per_search"], int(limits["max_results_per_search"]))

    def finish(status, message):
        db.execute("UPDATE search_jobs SET status = ?, message = ?, finished_at = datetime('now') WHERE id = ?",
                   (status, message, job_id))

    try:
        client = PlacesClient(api_key, db, costs, user_id=job["user_id"])
    except PlacesError as exc:
        return finish("failed", str(exc))

    try:
        # 1. origin
        home = get_setting(db, "home_base")
        if params["origin_mode"] == "coords":
            origin = {"lat": params["lat"], "lng": params["lng"], "label": f"{params['lat']:.4f}, {params['lng']:.4f}"}
        elif params["origin_mode"] == "address":
            text = ", ".join(x for x in (params.get("address"), params.get("city"), params.get("state")) if x)
            origin = client.geocode(text)
            if not origin or origin.get("lat") is None:
                return finish("failed", f"Could not find the location \"{text}\".")
        else:
            origin = {"lat": home["lat"], "lng": home["lng"], "label": home["label"]}
        db.execute("UPDATE search_jobs SET origin_label = ?, origin_lat = ?, origin_lng = ? WHERE id = ?",
                   (origin["label"], origin["lat"], origin["lng"], job_id))

        rect = bounding_box(origin["lat"], origin["lng"], params["radius_miles"])
        queries = [(c, CATEGORIES[c][1]) for c in params["categories"]]
        queries += [(f"custom:{c}", c) for c in params["custom_categories"]]
        queries += [(f"custom:{k}", k) for k in params["keywords"]]

        seen, kept, seen_count, new_count = set(), [], 0, 0
        stop_reason = None
        for cat_key, query in queries:
            token = None
            for _page in range(MAX_PAGES_PER_QUERY):
                if len(kept) >= max_results:
                    break
                places, token = client.text_search_page(query, rect, token, params.get("min_rating"))
                db.execute("UPDATE search_jobs SET requests_made = ?, est_cost = ? WHERE id = ?",
                           (client.requests_made, round(client.cost, 4), job_id))
                for pl in places:
                    if not pl.get("place_id") or pl["place_id"] in seen:
                        continue
                    seen.add(pl["place_id"])
                    seen_count += 1
                    if pl.get("lat") is None or haversine_miles(origin["lat"], origin["lng"], pl["lat"], pl["lng"]) > params["radius_miles"]:
                        continue
                    if params["status_filter"] == "operational" and pl.get("business_status") not in (None, "OPERATIONAL"):
                        continue
                    if params.get("min_rating") and (pl.get("rating") or 0) < params["min_rating"]:
                        continue
                    if params.get("min_reviews") and (pl.get("reviews") or 0) < params["min_reviews"]:
                        continue
                    if params["website_filter"] == "has" and not pl.get("website"):
                        continue
                    if params["website_filter"] == "none" and pl.get("website"):
                        continue
                    biz_id, is_new = upsert_from_place(db, pl, cat_key, job_id)
                    new_count += int(is_new)
                    kept.append((biz_id, pl))
                    if len(kept) >= max_results:
                        break
                db.execute("UPDATE search_jobs SET results_seen = ?, results_kept = ?, new_businesses = ? WHERE id = ?",
                           (seen_count, len(kept), new_count, job_id))
                if not token:
                    break
            if len(kept) >= max_results:
                stop_reason = f"Reached the maximum of {max_results} results."
                break
    except LimitReached as exc:
        stop_reason = f"Stopped: {exc}"
        _post_process(db, locals().get("kept", []), limits, enqueue, job_id)
        return finish("stopped", stop_reason)
    except PlacesError as exc:
        _post_process(db, locals().get("kept", []), limits, enqueue, job_id)
        return finish("failed", str(exc))

    _post_process(db, kept, limits, enqueue, job_id)
    msg = stop_reason or "Search complete."
    msg += " Results come from Google Places and do not include every business in the area."
    finish("done", msg)


def _post_process(db, kept, limits, enqueue, job_id):
    """Score everything; queue free website checks; allow full audits only for the
    top-N businesses with a listed website (staged enrichment)."""
    for biz_id, _pl in kept:
        recompute_business(db, biz_id)
    with_site = sorted([(b, p) for b, p in kept if p.get("website")],
                       key=lambda bp: (bp[1].get("reviews") or 0) * (bp[1].get("rating") or 0), reverse=True)
    audit_ok = {b for b, _ in with_site[: int(limits["max_audits_per_batch"])]} if limits.get("auto_audit_new_leads") else set()
    for biz_id, _pl in kept:
        enqueue("website_check", {"business_id": biz_id, "audit": biz_id in audit_ok, "search_job_id": job_id},
                dedupe_key=f"website_check:{biz_id}")
