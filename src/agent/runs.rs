//! One connection owns its jobs. Never evict a key and accidentally replay it.
mod child;
pub(super) mod output;
mod schema;
use super::approval::{self, Plan, Reply, STALE};
use super::image;
use super::mcp::discovery::Discovery;
use super::queue;
use super::runtime;
use super::sessions::{Lease, Sessions, Slot};
use super::stack;
use super::watch::Watch;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::io::Read;
use std::sync::{
    atomic::{AtomicBool, AtomicU64, Ordering},
    mpsc::RecvTimeoutError,
    Arc, Condvar, Mutex,
};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

pub(super) use child::Child;
pub(super) use schema::tools;
const CANCEL: &str = "Cancelled by owner.";
const FAILED: &str = "Could not start the reviewed task.";
const UNKNOWN: &str = "No verified terminal result. Reconcile local history before retrying.";
const PARTIAL: &str =
    "No timings exist. A repetition failed or the CLI refused the batch. Run the task to see why.";
const UNPUBLISHED: &str =
    "No image was published. The build stopped, or its context, worker or output changed.";
const BUSY: &str = "Nothing ran. The queue had no free slot. Submit again to wait.";
const WAITING: &str = "Nothing ran. The request was cancelled while it waited.";
const REFUSED: &str =
    "Nothing ran. The CLI refused the request or its queue timeout passed. Inspect again.";
const TICK: Duration = Duration::from_millis(20);
/// A watch can run for hours. Wake less often between its events.
const WATCH_TICK: Duration = Duration::from_millis(250);
const ENDED: &str =
    "Watch ended. Its configuration, tools or checkout changed. Request a new review.";
const LIMIT: u64 = 4 * 1024 * 1024;

#[derive(Default)]
pub(super) struct Runs {
    entries: BTreeMap<String, Entry>,
    sessions: Sessions,
}

/// Who holds the CLI child of a request while the host decides.
enum Launch {
    /// Start it after approval.
    Later,
    Held(Child),
    Session(Lease),
    /// A continuing check, with the separate plan of a second project.
    Watch(Option<Plan>),
    /// A change to shared scheduler state.
    Control,
}

struct Entry {
    input: Value,
    job: Arc<Job>,
    thread: Option<JoinHandle<()>>,
    session: Option<Slot>,
}

struct Job {
    handle: String,
    review: Value,
    state: Mutex<Value>,
    changed: Condvar,
    cancel: AtomicBool,
    /// The last watch update that the client has seen.
    delivered: AtomicU64,
}

fn handle() -> Reply<String> {
    let mut bytes = [0u8; 16];
    std::fs::File::open("/dev/urandom")
        .and_then(|mut file| file.read_exact(&mut bytes))
        .map_err(|_| FAILED)?;
    Ok(format!("{:032x}", u128::from_ne_bytes(bytes)))
}

impl Job {
    fn new(review: Value) -> Reply<Self> {
        Ok(Self {
            handle: handle()?,
            review,
            state: Mutex::new(json!({"events":[]})),
            changed: Condvar::new(),
            cancel: AtomicBool::new(false),
            delivered: AtomicU64::new(0),
        })
    }

    fn set(&self, status: &str, done: bool, details: Value) {
        let mut state = self.state.lock().unwrap();
        state["status"] = json!(status);
        state["done"] = json!(done);
        if done {
            state["result"] = details;
        }
        state["events"].as_array_mut().unwrap().push(json!(status));
        self.changed.notify_all();
    }

    fn snapshot(&self, wait: u64) -> Value {
        let state = self.state.lock().unwrap();
        let (state, _) = self
            .changed
            .wait_timeout_while(state, Duration::from_millis(wait), |s| {
                s["done"] != true
                    && s["revision"].as_u64().unwrap_or(0) == self.delivered.load(Ordering::Acquire)
            })
            .unwrap();
        let revision = state["revision"].as_u64().unwrap_or(0);
        self.delivered.store(revision, Ordering::Release);
        let mut reply = state.clone();
        reply["handle"] = json!(self.handle);
        reply["review"] = self.review.clone();
        reply
    }

