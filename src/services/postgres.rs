//! One short-lived PostgreSQL cluster per integration run. No TCP listener.
use crate::core::trace::{self, Phase};
use crate::R;
use nix::{
    sys::signal::{kill, killpg, Signal},
    unistd::Pid,
};
use std::ffi::OsStr;
use std::os::unix::{
    fs::{FileTypeExt, MetadataExt, OpenOptionsExt, PermissionsExt},
    process::CommandExt,
};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};
use std::{env, fs, thread};
use tempfile::TempDir;

const PORT: &str = "5432";
// macOS limits the length of a Unix socket path. Keep it independent of TMPDIR.
const HOMES: &str = "/tmp";
// Clusters named nativebuild-pg-* without v2 come from releases that held no lock.
const PREFIX: &str = "nativebuild-pg-v2-";

fn foreign(name: &OsStr) -> bool {
    name == "DATABASE_URL"
        || name == "MIGRATION_DATABASE_URL"
        || name == "NATIVEBUILD_PGDATA"
        || name.as_encoded_bytes().starts_with(b"PG")
}

fn tools_in(project: &Path, path: &OsStr) -> Option<PathBuf> {
    let root = project.canonicalize().ok()?;
    env::split_paths(path)
        .filter(|dir| dir.is_absolute())
        .find_map(|dir| {
            if dir
                .ancestors()
                .any(|d| d.canonicalize().ok().as_ref() == Some(&root))
            {
                return None;
            }
            let bin = dir
                .join("postgres")
                .canonicalize()
                .ok()?
                .parent()?
                .to_owned();
            if bin.starts_with(&root) || bin.metadata().ok()?.permissions().mode() & 0o002 != 0 {
                return None;
            }
            for name in ["postgres", "initdb"] {
                let path = dir.join(name).canonicalize().ok()?;
                let meta = path.metadata().ok()?;
                let mode = meta.permissions().mode();
                if path != bin.join(name)
                    || !meta.is_file()
                    || mode & 0o111 == 0
                    || mode & 0o002 != 0
                {
                    return None;
                }
            }
            Some(bin)
        })
}

pub fn available(project: &Path) -> bool {
    tools(project).is_some()
}

pub(crate) fn tools(project: &Path) -> Option<PathBuf> {
    env::var_os("PATH").and_then(|path| tools_in(project, &path))
}

fn command(bin: &Path, socket: &Path, name: &str) -> R<Command> {
    let mut cmd = Command::new(bin.join(name));
    cmd.env_clear()
        .env("LC_ALL", "C")
        .env("PATH", "/usr/bin:/bin")
        .env("HOME", socket)
        .env("TMPDIR", socket)
        .current_dir(socket)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .process_group(0);
    crate::core::lease::inherit(&mut cmd)?;
    Ok(cmd)
}

/// Remove clusters whose controller died. The controller locks the folder before
/// initdb creates data/, and the kernel drops that lock when it exits. No signal is
/// needed: a server checks its postmaster.pid every minute and exits without it.
pub(crate) fn sweep() {
    sweep_in(Path::new(HOMES));
}

fn sweep_in(root: &Path) {
    let Ok(entries) = fs::read_dir(root) else {
        return;
    };
    for entry in entries.flatten() {
        if !entry
            .file_name()
            .as_encoded_bytes()
            .starts_with(PREFIX.as_bytes())
        {
            continue;
        }
        let home = entry.path();
        let Ok(guard) = fs::File::options()
            .read(true)
            .custom_flags(nix::libc::O_NOFOLLOW | nix::libc::O_DIRECTORY | nix::libc::O_CLOEXEC)
            .open(&home)
        else {
            continue;
        };
        let owned = guard.metadata().is_ok_and(|meta| {
            meta.uid() == unsafe { nix::libc::geteuid() } && meta.mode() & 0o077 == 0
        });
        let data = home.join("data");
        if !owned
            || guard.try_lock().is_err()
            || !data.symlink_metadata().is_ok_and(|meta| meta.is_dir())
        {
            continue;
        }
        let _ = fs::remove_file(data.join("postmaster.pid"));
        // A server that is still exiting can add a file. The next sweep retries.
        let _ = fs::remove_dir_all(&home);
    }
}

pub struct Server {
    // Held until the controller exits, so that sweep() leaves this cluster alone.
    _guard: fs::File,
    home: Option<TempDir>,
    socket: PathBuf,
    child: Child,
    #[cfg(test)]
    initialized: Option<Instant>,
    #[cfg(test)]
    stopped: Option<Instant>,
}

