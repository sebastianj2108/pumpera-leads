"""WSGI entry point: gunicorn -w 1 --threads 8 -b 127.0.0.1:8000 wsgi:app

Use ONE gunicorn worker process with threads (SQLite + in-process job worker),
or set RUN_WORKER_IN_APP=0 and run `python manage.py worker` separately.
"""
from app import create_app

app = create_app()
