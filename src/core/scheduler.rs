//! Scheduled admission is enabled by the machine policy. Without it, existing
//! clients continue to take the exclusive heavy lock just before execution.
use super::{
    config, queue,
    trace::{self, Phase},
};
use crate::{timeline::Timeline, workspace, R};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs::{File, TryLockError};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::time::Duration;

#[derive(clap::Args, Default, PartialEq)]
#[group(id = "scheduler_options")]
pub struct Options {
    /// Override this task's priority within the fair scheduler's machine limit
    #[arg(long, value_parser = ["background", "low", "normal", "high"])]
    priority: Option<String>,
    /// Override the scheduler's default queue timeout
    #[arg(long, value_name = "SECONDS", value_parser = clap::value_parser!(u32).range(1..))]
    queue_timeout: Option<u32>,
    /// Require immediate admission for all possible stages or exit with code 75
    #[arg(long, conflicts_with = "queue_timeout")]
    pub no_wait: bool,
}

impl Options {
    fn order(&self, policy: &Value) -> R<queue::policy::Order> {
        let machine = &policy["scheduler"];
        let queue = &machine["queue"];
        let fair = queue["policy"] == "fair";
        let ceiling = config::priority_rank(&machine["max_priority"], "scheduler.max_priority")?;
        let priority = match &self.priority {
            Some(priority) => {
                if !fair {
                    return Err(
                        "--priority requires fair scheduling and cannot be used with FIFO".into(),
                    );
                }
                let rank = config::priority_rank(&Value::from(priority.as_str()), "--priority")?;
                if rank > ceiling {
                    return Err("--priority exceeds scheduler.max_priority".into());
                }
                rank
            }
            None => config::priority_rank(&policy["task"]["priority"], "priority")?,
        };
        Ok(queue::policy::Order {
            fair,
            priority: priority.try_into()?,
            ceiling: ceiling.try_into()?,
            interval_ms: limit(queue, "aging_interval_seconds") * 1000,
        })
    }

    fn timeout(&self, queue: &Value) -> Duration {
        if self.no_wait {
            return Duration::ZERO;
        }
        Duration::from_secs(
            self.queue_timeout
                .map_or_else(|| limit(queue, "default_timeout_seconds"), u64::from),
        )
    }
}

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Class {
    Light,
    Heavy,
    Full,
}

pub struct Claims {
    class: Class,
    keys: Vec<String>,
}

impl Claims {
    pub fn new(class: Class) -> Self {
        Self {
            class,
            keys: Vec::new(),
        }
    }

    pub fn exclusive(&mut self, kind: &str, value: impl AsRef<[u8]>) {
        self.keys.push(resource_key(kind, value));
    }

    pub fn service(&mut self, claim: &queue::service::Claim) {
        claim.extend(&mut self.keys);
    }

    pub(crate) fn stack_start(&mut self, checkout: &str, attempt: &str) {
        if self.class == Class::Heavy {
            self.keys.extend(queue::stack_start(checkout, attempt));
        }
    }
}

pub(crate) fn resource_key(kind: &str, value: impl AsRef<[u8]>) -> String {
    let mut digest = Sha256::new();
    digest.update(kind);
    digest.update([0]);
    digest.update(value);
    format!("{:x}", digest.finalize())
}

// Linked Git worktrees share a repository limit but have separate writable
// snapshots. Never execute git or use a project path as a lock filename.
fn repository(root: &Path, worktree: &str) -> R<String> {
    let git = root.join(".git");
    let Ok(info) = git.symlink_metadata() else {
        return Ok(worktree.to_owned());
    };
    if info.is_dir() {
        return workspace::project_id(&git);
    }
    if !info.is_file() || info.len() > 4096 {
        return Err("Invalid Git worktree metadata".into());
    }
    let pointer = std::fs::read_to_string(&git)?;
    let dir = pointer
        .trim_end()
        .strip_prefix("gitdir: ")
        .ok_or("Invalid Git worktree pointer")?;
    let admin = root.join(dir).canonicalize()?;
    if let Some(parent) = admin.parent().filter(|p| p.ends_with("worktrees")) {
        return workspace::project_id(parent.parent().ok_or("Missing Git common directory")?);
    }
    workspace::project_id(&admin)
}

pub enum Admission {
    Legacy,
    Reserved(Box<Reservation>),
}

