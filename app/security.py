"""Auth helpers, CSRF, rate limiting and audit logging."""
import hmac
import secrets
from functools import wraps

from flask import abort, flash, g, redirect, request, session, url_for

from .db import get_db

LOGIN_MAX_ATTEMPTS = 8          # per window, per IP and per email
LOGIN_WINDOW_MINUTES = 15


# ---------- CSRF ----------------------------------------------------------
def csrf_token() -> str:
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


def verify_csrf():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token", "")
    if not sent or not hmac.compare_digest(sent, session.get("_csrf", "")):
        abort(400, description="Invalid or missing CSRF token. Reload the page and try again.")


# ---------- current user / decorators ------------------------------------
def load_user():
    g.user = None
    uid = session.get("uid")
    if uid:
        row = get_db().execute("SELECT * FROM users WHERE id = ? AND is_active = 1", (uid,)).fetchone()
        if row is None:
            session.clear()
        else:
            g.user = row


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.get("user") is None:
            if request.path.startswith("/api/"):
                abort(401)
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if g.user["role"] != "admin":
            flash("Only admins can do that.", "error")
            abort(403)
        return view(*args, **kwargs)
    return wrapped


# ---------- rate limiting -------------------------------------------------
def too_many_attempts(db, *keys) -> bool:
    for key in keys:
        n = db.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE key = ? AND created_at > datetime('now', ?)",
            (key, f"-{LOGIN_WINDOW_MINUTES} minutes"),
        ).fetchone()[0]
        if n >= LOGIN_MAX_ATTEMPTS:
            return True
    return False


def record_failed_attempt(db, *keys):
    for key in keys:
        db.execute("INSERT INTO login_attempts (key) VALUES (?)", (key,))
    db.execute("DELETE FROM login_attempts WHERE created_at < datetime('now', '-1 day')")


class SimpleRateLimiter:
    """In-process limiter for expensive endpoints (per user)."""

    def __init__(self):
        import threading
        import time
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}
        self._time = time.monotonic

    def allow(self, key: str, limit: int, per_seconds: int) -> bool:
        now = self._time()
        with self._lock:
            hits = [t for t in self._hits.get(key, []) if now - t < per_seconds]
            if len(hits) >= limit:
                self._hits[key] = hits
                return False
            hits.append(now)
            self._hits[key] = hits
            return True


limiter = SimpleRateLimiter()


# ---------- audit log -----------------------------------------------------
def log_action(action: str, entity: str | None = None, entity_id: int | None = None, details: str | None = None, db=None):
    db = db or get_db()
    uid = g.user["id"] if g.get("user") is not None else None
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "")[:64] if request else None
    db.execute(
        "INSERT INTO audit_log (user_id, action, entity, entity_id, details, ip) VALUES (?,?,?,?,?,?)",
        (uid, action, entity, entity_id, (details or "")[:2000], ip),
    )
