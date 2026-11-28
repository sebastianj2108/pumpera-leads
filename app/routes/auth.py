from flask import Blueprint, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash

from ..db import get_db
from ..security import log_action, login_required, record_failed_attempt, too_many_attempts

bp = Blueprint("auth", __name__)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("sales.overview"))
    if request.method == "POST":
        db = get_db()
        email = (request.form.get("email") or "").strip().lower()[:200]
        password = request.form.get("password") or ""
        keys = (f"ip:{request.remote_addr}", f"email:{email}")
        if too_many_attempts(db, *keys):
            flash("Too many failed sign-in attempts. Wait 15 minutes and try again.", "error")
            return render_template("login.html", email=email), 429
        user = db.execute("SELECT * FROM users WHERE email = ? AND is_active = 1", (email,)).fetchone()
        if user is None or not check_password_hash(user["password_hash"], password):
            record_failed_attempt(db, *keys)
            flash("Email or password is incorrect.", "error")
            return render_template("login.html", email=email), 401
        session.clear()
        session.permanent = True
        session["uid"] = user["id"]
        g.user = user
        log_action("login", "user", user["id"])
        nxt = request.args.get("next") or ""
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = url_for("sales.overview")
        return redirect(nxt)
    return render_template("login.html", email="")


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    log_action("logout", "user", g.user["id"])
    session.clear()
    return redirect(url_for("auth.login"))
