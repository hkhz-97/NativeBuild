//! One CLI child. A held child has shown its plan and waits for a digest on
//! private stdin. Dropping it before then starts no project code.
use super::{Discovery, Plan, Reply, FAILED, LIMIT};
use crate::agent::{runtime, stack};
use nix::{
    sys::signal::{kill, Signal},
    unistd::Pid,
};
use serde_json::Value;
use std::io::{BufRead, BufReader, Read, Write};
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{ExitStatus, Stdio};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

/// Time for the CLI to stop its project children before it is killed.
const GRACE: Duration = Duration::from_secs(15);
/// The CLI verifies shutdown and removes each guest that it created.
const GUEST_GRACE: Duration = Duration::from_secs(120);

pub(in crate::agent) struct Child {
    process: std::process::Child,
    /// Complete lines. A `None` marks lost output. A closed channel is a clean end.
    lines: Receiver<Option<Vec<u8>>>,
    reader: Option<JoinHandle<()>>,
    /// A session retains hosts and private copies that need an orderly exit.
    session: bool,
    /// Time to stop project children, or to remove a guest, before a kill.
    pub grace: Duration,
}

impl Child {
    /// Start an approved plan. An inline child still needs `send`.
    pub fn start(server: &Discovery, plan: &Plan) -> Reply<Self> {
        let approval = match &plan.digest {
            Some(digest) if !plan.inline => vec!["--approve", digest],
            Some(_) => vec!["--approve", "-"],
            None => vec![],
        };
        // A guest command ends the options. Keep the approval in front of it.
        let end = plan.args.iter().position(|arg| arg == "--");
        let (options, guest) = plan.args.split_at(end.unwrap_or(plan.args.len()));
        let approval: Vec<_> = approval
            .into_iter()
            .chain(guest.iter().map(String::as_str))
            .collect();
        let mut child = Self::spawn(server, &plan.root, options, &approval, plan.inline)?;
        if runtime::manages(plan) || stack::manages(plan) {
            child.grace = GUEST_GRACE;
        }
        Ok(child)
    }

    /// Show a workflow plan before the host has decided.
    pub fn hold(server: &Discovery, root: &Path, args: &[String]) -> Reply<Self> {
        Self::spawn(server, root, args, &["--approve", "-"], true)
    }

    /// Follow edits to one or two approved projects.
    pub fn watch(server: &Discovery, plan: &Plan, second: Option<&Plan>) -> Reply<Self> {
        let mut approval = vec!["--approve", plan.digest.as_deref().ok_or(FAILED)?];
        if let Some(second) = second {
            server.root(second.root.to_str())?;
            approval.extend([
                "--also",
                second.root.to_str().ok_or(FAILED)?,
                &second.task,
                second.digest.as_deref().ok_or(FAILED)?,
            ]);
        }
        Self::spawn(server, &plan.root, &plan.args, &approval, false)
    }

    /// Open a session. It runs nothing until it receives a reviewed challenge.
    pub fn session(server: &Discovery, root: &Path, args: &[String]) -> Reply<Self> {
        let mut child = Self::spawn(server, root, args, &[], true)?;
        child.session = true;
        Ok(child)
    }

    /// Follow a read-only stream. It needs no approval and holds no state.
    pub fn listen(server: &Discovery, root: &Path, args: &[String]) -> Reply<Self> {
        Self::spawn(server, root, args, &[], false)
    }

    fn spawn(
        server: &Discovery,
        root: &Path,
        args: &[String],
        approval: &[&str],
        input: bool,
    ) -> Reply<Self> {
        server.current()?;
        server.root(root.to_str())?;
        let mut cmd = server.command(root);
        cmd.args(args)
            .args(approval)
            .env("NATIVEBUILD_HOME", crate::state_dir().map_err(|_| FAILED)?)
            .stdin(if input { Stdio::piped() } else { Stdio::null() })
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .process_group(0);
        if let Some(home) = std::env::var_os("HOME") {
            cmd.env("HOME", home);
        }
        let mut process = cmd.spawn().map_err(|_| FAILED)?;
        let mut pipe = BufReader::new(process.stdout.take().unwrap());
        let partial = runtime::prints_guest_output(args);
        let (tx, lines) = mpsc::channel();
        let reader = thread::spawn(move || loop {
            let mut line = Vec::new();
            let read = pipe.by_ref().take(LIMIT).read_until(b'\n', &mut line);
            if matches!(read, Ok(0)) {
                return;
            }
            // Guest output can end anywhere. Reports always end with a newline.
            let complete = read.is_ok() && (partial || line.ends_with(b"\n"));
            if tx.send(complete.then_some(line)).is_err() || !complete {
                return;
            }
        });
        Ok(Self {
            process,
            lines,
            reader: Some(reader),
            session: false,
            grace: GRACE,
        })
    }

    /// Read the plan from a child that shows one.
    pub fn review(&self) -> Option<Value> {
        let line = self.lines.recv_timeout(Duration::from_secs(15)).ok()??;
        serde_json::from_slice(&line).ok()
    }

    pub fn send(&mut self, line: &str) {
        // A child that exited early is reported by its missing output.
        if let Some(input) = &mut self.process.stdin {
            let _ = writeln!(input, "{line}");
        }
    }

    pub fn line(&self, wait: Duration) -> Result<Option<Vec<u8>>, RecvTimeoutError> {
        self.lines.recv_timeout(wait)
    }

    pub fn terminate(&self) {
        let _ = kill(Pid::from_raw(self.process.id() as i32), Signal::SIGTERM);
    }

    pub fn kill(&mut self) {
        let _ = self.process.kill();
    }

    pub fn exited(&mut self) -> bool {
        !matches!(self.process.try_wait(), Ok(None))
    }

    /// End input. A session shuts down its hosts and removes private copies.
    pub fn hangup(&mut self) {
        self.process.stdin.take();
    }

    pub fn wait(&mut self) -> Option<i32> {
        let status = self.process.wait().ok();
        if let Some(reader) = self.reader.take() {
            let _ = reader.join();
        }
        status.as_ref().and_then(ExitStatus::code)
    }
}

impl Drop for Child {
    fn drop(&mut self) {
        // The leader is reaped here unless wait already did so.
        if self.reader.is_none() {
            return;
        }
        if self.session {
            self.hangup();
            let start = Instant::now();
            let mut signalled = false;
            while !self.exited() && start.elapsed() < GRACE {
                if !signalled && start.elapsed() > GRACE / 3 {
                    self.terminate();
                    signalled = true;
                }
                thread::sleep(Duration::from_millis(2));
            }
        }
        self.kill();
        self.wait();
    }
}
