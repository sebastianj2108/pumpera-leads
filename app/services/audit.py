"""Website verification and automated audit (public pages only).

* Respects robots.txt (RFC 9309 semantics) for our user agent.
* Never submits forms, never logs in, never bypasses CAPTCHAs or blocks.
* Polite: small crawl, short delay between requests, size/time limits.
* All network access goes through the SSRF-hardened client.
"""
from __future__ import annotations

import json
import time
from urllib.parse import urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import requests

from ..settings_store import get_setting
from . import html_analysis, usage
from .leads import domain_of, get_lead, record_source, social_network
from .safe_http import fetch, make_session
from .scoring import recompute_business, website_score

POLITE_DELAY = 0.6  # seconds between requests to the same site


class RetryLater(Exception):
    def __init__(self, message, delay_seconds=3600):
        super().__init__(message)
        self.delay_seconds = delay_seconds


# ------------------------------------------------------------------ robots --
class Robots:
    def __init__(self, session, user_agent: str, origin: str):
        self.ua = user_agent
        self.origin = origin
        self.parser = None
        self.disallow_all = False
        self.exists = None
        self.sitemaps: list[str] = []
        res = fetch(session, origin + "/robots.txt", max_bytes=500_000)
        if res.status == 200 and res.error_kind is None:
            self.exists = True
            rp = RobotFileParser()
            rp.parse(res.text().splitlines())
            self.parser = rp
            self.sitemaps = rp.site_maps() or []
        elif res.status is not None and 400 <= res.status < 500:
            self.exists = False          # RFC 9309: unavailable → crawling allowed
        else:
            # unreachable / 5xx → RFC 9309: assume complete disallow
            self.exists = None
            self.disallow_all = True
        self.fetch_result = res

    def allowed(self, url: str) -> bool:
        if self.disallow_all:
            return False
        if self.parser is None:
            return True
        return self.parser.can_fetch(self.ua, url)


def _origin(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, "", "", ""))


# ---------------------------------------------------------- verification --
def check_website(db, biz_id: int, user_agent: str, attempt: int = 1) -> dict:
    """Classify the business's website status. Raises RetryLater on temporary errors."""
    lead = get_lead(db, biz_id)
    url = (lead or {}).get("website_url")

    def save(status, confidence, note, extra_sql="", extra_args=()):
        db.execute(
            "UPDATE businesses SET website_status = ?, website_confidence = ?, website_note = ?, "
            f"website_checked_at = datetime('now'), updated_at = datetime('now') {extra_sql} WHERE id = ?",
            (status, confidence, note, *extra_args, biz_id))
        recompute_business(db, biz_id)
        return {"status": status, "confidence": confidence, "note": note}

    if not url:
        if lead and lead.get("website_status") == "no_website_found" and lead.get("website_confidence") == "high":
            return {"status": "no_website_found", "confidence": "high", "note": lead.get("website_note")}
        return save("no_website_found", "low",
                    "The Google listing has no website. No other source was checked — confirm manually before relying on this.")

    net = social_network(url)
    if net and net not in ("Google Business Site",):
        socials = lead.get("social_links") or []
        if not any(s.get("url") == url for s in socials):
            socials.append({"network": net, "url": url, "source": "google_places"})
        return save("social_only", "high", f"The listed website is a {net} page.", ", social_links = ?", (json.dumps(socials),))

    session = make_session(user_agent)
    res = fetch(session, url)
    if res.error_kind == "blocked":
        return save("unknown", "low", f"Website URL was not checked: {res.error}")
    if res.error_kind == "dns_permanent":
        return save("parked_or_expired", "medium", "The domain does not resolve (it may be expired or unregistered).")
    if res.error_kind == "tls":
        return save("inaccessible", "medium", "SSL/TLS error — browsers will show visitors a security warning.")
    if res.is_temporary_failure:
        db.execute("UPDATE businesses SET website_fail_count = website_fail_count + 1 WHERE id = ?", (biz_id,))
        if attempt >= 3:
            return save("inaccessible", "medium",
                        f"Website failed to respond on {attempt} attempts over several hours ({res.error_kind or res.status}).")
        save("unknown", "low", f"Temporary error ({res.error_kind or res.status}); will retry automatically.")
        raise RetryLater(f"temporary failure: {res.error_kind or res.status}", delay_seconds=3 * 3600)
    if res.status in (401, 403):
        return save("unknown", "medium", f"The website responded with {res.status} (it may block automated checks). Verify in a browser.")
    if res.status in (404, 410):
        return save("inaccessible", "medium", f"The listed website URL returns {res.status} (page not found).")
    if res.status and res.status >= 400:
        return save("inaccessible", "low", f"The website returned HTTP {res.status}.")
    if res.ok and "html" in res.content_type:
        status, note = html_analysis.classify_content(res.text())
        if status:
            return save(status, "medium", note)
        db.execute("UPDATE businesses SET website_fail_count = 0 WHERE id = ?", (biz_id,))
        return save("website_available", "high", f"Website responded {res.status} at {res.final_url}.")
    if res.ok:
        return save("website_available", "medium", f"Website responded {res.status} with non-HTML content ({res.content_type[:40]}).")
    return save("unknown", "low", res.error or "Could not determine website status.")