pub struct Reservation {
    permit: queue::Permit,
    root: PathBuf,
    policy: Value,
    worktree: String,
    repository: String,
    class: Class,
    tools: String,
}

fn tool_identity(root: &Path, canonical: &Path, policy: &Value) -> R<String> {
    let task = policy["task"]["name"].as_str().ok_or("Missing task")?;
    // Image workers and Next package tools have their own approval identities.
    if task == "image" {
        return Ok(String::new());
    }
    let mut names = vec!["node"];
    if crate::detect::install_tasks(root)?
        .iter()
        .any(|name| name == task)
    {
        names.push("npm");
    }
    let mut tools: Vec<_> = names
        .into_iter()
        .filter_map(|name| crate::detect::tool_for_canonical_project(name, canonical))
        .collect();
    if crate::task::uses_tsc(root, task)? {
        let tsc = crate::detect::tool_for_canonical_project("tsc", canonical)
            .ok_or("Missing TypeScript compiler")?;
        if let Some(package) = tsc.parent().and_then(Path::parent) {
            for name in ["package.json", "lib/tsc.js", "lib/_tsc.js"] {
                let path = package.join(name);
                if path.try_exists()? {
                    tools.push(path);
                }
            }
        }
        tools.push(tsc);
    }
    let integrates = policy["task"]["workflow_stages"]
        .as_array()
        .is_some_and(|stages| stages.iter().any(|stage| stage == "integration"));
    if matches!(task, "integration" | "integration-threads") || integrates {
        if let Some(bin) = crate::services::postgres::tools(root) {
            tools.extend([bin.join("initdb"), bin.join("postgres")]);
        }
    }
    crate::incremental::tool_identity(&tools.iter().map(|path| path.as_path()).collect::<Vec<_>>())
}

fn limit(values: &Value, key: &str) -> u64 {
    values[key].as_u64().expect("validated scheduler limit")
}

// A cooperative guard against accidental recursive scheduling. It only denies entry.
pub const WORKFLOW_CHILD: &str = "NATIVEBUILD_WORKFLOW_CHILD";

/// Whether the machine config queues image work for this checkout.
pub(crate) fn enabled(root: &Path) -> R<bool> {
    Ok(config::execution_at(&crate::state_dir()?, root, "image")?.is_some())
}

pub fn enter(
    root: &Path,
    task: &str,
    options: &Options,
    plan: impl FnOnce() -> R<Claims>,
    cancelled: impl Fn() -> R<bool>,
) -> R<Option<Admission>> {
    if std::env::var_os(WORKFLOW_CHILD).is_some() {
        return Err("Nested scheduler entry from a verification workflow".into());
    }
    let home = crate::state_dir()?;
    let Some((canonical, policy)) = config::execution_at(&home, root, task)? else {
        if *options != Options::default() {
            return Err(
                "--priority, --queue-timeout and --no-wait require scheduler.enabled = true".into(),
            );
        }
        return Ok(Some(Admission::Legacy));
    };
    let _admission = trace::enter(Phase::Admission);
    let order = options.order(&policy)?;
    let worktree = workspace::canonical_project_id(&canonical);
    let repository = repository(&canonical, &worktree)?;
    let mut claims = plan()?;
    let tools = tool_identity(root, &canonical, &policy)?;
    if claims.class != Class::Light {
        claims.exclusive("worktree", &worktree);
    }
    if policy["task"]["preflight_overlap"] == true {
        claims.keys.push(queue::extra_slot(&worktree));
    }
    for value in policy["task"]["exclusive"].as_array().unwrap() {
        claims.exclusive("named", value.as_str().unwrap());
    }
    claims.keys.sort_unstable();
    claims.keys.dedup();
    let machine = &policy["scheduler"];
    let local = &policy["project"];
    let queue = &machine["queue"];
    let request = queue::Request {
        plan: queue::Plan::for_task(
            &policy,
            claims.class != Class::Light,
            claims.class == Class::Full,
        )?,
        order,
        project: repository.clone(),
        task: task.into(),
        heavy: claims.class != Class::Light,
        full: claims.class == Class::Full,
        keys: claims.keys,
        concurrent: limit(machine, "max_concurrent"),
        max_heavy: limit(machine, "max_heavy"),
        max_full: limit(machine, "max_full_checks"),
        per_project: limit(local, "max_concurrent"),
        project_heavy: limit(local, "max_heavy"),
        project_full: limit(local, "max_full_checks"),
        max_pending: limit(queue, "max_pending"),
        timeout: options.timeout(queue),
    };
    let Some(permit) = queue::acquire(&home, request, &cancelled)? else {
        return Ok(None);
    };
    if cancelled()? {
        return Ok(None);
    }
    let reservation = Reservation {
        permit,
        root: root.to_owned(),
        worktree,
        repository,
        policy,
        class: claims.class,
        tools,
    };
    reservation.revalidate()?;
    Ok(Some(Admission::Reserved(Box::new(reservation))))
}

