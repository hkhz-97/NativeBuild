//! Coordinate an already validated graph. A name is ready only when its
//! backend has confirmed readiness or successful one-shot completion.
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::{Condvar, Mutex};
use std::thread;

pub(super) struct Node {
    pub name: String,
    pub needs: Vec<String>,
    pub retries: u8,
}

pub(super) enum Change {
    Created,
    Reused,
    Completed,
}

pub(super) trait Backend: Sync {
    fn cancelled(&self) -> bool;
    fn start(&self, name: &str) -> Result<Change, &'static str>;
    /// On rollback, only remove resources proven to belong to this attempt.
    fn remove(&self, name: &str, rollback: bool) -> Result<bool, &'static str>;
}

type Outcome = Result<Change, &'static str>;

struct Queue {
    ready: BTreeSet<usize>,
    waiting: Vec<usize>,
    dependents: Vec<Vec<usize>>,
    retries: Vec<u8>,
    active: usize,
    halted: bool,
    outcomes: Vec<Option<Outcome>>,
}

impl Queue {
    fn new(nodes: &[Node]) -> Self {
        let mut positions = BTreeMap::new();
        let mut ready = BTreeSet::new();
        let mut dependents = vec![vec![]; nodes.len()];
        for (i, node) in nodes.iter().enumerate() {
            if node.needs.is_empty() {
                ready.insert(i);
            }
            for dependency in &node.needs {
                let parent: usize = positions[dependency];
                dependents[parent].push(i);
            }
            positions.insert(&node.name, i);
        }
        Self {
            ready,
            waiting: nodes.iter().map(|n| n.needs.len()).collect(),
            dependents,
            retries: nodes.iter().map(|n| n.retries).collect(),
            active: 0,
            halted: false,
            outcomes: nodes.iter().map(|_| None).collect(),
        }
    }

    fn finish(&mut self, i: usize, result: Outcome) {
        self.active -= 1;
        match result {
            Ok(_) => {
                for &child in &self.dependents[i] {
                    self.waiting[child] -= 1;
                    if self.waiting[child] == 0 {
                        self.ready.insert(child);
                    }
                }
            }
            Err("unhealthy") if self.retries[i] > 0 => {
                self.retries[i] -= 1;
                self.ready.insert(i);
            }
            Err(_) => self.halted = true,
        }
        // Keep failed attempts eligible for cleanup even between retries.
        self.outcomes[i] = Some(result);
    }
}

fn launch(nodes: &[Node], workers: usize, backend: &impl Backend) -> Vec<Option<Outcome>> {
    let queue = Mutex::new(Queue::new(nodes));
    let changed = Condvar::new();
    let worker = || {
        let mut state = queue.lock().unwrap();
        loop {
            if state.halted || backend.cancelled() {
                return;
            }
            let Some(i) = state.ready.pop_first() else {
                if state.active == 0 {
                    return;
                }
                state = changed.wait(state).unwrap();
                continue;
            };
            state.active += 1;
            drop(state);
            // Even if an adapter panics, wake all waiters and roll back its partial start.
            let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                backend.start(&nodes[i].name)
            }))
            .unwrap_or(Err("worker_failed"));
            state = queue.lock().unwrap();
            state.finish(i, result);
            changed.notify_all();
        }
    };
    thread::scope(|scope| {
        for _ in 1..workers.min(nodes.len()) {
            if thread::Builder::new().spawn_scoped(scope, worker).is_err() {
                break; // The calling thread can always make progress.
            }
        }
        worker();
    });
    queue.into_inner().unwrap().outcomes
}

#[derive(Default)]
struct Report<'a> {
    created: Vec<&'a str>,
    reused: Vec<&'a str>,
    completed: Vec<&'a str>,
    removed: Vec<&'a str>,
    errors: BTreeMap<&'a str, &'static str>,
    rollback_errors: BTreeMap<&'a str, &'static str>,
}

impl Report<'_> {
    fn json(self, cancelled: bool) -> Value {
        let status = if cancelled || self.errors.values().any(|e| *e == "cancelled") {
            "cancelled"
        } else if self.errors.is_empty() {
            "ok"
        } else {
            "failed"
        };
        let mut result = json!({
            "status": status, "created": self.created, "reused": self.reused,
            "completed": self.completed, "removed": self.removed, "errors": self.errors
        });
        if !self.rollback_errors.is_empty() {
            result["rollback_errors"] = json!(self.rollback_errors);
        }
        result
    }
}

