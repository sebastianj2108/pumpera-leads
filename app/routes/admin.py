"""Team, API Usage, Settings, and Phase-3 placeholders (Map View, Proposals)."""
from __future__ import annotations

import json
import secrets

from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, url_for
from werkzeug.security import generate_password_hash

from ..db import get_db
from ..security import admin_required, log_action, login_required
from ..services.geo import valid_coords
from ..services.leads import purge_expired_provider_data, recompute_distances
from ..services.scoring import recompute_all
from ..services.usage import month_spend, today_requests
from ..settings_store import CATEGORIES, DEFAULTS, get_setting, set_setting

bp = Blueprint("admin", __name__)


# ------------------------------------------------------------------- Team --
@bp.route("/team", methods=["GET", "POST"])
@login_required
def team():
    db = get_db()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "goal":
            uid = request.form.get("user_id", type=int)
            if uid != g.user["id"] and g.user["role"] != "admin":
                abort(403)
            goal = max(0, min(1000, request.form.get("daily_goal", type=int) or 0))
            db.execute("UPDATE users SET daily_goal = ?, updated_at = datetime('now') WHERE id = ?", (goal, uid))
            flash("Daily outreach goal updated.", "success")
        elif g.user["role"] != "admin":
            abort(403)
        elif action == "create":
            name = (request.form.get("name") or "").strip()[:80]
            email = (request.form.get("email") or "").strip().lower()[:200]
            role = request.form.get("role") if request.form.get("role") in ("admin", "rep") else "rep"
            password = request.form.get("password") or ""
            if not name or "@" not in email or len(password) < 10:
                flash("Name, a valid email and a password of at least 10 characters are required.", "error")
            elif db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
                flash("A user with that email already exists.", "error")
            else:
                db.execute("INSERT INTO users (team_id, email, name, password_hash, role) VALUES (1,?,?,?,?)",
                           (email, name, generate_password_hash(password), role))
                log_action("user_create", "user", None, email)
                flash(f"Created {name}.", "success")
        elif action in ("deactivate", "activate", "make_admin", "make_rep", "reset"):
            uid = request.form.get("user_id", type=int)
            if uid == g.user["id"] and action in ("deactivate", "make_rep"):
                flash("You can't remove your own admin access or deactivate yourself.", "error")
            elif action == "reset":
                temp = secrets.token_urlsafe(9)
                db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (generate_password_hash(temp), uid))
                flash(f"Temporary password: {temp} — share it privately; it is shown only once.", "success")
            else:
                col, val = {"deactivate": ("is_active", 0), "activate": ("is_active", 1),
                            "make_admin": ("role", "admin"), "make_rep": ("role", "rep")}[action]
                db.execute(f"UPDATE users SET {col} = ?, updated_at = datetime('now') WHERE id = ?", (val, uid))
                flash("User updated.", "success")
            log_action(f"user_{action}", "user", uid)
        return redirect(url_for("admin.team"))
    users = db.execute(
        "SELECT u.*, (SELECT COUNT(*) FROM businesses b WHERE b.assigned_user_id = u.id AND b.is_archived = 0) AS assigned, "
        "(SELECT COUNT(*) FROM sales_activities a WHERE a.user_id = u.id AND a.type IN ('call','email','dm','visit') AND a.created_at >= datetime('now','-7 days')) AS touches_7d, "
        "(SELECT COUNT(*) FROM businesses b WHERE b.assigned_user_id = u.id AND b.stage = 'closed_won') AS won "
        "FROM users u ORDER BY u.is_active DESC, u.name").fetchall()
    log = db.execute("SELECT l.*, u.name FROM audit_log l LEFT JOIN users u ON u.id = l.user_id ORDER BY l.id DESC LIMIT 50").fetchall() \
        if g.user["role"] == "admin" else []
    return render_template("team.html", users=users, log=log)


# -------------------------------------------------------------- API Usage --
@bp.route("/usage", methods=["GET", "POST"])
@login_required
def usage():
    db = get_db()
    if request.method == "POST":
        if g.user["role"] != "admin":
            abort(403)
        limits = get_setting(db, "limits")
        for key, cast, lo, hi in (("max_results_per_search", int, 1, 500), ("max_daily_api_requests", int, 0, 100000),
                                  ("monthly_budget_usd", float, 0, 100000), ("max_audits_per_batch", int, 0, 500),
                                  ("max_ai_analyses_per_batch", int, 0, 500), ("crawl_max_pages", int, 0, 30)):
            try:
                limits[key] = max(lo, min(hi, cast(request.form.get(key))))
            except (TypeError, ValueError):
                flash(f"Invalid value for {key.replace('_', ' ')}.", "error")
                return redirect(url_for("admin.usage"))
        limits["auto_stop_at_limits"] = request.form.get("auto_stop_at_limits") == "1"
        limits["auto_audit_new_leads"] = request.form.get("auto_audit_new_leads") == "1"
        set_setting(db, "limits", limits, g.user["id"])
        costs = get_setting(db, "api_costs")
        for key in costs:
            v = request.form.get(f"cost_{key}")
            if v not in (None, ""):
                try:
                    costs[key] = max(0.0, float(v))
                except ValueError:
                    pass
        set_setting(db, "api_costs", costs, g.user["id"])
        log_action("limits_update", "settings", None, json.dumps(limits))
        flash("Limits saved.", "success")
        return redirect(url_for("admin.usage"))
    month = db.execute("SELECT provider, sku, SUM(units) n, SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) errors, SUM(est_cost) cost FROM api_usage "
                       "WHERE created_at >= date('now','start of month') GROUP BY provider, sku ORDER BY provider, sku").fetchall()
    daily = db.execute("SELECT date(created_at,'localtime') d, SUM(units) n, SUM(est_cost) cost FROM api_usage "
                       "WHERE created_at >= datetime('now','-30 days') GROUP BY d ORDER BY d DESC").fetchall()
    queue = db.execute("SELECT type, status, COUNT(*) n FROM jobs GROUP BY type, status ORDER BY type").fetchall()
    limits = get_setting(db, "limits")
    spend = month_spend(db)
    return render_template("usage.html", month=month, daily=daily, queue=queue, limits=limits, costs=get_setting(db, "api_costs"),
                           spend=spend, today=today_requests(db),
                           budget_pct=min(100, round(spend / limits["monthly_budget_usd"] * 100)) if limits["monthly_budget_usd"] else 0)