impl Reservation {
    pub fn finish_workflow(
        &mut self,
        id: i64,
        status: &str,
        code: Option<i32>,
        elapsed: u64,
        details: &Value,
    ) -> R<Value> {
        self.permit
            .finish_workflow(id, status, code, elapsed, details)
    }

    fn revalidate(&self) -> R<()> {
        let home = crate::state_dir()?;
        let task = self.policy["task"]["name"].as_str().unwrap();
        let changed = "Scheduler policy or worktree changed while queued. Inspect again.";
        let (canonical, policy) = config::execution_at(&home, &self.root, task)?.ok_or(changed)?;
        if policy["machine_revision"] != self.policy["machine_revision"]
            || policy["project_revision"] != self.policy["project_revision"]
            || policy["task"]["workflow_stages"] != self.policy["task"]["workflow_stages"]
            || workspace::canonical_project_id(&canonical) != self.worktree
            || repository(&canonical, &self.worktree)? != self.repository
        {
            return Err(changed.into());
        }
        if tool_identity(&self.root, &canonical, &self.policy)? != self.tools {
            return Err("Task tool changed while queued. Inspect again.".into());
        }
        Ok(())
    }
}

impl Admission {
    pub(crate) fn matches_stack_policy(&self, budget: &Value) -> bool {
        matches!(self, Self::Reserved(active)
            if budget.get("machine_revision") == Some(&active.policy["machine_revision"])
                && budget.get("project_revision") == Some(&active.policy["project_revision"]))
    }

    pub fn preflight_overlap(&self) -> bool {
        matches!(self, Self::Reserved(active) if active.policy["task"]["preflight_overlap"] == true)
    }

    pub fn request_id(&self) -> Option<i64> {
        match self {
            Self::Legacy => None,
            Self::Reserved(active) => Some(active.permit.id),
        }
    }

    pub fn revalidate(&self) -> R<()> {
        if let Self::Reserved(active) = self {
            active.revalidate()?;
        }
        Ok(())
    }

    pub fn legacy(&self) -> bool {
        matches!(self, Self::Legacy)
    }

    pub fn scope<T>(&self, work: impl FnOnce() -> T) -> T {
        match self {
            Self::Legacy => work(),
            Self::Reserved(active) => active.permit.lease.scope(work),
        }
    }

    pub fn validate(&self, class: Class, workers: Option<u8>) -> R<()> {
        if let Self::Reserved(active) = self {
            // A watcher only learns its exact fast selection from the new
            // snapshot. The broad callback promotes before starting any suite.
            if active.class != class && active.policy["task"]["name"] != "fast" {
                return Err("Task requirements changed while queued. Inspect again.".into());
            }
            if let Some((count, limit)) = workers.zip(active.policy["task"]["max_workers"].as_u64())
            {
                if u64::from(count) > limit {
                    return Err("Task workers exceed the configured maximum".into());
                }
            }
        }
        Ok(())
    }

    pub fn bind_workflow(&self, stages: &[&str], details: &mut Value) -> R<()> {
        if let Self::Reserved(active) = self {
            let planned = &active.policy["task"]["workflow_stages"];
            if active.class != Class::Full || *planned != serde_json::json!(stages) {
                return Err("Verification stages changed while queued. Inspect again.".into());
            }
            details["workflow_stages"] = planned.clone();
        }
        Ok(())
    }

    pub fn record_wait(&self, details: &mut Value) {
        if let Self::Reserved(active) = self {
            active.permit.record_wait(details);
        }
    }

    pub fn start(
        &self,
        project: &str,
        hash: &str,
        name: &str,
        details: &mut Value,
    ) -> R<(Rc<Timeline>, i64)> {
        match self {
            Self::Legacy => {
                let db = crate::timeline()?;
                // The final event replaces this record along with the other details.
                let mut opening = details.clone();
                if let Some(owner) = super::recovery::owner() {
                    opening["owner"] = owner;
                }
                let id = db.start(project, hash, name, &opening)?;
                Ok((Rc::new(db), id))
            }
            Self::Reserved(active) => {
                let permit = &active.permit;
                self.record_wait(details);
                let id = permit.start(project, hash, name, details)?;
                Ok((permit.db.clone(), id))
            }
        }
    }

