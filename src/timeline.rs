use crate::R;
use rusqlite::{params, Connection, OpenFlags, Row};
use serde_json::{json, Value};
use std::fs::{DirBuilder, OpenOptions};
use std::io::ErrorKind;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::Path;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

pub(crate) const LOCK_WAIT: Duration = Duration::from_secs(5);

pub struct Timeline(pub(crate) Connection);

pub(crate) fn now_ms() -> R<i64> {
    Ok(SystemTime::now()
        .duration_since(UNIX_EPOCH)?
        .as_millis()
        .try_into()?)
}

impl Timeline {
    pub fn open(dir: &Path) -> R<Self> {
        Self::open_with_wait(dir, LOCK_WAIT)
    }

    fn open_with_wait(dir: &Path, lock_wait: Duration) -> R<Self> {
        DirBuilder::new().recursive(true).mode(0o700).create(dir)?;
        let state = dir.symlink_metadata()?;
        if !state.is_dir()
            || state.uid() != unsafe { nix::libc::geteuid() }
            || state.permissions().mode() & 0o022 != 0
        {
            return Err("The timeline requires a trusted state directory".into());
        }
        let path = dir.canonicalize()?.join("timeline.sqlite3");
        if let Err(e) = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)
        {
            if e.kind() != ErrorKind::AlreadyExists {
                return Err(e.into());
            }
            let db = path.symlink_metadata()?;
            if !db.is_file()
                || db.uid() != state.uid()
                || db.nlink() != 1
                || db.permissions().mode() & 0o077 != 0
            {
                return Err("Expected a private timeline database".into());
            }
        }
        let mut db = Connection::open_with_flags(
            path,
            OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NOFOLLOW,
        )?;
        db.busy_timeout(lock_wait.min(LOCK_WAIT))?;
        let version =
            |db: &Connection| db.query_row("PRAGMA user_version", [], |row| row.get::<_, i64>(0));
        if !matches!(version(&db)?, 2 | 3) {
            let tx = db.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
            match version(&tx)? {
                0 => tx.execute_batch(
                    "CREATE TABLE IF NOT EXISTS runs (
                        run_id INTEGER PRIMARY KEY,
                        project TEXT NOT NULL, source_hash TEXT NOT NULL, task TEXT NOT NULL,
                        started_at_ms INTEGER NOT NULL, finished_at_ms INTEGER, elapsed_ms INTEGER,
                        status TEXT NOT NULL DEFAULT 'running' CHECK(status IN ('running','passed','failed','cancelled')),
                        exit_code INTEGER, stop_requested INTEGER NOT NULL DEFAULT 0, details TEXT
                     );
                     CREATE INDEX IF NOT EXISTS project_runs ON runs(project, run_id);
                     "
                )?,
                1 => tx.execute_batch("ALTER TABLE runs ADD COLUMN details TEXT")?,
                2 | 3 => { tx.commit()?; return Ok(Self(db)); },
                _ => return Err("Unsupported timeline schema version".into()),
            }
            tx.pragma_update(None, "user_version", 2)?;
            tx.commit()?;
        }
        Ok(Self(db))
    }

    pub(crate) fn has_queue(&self) -> R<bool> {
        Ok(self
            .0
            .pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))?
            == 3)
    }

    fn queue_columns(db: &Connection) -> R<(bool, bool)> {
        let mut queue = db.prepare("SELECT * FROM scheduler_tasks LIMIT 0")?;
        // Stepping refreshes a cached schema if another client migrated while we waited.
        queue.exists([])?;
        let ordering = ["priority", "enqueued_tick", "turn", "policy_json"]
            .iter()
            .all(|column| queue.column_index(column).is_ok());
        let budgets =
            queue.column_index("millicores").is_ok() && queue.column_index("memory_mib").is_ok();
        Ok((ordering, budgets))
    }

    pub(crate) fn with_queue(dir: &Path) -> R<Self> {
        Self::with_queue_wait(dir, LOCK_WAIT)
    }

    pub(crate) fn with_queue_wait(dir: &Path, lock_wait: Duration) -> R<Self> {
        // The same timeline open belongs to Other on the legacy route.
        // Count the additional schema check and any migration as admission.
        let mut db = {
            let _timeline = crate::core::trace::enter(crate::core::trace::Phase::Other);
            Self::open_with_wait(dir, lock_wait)?
        };
        if !db.has_queue()? || Self::queue_columns(&db.0)? != (true, true) {
            let tx =
                db.0.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
            match tx.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))? {
                2 => tx.execute_batch(
                    "CREATE TABLE scheduler_tasks (
                       request_id INTEGER PRIMARY KEY AUTOINCREMENT,
                       owner TEXT NOT NULL UNIQUE,
                       task TEXT NOT NULL, project TEXT NOT NULL,
                       heavy INTEGER NOT NULL, full_check INTEGER NOT NULL,
                       resources TEXT NOT NULL, limits_json TEXT NOT NULL,
                       queued_at_ms INTEGER NOT NULL, admitted_at_ms INTEGER,
                       status TEXT NOT NULL CHECK(status IN ('queued','cancelled','admitted','running','quarantined')),
                       reason TEXT, run_id INTEGER UNIQUE REFERENCES runs(run_id),
                       priority INTEGER NOT NULL DEFAULT 2, enqueued_tick INTEGER NOT NULL DEFAULT 0,
                       turn INTEGER NOT NULL DEFAULT 0, policy_json TEXT,
                       millicores INTEGER NOT NULL DEFAULT 0, memory_mib INTEGER NOT NULL DEFAULT 0
                     );
                     CREATE INDEX scheduler_status ON scheduler_tasks(status,request_id);
                     PRAGMA user_version=3;"
                )?,
                3 if !Self::queue_columns(&tx)?.0 => {
                    // Version 3 clients insert by name and can still enforce the six original limits.
                    tx.prepare("SELECT request_id,owner,task,project,heavy,full_check,resources,limits_json,
                        queued_at_ms,admitted_at_ms,status,reason,run_id FROM scheduler_tasks LIMIT 0")?;
                    tx.execute_batch(
                        "ALTER TABLE scheduler_tasks ADD COLUMN priority INTEGER NOT NULL DEFAULT 2;
                         ALTER TABLE scheduler_tasks ADD COLUMN enqueued_tick INTEGER NOT NULL DEFAULT 0;
                         ALTER TABLE scheduler_tasks ADD COLUMN turn INTEGER NOT NULL DEFAULT 0;
                         ALTER TABLE scheduler_tasks ADD COLUMN policy_json TEXT;",
                    )?;
                }
                3 => (),
                _ => return Err("Unsupported timeline schema version".into()),
            }
            if !Self::queue_columns(&tx)?.1 {
                tx.execute_batch(
                    "ALTER TABLE scheduler_tasks ADD COLUMN millicores INTEGER NOT NULL DEFAULT 0;
                     ALTER TABLE scheduler_tasks ADD COLUMN memory_mib INTEGER NOT NULL DEFAULT 0;",
                )?;
            }
            tx.execute_batch("CREATE TABLE IF NOT EXISTS scheduler_pressure (
                         id INTEGER PRIMARY KEY CHECK(id=1), policy TEXT NOT NULL, state TEXT NOT NULL
                     );")?;
            tx.commit()?;
        }
        Ok(db)
    }

    pub fn start(&self, project: &str, hash: &str, task: &str, details: &Value) -> R<i64> {
        self.0.execute(
            "INSERT INTO runs (project,source_hash,task,started_at_ms,details) VALUES (?,?,?,?,?)",
            params![project, hash, task, now_ms()?, details.to_string()],
        )?;
        Ok(self.0.last_insert_rowid())
    }

    pub fn finish(
        &self,
        id: i64,
        status: &str,
        code: Option<i32>,
        elapsed_ms: u64,
        details: &Value,
    ) -> R<Value> {
        if !matches!(status, "passed" | "failed" | "cancelled") {
            return Err("Expected a terminal run status".into());
        }
        self.0.execute(
            "UPDATE runs SET status = CASE WHEN stop_requested THEN 'cancelled' ELSE ?1 END,
                exit_code = ?2, finished_at_ms = ?3, elapsed_ms = ?4,
                details = CASE WHEN stop_requested THEN json_remove(?5, '$.completed.build', '$.superseded', '$.workflow_result') ELSE ?5 END
             WHERE run_id = ?6 AND status = 'running'",
            params![status, code, now_ms()?, elapsed_ms, details.to_string(), id],
        )?;
        self.event(id)
    }

    pub fn request_stop(&self, id: i64) -> R<()> {
        if self.0.execute(
            "UPDATE runs SET stop_requested = 1 WHERE run_id = ? AND status = 'running'",
            [id],
        )? == 0
        {
            return Err("Run not found or already finished".into());
        }
        Ok(())
    }

    pub fn stop_requested(&self, id: i64) -> R<bool> {
        Ok(self.0.query_row(
            "SELECT stop_requested FROM runs WHERE run_id = ?",
            [id],
            |r| r.get(0),
        )?)
    }

    pub fn event(&self, id: i64) -> R<Value> {
        Ok(self
            .0
            .query_row("SELECT * FROM runs WHERE run_id = ?", [id], event_json)?)
    }

    pub fn prior_build(
        &self,
        project: &str,
        hash: &str,
        key: &str,
    ) -> R<Option<(i64, String, String)>> {
        use rusqlite::OptionalExtension;
        Ok(self.0.query_row(
            "SELECT run_id, json_extract(details,'$.modules_digest'), json_extract(details,'$.artifact_digest')
             FROM runs WHERE project=? AND source_hash=? AND task='build-reuse' AND status='passed'
                 AND json_extract(details,'$.reuse_key')=?
                 AND json_extract(details,'$.artifact_digest') IS NOT NULL
             ORDER BY run_id DESC LIMIT 1",
             params![project,hash,key],
             |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?))
        ).optional()?)
    }

    pub fn history(&self, project: &str) -> R<Value> {
        let mut stmt = self
            .0
            .prepare("SELECT * FROM runs WHERE project = ? ORDER BY run_id DESC LIMIT 50")?;
        let rows = stmt.query_map([project], event_json)?;
        Ok(Value::Array(rows.collect::<rusqlite::Result<_>>()?))
    }
}

