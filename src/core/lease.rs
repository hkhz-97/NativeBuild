//! Request lifetime is proven by kernel locks. A surviving worker keeps its
//! claims after the CLI dies, even if a later CLI has the same PID.
use crate::R;
use nix::libc;
use std::cell::RefCell;
use std::fs::{File, TryLockError};
use std::io::{self, ErrorKind, Read};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Arc;
use std::time::Duration;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum State {
    Active,
    Orphaned,
    Gone,
}

const PREFIX: &str = "scheduler-owner-";
const LENGTH: usize = 24;

fn paths(home: &Path, key: &str) -> R<[PathBuf; 2]> {
    if key.len() != LENGTH || !key.bytes().all(|c| c.is_ascii_alphanumeric()) {
        return Err("Invalid scheduler lease key".into());
    }
    Ok([
        home.join(format!("{PREFIX}{key}")),
        home.join(format!("scheduler-worker-{key}")),
    ])
}

fn open(path: &Path, create: bool) -> io::Result<File> {
    let file = File::options()
        .read(true)
        .write(create)
        .create(create)
        .truncate(false)
        .mode(0o600)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW)
        .open(path)?;
    let meta = file.metadata()?;
    // A concurrent cleanup can unlink either lease between open and fstat.
    if !create && meta.nlink() == 0 {
        return Err(ErrorKind::NotFound.into());
    }
    if !meta.is_file()
        || meta.nlink() != 1
        || meta.mode() & 0o077 != 0
        || meta.uid() != unsafe { libc::geteuid() }
    {
        return Err(ErrorKind::PermissionDenied.into());
    }
    Ok(file)
}

struct Workers {
    groups: File,
    heavy: Option<File>,
}

pub struct Lease {
    home: PathBuf,
    key: String,
    owner: Option<File>,
    workers: Option<Arc<Workers>>,
}

thread_local! {
    static CURRENT: RefCell<Option<Arc<Workers>>> = const { RefCell::new(None) };
}

impl Lease {
    pub fn new(home: &Path) -> R<Self> {
        let owner = tempfile::Builder::new()
            .prefix(PREFIX)
            .rand_bytes(LENGTH)
            .tempfile_in(home)?;
        owner.as_file().try_lock()?;
        let key = owner
            .path()
            .file_name()
            .and_then(|n| n.to_str())
            .and_then(|n| n.strip_prefix(PREFIX))
            .ok_or("Invalid lease name")?
            .to_owned();
        let [_, child] = paths(home, &key)?;
        let groups = File::options()
            .create_new(true)
            .append(true)
            .mode(0o600)
            .open(&child)?;
        let result = (|| -> R<File> {
            groups.try_lock()?;
            Ok(owner.keep()?.0)
        })();
        if result.is_err() {
            let _ = std::fs::remove_file(child);
        }
        Ok(Self {
            home: home.to_owned(),
            key,
            owner: Some(result?),
            workers: Some(Arc::new(Workers {
                groups,
                heavy: None,
            })),
        })
    }

    pub fn key(&self) -> &str {
        &self.key
    }

    pub fn share(&mut self, heavy: &File) -> R<()> {
        self.workers
            .as_mut()
            .and_then(Arc::get_mut)
            .ok_or("Lease is already in use")?
            .heavy = Some(heavy.try_clone()?);
        Ok(())
    }

    pub fn scope<T>(&self, work: impl FnOnce() -> T) -> T {
        struct Reset(Option<Arc<Workers>>);
        impl Drop for Reset {
            fn drop(&mut self) {
                CURRENT.set(self.0.take());
            }
        }
        let _reset = Reset(CURRENT.replace(self.workers.clone()));
        work()
    }

    // Keep ownership through the terminal commit, including a possible
    // rollback. Recovery must not mistake the caller for a crashed owner.
    // Return the legacy lock so the caller can hold it across the write.
    pub fn finish_workers(&mut self) -> (Option<File>, bool) {
        let Some(workers) = self.workers.take() else {
            return (None, false);
        };
        let workers = match Arc::try_unwrap(workers) {
            Ok(workers) => workers,
            Err(shared) => {
                self.workers = Some(shared);
                return (None, false);
            }
        };
        drop(workers.groups);
        let state = paths(&self.home, &self.key).and_then(|[_, child]| {
            after_close(State::Orphaned, || probe_files([(&child, State::Orphaned)]))
        });
        (workers.heavy, matches!(state, Ok(State::Gone)))
    }

    pub fn release_finished(&mut self) -> R<()> {
        self.owner.take();
        remove(&self.home, &self.key)
    }

