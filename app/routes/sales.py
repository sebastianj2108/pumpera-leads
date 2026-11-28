"""Overview dashboard, Today's Sales workspace, Sales Pipeline."""
from __future__ import annotations

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from ..db import get_db
from ..security import login_required
from ..settings_store import STAGES, get_setting

bp = Blueprint("sales", __name__)

OPEN_STAGES = ("new", "qualified", "contacted", "no_response", "interested", "meeting_scheduled", "proposal_sent", "negotiation")


def _bars(rows, label_fn=lambda x: x):
    rows = [(label_fn(r[0]), r[1]) for r in rows]
    top = max((n for _, n in rows), default=0) or 1
    return [{"label": l, "n": n, "pct": round(n / top * 100)} for l, n in rows]


@bp.route("/")
@login_required
def overview():
    db = get_db()
    from ..settings_store import WEBSITE_STATUS_LABELS, category_label

    base = "FROM businesses WHERE merged_into_id IS NULL AND is_archived = 0"
    one = lambda sql, *p: db.execute(sql, p).fetchone()[0]
    k = {
        "total": one(f"SELECT COUNT(*) {base}"),
        "no_website": one(f"SELECT COUNT(*) {base} AND website_status = 'no_website_found'"),
        "poor": one(f"SELECT COUNT(*) {base} AND ((website_status = 'website_available' AND website_score < 50) "
                    "OR website_status IN ('inaccessible','under_construction','parked_or_expired','social_only'))"),
        "prio_a": one(f"SELECT COUNT(*) {base} AND priority = 'A'"),
        "prio_b": one(f"SELECT COUNT(*) {base} AND priority = 'B'"),
        "contacted": one(f"SELECT COUNT(*) {base} AND last_contact_at IS NOT NULL"),
        "meetings": one(f"SELECT COUNT(*) {base} AND stage = 'meeting_scheduled'"),
        "proposals": one(f"SELECT COUNT(*) {base} AND stage = 'proposal_sent'"),
        "won": one(f"SELECT COUNT(*) {base} AND stage = 'closed_won'"),
        "revenue": one(f"SELECT COALESCE(SUM(deal_value),0) {base} AND stage = 'closed_won'"),
        "mrr": one(f"SELECT COALESCE(SUM(monthly_value),0) {base} AND stage = 'closed_won'"),
    }
    charts = {}
    if k["total"]:
        charts["industry"] = _bars(db.execute(f"SELECT category, COUNT(*) n {base} GROUP BY category ORDER BY n DESC LIMIT 12").fetchall(), category_label)
        charts["city"] = _bars(db.execute("SELECT COALESCE(city,'Unknown (data expired)'), COUNT(*) n FROM lead_view WHERE merged_into_id IS NULL AND is_archived = 0 "
                                          "GROUP BY 1 ORDER BY n DESC LIMIT 12").fetchall())
        charts["website"] = _bars(db.execute(f"SELECT website_status, COUNT(*) n {base} GROUP BY website_status ORDER BY n DESC").fetchall(),
                                  lambda s: WEBSITE_STATUS_LABELS.get(s, s))
        pr = dict(db.execute(f"SELECT COALESCE(priority,'—'), COUNT(*) {base} GROUP BY 1").fetchall())
        charts["priority"] = _bars([(p, pr.get(p, 0)) for p in ("A", "B", "C", "D")], lambda p: f"Priority {p}")
        st = dict(db.execute(f"SELECT stage, COUNT(*) {base} GROUP BY stage").fetchall())
        charts["pipeline"] = _bars([(lbl, st.get(key, 0)) for key, lbl in STAGES])
    act = db.execute("SELECT date(created_at, 'localtime') d, COUNT(*) n FROM sales_activities WHERE type IN ('call','email','dm','visit') "
                     "AND created_at >= datetime('now','-14 days') GROUP BY d ORDER BY d").fetchall()
    charts["activity"] = _bars(act) if act else []
    # conversion rates (only from real counts)
    conv = []
    if k["contacted"]:
        conv = [("Contacted → meeting", one(f"SELECT COUNT(*) {base} AND stage IN ('meeting_scheduled','proposal_sent','negotiation','closed_won')"), k["contacted"]),
                ("Contacted → won", k["won"], k["contacted"])]
        closed = one(f"SELECT COUNT(*) {base} AND stage IN ('closed_won','closed_lost')")
        if closed:
            conv.append(("Win rate (closed deals)", k["won"], closed))
    return render_template("overview.html", k=k, charts=charts, conv=conv)