fn event_json(row: &Row<'_>) -> rusqlite::Result<Value> {
    let mut status: String = row.get("status")?;
    let mut details = row
        .get::<_, Option<String>>("details")?
        .and_then(|v| serde_json::from_str::<Value>(&v).ok())
        .unwrap_or_else(|| json!({}));
    if status == "failed" && details["skip_reason"].is_string() {
        status = "incomplete".into();
    }
    let task: String = row.get("task")?;
    let logical = task.strip_suffix("-threads").unwrap_or(&task);
    if logical == "verify" && details["workflow_stages"].is_array() {
        details["workflow_id"] = json!(row.get::<_, i64>("run_id")?);
    }
    let database_status = if status == "incomplete" && details["verified_migrations"].is_null() {
        "skipped"
    } else {
        &status
    };
    let mut checks = json!({"fast":"pending","full":"pending","database":"pending","linux":"pending","ci":"pending"});
    match logical {
        "full" => checks["full"] = json!(status),
        "integration" => checks["database"] = json!(database_status),
        "build-reuse" if status == "passed" && details["reused_from_run_id"].is_i64() => {
            checks["build"] = json!("cached")
        }
        "build" | "build-reuse" => checks["build"] = json!(status),
        "preview" => checks["preview"] = json!(status),
        "journey" => checks["database"] = json!(status),
        "verify" if details["application"] == true => {
            for stage in ["lint", "typecheck", "test", "integration", "build"] {
                let key = if stage == "integration" {
                    "database"
                } else {
                    stage
                };
                checks[key] = if details["stage"] == stage {
                    if key == "database" {
                        json!(database_status)
                    } else {
                        json!(status)
                    }
                } else if details["completed"][stage] == true {
                    json!("passed")
                } else {
                    json!("pending")
                };
            }
            if details["completed"]["integration"] == true {
                checks["test"] = json!("passed");
            }
            if status == "passed" && details["completed"]["integration"] == true {
                checks["full"] = json!("passed");
            }
        }
        "test" | "lint" if details["application"] == true => checks[logical] = json!(status),
        "verify" => {
            checks["database"] = json!(status);
            checks["full"] = json!(status);
        }
        _ => checks["fast"] = json!(status),
    }
    let mut event = json!({
        "schema_version": 1,
        "run_id": row.get::<_, i64>("run_id")?,
        "project": row.get::<_, String>("project")?,
        "task": task,
        "source_hash": row.get::<_, String>("source_hash")?,
        "started_at_ms": row.get::<_, i64>("started_at_ms")?,
        "finished_at_ms": row.get::<_, Option<i64>>("finished_at_ms")?,
        "elapsed_ms": row.get::<_, Option<i64>>("elapsed_ms")?,
        "status": status,
        "exit_code": row.get::<_, Option<i32>>("exit_code")?,
        "stop_requested": row.get::<_, bool>("stop_requested")?,
        "skip_reason": details["skip_reason"],
        "details":details,
        "checks": checks
    });
    if details["request_id"].is_i64() {
        event["stage"] = json!(details["stage"].as_str().unwrap_or(&task));
    }
    if (matches!(task.as_str(), "build" | "build-reuse")
        || (logical == "verify" && details["application"] == true))
        && status == "passed"
    {
        let origin = details["reused_from_run_id"]
            .as_i64()
            .unwrap_or(row.get("run_id")?);
        event["artifact"] = json!(format!("builds/{origin}"));
    }
    Ok(event)
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    const INSERT_V3: &str =
        "INSERT INTO scheduler_tasks(owner,task,project,heavy,full_check,resources,limits_json,
          queued_at_ms,status) VALUES (?1,'build','app',1,0,'[\"output\"]','[4,2,1,2,1,1]',10,'queued')";

    #[test]
    fn existing_fair_queue_gains_empty_reservations_without_changing_order() -> R<()> {
        let home = tempdir()?;
        let previous = Timeline::with_queue(home.path())?;
        previous.0.execute_batch(
            "ALTER TABLE scheduler_tasks DROP COLUMN millicores;
             ALTER TABLE scheduler_tasks DROP COLUMN memory_mib;
             DROP TABLE scheduler_pressure;",
        )?;
        previous.0.execute(INSERT_V3, ["before"])?;
        previous
            .0
            .execute("UPDATE scheduler_tasks SET turn=9", [])?;
        let current = Timeline::with_queue(home.path())?;
        previous.0.execute(INSERT_V3, ["after"])?;
        let row: (i64, i64, i64, i64) = current.0.query_row(
            "SELECT count(*),sum(turn),sum(millicores),sum(memory_mib) FROM scheduler_tasks",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )?;
        assert_eq!(row, (2, 9, 0, 0));
        let samples: i64 =
            current
                .0
                .query_row("SELECT count(*) FROM scheduler_pressure", [], |r| r.get(0))?;
        assert_eq!(samples, 0);
        Ok(())
    }

    #[test]
    fn concurrent_queue_upgrade_preserves_v3_waiters_and_legacy_inserts() -> R<()> {
        let home = tempdir()?;
        let old = Timeline::with_queue(home.path())?;
        old.0.execute_batch(
            "ALTER TABLE scheduler_tasks DROP COLUMN priority;
             ALTER TABLE scheduler_tasks DROP COLUMN enqueued_tick;
             ALTER TABLE scheduler_tasks DROP COLUMN turn;
             ALTER TABLE scheduler_tasks DROP COLUMN policy_json;",
        )?;
        old.0.execute(INSERT_V3, ["before"])?;
        assert!(Timeline::open(home.path())?.has_queue()?);
        assert!(old
            .0
            .prepare("SELECT priority FROM scheduler_tasks")
            .is_err());
        let start = std::sync::Barrier::new(4);
        std::thread::scope(|scope| {
            for _ in 0..4 {
                scope.spawn(|| {
                    start.wait();
                    let db = Timeline::with_queue(home.path()).unwrap();
                    db.0.prepare(
                        "SELECT priority,enqueued_tick,turn,policy_json FROM scheduler_tasks",
                    )
                    .unwrap();
                });
            }
        });
        assert!(old.has_queue()?);
        old.0.execute(INSERT_V3, ["after"])?;
        let count: i64 = old.0.query_row(
            "SELECT count(*) FROM scheduler_tasks
             WHERE priority=2 AND enqueued_tick=0 AND turn=0 AND policy_json IS NULL AND status='queued'
             AND resources='[\"output\"]' AND limits_json='[4,2,1,2,1,1]'",
            [],
            |r| r.get(0),
        )?;
        assert_eq!(count, 2);
        Ok(())
    }

    #[test]
    fn queue_order_upgrade_rolls_back_on_column_conflict() -> R<()> {
        let home = tempdir()?;
        let db = Timeline::with_queue(home.path())?;
        db.0.execute_batch(
            "ALTER TABLE scheduler_tasks DROP COLUMN priority;
             ALTER TABLE scheduler_tasks DROP COLUMN enqueued_tick;",
        )?;
        db.0.execute(INSERT_V3, ["retained"])?;
        assert!(Timeline::with_queue(home.path()).is_err());
        assert!(db.has_queue()?);
        for field in ["priority", "enqueued_tick"] {
            assert!(db
                .0
                .prepare(&format!("SELECT {field} FROM scheduler_tasks"))
                .is_err());
        }
        let owner: String =
            db.0.query_row("SELECT owner FROM scheduler_tasks", [], |r| r.get(0))?;
        assert_eq!(owner, "retained");
        Ok(())
    }

    #[test]
    fn incomplete_application_database_checks_distinguish_skips_from_missing_tools() -> R<()> {
        let home = tempfile::tempdir()?;
        let db = Timeline::open(home.path())?;
        for task in [
            "integration",
            "verify",
            "integration-threads",
            "verify-threads",
        ] {
            for (migrations, expected) in [(None, "skipped"), (Some(1), "incomplete")] {
                let mut details = json!({"application":true});
                let id = db.start("project", "source", task, &details)?;
                details["stage"] = json!("integration");
                details["skip_reason"] = json!("incomplete");
                details["verified_migrations"] = json!(migrations);
                let event = db.finish(id, "failed", None, 2, &details)?;
                assert_eq!(event["status"], "incomplete");
                assert_eq!(event["checks"]["database"], expected);
                assert_eq!(event["checks"]["full"], "pending");
                assert!(event["artifact"].is_null());
            }
        }
        Ok(())
    }

    #[test]
    fn existing_history_survives_upgrade_and_skipped_database_is_incomplete() -> R<()> {
        let home = tempdir()?;
        let db = Timeline::open(home.path())?;
        let id = db.start("suite", "source", "check", &json!({}))?;
        let old = db.finish(id, "passed", Some(0), 11, &json!({}))?;
        db.0.execute_batch("ALTER TABLE runs DROP COLUMN details; PRAGMA user_version=1;")?;
        drop(db);
        let db = Timeline::open(home.path())?;
        assert_eq!(db.event(id)?, old);
        let second = db.start("suite", "source", "integration", &json!({}))?;
        db.finish(
            second,
            "failed",
            None,
            0,
            &json!({"skip_reason":"missing tools"}),
        )?;
        let event = &db.history("suite")?[0];
        assert_eq!(event["status"], "incomplete");
        assert_eq!(event["checks"]["database"], "skipped");
        assert_eq!(event["checks"]["full"], "pending");
        assert_eq!(event["skip_reason"], "missing tools");
        Ok(())
    }

    #[test]
    fn restart_and_duplicate_finish_keep_the_original_result() -> R<()> {
        let home = tempdir()?;
        let dir = home.path().join("state");
        let run = {
            let db = Timeline::open(&dir)?;
            let id = db.start("demo", "h1", "check", &json!({}))?;
            let start = db.event(id)?;
            assert_eq!(start["status"], "running");
            assert!(start["finished_at_ms"].is_null());
            db.finish(id, "failed", Some(7), 21, &json!({}))?
        };
        let db = Timeline::open(&dir)?;
        let id = run["run_id"].as_i64().unwrap();
        assert_eq!(db.finish(id, "passed", Some(0), 42, &json!({}))?, run);
        assert_eq!(run["checks"]["fast"], "failed");
        assert_eq!(run["checks"]["full"], "pending");
        assert_eq!(run["exit_code"], 7);
        assert_eq!(run["elapsed_ms"], 21);
        assert!(db.request_stop(id).is_err());
        assert_eq!(dir.metadata()?.permissions().mode() & 0o077, 0);
        assert_eq!(
            dir.join("timeline.sqlite3")
                .metadata()?
                .permissions()
                .mode()
                & 0o077,
            0
        );
        Ok(())
    }

    #[test]
    fn late_stop_clears_build_completion_and_preserves_earlier_stages() -> R<()> {
        let home = tempdir()?;
        let db = Timeline::open(home.path())?;
        let details = json!({
            "application": true,
            "stage": "build",
            "completed": {"test": true, "build": true}
        });
        for task in ["build", "verify", "verify-threads"] {
            let id = db.start("demo", "h1", task, &json!({}))?;
            db.request_stop(id)?;
            let event = db.finish(id, "passed", Some(0), 55, &details)?;
            assert_eq!(event["status"], "cancelled");
            assert_eq!(event["checks"]["build"], "cancelled");
            assert!(event["artifact"].is_null());
            assert_eq!(event["details"]["completed"], json!({"test":true}));
            assert_eq!(db.history("demo")?[0], event);
        }
        Ok(())
    }

    #[test]
    fn committed_stop_wins_even_between_last_poll_and_finish() -> R<()> {
        let home = tempdir()?;
        let owner = Timeline::open(home.path())?;
        let id = owner.start("web", "h1", "test", &json!({}))?;
        assert!(!owner.stop_requested(id)?);
        let client = Timeline::open(home.path())?;
        client.request_stop(id)?;
        assert!(owner.stop_requested(id)?);
        assert_eq!(
            owner.finish(id, "passed", Some(0), 55, &json!({}))?["status"],
            "cancelled"
        );
        assert_eq!(client.event(id)?["checks"]["fast"], "cancelled");
        assert!(client.request_stop(id + 1).is_err());
        Ok(())
    }

    #[test]
    fn late_success_cannot_replace_the_latest_failure() -> R<()> {
        let home = tempdir()?;
        let db = Timeline::open(home.path())?;
        let old = db.start("app", "h1", "test", &json!({}))?;
        let new = db.start("app", "h2", "test", &json!({}))?;
        db.finish(new, "failed", Some(1), 2, &json!({}))?;
        db.finish(old, "passed", Some(0), 5, &json!({}))?;
        db.start("other", "h3", "build", &json!({}))?;
        let runs = db.history("app")?;
        assert_eq!(runs.as_array().unwrap().len(), 2);
        assert_eq!(runs[0]["source_hash"], "h2");
        assert_eq!(runs[0]["status"], "failed");
        assert_eq!(runs[1]["status"], "passed");
        for _ in 0..50 {
            db.start("app", "h4", "test", &json!({}))?;
        }
        assert_eq!(db.history("app")?.as_array().unwrap().len(), 50);
        Ok(())
    }
}
