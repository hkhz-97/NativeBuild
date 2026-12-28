use super::{
    app_build::Build,
    session_host::{hold_locks, spawn_host},
};
use crate::{incremental, task, R};
use nix::{
    errno::Errno,
    sys::signal::{killpg, Signal},
    unistd::Pid,
};
use std::cell::RefCell;
use std::ffi::OsString;
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus};
use std::time::{Duration, Instant};

pub(crate) struct Host(RefCell<Option<Runner>>);

#[derive(PartialEq)]
pub(super) enum Target {
    Snapshot,
    Checkout,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum NextCall {
    ShowConfig,
    Check,
}

enum Operation {
    Preload,
    Project,
    Next(NextCall),
}

#[derive(PartialEq)]
struct Launch {
    project: PathBuf,
    target: Target,
    node: OsString,
    env: Vec<(OsString, Option<OsString>)>,
}

struct Runner {
    launch: Launch,
    child: Child,
    socket: UnixStream,
    lifetime: io::PipeReader,
    sequence: u32,
    project_ready: bool,
    active: Option<Request>,
}

struct Request {
    operation: Operation,
    holder: Child,
    deadline: Instant,
    reply: [u8; 6],
    received: usize,
}

impl Host {
    pub(crate) fn new() -> Self {
        Self(RefCell::new(None))
    }

    pub(crate) fn started(&self) -> bool {
        self.0.borrow().is_some()
    }

    pub(super) fn preload(
        &self,
        project: &Path,
        work: &Path,
        command: Command,
        checkout: &Build,
    ) -> R<()> {
        if self.started() {
            return Err("Compiler preload requires a new checkout host".into());
        }
        self.launch(
            project,
            work,
            command,
            checkout,
            Target::Checkout,
            Operation::Preload,
        )
    }

    pub(super) fn start(
        &self,
        project: &Path,
        work: &Path,
        command: Command,
        checkout: &Build,
        target: Target,
    ) -> R<()> {
        self.launch(project, work, command, checkout, target, Operation::Project)
    }

    fn launch(
        &self,
        project: &Path,
        work: &Path,
        command: Command,
        checkout: &Build,
        target: Target,
        operation: Operation,
    ) -> R<()> {
        let launch = Launch {
            project: project.to_owned(),
            target,
            node: command.get_program().to_owned(),
            env: command
                .get_envs()
                .filter(|(k, _)| *k != "HOME" && *k != "TMPDIR")
                .map(|(k, v)| (k.to_owned(), v.map(ToOwned::to_owned)))
                .collect(),
        };
        let mut slot = self.0.borrow_mut();
        let runner = match slot.as_mut() {
            Some(r) if r.launch == launch => r,
            Some(_) => return Err("Compiler settings changed. Start a new session.".into()),
            None => slot.insert(Runner::spawn(launch, command)?),
        };
        let result = runner.start(work, checkout, operation);
        drop(slot);
        self.stop_on_error(result)
    }

    pub(super) fn start_next(
        &self,
        project: &Path,
        work: &Path,
        checkout: &Build,
        call: NextCall,
    ) -> R<()> {
        let result = match self.0.borrow_mut().as_mut() {
            Some(r)
                if r.launch.target == Target::Checkout
                    && r.launch.project == project
                    && r.project_ready =>
            {
                r.start(work, checkout, Operation::Next(call))
            }
            _ => Err("Missing matching verification compiler".into()),
        };
        self.stop_on_error(result)
    }

    fn stop_on_error<T>(&self, result: R<T>) -> R<T> {
        if result.is_err() {
            self.stop()?;
        }
        result
    }

    pub(super) fn wait(
        &self,
        interrupted: &task::Interrupts,
        cancelled: &impl Fn() -> R<bool>,
    ) -> R<Option<ExitStatus>> {
        let result = (|| {
            while !cancelled()? {
                if let Some(exit) = self.poll()? {
                    return Ok(Some(exit));
                }
                interrupted.wait_with(self.control_fd()?)?;
            }
            Ok(None)
        })();
        if !matches!(result, Ok(Some(_))) {
            self.stop()?;
        }
        result
    }

    pub(crate) fn control_fd(&self) -> R<std::os::fd::RawFd> {
        Ok(self
            .0
            .borrow()
            .as_ref()
            .ok_or("Missing compiler host")?
            .socket
            .as_raw_fd())
    }

    pub(crate) fn poll(&self) -> R<Option<ExitStatus>> {
        let result = self
            .0
            .borrow_mut()
            .as_mut()
            .ok_or("Missing compiler host")?
            .poll();
        self.stop_on_error(result)
    }

    pub(crate) fn stop(&self) -> R<()> {
        if let Some(mut runner) = self.0.borrow_mut().take() {
            runner.stop()?;
        }
        Ok(())
    }
}

impl Drop for Host {
    fn drop(&mut self) {
        if let Err(error) = self.stop() {
            let _ = writeln!(io::stderr(), "Compiler host cleanup failed: {error}");
        }
    }
}

impl Runner {
    fn spawn(launch: Launch, mut command: Command) -> R<Self> {
        let (socket, peer) = UnixStream::pair()?;
        socket.set_nonblocking(true)?;
        let (lifetime, writer) = io::pipe()?;
        let fd = peer.as_raw_fd();
        if launch.target == Target::Checkout {
            command.arg("--max-semi-space-size=8");
        }
        command
            .current_dir("/")
            .args([
                "--input-type=commonjs",
                "--eval",
                include_str!("compiler_host.cjs"),
                "--",
            ])
            .arg(fd.to_string())
            .arg(
                launch
                    .project
                    .join("node_modules/typescript/lib/typescript.js"),
            );
        match launch.target {
            Target::Snapshot => command.arg(incremental::INFO),
            Target::Checkout => command.arg(incremental::VERIFY_INFO).arg(&launch.project),
        };
        let child = spawn_host(command, peer, writer)?;
        Ok(Self {
            launch,
            child,
            socket,
            lifetime,
            sequence: 0,
            project_ready: false,
            active: None,
        })
    }

