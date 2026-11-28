"""Find Leads, All Leads, Lead profile + CRM actions, Website Audits, exports."""
from __future__ import annotations

import datetime as dt
import json

from flask import (Blueprint, Response, abort, current_app, flash, g, jsonify, redirect, render_template, request,
                   url_for)

from ..db import get_db, jloads
from ..jobs import enqueue
from ..security import limiter, log_action, login_required
from ..settings_store import CATEGORIES, RADIUS_PRESETS, STAGES, get_setting
from ..services import export as export_svc
from ..services import lead_query
from ..services.discovery import estimate_cost, validate_search_params
from ..services.leads import digits, dnc_match, domain_of, get_lead, record_source, upsert_from_place
from ..services.places import PlacesClient, PlacesError
from ..services.scoring import PRIORITY_LABELS, recompute_business, website_score
from ..services.usage import LimitReached

bp = Blueprint("leads", __name__)
PAGE_SIZE = 50
OUTREACH_TYPES = ("call", "email", "dm", "visit")


def _lead_or_404(biz_id):
    lead = get_lead(get_db(), biz_id)
    if lead is None:
        abort(404)
    return lead


def _back(biz_id):
    return redirect(request.form.get("next") or url_for("leads.profile", biz_id=biz_id))


def _users(db):
    return db.execute("SELECT id, name FROM users WHERE is_active = 1 ORDER BY name").fetchall()


def _activity(db, biz_id, type_, notes=None, outcome=None):
    db.execute("INSERT INTO sales_activities (business_id, user_id, type, outcome, notes) VALUES (?,?,?,?,?)",
               (biz_id, g.user["id"], type_, outcome, (notes or "")[:4000] or None))


# ------------------------------------------------------------- Find Leads --
@bp.route("/find", methods=["GET", "POST"])
@login_required
def find():
    db = get_db()
    home = get_setting(db, "home_base")
    limits, costs = get_setting(db, "limits"), get_setting(db, "api_costs")
    errors, form = [], {}
    if request.method == "POST":
        form = request.form.to_dict()
        form["categories"] = request.form.getlist("categories")
        params, errors = validate_search_params(form, home)
        if not current_app.config["GOOGLE_PLACES_API_KEY"]:
            errors.append("Google Places API key is not configured. See Settings → Integrations.")
        if not limiter.allow(f"search:{g.user['id']}", 10, 3600):
            errors.append("Search rate limit reached (10 per hour per user).")
        if not errors:
            est = estimate_cost(params, limits, costs)
            cur = db.execute("INSERT INTO search_jobs (user_id, params) VALUES (?, ?)", (g.user["id"], json.dumps(params)))
            sj = cur.lastrowid
            enqueue(db, "search", {"search_job_id": sj}, dedupe_key=f"search:{sj}", max_attempts=1)
            log_action("search_created", "search_job", sj, json.dumps({"est": est}))
            flash(f"Search queued. Up to {est['max_requests']} API requests (≈ ${est['max_cost']:.2f} max).", "success")
            return redirect(url_for("leads.search_job", job_id=sj))
    jobs = db.execute("SELECT s.*, u.name AS user_name FROM search_jobs s LEFT JOIN users u ON u.id = s.user_id "
                      "ORDER BY s.id DESC LIMIT 15").fetchall()
    return render_template("find.html", categories=CATEGORIES, radii=RADIUS_PRESETS, home=home, errors=errors, form=form,
                           jobs=jobs, limits=limits, costs=costs, jloads=jloads)


@bp.route("/find/estimate", methods=["POST"])
@login_required
def find_estimate():
    db = get_db()
    form = request.form.to_dict()
    form["categories"] = request.form.getlist("categories")
    params, errors = validate_search_params(form, get_setting(db, "home_base"))
    if errors:
        return jsonify({"errors": errors})
    return jsonify(estimate_cost(params, get_setting(db, "limits"), get_setting(db, "api_costs")))


