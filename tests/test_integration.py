"""Integration tests: Places client + discovery (mocked HTTP), audits against a real local
HTTP server, background jobs, retention, and the CRM web workflow."""
import copy
import json

import pytest

from app.jobs import claim_next, enqueue, run_job, work_once
from app.services import audit as audit_svc
from app.services import discovery, places, safe_http
from app.services.leads import get_lead, purge_expired_provider_data, upsert_from_place
from app.services.places import PlacesClient, PlacesError, normalize_place
from app.services.usage import LimitReached
from app.settings_store import DEFAULTS, get_setting, set_setting
from conftest import SAMPLE_PLACE, token

UA = "PumperaLeadsBot/test"


class FakeResp:
    def __init__(self, status, payload):
        self.status_code, self._p = status, payload
        self.text = json.dumps(payload)

    def json(self):
        return self._p


class FakeSession:
    """Mimics Places API (New) Text Search: two pages for 'roofing', one for 'plumber'."""
    def __init__(self, pages=None, status=200):
        self.calls = []
        self.pages = pages
        self.status = status

    def request(self, method, url, json=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "json": json, "headers": headers})
        if self.status != 200:
            return FakeResp(self.status, {"error": {"message": "API key not valid"}})
        if self.pages is not None:
            return FakeResp(200, self.pages.pop(0) if self.pages else {"places": []})
        return FakeResp(200, {"places": [SAMPLE_PLACE]})


# ------------------------------------------------------------- places --
def test_places_client_uses_field_mask_and_records_cost(db):
    fake = FakeSession()
    client = PlacesClient("KEY", db, DEFAULTS["api_costs"], session=fake)
    rect = {"low": {"latitude": 26, "longitude": -80.5}, "high": {"latitude": 26.2, "longitude": -80.3}}
    results, token_ = client.text_search_page("roofing contractor", rect, min_rating=4.2)
    call = fake.calls[0]
    assert call["url"].endswith("/places:searchText")
    assert "places.websiteUri" in call["headers"]["X-Goog-FieldMask"] and "nextPageToken" in call["headers"]["X-Goog-FieldMask"]
    assert call["json"]["locationRestriction"]["rectangle"] == rect and call["json"]["minRating"] == 4.0
    assert results[0]["name"] == "Sunrise Roofing LLC" and results[0]["city"] == "Weston" and results[0]["state"] == "FL"
    row = db.execute("SELECT * FROM api_usage").fetchone()
    assert row["sku"] == "places_text_search_enterprise" and row["est_cost"] == pytest.approx(0.035)


def test_places_client_auth_error_is_explained(db):
    client = PlacesClient("BAD", db, DEFAULTS["api_costs"], session=FakeSession(status=403))
    with pytest.raises(PlacesError) as e:
        client.text_search_page("x", {"low": {}, "high": {}})
    assert "Places API (New)" in str(e.value)
    assert db.execute("SELECT est_cost FROM api_usage").fetchone()[0] == 0   # failed calls are not costed


def test_daily_limit_stops_requests(db):
    lim = get_setting(db, "limits")
    lim["max_daily_api_requests"] = 0
    set_setting(db, "limits", lim)
    fake = FakeSession()
    with pytest.raises(LimitReached):
        PlacesClient("KEY", db, DEFAULTS["api_costs"], session=fake).text_search_page("x", {"low": {}, "high": {}})
    assert fake.calls == []                    # nothing was sent


def test_monthly_budget_stops_requests(db):
    lim = get_setting(db, "limits")
    lim["monthly_budget_usd"] = 0.01
    set_setting(db, "limits", lim)
    with pytest.raises(LimitReached):
        PlacesClient("KEY", db, DEFAULTS["api_costs"], session=FakeSession()).text_search_page("x", {"low": {}, "high": {}})


def test_missing_key_is_reported(db):
    with pytest.raises(PlacesError):
        PlacesClient("", db, DEFAULTS["api_costs"])


# ---------------------------------------------------------- discovery --
def _place(pid, name, lat=26.11, lng=-80.39, website=None, rating=4.5, reviews=40, status="OPERATIONAL"):
    p = copy.deepcopy(SAMPLE_PLACE)
    p.update({"id": pid, "displayName": {"text": name}, "location": {"latitude": lat, "longitude": lng},
              "rating": rating, "userRatingCount": reviews, "businessStatus": status})
    if website:
        p["websiteUri"] = website
    return p