    pub fn retire(&mut self) -> R<State> {
        // Close only our descriptors. Explicitly unlocking would also
        // discard the lock on the open file description held by a child.
        self.workers.take();
        self.owner.take();
        after_close(State::Active, || probe(&self.home, &self.key))
    }
}

impl Drop for Lease {
    fn drop(&mut self) {
        if self.owner.is_some() && self.retire().ok() == Some(State::Gone) {
            let _ = remove(&self.home, &self.key);
        }
    }
}

pub fn inherit(command: &mut Command) -> R<()> {
    let Some(files) = CURRENT.with_borrow(Clone::clone) else {
        return Ok(());
    };
    let worker = files.groups.as_raw_fd();
    let heavy = files.heavy.as_ref().map(AsRawFd::as_raw_fd);
    if worker < 3 || heavy.is_some_and(|fd| fd < 3) {
        return Err("Invalid scheduler descriptor".into());
    }
    // Keep Command from extending the lease. A reused command must fail
    // before touching any descriptors if its original lease has ended.
    let live = Arc::downgrade(&files);
    // Only the child changes close-on-exec flags. Use only atomics and
    // async-signal-safe syscalls in the single surviving thread after fork.
    unsafe {
        command.pre_exec(move || {
            if live.strong_count() == 0 {
                return Err(io::Error::from_raw_os_error(libc::EBADF));
            }
            if libc::fcntl(worker, libc::F_SETFD, 0) < 0
                || heavy.is_some_and(|fd| libc::fcntl(fd, libc::F_SETFD, 0) < 0)
            {
                return Err(io::Error::last_os_error());
            }
            // Tools may close inherited descriptors in grandchildren. Keep
            // process groups created for this job as a conservative fallback.
            let pid = libc::getpid();
            if libc::getpgrp() == pid {
                let bytes = pid.to_ne_bytes();
                if libc::write(worker, bytes.as_ptr().cast(), bytes.len()) != bytes.len() as isize {
                    return Err(io::Error::last_os_error());
                }
            }
            Ok(())
        });
    }
    Ok(())
}

// A concurrent fork retains a close-on-exec descriptor until exec. Recheck
// outside the transaction and never free a claim without proof of exit.
fn after_close(held: State, probe: impl Fn() -> R<State>) -> R<State> {
    let mut state = probe()?;
    for delay in [250, 500, 1000, 2000, 4000, 8000] {
        if state != held {
            break;
        }
        std::thread::sleep(Duration::from_micros(delay));
        state = probe()?;
    }
    Ok(state)
}

pub fn probe(home: &Path, key: &str) -> R<State> {
    let [owner, child] = paths(home, key)?;
    probe_files([(&owner, State::Active), (&child, State::Orphaned)])
}

fn probe_files<const N: usize>(files: [(&Path, State); N]) -> R<State> {
    for (path, active) in files {
        let mut file = match open(path, false) {
            Ok(f) => f,
            Err(e) if e.kind() == ErrorKind::NotFound => continue,
            Err(e) => return Err(e.into()),
        };
        match file.try_lock() {
            Err(TryLockError::WouldBlock) => return Ok(active),
            Err(TryLockError::Error(e)) => return Err(e.into()),
            Ok(()) => (),
        }
        if active == State::Orphaned {
            // A present, reused or inaccessible group can only postpone
            // recovery. Never send a terminating signal based on this record.
            let mut ids = Vec::new();
            file.by_ref().take(4097).read_to_end(&mut ids)?;
            if ids.len() > 4096 || ids.len() % 4 != 0 {
                return Ok(State::Orphaned);
            }
            for bytes in ids.chunks_exact(4) {
                let id = i32::from_ne_bytes(bytes.try_into().unwrap());
                if id <= 1
                    || unsafe { libc::killpg(id, 0) } == 0
                    || io::Error::last_os_error().raw_os_error() != Some(libc::ESRCH)
                {
                    return Ok(State::Orphaned);
                }
            }
        }
    }
    Ok(State::Gone)
}

pub fn remove(home: &Path, key: &str) -> R<()> {
    for path in paths(home, key)? {
        match std::fs::remove_file(path) {
            Ok(()) => (),
            Err(e) if e.kind() == ErrorKind::NotFound => (),
            Err(e) => return Err(e.into()),
        }
    }
    Ok(())
}

#[cfg(target_os = "macos")]
mod wake {
    use super::*;
    use std::os::fd::{FromRawFd, OwnedFd};
    use std::os::unix::fs::FileExt;
    use std::ptr;

    const MARKER: &str = "scheduler.wake";
    pub struct Wake {
        queue: OwnedFd,
        _marker: File,
    }

