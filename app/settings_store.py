"""Application settings stored in the `settings` table (JSON values) with defaults."""
import copy
import json

# Search categories: key → (label, text query used with Places Text Search)
CATEGORIES = {
    "auto_detailing": ("Auto detailing", "auto detailing"),
    "landscaping": ("Landscaping", "landscaping company"),
    "roofing": ("Roofing", "roofing contractor"),
    "pressure_washing": ("Pressure washing", "pressure washing service"),
    "cleaning": ("Cleaning services", "cleaning service"),
    "window_tinting": ("Window tinting", "window tinting"),
    "general_contractors": ("General contractors", "general contractor"),
    "plumbing": ("Plumbing", "plumber"),
    "hvac": ("HVAC", "HVAC contractor"),
    "electricians": ("Electricians", "electrician"),
    "moving": ("Moving companies", "moving company"),
    "barbershops": ("Barbershops", "barber shop"),
    "beauty_salons": ("Beauty salons", "beauty salon"),
    "restaurants": ("Restaurants", "restaurant"),
    "cafes": ("Cafes", "cafe"),
    "gyms": ("Gyms", "gym"),
    "dental": ("Dental offices", "dentist"),
    "med_spas": ("Med spas", "med spa"),
    "photography": ("Photography businesses", "photographer"),
    "pest_control": ("Pest control", "pest control service"),
    "pool_maintenance": ("Pool maintenance", "pool cleaning service"),
    "painting": ("Painting companies", "painting contractor"),
    "flooring": ("Flooring companies", "flooring contractor"),
    "home_remodeling": ("Home remodeling", "home remodeling contractor"),
}

STAGES = [
    ("new", "New lead"),
    ("qualified", "Qualified"),
    ("contacted", "Contacted"),
    ("no_response", "No response"),
    ("interested", "Interested"),
    ("meeting_scheduled", "Meeting scheduled"),
    ("proposal_sent", "Proposal sent"),
    ("negotiation", "Negotiation"),
    ("closed_won", "Closed won"),
    ("closed_lost", "Closed lost"),
    ("do_not_contact", "Do not contact"),
]
STAGE_LABELS = dict(STAGES)

WEBSITE_STATUS_LABELS = {
    "no_website_found": "No website found",
    "website_available": "Website available",
    "social_only": "Social media only",
    "inaccessible": "Website inaccessible",
    "under_construction": "Under construction",
    "parked_or_expired": "Domain parked / possibly expired",
    "unknown": "Status unknown",
}

RADIUS_PRESETS = [5, 10, 15, 25, 50]

DEFAULTS = {
    # Home base used for distance (Weston, FL city center — approximate). Editable.
    "home_base": {"label": "Weston, FL", "lat": 26.1004, "lng": -80.3998},
    "packages": {
        "managed": {"label": "Managed Website", "upfront": 500, "monthly": 90},
        "ownership": {"label": "Full Website Ownership", "upfront": 1000, "monthly": 0},
    },
    "opportunity_weights": {
        "website_need": 40, "activity_reputation": 20, "industry_fit": 15,
        "contactability": 10, "proximity": 10, "data_confidence": 5,
    },
    "website_weights": {
        "design_ux": 25, "mobile": 20, "technical": 20, "conversion": 20, "seo_a11y": 15,
    },
    # Our own assumption of fit per category, 0..1 (scaled by industry_fit weight). Editable.
    "industry_fit": {
        "roofing": 1.0, "hvac": 1.0, "plumbing": 1.0, "general_contractors": 1.0, "home_remodeling": 1.0,
        "electricians": 0.95, "pool_maintenance": 0.9, "landscaping": 0.9, "pest_control": 0.9,
        "painting": 0.9, "flooring": 0.9, "med_spas": 0.9, "dental": 0.8, "pressure_washing": 0.85,
        "cleaning": 0.85, "auto_detailing": 0.85, "window_tinting": 0.8, "moving": 0.85,
        "photography": 0.75, "gyms": 0.7, "beauty_salons": 0.65, "barbershops": 0.6,
        "restaurants": 0.5, "cafes": 0.45, "_custom": 0.6,
    },
    "limits": {
        "max_results_per_search": 60,
        "max_daily_api_requests": 300,
        "monthly_budget_usd": 50.0,
        "max_audits_per_batch": 25,
        "max_ai_analyses_per_batch": 10,
        "auto_stop_at_limits": True,
        "auto_audit_new_leads": True,
        "crawl_max_pages": 8,
    },
    # Estimated USD cost per request. Verify against Google's current price list;
    # monthly free usage caps are NOT subtracted (estimates are conservative).
    "api_costs": {
        "places_text_search_pro": 0.032,
        "places_text_search_enterprise": 0.035,
        "places_details_enterprise": 0.020,
        "routes_compute_routes": 0.005,
        "pagespeed": 0.0,
        "ai_analysis": 0.03,
    },
    "retention": {
        "provider_cache_days": 30,        # Google Places content is deleted after this
        "include_provider_fields_in_export": False,
    },
}


def get_setting(db, key):
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    default = copy.deepcopy(DEFAULTS.get(key))
    if row is None:
        return default
    value = json.loads(row["value"])
    if isinstance(default, dict) and isinstance(value, dict):
        default.update(value)
        return default
    return value


def set_setting(db, key, value, user_id=None):
    db.execute(
        "INSERT INTO settings (key, value, updated_by, updated_at) VALUES (?, ?, ?, datetime('now')) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_by = excluded.updated_by, updated_at = excluded.updated_at",
        (key, json.dumps(value), user_id),
    )


def category_label(key: str | None) -> str:
    if not key:
        return "—"
    if key in CATEGORIES:
        return CATEGORIES[key][0]
    return key.replace("custom:", "").strip().capitalize()