def test_search_job_paginates_filters_dedupes_and_enqueues(db, monkeypatch):
    pages = [
        {"places": [_place("A", "Alpha Roofing"), _place("B", "Beta Roofing", website="https://beta.example")], "nextPageToken": "t2"},
        {"places": [_place("C", "Far Away Roofing", lat=27.5, lng=-80.39),           # outside radius
                    _place("D", "Closed Roofing", status="CLOSED_PERMANENTLY"),
                    _place("E", "Low Reviews", reviews=2)]},
        {"places": [_place("A", "Alpha Roofing"), _place("F", "Fix-It Plumbing")]},  # second query: A is a duplicate
    ]
    fake = FakeSession(pages=pages)
    monkeypatch.setattr(places.requests, "Session", lambda: fake)
    params = {"origin_mode": "home", "radius_miles": 10, "categories": ["roofing", "plumbing"], "custom_categories": [],
              "keywords": [], "min_rating": None, "min_reviews": 5, "max_results": 50, "website_filter": "any", "status_filter": "operational"}
    sj = db.execute("INSERT INTO search_jobs (user_id, params) VALUES (1, ?)", (json.dumps(params),)).lastrowid
    queued = []
    discovery.run_search_job(db, sj, "KEY", lambda t, p, dedupe_key=None, delay_seconds=0: queued.append((t, p)))
    job = db.execute("SELECT * FROM search_jobs WHERE id = ?", (sj,)).fetchone()
    assert job["status"] == "done", job["message"]
    assert "do not include every business" in job["message"]
    assert job["requests_made"] == 3 and job["results_kept"] == 3 and job["new_businesses"] == 3
    names = {r["name"] for r in db.execute("SELECT name FROM lead_view")}
    assert names == {"Alpha Roofing", "Beta Roofing", "Fix-It Plumbing"}
    assert fake.calls[1]["json"]["pageToken"] == "t2"
    assert len(queued) == 3 and all(t == "website_check" for t, _ in queued)
    beta = db.execute("SELECT id FROM lead_view WHERE name = 'Beta Roofing'").fetchone()["id"]
    assert any(p["business_id"] == beta and p["audit"] for _, p in queued)   # only businesses with a site get audits
    assert db.execute("SELECT COUNT(*) FROM businesses WHERE opportunity_score IS NOT NULL").fetchone()[0] == 3


def test_search_job_stops_at_budget(db, monkeypatch):
    lim = get_setting(db, "limits")
    lim["max_daily_api_requests"] = 1
    set_setting(db, "limits", lim)
    pages = [{"places": [_place("A", "Alpha")], "nextPageToken": "t"}, {"places": [_place("B", "Beta")]}]
    monkeypatch.setattr(places.requests, "Session", lambda: FakeSession(pages=pages))
    params = {"origin_mode": "home", "radius_miles": 10, "categories": ["roofing"], "custom_categories": [], "keywords": [],
              "min_rating": None, "min_reviews": None, "max_results": 50, "website_filter": "any", "status_filter": "any"}
    sj = db.execute("INSERT INTO search_jobs (user_id, params) VALUES (1, ?)", (json.dumps(params),)).lastrowid
    discovery.run_search_job(db, sj, "KEY", lambda *a, **k: None)
    job = db.execute("SELECT * FROM search_jobs WHERE id = ?", (sj,)).fetchone()
    assert job["status"] == "stopped" and "limit" in job["message"].lower()
    assert job["results_kept"] == 1                       # results already found are kept


def test_validate_search_params():
    p, errors = discovery.validate_search_params({"origin_mode": "coords", "lat": "999", "lng": "0", "categories": []}, DEFAULTS["home_base"])
    assert any("latitude" in e for e in errors) and any("category" in e for e in errors)
    p, errors = discovery.validate_search_params({"origin_mode": "home", "categories": ["roofing", "evil"], "radius_miles": "25"}, DEFAULTS["home_base"])
    assert not errors and p["categories"] == ["roofing"]


# ---------------------------------------------- website check + audit --
@pytest.fixture()
def local_site(site):
    safe_http.set_allow_private(True)       # test-only: allow the local test server
    yield site
    safe_http.set_allow_private(False)


def _biz(db, website=None, pid="P1"):
    p = normalize_place(_place(pid, "Bright Smile Dental", website=website))
    biz_id, _ = upsert_from_place(db, p, "dental", None)
    return biz_id


