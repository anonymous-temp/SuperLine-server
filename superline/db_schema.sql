-- Super-Line SQLite schema (P0). Owners: facts/bookings/proposals/confirm_tokens/inbox/cards/tool_calls/model_calls/uploads/frontier_* = S1/C2;
-- transitions = S2; memory_cache = C1; trial_runs = C3; meta = shared kernel.
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS facts (
  id           INTEGER PRIMARY KEY,
  patient      TEXT NOT NULL,
  point        TEXT NOT NULL,
  value_json   TEXT NOT NULL,
  observed_at  TEXT NOT NULL,
  recorded_at  TEXT NOT NULL,
  source_kind  TEXT NOT NULL,
  source_ref   TEXT,
  source_text  TEXT,
  request_id   TEXT,
  supersedes   INTEGER REFERENCES facts(id),
  status       TEXT NOT NULL DEFAULT 'active',
  lab_json     TEXT,
  observed_precision TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS facts_request ON facts(patient, request_id) WHERE request_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS facts_patient_point ON facts(patient, point, observed_at);
-- Child-key index for the self-reference: without it every deleted fact makes SQLite scan the whole table
-- (a patient reset deleting ~200 facts among 1.6 M took 60 s on the lab and blocked the event loop).
CREATE INDEX IF NOT EXISTS facts_supersedes ON facts(supersedes);

CREATE TABLE IF NOT EXISTS write_results (      -- idempotency: the first result of every request id
  patient TEXT NOT NULL, request_id TEXT NOT NULL, tool TEXT NOT NULL, result_json TEXT NOT NULL, created_at TEXT NOT NULL,
  args_hash TEXT,
  PRIMARY KEY (patient, request_id)
);

CREATE TABLE IF NOT EXISTS proposals (
  id TEXT PRIMARY KEY, patient TEXT NOT NULL, items_json TEXT NOT NULL, status TEXT NOT NULL,  -- held | submitted | declined | expired
  created_at TEXT NOT NULL, expires_at TEXT NOT NULL, booking_ids TEXT
);
CREATE TABLE IF NOT EXISTS bookings (
  id TEXT PRIMARY KEY, patient TEXT NOT NULL, service TEXT NOT NULL, dept TEXT, date TEXT NOT NULL, time TEXT NOT NULL,
  status TEXT NOT NULL, proposal_id TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS confirm_tokens (
  token_hash TEXT PRIMARY KEY, patient TEXT NOT NULL, kind TEXT NOT NULL, ref TEXT NOT NULL,
  created_at TEXT NOT NULL, expires_wall REAL NOT NULL, used_at TEXT
);
CREATE TABLE IF NOT EXISTS inbox (
  id INTEGER PRIMARY KEY, patient TEXT NOT NULL, kind TEXT NOT NULL, speak TEXT, prompt_hint TEXT, card TEXT,
  priority TEXT NOT NULL DEFAULT 'normal', due_at TEXT NOT NULL, created_at TEXT, delivered_at TEXT, acked_at TEXT,
  reminder_id INTEGER
);
CREATE TABLE IF NOT EXISTS cards (id TEXT PRIMARY KEY, patient TEXT NOT NULL, type TEXT NOT NULL, title TEXT, data_json TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reminders (id INTEGER PRIMARY KEY, patient TEXT NOT NULL, at TEXT NOT NULL, text TEXT NOT NULL, created_at TEXT NOT NULL, fired_at TEXT, repeat_every TEXT);
CREATE INDEX IF NOT EXISTS reminders_patient_pending ON reminders(patient,at,id) WHERE fired_at IS NULL;
CREATE TABLE IF NOT EXISTS uploads (id TEXT PRIMARY KEY, patient TEXT NOT NULL, path TEXT NOT NULL, mime TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS committed_uploads (doc_id TEXT PRIMARY KEY REFERENCES uploads(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS tool_calls (id INTEGER PRIMARY KEY, patient TEXT, tool TEXT NOT NULL, request_id TEXT, ok INTEGER NOT NULL, ms REAL NOT NULL, sim_time TEXT NOT NULL, wall_ms INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS model_calls (id INTEGER PRIMARY KEY, model TEXT NOT NULL, prompt_tokens INTEGER, completion_tokens INTEGER, cached_tokens INTEGER, ms REAL, status INTEGER, wall_ms INTEGER NOT NULL, sim_time TEXT);

CREATE TABLE IF NOT EXISTS transitions (
  event_id INTEGER NOT NULL, patient TEXT NOT NULL, field TEXT NOT NULL, old TEXT, new TEXT, sim_time TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS transitions_patient ON transitions(patient);

CREATE TABLE IF NOT EXISTS frontier_items (item_id TEXT PRIMARY KEY, raw_json TEXT NOT NULL, fetched_at TEXT NOT NULL, rewrite_json TEXT, relevance_json TEXT);
CREATE TABLE IF NOT EXISTS frontier_pushes (patient TEXT NOT NULL, item_id TEXT NOT NULL, pushed_at TEXT NOT NULL, feedback TEXT, PRIMARY KEY (patient, item_id));
CREATE TABLE IF NOT EXISTS memory_cache (patient TEXT PRIMARY KEY, list_json TEXT NOT NULL, fetched_at TEXT NOT NULL);
-- Course map: live guideline lookups per disease and query (no patient data). rows_json/fetched_at hold the last
-- success, checked_at the last attempt, so a failing lookup is retried after a pause instead of on every request.
CREATE TABLE IF NOT EXISTS course_guidelines (disease TEXT NOT NULL, query TEXT NOT NULL, rows_json TEXT, fetched_at TEXT,
  checked_at TEXT NOT NULL, PRIMARY KEY (disease, query));
CREATE TABLE IF NOT EXISTS trial_runs (job_id TEXT PRIMARY KEY, patient TEXT NOT NULL, trial_id TEXT NOT NULL, status TEXT NOT NULL, result_json TEXT, started_at TEXT NOT NULL, finished_at TEXT);

CREATE TABLE IF NOT EXISTS frontier_push_meta (
  patient TEXT NOT NULL, item_id TEXT NOT NULL, card_id TEXT, topic TEXT, score REAL, why TEXT,
  sentences_json TEXT, PRIMARY KEY (patient, item_id));
CREATE TABLE IF NOT EXISTS frontier_prefs (
  id INTEGER PRIMARY KEY, patient TEXT NOT NULL, kind TEXT NOT NULL, topic TEXT, item_id TEXT, created_at TEXT NOT NULL);

-- Committed ledger effects awaiting the live projection and bus publication.
CREATE TABLE IF NOT EXISTS ledger_events (
  id INTEGER PRIMARY KEY, patient TEXT, payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS installations (
    digest TEXT PRIMARY KEY,
    owner TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS page_key_rotations (owner TEXT PRIMARY KEY, salt TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS account_recovery (
    patient TEXT PRIMARY KEY,
    code_hash TEXT NOT NULL UNIQUE,
    code_ciphertext BLOB,
    legacy_code_hash TEXT
);
CREATE TABLE IF NOT EXISTS retired_installations (
    digest TEXT PRIMARY KEY,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS account_deletions (
    digest TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS account_limits (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    expires INTEGER NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY(kind,key)
);
CREATE INDEX IF NOT EXISTS account_limits_expiry ON account_limits(expires);

CREATE TABLE IF NOT EXISTS account_recovery_receipts (
    patient TEXT PRIMARY KEY,
    code_hash TEXT NOT NULL,
    expires INTEGER NOT NULL
);

-- Sign-in by mobile number. The number is never stored: `phone_hash` is an HMAC of it under the secret
-- account-phone.key, `masked` keeps the first three and last four digits for display. One number per account.
CREATE TABLE IF NOT EXISTS account_phones (
    patient TEXT PRIMARY KEY,
    phone_hash TEXT NOT NULL UNIQUE,
    masked TEXT NOT NULL,
    bound_at INTEGER NOT NULL
);
-- The code last texted to a number (HMAC under the same key), bound to the installation that asked for it. A verified
-- row stays a few minutes so a client that lost the reply can repeat the same request.
CREATE TABLE IF NOT EXISTS sms_codes (
    phone_hash TEXT PRIMARY KEY,
    code_hash TEXT NOT NULL,
    device TEXT NOT NULL,
    sent_at INTEGER NOT NULL,
    expires INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    verified_at INTEGER
);

CREATE TABLE IF NOT EXISTS patient_profile (
    patient TEXT NOT NULL, key TEXT NOT NULL, value_json TEXT NOT NULL, source TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY (patient, key));

CREATE TABLE IF NOT EXISTS external_appointments (
  id INTEGER PRIMARY KEY,
  patient TEXT NOT NULL,
  date TEXT NOT NULL,
  time TEXT NOT NULL,
  place TEXT NOT NULL,
  department TEXT NOT NULL,
  doctor TEXT NOT NULL,
  purpose TEXT NOT NULL,
  reminder_id INTEGER NOT NULL REFERENCES reminders(id),
  UNIQUE (patient,date,time,place,department,doctor,purpose)
);

CREATE TABLE IF NOT EXISTS feedback (
  id INTEGER PRIMARY KEY,
  patient TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  text TEXT NOT NULL,
  contact TEXT,
  app_version TEXT NOT NULL,
  android_version TEXT
);
CREATE INDEX IF NOT EXISTS feedback_patient_time ON feedback(patient,created_at);

CREATE TABLE IF NOT EXISTS model_budget_global (
  day TEXT PRIMARY KEY,
  used INTEGER NOT NULL DEFAULT 0,
  reserved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS model_budget_accounts (
  day TEXT NOT NULL,
  patient TEXT NOT NULL,
  used INTEGER NOT NULL DEFAULT 0,
  reserved INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (day,patient)
);

CREATE TABLE IF NOT EXISTS trial_start_limits (
  patient TEXT NOT NULL,
  day TEXT NOT NULL,
  count INTEGER NOT NULL,
  PRIMARY KEY (patient, day)
);
CREATE INDEX IF NOT EXISTS trial_start_limits_day ON trial_start_limits(day);

-- One realtime voice call: what was said and done, for the app to write into the personal conversation at call end.
-- `turns` is a JSON array kept up to date while the call runs; rows older than seven days are deleted.
CREATE TABLE IF NOT EXISTS realtime_calls (
  id TEXT PRIMARY KEY,
  patient TEXT NOT NULL,
  model TEXT NOT NULL,
  started_at TEXT NOT NULL,
  process_id TEXT,
  ended_at TEXT,
  outcome TEXT,
  turns TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS realtime_calls_patient ON realtime_calls(patient, started_at);
-- Cloud errands (docs/design/cloud-local-phones.md, P0). An executor is a service account whose installation runs the app
-- in executor mode on a cloud phone; `patient` is that account (so deleting the account removes the enrolment), and
-- `errand` is the step it holds, from assignment until it reports back (or the release grace after the step's limit).
CREATE TABLE IF NOT EXISTS executors (
  patient TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  enrolled_at TEXT NOT NULL,
  seen_wall REAL,
  errand TEXT
);
-- One step a person's chat sent to the cloud. `patient` is the person; `executor` the account that ran it. The goal and
-- title are what the chat model wrote; nothing else of the person reaches the executor.
CREATE TABLE IF NOT EXISTS errands (
  id TEXT PRIMARY KEY,
  patient TEXT NOT NULL,
  request_id TEXT NOT NULL,
  title TEXT NOT NULL,
  goal TEXT NOT NULL,
  status TEXT NOT NULL,
  reason TEXT,
  executor TEXT,
  created_at TEXT NOT NULL,
  created_wall REAL NOT NULL,
  assigned_wall REAL,
  started_wall REAL,
  finished_at TEXT,
  deadline_wall REAL,
  watch_until REAL NOT NULL DEFAULT 0,
  result TEXT,
  handover_json TEXT,
  UNIQUE (patient, request_id)
);
CREATE INDEX IF NOT EXISTS errands_status ON errands(status);
CREATE TABLE IF NOT EXISTS errand_events (
  errand TEXT NOT NULL REFERENCES errands(id) ON DELETE CASCADE,
  seq INTEGER NOT NULL,
  at TEXT NOT NULL,
  title TEXT NOT NULL,
  PRIMARY KEY (errand, seq)
);

-- One-time data repairs already applied to this file (db.once); a start skips them.
CREATE TABLE IF NOT EXISTS repairs_done (name TEXT PRIMARY KEY, at TEXT NOT NULL);