@bp.route("/find/jobs/<int:job_id>")
@login_required
def search_job(job_id):
    db = get_db()
    job = db.execute("SELECT * FROM search_jobs WHERE id = ?", (job_id,)).fetchone()
    if job is None:
        abort(404)
    leads = db.execute("SELECT * FROM lead_view WHERE search_job_id = ? AND merged_into_id IS NULL ORDER BY opportunity_score DESC LIMIT 500",
                       (job_id,)).fetchall()
    return render_template("search_job.html", job=job, params=jloads(job["params"], {}), leads=leads)


# --------------------------------------------------------------- All Leads --
@bp.route("/leads")
@login_required
def all_leads():
    db = get_db()
    where, params = lead_query.build(request.args, g.user["id"])
    total = db.execute(f"SELECT COUNT(*) FROM lead_view WHERE {where}", params).fetchone()[0]
    page = max(1, request.args.get("page", 1, type=int))
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(page, pages)
    rows = db.execute(f"SELECT * FROM lead_view WHERE {where} ORDER BY {lead_query.order_by(request.args)} LIMIT ? OFFSET ?",
                      params + [PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
    cities = [r[0] for r in db.execute("SELECT DISTINCT city FROM lead_view WHERE city IS NOT NULL ORDER BY city LIMIT 200")]
    used_cats = [r[0] for r in db.execute("SELECT DISTINCT category FROM businesses WHERE category IS NOT NULL ORDER BY category")]
    presets = db.execute("SELECT * FROM saved_filters WHERE user_id = ? ORDER BY name", (g.user["id"],)).fetchall()
    pk = get_setting(db, "packages")
    default_value = pk["managed"]["upfront"] + 12 * pk["managed"]["monthly"]
    def qs(endpoint="leads.all_leads", **over):
        d = request.args.to_dict(flat=False)
        for k, v in over.items():
            if v is None:
                d.pop(k, None)
            else:
                d[k] = v
        return url_for(endpoint, **d)

    return render_template("leads.html", rows=rows, total=total, page=page, pages=pages, users=_users(db),
                           stages=STAGES, cities=cities, used_cats=used_cats, presets=presets, args=request.args,
                           default_value=default_value, qs=qs, query_string=request.query_string.decode()[:2000])


@bp.route("/leads/filters", methods=["POST"])
@login_required
def save_filter():
    db = get_db()
    name = (request.form.get("name") or "").strip()[:60]
    query = (request.form.get("query") or "").lstrip("?")[:2000]
    if request.form.get("delete"):
        db.execute("DELETE FROM saved_filters WHERE id = ? AND user_id = ?", (request.form.get("delete"), g.user["id"]))
        flash("Filter preset deleted.", "success")
    elif name:
        db.execute("INSERT INTO saved_filters (user_id, name, query) VALUES (?,?,?) ON CONFLICT(user_id, name) DO UPDATE SET query = excluded.query",
                   (g.user["id"], name, query))
        flash(f"Saved filter preset “{name}”.", "success")
    return redirect(url_for("leads.all_leads") + ("?" + query if query else ""))


@bp.route("/leads/bulk", methods=["POST"])
@login_required
def bulk():
    db = get_db()
    ids = [int(i) for i in request.form.getlist("ids") if i.isdigit()][:1000]
    action = request.form.get("action")
    back = request.form.get("next") or url_for("leads.all_leads")
    if not ids:
        flash("Select at least one lead.", "error")
        return redirect(back)
    marks = ",".join("?" * len(ids))
    if action == "assign":
        uid = request.form.get("user_id")
        uid = int(uid) if uid and uid.isdigit() else None
        db.execute(f"UPDATE businesses SET assigned_user_id = ?, updated_at = datetime('now') WHERE id IN ({marks})", [uid] + ids)
        for i in ids:
            db.execute("INSERT INTO lead_assignments (business_id, user_id, assigned_by) VALUES (?,?,?)", (i, uid, g.user["id"]))
        flash(f"Assigned {len(ids)} lead(s).", "success")
    elif action == "stage" and request.form.get("stage") in dict(STAGES):
        st = request.form["stage"]
        db.execute(f"UPDATE businesses SET stage = ?, updated_at = datetime('now') WHERE id IN ({marks})", [st] + ids)
        for i in ids:
            _activity(db, i, "stage_change", f"Stage → {dict(STAGES)[st]} (bulk)")
        flash(f"Updated stage for {len(ids)} lead(s).", "success")
    elif action in ("archive", "unarchive"):
        db.execute(f"UPDATE businesses SET is_archived = ? WHERE id IN ({marks})", [1 if action == "archive" else 0] + ids)
        flash(f"{'Archived' if action == 'archive' else 'Restored'} {len(ids)} lead(s).", "success")
    elif action in ("favorite", "unfavorite"):
        db.execute(f"UPDATE businesses SET is_favorite = ? WHERE id IN ({marks})", [1 if action == "favorite" else 0] + ids)
        flash("Favorites updated.", "success")
    elif action == "audit":
        n = 0
        cap = int(get_setting(db, "limits")["max_audits_per_batch"])
        for i in ids:
            row = db.execute("SELECT website_status FROM businesses WHERE id = ?", (i,)).fetchone()
            if row and row["website_status"] in ("website_available", "unknown") and n < cap:
                if enqueue(db, "audit", {"business_id": i}, dedupe_key=f"audit:{i}"):
                    n += 1
        flash(f"Queued {n} website audit(s) (max {cap} per batch).", "success")
    elif action == "merge":
        if len(ids) != 2:
            flash("Select exactly two leads to merge.", "error")
            return redirect(back)
        return redirect(url_for("leads.merge", a=ids[0], b=ids[1]))
    elif action in ("export_csv", "export_xlsx"):
        return _export(db, f"id IN ({marks}) AND merged_into_id IS NULL", ids, "xlsx" if action == "export_xlsx" else "csv")
    else:
        flash("Unknown action.", "error")
    log_action(f"bulk_{action}", "business", None, json.dumps(ids[:200]))
    return redirect(back)


@bp.route("/leads/export.<fmt>")
@login_required
def export(fmt):
    if fmt not in ("csv", "xlsx"):
        abort(404)
    db = get_db()
    where, params = lead_query.build(request.args, g.user["id"])
    return _export(db, where, params, fmt)


def _export(db, where, params, fmt):
    rows = db.execute(f"SELECT * FROM lead_view WHERE {where} ORDER BY opportunity_score DESC LIMIT 20000", params).fetchall()
    include = bool(get_setting(db, "retention").get("include_provider_fields_in_export"))
    log_action("export", "business", None, f"{fmt}: {len(rows)} rows, provider_fields={include}")
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
    if fmt == "xlsx":
        return Response(export_svc.to_xlsx(rows, include),
                        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f"attachment; filename=pumpera-leads-{stamp}.xlsx"})
    return Response(export_svc.to_csv(rows, include), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=pumpera-leads-{stamp}.csv"})


@bp.route("/leads/merge", methods=["GET", "POST"])
@login_required
def merge():
    db = get_db()
    a, b = request.values.get("a", type=int), request.values.get("b", type=int)
    la, lb = get_lead(db, a), get_lead(db, b)
    if not la or not lb or a == b:
        abort(404)
    if request.method == "POST":
        keep = request.form.get("keep", type=int)
        if keep not in (a, b):
            abort(400)
        drop = b if keep == a else a
        for table in ("sales_activities", "follow_ups", "website_audits", "proposals", "lead_assignments", "business_data_sources"):
            if table == "business_data_sources":
                db.execute("UPDATE OR IGNORE business_data_sources SET business_id = ? WHERE business_id = ?", (keep, drop))
            else:
                db.execute(f"UPDATE {table} SET business_id = ? WHERE business_id = ?", (keep, drop))
        kept, dropped = get_lead(db, keep), get_lead(db, drop)
        for col in ("website_url", "email", "manual_name", "manual_phone", "assigned_user_id", "next_follow_up", "last_contact_at"):
            if not kept.get(col) and dropped.get(col):
                db.execute(f"UPDATE businesses SET {col} = ? WHERE id = ?", (dropped[col], keep))
        db.execute("UPDATE businesses SET merged_into_id = ?, is_archived = 1 WHERE id = ?", (keep, drop))
        _activity(db, keep, "system", f"Merged duplicate lead #{drop} into this record.")
        log_action("merge", "business", keep, f"dropped={drop}")
        recompute_business(db, keep)
        flash("Leads merged.", "success")
        return redirect(url_for("leads.profile", biz_id=keep))
    return render_template("merge.html", la=la, lb=lb)


# ------------------------------------------------------------ Lead profile --
@bp.route("/leads/<int:biz_id>")
@login_required
def profile(biz_id):
    db = get_db()
    lead = _lead_or_404(biz_id)
    if lead.get("merged_into_id"):
        return redirect(url_for("leads.profile", biz_id=lead["merged_into_id"]))
    audit = db.execute("SELECT * FROM website_audits WHERE business_id = ? ORDER BY id DESC LIMIT 1", (biz_id,)).fetchone()
    findings = db.execute("SELECT * FROM audit_findings WHERE audit_id = ? ORDER BY category, id", (audit["id"],)).fetchall() if audit else []
    activities = db.execute("SELECT a.*, u.name AS user_name FROM sales_activities a LEFT JOIN users u ON u.id = a.user_id "
                            "WHERE business_id = ? ORDER BY a.id DESC LIMIT 200", (biz_id,)).fetchall()
    followups = db.execute("SELECT f.*, u.name AS user_name FROM follow_ups f LEFT JOIN users u ON u.id = f.user_id "
                           "WHERE business_id = ? ORDER BY done_at IS NOT NULL, due_at", (biz_id,)).fetchall()
    jobs = db.execute("SELECT type, status, last_error, run_after FROM jobs WHERE dedupe_key IN (?, ?) AND status IN ('queued','running')",
                      (f"audit:{biz_id}", f"website_check:{biz_id}")).fetchall()
    recent_other = None
    if (lead.get("last_contact_at") and lead.get("last_contact_user_id") and lead["last_contact_user_id"] != g.user["id"]
            and lead.get("assigned_user_id") != g.user["id"]):
        recent_other = db.execute("SELECT name FROM users WHERE id = ?", (lead["last_contact_user_id"],)).fetchone()
    pk = get_setting(db, "packages")
    return render_template("lead.html", lead=lead, audit=audit, findings=findings, talking=talking_points(lead, findings),
                           breakdown=jloads(audit["breakdown"], {}) if audit else {},
                           tech=jloads(audit["technology"], []) if audit else [],
                           activities=activities, followups=followups, users=_users(db), stages=STAGES,
                           dnc=dnc_match(db, lead), jobs=jobs, recent_other=recent_other, packages=pk,
                           PRIORITY_LABELS=PRIORITY_LABELS, weights=get_setting(db, "website_weights"))


def talking_points(lead: dict, findings) -> str:
    """Factual call notes built only from collected evidence (not AI-generated)."""
    obs = []
    name = lead.get("name") or "this business"
    if lead.get("rating") and lead.get("reviews"):
        obs.append(f"{name} has a {lead['rating']}★ Google rating from {lead['reviews']} reviews.")
    st = lead.get("website_status")
    if st == "no_website_found":
        obs.append("No website is listed on their Google profile" + (" (verified manually)." if lead.get("website_confidence") == "high" else " — confirm on the call."))
    elif st == "social_only":
        obs.append("Their listed website is a social media page, not their own website.")
    elif st in ("inaccessible", "parked_or_expired", "under_construction"):
        obs.append(f"The website on their listing isn't working: {lead.get('website_note') or st}.")
    fails = [f["label"] for f in findings if f["result"] == "fail" and f["kind"] in ("objective", "indicator")]
    if fails:
        obs.append("Website audit observations: " + "; ".join(fails[:4]) + ".")
    lines = ["OBSERVATIONS (from collected data)"] + [f"- {o}" for o in obs]
    lines += ["", "RECOMMENDATION (our suggestion)",
              "- Ask how customers currently find and contact them, then offer a free review of what a modern site could include.",
              "- Do not promise rankings, revenue or a number of new customers."]
    return "\n".join(lines)


@bp.route("/leads/<int:biz_id>/assign", methods=["POST"])
@login_required
def assign(biz_id):
    db = get_db()
    _lead_or_404(biz_id)
    uid = request.form.get("user_id")
    uid = int(uid) if uid and uid.isdigit() else None
    db.execute("UPDATE businesses SET assigned_user_id = ?, updated_at = datetime('now') WHERE id = ?", (uid, biz_id))
    db.execute("INSERT INTO lead_assignments (business_id, user_id, assigned_by) VALUES (?,?,?)", (biz_id, uid, g.user["id"]))
    name = db.execute("SELECT name FROM users WHERE id = ?", (uid,)).fetchone() if uid else None
    _activity(db, biz_id, "assignment", f"Assigned to {name['name'] if name else 'nobody'}")
    log_action("assign", "business", biz_id, str(uid))
    flash("Assignment updated.", "success")
    return _back(biz_id)


@bp.route("/leads/<int:biz_id>/stage", methods=["POST"])
@login_required
def stage(biz_id):
    db = get_db()
    lead = _lead_or_404(biz_id)
    st = request.form.get("stage")
    if st not in dict(STAGES):
        abort(400)
    lost = (request.form.get("lost_reason") or "").strip()[:300] or None
    if st == "closed_lost" and not lost:
        lost = lead.get("lost_reason")
    db.execute("UPDATE businesses SET stage = ?, lost_reason = COALESCE(?, lost_reason), updated_at = datetime('now') WHERE id = ?",
               (st, lost, biz_id))
    if st == "closed_won":
        pk = get_setting(db, "packages")
        pkg = lead.get("package") or "managed"
        db.execute("UPDATE businesses SET package = COALESCE(package, ?), deal_value = COALESCE(deal_value, ?), "
                   "monthly_value = COALESCE(monthly_value, ?) WHERE id = ?",
                   (pkg, pk[pkg]["upfront"], pk[pkg]["monthly"], biz_id))
        db.execute("INSERT INTO deals (business_id, package, won_at) VALUES (?, ?, datetime('now')) "
                   "ON CONFLICT(business_id) DO UPDATE SET won_at = datetime('now'), package = excluded.package", (biz_id, pkg))
    elif st == "closed_lost":
        db.execute("INSERT INTO deals (business_id, lost_reason) VALUES (?, ?) ON CONFLICT(business_id) DO UPDATE SET lost_reason = excluded.lost_reason, won_at = NULL",
                   (biz_id, lost))
    _activity(db, biz_id, "stage_change", f"Stage → {dict(STAGES)[st]}" + (f" (reason: {lost})" if st == "closed_lost" and lost else ""))
    log_action("stage", "business", biz_id, st)
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"ok": True})
    flash("Stage updated.", "success")
    return _back(biz_id)