    impl Wake {
        pub fn new(home: &Path) -> R<Self> {
            let marker = open(&home.join(MARKER), true)?;
            let fd = unsafe { libc::kqueue() };
            if fd < 0 {
                return Err(io::Error::last_os_error().into());
            }
            let queue = unsafe { OwnedFd::from_raw_fd(fd) };
            let change = libc::kevent {
                ident: marker.as_raw_fd() as _,
                filter: libc::EVFILT_VNODE,
                flags: libc::EV_ADD | libc::EV_CLEAR,
                fflags: libc::NOTE_WRITE,
                data: 0,
                udata: ptr::null_mut(),
            };
            if unsafe { libc::kevent(fd, &change, 1, ptr::null_mut(), 0, ptr::null()) } < 0 {
                return Err(io::Error::last_os_error().into());
            }
            Ok(Self {
                queue,
                _marker: marker,
            })
        }

        pub fn wait(&mut self, timeout: Duration) -> R<()> {
            let ts = libc::timespec {
                tv_sec: timeout.as_secs().try_into()?,
                tv_nsec: timeout.subsec_nanos().into(),
            };
            let mut event = std::mem::MaybeUninit::uninit();
            let ret = unsafe {
                libc::kevent(
                    self.queue.as_raw_fd(),
                    ptr::null(),
                    0,
                    event.as_mut_ptr(),
                    1,
                    &ts,
                )
            };
            if ret < 0 {
                let e = io::Error::last_os_error();
                if e.kind() != ErrorKind::Interrupted {
                    return Err(e.into());
                }
            }
            Ok(())
        }
    }

    pub fn notify(home: &Path) {
        // Missed hints are harmless. Every waiter rechecks on a timer.
        if let Ok(marker) = open(&home.join(MARKER), true) {
            let _ = marker.write_at(&[1], 0);
        }
    }
}

#[cfg(not(target_os = "macos"))]
mod wake {
    use super::*;
    pub struct Wake;
    impl Wake {
        pub fn new(_: &Path) -> R<Self> {
            Ok(Self)
        }
        pub fn wait(&mut self, timeout: Duration) -> R<()> {
            std::thread::sleep(timeout.min(Duration::from_millis(32)));
            Ok(())
        }
    }
    pub fn notify(_: &Path) {}
}

pub use wake::{notify, Wake};

#[cfg(test)]
mod tests {
    use super::*;
    use std::process::Stdio;
    use std::time::Instant;

    #[test]
    fn only_a_live_scope_can_launch_with_an_inherited_lease() -> R<()> {
        // The assertion needs the child's pre_exec error on the parent's
        // pipe. In the parallel macOS harness we have observed a SIGKILL
        // before that error arrives. Run the fork in a dedicated process.
        const PROBE: &str = "NATIVEBUILD_TEST_RETIRED_COMMAND";
        if std::env::var_os(PROBE).is_none() {
            let status = Command::new(std::env::current_exe()?)
                .args([
                    "--exact",
                    "core::lease::tests::only_a_live_scope_can_launch_with_an_inherited_lease",
                    "--test-threads=1",
                ])
                .env(PROBE, "1")
                .stdout(Stdio::null())
                .status()?;
            // A filter matching no tests exits zero and must not pass.
            assert_eq!(status.code(), Some(13));
            return Ok(());
        }
        let home = tempfile::tempdir()?;
        let mut lease = Lease::new(home.path())?;
        let mut command = Command::new("/usr/bin/true");
        lease.scope(|| inherit(&mut command))?;
        assert_eq!(probe(home.path(), lease.key())?, State::Active);
        assert!(command.status()?.success());
        lease.retire()?;
        let err = command.spawn().expect_err("retired command launched");
        assert_eq!(err.raw_os_error(), Some(libc::EBADF));
        // A concurrent fork can retain a close-on-exec descriptor until exec.
        eventually(|| probe(home.path(), lease.key()).unwrap() == State::Gone);
        remove(home.path(), lease.key())?;
        remove(home.path(), lease.key())?;
        assert_eq!(std::fs::read_dir(home.path())?.count(), 0);
        home.close()?;
        std::process::exit(13);
    }

