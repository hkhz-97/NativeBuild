//! Inspect persisted claims without running admission, migrations or recovery.
use super::{lease, Plan, State};
use crate::{core::config, R};
use rusqlite::{Connection, OpenFlags, OptionalExtension};
use serde_json::{json, Value};
use std::fs::File;
use std::io::ErrorKind;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;

// Timeline::open initializes a missing database and upgrades older schemas.
// Keep the same trust checks even for a directory with no queue yet.
fn existing(home: &Path) -> R<Option<Connection>> {
    let dir = match home.symlink_metadata() {
        Ok(meta) => meta,
        Err(e) if e.kind() == ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e.into()),
    };
    if !dir.is_dir() || dir.uid() != unsafe { nix::libc::geteuid() } || dir.mode() & 0o022 != 0 {
        return Err("The timeline requires a trusted state directory".into());
    }
    let path = home.canonicalize()?.join("timeline.sqlite3");
    let file = match path.symlink_metadata() {
        Ok(meta) => meta,
        Err(e) if e.kind() == ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e.into()),
    };
    if !file.is_file() || file.uid() != dir.uid() || file.nlink() != 1 || file.mode() & 0o077 != 0 {
        return Err("Expected a private timeline database".into());
    }
    let db = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NOFOLLOW,
    )?;
    match db.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))? {
        0..=2 => Ok(None),
        3 => Ok(Some(db)),
        _ => Err("Unsupported timeline schema version".into()),
    }
}

fn lock_busy(home: &Path) -> R<bool> {
    let file = match File::options()
        .read(true)
        .custom_flags(nix::libc::O_NONBLOCK | nix::libc::O_NOFOLLOW)
        .open(home.join("heavy.lock"))
    {
        Ok(file) => file,
        Err(e) if e.kind() == ErrorKind::NotFound => return Ok(false),
        Err(e) => return Err(e.into()),
    };
    let meta = file.metadata()?;
    if !meta.is_file() || meta.nlink() != 1 || meta.uid() != unsafe { nix::libc::geteuid() } {
        return Err("Expected a private scheduler lock".into());
    }
    super::legacy_busy(&file)
}

fn slots(limit: u64, used: u64) -> Value {
    json!({"limit":limit, "used":used, "available":limit.saturating_sub(used)})
}

fn budget(limit: Option<u64>, reserved: u64) -> Value {
    json!({"limit":limit, "reserved":reserved, "available":limit.map(|n| n.saturating_sub(reserved))})
}

