//! Only the trusted executable sees raw CLI output. Never forward diagnostics,
//! environment variables, script bodies, approvals or absolute project paths.
use crate::{node::vitest, timeline::Timeline, R};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::io::{Read, Write};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::time::Duration;

type Reply<T> = Result<T, &'static str>;
const MAX_CHILD: u64 = 1024 * 1024;
const RESTART: &str = "CLI changed or incompatible. Restart with the trusted NativeBuild binary.";
const PROJECT: &str =
    "Choose one configured canonical checkout, or start the client in a Git checkout.";
const UNAVAILABLE: &str = "Discovery unavailable. Check project metadata and local dependencies.";
const BAD_PATH: &str = "Use checkout-relative changed files without links or traversal.";

#[derive(Eq, PartialEq)]
struct BinaryId(u64, u64, u64, i64, i64);

fn identity(path: &Path) -> Reply<BinaryId> {
    let m = path.symlink_metadata().map_err(|_| RESTART)?;
    if !m.is_file() {
        return Err(RESTART);
    }
    Ok(BinaryId(
        m.dev(),
        m.ino(),
        m.len(),
        m.ctime(),
        m.ctime_nsec(),
    ))
}

fn directory(path: &Path) -> Reply<(u64, u64)> {
    if path.parent().is_none()
        || !path.is_absolute()
        || path.to_str().is_none()
        || path.canonicalize().map_err(|_| PROJECT)?.as_os_str() != path.as_os_str()
    {
        return Err(PROJECT);
    }
    let m = path.symlink_metadata().map_err(|_| PROJECT)?;
    if !m.is_dir() {
        return Err(PROJECT);
    }
    Ok((m.dev(), m.ino()))
}

pub(in crate::agent) fn relative(root: &Path, path: &str) -> Reply<()> {
    if !vitest::safe(path) {
        return Err(BAD_PATH);
    }
    let mut entry = root.to_path_buf();
    for component in path.split('/') {
        entry.push(component);
        match entry.symlink_metadata() {
            Ok(m) if m.is_symlink() => return Err(BAD_PATH),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => break, // Deleted input.
            Err(_) => return Err(BAD_PATH),
            _ => {}
        }
    }
    Ok(())
}

/// The Git checkout around the directory in which the client started this server.
/// A checkout that holds the home directory or this binary is never offered.
fn surrounding(exe: &Path) -> Option<PathBuf> {
    let start = std::env::current_dir().ok()?.canonicalize().ok()?;
    let root = start.ancestors().find(|dir| dir.join(".git").exists())?;
    let home = PathBuf::from(std::env::var_os("HOME")?)
        .canonicalize()
        .ok()?;
    (!home.starts_with(root) && !exe.starts_with(root)).then(|| root.to_owned())
}

pub(in crate::agent) struct Discovery {
    exe: PathBuf,
    id: BinaryId,
    roots: BTreeMap<PathBuf, (u64, u64)>,
    /// The project of calls that name none.
    default: Option<PathBuf>,
    summary: Value,
    known_tasks: BTreeSet<String>,
}

impl Discovery {
    pub(in crate::agent) fn open(allowed: Vec<PathBuf>, current: bool) -> R<Self> {
        let exe = std::env::current_exe()?.canonicalize()?;
        let mut roots = BTreeMap::new();
        for path in allowed {
            let id = directory(&path)?;
            if roots.insert(path, id).is_some() {
                return Err(PROJECT.into());
            }
        }
        let mut default = current.then(|| surrounding(&exe)).flatten();
        if let Some(path) = &default {
            match directory(path) {
                Ok(id) => {
                    roots.insert(path.clone(), id);
                }
                Err(_) => default = None,
            }
        }
        if default.is_none() && !current && roots.len() == 1 {
            default = roots.keys().next().cloned();
        }
        let mut server = Self {
            id: identity(&exe)?,
            exe,
            roots,
            default,
            summary: Value::Null,
            known_tasks: BTreeSet::new(),
        };
        let catalog = server
            .read(Path::new("/"), &["capabilities", "--json"])
            .map_err(|_| RESTART)?;
        // Compare the entire sealed document, including the version and fingerprint.
        // No project selections or reviews persist across requests.
        if catalog != super::super::catalog::generate()? {
            return Err(RESTART.into());
        }
        server.summary = json!({"schema_version":catalog["schema_version"],"binary_version":catalog["binary_version"],
            "fingerprint":catalog["fingerprint"],"execution":false,"configured_roots":server.roots.len(),
            "commands":catalog["commands"].as_array().unwrap().len()});
        for command in catalog["commands"].as_array().unwrap() {
            for task in command["task_families"].as_array().unwrap() {
                server.known_tasks.insert(task.as_str().unwrap().to_owned());
            }
        }
        Ok(server)
    }