    /// Report whether an active watch covers this project and task.
    fn watches(&self, plan: &Plan) -> bool {
        let covers = |review: &Value| {
            review["continuing"] == true
                && review["project"] == plan.review["project"]
                && review["task"] == plan.review["task"]
        };
        (covers(&self.review) || covers(&self.review["also"]))
            && self.state.lock().unwrap()["done"] != true
    }

    fn stopped(&self) -> bool {
        self.cancel.load(Ordering::Acquire)
    }
    fn check(&self) -> Reply<()> {
        if self.stopped() {
            Err(CANCEL)
        } else {
            Ok(())
        }
    }

    fn process(
        &self,
        server: &Discovery,
        plan: &Plan,
        launch: Launch,
        name: &str,
        args: &Value,
    ) -> Reply<()> {
        let start = Instant::now();
        if let Err(refused) = approval::authorize(server, plan, &self.handle, &self.cancel) {
            // The unused challenge expires at the next review.
            if let Launch::Session(lease) = launch {
                lease.retain();
            }
            return Err(refused);
        }
        let approval_ms = start.elapsed().as_millis();
        // A second project has its own review and decision.
        if let Launch::Watch(Some(second)) = &launch {
            approval::authorize(server, second, &self.handle, &self.cancel)?;
        }
        self.check()?;
        self.set("revalidating", false, Value::Null);
        let start = Instant::now();
        let mut child = match launch {
            // The CLI checks a fresh snapshot against this review before launch.
            Launch::Session(mut lease) => {
                server.current()?;
                server.root(plan.root.to_str())?;
                self.set("running", false, Value::Null);
                let digest = plan.digest.as_deref().ok_or(FAILED)?;
                lease.child().send(&format!("run {digest}"));
                let bytes = self.follow(lease.child(), 2);
                let last = bytes
                    .as_deref()
                    .and_then(|raw| raw.trim_ascii_end().rsplit(|b| *b == b'\n').next())
                    .and_then(|line| serde_json::from_slice::<Value>(line).ok())
                    .unwrap_or_default();
                let exit = match last["status"].as_str() {
                    Some("passed") => Some(0),
                    Some("failed" | "incomplete") => {
                        Some(last["exit_code"].as_i64().unwrap_or(1) as i32)
                    }
                    // A cancelled or refused request also ends its session.
                    _ => {
                        lease.child().hangup();
                        lease.child().wait()
                    }
                };
                // The CLI reports a run before project code starts. Without that
                // report it refused a changed checkout, installation or expiry.
                if !self.stopped()
                    && bytes.as_ref().is_some_and(Vec::is_empty)
                    && !matches!(exit, Some(75 | 130))
                {
                    return Err(STALE);
                }
                let (state, result) = self.outcome(server, plan, bytes, exit, approval_ms, start);
                // Release the session before a client can see the result.
                if matches!(state.as_str(), "passed" | "failed" | "incomplete") {
                    lease.retain();
                } else {
                    drop(lease);
                }
                self.set(&state, true, result);
                return Ok(());
            }
            // The CLI compares this digest to a fresh snapshot before launch.
            Launch::Held(child) => {
                server.current()?;
                server.root(plan.root.to_str())?;
                child
            }
            Launch::Watch(second) => return self.watch(server, plan, second, args),
            Launch::Control => {
                let result = queue::apply(server, name, args, plan)?;
                self.set("applied", true, result);
                return Ok(());
            }
            Launch::Later if plan.inline => {
                let child = Child::start(server, plan)?;
                // Bind the whole review to the child that will run it. Never
                // echo a new digest supplied by the child.
                let raw = child.review().ok_or(STALE)?;
                let task = (plan.task.clone(), plan.args.clone());
                let fresh = Plan::new(server, &plan.root, name, args, task, &raw);
                if fresh.as_ref() != Ok(plan) {
                    return Err(STALE);
                }
                child
            }
            Launch::Later => {
                if Plan::inspect(server, name, args).as_ref() != Ok(plan) {
                    return Err(STALE);
                }
                self.check()?;
                Child::start(server, plan)?
            }
        };
        self.check()?;
        self.set("running", false, Value::Null);
        if let Some(digest) = plan.digest.as_deref().filter(|_| plan.inline) {
            child.send(digest);
        }
        let bytes = if runtime::prints_guest_output(&plan.args) {
            Some(self.tail(&mut child))
        } else {
            self.follow(&mut child, usize::MAX)
        };
        let exit = child.wait();
        // The CLI reports a run before any project code starts. A held child
        // that exits without one refused a snapshot that changed during review.
        if plan.inline
            && !self.stopped()
            && bytes.as_ref().is_some_and(Vec::is_empty)
            && exit.is_some_and(|code| code != 0)
            && Plan::inspect(server, name, args).as_ref() != Ok(plan)
        {
            return Err(STALE);
        }
        let (state, result) = self.outcome(server, plan, bytes, exit, approval_ms, start);
        self.set(&state, true, result);
        Ok(())
    }

