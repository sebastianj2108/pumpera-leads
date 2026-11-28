# Pumpera Leads

Internal lead-generation and sales tool for Pumpera. It finds local businesses through the official Google Places API, checks and audits their websites, scores each lead, and runs a small CRM for two reps (Joaquin and Sebastian, with room for more users).

**Status: Phase 1 (MVP) is complete and tested. Parts of Phase 2 are also done.** See [What's built](#whats-built) for the exact list, including what is **not** built yet.

---

## 1. Quick start (local)

Requirements: Python 3.11+ (tested on 3.13). No Node.js, no database server.

```bash
cd pumpera-leads
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(48))"   # paste into SECRET_KEY in .env
# add GOOGLE_PLACES_API_KEY to .env (see section 3)

python manage.py init-db
python manage.py create-user joaquin@pumpera.com Joaquin --admin
python manage.py create-user sebastian@pumpera.com Sebastian
python manage.py run            # http://127.0.0.1:5000
```

`run` starts the web app and, in the same process, the background worker that runs searches, website checks and audits.

Run the tests:

```bash
python -m pytest -q             # 67 tests
```

---

## 2. Architecture and why

I used a **simpler stack than the suggested Next.js + Supabase**, which the brief allowed.

| Decision | Why |
|---|---|
| **Python + Flask, server-rendered pages, a little vanilla JS** | Two users, a dense data UI and fast page loads. Python has the best tools for the core work: HTML parsing, Playwright, spreadsheet export. There's no build step and no npm dependency chain to maintain. |
| **SQLite (WAL mode)** in place of Supabase/Postgres | Zero operations work and one file to back up. Comfortably handles 2–10 users and hundreds of thousands of leads. All SQL is in a few modules, so moving to Postgres later is a contained change (see "Scaling up"). |
| **Database-backed job queue** (`jobs` table) in place of Redis/Celery | Long tasks (searches, website checks, audits) run in the background with atomic claiming, retries with exponential backoff, de-duplication and stale-job recovery. Nothing extra to host. |
| **Separate provider cache table** | Google Places content (name, phone, address, rating, hours, coordinates) lives in `provider_place_cache` with an expiry date and is purged automatically. Only the **place ID** (which Google allows you to store) stays in `businesses`, alongside your CRM data and anything collected independently from the businesses' own websites. |
| **SSRF-hardened HTTP client** | The auditor fetches arbitrary URLs, so it blocks every non-public address. This check happens both before connecting **and at the socket level**, which defeats DNS rebinding. Redirects are re-validated hop by hop, schemes and ports are restricted, proxies are ignored, and response size and time are capped. |

**Security features:** password hashing, session login with rate limiting (8 failed attempts per 15 minutes per IP and per email), CSRF tokens on every form, roles (`admin` and `rep`), a strict Content-Security-Policy, an audit log of significant actions, parameterized SQL everywhere, and protection against spreadsheet formula injection in exports.

**Row-level security:** SQLite doesn't have Postgres-style RLS, so access rules are enforced in the application. Every route requires login, and admin-only routes and actions are checked server-side. Both reps can see the shared pipeline, which is how a two-person team usually works.

```
app/
  __init__.py          app factory, security headers, template helpers
  config.py            environment configuration (.env)
  db.py                SQLite connection + migration runner
  security.py          auth decorators, CSRF, rate limiting, audit log
  settings_store.py    categories, stages, default weights/limits/costs
  jobs.py              background job queue + worker
  routes/              auth, leads (find/table/profile/CRM/audits), sales (overview/today/pipeline), admin (team/usage/settings)
  services/
    places.py          Google Places API (New) client (field masks, costs, errors)
    discovery.py       search jobs: pagination, radius filter, dedupe, staged enrichment
    safe_http.py       SSRF-hardened fetcher
    audit.py           website status check + audit + robots.txt
    html_analysis.py   pure HTML analysis, technology detection, parked/under-construction detection
    scoring.py         website quality score + lead opportunity score (with reasons)
    leads.py           persistence, provenance, do-not-contact matching, retention purge
    lead_query.py      safe filter/sort builder for the lead table
    export.py          CSV/Excel with provider-field controls
    usage.py           API usage tracking + hard limits
migrations/            001_initial.sql (schema), 002_lead_view.sql
tests/                 unit + integration tests (includes a local test website)
manage.py              CLI: init-db, create-user, run, worker, backup, purge-expired, rescore
wsgi.py                production entry point
```

### Database tables

`users`, `teams`, `businesses`, `provider_place_cache`, `business_data_sources` (provenance and verification status for each field), `lead_assignments`, `website_audits`, `audit_findings`, `sales_activities`, `follow_ups`, `deals`, `proposals` (created now, used in Phase 3), `search_jobs`, `jobs` (website-check, audit and search jobs), `api_usage`, `settings`, `dnc_records`, `saved_filters`, `audit_log`, `login_attempts`. All of them have timestamps, foreign keys, indexes, and unique constraints where they matter: `place_id` is unique, which prevents duplicate businesses, and queued jobs are de-duplicated by key.

---

## 3. External services: what you need to provide

| Service | Required? | What to do | Cost |
|---|---|---|---|
| **Google Places API (New)** | **Yes**, for Find Leads | Google Cloud Console → create a project → enable billing → *APIs & Services* → enable **Places API (New)** → *Credentials* → create an API key → restrict it to **Places API (New)** only (and to your server's IP if possible) → put it in `GOOGLE_PLACES_API_KEY`. Also set a **budget alert** under *Billing → Budgets*. | Billed per request. Searches use **Text Search Enterprise** (because they request website, phone and rating), which returns up to 20 places per request. A one-category search of up to 60 results is at most 3 requests. "Refresh from Google" on a lead is one **Place Details Enterprise** request. Searching from a typed address adds one **Text Search Pro** request to locate it. Check the current prices on Google's Maps Platform pricing page; the app's default estimates are editable under API Usage. Google also applies monthly free usage caps, which the app's estimates do **not** subtract, so the estimates are conservative. |
| **PageSpeed Insights API** | Optional | Same Google Cloud project → enable **PageSpeed Insights API** → API key → `PAGESPEED_API_KEY`. | No charge, but subject to quota. Adds mobile performance and Core Web Vitals to audits. Without it, those checks show as "not counted". |
| Google Routes API | Not used yet (Phase 3) | — | — |
| Anthropic API | Not used yet (Phase 2) | — | — |

The app never invents data when a key is missing. Find Leads shows a configuration notice and disables the search button. **Settings → Integrations** shows what's configured, without ever revealing the keys.

**Cost controls (API Usage page):** maximum results per search, a maximum number of paid requests per day (always enforced), a monthly budget with automatic stop, maximum audits per batch, and crawl size. Every paid request is checked against these limits *before* it's sent, and recorded with its estimated cost afterwards. Discovery is staged: a cheap search first, then free website checks for every result, and full audits only for the top N businesses that have a website.

---

## 4. How it works

1. **Find Leads.** Choose a starting point (home base, an address/ZIP/city, or coordinates), a radius (5/10/15/25/50 mi), categories and keywords, a minimum rating and review count, a maximum number of results, a website filter and an operating-status filter. You'll see a cost estimate before running. The search queries the area's bounding rectangle, then filters precisely to the circle using the haversine formula. Duplicates across queries and across searches are merged by place ID. Results never represent every business in an area, and the app says so.
2. **Website verification** (free, automatic) classifies each business as: no website found, website available, social media only, inaccessible, under construction, parked/possibly expired, or unknown, each with a confidence level. A business with no website on its Google listing is marked *No website found, low confidence* until a rep confirms it ("I verified: no website"). A single timeout is retried over several hours before the site is called inaccessible. DNS "domain doesn't exist", TLS errors, 404s and 403s (which may mean the site blocks bots) are each handled differently.
3. **Audit** (public pages only). Checks robots.txt for our user agent, then fetches the homepage, the contact page and a small crawl of internal links (default 8, HEAD requests with polite delays), plus a few images, the sitemap and an HTTP→HTTPS redirect check, and optionally PageSpeed. It produces checks in 5 weighted categories. Checks that can't be completed are **excluded, not failed**, and an audit-completeness percentage is shown. Design checks are objective *indicators* (obsolete markup, table layouts, navigation, landmarks, copyright year), labeled as such. The subjective visual review is marked as AI/manual opinion and isn't counted until someone fills it in (a manual override is available now). The audit also extracts a public business email from the official website (labeled with its source), social links, and the site's technology with evidence and confidence. Forms are detected but never submitted.
4. **Opportunity score** (0–100), using configurable weights: website need 40, activity and reputation 20, industry fit 15, contactability 10, proximity 10, data confidence 5. Every part shows its reasons. Leads whose website scores 85 or more are capped at Priority D. Bands: A 85+, B 70–84, C 50–69, D below 50.
5. **CRM.** All Leads (search, sort any column, multi-filter, column toggles, saved presets, favorites, archive, bulk assign/stage/audit/export, merge duplicates, pagination). Lead profile (quick actions, logging outreach, follow-ups, deal and package, do-not-contact, activity history). Sales Pipeline (kanban with drag-and-drop). Today's Sales (priority queue, follow-ups due and overdue, meetings, proposals, daily goal tracking, and a **Next lead** button that skips leads you passed on today).
6. **Duplicate-outreach guard.** If another rep contacted a business in the last 14 days and it isn't assigned to you, logging outreach requires an explicit confirmation. **Do-not-contact** blocks outreach logging by business, phone, email *and* domain, so duplicate records are blocked too.

Nothing is ever sent automatically: no emails, texts, calls or proposals.

---

## 5. What's built

**Phase 1: all done and tested.** Authentication and roles · Places discovery with location, radius and niche filters · pagination, deduplication, quota/limit handling and error handling · website availability verification with confidence levels · straight-line distance · contact info with source labels · basic website audits · website quality score with completeness · lead opportunity score with reasons · lead table · stage tracking · assignment · permitted CSV export (and Excel).

**Also done from later phases:** lead profiles, follow-up management, the Today's Sales workspace with the Next Lead workflow, the kanban pipeline, the API usage and cost page, and the Overview dashboard (KPIs and charts built from real data only, with empty states).

**Not built yet** (the pages say so instead of showing placeholder data):
- **Phase 2:** desktop and mobile screenshots, the browser-rendered mobile overflow check, and AI visual review and AI sales scripts (cold-call opener, email, DM, objections). The lead profile currently shows **factual talking points** built from collected data instead.
- **Phase 3:** Map view, driving distance and visit routing (Routes API), the proposal generator and PDF export, Google Sheets OAuth export, and advanced analytics.

### What was tested and how

- **67 automated tests** (`python -m pytest`) cover: haversine and bounding boxes; SSRF blocking (15 unsafe URL patterns, IP classification, the socket-level guard, unsafe redirects); HTML analysis, parked/under-construction detection and technology detection; both scoring models; export restrictions and formula neutralization; the Places client (field masks, cost recording, auth errors, daily and monthly limits); a full search job (pagination, radius and status filters, cross-query deduplication, staged audit queueing, stopping at the budget); **a full website check and audit against a real local HTTP test server** (robots.txt, contact form detection, broken links and images, sitemap, email extraction); robots disallow; temporary-failure retries; job dedupe, retry and backoff; retention purge; login rate limiting; CSRF; role checks; and the full CRM workflow (logging, the duplicate guard, follow-ups, stages, closed-won revenue, DNC matching, bulk actions, presets, merge, Next Lead).
- **Browser check:** every page was rendered and exercised in headless Chrome (bulk assign, outreach logging, the copy buttons, the cost estimate and the kanban drop).
- **Not tested against the live Google APIs.** The build environment had no internet access and no API key. The Places client follows Google's documented Places API (New) request and response format, and was tested against responses in that format. **Your first real search is the live test.** Start with one category, a 5-mile radius and a low maximum of results, then check the API Usage page against Google Cloud billing.

---

## 6. Deployment

The app needs a small always-on server, because the background worker runs continuously. A $5–10/month VPS (e.g. a DigitalOcean, Hetzner or Linode Ubuntu server) is plenty. Serverless platforms such as Vercel are **not** a fit for the worker or for SQLite.

```bash
# on an Ubuntu server
sudo apt install python3-venv caddy
git clone <your repo> /opt/pumpera-leads && cd /opt/pumpera-leads
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env    # set SECRET_KEY, GOOGLE_PLACES_API_KEY, SESSION_COOKIE_SECURE=1
.venv/bin/python manage.py init-db
.venv/bin/python manage.py create-user you@pumpera.com "Your Name" --admin
```

`/etc/systemd/system/pumpera-leads.service`:

```ini
[Unit]
Description=Pumpera Leads
After=network.target

[Service]
WorkingDirectory=/opt/pumpera-leads
EnvironmentFile=/opt/pumpera-leads/.env
ExecStart=/opt/pumpera-leads/.venv/bin/gunicorn -w 1 --threads 8 -b 127.0.0.1:8000 wsgi:app
Restart=always
User=www-data

[Install]
WantedBy=multi-user.target
```

Use **one** gunicorn worker process with threads; the in-process job worker runs inside it. Alternatively, set `RUN_WORKER_IN_APP=0` and add a second service running `manage.py worker`. Job claiming is atomic either way.

Caddy (automatic HTTPS), `/etc/caddy/Caddyfile`:

```
leads.pumpera.com {
    reverse_proxy 127.0.0.1:8000
}
```

**Backups:** `python manage.py backup` writes a consistent snapshot and keeps the newest 30. Schedule it and copy backups off the server:

```
0 3 * * *  cd /opt/pumpera-leads && .venv/bin/python manage.py backup
```

**Retention:** the worker purges expired Google content every 6 hours. You can also run `python manage.py purge-expired` by hand.

**Updating:** `git pull`, `pip install -r requirements.txt`, `python manage.py init-db` (applies new migrations), then restart the service.

### Scaling up

If you outgrow SQLite (more users, multiple servers), port `migrations/*.sql` to Postgres, swap `app/db.py` for a psycopg connection (the queries are standard SQL apart from `json_extract`, `datetime('now')` and a few `ON CONFLICT` clauses), and use Postgres RLS if you need per-user data isolation.

---

## 7. Data, privacy and compliance

- Only public **business** information is collected, from authorized sources: the Google Places API and the businesses' own public websites. Missing data is shown as "Not found". The app never guesses emails or collects personal data.
- The website auditor identifies itself (`CRAWLER_USER_AGENT`; point the URL at a short page explaining it), respects robots.txt, never logs in, never submits forms, never bypasses CAPTCHAs or blocks, and keeps request volume small.
- Google content is cached for at most 30 days (configurable down to 1) and excluded from exports by default. **Review the current Google Maps Platform Terms and Places API policies yourself.** These settings are safeguards, not legal advice.
- Outreach is manual. Follow CAN-SPAM for email, and the TCPA, the National Do Not Call Registry and the Florida Telephone Solicitation Act for calls and texts. Reminders appear on lead profiles, on Today's Sales and in Settings. Have counsel review your practices.
- Website content is treated as untrusted data throughout. It's never executed, and when AI analysis is added it must be passed as data, never as instructions.