pub(super) fn up(nodes: &[Node], workers: usize, backend: &impl Backend) -> Value {
    let outcomes = launch(nodes, workers, backend);
    let mut report = Report::default();
    let mut rollback = Vec::new();
    // Workers have joined. Report in plan order regardless of completion order.
    for (node, result) in nodes.iter().zip(outcomes) {
        let name = node.name.as_str();
        match result {
            Some(Ok(Change::Created)) => report.created.push(name),
            Some(Err(code)) => {
                report.errors.insert(name, code);
            }
            Some(Ok(Change::Reused)) => {
                report.reused.push(name);
                continue;
            }
            Some(Ok(Change::Completed)) => {
                report.completed.push(name);
                continue;
            }
            None => continue,
        }
        rollback.push(name);
    }
    let cancelled = backend.cancelled();
    if cancelled || !report.errors.is_empty() {
        for name in rollback.into_iter().rev() {
            match backend.remove(name, true) {
                Ok(true) => report.removed.push(name),
                Ok(false) => (),
                Err(code) => {
                    report.rollback_errors.insert(name, code);
                }
            }
        }
    }
    report.json(cancelled)
}

pub(super) fn down(nodes: &[Node], backend: &impl Backend) -> Value {
    let mut report = Report::default();
    for node in nodes.iter().rev() {
        if backend.cancelled() {
            break;
        }
        match backend.remove(&node.name, false) {
            Ok(true) => report.removed.push(&node.name),
            Ok(false) => (),
            Err(code) => {
                report.errors.insert(&node.name, code);
                break;
            }
        }
    }
    report.json(backend.cancelled())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering::SeqCst};
    use std::sync::Barrier;

    fn node(name: &str, needs: &[&str]) -> Node {
        Node {
            name: name.into(),
            needs: needs.iter().map(|s| s.to_string()).collect(),
            retries: 0,
        }
    }

    struct Fake<S, R> {
        cancelled: AtomicBool,
        start: S,
        remove: R,
    }

    impl<S, R> Backend for Fake<S, R>
    where
        S: Fn(&str, &AtomicBool) -> Outcome + Sync,
        R: Fn(&str, bool, &AtomicBool) -> Result<bool, &'static str> + Sync,
    {
        fn cancelled(&self) -> bool {
            self.cancelled.load(SeqCst)
        }

        fn start(&self, name: &str) -> Outcome {
            (self.start)(name, &self.cancelled)
        }

        fn remove(&self, name: &str, rollback: bool) -> Result<bool, &'static str> {
            (self.remove)(name, rollback, &self.cancelled)
        }
    }

    #[test]
    fn workers_overlap_ready_services_and_wait_for_all_dependencies() {
        let nodes = [
            node("db", &[]),
            node("a", &["db"]),
            node("b", &["db"]),
            node("c", &["db"]),
            node("d", &["db"]),
            node("web", &["a", "b", "c", "d"]),
        ];
        let pair = Barrier::new(2);
        let completed = AtomicUsize::new(0);
        let backend = Fake {
            cancelled: AtomicBool::new(false),
            start: |name: &str, _: &AtomicBool| {
                match name {
                    "db" => return Ok(Change::Reused),
                    "web" => assert_eq!(completed.load(SeqCst), 4),
                    _ => {
                        pair.wait();
                        completed.fetch_add(1, SeqCst);
                    }
                }
                Ok(Change::Created)
            },
            remove: |_: &str, _: bool, _: &AtomicBool| panic!("unexpected removal"),
        };
        let report = up(&nodes, 2, &backend);
        assert_eq!(report["status"], "ok");
        assert_eq!(report["created"], json!(["a", "b", "c", "d", "web"]));
        assert_eq!(report["reused"], json!(["db"]));
    }

    #[test]
    fn cancellation_joins_workers_before_cleanup_in_reverse_order() {
        let pair = Barrier::new(2);
        let finished = AtomicUsize::new(0);
        let nodes = [node("a", &[]), node("b", &[]), node("c", &[])];
        let backend = Fake {
            cancelled: AtomicBool::new(false),
            start: |name: &str, cancel: &AtomicBool| {
                assert_ne!(name, "c");
                pair.wait();
                cancel.store(true, SeqCst);
                finished.fetch_add(1, SeqCst);
                if name == "a" {
                    Ok(Change::Created)
                } else {
                    Err("cancelled")
                }
            },
            remove: |_: &str, rollback: bool, _: &AtomicBool| {
                assert!(rollback);
                assert_eq!(finished.load(SeqCst), 2);
                Ok(true)
            },
        };
        let report = up(&nodes, 2, &backend);
        assert_eq!(report["status"], "cancelled");
        assert_eq!(report["removed"], json!(["b", "a"]));
        assert_eq!(report["errors"], json!({"b":"cancelled"}));
    }

    #[test]
    fn failed_migration_preserves_reused_and_completed_services_and_reports_cleanup_errors() {
        let nodes = [
            node("db", &[]),
            node("init", &["db"]),
            node("api", &["init"]),
            node("migrate", &["api"]),
            node("web", &["migrate"]),
        ];
        let backend = Fake {
            cancelled: AtomicBool::new(false),
            start: |name: &str, _: &AtomicBool| match name {
                "db" => Ok(Change::Reused),
                "init" => Ok(Change::Completed),
                "api" => Ok(Change::Created),
                "migrate" => Err("migration_failed"),
                _ => panic!("dependent started"),
            },
            remove: |name: &str, rollback: bool, _: &AtomicBool| {
                assert!(rollback);
                match name {
                    "api" => Ok(true),
                    "migrate" => Err("cleanup_failed"),
                    _ => panic!("unexpected removal"),
                }
            },
        };
        let report = up(&nodes, 2, &backend);
        assert_eq!(report["status"], "failed");
        assert_eq!(report["completed"], json!(["init"]));
        assert_eq!(report["removed"], json!(["api"]));
        assert_eq!(report["errors"], json!({"migrate":"migration_failed"}));
        assert_eq!(
            report["rollback_errors"],
            json!({"migrate":"cleanup_failed"})
        );
    }

    #[test]
    fn retries_only_unhealthy_starts_within_the_limit() {
        let mut nodes = [node("db", &[]), node("web", &["db"])];
        nodes[0].retries = 2;
        for (error, failures, attempts, ready) in [
            ("unhealthy", 2, 3, true),
            ("unhealthy", 4, 3, false),
            ("foreign", 1, 1, false),
        ] {
            let count = AtomicUsize::new(0);
            let backend = Fake {
                cancelled: AtomicBool::new(false),
                start: |name: &str, _: &AtomicBool| {
                    if name == "db" && count.fetch_add(1, SeqCst) < failures {
                        return Err(error);
                    }
                    Ok(Change::Created)
                },
                remove: |_: &str, _: bool, _: &AtomicBool| Ok(false),
            };
            let report = up(&nodes, 2, &backend);
            assert_eq!(count.load(SeqCst), attempts);
            assert_eq!(report["removed"], json!([]));
            if ready {
                assert_eq!(report["created"], json!(["db", "web"]));
            } else {
                assert_eq!(report["errors"], json!({"db":error}));
                assert_eq!(report["created"], json!([]));
            }
        }
    }

    #[test]
    fn teardown_stops_before_removing_a_dependency_on_interrupt_or_failure() {
        let nodes = [node("db", &[]), node("api", &["db"]), node("web", &["api"])];
        for failure in [false, true] {
            let backend = Fake {
                cancelled: AtomicBool::new(false),
                start: |_: &str, _: &AtomicBool| panic!("unexpected start"),
                remove: |name: &str, rollback: bool, cancel: &AtomicBool| {
                    assert!(!rollback);
                    match name {
                        "web" => Ok(true),
                        "api" if failure => Err("busy"),
                        "api" => {
                            cancel.store(true, SeqCst);
                            Ok(false)
                        }
                        _ => panic!("unexpected removal"),
                    }
                },
            };
            let report = down(&nodes, &backend);
            assert_eq!(report["removed"], json!(["web"]));
            assert_eq!(
                report["status"],
                if failure { "failed" } else { "cancelled" }
            );
        }
    }
}
