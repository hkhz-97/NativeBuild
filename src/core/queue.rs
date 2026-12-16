//! One SQLite row contains a request's entire claim set.
//! Only admitted, running and quarantined rows consume capacity.
use super::lease::{self, Lease, State, Wake};
use super::trace::{self, Phase};
use crate::timeline::{now_ms, Timeline, LOCK_WAIT};
use crate::R;
use rusqlite::{params, Connection, OptionalExtension, Transaction, TransactionBehavior};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::fs::{File, TryLockError};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::time::{Duration, Instant};

mod adaptive;
mod budget;
pub mod cli;
mod controls;
pub mod diagnostics;
use controls::{paused, priority_name};
pub use controls::{reprioritize, set_paused, Busy};
pub mod policy;
pub use budget::Plan;
use budget::{Demand, Snapshot};

#[derive(Clone)]
pub struct Request {
    pub plan: Option<Plan>,
    pub order: policy::Order,
    pub project: String,
    pub task: String,
    pub heavy: bool,
    pub full: bool,
    pub keys: Vec<String>,
    pub concurrent: u64,
    pub max_heavy: u64,
    pub max_full: u64,
    pub per_project: u64,
    pub project_heavy: u64,
    pub project_full: u64,
    pub max_pending: u64,
    pub timeout: Duration,
}

pub struct Permit {
    pub db: Rc<Timeline>,
    pub id: i64,
    pub waited: Duration,
    pub lease: Lease,
    home: PathBuf,
    request: Request,
    last_reason: Option<&'static str>,
    queued: Duration,
    blocked_since: Option<Instant>,
    admitted_at_ms: i64,
}

#[derive(Default)]
struct Slots {
    total: u64,
    heavy: u64,
    full: u64,
}

impl Slots {
    fn release_heavy(&mut self) {
        self.total -= 1;
        self.heavy -= 1;
    }

    fn release_full(&mut self) {
        self.full -= 1;
        self.release_heavy();
    }

    fn add(&mut self, holder: &Holder) {
        self.total += 1;
        self.heavy += u64::from(holder.heavy);
        self.full += u64::from(holder.full);
    }
}

struct Holder {
    demand: Demand,
    project: String,
    heavy: bool,
    full: bool,
    keys: Vec<String>,
}

#[derive(Default)]
struct Occupancy {
    reserved: Demand,
    host: Option<Snapshot>,
    global: Slots,
    projects: HashMap<String, Slots>,
    holders: Vec<Holder>,
}

impl Occupancy {
    fn active(tx: &Connection) -> R<Self> {
        let mut used = Self::default();
        let mut stmt = tx.prepare_cached(
            "SELECT project,heavy,full_check,resources,millicores,memory_mib FROM scheduler_tasks
             WHERE status IN ('admitted','running','quarantined')",
        )?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            used.add(Holder {
                demand: Demand {
                    millicores: row.get(4)?,
                    memory_mib: row.get(5)?,
                },
                project: row.get(0)?,
                heavy: row.get(1)?,
                full: row.get(2)?,
                keys: serde_json::from_str(&row.get::<_, String>(3)?)?,
            });
        }
        Ok(used)
    }

    fn add(&mut self, holder: Holder) {
        self.reserved.add(holder.demand);
        for slots in [
            &mut self.global,
            self.projects.entry(holder.project.clone()).or_default(),
        ] {
            slots.add(&holder);
        }
        self.holders.push(holder);
    }

    fn reason(&self, req: &Request) -> Option<&'static str> {
        let empty = Slots::default();
        let local = self.projects.get(&req.project).unwrap_or(&empty);
        if self.global.total >= req.concurrent {
            Some("global_limit")
        } else if req.heavy && self.global.heavy >= req.max_heavy {
            Some("heavy_limit")
        } else if req.full && self.global.full >= req.max_full {
            Some("full_limit")
        } else if local.total >= req.per_project {
            Some("project_limit")
        } else if req.heavy && local.heavy >= req.project_heavy {
            Some("project_heavy_limit")
        } else if req.full && local.full >= req.project_full {
            Some("project_full_limit")
        } else if self
            .holders
            .iter()
            .any(|h| h.keys.iter().any(|k| req.keys.contains(k)))
        {
            Some("resource_conflict")
        } else if let Some(plan) = req.plan {
            plan.exceeded(self.reserved).or_else(|| {
                let host = self.host.as_ref()?;
                if !host
                    .state
                    .fits(host.now, self.reserved.memory_mib, plan.demand.memory_mib)
                {
                    Some("memory_reserve")
                } else if req.heavy {
                    host.state.reason(host.now, self.global.heavy)
                } else {
                    None
                }
            })
        } else {
            None
        }
    }
}

// All processes on the host share this time base. Wall time is only for display.
fn tick_ms() -> R<u64> {
    let mut time = nix::libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    if unsafe { nix::libc::clock_gettime(nix::libc::CLOCK_MONOTONIC, &mut time) } != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(time.tv_sec as u64 * 1000 + time.tv_nsec as u64 / 1_000_000)
}

fn pending_requests(db: &Connection, request: &Request) -> R<(Vec<policy::Candidate>, bool)> {
    let order = request.order;
    let mut stmt = db.prepare_cached(
        "SELECT request_id, enqueued_tick, turn, priority, project, heavy, full_check,
                resources, limits_json, policy_json IS NULL, millicores, memory_mib
         FROM scheduler_tasks WHERE status='queued'",
    )?;
    let mut rows = stmt.query([])?;
    let mut queued = Vec::new();
    let mut mixed = false;
    while let Some(row) = rows.next()? {
        mixed |= row.get::<_, bool>(9)?;
        let [concurrent, max_heavy, max_full, per_project, project_heavy, project_full] =
            serde_json::from_str::<[u64; 6]>(&row.get::<_, String>(8)?)?;
        let demand = Demand {
            millicores: row.get(10)?,
            memory_mib: row.get(11)?,
        };
        queued.push(policy::Candidate {
            id: row.get(0)?,
            tick: row.get(1)?,
            turn: row.get(2)?,
            req: Request {
                plan: request.plan.map(|plan| Plan { demand, ..plan }),
                order: policy::Order {
                    priority: row.get::<_, u8>(3)?.min(order.ceiling),
                    ..order
                },
                project: row.get(4)?,
                heavy: row.get(5)?,
                full: row.get(6)?,
                keys: serde_json::from_str(&row.get::<_, String>(7)?)?,
                concurrent,
                max_heavy,
                max_full,
                per_project,
                project_heavy,
                project_full,
                task: String::new(),
                max_pending: 0,
                timeout: Duration::ZERO,
            },
        });
    }
    Ok((queued, mixed))
}