    pub(in crate::agent) fn current(&self) -> Reply<()> {
        if self.id != identity(&self.exe)? {
            return Err(RESTART);
        }
        Ok(())
    }

    pub(in crate::agent) fn root(&self, project: Option<&str>) -> Reply<&Path> {
        let (root, id) = match project {
            Some(name) => self
                .roots
                .get_key_value(Path::new(name))
                .filter(|(path, _)| path.as_os_str() == name),
            None => self
                .default
                .as_ref()
                .and_then(|path| self.roots.get_key_value(path)),
        }
        .ok_or(PROJECT)?;
        if *id != directory(root)? {
            return Err(PROJECT);
        }
        Ok(root)
    }

    pub(in crate::agent) fn command(&self, root: &Path) -> Command {
        let mut cmd = Command::new(&self.exe);
        cmd.env_clear().current_dir(root);
        let mut path = vec![];
        if let Some(dir) = std::env::var_os("NATIVEBUILD_MCP_POSTGRES_BIN").map(PathBuf::from) {
            if dir.is_absolute()
                && dir.canonicalize().ok().as_ref() == Some(&dir)
                && !self.roots.keys().any(|r| dir.starts_with(r))
            {
                path.push(dir);
            }
        }
        // Never use the client's PATH or project-supplied runtime overrides.
        path.extend(std::env::split_paths(
            "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        ));
        cmd.env("PATH", std::env::join_paths(path).unwrap_or_default());
        if let Some(dir) = std::env::var_os("NATIVEBUILD_TYPESCRIPT_ROOT").map(PathBuf::from) {
            if dir.is_absolute()
                && dir
                    .canonicalize()
                    .is_ok_and(|d| !self.roots.keys().any(|r| d.starts_with(r)))
            {
                cmd.env("NATIVEBUILD_TYPESCRIPT_ROOT", dir);
            }
        }
        cmd
    }

    pub(in crate::agent) fn fingerprint(&self) -> &Value {
        &self.summary["fingerprint"]
    }

    pub(in crate::agent) fn inside_checkout(&self, path: &Path) -> bool {
        self.roots.keys().any(|root| path.starts_with(root))
    }

    pub(in crate::agent) fn roots(&self) -> impl Iterator<Item = &Path> {
        self.roots.keys().map(PathBuf::as_path)
    }

    /// A working directory for commands that concern no single checkout.
    pub(in crate::agent) fn any_root(&self) -> Reply<&Path> {
        self.root(self.roots().next().and_then(Path::to_str))
    }

    /// Only name tasks described by the installed command catalog.
    pub(in crate::agent) fn task(&self, name: &Value) -> Value {
        let known = name.as_str().is_some_and(|s| self.known_tasks.contains(s));
        if known {
            name.clone()
        } else {
            json!("other")
        }
    }

    pub(in crate::agent) fn read(&self, root: &Path, args: &[&str]) -> Reply<Value> {
        self.report(root, args, &[0])
    }

    /// Read a report from a command that can also exit with a documented code.
    pub(in crate::agent) fn report(
        &self,
        root: &Path,
        args: &[&str],
        codes: &[i32],
    ) -> Reply<Value> {
        self.output(self.command(root), args, codes, None)
    }

    /// Read a plan that identifies the worker's home, as the later run will.
    pub(in crate::agent) fn read_home(&self, root: &Path, args: &[&str]) -> Reply<Value> {
        let mut command = self.command(root);
        if let Some(home) = std::env::var_os("HOME") {
            command.env("HOME", home);
        }
        self.output(command, args, &[0], None)
    }

    /// Run a short command against the shared state directory.
    pub(in crate::agent) fn state(
        &self,
        root: &Path,
        args: &[&str],
        codes: &[i32],
    ) -> Reply<Value> {
        let mut command = self.command(root);
        command.env(
            "NATIVEBUILD_HOME",
            crate::state_dir().map_err(|_| UNAVAILABLE)?,
        );
        self.output(command, args, codes, None)
    }

    /// Query a container runtime and the shared state. A probe can take a while.
    pub(in crate::agent) fn runtime(
        &self,
        root: &Path,
        args: &[String],
        codes: &[i32],
    ) -> Reply<Vec<u8>> {
        let mut command = self.command(root);
        command.env(
            "NATIVEBUILD_HOME",
            crate::state_dir().map_err(|_| UNAVAILABLE)?,
        );
        if let Some(home) = std::env::var_os("HOME") {
            command.env("HOME", home);
        }
        let args: Vec<_> = args.iter().map(String::as_str).collect();
        self.bytes(command, &args, codes, None, Duration::from_secs(90))
    }

    /// Run a command that reads one document and no project or shared state.
    pub(in crate::agent) fn send(&self, root: &Path, args: &[&str], input: String) -> Reply<Value> {
        self.output(self.command(root), args, &[0], Some(input))
    }

    fn output(
        &self,
        command: Command,
        args: &[&str],
        codes: &[i32],
        input: Option<String>,
    ) -> Reply<Value> {
        let bytes = self.bytes(command, args, codes, input, Duration::from_secs(15))?;
        serde_json::from_slice(&bytes).map_err(|_| UNAVAILABLE)
    }

    fn bytes(
        &self,
        mut command: Command,
        args: &[&str],
        codes: &[i32],
        input: Option<String>,
        limit: Duration,
    ) -> Reply<Vec<u8>> {
        self.current()?;
        let mut child = command
            .args(args)
            .stdin(if input.is_some() {
                Stdio::piped()
            } else {
                Stdio::null()
            })
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|_| UNAVAILABLE)?;
        if let (Some(input), Some(mut pipe)) = (input, child.stdin.take()) {
            // A stopped child closes the pipe and ends this thread.
            std::thread::spawn(move || pipe.write_all(input.as_bytes()));
        }
        let stdout = child.stdout.take().unwrap();
        let (tx, rx) = mpsc::channel();
        let reader = std::thread::spawn(move || {
            let mut data = Vec::new();
            let result = stdout
                .take(MAX_CHILD + 1)
                .read_to_end(&mut data)
                .map(|_| data);
            let _ = tx.send(result);
        });
        let result = rx.recv_timeout(limit);
        if !matches!(&result, Ok(Ok(bytes)) if bytes.len()<=MAX_CHILD as usize) {
            let _ = child.kill();
        }
        let status = child.wait();
        let _ = reader.join();
        self.current()?;
        let bytes = result
            .map_err(|_| "Discovery timed out. Narrow the checkout.")?
            .map_err(|_| UNAVAILABLE)?;
        if bytes.len() > MAX_CHILD as usize {
            return Err("Discovery output too large. Narrow the checkout.");
        }
        let code = status.map_err(|_| UNAVAILABLE)?.code();
        if !code.is_some_and(|code| codes.contains(&code)) {
            return Err(UNAVAILABLE);
        }
        Ok(bytes)
    }

    fn history_row(&self, row: &Value) -> Value {
        let task = self.task(&row["task"]);
        let status = |value: &Value| match value.as_str() {
            Some(
                "running" | "passed" | "failed" | "cancelled" | "incomplete" | "pending"
                | "skipped" | "cached",
            ) => value.clone(),
            _ => json!("unknown"),
        };
        let mut checks = json!({});
        if let Some(values) = row["checks"].as_object() {
            for (key, value) in values {
                if self.known_tasks.contains(key)
                    || matches!(key.as_str(), "database" | "linux" | "ci")
                {
                    checks[key] = status(value);
                }
            }
        }
        json!({"task":task,"status":status(&row["status"]), "checks":checks,
            "elapsed_ms":row["elapsed_ms"].as_u64(),"exit_code":row["exit_code"].as_i64(),
            "run_id":row["run_id"].as_u64()})
    }

    /// Reduce one index report to a bounded suggestion.
    pub(in crate::agent) fn suggestion(&self, root: &Path, raw: &Value) -> Reply<Value> {
        for item in raw["tests"].as_array().ok_or(UNAVAILABLE)? {
            relative(root, item.as_str().ok_or(UNAVAILABLE)?)?;
        }
        Ok(
            json!({"advisory":true,"selection":raw["selection"],"source_hash":raw["source_hash"],
            "status":raw["status"],"tests":raw["tests"]}),
        )
    }

    pub(in crate::agent) fn call(&self, name: &str, args: &Value) -> Reply<Value> {
        self.current()?;
        if name == "nativebuild_discover" {
            let mut summary = self.summary.clone();
            summary["execution"] = json!(super::super::approval::available(self, None));
            return Ok(summary);
        }
        let project = args["project"].as_str();
        let root = self.root(project)?;
        let result = match name {
            "nativebuild_inspect" => {
                let mut argv = vec!["inspect", "."];
                let value;
                if let Some((key, flag)) = [("workers", "--workers"), ("repeat", "--repeat")]
                    .into_iter()
                    .find(|(k, _)| args.get(k).is_some())
                {
                    value = args[key].to_string();
                    argv.extend([flag, &value]);
                }
                let raw = self.read(root, &argv)?;
                let tasks = raw["tasks"].as_object().ok_or(UNAVAILABLE)?;
                let mut hashes = BTreeMap::new();
                for (task, description) in tasks {
                    if description["source_hash"] != raw["source_hash"] {
                        hashes.insert(task, &description["source_hash"]);
                    }
                }
                let mut result = json!({"tasks":tasks.keys().collect::<Vec<_>>(),
                    "source_hash":raw["source_hash"],"task_hash_overrides":hashes});
                for option in ["workers", "repetitions"] {
                    if let Some(value) = raw["tasks"]["verify"]["workflow"][option].as_u64() {
                        result[option] = json!(value);
                    }
                }
                if raw.get("next_unavailable").is_some() {
                    result["unavailable"] =
                        json!("Check local application dependencies and toolchain.");
                }
                result
            }
            "nativebuild_affected_tests" => {
                let mut argv = vec!["index", "."];
                for item in args["changed"].as_array().into_iter().flatten() {
                    let path = item.as_str().ok_or(BAD_PATH)?;
                    relative(root, path)?;
                    argv.extend(["--changed", path]);
                }
                self.suggestion(root, &self.read(root, &argv)?)?
            }
            "nativebuild_history" => {
                let entries=crate::state_dir().and_then(|dir| Timeline::discovery_history(&dir,root))
                    .map_err(|_|"Check private timeline permissions and schema. Read-only discovery cannot repair state.")?;
                let rows = entries
                    .as_array()
                    .ok_or(UNAVAILABLE)?
                    .iter()
                    .take(5)
                    .map(|row| self.history_row(row))
                    .collect::<Vec<_>>();
                json!({"snapshot":true,"runs":rows})
            }
            _ => return Err("Unknown discovery tool."),
        };
        self.root(project)?;
        self.current()?;
        Ok(result)
    }
}