@bp.route("/today")
@login_required
def today():
    db = get_db()
    uid = g.user["id"]
    excl = "merged_into_id IS NULL AND is_archived = 0 AND stage != 'do_not_contact'"
    top = db.execute(f"SELECT * FROM lead_view WHERE {excl} AND last_contact_at IS NULL AND stage IN ('new','qualified') "
                     "AND (assigned_user_id = ? OR assigned_user_id IS NULL) ORDER BY opportunity_score DESC LIMIT 15", (uid,)).fetchall()
    mine = db.execute(f"SELECT * FROM lead_view WHERE {excl} AND assigned_user_id = ? AND stage IN {OPEN_STAGES} "
                      "ORDER BY next_follow_up IS NULL, next_follow_up, opportunity_score DESC LIMIT 25", (uid,)).fetchall()
    due = db.execute("SELECT f.*, v.name, v.phone, v.stage FROM follow_ups f JOIN lead_view v ON v.id = f.business_id "
                     "WHERE f.done_at IS NULL AND date(f.due_at) = date('now','localtime') AND (f.user_id = ? OR v.assigned_user_id = ?) ORDER BY f.due_at",
                     (uid, uid)).fetchall()
    overdue = db.execute("SELECT f.*, v.name, v.phone, v.stage FROM follow_ups f JOIN lead_view v ON v.id = f.business_id "
                         "WHERE f.done_at IS NULL AND date(f.due_at) < date('now','localtime') AND (f.user_id = ? OR v.assigned_user_id = ?) ORDER BY f.due_at",
                         (uid, uid)).fetchall()
    meetings = db.execute(f"SELECT * FROM lead_view WHERE {excl} AND stage = 'meeting_scheduled' AND (assigned_user_id = ? OR assigned_user_id IS NULL)",
                          (uid,)).fetchall()
    proposals = db.execute(f"SELECT * FROM lead_view WHERE {excl} AND stage IN ('proposal_sent','negotiation') AND (assigned_user_id = ? OR assigned_user_id IS NULL)",
                           (uid,)).fetchall()
    counts = {r["k"]: r["n"] for r in db.execute(
        "SELECT CASE WHEN type='call' THEN 'calls' WHEN type='email' THEN 'emails' WHEN type IN ('dm','visit') THEN 'other' END k, COUNT(*) n "
        "FROM sales_activities WHERE user_id = ? AND date(created_at,'localtime') = date('now','localtime') AND type IN ('call','email','dm','visit') GROUP BY k", (uid,))}
    conv = db.execute("SELECT COUNT(*) FROM sales_activities WHERE user_id = ? AND date(created_at,'localtime') = date('now','localtime') "
                      "AND outcome IN ('conversation','interested','meeting_booked','not_interested')", (uid,)).fetchone()[0]
    booked = db.execute("SELECT COUNT(*) FROM sales_activities WHERE user_id = ? AND date(created_at,'localtime') = date('now','localtime') AND outcome = 'meeting_booked'", (uid,)).fetchone()[0]
    props = db.execute("SELECT COUNT(*) FROM sales_activities WHERE user_id = ? AND date(created_at,'localtime') = date('now','localtime') AND type='stage_change' AND notes LIKE '%Proposal sent%'", (uid,)).fetchone()[0]
    closed = db.execute("SELECT COUNT(*) FROM sales_activities WHERE user_id = ? AND date(created_at,'localtime') = date('now','localtime') AND type='stage_change' AND notes LIKE '%Closed won%'", (uid,)).fetchone()[0]
    touched = sum(counts.values())
    stats = {"calls": counts.get("calls", 0), "emails": counts.get("emails", 0), "conversations": conv, "meetings": booked,
             "proposals": props, "closed": closed, "touched": touched, "goal": g.user["daily_goal"]}
    return render_template("today.html", top=top, mine=mine, due=due, overdue=overdue, meetings=meetings, proposals=proposals, stats=stats)


@bp.route("/today/next")
@login_required
def next_lead():
    """Jump to the highest-scoring uncontacted lead that is mine or unassigned (skipping DNC)."""
    import datetime as dt
    from flask import session
    db = get_db()
    today_key = dt.date.today().isoformat()
    if session.get("skip_day") != today_key:
        session["skip_day"], session["skipped"] = today_key, []
    after = request.args.get("after", type=int)
    if after and after not in session["skipped"]:
        session["skipped"] = (session["skipped"] + [after])[-500:]
    skip = session["skipped"] or [0]
    row = db.execute(
        "SELECT v.id FROM lead_view v WHERE v.merged_into_id IS NULL AND v.is_archived = 0 AND v.stage IN ('new','qualified') "
        "AND v.last_contact_at IS NULL AND (v.assigned_user_id = ? OR v.assigned_user_id IS NULL) "
        "AND v.id NOT IN (SELECT business_id FROM dnc_records WHERE business_id IS NOT NULL) "
        f"AND v.id NOT IN ({','.join('?' * len(skip))}) "
        "ORDER BY v.opportunity_score DESC, v.id DESC LIMIT 1",
        [g.user["id"], *skip]).fetchone()
    if not row:
        flash("No more uncontacted leads in your queue. Run a new search or assign more leads.", "success")
        return redirect(url_for("sales.today"))
    return redirect(url_for("leads.profile", biz_id=row["id"], workflow="next"))


@bp.route("/pipeline")
@login_required
def pipeline():
    db = get_db()
    assigned = request.args.get("assigned", "")
    where, params = "merged_into_id IS NULL AND is_archived = 0", []
    if assigned == "me":
        where += " AND assigned_user_id = ?"
        params.append(g.user["id"])
    rows = db.execute(f"SELECT * FROM lead_view WHERE {where} ORDER BY opportunity_score DESC", params).fetchall()
    cols = {key: [] for key, _ in STAGES}
    for r in rows:
        cols.setdefault(r["stage"], []).append(r)
    show_new = request.args.get("show_new") == "1"
    return render_template("pipeline.html", cols=cols, stages=STAGES, assigned=assigned, show_new=show_new)