@bp.route("/leads/<int:biz_id>/activity", methods=["POST"])
@login_required
def activity(biz_id):
    db = get_db()
    lead = _lead_or_404(biz_id)
    type_ = request.form.get("type")
    if type_ not in OUTREACH_TYPES + ("meeting", "note"):
        abort(400)
    outcome = request.form.get("outcome") or None
    notes = request.form.get("notes")
    if type_ in OUTREACH_TYPES:
        match = dnc_match(db, lead)
        if match or lead["stage"] == "do_not_contact":
            flash("This business is on the do-not-contact list. Outreach was not logged.", "error")
            return _back(biz_id)
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S")
        # Duplicate-outreach guard: someone else contacted this business recently and it isn't
        # assigned to the current user → require explicit confirmation.
        if (lead.get("last_contact_user_id") and lead["last_contact_user_id"] != g.user["id"]
                and lead.get("assigned_user_id") != g.user["id"]
                and (lead.get("last_contact_at") or "") >= cutoff and not request.form.get("confirm_duplicate")):
            flash("Another rep contacted this business in the last 14 days. Check the history, then tick "
                  "“I've checked with my teammate” to log it anyway.", "error")
            return _back(biz_id)
        db.execute("UPDATE businesses SET last_contact_at = datetime('now'), last_contact_user_id = ?, "
                   "stage = CASE WHEN stage IN ('new','qualified') THEN 'contacted' ELSE stage END, "
                   "assigned_user_id = COALESCE(assigned_user_id, ?), updated_at = datetime('now') WHERE id = ?",
                   (g.user["id"], g.user["id"], biz_id))
        if outcome == "meeting_booked":
            db.execute("UPDATE businesses SET stage = 'meeting_scheduled' WHERE id = ? AND stage IN ('new','qualified','contacted','no_response','interested')", (biz_id,))
        elif outcome == "interested":
            db.execute("UPDATE businesses SET stage = 'interested' WHERE id = ? AND stage IN ('new','qualified','contacted','no_response')", (biz_id,))
        elif outcome == "no_answer" and lead["stage"] == "contacted":
            pass
    _activity(db, biz_id, type_, notes, outcome)
    log_action(f"activity_{type_}", "business", biz_id, outcome)
    flash("Logged.", "success")
    return _back(biz_id)