fn legacy_busy(lock: &File) -> R<bool> {
    match lock.try_lock_shared() {
        Ok(()) => {
            lock.unlock()?;
            Ok(false)
        }
        Err(TryLockError::WouldBlock) => Ok(true),
        Err(TryLockError::Error(err)) => Err(err.into()),
    }
}

fn immediate(db: &Timeline) -> R<Transaction<'_>> {
    Ok(Transaction::new_unchecked(
        &db.0,
        TransactionBehavior::Immediate,
    )?)
}

fn legacy(home: &Path) -> R<File> {
    let file = File::options()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .mode(0o600)
        .custom_flags(nix::libc::O_NONBLOCK | nix::libc::O_NOFOLLOW)
        .open(home.join("heavy.lock"))?;
    let meta = file.metadata()?;
    if !meta.is_file() || meta.nlink() != 1 || meta.uid() != unsafe { nix::libc::geteuid() } {
        return Err("Expected private scheduler lock".into());
    }
    Ok(file)
}

enum Decision {
    Granted,
    Blocked(&'static str),
    Refresh,
    Cancelled,
}

fn admission_result<T>(result: R<T>, timeout: Duration) -> R<T> {
    let Err(error) = &result else { return result };
    let code = error
        .downcast_ref::<rusqlite::Error>()
        .and_then(|e| e.sqlite_error_code());
    if matches!(
        code,
        Some(rusqlite::ErrorCode::DatabaseBusy | rusqlite::ErrorCode::DatabaseLocked)
    ) {
        if timeout.is_zero() {
            return Err(Busy("scheduler_lock").into());
        }
        if timeout <= LOCK_WAIT {
            return Err("Scheduler queue timeout".into());
        }
    }
    result
}

pub fn acquire(
    home: &Path,
    request: Request,
    cancelled: impl Fn() -> R<bool>,
) -> R<Option<Permit>> {
    let _admission = trace::enter(Phase::Admission);
    if request.full && !request.heavy {
        return Err("A full check also requires a heavy slot".into());
    }
    if let Some(reason) = Occupancy::default().reason(&request) {
        return Err(format!("Scheduler request can never fit ({reason})").into());
    }
    if cancelled()? {
        return Ok(None);
    }
    let started = Instant::now();
    let db = admission_result(
        Timeline::with_queue_wait(home, request.timeout),
        request.timeout,
    )?;
    let mut permit = Permit {
        db: Rc::new(db),
        id: 0,
        waited: Duration::ZERO,
        lease: Lease::new(home)?,
        last_reason: None,
        queued: Duration::ZERO,
        blocked_since: None,
        admitted_at_ms: 0,
        home: home.to_owned(),
        request,
    };
    if permit.wait(started, cancelled)? {
        Ok(Some(permit))
    } else {
        Ok(None)
    }
}

impl Permit {
    pub fn record_wait(&self, details: &mut Value) {
        details["request_id"] = json!(self.id);
        details["priority"] = json!(priority_name(self.request.order.priority).ok());
        details["queue_ms"] = json!(self.waited.as_millis() as u64);
        details["queued_ms"] = json!(self.queued.as_millis() as u64);
        details["admitted_at_ms"] = json!(self.admitted_at_ms);
        details["wait_reason"] = json!(self.last_reason);
        if let Some(decision) = self.adaptive_details() {
            details["adaptive"] = decision;
        }
    }

    pub fn adaptive_details(&self) -> Option<Value> {
        let demand = self.request.plan?.demand;
        Some(
            json!({"millicores": demand.millicores, "memory_mib": demand.memory_mib,
                    "wait_reason": self.last_reason}),
        )
    }

    fn reason(&self, db: &Connection, used: &Occupancy) -> R<Option<&'static str>> {
        if let Some(reason) = used.reason(&self.request) {
            return Ok(Some(reason));
        }
        let (mut queued, mixed) = pending_requests(db, &self.request)?;
        if queued.is_empty() {
            return Ok(None);
        }
        // Earlier schema 3 clients yield to an eligible lower ID. A different
        // winner here can leave each side waiting for the other indefinitely.
        if mixed {
            let id = if self.id == 0 { i64::MAX } else { self.id };
            let before = queued.iter().any(|c| {
                c.id < id && (!c.req.heavy || self.request.heavy) && used.reason(&c.req).is_none()
            });
            return Ok(before.then_some("queue_order"));
        }
        let now = tick_ms()?;
        // A new arrival competes before it gets a durable ID, including on the
        // immediate-grant path. A tie must favor a registered request.
        let id = if self.id == 0 {
            let turn = queued
                .iter()
                .max_by_key(|c| (c.req.project == self.request.project, c.turn))
                .map_or(0, |c| c.turn);
            queued.push(policy::Candidate {
                id: i64::MAX,
                tick: now,
                turn,
                req: self.request.clone(),
            });
            i64::MAX
        } else {
            self.id
        };
        // A legacy exclusive owner can block heavy work without a queue row.
        let busy = !self.request.heavy
            && queued.iter().any(|c| c.req.heavy)
            && legacy_busy(&legacy(&self.home)?)?;
        Ok((policy::select(used, &queued, now, busy) != Some(id)).then_some("queue_order"))
    }

