//! One Vitest host per explicitly supervised session. Locks stay with the
//! current run. Node inherits a control socket and a pipe marking its lifetime.
use crate::{core::trace, task, workspace::SessionInputs, R};
use nix::{
    errno::Errno,
    sys::signal::{killpg, Signal},
    unistd::Pid,
};
use std::io::ErrorKind::{Interrupted, TimedOut, WouldBlock};
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::time::{Duration, Instant};
use tempfile::TempDir;

const DEADLINE: Duration = Duration::from_secs(30 * 60);

#[derive(Default)]
pub(crate) struct Host {
    runner: std::cell::RefCell<Option<Runner>>,
    pub inputs: SessionInputs,
}

impl Host {
    pub(crate) fn new() -> Self {
        Self::default()
    }

    pub(crate) fn started(&self) -> bool {
        self.runner.borrow().is_some()
    }

    pub(crate) fn run(
        &self,
        project: &Path,
        node: &Path,
        report: &Path,
        workers: u8,
        checkout: &super::app_build::Build,
        cancelled: impl Fn() -> R<bool>,
    ) -> R<Option<ExitStatus>> {
        let mut slot = self.runner.borrow_mut();
        let mut holder = None;
        let result = (|| {
            if cancelled()? {
                return Ok(None);
            }
            let runner = match slot.as_mut() {
                Some(r) if r.project == project && r.node == node && r.workers == workers => r,
                Some(_) => {
                    return Err("Vitest session settings changed. Start a new session.".into())
                }
                None => slot.insert(Runner::spawn(project, node, workers)?),
            };
            holder = Some(hold_locks(&runner.lifetime, checkout)?);
            runner.request(report, &self.inputs, cancelled)
        })();
        // Keep only completed requests. Cancel before the current lease ends.
        if !matches!(result, Ok(Some(_))) {
            if let Some(mut runner) = slot.take() {
                task::stop_group(&mut runner.child)?;
            }
        }
        if let Some(mut child) = holder {
            // The parent still holds its own copies until the final rechecks.
            let _ = child.kill();
            child.wait()?;
        }
        result
    }

    pub(crate) fn shutdown(&self) -> R<()> {
        if let Some(mut runner) = self.runner.borrow_mut().take() {
            runner.shutdown()?;
        }
        Ok(())
    }
}

impl Drop for Host {
    fn drop(&mut self) {
        if let Err(error) = self.shutdown() {
            let _ = writeln!(io::stderr(), "Vitest session cleanup failed: {error}");
        }
    }
}

struct Runner {
    child: Child,
    socket: UnixStream,
    lifetime: io::PipeReader,
    sequence: u32,
    project: PathBuf,
    node: PathBuf,
    workers: u8,
    _home: TempDir,
}

// Include the canonical checkout prefix only once. Never send a partial
// set of approved files when the complete request exceeds the limit.
fn request_line(id: u32, report: &Path, project: &Path, files: &[(&Path, &str)]) -> R<Vec<u8>> {
    let mut line = Vec::new();
    if let Some(prefix) = project.to_str().filter(|_| !files.is_empty()) {
        serde_json::to_writer(&mut line, &(id, report, prefix, files))?;
    }
    if line.is_empty() || line.len() > SessionInputs::MAX_REQUEST_BYTES {
        line = serde_json::to_vec(&(id, report, "", &files[..0]))?;
    }
    line.push(b'\n');
    Ok(line)
}

// A long-lived host cannot inherit a per-request lease. Keep the same
// checkout and scheduler descriptors as a one-shot launch in a short-lived
// reader instead. On a hard CLI exit it holds them until Node dies and the
// pipe reaches EOF. The pipe carries no data and has exactly one writer.
pub(super) fn hold_locks(
    lifetime: &io::PipeReader,
    checkout: &super::app_build::Build,
) -> R<Child> {
    let mut holder = Command::new("/bin/cat");
    holder
        .env_clear()
        .current_dir("/")
        .stdin(lifetime.try_clone()?)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .process_group(0);
    checkout.inherit_checkout(&mut holder)?;
    crate::core::lease::inherit(&mut holder)?;
    Ok(holder.spawn()?)
}