@bp.route("/leads/<int:biz_id>/followup", methods=["POST"])
@login_required
def followup(biz_id):
    db = get_db()
    _lead_or_404(biz_id)
    due = (request.form.get("due_at") or "").strip()
    try:
        due_dt = dt.datetime.fromisoformat(due)
    except ValueError:
        flash("Enter a valid follow-up date.", "error")
        return _back(biz_id)
    db.execute("INSERT INTO follow_ups (business_id, user_id, due_at, note) VALUES (?,?,?,?)",
               (biz_id, g.user["id"], due_dt.isoformat(" ", "minutes"), (request.form.get("note") or "")[:500] or None))
    _sync_next_followup(db, biz_id)
    flash("Follow-up scheduled.", "success")
    return _back(biz_id)


@bp.route("/followups/<int:fu_id>/done", methods=["POST"])
@login_required
def followup_done(fu_id):
    db = get_db()
    row = db.execute("SELECT business_id FROM follow_ups WHERE id = ?", (fu_id,)).fetchone()
    if not row:
        abort(404)
    db.execute("UPDATE follow_ups SET done_at = datetime('now') WHERE id = ?", (fu_id,))
    _sync_next_followup(db, row["business_id"])
    flash("Follow-up completed.", "success")
    return _back(row["business_id"])