    fn project_turn(&self, db: &Connection) -> R<i64> {
        Ok(db.query_row(
            "SELECT COALESCE(MAX(CASE WHEN project=? THEN turn END), MAX(turn), 0)
             FROM scheduler_tasks WHERE status='queued'",
            [&self.request.project],
            |r| r.get(0),
        )?)
    }

    fn check_space(&self, tx: &Connection) -> R<()> {
        let pending: u64 = tx.query_row(
            "SELECT COUNT(*) FROM scheduler_tasks WHERE status='queued' AND request_id<>?",
            [self.id],
            |r| r.get(0),
        )?;
        if pending >= self.request.max_pending {
            return Err("Scheduler queue is full".into());
        }
        Ok(())
    }

    fn still_queued(&self, db: &Connection) -> R<bool> {
        Ok(db
            .prepare_cached(
                "SELECT EXISTS(SELECT 1 FROM scheduler_tasks q LEFT JOIN runs r USING(run_id)
             WHERE q.request_id=?1 AND q.owner=?2 AND q.status='queued'
             AND (q.run_id IS NULL OR (r.status='running' AND r.stop_requested=0)))",
            )?
            .query_row(params![self.id, self.lease.key()], |r| r.get(0))?)
    }

    fn attempt(&mut self, legacy: Option<&File>, started: Instant) -> R<Decision> {
        let req = &self.request;
        let mut observation = Snapshot::capture(&self.db.0, req.plan)?;
        let mut tx = immediate(&self.db)?;
        let new = self.id == 0;
        let rules = new.then(|| {
            let mut rules = json!([req.order.fair, req.order.ceiling, req.order.interval_ms]);
            if let Some(plan) = req.plan {
                rules.as_array_mut().unwrap().push(plan.key());
            }
            rules.to_string()
        });
        let empty = new
            && !tx.query_row("SELECT EXISTS(SELECT 1 FROM scheduler_tasks)", [], |r| {
                r.get::<_, bool>(0)
            })?;
        if !empty {
            if new {
                // Probe owners outside the transaction, then recheck the current claims.
                tx.rollback()?;
                recover_if_leader(&self.db, &self.home, None)?;
                if let Some(sample) = &observation {
                    if !sample.fresh(tick_ms()?) {
                        observation = Snapshot::capture(&self.db.0, req.plan)?;
                    }
                }
                tx = immediate(&self.db)?;
                if tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM scheduler_tasks
                     WHERE status!='cancelled' AND (policy_json<>? OR (? AND policy_json IS NULL)))",
                    params![rules,req.plan.is_some()],
                    |r| r.get::<_, bool>(0),
                )? {
                    return Err("Scheduler ordering changed. Drain existing requests first.".into());
                }
            } else if !self.still_queued(&tx)? {
                return Ok(Decision::Cancelled);
            }
        }
        let suspended = paused(&tx)?;
        let mut used = if empty || suspended {
            Occupancy::default()
        } else {
            Occupancy::active(&tx)?
        };
        if let Some(plan) = req.plan.filter(|_| !suspended) {
            let Some(snapshot) = Snapshot::refresh(&tx, plan, used.global.total == 0, observation)?
            else {
                return Ok(Decision::Refresh);
            };
            used.host = Some(snapshot);
        }
        let mut reason = if suspended {
            Some("paused")
        } else if empty {
            used.reason(req)
        } else {
            self.reason(&tx, &used)?
        };
        if reason.is_none() {
            if let Some(lock) = legacy {
                match lock.try_lock_shared() {
                    Ok(()) => (),
                    Err(TryLockError::WouldBlock) => reason = Some("legacy_lock"),
                    Err(TryLockError::Error(err)) => return Err(err.into()),
                }
            }
        }
        if req.timeout.is_zero() {
            if let Some(reason) = reason {
                return Err(Busy(reason).into());
            }
        } else if started.elapsed() >= req.timeout {
            return Err("Scheduler queue timeout".into());
        }
        let when = now_ms()?;
        let admitted = reason.is_none().then_some(when);
        let mut id = self.id;
        if new {
            if reason.is_some() {
                self.check_space(&tx)?;
            }
            let turn = if reason.is_some() && !empty && req.order.fair {
                self.project_turn(&tx)?
            } else {
                0
            };
            let limits = [
                req.concurrent,
                req.max_heavy,
                req.max_full,
                req.per_project,
                req.project_heavy,
                req.project_full,
            ];
            let demand = req.plan.map(|p| p.demand).unwrap_or_default();
            tx.execute(
                "INSERT INTO scheduler_tasks(owner,task,project,heavy,full_check,resources,limits_json,
                      queued_at_ms,admitted_at_ms,status,reason,priority,enqueued_tick,turn,policy_json,
                      millicores,memory_mib)
                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                params![
                    self.lease.key(), req.task, req.project, req.heavy, req.full,
                    serde_json::to_string(&req.keys)?, serde_json::to_string(&limits)?,
                    when, admitted, if reason.is_some() { "queued" } else { "admitted" }, reason,
                    req.order.priority, tick_ms()?, turn, rules,
                    demand.millicores, demand.memory_mib,
                ],
            )?;
            id = tx.last_insert_rowid();
        } else {
            tx.execute(
                "UPDATE scheduler_tasks SET
                    status=CASE WHEN ?1 IS NOT NULL THEN 'queued'
                                WHEN run_id IS NULL THEN 'admitted' ELSE 'running' END,
                    reason=?1, admitted_at_ms=?2
                 WHERE request_id=?3 AND (reason IS NOT ?1 OR ?1 IS NULL)",
                params![reason, admitted, self.id],
            )?;
        }
        if !empty && reason.is_none() && req.order.fair {
            // Rotate the pending project before another client can claim a slot.
            tx.execute(
                "UPDATE scheduler_tasks SET turn=(
                 SELECT MAX(turn)+1 FROM scheduler_tasks WHERE status='queued')
                 WHERE status='queued' AND project=?",
                [&req.project],
            )?;
        }
        if !new && reason.is_none() {
            // A live edit may have changed the base priority since enqueue.
            self.request.order.priority = tx.query_row(
                "SELECT priority FROM scheduler_tasks WHERE request_id=?",
                [self.id],
                |r| r.get(0),
            )?;
        }
        tx.commit()?;
        self.id = id;
        if let Some(reason) = reason {
            self.blocked_since.get_or_insert_with(Instant::now);
            self.last_reason = Some(reason);
            return Ok(Decision::Blocked(reason));
        }
        self.admitted_at_ms = when;
        if let Some(lock) = legacy {
            self.lease.share(lock)?;
        }
        if !new {
            lease::notify(&self.home);
        }
        Ok(Decision::Granted)
    }

    fn wait(&mut self, started: Instant, cancelled: impl Fn() -> R<bool>) -> R<bool> {
        let result = self.wait_for_grant(started, cancelled);
        if let Some(since) = self.blocked_since.take() {
            self.queued += since.elapsed();
        }
        // Only admission has a scheduler deadline. Timeline writes and cleanup
        // after a grant retain the ordinary SQLite lock wait.
        self.db.0.busy_timeout(LOCK_WAIT)?;
        admission_result(result, self.request.timeout)
    }

    fn limit_lock_wait(&self, started: Instant) -> R<()> {
        let remaining = self.request.timeout.saturating_sub(started.elapsed());
        self.db.0.busy_timeout(remaining.min(LOCK_WAIT))?;
        Ok(())
    }

    fn wait_for_grant(&mut self, started: Instant, cancelled: impl Fn() -> R<bool>) -> R<bool> {
        let legacy = self.request.heavy.then(|| legacy(&self.home)).transpose()?;
        let mut wake = None;
        let mut last_recovery = Instant::now();
        loop {
            if cancelled()? {
                return Ok(false);
            }
            self.limit_lock_wait(started)?;
            let registered = match self.attempt(legacy.as_ref(), started)? {
                Decision::Granted => {
                    self.waited += started.elapsed();
                    return Ok(!cancelled()?);
                }
                Decision::Cancelled => return Ok(false),
                Decision::Refresh if self.request.timeout.is_zero() => {
                    return Err(Busy("telemetry_refresh").into());
                }
                Decision::Refresh if started.elapsed() >= self.request.timeout => {
                    return Err("Scheduler queue timeout".into());
                }
                Decision::Refresh => continue,
                Decision::Blocked(reason) => reason,
            };
            // Subscribe before checking the state again. A notification is only
            // a hint. Never let every awakened waiter race for a SQLite write.
            if wake.is_none() {
                wake = Some(Wake::new(&self.home)?);
            }
            let mut reason = registered;
            let mut reason_changed = Instant::now();
            let mut observed = None;
            let mut checked_at = Instant::now();
            let mut interval = if reason == "legacy_lock" { 25 } else { 150 };
            loop {
                if cancelled()? {
                    return Ok(false);
                }
                let remaining = self.request.timeout.saturating_sub(started.elapsed());
                if remaining.is_zero() {
                    return Err("Scheduler queue timeout".into());
                }
                self.limit_lock_wait(started)?;
                // Static blockers can alternate with queue order on every grant.
                // Persist a stable change once instead of causing a burst of
                // writes from every waiter. Eligibility is always checked live.
                if reason != registered && reason_changed.elapsed() >= Duration::from_millis(150) {
                    break;
                }
                if last_recovery.elapsed() >= Duration::from_millis(300) {
                    // data_version only counts writes on *other* connections.
                    let changes = self.db.0.total_changes();
                    recover_if_leader(&self.db, &self.home, Some(self.lease.key()))?;
                    if self.db.0.total_changes() != changes {
                        observed = None;
                    }
                    last_recovery = Instant::now();
                }
                let revision: i64 = self
                    .db
                    .0
                    .prepare_cached("PRAGMA data_version")?
                    .query_row([], |row| row.get(0))?;
                // Aging, host pressure and legacy lock changes need no queue write.
                let adaptive = self.request.plan.is_some()
                    && matches!(
                        reason,
                        "queue_order"
                            | "cpu_pressure"
                            | "memory_pressure"
                            | "memory_reserve"
                            | "swap_growth"
                            | "telemetry_unavailable"
                            | "recovery"
                    );
                if observed != Some(revision)
                    || (adaptive && checked_at.elapsed() >= Duration::from_millis(interval))
                    || (reason == "queue_order"
                        && checked_at.elapsed() >= Duration::from_millis(150)
                        && !legacy
                            .as_ref()
                            .map(legacy_busy)
                            .transpose()?
                            .unwrap_or(false))
                {
                    checked_at = Instant::now();
                    if !self.still_queued(&self.db.0)? {
                        return Ok(false);
                    }
                    if paused(&self.db.0)? {
                        if reason != "paused" {
                            break;
                        }
                    } else if reason != "legacy_lock" {
                        // A slot can open while another request still ranks
                        // first. The next change in rank may be due to age alone.
                        let host = self
                            .request
                            .plan
                            .map(|plan| Snapshot::read(&self.db.0, plan))
                            .transpose()?;
                        if let Some(sample) = host.as_ref().filter(|_| adaptive) {
                            interval = sample.state.next_sample_ms(sample.now).min(150);
                            if interval == 0 {
                                break;
                            }
                        }
                        let mut used = Occupancy::active(&self.db.0)?;
                        used.host = host;
                        let Some(current) = self.reason(&self.db.0, &used)? else {
                            break;
                        };
                        if reason != current {
                            if self.request.plan.is_some() || reason == "paused" {
                                break;
                            }
                            reason_changed = Instant::now();
                            reason = current;
                            self.last_reason = Some(current);
                        }
                    }
                    observed = Some(revision);
                }
                if reason == "legacy_lock" && !legacy_busy(legacy.as_ref().expect("heavy lock"))? {
                    break;
                }
                let _sleep = trace::enter(Phase::Wait);
                let mut delay = Duration::from_millis(interval);
                if adaptive {
                    delay = delay.saturating_sub(checked_at.elapsed());
                }
                Wake::wait(wake.as_mut().unwrap(), remaining.min(delay))?;
            }
        }
    }

    pub fn start(&self, project: &str, hash: &str, task: &str, details: &Value) -> R<i64> {
        let tx = immediate(&self.db)?;
        let id = self.db.start(project, hash, task, details)?;
        if tx.execute(
            "UPDATE scheduler_tasks SET status='running',run_id=?1
             WHERE request_id=?2 AND owner=?3 AND status='admitted'",
            params![id, self.id, self.lease.key()],
        )? != 1
        {
            return Err("Scheduler grant unavailable".into());
        }
        tx.commit()?;
        Ok(id)
    }

    pub fn promote(&mut self, worktree_key: String, cancelled: impl Fn() -> R<bool>) -> R<bool> {
        if cancelled()? {
            return Ok(false);
        }
        if self.request.heavy {
            return Ok(true);
        }
        let _admission = trace::enter(Phase::Admission);
        let started = Instant::now();
        self.limit_lock_wait(started)?;
        let result = self.queue_promotion(worktree_key);
        self.db.0.busy_timeout(LOCK_WAIT)?;
        if !admission_result(result, self.request.timeout)? {
            return Ok(false);
        }
        self.blocked_since = Some(Instant::now());
        self.wait(started, cancelled)
    }

    fn queue_promotion(&mut self, worktree_key: String) -> R<bool> {
        let mut keys = self.request.keys.clone();
        keys.push(worktree_key);
        let tx = immediate(&self.db)?;
        if tx.execute(
            "UPDATE scheduler_tasks SET status='queued',heavy=1,queued_at_ms=?1,resources=?4,
                admitted_at_ms=NULL,reason='broad_fallback',enqueued_tick=?5,turn=?6
             WHERE request_id=?2 AND owner=?3 AND status='running'
               AND EXISTS(SELECT 1 FROM runs WHERE runs.run_id=scheduler_tasks.run_id
                          AND stop_requested=0 AND status='running')",
            params![
                now_ms()?,
                self.id,
                self.lease.key(),
                serde_json::to_string(&keys)?,
                tick_ms()?,
                self.project_turn(&tx)?
            ],
        )? != 1
        {
            return Ok(false);
        }
        self.check_space(&tx)?;
        tx.commit()?;
        self.request.keys = keys;
        self.request.heavy = true;
        lease::notify(&self.home);
        Ok(true)
    }
}