pub fn status(home: &Path, project: &Path) -> R<Value> {
    let config = config::resolve(home, project, "build", None, None)?;
    let policy = &config["scheduler"];
    let plan = Plan::for_task(&config, false, false)?;
    let (paused, queued, used, mut reserved, active) = if let Some(mut db) = existing(home)? {
        let tx = db.transaction()?;
        // Early schema 3 clients have no budget columns.
        let schema = tx.prepare("SELECT * FROM scheduler_tasks LIMIT 0")?;
        let budgets = if schema.column_index("millicores").is_ok()
            && schema.column_index("memory_mib").is_ok()
        {
            "coalesce(sum(millicores),0),coalesce(sum(memory_mib),0)"
        } else {
            "0,0"
        };
        let (used, reserved) = tx.query_row(
            &format!(
                "SELECT count(*)+coalesce(sum(instr(resources,?1)>0),0),
                      coalesce(sum(heavy),0),coalesce(sum(full_check),0),{budgets}
                      FROM scheduler_tasks WHERE status IN ('admitted','running','quarantined')"
            ),
            [super::EXTRA_SLOT_KEY_PREFIX],
            |row| {
                Ok((
                    super::Slots {
                        total: row.get(0)?,
                        heavy: row.get(1)?,
                        full: row.get(2)?,
                    },
                    super::Demand {
                        millicores: row.get(3)?,
                        memory_mib: row.get(4)?,
                    },
                ))
            },
        )?;
        let queued = tx.query_row(
            "SELECT count(*) FROM scheduler_tasks WHERE status='queued'",
            [],
            |row| row.get::<_, u64>(0),
        )?;
        // Read both sets of claims in one snapshot. A running service keeps
        // its resource budget after releasing its startup slot.
        let active = super::service::active(&tx)?;
        (
            super::paused(&tx)?,
            queued,
            used,
            reserved,
            (active.report(), active.demand()),
        )
    } else {
        Default::default()
    };
    let (services, service_demand) = active;
    reserved.add(service_demand);
    let busy = lock_busy(home)?;
    let concurrent = policy["max_concurrent"].as_u64().unwrap();
    let heavy = policy["max_heavy"].as_u64().unwrap();
    let full = policy["max_full_checks"].as_u64().unwrap();
    let strategy = policy["strategy"].as_str().unwrap();
    let enabled = policy["enabled"].as_bool().unwrap();
    let mut summary = format!(
        "Scheduler {strategy}, enabled={enabled}, paused={paused}, legacy lock busy={busy}\n\
         Slots in use {}/{concurrent} concurrent, {}/{heavy} heavy, {}/{full} full. {queued} queued.",
        used.total, used.heavy, used.full
    );
    if let Some(p) = plan {
        summary.push_str(&format!(
            "\nReserved {}/{} millicores and {}/{} MiB. Available {} millicores and {} MiB.",
            reserved.millicores,
            p.settings.cpu_limit,
            reserved.memory_mib,
            p.memory_limit,
            p.settings.cpu_limit.saturating_sub(reserved.millicores),
            p.memory_limit.saturating_sub(reserved.memory_mib)
        ));
    }
    if !services.is_empty() {
        summary.push_str(&format!(
            "\nService reservations total {} millicores and {} MiB ({} active).",
            service_demand.millicores,
            service_demand.memory_mib,
            services.len()
        ));
    }
    let mut report = json!({
        "schema_version":1,"summary":summary,"enabled":enabled,"strategy":strategy,
        "paused":paused,"legacy_lock_busy":busy,"queued":queued,
        "slots":{"concurrent":slots(concurrent, used.total), "heavy":slots(heavy, used.heavy), "full":slots(full, used.full)},
        "budgets":{
            "cpu_millicores":budget(plan.map(|p| p.settings.cpu_limit),reserved.millicores),
            "memory_mib":budget(plan.map(|p| p.memory_limit),reserved.memory_mib)
        }
    });
    if !services.is_empty() {
        report["services"] = Value::Array(services);
    }
    Ok(report)
}

// Compare the same ordering and adaptive settings as Permit::attempt.
fn policy_key(home: &Path, project: &Path) -> R<(String, bool)> {
    let config = config::resolve(home, project, "build", None, None)?;
    let policy = &config["scheduler"];
    let queue = &policy["queue"];
    let ceiling = config::priority_rank(&policy["max_priority"], "max_priority")?;
    let mut rules = vec![
        json!(queue["policy"] == "fair"),
        json!(ceiling),
        json!(queue["aging_interval_seconds"].as_u64().unwrap() * 1000),
    ];
    let plan = Plan::for_task(&config, false, false)?;
    if let Some(plan) = plan {
        rules.push(plan.key());
    }
    Ok((serde_json::to_string(&rules)?, plan.is_some()))
}