def _sync_next_followup(db, biz_id):
    db.execute("UPDATE businesses SET next_follow_up = (SELECT MIN(due_at) FROM follow_ups WHERE business_id = ? AND done_at IS NULL) WHERE id = ?",
               (biz_id, biz_id))


@bp.route("/leads/<int:biz_id>/deal", methods=["POST"])
@login_required
def deal(biz_id):
    db = get_db()
    _lead_or_404(biz_id)
    pkg = request.form.get("package") or None
    if pkg not in (None, "managed", "ownership"):
        abort(400)

    def num(name):
        v = request.form.get(name)
        try:
            return round(float(v), 2) if v not in (None, "") else None
        except ValueError:
            return None
    close = request.form.get("expected_close") or None
    db.execute("UPDATE businesses SET package = ?, deal_value = ?, monthly_value = ?, expected_close = ?, updated_at = datetime('now') WHERE id = ?",
               (pkg, num("deal_value"), num("monthly_value"), close, biz_id))
    db.execute("INSERT INTO deals (business_id, package, upfront, monthly, expected_close) VALUES (?,?,?,?,?) "
               "ON CONFLICT(business_id) DO UPDATE SET package=excluded.package, upfront=excluded.upfront, monthly=excluded.monthly, "
               "expected_close=excluded.expected_close, updated_at=datetime('now')",
               (biz_id, pkg, num("deal_value"), num("monthly_value"), close))
    flash("Deal details saved.", "success")
    return _back(biz_id)


