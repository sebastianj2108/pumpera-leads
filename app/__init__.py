"""Pumpera Leads — internal lead generation & sales intelligence app."""
import datetime as dt
import logging
import os

from flask import Flask, g, render_template, request

from .config import Config, integration_status
from .db import close_db, connect, get_db, migrate
from .security import csrf_token, load_user, verify_csrf
from .settings_store import STAGE_LABELS, WEBSITE_STATUS_LABELS, category_label


def create_app(overrides: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.from_object(Config)
    if overrides:
        app.config.update(overrides)
    if not app.config["SECRET_KEY"]:
        if app.config.get("TESTING"):
            app.config["SECRET_KEY"] = "test-secret"
        else:
            raise RuntimeError("SECRET_KEY is not set. Copy .env.example to .env and set SECRET_KEY (see README).")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    from .services import safe_http
    safe_http.set_allow_private(bool(app.config.get("ALLOW_PRIVATE_NETWORK")))

    conn = connect(app.config["DATABASE_PATH"])
    migrate(conn)
    conn.close()

    app.teardown_appcontext(close_db)

    @app.before_request
    def _before():
        load_user()
        verify_csrf()

    @app.after_request
    def _headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; script-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
        return resp

    @app.context_processor
    def _ctx():
        return {
            "csrf_token": csrf_token,
            "integrations": integration_status(app.config),
            "STAGE_LABELS": STAGE_LABELS,
            "WEBSITE_STATUS_LABELS": WEBSITE_STATUS_LABELS,
            "category_label": category_label,
            "current_user": g.get("user"),
            "today": dt.date.today().isoformat(),
        }

    @app.template_filter("money")
    def _money(v):
        if v is None:
            return "—"
        return f"${v:,.0f}" if float(v).is_integer() else f"${v:,.2f}"

    @app.template_filter("dt")
    def _dt(v):
        if not v:
            return "—"
        return str(v)[:16].replace("T", " ")

    @app.template_filter("d")
    def _d(v):
        return str(v)[:10] if v else "—"

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    def _err(e):
        return render_template("error.html", error=e), e.code

    from .routes import admin, auth, leads, sales
    app.register_blueprint(auth.bp)
    app.register_blueprint(leads.bp)
    app.register_blueprint(sales.bp)
    app.register_blueprint(admin.bp)

    if app.config.get("RUN_WORKER_IN_APP") and not app.config.get("TESTING") and os.environ.get("WERKZEUG_RUN_MAIN") != "false":
        from .jobs import start_background_worker
        start_background_worker(app)
    return app