    #[test]
    fn uncertain_worker_exit_keeps_owner_and_legacy_locks_through_finish() -> R<()> {
        let home = tempfile::tempdir()?;
        let mut lease = Lease::new(home.path())?;
        let lock = home.path().join("heavy.lock");
        let legacy = File::create_new(&lock)?;
        legacy.try_lock_shared()?;
        lease.share(&legacy)?;
        drop(legacy);
        let [_, child] = paths(home.path(), lease.key())?;
        // A truncated process group record cannot prove exit.
        File::options().write(true).open(&child)?.set_len(1)?;
        let (held, gone) = lease.finish_workers();
        assert!(!gone);
        assert_eq!(probe(home.path(), lease.key())?, State::Active);
        let other = File::open(lock)?;
        assert!(matches!(other.try_lock(), Err(TryLockError::WouldBlock)));
        drop(held);
        eventually(|| other.try_lock().is_ok());
        Ok(())
    }

    #[test]
    fn probe_rejects_bad_keys_or_linked_files() -> R<()> {
        let home = tempfile::tempdir()?;
        let lease = Lease::new(home.path())?;
        let [owner, _] = paths(home.path(), lease.key())?;
        assert!(remove(home.path(), "../owner").is_err());
        std::fs::hard_link(&owner, home.path().join("link"))?;
        assert!(probe(home.path(), lease.key()).is_err());
        Ok(())
    }

    fn eventually(mut ready: impl FnMut() -> bool) {
        let deadline = Instant::now() + Duration::from_secs(5);
        while !ready() {
            assert!(Instant::now() < deadline, "timed out waiting for lease");
            std::thread::sleep(Duration::from_millis(5));
        }
    }

    #[test]
    fn crash_recovery_distinguishes_live_workers_from_closed_descriptors() -> R<()> {
        const HOME: &str = "NATIVEBUILD_TEST_LEASE_HOME";
        if let Some(home) = std::env::var_os(HOME) {
            let home = Path::new(&home);
            let mut lease = Lease::new(home)?;
            let heavy = File::create(home.join("heavy.lock"))?;
            heavy.try_lock_shared()?;
            lease.share(&heavy)?;
            std::fs::write(home.join("key"), lease.key())?;
            if home.join("spawn").exists() {
                let script = r#"
const fs = require('node:fs');
fs.writeFileSync('ready', '');
const tick = setInterval(() => { if (fs.existsSync('finish')) process.exit(0) }, 10);
setTimeout(() => process.exit(1), 8000);
"#;
                let mut worker = Command::new("node");
                worker
                    .current_dir(home)
                    .process_group(0)
                    .stdout(Stdio::null())
                    .stderr(Stdio::null());
                if home.join("nested").exists() {
                    worker.args(["-e", "require('node:child_process').spawn(process.execPath,['-e',process.argv[1]], {stdio:'ignore'}).unref()", script]);
                } else {
                    worker.args(["-e", script]);
                }
                lease.scope(|| inherit(&mut worker))?;
                let mut child = worker.spawn()?;
                if home.join("nested").exists() {
                    assert!(child.wait()?.success());
                }
                eventually(|| home.join("ready").exists());
            }
            // Abrupt exit bypasses all destructors.
            std::process::exit(13);
        }
        for kind in ["empty", "direct", "nested"] {
            let dir = tempfile::tempdir()?;
            let home = dir.path();
            if kind != "empty" {
                File::create(home.join("spawn"))?;
            }
            if kind == "nested" {
                File::create(home.join("nested"))?;
            }
            let status = Command::new(std::env::current_exe()?)
                .args(["--exact","core::lease::tests::crash_recovery_distinguishes_live_workers_from_closed_descriptors"])
                .env(HOME,home)
                .stdout(Stdio::null())
                .status()?;
            assert_eq!(status.code(), Some(13), "{kind} owner exited with {status}");
            let key = std::fs::read_to_string(home.join("key"))?;
            let legacy = File::open(home.join("heavy.lock"))?;
            if kind != "empty" {
                assert_eq!(probe(home, &key)?, State::Orphaned, "{kind}");
                if kind == "direct" {
                    assert!(matches!(legacy.try_lock(), Err(TryLockError::WouldBlock)));
                }
                File::create(home.join("finish"))?;
            }
            eventually(|| probe(home, &key).unwrap() == State::Gone);
            legacy.try_lock()?;
            remove(home, &key)?;
        }
        Ok(())
    }

    #[test]
    fn waits_have_a_deadline_even_without_a_notification() -> R<()> {
        let home = tempfile::tempdir()?;
        let mut wake = Wake::new(home.path())?;
        let t = Instant::now();
        wake.wait(Duration::from_millis(10))?;
        assert!(t.elapsed() < Duration::from_secs(1));
        #[cfg(target_os = "macos")]
        for _ in 0..3 {
            notify(home.path());
            let t = Instant::now();
            wake.wait(Duration::from_secs(2))?;
            assert!(t.elapsed() < Duration::from_millis(500));
        }
        Ok(())
    }
}