    fn watch(
        &self,
        server: &Discovery,
        plan: &Plan,
        second: Option<Plan>,
        args: &Value,
    ) -> Reply<()> {
        if Plan::watch(server, args).as_ref() != Ok(&(plan.clone(), second.clone())) {
            return Err(STALE);
        }
        let mut follow = Watch::new(&std::iter::once(plan).chain(&second).collect::<Vec<_>>())?;
        self.check()?;
        let mut child = Child::watch(server, plan, second.as_ref())?;
        self.set("watching", false, Value::Null);
        let mut stop: Option<Instant> = None;
        let clean = loop {
            match child.line(WATCH_TICK) {
                Ok(Some(line)) if follow.event(&line).is_some() => {
                    let mut state = self.state.lock().unwrap();
                    state["watch"] = follow.report();
                    // Only a finished run is news to a waiting client.
                    if serde_json::from_slice::<Value>(&line)
                        .is_ok_and(|e| e["status"] != "running")
                    {
                        state["revision"] = json!(state["revision"].as_u64().unwrap_or(0) + 1);
                        self.changed.notify_all();
                    }
                }
                Err(RecvTimeoutError::Disconnected) => break true,
                Err(RecvTimeoutError::Timeout) => (),
                _ => {
                    child.terminate();
                    break false;
                }
            }
            if self.stopped() && stop.is_none() {
                child.terminate();
                stop = Some(Instant::now());
            }
            if stop.is_some_and(|time| time.elapsed() > child.grace) {
                child.kill();
            }
        };
        let exit = child.wait();
        let cancelled = self.stopped() || exit == Some(130);
        follow.end(cancelled);
        self.state.lock().unwrap()["watch"] = follow.report();
        let (status, message) = if cancelled {
            ("cancelled", CANCEL)
        } else if clean {
            ("ended", ENDED)
        } else {
            ("unknown", UNKNOWN)
        };
        self.set(status, true, json!({"message":message,"exit_code":exit}));
        Ok(())
    }

    /// Keep the end of guest output. A long log never stops the guest.
    fn tail(&self, child: &mut Child) -> Vec<u8> {
        let mut bytes = Vec::new();
        let mut stop: Option<Instant> = None;
        loop {
            match child.line(TICK) {
                Ok(line) => bytes.extend(line.unwrap_or_default()),
                Err(RecvTimeoutError::Disconnected) => return bytes,
                Err(RecvTimeoutError::Timeout) => (),
            }
            if bytes.len() > 2 * runtime::TAIL {
                bytes.drain(..bytes.len() - runtime::TAIL);
                // The cut can separate a secret from its key. Control bytes redact the line.
                let end = bytes.iter().position(|byte| *byte == b'\n').unwrap_or(0);
                bytes[..end].fill(0);
            }
            if self.stopped() && stop.is_none() {
                child.terminate();
                stop = Some(Instant::now());
            }
            if stop.is_some_and(|time| time.elapsed() > child.grace) {
                child.kill();
            }
        }
    }