impl Drop for Permit {
    fn drop(&mut self) {
        if self.id == 0 {
            return;
        }
        let _cleanup = trace::enter(Phase::Cleanup);
        if let Err(e) = self.release() {
            eprintln!("Scheduler cleanup deferred: {e}");
        }
    }
}

impl Permit {
    fn release(&mut self) -> R<()> {
        let mut state = self.lease.retire()?;
        // A concurrent fork retains the owner's close-on-exec descriptor until
        // exec. Recheck briefly and never free a claim without proof of exit.
        for delay in [250, 500, 1000, 2000, 4000, 8000] {
            if state != State::Active {
                break;
            }
            std::thread::sleep(Duration::from_micros(delay));
            state = lease::probe(&self.home, self.lease.key())?;
        }
        reconcile(&self.db, &self.home, self.lease.key(), state)
    }
}

fn reconcile(db: &Timeline, home: &Path, key: &str, state: State) -> R<()> {
    if state == State::Active {
        return Ok(());
    }
    let tx = immediate(db)?;
    tx.execute(
        "UPDATE runs SET status='failed',finished_at_ms=?1,elapsed_ms=max(0,?1-started_at_ms),
           details=json_set(COALESCE(details,'{}'),'$.interrupted',json('true'))
         WHERE run_id=(SELECT run_id FROM scheduler_tasks WHERE owner=?2) AND status='running'",
        params![now_ms()?, key],
    )?;
    let changed = if state == State::Orphaned {
        tx.execute(
            "UPDATE scheduler_tasks SET status='quarantined',reason='surviving_worker'
             WHERE owner=? AND status!='quarantined'",
            [key],
        )?
    } else {
        tx.execute("DELETE FROM scheduler_tasks WHERE owner=?", [key])?
    };
    tx.commit()?;
    if state == State::Gone {
        lease::remove(home, key)?;
    }
    if changed > 0 {
        lease::notify(home);
    }
    Ok(())
}

