import os
import sys

import pytest
from werkzeug.security import generate_password_hash

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.db import connect  # noqa: E402
from app.services import safe_http  # noqa: E402


@pytest.fixture()
def app(tmp_path):
    app = create_app({"TESTING": True, "DATABASE_PATH": str(tmp_path / "test.db"), "SECRET_KEY": "test",
                      "GOOGLE_PLACES_API_KEY": "", "RUN_WORKER_IN_APP": False})
    db = connect(app.config["DATABASE_PATH"])
    db.execute("INSERT INTO users (team_id, email, name, password_hash, role) VALUES (1,'joaquin@example.test','Joaquin',?, 'admin')",
               (generate_password_hash("correct-horse-1"),))
    db.execute("INSERT INTO users (team_id, email, name, password_hash, role) VALUES (1,'sebastian@example.test','Sebastian',?, 'rep')",
               (generate_password_hash("correct-horse-2"),))
    db.close()
    yield app
    safe_http.set_allow_private(False)


@pytest.fixture()
def db(app):
    conn = connect(app.config["DATABASE_PATH"])
    yield conn
    conn.close()


def _csrf(client):
    client.get("/login")
    with client.session_transaction() as s:
        return s.get("_csrf")


@pytest.fixture()
def csrf():
    return _csrf


def login(client, email="joaquin@example.test", password="correct-horse-1"):
    token = _csrf(client)
    return client.post("/login", data={"email": email, "password": password, "_csrf": token}, follow_redirects=False)


@pytest.fixture()
def admin_client(app):
    c = app.test_client()
    assert login(c).status_code == 302
    return c


@pytest.fixture()
def rep_client(app):
    c = app.test_client()
    assert login(c, "sebastian@example.test", "correct-horse-2").status_code == 302
    return c


def token(client):
    """Session is reset at login (fixation protection); render a page to mint a fresh CSRF token."""
    with client.session_transaction() as s:
        if "_csrf" in s:
            return s["_csrf"]
    client.get("/settings")
    with client.session_transaction() as s:
        return s["_csrf"]


SAMPLE_PLACE = {
    "id": "ChIJtest123", "displayName": {"text": "Sunrise Roofing LLC"},
    "formattedAddress": "123 Main St, Weston, FL 33326, USA",
    "addressComponents": [
        {"longText": "Weston", "shortText": "Weston", "types": ["locality", "political"]},
        {"longText": "Florida", "shortText": "FL", "types": ["administrative_area_level_1", "political"]},
        {"longText": "33326", "shortText": "33326", "types": ["postal_code"]},
    ],
    "location": {"latitude": 26.11, "longitude": -80.39}, "types": ["roofing_contractor"],
    "primaryType": "roofing_contractor", "primaryTypeDisplayName": {"text": "Roofing contractor"},
    "businessStatus": "OPERATIONAL", "googleMapsUri": "https://maps.google.com/?cid=1",
    "nationalPhoneNumber": "(954) 555-0142", "rating": 4.8, "userRatingCount": 132,
    "regularOpeningHours": {"weekdayDescriptions": ["Monday: 8:00 AM – 5:00 PM"]},
}


# --------------------------------------------------------------- local test website
import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

SITE_PAGES = {
    "/": ("text/html", """<!doctype html><html lang="en"><head><title>Bright Smile Dental | Weston FL Dentist</title>
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="description" content="Family dentist in Weston">
</head><body><header><nav><a href="/about">About</a><a href="/contact">Contact</a><a href="/missing-page">Old page</a></nav></header>
<main><h1>Family dentistry</h1><h2>Our services</h2><p>Cleanings and more. """ + "text " * 180 + """</p>
<a href="/book">Book an appointment</a><img src="/logo.png" alt="logo"><img src="/gone.png" alt="x"></main>
<footer>&copy; 2024 Bright Smile</footer></body></html>"""),
    "/about": ("text/html", "<html><body><h1>About</h1></body></html>"),
    "/book": ("text/html", "<html><body><h1>Book</h1></body></html>"),
    "/contact": ("text/html", """<html><body><h1>Contact</h1><p>Call (954) 555-0199 or email
<a href="mailto:frontdesk@brightsmile.test">frontdesk@brightsmile.test</a></p>
<form action="/send" method="post"><input name="name"><input type="email" name="email"><textarea name="message"></textarea></form></body></html>"""),
    "/robots.txt": ("text/plain", "User-agent: *\nDisallow: /private\n"),
    "/sitemap.xml": ("application/xml", "<?xml version='1.0'?><urlset><url><loc>/</loc></url></urlset>"),
    "/logo.png": ("image/png", "PNG"),
    "/parked/": ("text/html", "<html><title>brightsmile.test</title><body>This domain is for sale! Buy this domain.</body></html>"),
}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _serve(self, body=True):
        if self.path == "/redirect-to-file":
            self.send_response(302)
            self.send_header("Location", "file:///etc/passwd")
            self.end_headers()
            return
        page = SITE_PAGES.get(self.path)
        if page is None:
            self.send_response(404)
            self.end_headers()
            return
        ctype, content = page
        data = content.encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if body:
            self.wfile.write(data)

    def do_GET(self):
        self._serve(True)

    def do_HEAD(self):
        self._serve(False)


@pytest.fixture(scope="session")
def site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