pub(super) fn spawn_host(
    mut command: Command,
    peer: UnixStream,
    writer: io::PipeWriter,
) -> R<Child> {
    let fd = peer.as_raw_fd();
    let writer_fd = writer.as_raw_fd();
    if fd < 3 || writer_fd < 3 {
        return Err("Invalid session control descriptor".into());
    }
    // SAFETY: peer and writer live through spawn. Change only the child's descriptor
    // flags and use only async-signal-safe operations after fork.
    unsafe {
        command.pre_exec(move || {
            if nix::libc::fcntl(fd, nix::libc::F_SETFD, 0) < 0
                || nix::libc::fcntl(writer_fd, nix::libc::F_SETFD, 0) < 0
            {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let child = command.spawn()?;
    drop(peer);
    drop(writer);
    trace::child_started();
    Ok(child)
}

impl Runner {
    fn spawn(project: &Path, node: &Path, workers: u8) -> R<Self> {
        let home = tempfile::Builder::new()
            .prefix("nativebuild-vitest-")
            .tempdir()?;
        let root = home.path().canonicalize()?;
        let script = root.join("session_host.mjs");
        std::fs::write(&script, include_bytes!("session_host.mjs"))?;
        std::fs::write(
            root.join("first_failure.mjs"),
            include_bytes!("first_failure.mjs"),
        )?;
        let (socket, peer) = UnixStream::pair()?;
        socket.set_read_timeout(Some(Duration::from_millis(50)))?;
        socket.set_write_timeout(Some(Duration::from_secs(1)))?;
        let fd = peer.as_raw_fd();
        let (lifetime, writer) = io::pipe()?;
        let path = std::env::join_paths([
            node.parent().ok_or("Missing Node directory")?,
            Path::new("/usr/bin"),
            Path::new("/bin"),
        ])?;
        let mut command = task::node_command(node, &root);
        command
            .current_dir(project)
            .env("PATH", path)
            .env("NEXT_TELEMETRY_DISABLED", "1")
            .env(
                "NODE_COMPILE_CACHE",
                project.join(".next/cache/nativebuild-node"),
            )
            // Limit young-generation memory retained by the long-lived test host.
            .arg("--max-semi-space-size=2")
            .arg(script)
            .arg(fd.to_string())
            .arg(workers.to_string());
        let child = spawn_host(command, peer, writer)?;
        Ok(Self {
            child,
            socket,
            lifetime,
            sequence: 0,
            project: project.to_owned(),
            node: node.to_owned(),
            workers,
            _home: home,
        })
    }

    fn request(
        &mut self,
        report: &Path,
        inputs: &SessionInputs,
        cancelled: impl Fn() -> R<bool>,
    ) -> R<Option<ExitStatus>> {
        self.sequence = self
            .sequence
            .checked_add(1)
            .ok_or("Vitest session exhausted")?;
        let request = request_line(
            self.sequence,
            report,
            &self.project,
            &inputs.relative_to(&self.project)?,
        )?;
        if cancelled()? {
            return Ok(None);
        }
        self.socket.write_all(&request)?;
        let Some(frame) = self.reply(DEADLINE, &cancelled)? else {
            return Ok(None);
        };
        if frame[..4] != self.sequence.to_be_bytes() || frame[4] > 1 {
            return Err("Invalid Vitest host reply".into());
        }
        if cancelled()? {
            return Ok(None);
        }
        Ok(Some(ExitStatus::from_raw(i32::from(frame[4]) << 8)))
    }

    fn reply(&mut self, timeout: Duration, cancelled: impl Fn() -> R<bool>) -> R<Option<[u8; 5]>> {
        let deadline = Instant::now() + timeout;
        // A fixed five-byte reply bounds reads independently of test output.
        let mut frame = [0; 5];
        let mut offset = 0;
        while offset < frame.len() {
            if cancelled()? {
                return Ok(None);
            }
            if Instant::now() >= deadline {
                return Err("Vitest session request timed out".into());
            }
            match self.socket.read(&mut frame[offset..]) {
                Ok(0) => return Err("Vitest host closed without a complete result".into()),
                Ok(size) => offset += size,
                Err(err) if matches!(err.kind(), Interrupted | WouldBlock | TimedOut) => continue,
                Err(err) => return Err(err.into()),
            }
        }
        Ok(Some(frame))
    }

    fn close_acknowledged(&mut self) -> R<bool> {
        self.socket
            .set_write_timeout(Some(Duration::from_millis(50)))?;
        self.socket.write_all(b"close\n")?;
        // Reserve sequence zero and status two exclusively for shutdown.
        Ok(self.reply(Duration::from_millis(150), || Ok(false))? == Some([0, 0, 0, 0, 2]))
    }

    fn shutdown(&mut self) -> R<()> {
        if std::thread::panicking() || !self.close_acknowledged().unwrap_or(false) {
            return task::stop_group(&mut self.child);
        }
        // Vitest finished closing. Keep the leader unreaped until any leftover
        // processes have been signaled, so the group ID cannot be reused.
        let group = Pid::from_raw(self.child.id() as i32);
        match killpg(group, Signal::SIGKILL) {
            Ok(()) | Err(Errno::ESRCH) => (),
            Err(_) => return task::stop_group(&mut self.child),
        }
        self.child.wait()?;
        task::wait_for_group_exit(|| killpg(group, None), Duration::from_secs(2))
    }
}

#[test]
fn session_inputs_keep_every_digest_that_fits_above_2048_files() -> R<()> {
    let checkout = tempfile::tempdir()?;
    let root = checkout.path().canonicalize()?;
    let dir = root.join("src");
    std::fs::create_dir(&dir)?;
    for i in 0..2049 {
        std::fs::write(dir.join(format!("{i}.js")), b"before")?;
    }
    let request = || -> R<_> {
        let (hash, inputs) = SessionInputs::review(&root)?;
        assert_eq!(hash, crate::workspace::app_hash(&root)?);
        let paths = inputs.relative_to(&root)?;
        let line = request_line(1, Path::new("/report.json"), &root, &paths)?;
        let parsed: serde_json::Value = serde_json::from_slice(&line)?;
        Ok((hash, paths.len(), parsed))
    };
    let (hash, count, short) = request()?;
    assert_eq!(count, 2049);
    assert_eq!(short[3].as_array().unwrap().len(), 2049);

    // The raw names fit, but escaping quotes pushes the JSON over the limit.
    let quoted = root.join("\"".repeat(30));
    std::fs::rename(dir, &quoted)?;
    let (_, count, escaped) = request()?;
    assert_eq!(count, 2049);
    assert_eq!(escaped, serde_json::json!([1, "/report.json", "", []]));

    // Even the raw names are too large. Hash everything without storing the list.
    let long = root.join("x".repeat(80));
    std::fs::rename(quoted, &long)?;
    let (renamed, count, oversized) = request()?;
    assert_eq!(count, 0);
    assert_ne!(hash, renamed);
    assert_eq!(oversized, serde_json::json!([1, "/report.json", "", []]));
    std::fs::write(long.join("2048.js"), b"edited")?;
    assert_ne!(renamed, request()?.0);
    Ok(())
}

#[test]
fn session_requests_keep_the_whole_map_or_clear_it() -> R<()> {
    use serde_json::{json, Value};
    use std::{ffi::OsStr, os::unix::ffi::OsStrExt};

    let project = Path::new("/project with spaces/é");
    let report = Path::new("/report.json");
    let source = Path::new("src/quote\".mjs");
    let line = |bytes: &str| request_line(7, report, project, &[(source, bytes)]);
    let digest = "a".repeat(64);
    let framed = line(&digest)?;
    assert_eq!(framed.last(), Some(&b'\n'));
    let parsed: Value = serde_json::from_slice(&framed)?;
    assert_eq!(parsed, json!([7, report, project, [[source, digest]]]));

    // The limit counts encoded JSON bytes before the newline.
    let boundary = "a".repeat(SessionInputs::MAX_REQUEST_BYTES + 1 - line("")?.len());
    assert_eq!(line(&boundary)?.len(), SessionInputs::MAX_REQUEST_BYTES + 1);
    let empty = json!([7, report, "", []]);
    assert_eq!(
        serde_json::from_slice::<Value>(&line(&(boundary + "a"))?)?,
        empty
    );
    let bad_root = Path::new(OsStr::from_bytes(b"/bad-\xff"));
    assert_eq!(
        serde_json::from_slice::<Value>(&request_line(7, report, bad_root, &[])?)?,
        empty
    );
    Ok(())
}
