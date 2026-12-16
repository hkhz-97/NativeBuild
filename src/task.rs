use crate::{
    core::scheduler::{self, Admission, Claims, Class},
    core::trace::{self, Phase},
    detect,
    incremental::Cache,
    node::{
        app, app_build, fast,
        gate::{Profile, Report},
        next, vitest, workflow,
    },
    services::postgres,
    state_dir,
    workspace::{self, Snapshot},
    R,
};
use nix::{
    errno::Errno,
    sys::signal::{killpg, Signal},
    unistd::Pid,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::io::{self, Read, Write};
use std::os::unix::net::UnixStream;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

pub struct Interrupts {
    stop: Arc<AtomicBool>,
    exited: UnixStream,
}

impl Interrupts {
    pub fn cancelled(&self) -> bool {
        self.stop.load(Ordering::Relaxed)
    }

    pub fn wait(&self) -> R<()> {
        wait_byte(&self.exited)?;
        Ok(())
    }
}

pub(crate) fn wait_byte(mut stream: &UnixStream) -> R<Option<u8>> {
    use io::ErrorKind::{Interrupted, TimedOut, WouldBlock};
    let mut byte = [0];
    match stream.read(&mut byte) {
        Ok(0) => Ok(None),
        Ok(_) => Ok(Some(byte[0])),
        Err(e) if matches!(e.kind(), WouldBlock | TimedOut | Interrupted) => Ok(None),
        Err(e) => Err(e.into()),
    }
}

pub fn interrupts() -> R<Interrupts> {
    use signal_hook::consts::{SIGHUP, SIGINT, SIGTERM};
    let flag = Arc::new(AtomicBool::new(false));
    for signal in [SIGINT, SIGTERM, SIGHUP] {
        signal_hook::flag::register(signal, flag.clone())?;
    }
    // Wake immediately on child exit, and periodically check for stop requests from other clients.
    let (exited, notify) = UnixStream::pair()?;
    exited.set_read_timeout(Some(Duration::from_millis(50)))?;
    signal_hook::low_level::pipe::register(signal_hook::consts::SIGCHLD, notify)?;
    Ok(Interrupts { stop: flag, exited })
}

#[derive(Debug, PartialEq)]
enum Task {
    Syntax(String),
    Script(String),
    Typecheck,
    Next(next::Check),
    App(app::Job),
    Build(String),
    Sqlite(&'static str),
    Fast(Profile),
    Full(Profile),
    Workflow(Box<workflow::Plan>),
    Integration,
}

#[derive(Clone, Copy)]
pub enum Mode {
    Benchmark,
    Repeat(u8),
    Run {
        port: Option<u16>,
        incremental: bool,
    },
}

struct Plan {
    definition: String,
    task: Task,
    install: bool,
}

impl Plan {
    fn repeat(&mut self, count: u8) -> R<()> {
        let Task::Workflow(workflow) = &mut self.task else {
            return Err("--repeat requires a v1 workflow".into());
        };
        workflow.repetitions = Some(count);
        self.definition = format!(
            "node (workflow v1, {count} sequential workers running {})",
            workflow::ENTRY
        );
        Ok(())
    }

    fn watchable(&self) -> bool {
        self.benchmarkable() || matches!(self.task, Task::Fast(_))
    }

    fn benchmarkable(&self) -> bool {
        !self.install && matches!(self.task, Task::Typecheck | Task::Syntax(_))
    }
}

fn tasks(root: &Path, project: &Path) -> R<BTreeMap<String, Plan>> {
    let mut tasks = BTreeMap::new();
    let manifest = detect::manifest(root)?;
    if manifest["nativebuild"].get("workflow").is_some() {
        let workflow = workflow::Plan::read(root, project)?;
        tasks.insert(
            "verify".into(),
            Plan {
                definition: format!("node {} (workflow v1)", workflow::ENTRY),
                task: Task::Workflow(Box::new(workflow)),
                install: false,
            },
        );
        return Ok(tasks);
    }
    let installs = detect::install_tasks(root)?;
    let mut add = |name: String, command: String, task: Task| {
        let install = installs.contains(&name);
        let definition = if matches!(task, Task::Fast(_)) {
            format!("cached dependencies only, then {command}")
        } else if install {
            format!(
                "npm {} then {command}",
                crate::dependencies::FLAGS.join(" ")
            )
        } else {
            command
        };
        tasks.insert(
            name,
            Plan {
                definition,
                task,
                install,
            },
        );
    };
    let scripts = detect::scripts(root)?;
    if let Some(profile) = Profile::read(root)? {
        let enabled = |name: &str| installs.iter().any(|v| v == name);
        if enabled("fast") {
            add(
                "fast".into(),
                format!("Vitest {} direct, related or broad tests", profile.pin),
                Task::Fast(profile.clone()),
            );
        }
        if enabled("full") && scripts.get("full").is_some_and(|s| s == "node full.mjs") {
            add("full".into(), "node full.mjs".into(), Task::Full(profile));
        }
        if enabled("integration")
            && scripts
                .get("integration")
                .is_some_and(|s| s == "node integration.mjs")
        {
            add(
                "integration".into(),
                "private PostgreSQL 18 and node integration.mjs".into(),
                Task::Integration,
            );
        }
    }
    for (name, command) in scripts {
        if let Some(task) = Task::parse(&name, &command) {
            add(name, command, task);
        }
    }
    if detect::sqlite_enabled(root, &manifest)? {
        for name in ["preview", "journey", "verify"] {
            add(
                name.into(),
                format!("SQLite {name} via web.mjs"),
                Task::Sqlite(name),
            );
        }
    }
    Ok(tasks)
}

pub(crate) fn entry(path: &str) -> bool {
    path.split('/').all(|c| {
        !matches!(c, "" | "." | "..")
            && !c.starts_with('-')
            && c.bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
    }) && matches!(path.rsplit_once('.'), Some((_, "js" | "cjs" | "mjs")))
}

pub(crate) fn node_command(node: &Path, work: &Path) -> Command {
    let mut cmd = Command::new(node);
    cmd.env_clear()
        .env("PATH", node.parent().unwrap())
        .env("HOME", work)
        .env("TMPDIR", work)
        .env("CI", "1")
        .current_dir(work)
        .stdin(Stdio::null())
        .stdout(Stdio::from(io::stderr()))
        .stderr(Stdio::inherit())
        .process_group(0);
    cmd
}

impl Task {
    fn parse(name: &str, command: &str) -> Option<Self> {
        if name == "build" {
            return match command
                .split_ascii_whitespace()
                .collect::<Vec<_>>()
                .as_slice()
            {
                ["node", path] if entry(path) => Some(Self::Build((*path).into())),
                _ => None,
            };
        }
        if !matches!(name, "test" | "check" | "typecheck") {
            return None;
        }
        match command
            .split_ascii_whitespace()
            .collect::<Vec<_>>()
            .as_slice()
        {
            ["node", "--check", path] if entry(path) => Some(Self::Syntax((*path).into())),
            ["node", path] if entry(path) => Some(Self::Script((*path).into())),
            ["tsc", "--noEmit"] => Some(Self::Typecheck),
            _ => None,
        }
    }

    fn command(
        &self,
        project: &Path,
        work: &Path,
        id: &str,
        mode: Mode,
    ) -> R<(Command, Option<Cache>)> {
        let (port, incremental) = match mode {
            Mode::Benchmark | Mode::Repeat(_) => (None, false),
            Mode::Run { port, incremental } => (port, incremental),
        };
        if port.is_some() && !matches!(self, Self::Sqlite(_)) {
            return Err("--port requires a SQLite task".into());
        }
        if incremental && !matches!(self, Self::Typecheck | Self::Next(_)) {
            return Err("--incremental requires tsc --noEmit".into());
        }
        let mut cache = None;
        let node =
            detect::tool("node", project).ok_or("Missing trusted Node executable on PATH")?;
        let mut cmd = node_command(&node, work);
        match self {
            Self::Syntax(path) => {
                cmd.arg("--check").arg(path);
            }
            Self::Build(path) | Self::Script(path) => {
                cmd.arg(path);
            }
            Self::Typecheck => {
                if !work.join("tsconfig.json").is_file() {
                    return Err("Expected tsconfig.json".into());
                }
                let compiler = detect::tool("tsc", project)
                    .ok_or("Expected the TypeScript tsc executable on PATH")?;
                if !detect::typescript_installed(&compiler) {
                    return Err("Expected tsc from a TypeScript installation on PATH".into());
                }
                cmd.arg(&compiler).arg("--noEmit");
                if incremental {
                    cache = Some(Cache::prepare(&state_dir()?, id, work, &node, &compiler)?);
                    cmd.args([
                        "--incremental",
                        "--tsBuildInfoFile",
                        ".nativebuild.tsbuildinfo",
                    ]);
                }
            }
            Self::Next(check) => {
                cache = Some(Cache::prepare(
                    &state_dir()?,
                    &format!("{id}/{}/{}", check.description(), check.identity()?),
                    work,
                    &node,
                    &check.compiler,
                )?);
                if check.fast {
                    cmd = node_command(&check.compiler, work);
                }
                check.configure(&mut cmd, work)?;
            }
            Self::App(_) | Self::Fast(_) => {}
            Self::Full(_) => {
                cmd.arg("full.mjs");
            }
            Self::Workflow(plan) => {
                cmd.env(scheduler::WORKFLOW_CHILD, "1");
                if plan.repetitions.is_some() {
                    cmd.args(["--input-type=module", "--eval", workflow::REPEAT]);
                } else {
                    cmd.arg(workflow::ENTRY);
                }
            }
            Self::Integration => {
                cmd.arg("integration.mjs");
            }
            Self::Sqlite(name) => {
                cmd.args([
                    "--input-type=module",
                    "--eval",
                    include_str!("node/sqlite.mjs"),
                    name,
                ])
                .arg(port.unwrap_or(0).to_string());
            }
        }
        if matches!(self, Self::Build(_)) {
            cmd.env("NODE_ENV", "production");
        }
        Ok((cmd, cache))
    }
}

fn approval(project: &str, source: &str, task: &str, plan: &Plan) -> R<String> {
    let mut command = plan.definition.clone();
    if let Task::Next(check) = &plan.task {
        command.push_str(&check.identity()?);
    }
    if let Task::App(job) = &plan.task {
        command.push_str(&job.identity);
    }
    if let Task::Workflow(plan) = &plan.task {
        command.push_str(&serde_json::to_string(&plan.describe())?);
    }
    Ok(format!(
        "{:x}",
        Sha256::digest(format!(
            "nativebuild-v1/{project}/{source}/{task}/{command}"
        ))
    ))
}

fn next_profile(root: &Path) -> R<Option<bool>> {
    let heap = next::supported(&detect::scripts(root)?);
    if heap.is_some()
        && detect::install_tasks(root)?
            .iter()
            .any(|task| matches!(task.as_str(), "typecheck" | "typecheck-fast"))
    {
        return Err("Next checks use existing dependencies. Remove the conflicting nativebuild.install entry.".into());
    }
    Ok(heap)
}

fn app_plan(job: app::Job) -> Plan {
    Plan {
        definition: job.description.clone(),
        task: Task::App(job),
        install: false,
    }
}

fn next_plan(check: next::Check) -> Plan {
    Plan {
        definition: check.description(),
        task: Task::Next(check),
        install: false,
    }
}

pub fn inspect(root: &Path, repeat: Option<u8>) -> R<Value> {
    let mut report = detect::inspect(root)?;
    let project = workspace::project_id(root)?;
    let mut plans = tasks(root, root)?;
    if let Some(count) = repeat {
        plans
            .get_mut("verify")
            .ok_or("--repeat requires a v1 workflow")?
            .repeat(count)?;
    }
    let mut ordinary = None;
    let mut application = None;
    let hash = if let Some(heap) = next_profile(root)? {
        // Other tasks must retain their own, full snapshot and approval.
        if !plans.is_empty() {
            match workspace::source_hash(root) {
                Ok(hash) => ordinary = Some(hash),
                Err(e) => {
                    report["other_tasks_unavailable"] = json!(e.to_string());
                    plans.clear();
                }
            }
        }
        match next::Check::project(root, root, heap) {
            Ok(check) => {
                let jobs = app::jobs(root, &check)?;
                if !jobs.is_empty() {
                    match workspace::app_hashes(root) {
                        Ok(hashes) => {
                            application = Some(hashes);
                            for (name, job) in jobs {
                                plans.entry(name).or_insert_with(|| app_plan(job));
                            }
                        }
                        Err(e) => report["app_unavailable"] = json!(e.to_string()),
                    }
                }
                match check.fast(root) {
                    Ok(fast) => {
                        plans.insert("typecheck-fast".into(), next_plan(fast));
                    }
                    Err(e) => report["typecheck_fast_unavailable"] = json!(e.to_string()),
                }
                plans.insert("typecheck".into(), next_plan(check));
            }
            Err(e) => report["next_unavailable"] = json!(e.to_string()),
        }
        report["source_profile"] = json!("next");
        match &application {
            Some(hashes) => hashes.next.clone(),
            None => workspace::next_hash(root)?,
        }
    } else {
        workspace::source_hash(root)?
    };
    let mut entries = json!({});
    for (name, plan) in plans {
        let hash = if matches!(plan.task, Task::App(_)) {
            &application.as_ref().unwrap().app
        } else if matches!(plan.task, Task::Next(_)) {
            &hash
        } else {
            ordinary.as_ref().unwrap_or(&hash)
        };
        entries[&name] = json!({
            "command": plan.definition,
            "source_hash": hash,
            "benchmarkable": plan.benchmarkable(),
            "watchable": plan.watchable(),
            "cache_only":matches!(plan.task,Task::Fast(_)),
            "install": plan.install,
            "approval": approval(&project, hash, &name, &plan)?,
        });
        if let Task::Workflow(workflow) = &plan.task {
            entries[&name]["workflow"] = workflow.describe();
            entries[&name]["database"] = json!(true);
        }
        if let Task::App(job) = &plan.task {
            entries[&name]["application"] = json!(true);
            entries[&name]["database"] = json!(job.database());
        }
    }
    if entries.get("integration").is_some() {
        report["postgres_tools_found"] = json!(postgres::available(root));
    }
    report["tasks"] = entries;
    report["source_hash"] = json!(hash);
    report["project"] = json!(project);
    Ok(report)
}

pub struct Prepared {
    root: PathBuf,
    details: Value,
    workers: u8,
    changed: Vec<String>,
    project: String,
    snapshot: Snapshot,
    command: Command,
    build: Option<app_build::Build>,
    cache: Option<Cache>,
    npm: Option<PathBuf>,
    task: Task,
}

fn stop_group(child: &mut std::process::Child) -> R<()> {
    let _cleanup = trace::enter(Phase::Cleanup);
    // Keep the leader unreaped until escalation so the group ID cannot be reused.
    let group = Pid::from_raw(child.id() as i32);
    let _ = killpg(group, Signal::SIGTERM);
    thread::sleep(Duration::from_millis(300));
    let _ = killpg(group, Signal::SIGKILL);
    child.wait()?;

    // The leader may exit before the kernel closes its descendants' sockets.
    wait_for_group_exit(|| killpg(group, None), Duration::from_secs(2))
}

fn wait_for_group_exit(mut probe: impl FnMut() -> nix::Result<()>, timeout: Duration) -> R<()> {
    let deadline = Instant::now() + timeout;
    loop {
        match probe() {
            Err(Errno::ESRCH) => return Ok(()),
            // macOS can briefly return EPERM during teardown. Retry only the
            // signal-free probe. A persistent permission error must surface.
            Err(Errno::EPERM) if Instant::now() < deadline => {}
            Err(err) => return Err(err.into()),
            Ok(()) if Instant::now() >= deadline => {
                return Err("Process group still present after cancellation".into());
            }
            Ok(()) => {}
        }
        thread::sleep(Duration::from_millis(10));
    }
}

enum Approval<'a> {
    Digest(&'a str),
    Watching(&'a str),
}

fn watch_key(root: &Path, project: &str, work: &Path, task: &Task) -> R<String> {
    let node = detect::tool("node", root).ok_or("Node missing")?;
    let compiler = if matches!(task, Task::Typecheck) {
        detect::tool("tsc", root).ok_or("TypeScript missing")?
    } else {
        node.clone()
    };
    crate::incremental::key(project, work, &node, &compiler)
}

pub(crate) fn uses_tsc(root: &Path, name: &str) -> R<bool> {
    Ok(matches!(name, "test" | "check" | "typecheck")
        && detect::scripts(root)?
            .get(name)
            .and_then(|script| Task::parse(name, script))
            == Some(Task::Typecheck))
}

fn requirements(name: &str, application: bool, broad: bool) -> Class {
    match name {
        "full" | "verify" | "verify-threads" => Class::Full,
        "build"
        | "build-reuse"
        | "integration"
        | "integration-threads"
        | "journey"
        | "test-affected"
        | "test-threads"
        | "lint" => Class::Heavy,
        "test" if application => Class::Heavy,
        "fast" if broad => Class::Heavy,
        _ => Class::Light,
    }
}

pub(crate) fn admit(
    root: &Path,
    name: &str,
    mode: Mode,
    broad: bool,
    options: &scheduler::Options,
    interrupted: &Interrupts,
) -> R<Option<Admission>> {
    scheduler::enter(
        root,
        name,
        options,
        || {
            let application = name == "test"
                && !detect::scripts(root)?
                    .get(name)
                    .is_some_and(|script| Task::parse(name, script).is_some());
            // A narrow fast selection can fall back to a broad suite. No-wait
            // needs its heavy slot and worktree from the start of preparation.
            let mut claims = Claims::new(requirements(name, application, broad || options.no_wait));
            if let Mode::Run {
                port: Some(port), ..
            } = mode
            {
                if port != 0 {
                    claims.exclusive("port", port.to_be_bytes());
                }
            }
            if matches!(
                mode,
                Mode::Run {
                    incremental: true,
                    ..
                }
            ) || matches!(
                name,
                "typecheck" | "typecheck-fast" | "verify" | "verify-threads"
            ) {
                claims.exclusive("compiler", workspace::project_id(root)?);
            }
            if matches!(
                name,
                "integration" | "integration-threads" | "verify" | "verify-threads" | "journey"
            ) {
                claims.exclusive("database", workspace::project_id(root)?);
            }
            Ok(claims)
        },
        || Ok(interrupted.cancelled()),
    )
}

impl Prepared {
    pub fn new(root: &Path, name: &str, token: &str, mode: Mode) -> R<Self> {
        Self::prepare(root, name, Approval::Digest(token), mode)
    }

    fn prepare(root: &Path, name: &str, grant: Approval, mode: Mode) -> R<Self> {
        let _prepare = trace::enter(Phase::Prepare);
        let project = workspace::project_id(root)?;
        let started = Instant::now();
        let (snapshot, mut plan) =
            if matches!(name, "typecheck" | "typecheck-fast") && next_profile(root)?.is_some() {
                let snapshot = Snapshot::next(root)?;
                let heap =
                    next_profile(snapshot.path())?.ok_or("Next script changed. Inspect again.")?;
                let check = next::Check::project(snapshot.path(), root, heap)?;
                let plan = next_plan(if name == "typecheck-fast" {
                    check.fast(root)?
                } else {
                    check
                });
                (snapshot, plan)
            } else if matches!(
                name,
                "test"
                    | "test-affected"
                    | "test-threads"
                    | "lint"
                    | "integration"
                    | "integration-threads"
                    | "build"
                    | "build-reuse"
                    | "verify"
                    | "verify-threads"
            ) && next_profile(root)?.is_some()
                && !tasks(root, root)?.contains_key(name)
            {
                let snapshot = if matches!(name, "build" | "build-reuse") {
                    Snapshot::build(root)?
                } else {
                    Snapshot::app(root)?
                };
                let heap =
                    next_profile(snapshot.path())?.ok_or("Next script changed. Inspect again.")?;
                let check = next::Check::project(snapshot.path(), root, heap)?;
                let job = app::jobs(snapshot.path(), &check)?
                    .remove(name)
                    .ok_or("Unsupported app task. Inspect again.")?;
                (snapshot, app_plan(job))
            } else {
                let snapshot = Snapshot::create(root)?;
                let plan = tasks(snapshot.path(), root)?
                    .remove(name)
                    .ok_or("Unsupported task. Inspect again to see eligible commands.")?;
                (snapshot, plan)
            };
        if let Mode::Repeat(count) = mode {
            plan.repeat(count)?;
        }
        let benchmark = matches!(mode, Mode::Benchmark);
        if benchmark && !plan.benchmarkable() {
            return Err("Benchmarks allow syntax and type checks without installation only".into());
        }
        let allowed = match grant {
            Approval::Digest(token) => approval(&project, snapshot.hash(), name, &plan)? == token,
            Approval::Watching(key) => {
                plan.watchable() && watch_key(root, &project, snapshot.path(), &plan.task)? == key
            }
        };
        if !allowed {
            return Err(
                "Approval does not match the project, task or snapshot. Inspect again.".into(),
            );
        }
        let npm = if plan.install {
            Some(detect::tool("npm", root).ok_or("Missing npm installation")?)
        } else {
            None
        };
        let task = plan.task;
        let (mut command, cache) = task.command(root, snapshot.path(), &project, mode)?;
        let mut details = json!({});
        if let Mode::Repeat(count) = mode {
            details = json!({"workflow_repetitions_requested":count, "workflow_repetitions":0});
        }
        if let Task::Next(check) = &task {
            details = json!({"prepare_ms": started.elapsed().as_millis(), "next":check.next_version,
                "typescript":check.version, "native":check.fast, "incremental_restored":cache.as_ref().is_some_and(Cache::restored)});
        }
        if matches!(task, Task::App(_)) {
            details = json!({"application":true,"prepare_ms":started.elapsed().as_millis()});
        }
        if benchmark {
            command.stdout(Stdio::null()).stderr(Stdio::null());
        }
        Ok(Self {
            root: root.canonicalize()?,
            workers: 1,
            changed: vec![],
            details,
            project,
            snapshot,
            command,
            build: None,
            npm,
            cache,
            task,
        })
    }

    pub fn execute(
        &mut self,
        interrupted: &Interrupts,
        stop: impl Fn() -> R<bool>,
        admission: &mut Admission,
    ) -> R<Option<ExitStatus>> {
        let cancelled = || -> R<bool> { Ok(interrupted.stop.load(Ordering::Relaxed) || stop()?) };
        if cancelled()? {
            return Ok(None);
        }
        let work = self.snapshot.path();
        let selection = if matches!(self.task, Task::Fast(_)) {
            let _prepare = trace::enter(Phase::Prepare);
            Some(vitest::select(work, &self.changed)?)
        } else {
            None
        };
        let _slot = if admission.legacy()
            && matches!(
                self.task,
                Task::Build(_)
                    | Task::Workflow(_)
                    | Task::Full(_)
                    | Task::Integration
                    | Task::App(_)
                    | Task::Sqlite("verify" | "journey")
            ) {
            let since = Instant::now();
            let slot = crate::core::scheduler::acquire(&state_dir()?, cancelled)?;
            if slot.is_none() {
                return Ok(None);
            }
            self.details["queue_ms"] = json!(since.elapsed().as_millis());
            slot
        } else {
            None
        };
        if matches!(self.task, Task::Integration) && !postgres::available(&self.root) {
            self.details["skip_reason"] =
                json!("PostgreSQL 18 initdb and postgres missing from PATH");
            return Err("Integration skipped. PostgreSQL 18 tools unavailable.".into());
        }
        if let Some(npm) = &self.npm {
            let _prepare = trace::enter(Phase::Prepare);
            let install = admission.scope(||crate::dependencies::install(
                self.snapshot.path(),
                &self.project,
                &state_dir()?,
                Path::new(self.command.get_program()),
                npm,
                cancelled,
                |command| {
                    if selection.is_some() {
                        return Err("Fast checks are offline. Run the approved full task to populate the install cache.".into());
                    }
                    Ok(supervise(command, interrupted, cancelled)?.is_some_and(|s| s.success()))
                },
            ));
            if cancelled()? {
                return Ok(None);
            }
            eprintln!(
                "npm dependencies: {}",
                if install? { "cache hit" } else { "installed" }
            );
        }
        let _execute = trace::enter(Phase::Execute);
        let execute =
            |cmd: &mut Command| admission.scope(|| supervise(cmd, interrupted, cancelled));
        match &self.task {
            Task::Workflow(plan) => {
                if crate::incremental::tool_identity(&[Path::new(self.command.get_program())])?
                    != plan.node_identity
                {
                    return Err("Workflow Node executable changed after approval".into());
                }
                if let Some(count) = plan.repetitions {
                    return admission.scope(|| {
                        plan.repeat(
                            count,
                            &mut self.command,
                            &self.snapshot,
                            &mut self.details,
                            interrupted,
                            cancelled,
                        )
                    });
                }
                let status = execute(&mut self.command)?;
                if status.is_some_and(|s| s.success()) {
                    let result = plan.verify(work);
                    if cancelled()? {
                        return Ok(None);
                    }
                    if result.is_err() {
                        self.details["skip_reason"] = json!("Incomplete workflow evidence");
                    }
                    self.details["workflow_result"] = result?;
                }
                return Ok(status);
            }
            Task::App(job) => {
                let mut run = app::Run {
                    project: &self.root,
                    project_id: &self.project,
                    source_hash: self.snapshot.hash(),
                    work,
                    workers: self.workers,
                    changed: &self.changed,
                    details: &mut self.details,
                    build: &mut self.build,
                };
                let status = admission.scope(|| run.execute(job, cancelled, execute));
                if cancelled()? {
                    return Ok(None);
                }
                return status;
            }
            Task::Next(check) => {
                let mut generate = node_command(&check.node, work);
                generate
                    .env("NEXT_TELEMETRY_DISABLED", "1")
                    .arg(&check.next)
                    .arg("typegen");
                let started = Instant::now();
                let status = execute(&mut generate)?;
                self.details["typegen_ms"] = json!(started.elapsed().as_millis());
                if !status.is_some_and(|s| s.success()) {
                    return Ok(status);
                }
                next::validate_generation(work)?;
            }
            Task::Fast(profile) | Task::Full(profile) => {
                profile.check_install(work)?;
                self.details["workers"] = json!(self.workers);
                if let Some(selection) = selection {
                    self.details["reason"] = json!(selection.reason);
                    return fast::run(
                        work,
                        &selection,
                        profile.minimum,
                        self.workers,
                        &mut self.details,
                        || node_command(Path::new(self.command.get_program()), work),
                        |cmd, broad| {
                            let _slot = if broad && admission.legacy() {
                                let Some(slot) =
                                    crate::core::scheduler::acquire(&state_dir()?, cancelled)?
                                else {
                                    return Ok(None);
                                };
                                Some(slot)
                            } else {
                                None
                            };
                            if broad && !admission.legacy() {
                                if !admission.promote(cancelled)? {
                                    return Ok(None);
                                }
                                if workspace::source_hash(&self.root)? != self.snapshot.hash() {
                                    return Err(crate::watch::StaleFallback.into());
                                }
                                profile.check_install(work)?;
                            }
                            admission.scope(|| supervise(cmd, interrupted, cancelled))
                        },
                    );
                }
                let report = Report::begin(work, "vitest.json")?;
                self.command
                    .env("NATIVEBUILD_WORKERS", self.workers.to_string());
                let status = execute(&mut self.command)?;
                if status.is_some_and(|s| s.success()) {
                    self.details["tests"] = json!(report.tests(profile.minimum)?);
                }
                return Ok(status);
            }
            Task::Integration => {
                return admission.scope(|| {
                    crate::node::integration::run(
                        &self.root,
                        &mut self.command,
                        &mut self.details,
                        cancelled,
                        execute,
                    )
                })
            }
            _ => (),
        }
        let started = Instant::now();
        let status = execute(&mut self.command)?;
        if matches!(self.task, Task::Next(_)) {
            self.details["compiler_ms"] = json!(started.elapsed().as_millis());
        }
        if status.is_some_and(|exit| exit.success()) {
            if let Task::Sqlite(name) = self.task {
                let marker = self.snapshot.path().join(".nativebuild/completed");
                if std::fs::read_to_string(marker).as_deref().ok() != Some(name) {
                    return Err("SQLite task exited before completing its checks".into());
                }
            }
            if let Some(cache) = &self.cache {
                cache.publish()?;
            }
        }
        Ok(status)
    }
}

pub(crate) fn supervise(
    command: &mut Command,
    interrupted: &Interrupts,
    cancelled: impl Fn() -> R<bool>,
) -> R<Option<ExitStatus>> {
    supervise_with(command, cancelled, || interrupted.wait())
}

pub(crate) fn supervise_with(
    command: &mut Command,
    cancelled: impl Fn() -> R<bool>,
    mut wait: impl FnMut() -> R<()>,
) -> R<Option<ExitStatus>> {
    if cancelled()? {
        return Ok(None);
    }
    crate::core::lease::inherit(command)?;
    let mut child = command.spawn()?;
    trace::child_started();
    loop {
        let poll = cancelled();
        if !matches!(poll, Ok(false)) {
            stop_group(&mut child)?;
            poll?;
            return Ok(None);
        }
        if let Some(status) = child.try_wait()? {
            return Ok(Some(status));
        }
        if let Err(e) = wait() {
            stop_group(&mut child)?;
            return Err(e);
        }
    }
}

pub fn watch(
    root: &Path,
    name: &str,
    token: &str,
    incremental: bool,
    also: &[String],
    options: &scheduler::Options,
) -> R<u8> {
    if options.no_wait && !also.is_empty() {
        return Err(
            "--no-wait cannot reserve both watch jobs together. Run without --also.".into(),
        );
    }
    let interrupts = interrupts()?;
    let primary = WatchJob::new(root, name, token, incremental)?;
    if also.is_empty() {
        return primary.run(&interrupts, options);
    }
    let [path, second_name, digest] = also else {
        return Err("Use --also PROJECT TASK DIGEST once".into());
    };
    let second = WatchJob::new(Path::new(path), second_name, digest, false)?;
    if primary.root == second.root {
        return Err("Expected two different projects".into());
    }
    for job in [&primary, &second] {
        let report = inspect(&job.root, None)?;
        let plan = &report["tasks"][job.name];
        if plan["watchable"] != true || plan["approval"] != job.token {
            return Err(
                "Both watchers need a watchable task and matching approval. Inspect again.".into(),
            );
        }
    }
    thread::scope(|scope| {
        let worker = scope.spawn(|| {
            let result = second.run(&interrupts, options).map_err(|e| e.to_string());
            interrupts.stop.store(true, Ordering::Relaxed);
            result
        });
        let result = primary.run(&interrupts, options);
        interrupts.stop.store(true, Ordering::Relaxed);
        worker.join().map_err(|_| "Second watcher failed")??;
        result
    })
}

struct WatchJob<'a> {
    root: PathBuf,
    name: &'a str,
    mode: Mode,
    token: String,
}
impl<'a> WatchJob<'a> {
    fn new(root: &Path, name: &'a str, token: &str, incremental: bool) -> R<Self> {
        Ok(Self {
            root: root.canonicalize()?,
            name,
            mode: Mode::Run {
                port: None,
                incremental,
            },
            token: token.to_owned(),
        })
    }

    fn run(self, interrupted: &Interrupts, options: &scheduler::Options) -> R<u8> {
        use crate::watch::{Files, Session, Watch};
        let mut session: Option<Session> = None;
        let mut completed: Option<Files> = None;
        let stopped = || interrupted.stop.load(Ordering::Relaxed);
        loop {
            let Some(mut admission) = admit(
                &self.root,
                self.name,
                self.mode,
                completed.is_none(),
                options,
                interrupted,
            )?
            else {
                return Ok(130);
            };
            let mut watcher = Watch::new(&self.root)?;
            let grant = session
                .as_ref()
                .map_or(Approval::Digest(&self.token), |active| {
                    Approval::Watching(&active.key)
                });
            let mut check = Prepared::prepare(&self.root, self.name, grant, self.mode)?;
            let active = match &mut session {
                Some(active) => active,
                None => {
                    if !matches!(check.task, Task::Fast(_))
                        && (check.npm.is_some()
                            || !matches!(check.task, Task::Syntax(_) | Task::Typecheck))
                    {
                        return Err("Watch accepts syntax and type checks without installation or cache-only fast tests".into());
                    }
                    let key = watch_key(
                        &self.root,
                        &check.project,
                        check.snapshot.path(),
                        &check.task,
                    )?;
                    session.insert(Session::new(check.snapshot.path(), self.name, key))
                }
            };
            if let Some(id) = admission.request_id() {
                check.details["watch"] = active.admit(check.snapshot.hash(), id);
            }
            let previous = check.snapshot.hash().to_owned();
            let files = if matches!(check.task, Task::Fast(_)) {
                let current = Files::read(check.snapshot.path())?;
                if let Some(old) = &completed {
                    check.changed = current.changes(old);
                }
                Some(current)
            } else {
                None
            };
            let attempt = watcher.attempt(&previous);
            let code = record(
                check,
                self.name,
                interrupted,
                Some(&attempt),
                &mut admission,
                None,
            )?;
            drop(admission);
            let superseded = attempt.superseded();
            if stopped() || (code == 130 && !superseded) {
                return Ok(130);
            }
            // Until the last failure is fixed, include its inputs on later edits.
            if code == 0 {
                completed = files;
            }
            loop {
                if !watcher.next(stopped)? {
                    return Ok(130);
                }
                let source = workspace::source_hash(&self.root)?;
                if superseded || source != previous {
                    active.enqueue(source);
                    break;
                }
            }
        }
    }
}

pub fn run(
    root: &Path,
    name: &str,
    token: &str,
    mode: Mode,
    changed: Vec<String>,
    workers: Option<u8>,
    options: &scheduler::Options,
) -> R<u8> {
    let interrupted = interrupts()?;
    let Some(mut admission) = admit(root, name, mode, changed.is_empty(), options, &interrupted)?
    else {
        return Ok(130);
    };
    let mut task = Prepared::new(root, name, token, mode)?;
    if let Task::App(job) = &task.task {
        if job.affected() == changed.is_empty() {
            return Err("Supply --changed paths only for test-affected".into());
        }
        if workers.is_some() && !job.tests() {
            return Err("--workers requires a test task".into());
        }
        task.workers = workers.unwrap_or(2);
    } else {
        if !changed.is_empty() && !matches!(task.task, Task::Fast(_)) {
            return Err("--changed requires fast or test-affected".into());
        }
        if workers.is_some() && !matches!(task.task, Task::Fast(_) | Task::Full(_)) {
            return Err("--workers requires a test task".into());
        }
        task.workers = workers.unwrap_or(1);
    }
    task.changed = changed;
    record(task, name, &interrupted, None, &mut admission, workers)
}

fn record(
    mut work: Prepared,
    name: &str,
    interrupted: &Interrupts,
    watch: Option<&crate::watch::Attempt<'_>>,
    admission: &mut Admission,
    requested_workers: Option<u8>,
) -> R<u8> {
    let class = requirements(
        name,
        matches!(work.task, Task::App(_)),
        work.changed.is_empty(),
    );
    let workers = match &work.task {
        Task::Fast(_) | Task::Full(_) => Some(work.workers),
        Task::App(job) if job.tests() => Some(work.workers),
        Task::Workflow(_) => Some(1),
        _ => None,
    };
    admission.validate(class, workers)?;
    if !admission.legacy() && matches!(name, "verify" | "verify-threads") {
        match &work.task {
            Task::App(job) => admission.bind_workflow(&job.stage_names(), &mut work.details)?,
            Task::Workflow(_) => admission.bind_workflow(
                crate::core::workflow::Verification::Workflow.stages(),
                &mut work.details,
            )?,
            Task::Sqlite("verify") => admission.bind_workflow(
                crate::core::workflow::Verification::Sqlite.stages(),
                &mut work.details,
            )?,
            _ => return Err("Unsupported verification workflow".into()),
        }
    }
    if workers.is_some() && !admission.legacy() {
        work.details["requested_workers"] = json!(requested_workers);
        work.details["effective_workers"] = json!(workers);
    }
    let (db, id) = admission.start(&work.project, work.snapshot.hash(), name, &mut work.details)?;
    let start = Instant::now();
    let mut published = None;
    let result = (|| -> R<Option<ExitStatus>> {
        writeln!(io::stdout(), "{}", db.event(id)?)?;
        io::stdout().flush()?;
        let stop = || {
            if db.stop_requested(id)? {
                return Ok(true);
            }
            watch.map_or(Ok(false), |attempt| attempt.stale(false))
        };
        // A superseded incremental check must not replace the compiler cache.
        let watch_cache = watch.and_then(|_| work.cache.take());
        let result = work.execute(interrupted, stop, admission);
        let exit = if let Some(attempt) = watch {
            let exit = attempt.outcome(result)?;
            if interrupted.cancelled() || db.stop_requested(id)? {
                attempt.stopped();
                return Ok(None);
            }
            if attempt.stale(true)? {
                work.details["superseded"] = json!(true);
                return Ok(None);
            }
            if exit.is_some_and(|status| status.success()) {
                admission.revalidate()?;
                if let Some(cache) = watch_cache {
                    cache.publish()?;
                }
            }
            exit
        } else {
            result?
        };
        if (matches!(work.task, Task::Build(_)) || work.build.is_some())
            && exit.is_some_and(|e| e.success())
        {
            let _publish = trace::enter(Phase::Publish);
            let cancelled = || -> R<bool> {
                Ok(interrupted.stop.load(Ordering::Relaxed) || db.stop_requested(id)?)
            };
            let artifact = match &work.build {
                Some(build) => build.publish_checked(id, |staged| {
                    if name == "build-reuse" {
                        work.details["artifact_digest"] =
                            json!(crate::node::tree_hash::digest(staged, &cancelled)?);
                    }
                    if cancelled()? {
                        return Err("Build publication cancelled".into());
                    }
                    Ok(())
                }),
                None => crate::production::publish(work.snapshot.path(), id, cancelled),
            };
            if let Ok(path) = &artifact {
                published = Some(path.clone());
            }
            if cancelled()? {
                return Ok(None);
            }
            artifact?;
            if work.build.is_some() {
                work.details["completed"]["build"] = json!(true);
            }
        }
        Ok(exit)
    })();
    let (status, code) = match &result {
        Ok(None) => ("cancelled", None),
        Ok(Some(exit)) => (
            if exit.success() { "passed" } else { "failed" },
            exit.code(),
        ),
        Err(_) => ("failed", None),
    };
    admission.record_wait(&mut work.details);
    let event = db.finish(
        id,
        status,
        code,
        start.elapsed().as_millis() as u64,
        &work.details,
    )?;
    if event["stop_requested"] == true {
        if let Some(attempt) = watch {
            attempt.stopped();
        }
    }
    // Ordinary snapshots drop after the last event. Application cleanup joins
    // its workers before that event. Include both in the same measured phase.
    let _cleanup = trace::enter(Phase::Cleanup);
    let snapshot = work.snapshot;
    if matches!(work.task, Task::App(_)) {
        snapshot.cleanup();
    }
    if let Some(path) = published {
        if event["status"] == "passed" {
            eprintln!("Production output: {}", path.display());
        } else {
            std::fs::remove_dir_all(path)?;
        }
    }
    let _output = trace::enter(Phase::Other);
    writeln!(io::stdout(), "{event}")?;
    result?;
    Ok(if event["status"] == "cancelled" {
        130
    } else {
        code.unwrap_or(1) as u8
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cancellation_requires_confirmed_group_exit() {
        let mut probes = [Err(Errno::EPERM), Ok(()), Err(Errno::ESRCH)].into_iter();
        wait_for_group_exit(|| probes.next().unwrap(), Duration::from_secs(2)).unwrap();
        assert_eq!(probes.len(), 0);

        let error = wait_for_group_exit(|| Err(Errno::EPERM), Duration::ZERO).unwrap_err();
        assert_eq!(error.downcast_ref::<Errno>(), Some(&Errno::EPERM));
        assert!(wait_for_group_exit(|| Ok(()), Duration::ZERO).is_err());
    }

    #[test]
    fn rejects_shell_and_option_syntax() {
        for script in [
            "node ../outside.js",
            "node -r.js",
            "node a.js && deploy",
            "node a.js;",
            "node /tmp/a.js",
            "node --eval x",
            "tsc --noEmit --watch",
            "node x.js\nnode y.js",
        ] {
            assert!(Task::parse("test", script).is_none());
        }
        assert!(Task::parse("deploy", "node deploy.js").is_none());
    }
}

#[cfg(test)]
mod requirements_tests {
    use super::*;
    #[test]
    fn supported_variants_reserve_their_peak_slots() {
        for name in [
            "check",
            "preview",
            "test",
            "typecheck",
            "typecheck-fast",
            "fast",
        ] {
            assert_eq!(requirements(name, false, false), Class::Light, "{name}");
        }
        for name in [
            "test",
            "test-threads",
            "test-affected",
            "lint",
            "build",
            "build-reuse",
            "integration",
            "integration-threads",
            "journey",
            "fast",
        ] {
            assert_eq!(requirements(name, true, true), Class::Heavy, "{name}");
        }
        for name in ["verify", "verify-threads", "full"] {
            assert_eq!(requirements(name, true, true), Class::Full, "{name}");
        }
    }
}
