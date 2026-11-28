"""API usage tracking and hard spending/request limits."""
from ..settings_store import get_setting

PAID_PROVIDERS = ("google_places", "google_routes", "ai")


class LimitReached(Exception):
    pass


def today_requests(db) -> int:
    return db.execute(
        "SELECT COALESCE(SUM(units),0) FROM api_usage WHERE provider IN ({}) AND created_at >= date('now')".format(
            ",".join("?" * len(PAID_PROVIDERS))), PAID_PROVIDERS).fetchone()[0]


def month_spend(db) -> float:
    return float(db.execute(
        "SELECT COALESCE(SUM(est_cost),0) FROM api_usage WHERE created_at >= date('now','start of month')").fetchone()[0])


def check_allowed(db, provider: str, est_cost: float) -> None:
    """Raise LimitReached if the next paid request would exceed a configured limit."""
    limits = get_setting(db, "limits")
    if provider in PAID_PROVIDERS and today_requests(db) + 1 > int(limits["max_daily_api_requests"]):
        raise LimitReached(f"Daily API request limit reached ({limits['max_daily_api_requests']}). Change it under API Usage.")
    if limits.get("auto_stop_at_limits", True):
        budget = float(limits["monthly_budget_usd"])
        if month_spend(db) + est_cost > budget:
            raise LimitReached(f"Monthly budget limit reached (${budget:.2f}). Change it under API Usage.")


def record(db, provider: str, sku: str, est_cost: float, ok: bool = True, user_id=None, ref: str | None = None, units: int = 1):
    db.execute(
        "INSERT INTO api_usage (provider, sku, units, est_cost, ok, user_id, ref) VALUES (?,?,?,?,?,?,?)",
        (provider, sku, units, est_cost, 1 if ok else 0, user_id, ref),
    )