pub fn doctor(home: &Path, project: &Path) -> R<Value> {
    let mut issues = Vec::new();
    let expected = policy_key(home, project).ok();
    if expected.is_none() {
        issues.push("Invalid configuration. Check config.json and nativebuild.json.");
    }
    let mut stale = Vec::new();
    let mut orphaned = Vec::new();
    let mut unreadable = Vec::new();
    let mut conflicts = Vec::new();
    let mut busy = None;
    let mut inspect = || -> R<()> {
        let db = existing(home)?;
        busy = lock_busy(home).ok();
        if busy.is_none() {
            issues.push("Cannot inspect the legacy heavy lock. Check its ownership and type.");
        }
        let Some(db) = db else { return Ok(()) };
        // Finish the query before probing file locks and worker groups.
        let owners = {
            let mut tasks = db.prepare(
                "SELECT * FROM scheduler_tasks WHERE status!='cancelled' ORDER BY request_id",
            )?;
            let policy = tasks.column_index("policy_json").ok();
            let entries = tasks.query_map([], |row| {
                let key = policy
                    .map(|c| row.get::<_, Option<String>>(c))
                    .transpose()?
                    .flatten();
                Ok((
                    row.get::<_, i64>("request_id")?,
                    row.get::<_, String>("owner")?,
                    key,
                ))
            })?;
            entries.collect::<Result<Vec<_>, _>>()?
        };
        for (id, owner, key) in owners {
            let state = lease::probe(home, &owner);
            // A request may have finished while its lease was being checked.
            if !matches!(state, Ok(State::Active))
                && !db.query_row(
                    "SELECT EXISTS(SELECT 1 FROM scheduler_tasks
                     WHERE request_id=? AND status!='cancelled')",
                    [id],
                    |row| row.get::<_, bool>(0),
                )?
            {
                continue;
            }
            match state {
                Ok(State::Active) => (),
                Ok(State::Gone) => stale.push(id),
                Ok(State::Orphaned) => orphaned.push(id),
                Err(_) => unreadable.push(id),
            }
            if let Some((rules, adaptive)) = &expected {
                if key.as_ref().map_or(*adaptive, |key| key != rules) {
                    conflicts.push(id);
                }
            }
        }
        Ok(())
    };
    if inspect().is_err() {
        issues.push("Cannot inspect scheduler state. Check directory ownership, permissions and timeline schema.");
    }
    if !unreadable.is_empty() {
        issues.push("Cannot verify scheduler leases. Check their ownership and permissions.");
    }
    if !stale.is_empty() {
        issues.push("Requests have no live owner. Queue recovery can release them.");
    }
    if !orphaned.is_empty() {
        issues.push(
            "Workers outlived their owner. Wait for them to exit before reclaiming capacity.",
        );
    }
    if !conflicts.is_empty() {
        issues.push(
            "Drain outstanding requests before changing the queue policy or adaptive budgets.",
        );
    }
    let mut summary = if issues.is_empty() {
        "Scheduler checks passed.".to_owned()
    } else {
        issues.join("\n")
    };
    if busy == Some(true) {
        summary.push_str("\nThe legacy lock is held exclusively. Heavy requests must wait.");
    }
    Ok(json!({
        "schema_version":1,"summary":summary,"ok":issues.is_empty(),"issues":issues,
        "configuration_valid":expected.is_some(),"legacy_lock_busy":busy,
        "stale_request_ids":stale,"orphaned_request_ids":orphaned,
        "unreadable_request_ids":unreadable,"policy_conflict_request_ids":conflicts
    }))
}

fn explanation(reason: &str) -> &'static str {
    match reason {
        "rechecking" => "Admission resumed. Waiting for the owner to recheck capacity.",
        "paused" => "Scheduler admission is paused.",
        "global_limit" => "Not enough concurrent slots are available.",
        "heavy_limit" => "All heavy slots are occupied.",
        "full_limit" => "All full-check slots are occupied.",
        "project_limit" => "This project has too few concurrent slots available.",
        "project_heavy_limit" => "This project has reached its heavy slot limit.",
        "project_full_limit" => "This project has reached its full-check slot limit.",
        "resource_conflict" => "An exclusive resource this task needs is in use.",
        "legacy_lock" => "A legacy build holds the heavy lock exclusively.",
        "queue_order" => "Queue ordering gives another request precedence.",
        "cpu_budget" => "The CPU reservation would exceed the scheduler budget.",
        "memory_budget" => "The memory reservation would exceed the scheduler budget.",
        "memory_reserve" => "The task would leave too little free memory.",
        "cpu_pressure" => "High CPU use is delaying heavy work.",
        "memory_pressure" => "Memory pressure is delaying heavy work.",
        "swap_growth" => "Growing swap use is delaying heavy work.",
        "recovery" => "Waiting for host pressure to remain low.",
        "telemetry_unavailable" => "Host measurements are unavailable or out of date.",
        "surviving_worker" => "A surviving worker still holds this request's capacity.",
        "broad_fallback" => "A broader test run needs a heavy slot.",
        _ => "Waiting for the next admission check.",
    }
}

fn blockers(db: &Connection, id: i64, reason: &str) -> R<Vec<i64>> {
    // Match only the class that bound admission. Never return the resource names.
    let predicate = match reason {
        "global_limit" => "1",
        "heavy_limit" => "h.heavy",
        "full_limit" => "h.full_check",
        "project_limit" => "h.project=q.project",
        "project_heavy_limit" => "h.project=q.project AND h.heavy",
        "project_full_limit" => "h.project=q.project AND h.full_check",
        _ => return Ok(Vec::new()),
    };
    let mut statement = db.prepare(&format!(
        "SELECT h.request_id FROM scheduler_tasks q, scheduler_tasks h
         WHERE q.request_id=? AND h.status IN ('admitted','running','quarantined')
         AND {predicate} ORDER BY h.request_id"
    ))?;
    let ids = statement.query_map([id], |r| r.get(0))?;
    Ok(ids.collect::<Result<Vec<_>, _>>()?)
}

