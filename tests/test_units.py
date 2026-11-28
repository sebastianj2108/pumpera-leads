"""Unit tests: geo, SSRF guard, HTML analysis, scoring, exports."""
import pytest

from app.services import html_analysis, safe_http
from app.services.export import to_csv
from app.services.geo import bounding_box, haversine_miles
from app.services.scoring import opportunity, priority_for, website_score
from app.settings_store import DEFAULTS


# ------------------------------------------------------------------ geo --
def test_haversine_known_distance():
    # Weston, FL → Miami, FL city centers: roughly 22–24 miles straight-line
    d = haversine_miles(26.1004, -80.3998, 25.7617, -80.1918)
    assert 22 < d < 27
    assert haversine_miles(26.1, -80.4, 26.1, -80.4) == 0


def test_bounding_box_contains_circle():
    box = bounding_box(26.1, -80.4, 10)
    assert box["low"]["latitude"] < 26.1 < box["high"]["latitude"]
    # a point 9.9 miles due north is inside the box
    assert box["high"]["latitude"] > 26.1 + 9.9 / 69.0


# ----------------------------------------------------------------- SSRF --
@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com/", "gopher://x", "http://localhost/", "http://127.0.0.1/",
    "http://10.0.0.5/", "http://192.168.1.1/", "http://169.254.169.254/latest/meta-data/", "http://[::1]/",
    "http://metadata.google.internal/", "http://user:pass@example.com/", "http://2130706433/", "http://0x7f000001/",
    "http://printer.local/", "http://100.64.0.1/",
])
def test_ssrf_blocks_unsafe_urls(url):
    safe_http.set_allow_private(False)
    with pytest.raises((safe_http.BlockedURL, safe_http.DNSError)):
        safe_http.validate_url(url)


def test_ssrf_blocks_nonstandard_port():
    safe_http.set_allow_private(False)
    with pytest.raises(safe_http.BlockedURL):
        safe_http.validate_url("http://93.184.215.14:8080/")


@pytest.mark.parametrize("ip,public", [("8.8.8.8", True), ("127.0.0.1", False), ("10.1.2.3", False), ("172.16.0.1", False),
                                       ("169.254.169.254", False), ("::ffff:127.0.0.1", False), ("fd00::1", False), ("0.0.0.0", False)])
def test_ip_classification(ip, public):
    assert safe_http.ip_is_public(ip) is public


def test_socket_level_guard_blocks_private_peer(site):
    """Even if URL validation were bypassed (e.g. DNS rebinding), the connection layer refuses private peers."""
    safe_http.set_allow_private(False)
    s = safe_http.make_session("test")
    with pytest.raises(Exception) as exc:
        s.get(site + "/", timeout=2)          # direct session call skips validate_url
    assert "not a public internet address" in str(exc.value)


def test_fetch_reports_blocked_kind():
    safe_http.set_allow_private(False)
    res = safe_http.fetch(safe_http.make_session("t"), "http://127.0.0.1/")
    assert res.error_kind == "blocked" and not res.ok


# -------------------------------------------------------- HTML analysis --
GOOD_HTML = """<!doctype html><html lang="en"><head><title>Sunrise Roofing | Weston FL Roofers</title>
<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="description" content="Roof repair">
<link rel="canonical" href="https://sunrise.example/"><meta name="generator" content="WordPress 6.5">
<script type="application/ld+json">{"@context":"https://schema.org","@type":"RoofingContractor","name":"Sunrise"}</script>
<link rel="stylesheet" href="/wp-content/themes/x/style.css"></head>
<body><header><nav><a href="/services">Services</a><a href="/contact-us">Contact</a></nav></header><main>
<h1>Roof repair in Weston</h1><h2>Our services</h2><p>Proudly serving Weston, Davie and Plantation.</p>
<a class="btn" href="/quote">Get a Free Quote</a><a href="tel:+19545550142">(954) 555-0142</a>
<img src="/a.jpg" alt="Roof"><img src="/b.jpg">
<a href="https://www.facebook.com/sunriseroof">Facebook</a><a href="mailto:info@sunrise.example">Email us</a>
<p>We repair roofs. """ + ("word " * 200) + """</p></main><footer>© 2019 Sunrise Roofing</footer></body></html>"""


def test_analyze_detects_conversion_and_seo_signals():
    s = html_analysis.analyze(GOOD_HTML, "https://sunrise.example/")
    assert s["viewport_responsive"] and s["h1_count"] == 1 and s["canonical"]
    assert "RoofingContractor" in s["schema_types"] and s["local_business_schema"]
    assert s["tel_links"] and s["ctas"] and s["contact_link"].endswith("/contact-us")
    assert s["emails"] == ["info@sunrise.example"]
    assert s["social_links"][0]["network"] == "Facebook"
    assert s["img_missing_alt"] == 1 and s["img_count"] == 2
    assert s["copyright_year"] == 2019 and s["copyright_outdated"]
    assert s["service_area_language"] and s["quote_language"]


