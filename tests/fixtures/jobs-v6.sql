-- Empty version 6 jobs database, before background research.
CREATE TABLE jobs (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, spec TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('enabled','paused','completed','removed')),
                    next_at REAL NOT NULL, interval_seconds REAL NOT NULL,
                    grace_seconds REAL NOT NULL, created_at REAL NOT NULL
                , paused_reason TEXT NOT NULL DEFAULT '', active_since REAL NOT NULL DEFAULT 0, run_requested_at REAL);
CREATE TABLE runs (
                    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id),
                    scheduled_at REAL, created_at REAL NOT NULL, finished_at REAL,
                    state TEXT NOT NULL CHECK(state IN ('claimed','running','completed','failed','unknown','skipped')),
                    spec TEXT NOT NULL, output TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '', skipped_count INTEGER NOT NULL DEFAULT 0, quiet INTEGER NOT NULL DEFAULT 0, usage TEXT NOT NULL DEFAULT '',
                    UNIQUE(job_id, scheduled_at)
                );
CREATE TABLE deliveries (
                    run_id TEXT PRIMARY KEY REFERENCES runs(id),
                    state TEXT NOT NULL CHECK(state IN ('pending','delivered')),
                    delivered_at REAL
                );
CREATE TABLE inbox (
                    run_id TEXT PRIMARY KEY REFERENCES deliveries(run_id),
                    received_at REAL NOT NULL, read_at REAL
                );
CREATE TABLE pushes (
                        run_id TEXT NOT NULL REFERENCES runs(id), target TEXT NOT NULL,
                        state TEXT NOT NULL CHECK(state IN ('pending','sent','failed')),
                        attempts INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL, updated_at REAL NOT NULL,
                        detail TEXT NOT NULL DEFAULT '', piece_plan TEXT NOT NULL DEFAULT '', next_piece INTEGER NOT NULL DEFAULT 0, sending_piece INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(run_id, target));
CREATE TABLE trigger_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL REFERENCES jobs(id),
                        payload TEXT NOT NULL, created_at REAL NOT NULL, run_id TEXT);
CREATE TABLE trigger_cursors (
                        job_id TEXT PRIMARY KEY REFERENCES jobs(id), cursor TEXT NOT NULL, checked_at REAL NOT NULL);
CREATE TABLE personal_messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
                        place TEXT NOT NULL CHECK(place IN ('personal','weixin')), text TEXT NOT NULL);
CREATE TABLE followups (
                        id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('event','commitment')),
                        what TEXT NOT NULL, event_at REAL NOT NULL, all_day INTEGER NOT NULL,
                        evidence TEXT NOT NULL, plan_at REAL NOT NULL, plan_how TEXT NOT NULL,
                        state TEXT NOT NULL CHECK(state IN ('open','firing','mentioned','closed')),
                        closed_reason TEXT NOT NULL DEFAULT '', mentioned_at REAL, mentioned_place TEXT NOT NULL DEFAULT '',
                        job_id TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE followup_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT NOT NULL, at REAL NOT NULL,
                        event TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', detail TEXT NOT NULL DEFAULT '');
CREATE TABLE followup_passes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT, started_at REAL NOT NULL, finished_at REAL,
                        outcome TEXT NOT NULL CHECK(outcome IN ('ok','failed')), through INTEGER NOT NULL DEFAULT 0,
                        messages INTEGER NOT NULL DEFAULT 0, added INTEGER NOT NULL DEFAULT 0,
                        updated INTEGER NOT NULL DEFAULT 0, closed INTEGER NOT NULL DEFAULT 0,
                        rejected TEXT NOT NULL DEFAULT '{}', model TEXT NOT NULL DEFAULT '',
                        reasoning TEXT NOT NULL DEFAULT '');
CREATE INDEX jobs_due ON jobs(state, next_at);
CREATE INDEX runs_owner ON runs(job_id, state);
CREATE INDEX pushes_due ON pushes(state, next_try);
CREATE INDEX trigger_events_waiting ON trigger_events(run_id, job_id);
CREATE INDEX personal_messages_at ON personal_messages(at);
CREATE INDEX followups_plan ON followups(state,plan_at);
CREATE INDEX followups_event ON followups(state,event_at);
PRAGMA user_version=6;