// The oldest waiting owner probes the others. If it disappears, the next
// waiter can recover it even without an intervening database write.
fn recover_if_leader(db: &Timeline, home: &Path, owner: Option<&str>) -> R<()> {
    let first: Option<String> =
        db.0.prepare_cached(
            "SELECT owner FROM scheduler_tasks WHERE status='queued' ORDER BY request_id LIMIT 1",
        )?
        .query_row([], |row| row.get(0))
        .optional()?;
    if let Some(first) = first {
        if owner != Some(&first) && lease::probe(home, &first)? == State::Active {
            return Ok(());
        }
    }
    recover(db, home)
}

pub fn recover(db: &Timeline, home: &Path) -> R<()> {
    // Do not hold a SQLite transaction or an open cursor during OS probes.
    let owners =
        db.0.prepare_cached("SELECT owner,status FROM scheduler_tasks")?
            .query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)))?
            .collect::<Result<Vec<_>, _>>()?;
    for (key, status) in owners {
        let state = lease::probe(home, &key)?;
        if state == State::Gone || (state == State::Orphaned && status != "quarantined") {
            reconcile(db, home, &key, state)?;
        }
    }
    Ok(())
}

fn existing(home: &Path) -> R<Option<Timeline>> {
    if !home.join("timeline.sqlite3").try_exists()? {
        return Ok(None);
    }
    let db = Timeline::open(home)?;
    Ok(db.has_queue()?.then_some(db))
}