def test_website_check_and_full_audit(db, local_site):
    biz = _biz(db, website=local_site + "/")
    res = audit_svc.check_website(db, biz, UA)
    assert res["status"] == "website_available" and res["confidence"] == "high"
    audit_id = audit_svc.run_audit(db, biz, UA, crawl_max_pages=5)
    audit = db.execute("SELECT * FROM website_audits WHERE id = ?", (audit_id,)).fetchone()
    assert audit["status"] == "done" and 0 < audit["score"] < 100 and 0 < audit["completeness"] < 100
    f = {r["check_key"]: r for r in db.execute("SELECT * FROM audit_findings WHERE audit_id = ?", (audit_id,))}
    assert f["viewport"]["result"] == "pass"
    assert f["https"]["result"] == "fail"                     # local server is plain HTTP
    assert f["contact_form"]["result"] == "pass"              # found on /contact, not submitted
    assert f["broken_links"]["result"] == "fail" and "/missing-page" in f["broken_links"]["detail"]
    assert f["sitemap"]["result"] == "pass" and f["robots"]["result"] == "pass"
    assert f["psi_mobile"]["result"] == "unknown" and f["psi_mobile"]["points_earned"] == 0
    assert f["visual_review"]["kind"] == "ai_opinion" and f["visual_review"]["result"] == "unknown"
    lead = get_lead(db, biz)
    assert lead["email"] == "frontdesk@brightsmile.test" and lead["email_source"].startswith("official_website")
    assert lead["website_score"] == audit["score"] and lead["opportunity_score"] is not None


def test_audit_respects_robots_disallow(db, local_site, monkeypatch):
    from conftest import SITE_PAGES
    monkeypatch.setitem(SITE_PAGES, "/robots.txt", ("text/plain", "User-agent: *\nDisallow: /\n"))
    biz = _biz(db, website=local_site + "/")
    audit_svc.check_website(db, biz, UA)
    audit_id = audit_svc.run_audit(db, biz, UA)
    a = db.execute("SELECT * FROM website_audits WHERE id = ?", (audit_id,)).fetchone()
    assert a["status"] == "blocked_by_robots" and a["score"] is None
    assert get_lead(db, biz)["website_score"] is None          # no penalty


def test_website_check_classifications(db, local_site):
    parked = _biz(db, website=local_site + "/parked/", pid="P2")
    assert audit_svc.check_website(db, parked, UA)["status"] == "parked_or_expired"
    missing = _biz(db, website=local_site + "/nope", pid="P3")
    assert audit_svc.check_website(db, missing, UA)["status"] == "inaccessible"
    social = _biz(db, website="https://www.instagram.com/brightsmile", pid="P4")
    r = audit_svc.check_website(db, social, UA)
    assert r["status"] == "social_only" and get_lead(db, social)["social_links"][0]["network"] == "Instagram"
    none_ = _biz(db, website=None, pid="P5")
    r = audit_svc.check_website(db, none_, UA)
    assert r["status"] == "no_website_found" and r["confidence"] == "low"     # never assumed with certainty


def test_redirect_to_unsafe_scheme_is_blocked(local_site):
    res = safe_http.fetch(safe_http.make_session(UA), local_site + "/redirect-to-file")
    assert res.error_kind == "blocked"


def test_temporary_failure_retries_then_marks_inaccessible(db, monkeypatch):
    biz = _biz(db, website="https://flaky.example/")
    monkeypatch.setattr(audit_svc, "fetch", lambda *a, **k: safe_http.FetchResult(url="x", error_kind="timeout", error="timed out"))
    with pytest.raises(audit_svc.RetryLater):
        audit_svc.check_website(db, biz, UA, attempt=1)
    assert get_lead(db, biz)["website_status"] == "unknown"    # a single timeout is not "inaccessible"
    assert audit_svc.check_website(db, biz, UA, attempt=3)["status"] == "inaccessible"


# --------------------------------------------------------------- jobs --
def test_job_dedupe_and_retry(db, monkeypatch):
    biz = _biz(db, website="https://flaky.example/")
    assert enqueue(db, "website_check", {"business_id": biz}, dedupe_key=f"website_check:{biz}")
    assert enqueue(db, "website_check", {"business_id": biz}, dedupe_key=f"website_check:{biz}") is None
    monkeypatch.setattr(audit_svc, "fetch", lambda *a, **k: safe_http.FetchResult(url="x", error_kind="timeout"))
    cfg = {"CRAWLER_USER_AGENT": UA}
    job = claim_next(db)
    run_job(db, job, cfg)
    j = db.execute("SELECT * FROM jobs WHERE id = ?", (job["id"],)).fetchone()
    assert j["status"] == "queued" and j["attempts"] == 1 and j["run_after"] > j["created_at"]


def test_unexpected_job_error_backs_off_then_fails(db):
    jid = enqueue(db, "audit", {"business_id": 99999}, max_attempts=2)
    cfg = {"CRAWLER_USER_AGENT": UA}
    run_job(db, claim_next(db), cfg)
    assert db.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()[0] == "queued"
    db.execute("UPDATE jobs SET run_after = datetime('now') WHERE id = ?", (jid,))
    assert work_once(db, cfg)
    assert db.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()[0] == "failed"


