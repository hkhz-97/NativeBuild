//! Follow the CLI's watch and index streams. Neither stream grants permission.
//! A watch keeps the latest result for each approved project and drops results
//! for superseded sources. Index events only suggest tests.
use super::approval::{Plan, Reply};
use super::mcp::discovery::Discovery;
use super::runs::{output, Child};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::mpsc::RecvTimeoutError;
use std::time::{Duration, Instant};

const LISTENERS: usize = 4;

struct Project {
    root: PathBuf,
    id: String,
    task: String,
    started: Option<Value>,
    generation: u64,
    superseded: u64,
    status: &'static str,
    source: Value,
    latest: Value,
}

pub(super) struct Watch(Vec<Project>);

impl Watch {
    pub fn new(plans: &[&Plan]) -> Reply<Self> {
        plans
            .iter()
            .map(|plan| {
                Ok(Project {
                    id: crate::workspace::project_id(&plan.root)
                        .map_err(|_| super::approval::STALE)?,
                    root: plan.root.clone(),
                    task: plan.task.clone(),
                    started: None,
                    generation: 0,
                    superseded: 0,
                    status: "waiting",
                    source: Value::Null,
                    latest: Value::Null,
                })
            })
            .collect::<Reply<_>>()
            .map(Self)
    }

    /// Apply one CLI event. `None` means that the stream broke its contract.
    pub fn event(&mut self, line: &[u8]) -> Option<()> {
        let event: Value = serde_json::from_slice(line).ok()?;
        let project = self
            .0
            .iter_mut()
            .find(|p| event["project"] == p.id && event["task"] == p.task)?;
        let source = event["source_hash"].as_str()?;
        if event["status"] == "running" {
            if project.started.is_some() {
                return None;
            }
            project.generation += 1;
            project.status = "running";
            project.source = json!(source);
            project.started = Some(event);
            return Some(());
        }
        let start = project.started.take()?;
        if start["run_id"] != event["run_id"] || start["source_hash"] != event["source_hash"] {
            return None;
        }
        // A newer save stopped this run. It says nothing about either source.
        if event["details"]["superseded"] == true {
            project.superseded += 1;
            project.status = "superseded";
            return Some(());
        }
        let mut result = output::record(&project.root, &project.task, source, &start, &event)?;
        result["source_hash"] = json!(source);
        project.status = match result["status"].as_str()? {
            "passed" => "passed",
            "failed" => "failed",
            "cancelled" => "cancelled",
            _ => "incomplete",
        };
        project.latest = result;
        Some(())
    }

    /// Mark runs without a terminal event after the stream ends.
    pub fn end(&mut self, cancelled: bool) {
        for project in &mut self.0 {
            if project.started.take().is_some() {
                project.status = if cancelled { "cancelled" } else { "unknown" };
            }
        }
    }

    pub fn report(&self) -> Value {
        self.0
            .iter()
            .map(|p| {
                json!({"project":p.root,"task":p.task,"generation":p.generation,"status":p.status,
                    "source_hash":p.source,"superseded":p.superseded,"latest":p.latest,
                    "current":p.latest["source_hash"].is_string() && p.latest["source_hash"]==p.source})
            })
            .collect()
    }
}

/// A read-only CLI stream and the last value reduced from it.
pub(super) struct Listener {
    child: Child,
    pub latest: Value,
}

impl Listener {
    pub fn new(child: Child) -> Self {
        let latest = Value::Null;
        Self { child, latest }
    }

    /// Return the newest event. Wait briefly if there is no new one.
    pub fn poll(&mut self) -> Result<Option<Value>, ()> {
        // The first capture can read a whole checkout. Later calls poll.
        let patience = if self.latest.is_null() { 15 } else { 1 };
        let deadline = Instant::now() + Duration::from_secs(patience);
        let mut fresh = None;
        loop {
            let wait = if fresh.is_some() {
                Duration::ZERO
            } else {
                deadline.saturating_duration_since(Instant::now())
            };
            match self.child.line(wait) {
                // Drop events that a newer one replaced.
                Ok(Some(line)) => fresh = Some(line),
                Err(RecvTimeoutError::Timeout) => break,
                _ => return Err(()),
            }
        }
        fresh
            .map(|line| serde_json::from_slice(&line).map_err(|_| ()))
            .transpose()
    }
}