@bp.route("/leads/<int:biz_id>/dnc", methods=["POST"])
@login_required
def dnc(biz_id):
    db = get_db()
    lead = _lead_or_404(biz_id)
    if request.form.get("remove"):
        db.execute("DELETE FROM dnc_records WHERE business_id = ?", (biz_id,))
        db.execute("UPDATE businesses SET stage = 'new' WHERE id = ? AND stage = 'do_not_contact'", (biz_id,))
        _activity(db, biz_id, "system", "Removed from do-not-contact list.")
        log_action("dnc_remove", "business", biz_id)
        flash("Removed from do-not-contact list.", "success")
        return _back(biz_id)
    reason = (request.form.get("reason") or "Requested not to be contacted").strip()[:300]
    db.execute("INSERT INTO dnc_records (business_id, phone, email, domain, reason, created_by) VALUES (?,?,?,?,?,?)",
               (biz_id, digits(lead.get("phone")), (lead.get("email") or None), domain_of(lead.get("website_url")), reason, g.user["id"]))
    db.execute("UPDATE businesses SET stage = 'do_not_contact', next_follow_up = NULL WHERE id = ?", (biz_id,))
    db.execute("UPDATE follow_ups SET done_at = datetime('now') WHERE business_id = ? AND done_at IS NULL", (biz_id,))
    _activity(db, biz_id, "system", f"Added to do-not-contact list: {reason}")
    log_action("dnc_add", "business", biz_id, reason)
    flash("Added to do-not-contact list. Phone, email and domain are now blocked for outreach.", "success")
    return _back(biz_id)