    /// Collect output until the child ends or has sent `limit` lines.
    fn follow(&self, child: &mut Child, limit: usize) -> Option<Vec<u8>> {
        let mut bytes = Vec::new();
        let mut lines = 0;
        let mut stop: Option<Instant> = None;
        while lines < limit {
            match child.line(TICK) {
                Ok(Some(line)) if bytes.len() + line.len() <= LIMIT as usize => {
                    bytes.extend(line);
                    lines += 1;
                }
                Err(RecvTimeoutError::Disconnected) => break,
                Err(RecvTimeoutError::Timeout) => (),
                _ => {
                    child.kill();
                    return None;
                }
            }
            if self.stopped() && stop.is_none() {
                child.terminate();
                stop = Some(Instant::now());
            }
            if stop.is_some_and(|time| time.elapsed() > child.grace) {
                child.kill();
            }
        }
        Some(bytes)
    }

    /// Reduce the CLI output to a status and a bounded result.
    fn outcome(
        &self,
        server: &Discovery,
        plan: &Plan,
        bytes: Option<Vec<u8>>,
        exit: Option<i32>,
        approval_ms: u128,
        start: Instant,
    ) -> (String, Value) {
        let bench = plan.args.first().is_some_and(|name| name == "bench");
        let Some(mut result) = bytes
            .as_deref()
            .and_then(|raw| output::terminal(plan, raw, exit))
        else {
            if let Some((state, message)) =
                runtime::unfinished(plan, exit).or_else(|| stack::unfinished(plan, exit))
            {
                return (
                    state.to_owned(),
                    json!({"message":message,"exit_code":exit,"approval_ms":approval_ms,
                    "elapsed_ms":start.elapsed().as_millis()}),
                );
            }
            // The CLI reports a run before any project code starts. A clean exit
            // without that report ran nothing, so a new request is safe.
            let ended = match (bytes.as_deref(), exit) {
                (Some([]), Some(75)) => Some(("busy", BUSY)),
                // A worker can fail after it received files. Never say it did nothing.
                (Some([]), Some(1)) if plan.task == image::TASK && self.stopped() => {
                    Some(("cancelled", UNPUBLISHED))
                }
                (Some([]), Some(1)) if plan.task == image::TASK => Some(("failed", UNPUBLISHED)),
                // A batch reports only its complete summary.
                (_, Some(130)) if bench => Some(("cancelled", PARTIAL)),
                (Some([]), Some(1)) if bench => Some(("incomplete", PARTIAL)),
                (Some([]), Some(130)) => Some(("cancelled", WAITING)),
                (Some([]), Some(code)) if code != 0 => Some(("not_started", REFUSED)),
                _ => None,
            };
            if let Some((state, message)) =
                ended.filter(|_| plan.digest.is_some() || plan.task == image::TASK)
            {
                return (
                    state.to_owned(),
                    json!({"message":message,"exit_code":exit,"approval_ms":approval_ms,
                    "elapsed_ms":start.elapsed().as_millis()}),
                );
            }
            // Never invent success or launch again if the response was lost
            // or truncated.
            let history = server
                .call("nativebuild_history", &json!({"project":plan.root}))
                .ok();
            let state = if self.stopped() {
                "cancelled"
            } else {
                "unknown"
            };
            return (
                state.to_owned(),
                json!({"message":UNKNOWN,"exit_code":exit,"history":history,
                "approval_ms":approval_ms,"elapsed_ms":start.elapsed().as_millis()}),
            );
        };
        result["approval_ms"] = json!(approval_ms);
        result["elapsed_ms"] = json!(start.elapsed().as_millis());
        let state = result["status"].as_str().unwrap().to_owned();
        (state, result)
    }
}

