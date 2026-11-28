"""Pure HTML analysis — no network. Everything here operates on fetched public HTML
and treats it strictly as data (never as instructions)."""
from __future__ import annotations

import datetime as dt
import json
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from .leads import SOCIAL_DOMAINS, domain_of, social_network

PHONE_RE = re.compile(r"(?:\+?1[\s.\-]?)?\(?\b([2-9]\d{2})\)?[\s.\-]?([2-9]\d{2})[\s.\-]?(\d{4})\b")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,24}\b")
CTA_RE = re.compile(
    r"\b(get (a |your )?(free )?(quote|estimate)|request (a )?(quote|estimate|service|appointment)|free (quote|estimate)|"
    r"book( now| online| an appointment| a call)?|schedule( now| service| an appointment| online)?|call (now|us|today)|"
    r"contact us|get started|make (a|an) (reservation|appointment)|order online|reserve)\b", re.I)
QUOTE_RE = re.compile(r"\b(free (quote|estimate)s?|get a quote|request a quote|request an estimate|instant quote)\b", re.I)
SERVICE_AREA_RE = re.compile(r"\b(service areas?|areas we serve|serving|proudly serving|we serve)\b", re.I)
SERVICES_RE = re.compile(r"\b(our services|services|what we do|we offer)\b", re.I)
BOOKING_WIDGETS = {
    "calendly.com": "Calendly", "acuityscheduling.com": "Acuity", "squareup.com/appointments": "Square Appointments",
    "square.site": "Square", "booksy.com": "Booksy", "vagaro.com": "Vagaro", "housecallpro.com": "Housecall Pro",
    "getjobber.com": "Jobber", "jobber.com": "Jobber", "setmore.com": "Setmore", "schedulicity.com": "Schedulicity",
    "mindbodyonline.com": "Mindbody", "opentable.com": "OpenTable", "resy.com": "Resy", "toasttab.com": "Toast",
    "glossgenius.com": "GlossGenius", "fresha.com": "Fresha", "zocdoc.com": "Zocdoc", "servicetitan.com": "ServiceTitan",
}
IGNORED_EMAIL_DOMAINS = {"example.com", "domain.com", "email.com", "yourdomain.com", "sentry.io", "wixpress.com",
                         "sentry-next.wixpress.com", "godaddy.com", "squarespace.com", "test.com"}
PARKED_MARKERS = ["this domain is for sale", "buy this domain", "domain may be for sale", "this domain has expired",
                  "parked free", "sedoparking", "hugedomains", "dan.com", "domain parking", "parkingcrew",
                  "bodis.com", "is available for purchase", "this domain name is available", "afternic"]
CONSTRUCTION_MARKERS = ["under construction", "coming soon", "launching soon", "site is being built",
                        "website is under maintenance", "check back soon"]
DEFAULT_PAGE_MARKERS = ["welcome to nginx", "apache2 ubuntu default page", "it works!", "index of /",
                        "default web site page", "future home of something quite cool", "cpanel"]


def _visible_text(soup: BeautifulSoup) -> str:
    for t in soup(["script", "style", "noscript", "template", "svg"]):
        t.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ")).strip()


def classify_content(html: str) -> tuple[str | None, str | None]:
    """Detect parked domains / under-construction / default server pages.
    Returns (status, note) or (None, None) when it looks like a real site."""
    soup = BeautifulSoup(html or "", "lxml")
    text = _visible_text(soup).lower()
    title = (soup.title.get_text(" ").strip().lower() if soup.title else "")
    words = len(text.split())
    for m in PARKED_MARKERS:
        if m in text or m in title or m in (html or "").lower()[:20000] and m in ("sedoparking", "parkingcrew", "bodis.com"):
            return "parked_or_expired", f"Page contains a domain-parking/for-sale marker (\"{m}\")."
    for m in DEFAULT_PAGE_MARKERS:
        if m in title or (m in text and words < 120):
            return "under_construction", f"Default server/hosting page detected (\"{m}\")."
    if words < 150:
        for m in CONSTRUCTION_MARKERS:
            if m in text or m in title:
                return "under_construction", f"Short page containing \"{m}\"."
    return None, None