@bp.route("/leads/<int:biz_id>/website", methods=["POST"])
@login_required
def website(biz_id):
    db = get_db()
    _lead_or_404(biz_id)
    if request.form.get("confirm_none"):
        db.execute("UPDATE businesses SET website_url = NULL, website_url_source = NULL, website_status = 'no_website_found', "
                   "website_confidence = 'high', website_note = ?, website_checked_at = datetime('now') WHERE id = ?",
                   (f"Manually verified by {g.user['name']} on {dt.date.today().isoformat()}.", biz_id))
        record_source(db, biz_id, "website", "none", "manual", "verified")
        flash("Marked as verified: no website.", "success")
    else:
        url = (request.form.get("website_url") or "").strip()[:500]
        if not url:
            flash("Enter a website URL.", "error")
            return _back(biz_id)
        if "://" not in url:
            url = "https://" + url
        db.execute("UPDATE businesses SET website_url = ?, website_url_source = 'manual', website_status = 'unknown', "
                   "website_confidence = 'low', website_score = NULL, website_completeness = NULL WHERE id = ?", (url, biz_id))
        record_source(db, biz_id, "website", url, "manual", "unverified")
        enqueue(db, "website_check", {"business_id": biz_id, "audit": True}, dedupe_key=f"website_check:{biz_id}")
        flash("Website saved. Verification and audit queued.", "success")
    recompute_business(db, biz_id)
    log_action("website_update", "business", biz_id)
    return _back(biz_id)


@bp.route("/leads/<int:biz_id>/recheck", methods=["POST"])
@login_required
def recheck(biz_id):
    db = get_db()
    _lead_or_404(biz_id)
    what = request.form.get("what", "audit")
    if what == "check":
        jid = enqueue(db, "website_check", {"business_id": biz_id, "audit": False}, dedupe_key=f"website_check:{biz_id}")
    else:
        jid = enqueue(db, "audit", {"business_id": biz_id}, dedupe_key=f"audit:{biz_id}")
    flash("Queued." if jid else "Already queued.", "success")
    return _back(biz_id)


@bp.route("/leads/<int:biz_id>/refresh", methods=["POST"])
@login_required
def refresh(biz_id):
    """Re-fetch Google Places details (billable, explicit user action only)."""
    db = get_db()
    lead = _lead_or_404(biz_id)
    if not lead.get("place_id"):
        flash("This lead has no Google place ID.", "error")
        return _back(biz_id)
    try:
        client = PlacesClient(current_app.config["GOOGLE_PLACES_API_KEY"], db, get_setting(db, "api_costs"), g.user["id"])
        place = client.details(lead["place_id"])
        upsert_from_place(db, place, lead.get("category"), lead.get("search_job_id"))
        recompute_business(db, biz_id)
        flash("Google data refreshed.", "success")
    except (PlacesError, LimitReached) as exc:
        flash(str(exc), "error")
    return _back(biz_id)


