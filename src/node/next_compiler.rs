//! A build can request configuration and a type check once each. It never sees the
//! retained host's control socket, the session grant or an arbitrary command.
use super::{
    app_build::Build,
    compiler_host::{Host, NextCall},
};
use crate::{task, R};
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixStream;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Command, ExitStatus};
use std::time::{Duration, Instant};

#[derive(Clone, Copy, Default)]
pub(super) struct Shared {
    pub config: Option<Duration>,
    pub check: Option<Duration>,
}

impl Shared {
    fn request(&mut self, byte: u8) -> R<(NextCall, &mut Option<Duration>)> {
        match byte {
            2 if self.config.is_none() && self.check.is_none() => {
                Ok((NextCall::ShowConfig, &mut self.config))
            }
            1 if self.check.is_none() => Ok((NextCall::Check, &mut self.check)),
            _ => Err("Invalid Next.js compiler request".into()),
        }
    }
}

pub(super) fn preload(cmd: &mut Command, work: &Path) -> R<tempfile::NamedTempFile> {
    let mut file = tempfile::Builder::new().suffix(".cjs").tempfile_in(work)?;
    file.write_all(include_bytes!("next_compiler.cjs"))?;
    cmd.arg("--require").arg(file.path());
    Ok(file)
}

pub(super) fn supervise(
    cmd: &mut Command,
    host: &Host,
    project: &Path,
    work: &Path,
    checkout: &Build,
    interrupted: &task::Interrupts,
    cancelled: &impl Fn() -> R<bool>,
) -> R<(Option<ExitStatus>, Shared)> {
    let (mut channel, child) = UnixStream::pair()?;
    channel.set_nonblocking(true)?;
    let fd = child.as_raw_fd();
    if fd < 3 {
        return Err("Invalid Next.js compiler descriptor".into());
    }
    cmd.env("NATIVEBUILD_NEXT_COMPILER_FD", fd.to_string());
    // SAFETY: child lives through spawn. Change only this descriptor's flags in
    // the forked process, with async-signal-safe fcntl. The command runs once.
    unsafe {
        cmd.pre_exec(move || {
            if nix::libc::fcntl(fd, nix::libc::F_SETFD, 0) < 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut peer = Some(child);
    let mut listening = true;
    let mut failed = false;
    let mut shared = Shared::default();
    let status = task::supervise_with(cmd, cancelled, || {
        drop(peer.take());
        if !listening {
            return interrupted.wait();
        }
        let mut bytes = [0; 2];
        match channel.read(&mut bytes) {
            Ok(0) => listening = false,
            Ok(1) if !failed => {
                let (call, elapsed) = shared.request(bytes[0])?;
                let start = Instant::now();
                host.start_next(project, work, checkout, call)?;
                let connected = || {
                    if cancelled()? {
                        return Ok(true);
                    }
                    match (&channel).read(&mut [0]) {
                        Err(e)
                            if matches!(
                                e.kind(),
                                io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                            ) =>
                        {
                            Ok(false)
                        }
                        _ => Err("Next.js compiler channel interrupted".into()),
                    }
                };
                if let Some(result) = host.wait(interrupted, &connected)? {
                    let exit = result.code().ok_or("Missing Next.js compiler status")?;
                    *elapsed = Some(start.elapsed());
                    failed = exit != 0;
                    channel.write_all(&[exit as u8])?;
                }
            }
            Ok(_) => return Err("Invalid Next.js compiler request".into()),
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                interrupted.wait_with(channel.as_raw_fd())?
            }
            Err(e) if e.kind() == io::ErrorKind::Interrupted => (),
            Err(e) => return Err(e.into()),
        }
        Ok(())
    })?;
    if failed && status.is_some_and(|s| s.success()) {
        return Err("Next.js accepted a failed type check".into());
    }
    Ok((status, shared))
}

#[test]
fn configuration_can_only_precede_the_single_type_check() -> R<()> {
    for config in [true, false] {
        let mut shared = Shared::default();
        assert!(shared.request(0).is_err());
        if config {
            let (NextCall::ShowConfig, clock) = shared.request(2)? else {
                panic!("expected configuration");
            };
            *clock = Some(Duration::ZERO);
            assert!(shared.request(2).is_err());
        }
        let (NextCall::Check, clock) = shared.request(1)? else {
            panic!("expected type check");
        };
        *clock = Some(Duration::ZERO);
        assert!(shared.request(1).is_err());
        assert!(shared.request(2).is_err());
    }
    Ok(())
}
