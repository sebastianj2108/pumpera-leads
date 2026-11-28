"""Filtering/sorting for the lead table (whitelisted, parameterized SQL only)."""
from __future__ import annotations

SORTABLE = {
    "name": "name COLLATE NOCASE", "category": "category", "city": "city COLLATE NOCASE",
    "distance": "distance_miles", "rating": "rating", "reviews": "reviews", "website_status": "website_status",
    "website_score": "website_score", "score": "opportunity_score", "phone": "phone", "email": "email",
    "assigned": "assigned_name", "stage": "stage", "follow_up": "next_follow_up", "last_contact": "last_contact_at",
    "value": "COALESCE(deal_value, 0)", "discovered": "discovered_at",
}

FILTER_KEYS = ("q", "category", "city", "website_status", "priority", "stage", "assigned", "favorite", "archived",
               "min_score", "max_distance", "min_rating", "min_reviews", "has_phone", "has_email", "search_job",
               "uncontacted", "follow_up_due")


def build(args, current_user_id: int | None = None) -> tuple[str, list]:
    where, params = ["merged_into_id IS NULL"], []
    q = (args.get("q") or "").strip()
    if q:
        where.append("(name LIKE ? OR email LIKE ? OR phone LIKE ? OR website_url LIKE ? OR city LIKE ?)")
        params += [f"%{q}%"] * 5
    for key, col in (("category", "category"), ("website_status", "website_status"), ("priority", "priority"), ("stage", "stage")):
        vals = [v for v in args.getlist(key) if v] if hasattr(args, "getlist") else ([args.get(key)] if args.get(key) else [])
        if vals:
            where.append(f"{col} IN ({','.join('?' * len(vals))})")
            params += vals
    if args.get("city"):
        where.append("city LIKE ?")
        params.append(args["city"].strip() + "%")
    a = args.get("assigned")
    if a == "me" and current_user_id:
        where.append("assigned_user_id = ?")
        params.append(current_user_id)
    elif a == "none":
        where.append("assigned_user_id IS NULL")
    elif a and a.isdigit():
        where.append("assigned_user_id = ?")
        params.append(int(a))
    if args.get("favorite") == "1":
        where.append("is_favorite = 1")
    where.append("is_archived = ?")
    params.append(1 if args.get("archived") == "1" else 0)
    for key, col, op, cast in (("min_score", "opportunity_score", ">=", int), ("max_distance", "distance_miles", "<=", float),
                               ("min_rating", "rating", ">=", float), ("min_reviews", "reviews", ">=", int)):
        v = args.get(key)
        if v not in (None, ""):
            try:
                params.append(cast(v))
                where.append(f"{col} {op} ?")
            except ValueError:
                pass
    if args.get("has_phone") == "1":
        where.append("phone IS NOT NULL")
    if args.get("has_email") == "1":
        where.append("email IS NOT NULL")
    if (args.get("search_job") or "").isdigit():
        where.append("search_job_id = ?")
        params.append(int(args["search_job"]))
    if args.get("uncontacted") == "1":
        where.append("last_contact_at IS NULL AND stage IN ('new','qualified')")
    if args.get("follow_up_due") == "1":
        where.append("next_follow_up IS NOT NULL AND date(next_follow_up) <= date('now','localtime')")
    return " AND ".join(where), params


def order_by(args) -> str:
    sort = args.get("sort") or "score"
    col = SORTABLE.get(sort, SORTABLE["score"])
    direction = "ASC" if args.get("dir") == "asc" else "DESC"
    nulls = f"({col.split(' ')[0]} IS NULL)"
    return f"{nulls}, {col} {direction}, id DESC"