@bp.route("/leads/<int:biz_id>/flags", methods=["POST"])
@login_required
def flags(biz_id):
    db = get_db()
    _lead_or_404(biz_id)
    if "favorite" in request.form:
        db.execute("UPDATE businesses SET is_favorite = ? WHERE id = ?", (1 if request.form["favorite"] == "1" else 0, biz_id))
    if "archived" in request.form:
        db.execute("UPDATE businesses SET is_archived = ? WHERE id = ?", (1 if request.form["archived"] == "1" else 0, biz_id))
    return _back(biz_id)


@bp.route("/leads/<int:biz_id>/manual", methods=["POST"])
@login_required
def manual(biz_id):
    db = get_db()
    _lead_or_404(biz_id)
    name = (request.form.get("manual_name") or "").strip()[:200] or None
    phone = (request.form.get("manual_phone") or "").strip()[:40] or None
    email = (request.form.get("email") or "").strip()[:200] or None
    db.execute("UPDATE businesses SET manual_name = ?, manual_phone = ? WHERE id = ?", (name, phone, biz_id))
    if email:
        db.execute("UPDATE businesses SET email = ?, email_source = 'manual' WHERE id = ?", (email, biz_id))
        record_source(db, biz_id, "email", email, "manual", "unverified")
    if name:
        record_source(db, biz_id, "name", name, "manual", "unverified")
    if phone:
        record_source(db, biz_id, "phone", phone, "manual", "unverified")
    recompute_business(db, biz_id)
    flash("Details saved.", "success")
    return _back(biz_id)


# ---------------------------------------------------------- Website audits --
@bp.route("/audits")
@login_required
def audits():
    db = get_db()
    queue = db.execute("SELECT type, status, COUNT(*) AS n FROM jobs WHERE type IN ('audit','website_check') GROUP BY type, status").fetchall()
    recent = db.execute("SELECT a.*, v.name, v.website_status FROM website_audits a JOIN lead_view v ON v.id = a.business_id "
                        "ORDER BY a.id DESC LIMIT 100").fetchall()
    failed = db.execute("SELECT j.*, v.name FROM jobs j LEFT JOIN lead_view v ON v.id = json_extract(j.payload, '$.business_id') "
                        "WHERE j.type IN ('audit','website_check') AND j.status = 'failed' ORDER BY j.id DESC LIMIT 30").fetchall()
    return render_template("audits.html", queue=queue, recent=recent, failed=failed)


@bp.route("/audits/<int:audit_id>/override", methods=["POST"])
@login_required
def audit_override(audit_id):
    db = get_db()
    audit = db.execute("SELECT * FROM website_audits WHERE id = ?", (audit_id,)).fetchone()
    if not audit:
        abort(404)
    weights = get_setting(db, "website_weights")
    raw = request.form.get("design_points")
    override = None
    if raw not in (None, ""):
        try:
            override = max(0.0, min(float(raw), float(weights["design_ux"])))
        except ValueError:
            abort(400)
    findings = [dict(f) for f in db.execute("SELECT * FROM audit_findings WHERE audit_id = ?", (audit_id,))]
    res = website_score(findings, weights, override)
    bd = jloads(audit["breakdown"], {})
    bd["categories"] = res["categories"]
    db.execute("UPDATE website_audits SET design_override = ?, design_override_by = ?, score = ?, completeness = ?, breakdown = ? WHERE id = ?",
               (override, g.user["id"] if override is not None else None, res["score"], res["completeness"], json.dumps(bd), audit_id))
    latest = db.execute("SELECT MAX(id) FROM website_audits WHERE business_id = ?", (audit["business_id"],)).fetchone()[0]
    if latest == audit_id:
        db.execute("UPDATE businesses SET website_score = ?, website_completeness = ? WHERE id = ?",
                   (res["score"], res["completeness"], audit["business_id"]))
        recompute_business(db, audit["business_id"])
    _activity(db, audit["business_id"], "system",
              f"Design/UX manually set to {override}/{weights['design_ux']}" if override is not None else "Design/UX manual override removed")
    flash("Design assessment saved (marked as a manual assessment).", "success")
    return redirect(url_for("leads.profile", biz_id=audit["business_id"]) + "#audit")