pub fn list(home: &Path) -> R<Value> {
    let Some(db) = existing(home)? else {
        return Ok(json!({"schema_version":1,"requests":[]}));
    };
    snapshot(&db, home)
}

fn snapshot(db: &Timeline, home: &Path) -> R<Value> {
    recover(db, home)?;
    // Read the control and live rows from the same snapshot.
    let tx = db.0.unchecked_transaction()?;
    let suspended = paused(&tx)?;
    let now = now_ms()?;
    let mut requests = Vec::new();
    let mut stmt = tx.prepare_cached(
        "SELECT * FROM scheduler_tasks WHERE status!='cancelled' ORDER BY request_id",
    )?;
    // Resolve column names once, including timelines from before NB-27.
    let priority = stmt.column_index("priority").ok();
    let id = stmt.column_index("request_id")?;
    let task = stmt.column_index("task")?;
    let project = stmt.column_index("project")?;
    let status_column = stmt.column_index("status")?;
    let run = stmt.column_index("run_id")?;
    let reason_column = stmt.column_index("reason")?;
    let queued_at = stmt.column_index("queued_at_ms")?;
    let admitted_at = stmt.column_index("admitted_at_ms")?;
    let heavy = stmt.column_index("heavy")?;
    let full = stmt.column_index("full_check")?;
    let mut rows = stmt.query([])?;
    while let Some(row) = rows.next()? {
        let queued = row.get::<_, i64>(queued_at)?;
        let admitted = row.get::<_, Option<i64>>(admitted_at)?;
        let status: String = row.get(status_column)?;
        let reason: Option<String> = if suspended && status == "queued" {
            Some("paused".into())
        } else {
            row.get(reason_column)?
        };
        let base = priority
            .map(|index| priority_name(row.get(index)?))
            .transpose()?;
        requests.push(json!({
            "request_id":row.get::<_,i64>(id)?,
            "task":row.get::<_,String>(task)?,
            "project":row.get::<_,String>(project)?,
            "status":status,"priority":base,
            "run_id":row.get::<_,Option<i64>>(run)?,
            "reason":reason,
            "queued_at_ms":queued,"admitted_at_ms":admitted,
            "queued_ms":(admitted.unwrap_or(now)-queued).max(0),
            "elapsed_ms":(now-queued).max(0),
            "heavy":row.get::<_,bool>(heavy)?,
            "full":row.get::<_,bool>(full)?,
        }));
    }
    let mut result = json!({"schema_version":1,"paused":suspended});
    result["requests"] = Value::Array(requests);
    Ok(result)
}

