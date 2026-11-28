#!/usr/bin/env python3
"""Pumpera Leads management commands.

  python manage.py init-db                       Apply database migrations
  python manage.py create-user EMAIL NAME [--admin]   (prompts for a password)
  python manage.py run [--port 5000]            Development server (+ in-process worker)
  python manage.py worker                       Background worker (production)
  python manage.py backup                       Consistent SQLite backup to BACKUP_DIR
  python manage.py purge-expired                Delete provider data past its retention period
  python manage.py rescore                      Recalculate all opportunity scores
"""
import argparse
import datetime as dt
import getpass
import os
import sqlite3
import sys
from pathlib import Path

from werkzeug.security import generate_password_hash

from app.config import Config
from app.db import connect, migrate


def cmd_init_db(_args):
    conn = connect(Config.DATABASE_PATH)
    applied = migrate(conn)
    print(f"Database: {Config.DATABASE_PATH}")
    print("Applied: " + (", ".join(applied) if applied else "nothing (up to date)"))


def cmd_create_user(args):
    conn = connect(Config.DATABASE_PATH)
    migrate(conn)
    password = os.environ.get("NEW_USER_PASSWORD") or getpass.getpass(f"Password for {args.email} (min 10 chars): ")
    if len(password) < 10:
        sys.exit("Password must be at least 10 characters.")
    try:
        conn.execute("INSERT INTO users (team_id, email, name, password_hash, role) VALUES (1, ?, ?, ?, ?)",
                     (args.email.lower(), args.name, generate_password_hash(password), "admin" if args.admin else "rep"))
    except sqlite3.IntegrityError:
        sys.exit("A user with that email already exists.")
    print(f"Created {'admin' if args.admin else 'rep'} {args.name} <{args.email}>")


def cmd_run(args):
    from app import create_app
    app = create_app()
    app.run(host=args.host, port=args.port, debug=False, threaded=True)


def cmd_worker(_args):
    from app.jobs import worker_loop
    from app.services import safe_http
    safe_http.set_allow_private(Config.ALLOW_PRIVATE_NETWORK)
    conn = connect(Config.DATABASE_PATH)
    migrate(conn)
    conn.close()
    cfg = {k: getattr(Config, k) for k in ("DATABASE_PATH", "CRAWLER_USER_AGENT", "GOOGLE_PLACES_API_KEY", "PAGESPEED_API_KEY")}
    print("Worker running. Ctrl+C to stop.")
    worker_loop(cfg)


def cmd_backup(_args):
    Path(Config.BACKUP_DIR).mkdir(parents=True, exist_ok=True)
    dest = Path(Config.BACKUP_DIR) / f"pumpera_leads-{dt.datetime.now():%Y%m%d-%H%M%S}.db"
    src = connect(Config.DATABASE_PATH)
    out = sqlite3.connect(dest)
    with out:
        src.backup(out)
    out.close()
    # keep the 30 most recent backups
    backups = sorted(Path(Config.BACKUP_DIR).glob("pumpera_leads-*.db"))
    for old in backups[:-30]:
        old.unlink()
    print(f"Backup written: {dest}")


def cmd_purge(_args):
    from app.services.leads import purge_expired_provider_data
    conn = connect(Config.DATABASE_PATH)
    print(f"Purged {purge_expired_provider_data(conn)} expired provider records.")


def cmd_rescore(_args):
    from app.services.scoring import recompute_all
    conn = connect(Config.DATABASE_PATH)
    print(f"Rescored {recompute_all(conn)} leads.")


def main():
    p = argparse.ArgumentParser(description="Pumpera Leads")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db").set_defaults(fn=cmd_init_db)
    cu = sub.add_parser("create-user")
    cu.add_argument("email")
    cu.add_argument("name")
    cu.add_argument("--admin", action="store_true")
    cu.set_defaults(fn=cmd_create_user)
    r = sub.add_parser("run")
    r.add_argument("--host", default="127.0.0.1")
    r.add_argument("--port", type=int, default=5000)
    r.set_defaults(fn=cmd_run)
    sub.add_parser("worker").set_defaults(fn=cmd_worker)
    sub.add_parser("backup").set_defaults(fn=cmd_backup)
    sub.add_parser("purge-expired").set_defaults(fn=cmd_purge)
    sub.add_parser("rescore").set_defaults(fn=cmd_rescore)
    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