fn resource_blockers(db: &Connection, keys: &[String]) -> R<Vec<i64>> {
    let mut statement = db.prepare(
        "SELECT request_id,resources FROM scheduler_tasks
         WHERE status IN ('admitted','running','quarantined') ORDER BY request_id",
    )?;
    let mut rows = statement.query([])?;
    let mut ids = Vec::new();
    while let Some(row) = rows.next()? {
        let held = serde_json::from_str::<Vec<String>>(&row.get::<_, String>(1)?)?;
        if super::conflicts(&held, keys) {
            ids.push(row.get(0)?);
        }
    }
    Ok(ids)
}

pub fn explain(home: &Path, id: i64) -> R<Value> {
    let mut db = existing(home)?.ok_or("Queue request not found")?;
    let tx = db.transaction()?;
    let (task, status, run, mut reason) = tx
        .query_row(
            "SELECT task,status,run_id,reason FROM scheduler_tasks
             WHERE request_id=? AND status!='cancelled'",
            [id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, Option<i64>>(2)?,
                    row.get::<_, Option<String>>(3)?,
                ))
            },
        )
        .optional()?
        .ok_or("Queue request not found")?;
    if status == "queued" && super::paused(&tx)? {
        reason = Some("paused".to_owned());
    }
    let code = reason.as_deref().unwrap_or_default();
    let mut summary = format!("Request {id} ({task}) is {status}.");
    let mut ids = Vec::new();
    let mut services = Vec::new();
    if status == "queued" || status == "quarantined" {
        summary.push(' ');
        summary.push_str(explanation(code));
        if status == "queued" {
            if code == "resource_conflict" {
                let raw: String = tx.query_row(
                    "SELECT resources FROM scheduler_tasks WHERE request_id=?",
                    [id],
                    |r| r.get(0),
                )?;
                let keys = serde_json::from_str::<Vec<String>>(&raw)?;
                ids = resource_blockers(&tx, &keys)?;
                services = super::service::durable(&tx)?.blocking_services(&keys);
            } else {
                ids = blockers(&tx, id, code)?;
            }
            if !ids.is_empty() {
                summary.push_str(&format!(" Blocking requests {ids:?}."));
            }
            for service in &services {
                summary.push_str(&format!(
                    " Blocking service {:.12} in checkout {:.12}.",
                    service["service"].as_str().unwrap(),
                    service["checkout"].as_str().unwrap()
                ));
            }
        }
    }
    let mut report = json!({
        "schema_version":1,"request_id":id,"task":task,"status":status,"run_id":run,
        "reason":reason,"summary":summary,"blocking_request_ids":ids
    });
    if !services.is_empty() {
        report["blocking_services"] = Value::Array(services);
    }
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::timeline::Timeline;
    use std::{fs, os::unix::fs::symlink};
    use tempfile::tempdir;

    #[test]
    fn inspection_never_initializes_or_upgrades_state() -> R<()> {
        let project = tempdir()?;
        let root = project.path();
        let home = root.join("unused");
        let initial = status(&home, root)?;
        assert!(initial.get("services").is_none());
        assert_eq!(initial["schema_version"], 1);
        assert_eq!(initial["enabled"], false);
        assert_eq!(initial["budgets"]["cpu_millicores"]["limit"], Value::Null);
        assert_eq!(doctor(&home, root)?["ok"], true);
        assert!(explain(&home, 1).is_err());
        assert!(!home.exists());
        let timeline = Timeline::open(&home)?;
        timeline.0.execute_batch("PRAGMA user_version=1")?;
        assert_eq!(status(&home, root)?, initial);
        assert_eq!(doctor(&home, root)?["ok"], true);
        assert_eq!(
            timeline
                .0
                .pragma_query_value(None, "user_version", |r| r.get::<_, u64>(0))?,
            1
        );
        assert!(!home.join("heavy.lock").exists());
        Ok(())
    }

    #[test]
    fn legacy_queue_explains_blockers_without_disclosing_keys_or_recovering() -> R<()> {
        let dir = tempdir()?;
        let home = dir.path();
        let timeline = Timeline::open(home)?;
        timeline.0.execute_batch(
            "CREATE TABLE scheduler_tasks(request_id INTEGER PRIMARY KEY, owner, task, project,
                heavy, full_check, resources, status, run_id, reason);
             INSERT INTO scheduler_tasks VALUES
             (1,'111111111111111111111111','test','a',1,0,'[\"private\"]','running',10,NULL),
             (2,'222222222222222222222222','test','b',1,1,'[]','quarantined',NULL,'surviving_worker'),
             (3,'333333333333333333333333','test','a',1,0,'[\"private\"]','queued',NULL,'resource_conflict');
             PRAGMA user_version=3;"
        )?;
        let report = status(home, home)?;
        assert!(report.get("services").is_none());
        assert_eq!(report["queued"], 1);
        assert_eq!(
            report["slots"]["heavy"],
            json!({"used":2,"limit":1,"available":0})
        );
        let report = doctor(home, home)?;
        assert_eq!(report["ok"], false);
        assert_eq!(report["stale_request_ids"], json!([1, 2, 3]));
        assert_eq!(report["policy_conflict_request_ids"], json!([]));
        assert_eq!(explain(home, 1)?["run_id"], 10);
        let report = explain(home, 3)?;
        assert_eq!(report["reason"], "resource_conflict");
        assert_eq!(report["blocking_request_ids"], json!([1]));
        assert!(!report.to_string().contains("private"));
        for (reason, ids) in [
            ("project_heavy_limit", json!([1])),
            ("heavy_limit", json!([1, 2])),
            ("full_limit", json!([2])),
            ("memory_pressure", json!([])),
        ] {
            timeline.0.execute(
                "UPDATE scheduler_tasks SET reason=? WHERE request_id=3",
                [reason],
            )?;
            let report = explain(home, 3)?;
            assert_eq!(report["reason"], reason);
            assert_eq!(report["blocking_request_ids"], ids);
        }
        assert!(timeline
            .0
            .prepare("SELECT policy_json FROM scheduler_tasks")
            .is_err());
        Ok(())
    }

    #[test]
    fn doctor_reports_invalid_config_and_unsafe_locks_even_without_a_queue() -> R<()> {
        let dir = tempdir()?;
        let project = tempdir()?;
        let home = dir.path();
        let config = home.join("config.json");
        fs::write(&config, r#"{"private-setting":1}"#)?;
        let report = doctor(home, project.path())?;
        assert_eq!(report["configuration_valid"], false);
        assert_eq!(report["ok"], false);
        assert!(!report.to_string().contains("private-setting"));
        fs::remove_file(config)?;
        let lock = super::super::legacy(home)?;
        lock.try_lock()?;
        assert_eq!(status(home, project.path())?["legacy_lock_busy"], true);
        assert_eq!(doctor(home, project.path())?["legacy_lock_busy"], true);
        drop(lock);
        let path = home.join("heavy.lock");
        fs::remove_file(&path)?;
        symlink(project.path(), path)?;
        assert_eq!(doctor(home, project.path())?["ok"], false);
        assert!(status(home, project.path()).is_err());
        assert!(!home.join("timeline.sqlite3").exists());
        Ok(())
    }

    #[test]
    fn adaptive_status_counts_only_reservations_and_doctor_detects_policy_drift() -> R<()> {
        let dir = tempdir()?;
        let project = tempdir()?;
        let (home, root) = (dir.path(), project.path());
        let path = home.join("config.json");
        fs::write(
            &path,
            r#"{"scheduler":{"enabled":true,"strategy":"adaptive"}}"#,
        )?;
        let policy = config::resolve(home, root, "build", None, None)?;
        let plan = Plan::for_task(&policy, false, false)?.unwrap();
        let mut req = super::super::tests::request("x", false, false, &[]);
        req.plan = Some(plan);
        let permit = super::super::acquire(home, req, || Ok(false))?.unwrap();
        let report = status(home, root)?;
        assert_eq!(report["enabled"], true);
        assert_eq!(report["strategy"], "adaptive");
        assert_eq!(
            report["budgets"]["cpu_millicores"]["reserved"],
            plan.demand.millicores
        );
        assert_eq!(
            report["budgets"]["memory_mib"]["available"],
            plan.memory_limit - plan.demand.memory_mib
        );
        assert_eq!(doctor(home, root)?["ok"], true);
        fs::remove_file(path)?;
        let report = doctor(home, root)?;
        assert_eq!(report["ok"], false);
        assert_eq!(report["policy_conflict_request_ids"], json!([permit.id]));
        drop(permit);
        assert_eq!(doctor(home, root)?["ok"], true);
        Ok(())
    }
}