/// Advisory index streams, at most one for each checkout.
#[derive(Default)]
pub(super) struct Events(BTreeMap<PathBuf, Listener>);

impl Events {
    /// Return the newest suggestion. Wait briefly if there is no new one.
    pub fn call(&mut self, server: &Discovery, args: &Value) -> Reply<Value> {
        let root = server.root(args["project"].as_str())?;
        if args["watch"] != true {
            return Ok(json!({"watching":false,"stopped":self.0.remove(root).is_some()}));
        }
        if !self.0.contains_key(root) {
            if self.0.len() >= LISTENERS {
                return Err("Four index listeners are open. Stop one first.");
            }
            let args = ["index", ".", "--watch"].map(String::from);
            let child = Child::listen(server, root, &args)?;
            self.0.insert(root.to_owned(), Listener::new(child));
        }
        let listener = self.0.get_mut(root).unwrap();
        let Ok(event) = listener.poll() else {
            self.0.remove(root);
            return Err("Index listener ended. Check project metadata and start again.");
        };
        let updated = event.is_some();
        if let Some(event) = event {
            listener.latest = server.suggestion(root, &event)?;
            listener.latest["generation"] = event["generation"].clone();
        }
        let mut reply = listener.latest.clone();
        reply["watching"] = json!(true);
        reply["updated"] = json!(updated);
        Ok(reply)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;

    fn plan(root: &Path) -> Plan {
        Plan {
            root: root.to_owned(),
            task: "check".into(),
            args: vec![],
            review: Value::Null,
            digest: None,
            inline: false,
        }
    }

    #[test]
    fn keep_only_valid_results_for_each_approved_project() {
        let dirs = [(); 2].map(|_| tempfile::tempdir().unwrap());
        let plans = [plan(dirs[0].path()), plan(dirs[1].path())];
        let mut watch = Watch::new(&[&plans[0], &plans[1]]).unwrap();
        let ids = plans
            .each_ref()
            .map(|p| crate::workspace::project_id(&p.root).unwrap());
        let mut send = |project: usize, run: u64, source: &str, status: &str, details: Value| {
            let exit = match status {
                "passed" => json!(0),
                "failed" => json!(1),
                _ => Value::Null,
            };
            let event = json!({"project":ids[project],"task":"check","run_id":run,
                "source_hash":source,"status":status,"exit_code":exit,"details":details});
            let accepted = watch.event(event.to_string().as_bytes()).is_some();
            (accepted, watch.report())
        };
        assert!(send(0, 1, "a", "running", json!({})).0);
        let (_, first) = send(0, 1, "a", "passed", json!({}));
        assert_eq!(first[0]["current"], true);
        assert!(send(0, 2, "b", "running", json!({})).0);
        let (_, stale) = send(0, 2, "b", "cancelled", json!({"superseded":true}));
        assert_eq!(stale[0]["status"], "superseded");
        assert_eq!(stale[0]["latest"]["source_hash"], "a");
        assert_eq!(stale[0]["current"], false);
        assert_eq!(stale[0]["superseded"], 1);
        assert!(send(0, 3, "c", "running", json!({})).0);
        // Events interleave between projects but never cross them.
        assert!(send(1, 4, "z", "running", json!({})).0);
        let (_, report) = send(0, 3, "c", "failed", json!({}));
        assert_eq!(report[0]["status"], "failed");
        assert_eq!(report[0]["generation"], 3);
        assert_eq!(report[1]["status"], "running");
        assert!(report[1]["latest"].is_null());
        for (run, source) in [(9, "z"), (4, "other")] {
            assert!(!send(1, run, source, "passed", json!({})).0);
            assert!(send(1, 4, "z", "running", json!({})).0);
        }
        watch.end(false);
        assert_eq!(watch.report()[1]["status"], "unknown");
        assert!(watch.event(b"{}").is_none());
    }
}