    fn start(&mut self, work: &Path, checkout: &Build, operation: Operation) -> R<()> {
        if self.active.is_some() {
            return Err("A compiler request is already in progress".into());
        }
        self.sequence = self
            .sequence
            .checked_add(1)
            .ok_or("Compiler session exhausted")?;
        let mut request = match operation {
            Operation::Preload => serde_json::to_vec(&(self.sequence, work, "preload"))?,
            Operation::Project => serde_json::to_vec(&(self.sequence, work))?,
            Operation::Next(NextCall::ShowConfig) => {
                serde_json::to_vec(&(self.sequence, work, "config"))?
            }
            Operation::Next(NextCall::Check) => serde_json::to_vec(&(self.sequence, work, "next"))?,
        };
        request.push(b'\n');

        self.active = Some(Request {
            operation,
            holder: hold_locks(&self.lifetime, checkout)?,
            deadline: Instant::now() + Duration::from_secs(30 * 60),
            reply: [0; 6],
            received: 0,
        });
        self.socket.write_all(&request)?;
        Ok(())
    }

    fn poll(&mut self) -> R<Option<ExitStatus>> {
        let request = self.active.as_mut().ok_or("No pending compiler request")?;
        if Instant::now() >= request.deadline {
            return Err("Compiler session request timed out".into());
        }
        // Host exit also closes the holder's lifetime pipe. Prefer EOF when both are gone.
        let holder_lost = request.holder.try_wait()?.is_some();
        match self.socket.read(&mut request.reply[request.received..]) {
            Ok(0) => return Err("Compiler host closed without a complete result".into()),
            _ if holder_lost => return Err("Compiler session lost its lease holder".into()),
            Ok(n) => request.received += n,
            Err(e)
                if matches!(
                    e.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                ) =>
            {
                return Ok(None);
            }
            Err(e) => return Err(e.into()),
        }
        if request.received < 5 {
            return Ok(None);
        }
        let code = request.reply[4];
        if request.received != 5 || request.reply[..4] != self.sequence.to_be_bytes() || code > 2 {
            return Err("Invalid compiler host reply".into());
        }
        if matches!(request.operation, Operation::Project) {
            self.project_ready = code == 0;
        }
        self.release()?;
        Ok(Some(ExitStatus::from_raw(i32::from(code) << 8)))
    }

    fn release(&mut self) -> R<()> {
        if let Some(mut request) = self.active.take() {
            let _ = request.holder.kill();
            request.holder.wait()?;
        }
        Ok(())
    }

    fn stop(&mut self) -> R<()> {
        // An idle process has no work left. Signal its group before reaping the leader.
        let group = Pid::from_raw(self.child.id() as i32);
        let stopped = if self.active.is_some() {
            task::stop_group(&mut self.child)
        } else {
            match killpg(group, Signal::SIGKILL) {
                Ok(()) | Err(Errno::ESRCH) => {
                    self.child.wait()?;
                    task::wait_for_group_exit(|| killpg(group, None), Duration::from_secs(2))
                }
                Err(_) => task::stop_group(&mut self.child),
            }
        };
        self.release()?;
        stopped
    }
}

#[test]
fn compiler_eof_takes_precedence_over_a_lost_lease() -> R<()> {
    fn exited() -> io::Result<Child> {
        let mut child = Command::new("/usr/bin/true").spawn()?;
        assert!(child.wait()?.success());
        Ok(child)
    }

    fn failure(reply: Option<&[u8]>) -> R<String> {
        let (socket, mut peer) = UnixStream::pair()?;
        socket.set_nonblocking(true)?;
        let mut runner = Runner {
            launch: Launch {
                project: PathBuf::new(),
                target: Target::Snapshot,
                node: OsString::new(),
                env: vec![],
            },
            child: exited()?,
            socket,
            lifetime: io::pipe()?.0,
            sequence: 1,
            project_ready: false,
            active: Some(Request {
                operation: Operation::Project,
                holder: exited()?,
                deadline: Instant::now() + Duration::from_secs(30),
                reply: [0; 6],
                received: 0,
            }),
        };
        match reply {
            // A concurrent test can briefly inherit the peer across fork.
            // Signal EOF on the socket even while that duplicate is open.
            None => peer.shutdown(std::net::Shutdown::Write)?,
            Some(bytes) => peer.write_all(bytes)?,
        }
        Ok(runner.poll().unwrap_err().to_string())
    }

    let lost = "Compiler session lost its lease holder";
    assert_eq!(failure(Some(&[]))?, lost);
    assert_eq!(failure(Some(&[0, 0, 0, 1, 0]))?, lost);
    assert_eq!(
        failure(None)?,
        "Compiler host closed without a complete result"
    );
    Ok(())
}