def analyze(html: str, base_url: str) -> dict:
    soup = BeautifulSoup(html or "", "lxml")
    site_domain = domain_of(base_url)
    s: dict = {}
    s["title"] = soup.title.get_text(" ").strip()[:300] if soup.title else None
    md = soup.find("meta", attrs={"name": re.compile("^description$", re.I)})
    s["meta_description"] = (md.get("content") or "").strip()[:500] if md else None
    html_tag = soup.find("html")
    s["lang"] = html_tag.get("lang") if html_tag else None
    vp = soup.find("meta", attrs={"name": re.compile("^viewport$", re.I)})
    s["viewport"] = (vp.get("content") or "") if vp else None
    s["viewport_responsive"] = bool(s["viewport"] and "device-width" in s["viewport"].replace(" ", ""))
    can = soup.find("link", rel=lambda v: v and "canonical" in (v if isinstance(v, list) else [v]))
    s["canonical"] = can.get("href") if can else None
    gen = soup.find("meta", attrs={"name": re.compile("^generator$", re.I)})
    s["generator"] = gen.get("content") if gen else None

    headings = [(int(h.name[1]), h.get_text(" ").strip()[:120]) for h in soup.find_all(re.compile("^h[1-6]$"))]
    s["h1_count"] = sum(1 for lvl, _ in headings if lvl == 1)
    s["h1_text"] = next((t for lvl, t in headings if lvl == 1), None)
    skipped = any(b - a > 1 for (a, _), (b, _) in zip(headings, headings[1:]))
    s["heading_levels_skipped"] = skipped
    s["heading_count"] = len(headings)

    imgs = soup.find_all("img")
    s["img_count"] = len(imgs)
    s["img_missing_alt"] = sum(1 for i in imgs if i.get("alt") is None)
    s["img_srcs"] = [urljoin(base_url, i.get("src")) for i in imgs if i.get("src") and not i.get("src").startswith("data:")][:20]

    # structured data
    types = []
    for sc in soup.find_all("script", type=re.compile("ld\\+json", re.I)):
        try:
            data = json.loads(sc.string or "")
        except (ValueError, TypeError):
            continue
        for item in (data if isinstance(data, list) else [data]):
            if isinstance(item, dict):
                graph = item.get("@graph") if isinstance(item.get("@graph"), list) else [item]
                for g in graph:
                    if isinstance(g, dict) and g.get("@type"):
                        t = g["@type"]
                        types.extend(t if isinstance(t, list) else [t])
    s["schema_types"] = sorted({str(t) for t in types})
    local_like = {"LocalBusiness", "HomeAndConstructionBusiness", "ProfessionalService", "AutomotiveBusiness",
                  "Restaurant", "Dentist", "HealthAndBeautyBusiness", "Plumber", "Electrician", "RoofingContractor",
                  "HVACBusiness", "GeneralContractor", "MovingCompany", "HairSalon", "BeautySalon", "CafeOrCoffeeShop"}
    s["local_business_schema"] = any(t in local_like for t in s["schema_types"])

    # links
    anchors = soup.find_all("a", href=True)
    internal, socials, tels, mailtos = set(), {}, [], set()
    contact_link = None
    for a in anchors:
        href = a["href"].strip()
        low = href.lower()
        if low.startswith("tel:"):
            tels.append(href[4:])
            continue
        if low.startswith("mailto:"):
            addr = href[7:].split("?")[0].strip()
            if EMAIL_RE.fullmatch(addr):
                mailtos.add(addr.lower())
            continue
        if low.startswith(("javascript:", "#", "data:")):
            continue
        absu = urljoin(base_url, href)
        net = social_network(absu)
        if net and net != "Google Business Site":
            socials.setdefault(net, absu.split("?")[0])
            continue
        d = domain_of(absu)
        if d and site_domain and (d == site_domain or d.endswith("." + site_domain)) and absu.startswith("http"):
            internal.add(absu.split("#")[0])
            text = a.get_text(" ").strip().lower()
            if contact_link is None and ("contact" in low or text.startswith("contact")):
                contact_link = absu
    s["internal_links"] = sorted(internal)[:200]
    s["contact_link"] = contact_link
    s["social_links"] = [{"network": k, "url": v} for k, v in socials.items()]
    s["tel_links"] = tels[:10]

    raw_lower = (html or "").lower()
    s["booking_widgets"] = sorted({name for dom, name in BOOKING_WIDGETS.items() if dom in raw_lower})

    # forms (presence only — never submitted)
    forms = soup.find_all("form")
    contact_forms = 0
    for f in forms:
        fields = f.find_all(["input", "textarea", "select"])
        names = " ".join(((x.get("name") or "") + " " + (x.get("type") or "") + " " + (x.get("id") or "")).lower() for x in fields)
        if f.find("textarea") or "email" in names or "phone" in names or "tel" in names or "message" in names:
            if not ("search" in names and len(fields) <= 2):
                contact_forms += 1
    embedded_form = any(k in raw_lower for k in ("hsforms", "jotform", "typeform", "formstack", "wpforms", "gravityforms",
                                                 "contact-form-7", "wpcf7", "formspree", "jobber", "housecallpro"))
    s["form_count"] = len(forms)
    s["contact_form"] = contact_forms > 0 or embedded_form

    # CTAs
    ctas = []
    for el in soup.find_all(["a", "button"]):
        t = re.sub(r"\s+", " ", el.get_text(" ")).strip()
        if t and len(t) <= 60 and CTA_RE.search(t):
            ctas.append(t)
    s["ctas"] = list(dict.fromkeys(ctas))[:10]

    # outdated-pattern indicators (objective markers, not a design judgement)
    s["legacy_tags"] = sorted({t.name for t in soup.find_all(["font", "marquee", "center", "frameset", "frame", "blink"])})
    s["flash"] = ".swf" in raw_lower
    s["table_layout"] = len(soup.find_all("table")) >= 4 and len(soup.find_all(["section", "header", "nav", "footer", "main"])) == 0
    s["has_nav"] = bool(soup.find("nav") or soup.find(attrs={"class": re.compile("nav|menu", re.I)}) or soup.find(attrs={"id": re.compile("nav|menu", re.I)}))
    s["semantic_landmarks"] = len(soup.find_all(["header", "nav", "main", "footer"]))
    styles = " ".join(st.get_text() for st in soup.find_all("style"))
    s["inline_media_queries"] = "@media" in styles

    text = _visible_text(soup)
    s["word_count"] = len(text.split())
    years = [int(y) for y in re.findall(r"(?:©|&copy;|copyright)\s*(?:\d{4}\s*[-–]\s*)?((?:19|20)\d{2})", text, re.I)]
    s["copyright_year"] = max(years) if years else None
    s["copyright_outdated"] = bool(years) and max(years) <= dt.date.today().year - 2
    phones = ["".join(m.groups()) for m in PHONE_RE.finditer(text)]
    s["phones_in_text"] = list(dict.fromkeys(phones))[:5]
    s["quote_language"] = bool(QUOTE_RE.search(text))
    s["service_area_language"] = bool(SERVICE_AREA_RE.search(text))
    s["services_language"] = bool(SERVICES_RE.search(text))

    emails = set(mailtos)
    for e in EMAIL_RE.findall(text):
        emails.add(e.lower())
    s["emails"] = filter_emails(emails, site_domain)
    return s