# ------------------------------------------------------------------ audit --
def _finding(cat, key, label, result, possible, earned=None, detail=None, kind="objective"):
    if earned is None:
        earned = possible if result == "pass" else 0
    return {"category": cat, "check_key": key, "label": label, "result": result, "detail": detail,
            "points_possible": possible, "points_earned": earned if result != "unknown" else 0, "kind": kind}


def run_pagespeed(db, api_key: str, url: str) -> dict | None:
    if not api_key:
        return None
    usage.check_allowed(db, "pagespeed", 0.0)
    try:
        r = requests.get("https://www.googleapis.com/pagespeedonline/v5/runPagespeed",
                         params={"url": url, "strategy": "mobile", "category": "performance", "key": api_key},
                         timeout=(6, 90))
    except requests.RequestException as exc:
        usage.record(db, "pagespeed", "runPagespeed", 0.0, ok=False, ref=url)
        return {"error": str(exc)[:200]}
    usage.record(db, "pagespeed", "runPagespeed", 0.0, ok=r.status_code == 200, ref=url)
    if r.status_code != 200:
        return {"error": f"PageSpeed HTTP {r.status_code}"}
    data = r.json().get("lighthouseResult", {})
    audits = data.get("audits", {})
    perf = (data.get("categories", {}).get("performance") or {}).get("score")
    return {
        "performance": round(perf * 100) if perf is not None else None,
        "lcp_ms": (audits.get("largest-contentful-paint") or {}).get("numericValue"),
        "cls": (audits.get("cumulative-layout-shift") or {}).get("numericValue"),
    }