    pub fn promote(&mut self, cancelled: impl Fn() -> R<bool>) -> R<bool> {
        if let Self::Reserved(active) = self {
            if active.class == Class::Light {
                if !active
                    .permit
                    .promote(resource_key("worktree", &active.worktree), cancelled)?
                {
                    return Ok(false);
                }
                active.class = Class::Heavy;
                active.revalidate()?;
            }
        }
        Ok(true)
    }
}

pub fn acquire(home: &Path, cancelled: impl Fn() -> R<bool>) -> R<Option<File>> {
    let _admission = trace::enter(Phase::Admission);
    let lock = File::options()
        .create(true)
        .write(true)
        .truncate(false)
        .mode(0o600)
        .custom_flags(nix::libc::O_NOFOLLOW | nix::libc::O_NONBLOCK)
        .open(home.join("heavy.lock"))?;
    let meta = lock.metadata()?;
    if !meta.is_file() || meta.nlink() != 1 {
        return Err("Expected private scheduler lock".into());
    }
    loop {
        if cancelled()? {
            return Ok(None);
        }
        match lock.try_lock() {
            Ok(()) => return Ok(Some(lock)),
            Err(TryLockError::WouldBlock) => {
                let _wait = trace::enter(Phase::Wait);
                std::thread::sleep(Duration::from_millis(40));
            }
            Err(TryLockError::Error(e)) => return Err(e.into()),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use clap::Parser;
    use serde_json::json;
    use std::cell::Cell;

    #[test]
    fn execution_controls_respect_policy_defaults_and_limits() -> R<()> {
        let mut policy = json!({
            "task": {"priority": "low"},
            "scheduler": {
                "max_priority": "normal",
                "queue": {"policy": "fair", "aging_interval_seconds": 30, "default_timeout_seconds": 90}
            }
        });
        let mut options = Options::default();
        assert_eq!(options.order(&policy)?.priority, 1);
        assert_eq!(
            options.timeout(&policy["scheduler"]["queue"]),
            Duration::from_secs(90)
        );

        options.priority = Some("normal".into());
        options.queue_timeout = Some(5);
        assert_eq!(options.order(&policy)?.priority, 2);
        assert_eq!(
            options.timeout(&policy["scheduler"]["queue"]),
            Duration::from_secs(5)
        );
        options.priority = Some("high".into());
        assert!(options.order(&policy).is_err());

        policy["scheduler"]["queue"]["policy"] = json!("fifo");
        options.priority = Some("low".into());
        assert!(options.order(&policy).is_err());
        let immediate = Options {
            no_wait: true,
            ..Default::default()
        };
        assert!(!immediate.order(&policy)?.fair);
        assert_eq!(
            immediate.timeout(&policy["scheduler"]["queue"]),
            Duration::ZERO
        );
        Ok(())
    }

    #[test]
    fn execution_controls_validate_priority_and_timeout_at_parse_time() {
        let valid = |args: &[&str]| {
            crate::Cli::try_parse_from(
                ["nativebuild", "build", ".", "--approve", "token"]
                    .iter()
                    .chain(args),
            )
            .is_ok()
        };
        assert!(valid(&["--queue-timeout", "1", "--priority", "background"]));
        assert!(valid(&["--queue-timeout", "4294967295"]));
        assert!(valid(&["--priority", "high", "--no-wait"]));
        assert!(!valid(&["--priority", "critical"]));
        for n in ["0", "-1", "1.5", "4294967296"] {
            assert!(!valid(&["--queue-timeout", n]));
        }
        assert!(!valid(&["--queue-timeout", "1", "--no-wait"]));
    }

    #[test]
    fn queued_job_can_stop_and_does_not_take_another_slot() -> R<()> {
        let d = tempfile::tempdir()?;
        let running = acquire(d.path(), || Ok(false))?.unwrap();
        let waited = Cell::new(false);
        assert!(acquire(d.path(), || Ok(waited.replace(true)))?.is_none());
        drop(running);
        assert!(acquire(d.path(), || Ok(false))?.is_some());
        Ok(())
    }
}