def filter_emails(emails, site_domain: str | None) -> list[str]:
    out = []
    for e in emails:
        e = e.strip().lower().rstrip(".")
        dom = e.split("@")[-1]
        if dom in IGNORED_EMAIL_DOMAINS or any(dom.endswith("." + d) for d in IGNORED_EMAIL_DOMAINS):
            continue
        if re.search(r"\.(png|jpe?g|gif|webp|svg|css|js)$", e):
            continue
        if len(e) > 100 or e.startswith(("u003", "x22")):
            continue
        out.append(e)
    # Prefer addresses on the business's own domain
    out.sort(key=lambda e: (0 if site_domain and e.endswith("@" + site_domain) else 1, e))
    return out[:5]


TECH_RULES = [
    ("WordPress", "high", [r"/wp-content/", r"/wp-includes/", r"generator:wordpress"]),
    ("Wix", "high", [r"static\.wixstatic\.com", r"generator:wix", r"header:x-wix-request-id"]),
    ("Squarespace", "high", [r"static1\.squarespace\.com", r"generator:squarespace", r"squarespace-cdn"]),
    ("Shopify", "high", [r"cdn\.shopify\.com", r"shopify\.theme", r"header:x-shopify-stage"]),
    ("Webflow", "high", [r"data-wf-page", r"generator:webflow", r"website-files\.com"]),
    ("Framer", "high", [r"framerusercontent\.com", r"generator:framer"]),
    ("Hostinger Website Builder", "medium", [r"zyrosite\.com", r"zyro\.com", r"generator:hostinger"]),
    ("GoDaddy Website Builder", "medium", [r"img1\.wsimg\.com", r"generator:go daddy", r"generator:godaddy"]),
    ("Weebly", "medium", [r"weebly\.com", r"editmysite\.com"]),
    ("Duda", "medium", [r"irp\.cdn-website\.com", r"dudaone"]),
    ("Joomla", "medium", [r"generator:joomla", r"/media/jui/"]),
    ("Drupal", "medium", [r"generator:drupal", r"/sites/default/files/"]),
    ("Next.js", "medium", [r"__next_data__", r"/_next/static/"]),
]


def detect_technology(html: str, headers: dict, generator: str | None) -> list[dict]:
    hay = (html or "").lower()[:400000]
    if generator:
        hay += f" generator:{generator.lower()}"
    for k, v in (headers or {}).items():
        hay += f" header:{k.lower()}"
    found = []
    for name, conf, patterns in TECH_RULES:
        evidence = [p.replace("\\", "") for p in patterns if re.search(p, hay)]
        if evidence:
            confidence = conf if len(evidence) == 1 else "high"
            found.append({"name": name, "confidence": confidence, "evidence": evidence[:3]})
    if not found:
        found.append({"name": "Not identified (possibly custom HTML or an undetected platform)", "confidence": "low", "evidence": []})
    server = (headers or {}).get("server")
    if server:
        found.append({"name": f"Server: {server[:40]}", "confidence": "info", "evidence": ["Server header"]})
    return found
