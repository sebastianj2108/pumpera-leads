"""Website quality score and lead opportunity score.

Principles:
  * Checks that could not be completed are excluded (never counted as failures).
  * Every point has a human-readable reason.
  * Nothing here infers revenue, financial health or willingness to buy.
"""
from __future__ import annotations

import json

from ..db import jloads
from ..settings_store import get_setting

CATEGORY_LABELS = {
    "design_ux": "Visual design & UX", "mobile": "Mobile responsiveness", "technical": "Technical performance",
    "conversion": "Conversion readiness", "seo_a11y": "Basic SEO & accessibility",
}


# ---------------------------------------------------------------- website --
def website_score(findings: list[dict], weights: dict, design_override: float | None = None) -> dict:
    """findings: [{category, result, points_possible, points_earned}]
    Returns {score, completeness, categories:{key:{weight, ratio, earned, known, possible, points}}}"""
    cats = {}
    for key, weight in weights.items():
        items = [f for f in findings if f["category"] == key and f["result"] in ("pass", "fail", "unknown")]
        possible = sum(f["points_possible"] for f in items)
        known = sum(f["points_possible"] for f in items if f["result"] != "unknown")
        earned = sum(f["points_earned"] for f in items if f["result"] != "unknown")
        ratio = (earned / known) if known else None
        if key == "design_ux" and design_override is not None:
            ratio = max(0.0, min(1.0, design_override / weight)) if weight else None
            known = possible = possible or 1
        cats[key] = {"weight": weight, "ratio": ratio, "earned": earned, "known": known, "possible": possible,
                     "points": round(ratio * weight, 1) if ratio is not None else None,
                     "label": CATEGORY_LABELS.get(key, key)}
    known_w = sum(c["weight"] for c in cats.values() if c["ratio"] is not None)
    total_w = sum(c["weight"] for c in cats.values()) or 1
    score = round(sum(c["ratio"] * c["weight"] for c in cats.values() if c["ratio"] is not None) / known_w * 100) if known_w else None
    # completeness = share of (weighted) checks we could actually evaluate
    comp_num = sum(c["weight"] * (c["known"] / c["possible"]) for c in cats.values() if c["possible"])
    completeness = round(comp_num / total_w * 100)
    return {"score": score, "completeness": completeness, "categories": cats}


# ------------------------------------------------------------ opportunity --
def priority_for(score: int | None) -> str | None:
    if score is None:
        return None
    if score >= 85:
        return "A"
    if score >= 70:
        return "B"
    if score >= 50:
        return "C"
    return "D"


PRIORITY_LABELS = {"A": "Priority A — Excellent opportunity", "B": "Priority B — Strong opportunity",
                   "C": "Priority C — Potential opportunity", "D": "Priority D — Low priority"}


