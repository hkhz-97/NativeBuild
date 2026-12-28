//! Queue controls share the admission transaction. No separate daemon or flag file.
use super::{existing, immediate, lease, Connection, OptionalExtension, Timeline};
use crate::{core::config, R};
use serde_json::{json, Value};
use std::path::Path;

#[derive(Debug)]
pub struct Busy(pub(super) &'static str);

impl Busy {
    pub(crate) fn resource_conflict() -> Self {
        Self("resource_conflict")
    }
}

impl std::fmt::Display for Busy {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "Scheduler busy ({})", self.0)
    }
}

impl std::error::Error for Busy {}

pub(super) fn paused(db: &Connection) -> R<bool> {
    // Older timelines and homes that have never been paused need no migration.
    if !db
        .prepare_cached(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scheduler_controls'",
        )?
        .exists([])?
    {
        return Ok(false);
    }
    Ok(db
        .prepare_cached("SELECT paused FROM scheduler_controls WHERE id=1")?
        .query_row([], |row| row.get(0))?)
}

pub fn set_paused(home: &Path, pause: bool) -> R<Value> {
    let db = Timeline::with_queue(home)?;
    let tx = immediate(&db)?;
    tx.execute_batch(
        "CREATE TABLE IF NOT EXISTS scheduler_controls(
        id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL CHECK(paused IN (0,1)))",
    )?;
    tx.execute(
        "INSERT OR REPLACE INTO scheduler_controls(id,paused) VALUES(1,?)",
        [pause],
    )?;
    if !pause {
        tx.execute("UPDATE scheduler_tasks SET reason='rechecking' WHERE status='queued' AND reason='paused'", [])?;
    }
    tx.commit()?;
    lease::notify(home);
    let summary = if pause {
        "New admissions paused"
    } else {
        "New admissions resumed"
    };
    Ok(json!({"schema_version":1,"paused":pause,"summary":summary}))
}

pub(super) fn priority_name(rank: u8) -> R<&'static str> {
    config::PRIORITIES
        .get(usize::from(rank))
        .copied()
        .ok_or("Invalid stored priority".into())
}

pub fn reprioritize(home: &Path, id: i64, priority: &str) -> R<Value> {
    let rank = config::priority_rank(&json!(priority), "priority")?;
    let db = existing(home)?.ok_or("Queue request not found")?;
    let ceiling = config::machine_priority_limit(home)?;
    let tx = immediate(&db)?;
    let mut statement =
        tx.prepare("SELECT * FROM scheduler_tasks WHERE request_id=? AND status='queued'")?;
    if statement.column_index("policy_json").is_err() {
        return Err("Request has no priority policy".into());
    }
    let rules = statement
        .query_row([id], |row| row.get::<_, Option<String>>("policy_json"))
        .optional()?
        .ok_or("Request not found or no longer queued")?
        .ok_or("Request has no priority policy")?;
    drop(statement);
    let rules: Value = serde_json::from_str(&rules)?;
    if rules[0] != true {
        return Err("Priority changes require fair scheduling".into());
    }
    if rank > ceiling || rank as u64 > rules[1].as_u64().ok_or("Invalid stored priority limit")? {
        return Err("Priority exceeds scheduler.max_priority".into());
    }
    // Preserve the request's original age and project turn.
    tx.execute(
        "UPDATE scheduler_tasks SET priority=? WHERE request_id=? AND status='queued'",
        rusqlite::params![rank, id],
    )?;
    tx.commit()?;
    lease::notify(home);
    Ok(
        json!({"schema_version":1,"request_id":id,"priority":priority,
        "summary":format!("Request {id} priority set to {priority}")}),
    )
}