pub fn cancel(home: &Path, id: i64) -> R<Value> {
    let db = existing(home)?.ok_or("Queue request not found")?;
    let tx = immediate(&db)?;
    if tx.execute(
        "UPDATE scheduler_tasks SET status='cancelled' WHERE request_id=? AND status='queued'",
        [id],
    )? != 1
    {
        return Err("Request not found or no longer queued".into());
    }
    // A broad fallback can already have a run. Owner cancellation takes
    // precedence over a watch edit observed during the same wait.
    tx.execute(
        "UPDATE runs SET stop_requested=1 WHERE status='running'
        AND run_id=(SELECT run_id FROM scheduler_tasks WHERE request_id=?)",
        [id],
    )?;
    tx.commit()?;
    lease::notify(home);
    Ok(json!({"schema_version":1,"request_id":id,"status":"cancelled"}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        process::{Command, Stdio},
        thread,
    };
    use tempfile::tempdir;

    pub(super) fn request(project: &str, heavy: bool, full: bool, keys: &[&str]) -> Request {
        Request {
            plan: None,
            order: policy::Order::default(),
            project: project.to_owned(),
            task: "test".into(),
            heavy,
            full,
            keys: keys.iter().map(|s| s.to_string()).collect(),
            concurrent: 4,
            max_heavy: 2,
            max_full: 1,
            per_project: 2,
            project_heavy: 1,
            project_full: 1,
            timeout: Duration::ZERO,
            max_pending: 10,
        }
    }

    fn take(home: &Path, request: Request) -> R<Permit> {
        acquire(home, request, || Ok(false))?.ok_or("Unexpected cancellation".into())
    }

    fn blocked(home: &Path, req: Request, reason: &str) {
        let error = take(home, req)
            .err()
            .expect("Request should be blocked")
            .to_string();
        assert!(error.contains(reason), "Expected {reason}, got {error}");
    }

    fn pending(home: &Path) -> R<i64> {
        let start = Instant::now();
        loop {
            let report = list(home)?;
            if let Some(row) = report["requests"]
                .as_array()
                .unwrap()
                .iter()
                .find(|r| r["status"] == "queued")
            {
                return Ok(row["request_id"].as_i64().unwrap());
            }
            if start.elapsed() > Duration::from_secs(3) {
                return Err("No pending request".into());
            }
            thread::sleep(Duration::from_millis(5));
        }
    }

    #[test]
    fn incompatible_ordering_or_impossible_claims_never_join_the_queue() -> R<()> {
        let home = tempdir()?;
        let mut next = request("next", true, false, &[]);
        next.max_heavy = 0;
        blocked(home.path(), next, "can never fit");
        assert!(!home.path().join("timeline.sqlite3").exists());
        let first = take(home.path(), request("first", true, false, &[]))?;
        let mut fifo = request("next", true, false, &[]);
        fifo.order.fair = false;
        blocked(home.path(), fifo.clone(), "ordering changed");
        assert_eq!(list(home.path())?["requests"].as_array().unwrap().len(), 1);
        drop(first);
        drop(take(home.path(), fifo)?);
        assert_eq!(list(home.path())?["requests"], json!([]));
        Ok(())
    }

    #[test]
    fn allocation_is_atomic_across_projects_slots_resources_and_legacy_locks() -> R<()> {
        let tmp = tempdir()?;
        let home = tmp.path();
        let a = take(home, request("a", true, true, &["x", "y"]))?;
        blocked(
            home,
            request("b", false, false, &["y", "x"]),
            "resource_conflict",
        );
        blocked(
            home,
            request("b", false, false, &["z", "y"]),
            "resource_conflict",
        );
        let b = take(home, request("b", false, false, &["z"]))?;
        blocked(home, request("b", true, true, &[]), "full_limit");
        blocked(home, request("a", true, false, &[]), "project_heavy_limit");
        let c = take(home, request("b", true, false, &["w"]))?;
        blocked(home, request("d", true, false, &[]), "heavy_limit");
        blocked(home, request("b", false, false, &[]), "project_limit");
        let d = take(home, request("d", false, false, &[]))?;
        blocked(home, request("e", false, false, &[]), "global_limit");
        let lock = legacy(home)?;
        assert!(matches!(lock.try_lock(), Err(TryLockError::WouldBlock)));
        drop((a, b, c, d));
        lock.try_lock()?;
        blocked(home, request("a", true, false, &[]), "legacy_lock");
        let light = take(home, request("a", false, false, &[]))?;
        drop((lock, light));
        let _reverse = take(home, request("b", true, true, &["y", "x"]))?;
        Ok(())
    }

    #[test]
    fn cancellation_and_timeout_leave_no_partial_claims_or_history() -> R<()> {
        let d = tempdir()?;
        let home = d.path();
        let lock = legacy(home)?;
        lock.try_lock()?;
        let waiting = || Request {
            timeout: Duration::from_secs(3),
            ..request("a", true, false, &["x"])
        };
        thread::scope(|s| -> R<()> {
            let waiter = s.spawn(|| acquire(home, waiting(), || Ok(false)).unwrap().is_none());
            let id = pending(home)?;
            let independent = take(home, request("a", false, false, &["x"]))?;
            blocked(
                home,
                Request {
                    max_pending: 1,
                    ..waiting()
                },
                "full",
            );
            assert_eq!(cancel(home, id)?["status"], "cancelled");
            drop((lock, independent));
            assert!(waiter.join().unwrap());
            assert!(cancel(home, id).is_err());
            Ok(())
        })?;
        let active = take(home, waiting())?;
        assert!(cancel(home, active.id).is_err());
        let expiry = Request {
            timeout: Duration::from_millis(25),
            ..waiting()
        };
        blocked(home, expiry, "timeout");
        assert_eq!(list(home)?["requests"].as_array().unwrap().len(), 1);
        assert_eq!(active.db.history("a")?, json!([]));
        drop(active);
        assert_eq!(list(home)?["requests"], json!([]));
        Ok(())
    }

    #[test]
    fn fast_fallback_releases_all_claims_and_keeps_run_identity() -> R<()> {
        let d = tempdir()?;
        let home = d.path();
        let lock = legacy(home)?;
        lock.try_lock()?;
        let mut fast = take(
            home,
            Request {
                timeout: Duration::from_secs(4),
                ..request("a", false, false, &["x"])
            },
        )?;
        let id = fast.start("a", "hash", "fast", &json!({}))?;
        let request_id = fast.id;
        thread::scope(|s| -> R<()> {
            let thread = s.spawn(move || {
                assert_eq!(pending(home).unwrap(), request_id);
                // Allow SQLite writer contention while the promotion polls.
                // The legacy lock still prevents promotion until this succeeds.
                let other = take(
                    home,
                    Request {
                        timeout: Duration::from_secs(1),
                        ..request("a", false, false, &["x"])
                    },
                )
                .unwrap();
                drop(lock);
                thread::sleep(Duration::from_millis(35));
                drop(other);
            });
            assert!(fast.promote("checkout".into(), || Ok(false))?);
            thread.join().unwrap();
            Ok(())
        })?;
        let row = &list(home)?["requests"][0];
        assert_eq!(row["request_id"], request_id);
        assert_eq!(row["run_id"], id);
        assert_eq!(row["heavy"], true);
        assert_eq!(row["status"], "running");
        blocked(
            home,
            request("b", false, false, &["checkout"]),
            "resource_conflict",
        );
        blocked(home, request("a", true, false, &[]), "project_heavy_limit");
        assert!(fast.start("a", "hash", "fast", &json!({})).is_err());
        assert_eq!(fast.db.history("a")?.as_array().unwrap().len(), 1);
        fast.db.finish(id, "passed", Some(0), 100, &json!({}))?;
        drop(fast);
        assert_eq!(list(home)?["requests"], json!([]));
        Ok(())
    }

    #[test]
    fn queue_upgrade_is_opt_in_atomic_and_preserves_history() -> R<()> {
        let d = tempdir()?;
        let home = d.path();
        assert_eq!(list(home)?["requests"], json!([]));
        assert_eq!(home.read_dir()?.count(), 0);
        let db = Timeline::open(home)?;
        let id = db.start("a", "hash", "test", &json!({}))?;
        let old = db.finish(id, "passed", Some(0), 123, &json!({}))?;
        assert_eq!(list(home)?["requests"], json!([]));
        assert!(!db.has_queue()?);
        db.0.execute_batch("CREATE INDEX scheduler_status ON runs(status)")?;
        assert!(Timeline::with_queue(home).is_err());
        assert!(!db.has_queue()?);
        assert!(db.0.prepare("SELECT * FROM scheduler_tasks").is_err());
        assert_eq!(db.event(id)?, old);
        db.0.execute_batch("DROP INDEX scheduler_status")?;
        assert!(Timeline::with_queue(home)?.has_queue()?);
        assert_eq!(Timeline::open(home)?.event(id)?, old);
        Ok(())
    }

    #[test]
    fn worker_outliving_owner_keeps_slots_until_worker_exit() -> R<()> {
        let d = tempdir()?;
        let home = d.path();
        let a = take(home, request("a", true, true, &["x"]))?;
        let id = a.start("a", "hash", "verify", &json!({}))?;
        let mut command = Command::new("/bin/cat");
        command.stdin(Stdio::piped()).stdout(Stdio::null());
        a.lease.scope(|| lease::inherit(&mut command))?;
        let mut child = command.spawn()?;
        drop(command);
        drop(a);
        let report = list(home)?;
        assert_eq!(report["requests"][0]["status"], "quarantined");
        let old = Timeline::open(home)?.event(id)?;
        assert_eq!(old["status"], "failed");
        assert_eq!(old["details"]["interrupted"], true);
        blocked(home, request("b", true, true, &[]), "full_limit");
        assert!(child.wait()?.success());
        let _next = take(home, request("b", true, true, &["x"]))?;
        assert_eq!(Timeline::open(home)?.event(id)?, old);
        Ok(())
    }

    #[test]
    fn timed_recheck_recovers_abandoned_grant_without_another_request() -> R<()> {
        let d = tempdir()?;
        let home = d.path();
        let mut old = take(home, request("a", true, false, &["only"]))?;
        let id = old.start("a", "hash", "build", &json!({}))?;
        thread::scope(|s| -> R<()> {
            let thread = s.spawn(|| {
                let next = take(
                    home,
                    Request {
                        timeout: Duration::from_secs(3),
                        ..request("b", true, false, &["only"])
                    },
                )
                .unwrap();
                assert_eq!(next.db.event(id).unwrap()["details"]["interrupted"], true);
            });
            pending(home)?;
            // Simulate process death: kernel closes descriptors, no cleanup or notification.
            old.lease.retire()?;
            thread.join().unwrap();
            Ok(())
        })?;
        drop(old);
        assert_eq!(list(home)?["requests"], json!([]));
        Ok(())
    }

    #[test]
    fn failed_spawn_and_cancelled_grant_release_every_claim() -> R<()> {
        let tmp = tempdir()?;
        let home = tmp.path();
        let req = || request("a", true, true, &["x"]);
        let launch = || -> R<()> {
            let _slot = take(home, req())?;
            Command::new(home.join("missing")).spawn()?;
            Ok(())
        };
        assert!(launch().is_err());
        assert_eq!(list(home)?["requests"], json!([]));
        let cancelled = acquire(home, req(), || {
            Ok(!list(home)?["requests"].as_array().unwrap().is_empty())
        })?;
        assert!(cancelled.is_none());
        let next = take(home, req())?;
        drop(next);
        legacy(home)?.try_lock()?;
        Ok(())
    }

    #[test]
    fn queued_cancel_and_grant_have_one_winner() -> R<()> {
        let tmp = tempdir()?;
        let home = tmp.path();
        for _ in 0..10 {
            let owner = take(home, request("a", true, false, &["x"]))?;
            thread::scope(|s| -> R<()> {
                let waiter = s.spawn(|| {
                    acquire(
                        home,
                        Request {
                            timeout: Duration::from_secs(3),
                            ..request("b", true, false, &["x"])
                        },
                        || Ok(false),
                    )
                    .unwrap()
                    .is_some()
                });
                let id = pending(home)?;
                drop(owner);
                let cancelled = cancel(home, id).is_ok();
                let granted = waiter.join().unwrap();
                assert_ne!(cancelled, granted);
                assert_eq!(list(home)?["requests"], json!([]));
                Ok(())
            })?;
        }
        Ok(())
    }

    #[test]
    fn workflow_cancel_while_promoting_also_stops_owner() -> R<()> {
        let home = tempdir()?;
        let mut fast = take(home.path(), request("a", false, false, &[]))?;
        let id = fast.start("a", "snapshot", "fast", &json!({}))?;
        assert!(fast.queue_promotion("worktree".into())?);
        cancel(home.path(), fast.id)?;
        assert!(fast.db.stop_requested(id)?);
        let done = fast
            .db
            .finish(id, "cancelled", None, 0, &json!({"superseded":true}))?;
        assert_eq!(done["stop_requested"], true);
        assert!(done["details"].get("superseded").is_none());
        Ok(())
    }

    #[test]
    fn fast_fallback_cannot_overfill_the_queue_or_override_stop() -> R<()> {
        let d = tempdir()?;
        let home = d.path();
        let lock = legacy(home)?;
        lock.try_lock()?;
        let mut fast = take(
            home,
            Request {
                max_pending: 1,
                ..request("a", false, false, &["x"])
            },
        )?;
        let id = fast.start("a", "hash", "fast", &json!({}))?;
        thread::scope(|s| -> R<()> {
            let blocked = s.spawn(|| {
                acquire(
                    home,
                    Request {
                        timeout: Duration::from_secs(3),
                        ..request("b", true, false, &[])
                    },
                    || Ok(false),
                )
                .unwrap()
                .is_none()
            });
            let other = pending(home)?;
            assert!(fast
                .promote("checkout".into(), || Ok(false))
                .unwrap_err()
                .to_string()
                .contains("queue is full"));
            let report = list(home)?;
            assert_eq!(report["requests"][0]["status"], "running");
            assert_eq!(report["requests"][0]["heavy"], false);
            fast.db.request_stop(id)?;
            assert!(!fast.promote("checkout".into(), || Ok(false))?);
            cancel(home, other)?;
            assert!(blocked.join().unwrap());
            Ok(())
        })?;
        fast.db.finish(id, "cancelled", None, 20, &json!({}))?;
        drop(fast);
        assert_eq!(list(home)?["requests"], json!([]));
        Ok(())
    }
}