# --------------------------------------------------------------- Settings --
@bp.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    db = get_db()
    if request.method == "POST":
        if g.user["role"] != "admin":
            abort(403)
        section = request.form.get("section")
        if section == "home_base":
            if not valid_coords(request.form.get("lat"), request.form.get("lng")):
                flash("Enter a valid latitude and longitude.", "error")
            else:
                set_setting(db, "home_base", {"label": (request.form.get("label") or "Home base")[:80],
                                              "lat": float(request.form["lat"]), "lng": float(request.form["lng"])}, g.user["id"])
                n = recompute_distances(db)
                recompute_all(db)
                flash(f"Home base saved. Recalculated distance for {n} leads with current location data.", "success")
        elif section == "weights":
            for key in ("opportunity_weights", "website_weights"):
                w = {}
                for k in DEFAULTS[key]:
                    try:
                        w[k] = max(0, min(100, int(request.form.get(f"{key}.{k}"))))
                    except (TypeError, ValueError):
                        w[k] = DEFAULTS[key][k]
                if sum(w.values()) != 100:
                    flash(f"{'Opportunity' if key.startswith('opp') else 'Website'} weights must add up to 100 (got {sum(w.values())}).", "error")
                    return redirect(url_for("admin.settings"))
                set_setting(db, key, w, g.user["id"])
            fit = get_setting(db, "industry_fit")
            for k in list(CATEGORIES) + ["_custom"]:
                v = request.form.get(f"fit.{k}")
                if v not in (None, ""):
                    try:
                        fit[k] = max(0.0, min(1.0, float(v) / 100))
                    except ValueError:
                        pass
            set_setting(db, "industry_fit", fit, g.user["id"])
            n = recompute_all(db)
            flash(f"Scoring saved. Recalculated {n} lead scores. (Website scores update on next audit.)", "success")
        elif section == "packages":
            pk = get_setting(db, "packages")
            for k in pk:
                try:
                    pk[k]["upfront"] = max(0.0, float(request.form.get(f"{k}.upfront")))
                    pk[k]["monthly"] = max(0.0, float(request.form.get(f"{k}.monthly")))
                except (TypeError, ValueError):
                    flash("Invalid package price.", "error")
                    return redirect(url_for("admin.settings"))
            set_setting(db, "packages", pk, g.user["id"])
            flash("Packages saved.", "success")
        elif section == "retention":
            r = get_setting(db, "retention")
            try:
                r["provider_cache_days"] = max(1, min(30, int(request.form.get("provider_cache_days"))))
            except (TypeError, ValueError):
                pass
            r["include_provider_fields_in_export"] = request.form.get("include_provider_fields_in_export") == "1"
            set_setting(db, "retention", r, g.user["id"])
            n = purge_expired_provider_data(db)
            flash(f"Retention saved. Purged {n} expired provider records.", "success")
        log_action(f"settings_{section}", "settings")
        return redirect(url_for("admin.settings"))
    return render_template("settings.html", home=get_setting(db, "home_base"), ow=get_setting(db, "opportunity_weights"),
                           ww=get_setting(db, "website_weights"), fit=get_setting(db, "industry_fit"), categories=CATEGORIES,
                           packages=get_setting(db, "packages"), retention=get_setting(db, "retention"),
                           ua=current_app.config["CRAWLER_USER_AGENT"])


# ------------------------------------------------------ Not yet built (Phase 3) --
@bp.route("/map")
@login_required
def map_view():
    return render_template("planned.html", title="Map View", phase="Phase 3",
                           items=["Interactive map of leads, colored by opportunity score",
                                  "Select nearby leads for in-person visits",
                                  "Optional driving distance/time and visit routes via Google Routes API (only when you enable it)"],
                           hint="Today you can sort and filter All Leads by approximate distance.", link=url_for("leads.all_leads", sort="distance", dir="asc"))


@bp.route("/proposals")
@login_required
def proposals():
    return render_template("planned.html", title="Proposals", phase="Phase 3",
                           items=["Personalized proposal from the lead's real audit findings", "Editable scope, pages, timeline and pricing",
                                  "Printable page and PDF export — never sent automatically"],
                           hint="Package and deal value can already be recorded on each lead profile.", link=url_for("sales.pipeline"))