# ---------------------------------------------------------- retention --
def test_provider_data_expires_but_crm_survives(db):
    biz = _biz(db)
    db.execute("INSERT INTO sales_activities (business_id, user_id, type, notes) VALUES (?, 1, 'note', 'Owner is Maria')", (biz,))
    assert get_lead(db, biz)["name"] == "Bright Smile Dental"
    db.execute("UPDATE provider_place_cache SET expires_at = datetime('now','-1 minute')")
    lead = get_lead(db, biz)
    assert lead["name"] is None and lead["provider_cache_present"] is False      # expired content is hidden immediately
    assert purge_expired_provider_data(db) == 1
    assert db.execute("SELECT COUNT(*) FROM provider_place_cache").fetchone()[0] == 0
    lead = get_lead(db, biz)
    assert lead["place_id"] == "P1" and "place_id:P1" in lead["maps_url"]
    assert db.execute("SELECT COUNT(*) FROM sales_activities WHERE business_id = ?", (biz,)).fetchone()[0] == 1


# ------------------------------------------------------------- web/CRM --
def test_login_rate_limit_and_csrf(app, csrf):
    c = app.test_client()
    t = csrf(c)
    for _ in range(8):
        assert c.post("/login", data={"email": "joaquin@example.test", "password": "wrong", "_csrf": t}).status_code == 401
    assert c.post("/login", data={"email": "joaquin@example.test", "password": "correct-horse-1", "_csrf": t}).status_code == 429
    c2 = app.test_client()
    assert c2.post("/login", data={"email": "x", "password": "y"}).status_code == 400   # no CSRF token


def test_pages_require_login(app):
    c = app.test_client()
    for url in ("/", "/leads", "/find", "/leads/export.csv", "/settings"):
        r = c.get(url)
        assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_rep_cannot_change_settings(rep_client):
    r = rep_client.post("/settings", data={"section": "retention", "provider_cache_days": "5", "_csrf": token(rep_client)})
    assert r.status_code == 403


def test_find_without_key_shows_configuration_error(admin_client):
    r = admin_client.post("/find", data={"origin_mode": "home", "categories": ["roofing"], "radius_miles": "10", "_csrf": token(admin_client)})
    assert r.status_code == 200 and b"API key is not configured" in r.data


def test_crm_workflow(app, admin_client, rep_client, db):
    biz = _biz(db, website=None)
    t = token(admin_client)
    r = admin_client.get(f"/leads/{biz}")
    assert r.status_code == 200 and b"Bright Smile Dental" in r.data and b"Copy talking points" in r.data

    # log a call → stage moves to contacted, rep auto-assigned
    admin_client.post(f"/leads/{biz}/activity", data={"type": "call", "outcome": "conversation", "notes": "Spoke to front desk", "_csrf": t})
    lead = get_lead(db, biz)
    assert lead["stage"] == "contacted" and lead["assigned_user_id"] == 1 and lead["last_contact_user_id"] == 1

    # another rep tries to log outreach within 14 days → blocked until confirmed
    t2 = token(rep_client)
    rep_client.post(f"/leads/{biz}/activity", data={"type": "call", "_csrf": t2})
    assert db.execute("SELECT COUNT(*) FROM sales_activities WHERE business_id = ? AND type = 'call'", (biz,)).fetchone()[0] == 1
    rep_client.post(f"/leads/{biz}/activity", data={"type": "call", "confirm_duplicate": "1", "_csrf": t2})
    assert db.execute("SELECT COUNT(*) FROM sales_activities WHERE business_id = ? AND type = 'call'", (biz,)).fetchone()[0] == 2

    # follow-up
    admin_client.post(f"/leads/{biz}/followup", data={"due_at": "2030-01-05T10:00", "note": "Send examples", "_csrf": t})
    assert get_lead(db, biz)["next_follow_up"].startswith("2030-01-05")

    # meeting booked outcome → stage meeting_scheduled
    admin_client.post(f"/leads/{biz}/activity", data={"type": "call", "outcome": "meeting_booked", "_csrf": t})
    assert get_lead(db, biz)["stage"] == "meeting_scheduled"

    # closed won → deal values default from package
    admin_client.post(f"/leads/{biz}/stage", data={"stage": "closed_won", "_csrf": t})
    lead = get_lead(db, biz)
    assert lead["stage"] == "closed_won" and lead["deal_value"] == 500 and lead["monthly_value"] == 90
    r = admin_client.get("/")
    assert b"$500" in r.data and b"$90" in r.data

    # do not contact → outreach blocked, phone recorded
    admin_client.post(f"/leads/{biz}/dnc", data={"reason": "Asked us to stop", "_csrf": t})
    before = db.execute("SELECT COUNT(*) FROM sales_activities WHERE type = 'call'").fetchone()[0]
    admin_client.post(f"/leads/{biz}/activity", data={"type": "call", "_csrf": t})
    assert db.execute("SELECT COUNT(*) FROM sales_activities WHERE type = 'call'").fetchone()[0] == before
    assert db.execute("SELECT phone FROM dnc_records").fetchone()["phone"] == "9545550142"

    # the same phone on another (duplicate) record is also blocked
    dup = _biz(db, pid="P-dup")
    admin_client.post(f"/leads/{dup}/activity", data={"type": "call", "_csrf": t})
    assert db.execute("SELECT COUNT(*) FROM sales_activities WHERE business_id = ? AND type='call'", (dup,)).fetchone()[0] == 0