def run_audit(db, biz_id: int, user_agent: str, pagespeed_key: str = "", crawl_max_pages: int = 8) -> int:
    """Audit a business website. Returns website_audits.id."""
    lead = get_lead(db, biz_id)
    url = lead.get("website_url") if lead else None
    if not url or lead.get("website_status") not in ("website_available", "unknown"):
        raise ValueError("No accessible website to audit.")
    if "://" not in url:
        url = "https://" + url
    session = make_session(user_agent)
    origin = _origin(url)
    robots = Robots(session, user_agent, origin)

    def store(status, findings=(), http_status=None, ms=None, final_url=None, tech=None, error=None, signals=None):
        weights = get_setting(db, "website_weights")
        result = website_score(list(findings), weights) if findings else {"score": None, "completeness": 0, "categories": {}}
        cur = db.execute(
            "INSERT INTO website_audits (business_id, url, final_url, status, http_status, response_ms, score, completeness, breakdown, technology, error) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (biz_id, url, final_url, status, http_status, ms, result["score"], result["completeness"],
             json.dumps({"categories": result["categories"], "signals": signals or {}}), json.dumps(tech or []), error))
        audit_id = cur.lastrowid
        for f in findings:
            db.execute("INSERT INTO audit_findings (audit_id, category, check_key, label, result, detail, points_possible, points_earned, kind) "
                       "VALUES (?,?,?,?,?,?,?,?,?)",
                       (audit_id, f["category"], f["check_key"], f["label"], f["result"], f.get("detail"),
                        f["points_possible"], f["points_earned"], f.get("kind", "objective")))
        if status == "done":
            db.execute("UPDATE businesses SET website_score = ?, website_completeness = ?, last_verified_at = datetime('now') WHERE id = ?",
                       (result["score"], result["completeness"], biz_id))
        recompute_business(db, biz_id)
        return audit_id

    if not robots.allowed(url):
        why = "robots.txt could not be retrieved (treated as disallow)" if robots.disallow_all else "robots.txt disallows our crawler"
        return store("blocked_by_robots", error=f"Audit skipped: {why}. No penalty applied.")

    res = fetch(session, url)
    if not res.ok or "html" not in res.content_type:
        if res.is_temporary_failure:
            raise RetryLater(f"Homepage temporarily unavailable ({res.error_kind or res.status})", 1800)
        return store("failed", http_status=res.status, error=res.error or f"HTTP {res.status}")
    html = res.text()
    final_url = res.final_url or url
    sig = html_analysis.analyze(html, final_url)
    tech = html_analysis.detect_technology(html, res.headers, sig.get("generator"))
    is_https = final_url.startswith("https://")

    # http → https redirect
    redirect_check = None
    host = urlsplit(final_url).hostname
    if is_https and host:
        time.sleep(POLITE_DELAY)
        r_http = fetch(session, f"http://{host}/", method="HEAD")
        if r_http.error_kind is None:
            redirect_check = bool(r_http.final_url and r_http.final_url.startswith("https://"))

    # contact page
    contact_sig = None
    if sig["contact_link"] and robots.allowed(sig["contact_link"]):
        time.sleep(POLITE_DELAY)
        cr = fetch(session, sig["contact_link"])
        if cr.ok and "html" in cr.content_type:
            contact_sig = html_analysis.analyze(cr.text(), cr.final_url or sig["contact_link"])

    # limited crawl: internal links
    checked, broken, unknown_links = 0, [], 0
    for link in [l for l in sig["internal_links"] if l.rstrip("/") not in (final_url.rstrip("/"), (sig["contact_link"] or "").rstrip("/"))][:crawl_max_pages]:
        if not robots.allowed(link):
            continue
        time.sleep(POLITE_DELAY)
        lr = fetch(session, link, method="HEAD")
        if lr.status in (405, 501) or lr.error_kind:
            unknown_links += 1
            continue
        checked += 1
        if lr.status in (404, 410) or (lr.status and lr.status >= 500):
            broken.append(f"{link} ({lr.status})")

    # images
    img_checked, img_broken = 0, []
    for src in sig["img_srcs"][:6]:
        if domain_of(src) != domain_of(final_url) or not robots.allowed(src):
            continue
        time.sleep(POLITE_DELAY / 2)
        ir = fetch(session, src, method="HEAD")
        if ir.error_kind or ir.status in (405, 501):
            continue
        img_checked += 1
        if ir.status in (404, 410):
            img_broken.append(src)

    # sitemap
    sitemap_found = None
    for sm in (robots.sitemaps[:1] or [origin + "/sitemap.xml", origin + "/sitemap_index.xml"]):
        if not robots.allowed(sm):
            continue
        time.sleep(POLITE_DELAY / 2)
        smr = fetch(session, sm, max_bytes=300_000)
        if smr.ok and ("<urlset" in smr.text()[:5000] or "<sitemapindex" in smr.text()[:5000]):
            sitemap_found = True
            break
        sitemap_found = False if smr.status else sitemap_found

    psi = run_pagespeed(db, pagespeed_key, final_url) if pagespeed_key else None

    # merge contact page signals
    emails = list(dict.fromkeys(sig["emails"] + (contact_sig["emails"] if contact_sig else [])))
    contact_form = sig["contact_form"] or bool(contact_sig and contact_sig["contact_form"])
    tel = sig["tel_links"] or (contact_sig["tel_links"] if contact_sig else [])
    phones = sig["phones_in_text"] or (contact_sig["phones_in_text"] if contact_sig else [])
    booking = sorted(set(sig["booking_widgets"]) | set(contact_sig["booking_widgets"] if contact_sig else []))
    socials = {s["network"]: s["url"] for s in sig["social_links"] + (contact_sig["social_links"] if contact_sig else [])}

    F = []
    # Design & UX (objective indicators; subjective review needs AI/manual)
    F.append(_finding("design_ux", "nav", "Navigation menu detected", "pass" if sig["has_nav"] else "fail", 4, kind="indicator"))
    F.append(_finding("design_ux", "structure", "Modern page structure (header/nav/main/footer)",
                      "pass" if sig["semantic_landmarks"] >= 2 else "fail", 3, kind="indicator",
                      detail=f"{sig['semantic_landmarks']} landmark elements"))
    legacy = sig["legacy_tags"] + (["Flash"] if sig["flash"] else [])
    F.append(_finding("design_ux", "legacy", "No obsolete markup (font/marquee/frames/Flash)",
                      "fail" if legacy else "pass", 5, kind="indicator", detail=", ".join(legacy) or None))
    F.append(_finding("design_ux", "table_layout", "No table-based page layout", "fail" if sig["table_layout"] else "pass", 3, kind="indicator"))
    if sig["copyright_year"]:
        F.append(_finding("design_ux", "copyright", "Copyright year looks current",
                          "fail" if sig["copyright_outdated"] else "pass", 3, kind="indicator", detail=f"© {sig['copyright_year']}"))
    else:
        F.append(_finding("design_ux", "copyright", "Copyright year looks current", "unknown", 3, kind="indicator", detail="No copyright year found"))
    F.append(_finding("design_ux", "content", "Enough content to explain the business (150+ words)",
                      "pass" if sig["word_count"] >= 150 else "fail", 3, detail=f"{sig['word_count']} words"))
    F.append(_finding("design_ux", "visual_review", "Visual design review", "unknown", 4, kind="ai_opinion",
                      detail="Requires screenshot + AI or manual review (Phase 2). Not counted."))

    # Mobile
    F.append(_finding("mobile", "viewport", "Mobile viewport meta tag", "pass" if sig["viewport_responsive"] else "fail", 8,
                      detail=sig["viewport"] or "missing"))
    if sig["viewport"]:
        fixed = "width=" in sig["viewport"].replace(" ", "") and not sig["viewport_responsive"]
        F.append(_finding("mobile", "fixed_width", "Viewport not locked to a fixed width", "fail" if fixed else "pass", 4))
    else:
        F.append(_finding("mobile", "fixed_width", "Viewport not locked to a fixed width", "unknown", 4))
    if psi and psi.get("performance") is not None:
        p = psi["performance"]
        F.append(_finding("mobile", "psi_mobile", "Mobile performance (PageSpeed)", "pass" if p >= 50 else "fail", 8,
                          earned=round(8 * p / 100, 1), detail=f"{p}/100"))
    else:
        F.append(_finding("mobile", "psi_mobile", "Mobile performance (PageSpeed)", "unknown", 8,
                          detail=(psi or {}).get("error") or "PageSpeed API key not configured"))
    F.append(_finding("mobile", "overflow", "No horizontal overflow on mobile", "unknown", 4,
                      detail="Needs browser rendering (Phase 2)."))

    # Technical
    F.append(_finding("technical", "http_ok", "Homepage loads (HTTP 2xx)", "pass", 5, detail=f"HTTP {res.status}"))
    F.append(_finding("technical", "https", "Served over HTTPS", "pass" if is_https else "fail", 4))
    if redirect_check is None:
        F.append(_finding("technical", "https_redirect", "HTTP redirects to HTTPS", "unknown" if is_https else "fail", 2))
    else:
        F.append(_finding("technical", "https_redirect", "HTTP redirects to HTTPS", "pass" if redirect_check else "fail", 2))
    ms = res.elapsed_ms or 0
    F.append(_finding("technical", "response_time", "Server response + HTML download time",
                      "pass" if ms < 3000 else "fail", 4, earned=4 if ms < 1500 else 2 if ms < 3000 else 0,
                      detail=f"{ms} ms (single sample from our server; indicative only)"))
    size_kb = len(res.body) // 1024
    F.append(_finding("technical", "html_weight", "HTML size reasonable (< 1.5 MB)", "pass" if size_kb < 1536 else "fail", 2, detail=f"{size_kb} KB"))
    if checked:
        ratio = 1 - len(broken) / checked
        F.append(_finding("technical", "broken_links", f"No broken internal links ({checked} checked)", "pass" if not broken else "fail", 3,
                          earned=round(3 * ratio, 1), detail="; ".join(broken[:5]) or None))
    else:
        F.append(_finding("technical", "broken_links", "No broken internal links", "unknown", 3,
                          detail="No internal links could be checked"))
    if img_checked:
        F.append(_finding("technical", "broken_images", f"No broken images ({img_checked} checked)", "pass" if not img_broken else "fail", 2,
                          detail="; ".join(img_broken[:3]) or None))
    else:
        F.append(_finding("technical", "broken_images", "No broken images", "unknown", 2))
    if psi and psi.get("lcp_ms") is not None:
        good = psi["lcp_ms"] <= 2500 and (psi.get("cls") or 0) <= 0.1
        F.append(_finding("technical", "cwv", "Core Web Vitals (lab: LCP ≤ 2.5s, CLS ≤ 0.1)", "pass" if good else "fail", 3,
                          detail=f"LCP {round(psi['lcp_ms'])} ms, CLS {round(psi.get('cls') or 0, 3)}"))
    else:
        F.append(_finding("technical", "cwv", "Core Web Vitals", "unknown", 3, detail="Requires PageSpeed API key"))

    # Conversion
    F.append(_finding("conversion", "phone_visible", "Phone number visible on site", "pass" if phones or tel else "fail", 3))
    F.append(_finding("conversion", "click_to_call", "Click-to-call (tel:) link", "pass" if tel else "fail", 3))
    F.append(_finding("conversion", "cta", "Clear call to action", "pass" if sig["ctas"] else "fail", 4,
                      detail=", ".join(sig["ctas"][:4]) or None))
    F.append(_finding("conversion", "contact_page", "Contact page", "pass" if sig["contact_link"] else "fail", 3))
    F.append(_finding("conversion", "contact_form", "Contact form present (detected, not submitted)", "pass" if contact_form else "fail", 4))
    qb = sig["quote_language"] or bool(booking)
    F.append(_finding("conversion", "quote_booking", "Quote request or online booking", "pass" if qb else "fail", 3,
                      detail=", ".join(booking) or ("Quote language found" if sig["quote_language"] else None)))
    F.append(_finding("conversion", "services", "Services clearly described", "pass" if sig["services_language"] and sig["word_count"] >= 150 else "fail", 2, kind="indicator"))
    F.append(_finding("conversion", "service_area", "Service area information", "pass" if sig["service_area_language"] else "fail", 2, kind="indicator"))
    F.append(_finding("conversion", "contact_info", "Email or contact details visible", "pass" if emails or phones or tel else "fail", 1))

    # SEO & accessibility
    t = sig["title"] or ""
    F.append(_finding("seo_a11y", "title", "Page title (10–70 characters)", "pass" if 10 <= len(t) <= 70 else "fail", 2, detail=t or "missing"))
    F.append(_finding("seo_a11y", "meta_description", "Meta description", "pass" if sig["meta_description"] else "fail", 2))
    F.append(_finding("seo_a11y", "h1", "Exactly one H1 heading", "pass" if sig["h1_count"] == 1 else "fail", 2, detail=f"{sig['h1_count']} H1"))
    F.append(_finding("seo_a11y", "heading_order", "Heading levels not skipped", "pass" if not sig["heading_levels_skipped"] else "fail", 1)
             if sig["heading_count"] else _finding("seo_a11y", "heading_order", "Heading levels not skipped", "fail", 1, detail="No headings"))
    if sig["img_count"]:
        with_alt = 1 - sig["img_missing_alt"] / sig["img_count"]
        F.append(_finding("seo_a11y", "img_alt", "Images have alt text (80%+)", "pass" if with_alt >= 0.8 else "fail", 2,
                          detail=f"{sig['img_missing_alt']} of {sig['img_count']} missing alt"))
    else:
        F.append(_finding("seo_a11y", "img_alt", "Images have alt text", "unknown", 2, detail="No images on page"))
    F.append(_finding("seo_a11y", "canonical", "Canonical tag", "pass" if sig["canonical"] else "fail", 1))
    F.append(_finding("seo_a11y", "sitemap", "Sitemap available", "unknown" if sitemap_found is None else ("pass" if sitemap_found else "fail"), 1))
    F.append(_finding("seo_a11y", "robots", "robots.txt available", "unknown" if robots.exists is None else ("pass" if robots.exists else "fail"), 1))
    F.append(_finding("seo_a11y", "schema", "Structured data (JSON-LD)", "pass" if sig["schema_types"] else "fail", 2,
                      detail=", ".join(sig["schema_types"][:5]) or None))
    F.append(_finding("seo_a11y", "lang", "Page language declared", "pass" if sig["lang"] else "fail", 1))
    local = sig["local_business_schema"] or sig["service_area_language"]
    F.append(_finding("seo_a11y", "local_seo", "Local SEO indicators (LocalBusiness schema or service area)", "pass" if local else "fail", 1, kind="indicator"))

    signals = {k: sig[k] for k in ("title", "meta_description", "h1_text", "ctas", "booking_widgets", "schema_types",
                                    "word_count", "copyright_year", "contact_link")}
    signals.update({"emails": emails, "phones_in_text": phones[:3], "tel_links": tel[:3], "psi": psi,
                    "redirects": res.redirects, "crawl_checked": checked, "crawl_unverifiable": unknown_links})
    audit_id = store("done", F, res.status, ms, final_url, tech, signals=signals)

    # independently collected contact data from the official website
    if emails and not lead.get("email"):
        db.execute("UPDATE businesses SET email = ?, email_source = ? WHERE id = ?", (emails[0], f"official_website:{final_url}", biz_id))
        record_source(db, biz_id, "email", emails[0], "official_website", "verified", final_url)
    if socials:
        existing = {s["url"]: s for s in (lead.get("social_links") or [])}
        for net, u in socials.items():
            existing.setdefault(u, {"network": net, "url": u, "source": "official_website"})
        db.execute("UPDATE businesses SET social_links = ? WHERE id = ?", (json.dumps(list(existing.values())), biz_id))
    recompute_business(db, biz_id)
    return audit_id