impl Runs {
    pub(super) fn submit(
        &mut self,
        server: &Arc<Discovery>,
        name: &str,
        args: &Value,
    ) -> Reply<Value> {
        let key = args["request_key"].as_str().ok_or(FAILED)?;
        let input = json!([name, args]);
        if let Some(entry) = self.entries.get(key) {
            if input != entry.input {
                return Err("Request key already used for different arguments.");
            }
            return Ok(entry.job.snapshot(0));
        }
        if self.entries.len() >= 128 {
            return Err("Connection request limit reached. Reconcile history and reconnect.");
        }
        // Four waiting runs must not block a request to resume the queue.
        let control = queue::CONTROLS.contains(&name);
        let active = self.entries.values().filter(|e| {
            e.input[0]
                .as_str()
                .is_some_and(|n| queue::CONTROLS.contains(&n))
                == control
                && e.thread.as_ref().is_some_and(|t| !t.is_finished())
        });
        if active.count() >= 4 {
            return Err("Four requests are active. Wait for one to finish.");
        }
        let host = approval::available(server, None);
        let (plan, launch) = if name == "nativebuild_watch" {
            let (plan, second) = Plan::watch(server, args)?;
            for plan in std::iter::once(&plan).chain(&second) {
                // The CLI follows later edits. Another watch would repeat them.
                if self.entries.values().any(|e| e.job.watches(plan)) {
                    return Err("Already watching this task. Follow its handle.");
                }
            }
            (plan, Launch::Watch(second))
        } else if control {
            (queue::plan(server, name, args)?, Launch::Control)
        } else if name == "nativebuild_session" {
            let (plan, lease) = self.sessions.open(server, name, args)?;
            (plan, Launch::Session(lease))
        } else {
            let (plan, held) = match Plan::open(server, name, args, host) {
                // Name every blocker. This request can be repeated unchanged.
                Err(stack::BLOCKED) => return stack::blockers(server, name, args),
                other => other?,
            };
            (plan, held.map_or(Launch::Later, Launch::Held))
        };
        let mut review = plan.review.clone();
        if let Launch::Watch(Some(second)) = &launch {
            review["also"] = second.review.clone();
        }
        let host = host && approval::available(server, Some(&review));
        let session = match &launch {
            Launch::Session(lease) => Some(lease.slot()),
            _ => None,
        };
        if self.entries.values().any(|e| {
            let projects = [&e.job.review["project"], &e.job.review["also"]["project"]];
            let requested = [&review["project"], &review["also"]["project"]];
            requested
                .iter()
                .any(|p| p.is_string() && projects.contains(p))
                && e.job.state.lock().unwrap()["status"] == "unknown"
        }) {
            return Err(UNKNOWN);
        }
        let job = Arc::new(Job::new(review)?);
        let thread = if !host {
            job.set(
                "review_only",
                true,
                json!({"message":"Nothing ran. This request needs an answer and no approval window is open. Ask the user to run nativebuild approve in their own terminal, then submit a new request."}),
            );
            None
        } else {
            job.set("awaiting_approval", false, Value::Null);
            let (worker, server, name, args) =
                (job.clone(), server.clone(), name.to_owned(), args.clone());
            Some(
                thread::Builder::new()
                    .spawn(move || {
                        if let Err(message) = worker.process(&server, &plan, launch, &name, &args) {
                            let status = if worker.stopped() {
                                "cancelled"
                            } else if message == STALE {
                                "stale"
                            } else {
                                "refused"
                            };
                            worker.set(status, true, json!({"message":message}));
                        }
                    })
                    .map_err(|_| FAILED)?,
            )
        };
        let response = job.snapshot(0);
        self.entries.insert(
            key.to_owned(),
            Entry {
                input,
                job,
                thread,
                session,
            },
        );
        Ok(response)
    }

    pub(super) fn request(&self, args: &Value) -> Reply<Value> {
        let entry = self
            .entries
            .values()
            .find(|e| args["handle"] == e.job.handle)
            .ok_or("Unknown handle for this connection.")?;
        if args["cancel"] == true {
            entry.job.cancel.store(true, Ordering::Release);
            // After its last request, this closes the retained session.
            if let Some(slot) = &entry.session {
                slot.close();
            }
        }
        Ok(entry
            .job
            .snapshot(args["wait_ms"].as_u64().unwrap_or_default()))
    }
}

impl Drop for Runs {
    fn drop(&mut self) {
        for entry in self.entries.values() {
            entry.job.cancel.store(true, Ordering::Release);
        }
        for entry in self.entries.values_mut() {
            if let Some(worker) = entry.thread.take() {
                let _ = worker.join();
            }
        }
    }
}