impl Server {
    pub fn start(project: &Path, cancelled: impl Fn() -> R<bool>) -> R<Self> {
        let _prepare = trace::enter(Phase::Prepare);
        if env::vars_os().any(|(key, _)| foreign(&key)) {
            return Err("Unset DATABASE_URL, MIGRATION_DATABASE_URL, PG* and NATIVEBUILD_PGDATA before integration".into());
        }
        let start = Instant::now();
        let check = || -> R<()> {
            if cancelled()? {
                return Err("PostgreSQL startup cancelled".into());
            }
            if start.elapsed() >= Duration::from_secs(30) {
                return Err("PostgreSQL startup timed out".into());
            }
            Ok(())
        };
        check()?;
        let bin = tools_in(project, &env::var_os("PATH").unwrap_or_default())
            .ok_or("Missing PostgreSQL 18 initdb and postgres on PATH")?;
        sweep();
        let home = tempfile::Builder::new()
            .prefix(PREFIX)
            .permissions(fs::Permissions::from_mode(0o700))
            .tempdir_in(HOMES)?;
        let guard = fs::File::open(home.path())?;
        guard.try_lock()?;
        let socket = home.path().canonicalize()?;
        let data = socket.join("data");
        let command = |name: &str| command(&bin, &socket, name);
        for name in ["initdb", "postgres"] {
            let out = command(name)?
                .arg("--version")
                .stdout(Stdio::piped())
                .output()?;
            trace::child_started();
            if !out.status.success()
                || !String::from_utf8_lossy(&out.stdout)
                    .starts_with(&format!("{name} (PostgreSQL) 18."))
            {
                return Err("PostgreSQL 18 is required for integration".into());
            }
        }
        let child = command("initdb")?
            .arg("-D")
            .arg(&data)
            .args([
                "-U",
                "nativebuild",
                "-E",
                "UTF8",
                "--no-locale",
                "--auth-local=trust",
                "--auth-host=reject",
                "--no-sync",
            ])
            .spawn()?;
        trace::child_started();
        let mut server = Self {
            _guard: guard,
            home: Some(home),
            socket: socket.clone(),
            child,
            #[cfg(test)]
            initialized: None,
            #[cfg(test)]
            stopped: None,
        };
        loop {
            check()?;
            if let Some(status) = server.child.try_wait()? {
                if !status.success() {
                    return Err("PostgreSQL initdb failed".into());
                }
                break;
            }
            thread::sleep(Duration::from_millis(5));
        }
        #[cfg(test)]
        {
            server.initialized = Some(Instant::now());
        }
        server.launch(command("postgres")?, check)?;
        eprintln!("PostgreSQL startup: {} ms", start.elapsed().as_millis());
        Ok(server)
    }

    fn launch(&mut self, mut command: Command, check: impl Fn() -> R<()>) -> R<()> {
        self.child = command
            .arg("-D")
            .arg(self.socket.join("data"))
            .args(["-h", "", "-p", PORT, "-k"])
            .arg(&self.socket)
            .args([
                "-c",
                "unix_socket_permissions=0700",
                "-c",
                "log_min_messages=fatal",
            ])
            .spawn()?;
        trace::child_started();
        loop {
            check()?;
            if self.child.try_wait()?.is_some() {
                return Err("PostgreSQL exited before it was ready".into());
            }
            if self.ready() {
                return Ok(());
            }
            thread::sleep(Duration::from_millis(5));
        }
    }

    fn ready(&self) -> bool {
        if self.home.is_none() {
            return false;
        }
        let data = self.socket.join("data");
        let Ok(pid) = fs::read_to_string(data.join("postmaster.pid")) else {
            return false;
        };
        // postmaster.pid records the owner, data directory, port, socket, TCP listeners and state.
        let lines: Vec<_> = pid.lines().collect();
        lines.len() >= 8
            && lines[0].parse() == Ok(self.child.id())
            && Path::new(lines[1]) == data
            && lines[3] == PORT
            && Path::new(lines[4]) == self.socket
            && lines[5].is_empty()
            && lines[7].trim() == "ready"
            && self
                .socket
                .join(format!(".s.PGSQL.{PORT}"))
                .symlink_metadata()
                .is_ok_and(|m| m.file_type().is_socket())
    }

    pub fn configure(&self, command: &mut Command) -> R<()> {
        if !self.ready() || command.get_envs().any(|(k, v)| foreign(k) && v.is_some()) {
            return Err("Expected the owned PostgreSQL service and no external connection".into());
        }
        command
            .env("PGHOST", &self.socket)
            .env("PGPORT", PORT)
            .env("PGUSER", "nativebuild")
            .env("PGDATABASE", "postgres")
            .env("NATIVEBUILD_PGDATA", self.socket.join("data"));
        Ok(())
    }

