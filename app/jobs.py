"""Background job queue backed by the `jobs` table.

Runs in a daemon thread inside the web process by default (RUN_WORKER_IN_APP=1),
or as a separate process with `python manage.py worker` (recommended in production).
Jobs are claimed atomically, retried with exponential backoff, and never run unbounded.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import traceback

from .db import connect, jloads
from .services import audit as audit_svc
from .services import discovery
from .services.leads import purge_expired_provider_data
from .services.usage import LimitReached
from .settings_store import get_setting

log = logging.getLogger("pumpera.jobs")


def enqueue(db, type_: str, payload: dict, dedupe_key: str | None = None, delay_seconds: int = 0, max_attempts: int = 3):
    try:
        cur = db.execute(
            "INSERT INTO jobs (type, payload, dedupe_key, max_attempts, run_after) VALUES (?,?,?,?, datetime('now', ?))",
            (type_, json.dumps(payload), dedupe_key, max_attempts, f"+{int(delay_seconds)} seconds"))
        return cur.lastrowid
    except Exception as exc:  # unique dedupe index → already queued
        if "UNIQUE" in str(exc):
            return None
        raise


def claim_next(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute(
            "SELECT * FROM jobs WHERE status = 'queued' AND run_after <= datetime('now') ORDER BY id LIMIT 1").fetchone()
        if row:
            db.execute("UPDATE jobs SET status = 'running', attempts = attempts + 1, updated_at = datetime('now') WHERE id = ?", (row["id"],))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return row


def run_job(db, job, cfg: dict) -> None:
    payload = jloads(job["payload"], {})
    attempt = job["attempts"] + 1
    ua = cfg["CRAWLER_USER_AGENT"]

    def _enqueue(type_, p, dedupe_key=None, delay_seconds=0):
        return enqueue(db, type_, p, dedupe_key, delay_seconds)

    try:
        if job["type"] == "search":
            discovery.run_search_job(db, payload["search_job_id"], cfg.get("GOOGLE_PLACES_API_KEY", ""), _enqueue)
        elif job["type"] == "website_check":
            res = audit_svc.check_website(db, payload["business_id"], ua, attempt=attempt)
            if payload.get("audit") and res["status"] == "website_available":
                _enqueue("audit", {"business_id": payload["business_id"]}, dedupe_key=f"audit:{payload['business_id']}")
        elif job["type"] == "audit":
            limits = get_setting(db, "limits")
            audit_svc.run_audit(db, payload["business_id"], ua, cfg.get("PAGESPEED_API_KEY", ""), int(limits["crawl_max_pages"]))
        elif job["type"] == "maintenance":
            purge_expired_provider_data(db)
        db.execute("UPDATE jobs SET status = 'done', last_error = NULL, updated_at = datetime('now') WHERE id = ?", (job["id"],))
    except audit_svc.RetryLater as exc:
        if attempt >= job["max_attempts"]:
            db.execute("UPDATE jobs SET status = 'failed', last_error = ?, updated_at = datetime('now') WHERE id = ?", (str(exc), job["id"]))
        else:
            db.execute("UPDATE jobs SET status = 'queued', last_error = ?, run_after = datetime('now', ?), updated_at = datetime('now') WHERE id = ?",
                       (str(exc), f"+{exc.delay_seconds} seconds", job["id"]))
    except LimitReached as exc:
        db.execute("UPDATE jobs SET status = 'failed', last_error = ?, updated_at = datetime('now') WHERE id = ?", (str(exc), job["id"]))
    except Exception as exc:  # unexpected → retry with backoff
        log.error("Job %s failed: %s", job["id"], traceback.format_exc())
        if attempt >= job["max_attempts"]:
            db.execute("UPDATE jobs SET status = 'failed', last_error = ?, updated_at = datetime('now') WHERE id = ?",
                       (f"{type(exc).__name__}: {exc}"[:1000], job["id"]))
        else:
            delay = 60 * (2 ** attempt)
            db.execute("UPDATE jobs SET status = 'queued', last_error = ?, run_after = datetime('now', ?), updated_at = datetime('now') WHERE id = ?",
                       (f"{type(exc).__name__}: {exc}"[:1000], f"+{delay} seconds", job["id"]))
        if job["type"] == "search":
            db.execute("UPDATE search_jobs SET status = 'failed', message = ? WHERE id = ? AND status IN ('queued','running')",
                       (f"Unexpected error: {exc}"[:500], payload.get("search_job_id")))


def recover_stale(db):
    """Jobs left 'running' by a crashed process go back to the queue."""
    db.execute("UPDATE jobs SET status = 'queued' WHERE status = 'running' AND updated_at < datetime('now', '-30 minutes')")


def work_once(db, cfg) -> bool:
    job = claim_next(db)
    if not job:
        return False
    run_job(db, job, cfg)
    return True


def worker_loop(cfg: dict, stop: threading.Event | None = None, poll_seconds: float = 2.0):
    db = connect(cfg["DATABASE_PATH"])
    recover_stale(db)
    last_maintenance = 0.0
    while not (stop and stop.is_set()):
        try:
            if time.time() - last_maintenance > 6 * 3600:
                purge_expired_provider_data(db)
                last_maintenance = time.time()
            if not work_once(db, cfg):
                time.sleep(poll_seconds)
        except Exception:
            log.error("Worker loop error: %s", traceback.format_exc())
            time.sleep(poll_seconds * 2)


_started = False


def start_background_worker(app):
    global _started
    if _started:
        return
    _started = True
    cfg = {k: app.config[k] for k in ("DATABASE_PATH", "CRAWLER_USER_AGENT", "GOOGLE_PLACES_API_KEY", "PAGESPEED_API_KEY")}
    t = threading.Thread(target=worker_loop, args=(cfg,), name="pumpera-worker", daemon=True)
    t.start()