def test_technology_detection_reports_evidence():
    tech = html_analysis.detect_technology(GOOD_HTML, {"server": "nginx"}, "WordPress 6.5")
    wp = next(t for t in tech if t["name"] == "WordPress")
    assert wp["confidence"] == "high" and wp["evidence"]
    unknown = html_analysis.detect_technology("<html><body>hi</body></html>", {}, None)
    assert unknown[0]["confidence"] == "low"


@pytest.mark.parametrize("html,expected", [
    ("<html><title>example.com is for sale</title><body>This domain is for sale. Buy this domain today.</body></html>", "parked_or_expired"),
    ("<html><body><h1>Coming soon</h1><p>Our new website is under construction.</p></body></html>", "under_construction"),
    ("<html><head><title>Welcome to nginx!</title></head><body>Welcome to nginx!</body></html>", "under_construction"),
    (GOOD_HTML, None),
])
def test_classify_content(html, expected):
    assert html_analysis.classify_content(html)[0] == expected


def test_email_filter_drops_junk():
    out = html_analysis.filter_emails({"logo@2x.png", "user@example.com", "hi@biz.com", "a@sentry.wixpress.com"}, "biz.com")
    assert out == ["hi@biz.com"]


# --------------------------------------------------------------- scoring --
def _f(cat, result, possible, earned=None):
    return {"category": cat, "result": result, "points_possible": possible,
            "points_earned": (possible if result == "pass" else 0) if earned is None else earned}


def test_website_score_ignores_unknown_checks():
    w = DEFAULTS["website_weights"]
    base = [_f("technical", "pass", 5), _f("technical", "fail", 5), _f("conversion", "pass", 4)]
    with_unknown = base + [_f("technical", "unknown", 10), _f("mobile", "unknown", 8)]
    a, b = website_score(base, w), website_score(with_unknown, w)
    assert a["score"] == b["score"]                       # unknown never lowers the score
    assert b["completeness"] < a["completeness"] or a["completeness"] < 100
    assert b["categories"]["mobile"]["ratio"] is None


def test_website_score_manual_design_override():
    w = DEFAULTS["website_weights"]
    f = [_f("design_ux", "pass", 4), _f("technical", "pass", 5)]
    r = website_score(f, w, design_override=5)
    assert r["categories"]["design_ux"]["points"] == 5.0


BASE_LEAD = {"category": "roofing", "rating": 4.8, "reviews": 132, "business_status": "OPERATIONAL", "phone": "(954) 555-0142",
             "distance_miles": 3.2, "name": "Sunrise", "city": "Weston", "social_links": []}


def test_opportunity_no_website_strong_business_is_priority_a():
    lead = dict(BASE_LEAD, website_status="no_website_found", website_confidence="high")
    r = opportunity(lead, DEFAULTS["opportunity_weights"], DEFAULTS["industry_fit"])
    assert r["score"] >= 85 and r["priority"] == "A"
    assert all(p["reasons"] for p in r["parts"])


def test_opportunity_excellent_website_is_low_priority():
    lead = dict(BASE_LEAD, website_status="website_available", website_confidence="high", website_score=92, website_completeness=80)
    r = opportunity(lead, DEFAULTS["opportunity_weights"], DEFAULTS["industry_fit"])
    assert r["priority"] == "D" and r["notes"]


def test_opportunity_low_confidence_no_website_scores_lower_than_verified():
    w, fit = DEFAULTS["opportunity_weights"], DEFAULTS["industry_fit"]
    low = opportunity(dict(BASE_LEAD, website_status="no_website_found", website_confidence="low"), w, fit)
    high = opportunity(dict(BASE_LEAD, website_status="no_website_found", website_confidence="high"), w, fit)
    assert low["score"] < high["score"]


def test_priority_bands():
    assert [priority_for(s) for s in (100, 85, 84, 70, 69, 50, 49, 0)] == ["A", "A", "B", "B", "C", "C", "D", "D"]


# ---------------------------------------------------------------- export --
def test_csv_export_excludes_provider_fields_and_neutralizes_formulas():
    rows = [{"id": 1, "place_id": "p1", "name": "Secret Google Name", "phone": "555", "category": "roofing",
             "website_url": "=HYPERLINK(\"http://evil\")", "website_status": "website_available", "stage": "new"}]
    out = to_csv(rows, include_provider=False)
    assert "Secret Google Name" not in out and "Name (Google)" not in out
    assert "'=HYPERLINK" in out
    assert "Secret Google Name" in to_csv(rows, include_provider=True)