    pub fn configure_app(&self, command: &mut Command) -> R<()> {
        if command
            .get_envs()
            .any(|(key, value)| foreign(key) && value.is_some())
        {
            return Err("External database settings are forbidden".into());
        }
        let settings: Vec<_> = command
            .get_envs()
            .filter_map(|(key, value)| match key.to_str()? {
                "PATH"
                | "HOME"
                | "TMPDIR"
                | "CI"
                | "NODE_OPTIONS"
                | "NODE_ENV"
                | "NEXT_TELEMETRY_DISABLED"
                | "NATIVEBUILD_WORKERS" => Some((key.to_owned(), value?.to_owned())),
                _ => None,
            })
            .collect();
        command.env_clear().envs(settings);
        self.configure(command)?;
        // node-postgres decodes a percent-encoded hostname into the Unix socket directory.
        let socket = self
            .socket
            .to_str()
            .ok_or("Invalid PostgreSQL socket directory")?;
        if !socket
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"/_-.".contains(&b))
        {
            return Err("Unexpected PostgreSQL socket path".into());
        }
        let url = format!(
            "postgresql://nativebuild@{}:{PORT}/postgres",
            socket.replace('/', "%2F")
        );
        command
            .env("DATABASE_URL", &url)
            .env("MIGRATION_DATABASE_URL", url);
        Ok(())
    }

    pub fn stop(&mut self) -> R<()> {
        let _cleanup = trace::enter(Phase::Cleanup);
        if self.home.is_none() {
            return Ok(());
        }
        let start = Instant::now();
        let pid = Pid::from_raw(self.child.id() as i32);
        let mut status = self.child.try_wait()?;
        if status.is_none() {
            let _ = kill(pid, Signal::SIGINT);
            while status.is_none() && start.elapsed() < Duration::from_secs(3) {
                thread::sleep(Duration::from_millis(5));
                status = self.child.try_wait()?;
            }
        }
        if status.is_none() {
            let _ = killpg(pid, Signal::SIGKILL);
            status = Some(self.child.wait()?);
        }
        #[cfg(test)]
        {
            self.stopped = Some(Instant::now());
        }
        self.home.take().unwrap().close()?;
        eprintln!("PostgreSQL shutdown: {} ms", start.elapsed().as_millis());
        if !status.is_some_and(|s| s.success()) {
            return Err("PostgreSQL exited abnormally".into());
        }
        Ok(())
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.stop();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;
    use std::os::unix::fs::symlink;

    // Controlled over private pipes by tests/measure_postgres_comparison.py.
    // Keep restart out of the public integration API.
    #[test]
    #[ignore = "requires the PostgreSQL comparison driver"]
    fn comparison_server() -> R<()> {
        use std::io::{self, Write};
        if env::var("NATIVEBUILD_COMPARE_DATABASE").as_deref() != Ok("1") {
            return Ok(());
        }
        let expect = |request: &str| -> R<()> {
            let mut line = String::new();
            io::stdin().read_line(&mut line)?;
            if line.trim_end() != request {
                return Err("Comparison driver disconnected".into());
            }
            Ok(())
        };
        let send = |value: serde_json::Value| -> R<()> {
            println!("\nNB48 {value}");
            io::stdout().flush()?;
            Ok(())
        };
        let ms = |duration: Duration| duration.as_secs_f64() * 1000.0;
        let project = env::current_dir()?;
        let start = Instant::now();
        let mut server = Server::start(&project, || Ok(false))?;
        let initialized = server.initialized.unwrap();
        server.configure(&mut Command::new("node"))?;
        send(serde_json::json!({
            "init_ms": ms(initialized - start), "start_ms": ms(initialized.elapsed()),
            "host": server.socket, "pid": server.child.id()
        }))?;
        expect("restart")?;
        let deadline = Instant::now() + Duration::from_secs(30);
        let check = || -> R<()> {
            if Instant::now() > deadline {
                return Err("PostgreSQL restart timed out".into());
            }
            Ok(())
        };
        assert!(server.ready() && server.child.try_wait()?.is_none());
        kill(Pid::from_raw(server.child.id() as i32), Signal::SIGINT)?;
        while server.child.try_wait()?.is_none() {
            check()?;
            thread::sleep(Duration::from_millis(5));
        }
        assert!(server.child.wait()?.success());
        assert!(!server.socket.join("data/postmaster.pid").exists());
        assert!(!server.socket.join(format!(".s.PGSQL.{PORT}")).exists());
        let bin = tools(&project).ok_or("PostgreSQL tools disappeared")?;
        server.launch(command(&bin, &server.socket, "postgres")?, check)?;
        server.configure(&mut Command::new("node"))?;
        send(serde_json::json!({"pid": server.child.id()}))?;
        expect("stop")?;
        let stopping = Instant::now();
        server.stop()?;
        let stopped = server.stopped.unwrap();
        assert!(!server.socket.exists());
        send(serde_json::json!({
            "stop_ms": ms(stopped - stopping), "cleanup_ms": ms(stopped.elapsed())
        }))
    }

    #[test]
    fn rejects_external_connections_and_project_supplied_tools() -> R<()> {
        for key in [
            "DATABASE_URL",
            "MIGRATION_DATABASE_URL",
            "PGHOST",
            "PGSERVICE",
            "PGDATA",
            "PGOPTIONS",
            "NATIVEBUILD_PGDATA",
        ] {
            assert!(foreign(key.as_ref()));
        }
        let root = tempfile::tempdir()?;
        let bin = root.path().join("bin");
        fs::create_dir(&bin)?;
        symlink("/bin/sh", bin.join("postgres"))?;
        symlink("/bin/sh", bin.join("initdb"))?;
        assert!(tools_in(root.path(), bin.as_os_str()).is_none());
        Ok(())
    }

    #[test]
    fn sweep_removes_only_abandoned_private_clusters() -> R<()> {
        let root = tempfile::tempdir()?;
        let make = |name: &str, mode: u32| -> R<PathBuf> {
            let home = root.path().join(name);
            fs::create_dir_all(home.join("data"))?;
            fs::write(home.join("data/postmaster.pid"), "1")?;
            fs::set_permissions(&home, fs::Permissions::from_mode(mode))?;
            Ok(home)
        };
        let dead = make("nativebuild-pg-v2-dead", 0o700)?;
        let live = make("nativebuild-pg-v2-live", 0o700)?;
        let guard = fs::File::open(&live)?;
        guard.try_lock()?;
        let open = make("nativebuild-pg-v2-open", 0o755)?;
        let old = make("nativebuild-pg-old", 0o700)?;
        let starting = root.path().join("nativebuild-pg-v2-starting");
        fs::create_dir(&starting)?;
        fs::set_permissions(&starting, fs::Permissions::from_mode(0o700))?;
        symlink(&old, root.path().join("nativebuild-pg-v2-link"))?;
        sweep_in(root.path());
        assert!(!dead.exists());
        for kept in [&live, &open, &old] {
            assert!(kept.join("data/postmaster.pid").exists());
        }
        assert!(starting.exists());
        drop(guard);
        sweep_in(root.path());
        assert!(!live.exists());
        Ok(())
    }

    #[test]
    #[ignore = "requires PostgreSQL 18 initdb and postgres on PATH"]
    fn owned_server_is_ready_private_and_disposable() -> R<()> {
        let project = tempfile::tempdir()?;
        assert!(available(project.path()));
        let mut server = Server::start(project.path(), || Ok(false))?;
        let mut other = Command::new("node");
        other.env("DATABASE_URL", "postgresql://foreign.invalid/app");
        assert!(server.configure(&mut other).is_err());
        let mut cmd = Command::new("node");
        server.configure(&mut cmd)?;
        let env: std::collections::HashMap<_, _> = cmd
            .get_envs()
            .map(|(k, v)| (k.to_str().unwrap(), v.unwrap().to_str().unwrap()))
            .collect();
        let host = Path::new(env["PGHOST"]);
        assert!(host.is_absolute());
        assert_eq!(host.metadata()?.permissions().mode() & 0o077, 0);
        assert_eq!(env["PGUSER"], "nativebuild");
        assert_eq!(env["PGDATABASE"], "postgres");
        assert_eq!(env["PGPORT"], PORT);
        let data = Path::new(env["NATIVEBUILD_PGDATA"]);
        assert_eq!(data.canonicalize()?, data);
        assert_eq!(fs::read_to_string(data.join("PG_VERSION"))?.trim(), "18");
        server.stop()?;
        assert!(!host.exists() && !data.exists());
        server.stop()?;
        assert!(server.configure(&mut Command::new("node")).is_err());
        Ok(())
    }

    #[test]
    #[ignore = "requires PostgreSQL 18 initdb and postgres on PATH"]
    fn cancellation_and_drop_leave_no_database() -> R<()> {
        let project = tempfile::tempdir()?;
        let calls = Cell::new(0);
        let result = Server::start(project.path(), || {
            calls.set(calls.get() + 1);
            Ok(calls.get() >= 3)
        });
        assert!(matches!(result,Err(error) if error.to_string().contains("cancel")));
        let server = Server::start(project.path(), || Ok(false))?;
        let dir = server.home.as_ref().unwrap().path().to_owned();
        drop(server);
        assert!(!dir.exists());
        let mut server = Server::start(project.path(), || Ok(false))?;
        let dir = server.home.as_ref().unwrap().path().to_owned();
        kill(Pid::from_raw(server.child.id() as i32), Signal::SIGINT)?;
        assert!(server.child.wait()?.success());
        assert!(server.configure(&mut Command::new("node")).is_err());
        drop(server);
        assert!(!dir.exists());
        Ok(())
    }
}
