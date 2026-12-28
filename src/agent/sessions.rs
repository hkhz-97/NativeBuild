//! Retained CLI sessions. One connection owns at most one child for each
//! checkout and mode. Every request needs its own host decision, and the CLI
//! issues a new single-use challenge for each review.
use super::approval::{Plan, Reply};
use super::mcp::discovery::Discovery;
use super::runs::Child;
use serde_json::Value;
use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

const OPEN: usize = 4;
const BUSY: &str = "This session has an active request. Wait for it to finish.";
const FULL: &str = "Four sessions are open. Cancel a finished session request to close one.";
const FAILED: &str = "Session unavailable. Inspect the checkout and local dependencies.";

#[derive(Default)]
enum State {
    #[default]
    Closed,
    /// Waiting for a request, with the options that started it.
    Idle(Child, Vec<String>),
    Busy,
}

#[derive(Clone, Default)]
pub(super) struct Slot(Arc<Mutex<State>>);

impl Slot {
    /// Close an idle session. An active one belongs to its request.
    pub fn close(&self) {
        let mut state = self.0.lock().unwrap();
        if matches!(*state, State::Idle(..)) {
            *state = State::Closed;
        }
    }
}

/// Exclusive use of one session. Dropping it closes the child.
pub(super) struct Lease {
    child: Option<Child>,
    args: Vec<String>,
    slot: Slot,
}

impl Lease {
    pub fn child(&mut self) -> &mut Child {
        self.child.as_mut().unwrap()
    }

    /// Keep the child for the next request.
    pub fn retain(mut self) {
        if let Some(mut child) = self.child.take() {
            if !child.exited() {
                *self.slot.0.lock().unwrap() = State::Idle(child, std::mem::take(&mut self.args));
            }
        }
    }

    pub fn slot(&self) -> Slot {
        self.slot.clone()
    }
}

impl Drop for Lease {
    fn drop(&mut self) {
        drop(self.child.take());
        let mut state = self.slot.0.lock().unwrap();
        if matches!(*state, State::Busy) {
            *state = State::Closed;
        }
    }
}

#[derive(Default)]
pub(super) struct Sessions(BTreeMap<(PathBuf, String), Slot>);

impl Sessions {
    /// Review the next request in its session. Open the session if necessary.
    pub fn open(&mut self, server: &Discovery, name: &str, args: &Value) -> Reply<(Plan, Lease)> {
        let (root, argv, mode) = Plan::session_options(server, name, args)?;
        self.sweep();
        let key = (root.to_owned(), mode);
        if !self.0.contains_key(&key) && self.0.len() >= OPEN {
            return Err(FULL);
        }
        let slot = self.0.entry(key).or_default().clone();
        let previous = {
            let mut state = slot.0.lock().unwrap();
            if matches!(*state, State::Busy) {
                return Err(BUSY);
            }
            std::mem::replace(&mut *state, State::Busy)
        };
        let mut lease = Lease {
            child: None,
            args: argv,
            slot,
        };
        if let State::Idle(child, args) = previous {
            // Changed options need a new session. So does a session that
            // expired or refused changed dependencies during its review.
            if args == lease.args {
                lease.child = Some(child);
                if let Ok(plan) = Self::review(server, root, &mut lease) {
                    return Ok((plan, lease));
                }
            }
        }
        // Stop the previous child first. A mode never has two owners.
        drop(lease.child.take());
        lease.child = Some(Child::session(server, root, &lease.args)?);
        let plan = Self::review(server, root, &mut lease)?;
        Ok((plan, lease))
    }

    fn review(server: &Discovery, root: &std::path::Path, lease: &mut Lease) -> Reply<Plan> {
        lease.child().send("inspect");
        let event = lease.child().review().ok_or(FAILED)?;
        Plan::session(server, root, &lease.args, &event)
    }

    /// Reap expired children and forget closed sessions.
    pub fn sweep(&mut self) {
        self.0.retain(|_, slot| {
            let mut state = slot.0.lock().unwrap();
            if let State::Idle(child, _) = &mut *state {
                if child.exited() {
                    *state = State::Closed;
                }
            }
            !matches!(*state, State::Closed)
        });
    }
}

impl Drop for Sessions {
    fn drop(&mut self) {
        // End every input first so that the sessions shut down together.
        for slot in self.0.values() {
            if let State::Idle(child, _) = &mut *slot.0.lock().unwrap() {
                child.hangup();
            }
        }
        for slot in self.0.values() {
            slot.close();
        }
    }
}