def test_lead_table_filters_sort_bulk_and_export(admin_client, db):
    a = _biz(db, pid="A1")
    b = _biz(db, website="https://b.example", pid="B1")
    db.execute("UPDATE businesses SET opportunity_score = 90, priority = 'A' WHERE id = ?", (a,))
    db.execute("UPDATE businesses SET opportunity_score = 40, priority = 'D' WHERE id = ?", (b,))
    t = token(admin_client)
    r = admin_client.get("/leads?priority=A")
    assert r.data.count(b'name="ids"') == 1
    r = admin_client.get("/leads?sort=score&dir=asc")
    assert r.status_code == 200
    admin_client.post("/leads/bulk", data={"ids": [str(a), str(b)], "action": "assign", "user_id": "2", "_csrf": t})
    assert db.execute("SELECT COUNT(*) FROM businesses WHERE assigned_user_id = 2").fetchone()[0] == 2
    csv_text = admin_client.get("/leads/export.csv").data.decode()
    assert "Bright Smile Dental" not in csv_text and "Google Place ID" in csv_text      # provider fields excluded by default
    admin_client.post("/settings", data={"section": "retention", "provider_cache_days": "30", "include_provider_fields_in_export": "1", "_csrf": t})
    assert "Bright Smile Dental" in admin_client.get("/leads/export.csv").data.decode()
    x = admin_client.get("/leads/export.xlsx")
    assert x.status_code == 200 and x.data[:2] == b"PK"
    admin_client.post("/leads/filters", data={"name": "Hot", "query": "priority=A", "_csrf": t})
    assert b"Hot" in admin_client.get("/leads").data


def test_merge_duplicates(admin_client, db):
    a = _biz(db, pid="M1")
    b = _biz(db, pid="M2")
    db.execute("UPDATE businesses SET email = 'owner@shop.test' WHERE id = ?", (b,))
    db.execute("INSERT INTO sales_activities (business_id, user_id, type, notes) VALUES (?, 1, 'note', 'from b')", (b,))
    t = token(admin_client)
    admin_client.post("/leads/merge", data={"a": a, "b": b, "keep": a, "_csrf": t})
    assert get_lead(db, b)["merged_into_id"] == a
    assert get_lead(db, a)["email"] == "owner@shop.test"
    assert db.execute("SELECT COUNT(*) FROM sales_activities WHERE business_id = ? AND notes = 'from b'", (a,)).fetchone()[0] == 1


def test_next_lead_workflow_skips(admin_client, db):
    a, b = _biz(db, pid="N1"), _biz(db, pid="N2")
    db.execute("UPDATE businesses SET opportunity_score = 95 WHERE id = ?", (a,))
    db.execute("UPDATE businesses SET opportunity_score = 80 WHERE id = ?", (b,))
    r = admin_client.get("/today/next")
    assert r.headers["Location"].startswith(f"/leads/{a}")
    r = admin_client.get(f"/today/next?after={a}")
    assert r.headers["Location"].startswith(f"/leads/{b}")


def test_weights_must_total_100(admin_client):
    t = token(admin_client)
    data = {"section": "weights", "_csrf": t}
    for k, v in DEFAULTS["opportunity_weights"].items():
        data[f"opportunity_weights.{k}"] = v
    for k, v in DEFAULTS["website_weights"].items():
        data[f"website_weights.{k}"] = v
    data["opportunity_weights.website_need"] = 50
    r = admin_client.post("/settings", data=data, follow_redirects=True)
    assert b"must add up to 100" in r.data
