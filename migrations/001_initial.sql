-- Pumpera Leads — initial schema (SQLite)
-- Data separation:
--   * businesses            → permitted identifiers (Google place_id), our own labels,
--                              independently collected data (from official websites), CRM fields
--   * provider_place_cache  → provider-restricted content (Google Places), with expiry
--   * business_data_sources → field-level provenance + verification status
PRAGMA foreign_keys = ON;

CREATE TABLE teams (
  id          INTEGER PRIMARY KEY,
  name        TEXT NOT NULL UNIQUE,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE users (
  id             INTEGER PRIMARY KEY,
  team_id        INTEGER REFERENCES teams(id),
  email          TEXT NOT NULL UNIQUE COLLATE NOCASE,
  name           TEXT NOT NULL,
  password_hash  TEXT NOT NULL,
  role           TEXT NOT NULL DEFAULT 'rep' CHECK (role IN ('admin','rep')),
  is_active      INTEGER NOT NULL DEFAULT 1,
  daily_goal     INTEGER NOT NULL DEFAULT 25 CHECK (daily_goal BETWEEN 0 AND 1000),
  created_at     TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE login_attempts (
  id          INTEGER PRIMARY KEY,
  key         TEXT NOT NULL,           -- "ip:<addr>" or "email:<addr>"
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_login_attempts_key ON login_attempts(key, created_at);

CREATE TABLE search_jobs (
  id              INTEGER PRIMARY KEY,
  user_id         INTEGER REFERENCES users(id),
  params          TEXT NOT NULL,       -- JSON
  status          TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed','stopped')),
  origin_label    TEXT,
  origin_lat      REAL,
  origin_lng      REAL,
  requests_made   INTEGER NOT NULL DEFAULT 0,
  results_seen    INTEGER NOT NULL DEFAULT 0,
  results_kept    INTEGER NOT NULL DEFAULT 0,
  new_businesses  INTEGER NOT NULL DEFAULT 0,
  est_cost        REAL NOT NULL DEFAULT 0,
  message         TEXT,
  created_at      TEXT NOT NULL DEFAULT (datetime('now')),
  finished_at     TEXT
);

CREATE TABLE businesses (
  id                    INTEGER PRIMARY KEY,
  provider              TEXT NOT NULL DEFAULT 'google_places',
  place_id              TEXT UNIQUE,              -- Google place ID: cacheable identifier
  category              TEXT,                     -- our search category label
  -- independently collected / user-verified data
  website_url           TEXT,
  website_url_source    TEXT,                     -- google_places | manual | official_website
  website_status        TEXT NOT NULL DEFAULT 'unknown' CHECK (website_status IN
                          ('no_website_found','website_available','social_only','inaccessible',
                           'under_construction','parked_or_expired','unknown')),
  website_confidence    TEXT NOT NULL DEFAULT 'low' CHECK (website_confidence IN ('low','medium','high')),
  website_note          TEXT,
  website_checked_at    TEXT,
  website_fail_count    INTEGER NOT NULL DEFAULT 0,
  email                 TEXT,
  email_source          TEXT,
  social_links          TEXT,                     -- JSON array of {network,url,source}
  distance_miles        REAL,                     -- derived from home base, approximate
  -- scores
  website_score         INTEGER,
  website_completeness  INTEGER,
  opportunity_score     INTEGER,
  opportunity_breakdown TEXT,                     -- JSON
  priority              TEXT,                     -- A|B|C|D
  -- CRM
  assigned_user_id      INTEGER REFERENCES users(id) ON DELETE SET NULL,
  stage                 TEXT NOT NULL DEFAULT 'new' CHECK (stage IN
                          ('new','qualified','contacted','no_response','interested','meeting_scheduled',
                           'proposal_sent','negotiation','closed_won','closed_lost','do_not_contact')),
  package               TEXT CHECK (package IN ('managed','ownership') OR package IS NULL),
  deal_value            REAL,
  monthly_value         REAL,
  expected_close        TEXT,
  lost_reason           TEXT,
  next_follow_up        TEXT,
  last_contact_at       TEXT,
  last_contact_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
  is_favorite           INTEGER NOT NULL DEFAULT 0,
  is_archived           INTEGER NOT NULL DEFAULT 0,
  merged_into_id        INTEGER REFERENCES businesses(id) ON DELETE SET NULL,
  manual_name           TEXT,                     -- name entered by a rep (independent of provider)
  manual_phone          TEXT,
  search_job_id         INTEGER REFERENCES search_jobs(id) ON DELETE SET NULL,
  discovered_at         TEXT NOT NULL DEFAULT (datetime('now')),
  last_verified_at      TEXT,
  created_at            TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at            TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_biz_stage ON businesses(stage);
CREATE INDEX idx_biz_assigned ON businesses(assigned_user_id);
CREATE INDEX idx_biz_score ON businesses(opportunity_score DESC);
CREATE INDEX idx_biz_followup ON businesses(next_follow_up);
CREATE INDEX idx_biz_website_status ON businesses(website_status);
CREATE INDEX idx_biz_category ON businesses(category);

-- Provider-restricted content (e.g., Google Places). Deleted after expires_at.
CREATE TABLE provider_place_cache (
  business_id  INTEGER PRIMARY KEY REFERENCES businesses(id) ON DELETE CASCADE,
  provider     TEXT NOT NULL,
  payload      TEXT NOT NULL,                     -- JSON (normalized fields)
  fetched_at   TEXT NOT NULL DEFAULT (datetime('now')),
  expires_at   TEXT NOT NULL
);
CREATE INDEX idx_cache_expires ON provider_place_cache(expires_at);

CREATE TABLE business_data_sources (
  id            INTEGER PRIMARY KEY,
  business_id   INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
  field         TEXT NOT NULL,
  value         TEXT,
  source        TEXT NOT NULL,                    -- google_places | official_website | manual | ...
  source_url    TEXT,
  verification  TEXT NOT NULL DEFAULT 'unverified' CHECK (verification IN ('verified','unverified','provider_reported')),
  collected_at  TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (business_id, field, source)
);

CREATE TABLE lead_assignments (
  id           INTEGER PRIMARY KEY,
  business_id  INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
  user_id      INTEGER REFERENCES users(id) ON DELETE SET NULL,
  assigned_by  INTEGER REFERENCES users(id) ON DELETE SET NULL,
  assigned_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_assign_biz ON lead_assignments(business_id);

CREATE TABLE website_audits (
  id             INTEGER PRIMARY KEY,
  business_id    INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
  url            TEXT NOT NULL,
  final_url      TEXT,
  status         TEXT NOT NULL CHECK (status IN ('done','failed','blocked_by_robots','skipped')),
  http_status    INTEGER,
  response_ms    INTEGER,
  score          INTEGER,
  completeness   INTEGER,
  breakdown      TEXT,                            -- JSON per category
  technology     TEXT,                            -- JSON [{name, confidence, evidence}]
  design_override INTEGER,                        -- manual design/UX points (0..weight)
  design_override_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
  error          TEXT,
  created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_audits_biz ON website_audits(business_id, created_at DESC);

CREATE TABLE audit_findings (
  id              INTEGER PRIMARY KEY,
  audit_id        INTEGER NOT NULL REFERENCES website_audits(id) ON DELETE CASCADE,
  category        TEXT NOT NULL,
  check_key       TEXT NOT NULL,
  label           TEXT NOT NULL,
  result          TEXT NOT NULL CHECK (result IN ('pass','fail','unknown','info')),
  detail          TEXT,
  points_possible REAL NOT NULL DEFAULT 0,
  points_earned   REAL NOT NULL DEFAULT 0,
  kind            TEXT NOT NULL DEFAULT 'objective' CHECK (kind IN ('objective','indicator','ai_opinion','manual'))
);
CREATE INDEX idx_findings_audit ON audit_findings(audit_id);

CREATE TABLE sales_activities (
  id           INTEGER PRIMARY KEY,
  business_id  INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
  user_id      INTEGER REFERENCES users(id) ON DELETE SET NULL,
  type         TEXT NOT NULL CHECK (type IN ('call','email','dm','visit','meeting','note','stage_change','assignment','proposal','system')),
  outcome      TEXT,       -- e.g. no_answer, voicemail, conversation, meeting_booked, not_interested
  notes        TEXT,
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_act_biz ON sales_activities(business_id, created_at DESC);
CREATE INDEX idx_act_user ON sales_activities(user_id, created_at);

CREATE TABLE follow_ups (
  id           INTEGER PRIMARY KEY,
  business_id  INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
  user_id      INTEGER REFERENCES users(id) ON DELETE SET NULL,
  due_at       TEXT NOT NULL,
  note         TEXT,
  done_at      TEXT,
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_fu_due ON follow_ups(due_at) WHERE done_at IS NULL;

CREATE TABLE deals (
  id             INTEGER PRIMARY KEY,
  business_id    INTEGER NOT NULL UNIQUE REFERENCES businesses(id) ON DELETE CASCADE,
  package        TEXT CHECK (package IN ('managed','ownership')),
  upfront        REAL,
  monthly        REAL,
  expected_close TEXT,
  won_at         TEXT,
  lost_reason    TEXT,
  created_at     TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at     TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE proposals (
  id           INTEGER PRIMARY KEY,
  business_id  INTEGER NOT NULL REFERENCES businesses(id) ON DELETE CASCADE,
  user_id      INTEGER REFERENCES users(id) ON DELETE SET NULL,
  content      TEXT NOT NULL,     -- JSON
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Background jobs (audit jobs, search jobs, website checks)
CREATE TABLE jobs (
  id            INTEGER PRIMARY KEY,
  type          TEXT NOT NULL CHECK (type IN ('search','website_check','audit','maintenance')),
  payload       TEXT NOT NULL,      -- JSON
  status        TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed','cancelled')),
  attempts      INTEGER NOT NULL DEFAULT 0,
  max_attempts  INTEGER NOT NULL DEFAULT 3,
  run_after     TEXT NOT NULL DEFAULT (datetime('now')),
  last_error    TEXT,
  dedupe_key    TEXT,
  created_at    TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_jobs_queue ON jobs(status, run_after);
CREATE UNIQUE INDEX idx_jobs_dedupe ON jobs(dedupe_key) WHERE status IN ('queued','running') AND dedupe_key IS NOT NULL;

CREATE TABLE api_usage (
  id          INTEGER PRIMARY KEY,
  provider    TEXT NOT NULL,       -- google_places | google_routes | pagespeed | ai
  sku         TEXT NOT NULL,
  units       INTEGER NOT NULL DEFAULT 1,
  est_cost    REAL NOT NULL DEFAULT 0,
  ok          INTEGER NOT NULL DEFAULT 1,
  user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
  ref         TEXT,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_usage_time ON api_usage(created_at);

CREATE TABLE settings (
  key         TEXT PRIMARY KEY,
  value       TEXT NOT NULL,       -- JSON
  updated_by  INTEGER REFERENCES users(id) ON DELETE SET NULL,
  updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE dnc_records (
  id           INTEGER PRIMARY KEY,
  business_id  INTEGER REFERENCES businesses(id) ON DELETE SET NULL,
  phone        TEXT,               -- digits only
  email        TEXT COLLATE NOCASE,
  domain       TEXT COLLATE NOCASE,
  reason       TEXT,
  created_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
  created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_dnc_phone ON dnc_records(phone);
CREATE INDEX idx_dnc_email ON dnc_records(email);
CREATE INDEX idx_dnc_domain ON dnc_records(domain);

CREATE TABLE saved_filters (
  id          INTEGER PRIMARY KEY,
  user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name        TEXT NOT NULL,
  query       TEXT NOT NULL,
  created_at  TEXT NOT NULL DEFAULT (datetime('now')),
  UNIQUE (user_id, name)
);

CREATE TABLE audit_log (
  id          INTEGER PRIMARY KEY,
  user_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
  action      TEXT NOT NULL,
  entity      TEXT,
  entity_id   INTEGER,
  details     TEXT,
  ip          TEXT,
  created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX idx_audit_log_time ON audit_log(created_at);

INSERT INTO teams (name) VALUES ('Pumpera');