def opportunity(lead: dict, weights: dict, industry_fit: dict) -> dict:
    """lead: merged lead dict (see leads.get_lead / lead_view row)."""
    parts = []

    def add(key, label, points, max_points, reasons):
        parts.append({"key": key, "label": label, "points": round(max(0.0, min(points, max_points)), 1),
                      "max": max_points, "reasons": reasons})

    # 1. Website need
    w = weights["website_need"]
    st, conf, ws = lead.get("website_status"), lead.get("website_confidence"), lead.get("website_score")
    reasons = []
    if st == "no_website_found":
        factor = {"high": 1.0, "medium": 0.9, "low": 0.8}.get(conf, 0.8)
        pts = w * factor
        reasons.append(f"No website found (confidence: {conf}).")
        if conf == "low":
            reasons.append("Only the Google listing was checked — verify before calling.")
    elif st == "social_only":
        pts = w * 0.95
        reasons.append("Relies on social media instead of a website.")
    elif st in ("inaccessible", "parked_or_expired"):
        pts = w * 0.9
        reasons.append("Listed website is not working (" + ("inaccessible" if st == "inaccessible" else "domain parked/expired") + ").")
    elif st == "under_construction":
        pts = w * 0.85
        reasons.append("Website appears to be under construction or a default placeholder page.")
    elif st == "website_available" and ws is not None:
        pts = w * (1 - ws / 100)
        reasons.append(f"Existing website quality score is {ws}/100.")
        if ws >= 80:
            reasons.append("Existing website is already strong — lower need.")
    elif st == "website_available":
        pts = w * 0.4
        reasons.append("Website exists but has not been audited yet.")
    else:
        pts = w * 0.4
        reasons.append("Website status unknown — partial credit only.")
    add("website_need", "Website need", pts, w, reasons)

    # 2. Activity & reputation
    w = weights["activity_reputation"]
    reasons, pts = [], 0.0
    rating, reviews, bstatus = lead.get("rating"), lead.get("reviews"), lead.get("business_status")
    if rating is not None:
        r_pts = 0.4 if rating >= 4.5 else 0.3 if rating >= 4.0 else 0.15 if rating >= 3.5 else 0.05
        pts += w * r_pts
        reasons.append(f"Google rating {rating}.")
    else:
        reasons.append("No Google rating available.")
    if reviews:
        v_pts = 0.4 if reviews >= 100 else 0.32 if reviews >= 50 else 0.22 if reviews >= 20 else 0.12 if reviews >= 5 else 0.05
        pts += w * v_pts
        reasons.append(f"{reviews} Google reviews (signals an established, active business).")
    else:
        reasons.append("No Google reviews found.")
    if bstatus == "OPERATIONAL":
        pts += w * 0.2
        reasons.append("Listed as operational.")
    elif bstatus:
        reasons.append(f"Listing status: {bstatus.replace('_', ' ').lower()}.")
    add("activity_reputation", "Business activity & reputation", pts, w, reasons)

    # 3. Industry fit (our configurable assumption)
    w = weights["industry_fit"]
    cat = lead.get("category") or ""
    fit = industry_fit.get(cat, industry_fit.get("_custom", 0.6))
    add("industry_fit", "Industry fit", w * float(fit), w,
        [f"Configured fit for this category: {int(float(fit) * 100)}% (Settings → Scoring)."])

    # 4. Contactability
    w = weights["contactability"]
    reasons, pts = [], 0.0
    if lead.get("phone"):
        pts += w * 0.6
        reasons.append("Public business phone available.")
    else:
        reasons.append("No public phone found.")
    if lead.get("email"):
        pts += w * 0.25
        reasons.append("Public email found on official website.")
    socials = lead.get("social_links") or []
    if isinstance(socials, str):
        socials = jloads(socials, [])
    if socials:
        pts += w * 0.15
        reasons.append("Public social profile(s) found.")
    add("contactability", "Contactability", pts, w, reasons)

    # 5. Proximity (straight-line, approximate)
    w = weights["proximity"]
    d = lead.get("distance_miles")
    if d is None:
        add("proximity", "Geographic proximity", 0, w, ["Distance unknown."])
    else:
        f = 1.0 if d <= 5 else 0.8 if d <= 10 else 0.6 if d <= 15 else 0.4 if d <= 25 else 0.2 if d <= 50 else 0.0
        add("proximity", "Geographic proximity", w * f, w, [f"≈{d} mi straight-line from home base."])

    # 6. Data confidence
    w = weights["data_confidence"]
    reasons, pts = [], 0.0
    conf_f = {"high": 0.5, "medium": 0.35, "low": 0.15}.get(lead.get("website_confidence"), 0.15)
    pts += w * conf_f
    reasons.append(f"Website status confidence: {lead.get('website_confidence') or 'low'}.")
    comp = lead.get("website_completeness")
    if comp is not None:
        pts += w * 0.3 * comp / 100
        reasons.append(f"Audit completeness {comp}%.")
    elif lead.get("website_status") != "website_available":
        pts += w * 0.3 * 0.5
    if lead.get("name") and (lead.get("address") or lead.get("city")):
        pts += w * 0.2
    add("data_confidence", "Data confidence", pts, w, reasons)

    total = round(sum(p["points"] for p in parts))
    total = max(0, min(100, total))
    notes = []
    if st == "website_available" and ws is not None and ws >= 85 and total > 49:
        total = 49
        notes.append("Existing website scored 85+ — capped at Priority D (little to improve).")
    return {"score": total, "priority": priority_for(total), "parts": parts, "notes": notes}


def recompute_business(db, biz_id: int) -> dict | None:
    from .leads import get_lead
    lead = get_lead(db, biz_id)
    if lead is None:
        return None
    result = opportunity(lead, get_setting(db, "opportunity_weights"), get_setting(db, "industry_fit"))
    db.execute("UPDATE businesses SET opportunity_score = ?, priority = ?, opportunity_breakdown = ?, updated_at = datetime('now') WHERE id = ?",
               (result["score"], result["priority"], json.dumps(result), biz_id))
    return result


def recompute_all(db) -> int:
    ids = [r["id"] for r in db.execute("SELECT id FROM businesses WHERE merged_into_id IS NULL")]
    for i in ids:
        recompute_business(db, i)
    return len(ids)
