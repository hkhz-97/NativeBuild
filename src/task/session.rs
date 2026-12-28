//! A foreground, single-checkout protocol. In-place sessions retain a Node host.
//! Isolated sessions revalidate private copies and launch a fresh process.
//! Admission, snapshot approval, checkout validation and history stay per request.
use super::{
    admit, app_plan, approval, interrupts, manifest_tasks, next_profile_for, record, Interrupts,
    Mode, Prepared, Task,
};
use crate::node::app::VerifyPool;
use crate::{
    core::scheduler,
    detect,
    node::{app, compiler_host, next, session_guard::Guard, session_host::Host},
    workspace, R,
};
use nix::libc;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::io::{self, Read, Write};
use std::path::Path;
use std::time::{Duration, Instant};

const TASK: &str = "test-in-place-compile-cache-threads";

pub(crate) struct Active<T> {
    pub guard: Guard,
    pub host: T,
}

pub(crate) enum CompilerTask {
    Preflight,
    Verify {
        share_typescript: bool,
        pool: VerifyPool,
    },
}

pub(crate) enum Live {
    Test(Active<Host>),
    Isolated {
        files: Vec<String>,
        workspace: workspace::TestWorkspace,
    },
    Compiler(CompilerTask, Active<compiler_host::Host>),
}

impl Live {
    fn compiler(root: &Path, task: CompilerTask) -> R<Self> {
        let guard = match &task {
            CompilerTask::Verify {
                share_typescript,
                pool: VerifyPool::PrimedNativeImports,
            } => {
                if !*share_typescript {
                    return Err("Vitest priming requires --share-typescript".into());
                }
                Guard::primed_compiler(root)?
            }
            _ => Guard::compiler(root)?,
        };
        Ok(Self::Compiler(
            task,
            Active {
                guard,
                host: compiler_host::Host::new(),
            },
        ))
    }

    pub(super) fn share_typescript(&self) -> bool {
        matches!(
            self,
            Self::Compiler(
                CompilerTask::Verify {
                    share_typescript: true,
                    ..
                },
                _
            )
        )
    }

    pub(super) fn verify_pool(&self) -> VerifyPool {
        match self {
            Self::Compiler(CompilerTask::Verify { pool, .. }, _) => *pool,
            _ => VerifyPool::Stock,
        }
    }

    fn challenge_domain(&self) -> &'static [u8] {
        if matches!(self, Self::Isolated { .. }) {
            return b"nativebuild-session-isolated-tests-v1";
        }
        match (self.share_typescript(), self.verify_pool()) {
            (false, VerifyPool::Stock) => b"nativebuild-session-v1",
            (true, VerifyPool::Stock) => b"nativebuild-session-shared-typescript-v1",
            (false, VerifyPool::Threads) => b"nativebuild-session-verify-threads-v1",
            (true, VerifyPool::Threads) => b"nativebuild-session-shared-typescript-threads-v1",
            (false, VerifyPool::NativeImports) => b"nativebuild-session-verify-native-imports-v1",
            (true, VerifyPool::NativeImports) => {
                b"nativebuild-session-shared-typescript-native-imports-v1"
            }
            (_, VerifyPool::PrimedNativeImports) => {
                b"nativebuild-session-shared-typescript-native-imports-prime-vitest-v1"
            }
        }
    }

    fn task(&self) -> &'static str {
        match self {
            Self::Test(_) => TASK,
            Self::Isolated { files, .. } if files.is_empty() => "test",
            Self::Isolated { .. } => "test-files",
            Self::Compiler(CompilerTask::Preflight, _) => app::PREFLIGHT_TASK,
            Self::Compiler(CompilerTask::Verify { .. }, _) => "verify-in-place",
        }
    }

    fn flag(&self) -> &'static str {
        match self {
            Self::Test(_) => "test_session",
            Self::Isolated { .. } => "isolated_test_session",
            Self::Compiler(CompilerTask::Preflight, _) => "preflight_session",
            Self::Compiler(CompilerTask::Verify { .. }, _) => "verify_session",
        }
    }

    fn check_guard(&self, root: &Path) -> R<()> {
        match self {
            Self::Test(active) => active.guard.check(root),
            Self::Compiler(_, active) => active.guard.check(root),
            // No host survives. Each request resolves the plan again
            // and compares any private installation to the current one.
            Self::Isolated { .. } => Ok(()),
        }
    }

    fn started(&self) -> bool {
        match self {
            Self::Test(active) => active.host.started(),
            Self::Isolated { workspace, .. } => workspace.modules.available(),
            Self::Compiler(_, active) => active.host.started(),
        }
    }

    fn check_job(&self, job: &app::Job) -> R<()> {
        let accepted = match self {
            Self::Isolated { files, .. } => job.isolated_tests(!files.is_empty()),
            Self::Test(_) => {
                job.test_compile_cache_threads()
                    && !job.takes_paths()
                    && !job.native_imports()
                    && !job.database()
            }
            Self::Compiler(CompilerTask::Preflight, _) => job.preflight(),
            Self::Compiler(CompilerTask::Verify { pool, .. }, _) => {
                if *pool != VerifyPool::Stock && !job.plain_vitest {
                    return Err(
                        "Verification threads require plain vitest run with vitest@4.1.12".into(),
                    );
                }
                job.verify_in_place()
            }
        };
        if !accepted {
            return Err(format!("Expected the approved {} application task", self.task()).into());
        }
        Ok(())
    }
}

// A one-shot approval is deliberately not a session grant. Each review has its own
// challenge, including consecutive reviews of unchanged bytes. Never print the
// underlying approval, which Prepared checks against a fresh snapshot after queuing.
struct Review {
    source_hash: String,
    challenge: String,
    approval: String,
    inputs: workspace::SessionInputs,
}

fn review(root: &Path, workers: u8, live: &Live) -> R<(Review, Value)> {
    let task = live.task();
    let (project, job, source_hash, inputs) = std::thread::scope(|scope| -> R<_> {
        let track_inputs = matches!(live, Live::Test(_));
        let read = move || {
            if track_inputs {
                workspace::SessionInputs::review(root)
            } else {
                workspace::app_hash(root).map(|hash| (hash, workspace::SessionInputs::default()))
            }
            .map_err(|error| error.to_string())
        };
        let hash = std::thread::Builder::new().spawn_scoped(scope, read);
        live.check_guard(root)?;
        let manifest = detect::manifest(root)?;
        let heap = next_profile_for(&manifest)?.ok_or("Expected a Next.js project")?;
        if manifest_tasks(root, root, &manifest)?.contains_key(task) {
            return Err(format!("A session requires the generated {task} task").into());
        }
        let (check, packages) = next::Check::resolve(root, root, heap, || Ok(manifest))?;
        let job = app::job(root, &check, packages, task)?;
        live.check_job(&job)?;
        let project = workspace::project_id(root)?;
        let (source_hash, inputs) = match hash {
            Ok(worker) => worker
                .join()
                .map_err(|_| "Session source review failed")??,
            Err(_) => read()?,
        };
        Ok((project, job, source_hash, inputs))
    })?;
    let plan = app_plan(job);
    let approval = approval(&project, &source_hash, task, &plan)?;
    let mut nonce = [0; 32];
    std::fs::File::open("/dev/urandom")?.read_exact(&mut nonce)?;
    let selection = match live {
        Live::Isolated { files, .. } => serde_json::to_vec(files)?,
        _ => Vec::new(),
    };
    let challenge = format!(
        "{:x}",
        Sha256::new()
            .chain_update(live.challenge_domain())
            .chain_update(task)
            .chain_update(nonce)
            .chain_update([workers])
            .chain_update(selection)
            .chain_update(&approval)
            .finalize()
    );
    let in_place = !matches!(live, Live::Isolated { .. });
    let mut event = json!({
        "event": "review", "task": task, "project": project,
        "source_hash": source_hash, "approval": challenge, "workers": workers,
        "in_place": in_place, "node_compile_cache": in_place,
    });
    if in_place {
        event["session_reused"] = json!(live.started());
    }
    event[live.flag()] = json!(true);
    match live {
        Live::Isolated { files, .. } => {
            event["files"] = json!(files);
            event["modules_available"] = json!(live.started());
            event["command"] = json!(format!(
                "{} in a fresh process. Recheck private source and installed dependencies against the checkout before reuse. Remove the workspace on exit.",
                plan.definition
            ));
        }
        Live::Test(_) => {
            event["pool"] = json!("threads");
            event["command"] =
                json!("Vitest 4.1.12 API, all tests with isolated threads in a retained host");
        }
        Live::Compiler(..) => {
            let mode = live.verify_pool();
            let prime = if mode == VerifyPool::PrimedNativeImports {
                event["prime_vitest"] = json!(true);
                " During cold type generation, a separate child process runs the installed Vitest Node API module once to cache bytecode, even if the type check later fails. The suite waits for lint and type checks to pass. Scheduled requests skip priming."
            } else {
                ""
            };
            let pool = if mode != VerifyPool::Stock {
                event["pool"] = json!("threads");
                if mode.native_imports() {
                    event["native_imports"] = json!(true);
                    " Run the full Vitest suite with --pool=threads --isolate --experimental.viteModuleRunner=false using Node's native imports."
                } else {
                    " Run the full Vitest suite with --pool=threads --isolate."
                }
            } else {
                ""
            };
            let extra = if live.share_typescript() {
                event["share_typescript"] = json!(true);
                " The first import may run alongside next typegen. Compilation waits for validated types. Reuse it for compatible Next.js checks via a temporary Node preload. Other checks use the stock launcher."
            } else {
                ""
            };
            event["command"] = json!(format!(
                "{}{prime}{pool} Keep the TypeScript 5.9.3 API loaded across approved requests.{extra} Keep installed dependencies unchanged until exit.",
                plan.definition
            ));
        }
    }
    Ok((
        Review {
            source_hash,
            challenge,
            approval,
            inputs,
        },
        event,
    ))
}

fn execute(
    root: &Path,
    workers: u8,
    review: &Review,
    options: &scheduler::Options,
    interrupted: &Interrupts,
    live: &Live,
) -> R<u8> {
    live.check_guard(root)?;
    let task = live.task();
    let mode = Mode::Run {
        port: None,
        incremental: false,
        workers: Some(workers),
    };
    let Some(mut admission) = admit(root, task, mode, task != "test-files", options, interrupted)?
    else {
        return Ok(130);
    };
    let mut work = Prepared::prepare(
        root,
        task,
        match live {
            Live::Isolated { workspace, .. } => {
                super::Approval::Isolated(&review.approval, &review.source_hash, workspace)
            }
            _ => super::Approval::Session(&review.approval),
        },
        mode,
        &admission,
    )?;
    let Task::App(job) = &work.task else {
        return Err(format!("Expected the approved {task} application task").into());
    };
    live.check_job(job)?;
    work.workers = workers;
    work.details[live.flag()] = json!(true);
    if let Live::Isolated { files, .. } = live {
        work.changed.clone_from(files);
        work.details["modules_available"] = json!(live.started());
    } else {
        work.details["session_reused"] = json!(live.started());
    }
    record(
        work,
        task,
        interrupted,
        None,
        &mut admission,
        Some(workers),
        Some(live),
    )
}

// Poll the descriptor rather than blocking on a line. A partial write must not
// defeat the idle deadline, and a signal must also stop a session with no input.
fn command(pending: &mut Vec<u8>, idle: Duration, interrupted: &Interrupts) -> R<Option<String>> {
    let deadline = Instant::now() + idle;
    let input = io::stdin();
    while !interrupted.cancelled() {
        if let Some(end) = pending.iter().position(|&b| b == b'\n') {
            let line = String::from_utf8(pending.drain(..=end).collect())?;
            return Ok(Some(line.trim_end_matches(['\r', '\n']).to_owned()));
        }
        if pending.len() >= 128 {
            return Err("Session command too long".into());
        }
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Ok(None);
        }
        let mut fd = libc::pollfd {
            fd: libc::STDIN_FILENO,
            events: libc::POLLIN,
            revents: 0,
        };
        // SAFETY: fd is one initialized pollfd, writable for the duration of poll.
        let ready = unsafe { libc::poll(&mut fd, 1, left.as_millis().clamp(1, 250) as i32) };
        if ready < 0 {
            let error = io::Error::last_os_error();
            if error.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(error.into());
        }
        if ready == 0 {
            continue;
        }
        let mut buf = [0; 128];
        match nix::unistd::read(&input, &mut buf[..128 - pending.len()]) {
            Ok(0) if pending.is_empty() => return Ok(None),
            Ok(0) => return Err("Incomplete session command".into()),
            Ok(n) => pending.extend_from_slice(&buf[..n]),
            Err(nix::errno::Errno::EINTR) => continue,
            Err(error) => return Err(error.into()),
        }
    }
    Ok(None)
}

pub fn run(root: &Path, workers: u8, idle_seconds: u64, options: &scheduler::Options) -> R<u8> {
    serve(root, workers, idle_seconds, options, |root| {
        Ok(Live::Test(Active {
            guard: Guard::capture(root)?,
            host: Host::new(),
        }))
    })
}

pub fn run_isolated(
    root: &Path,
    workers: u8,
    idle_seconds: u64,
    options: &scheduler::Options,
    files: Vec<String>,
) -> R<u8> {
    let mut names = std::collections::HashSet::new();
    for path in &files {
        if !crate::node::app_vitest::selectable(path) || !names.insert(path) {
            return Err("Expected distinct relative Vitest files".into());
        }
    }
    serve(root, workers, idle_seconds, options, |_| {
        Ok(Live::Isolated {
            files,
            workspace: workspace::TestWorkspace::default(),
        })
    })
}

pub(crate) fn run_compiler(
    root: &Path,
    workers: u8,
    idle_seconds: u64,
    options: &scheduler::Options,
    task: CompilerTask,
) -> R<u8> {
    serve(root, workers, idle_seconds, options, |root| {
        Live::compiler(root, task)
    })
}

fn serve(
    root: &Path,
    workers: u8,
    idle_seconds: u64,
    options: &scheduler::Options,
    open: impl FnOnce(&Path) -> R<Live>,
) -> R<u8> {
    let interrupted = interrupts()?;
    let root = root.canonicalize()?;
    let mut live = open(&root)?;
    let mut pending = Vec::new();
    let mut current = None;
    let idle = Duration::from_secs(idle_seconds);
    while let Some(line) = command(&mut pending, idle, &interrupted)? {
        match line.as_str() {
            "quit" => break,
            "inspect" => {
                let (grant, event) = review(&root, workers, &live)?;
                current = Some(grant);
                writeln!(io::stdout(), "{event}")?;
            }
            _ => {
                let digest = line
                    .strip_prefix("run ")
                    .ok_or("Expected inspect, run DIGEST or quit")?;
                let mut grant = current
                    .take()
                    .filter(|review| review.challenge == digest)
                    .ok_or_else(|| {
                        let kind = match live {
                            Live::Test(_) | Live::Isolated { .. } => "test",
                            Live::Compiler(CompilerTask::Preflight, _) => "preflight",
                            Live::Compiler(CompilerTask::Verify { .. }, _) => "verification",
                        };
                        format!(
                            "Expected the latest unused {kind} session approval. Inspect again."
                        )
                    })?;
                if let Live::Test(active) = &mut live {
                    active.host.inputs = std::mem::take(&mut grant.inputs);
                }
                let code = execute(&root, workers, &grant, options, &interrupted, &live)?;
                if let Live::Test(active) = &mut live {
                    active.host.inputs = workspace::SessionInputs::default();
                }
                if code == 130 {
                    return Ok(code);
                }
            }
        }
        io::stdout().flush()?;
    }
    match &live {
        Live::Test(active) => active.host.shutdown()?,
        Live::Isolated { .. } => (),
        Live::Compiler(_, active) => active.host.stop()?,
    }
    Ok(if interrupted.cancelled() { 130 } else { 0 })
}

#[cfg(test)]
fn session_fixture() -> R<tempfile::TempDir> {
    use std::fs;

    let project = tempfile::tempdir()?;
    let root = project.path();
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("fixtures/quick-app");
    for name in ["package.json", "package-lock.json", "tsconfig.json"] {
        fs::copy(fixture.join(name), root.join(name))?;
    }
    let manifest = detect::manifest(root)?;
    for (name, entry) in [
        ("next", "dist/bin/next"),
        ("typescript", "bin/tsc"),
        ("vitest", "vitest.mjs"),
        ("eslint", "bin/eslint.js"),
        ("vite", "dist/node/index.js"),
    ] {
        let dir = root.join("node_modules").join(name);
        let file = dir.join(entry);
        fs::create_dir_all(file.parent().unwrap())?;
        fs::write(file, "")?;
        let version = manifest["dependencies"]
            .get(name)
            .unwrap_or(&manifest["devDependencies"][name]);
        let mut package = json!({"name": name, "version": version});
        if name == "typescript" {
            fs::create_dir(dir.join("lib"))?;
            fs::write(dir.join("lib/typescript.js"), "")?;
        }
        if name == "vitest" {
            package["exports"] = json!({"./node": {"default": "./dist/node.js"}});
            fs::create_dir(dir.join("dist"))?;
            fs::write(dir.join("dist/node.js"), "")?;
        }
        fs::write(dir.join("package.json"), package.to_string())?;
    }
    Ok(project)
}

#[test]
fn isolated_reviews_keep_full_and_advisory_tasks_separate() -> R<()> {
    let project = session_fixture()?;
    let root = project.path();
    let manifest = super::inspect(root, None)?;
    for (task, files) in [
        ("test", vec![]),
        ("test-files", vec!["test/cart.test.mjs".to_string()]),
    ] {
        let live = Live::Isolated {
            files: files.clone(),
            workspace: workspace::TestWorkspace::default(),
        };
        let (grant, event) = review(root, 3, &live)?;
        assert_eq!(manifest["tasks"][task]["approval"], grant.approval);
        assert_eq!(event["task"], task);
        assert_eq!(event["workers"], 3);
        assert_eq!(event["files"], json!(files));
        assert_eq!(event["in_place"], false);
        assert_eq!(event["node_compile_cache"], false);
        assert_eq!(event["isolated_test_session"], true);
        assert_eq!(event["modules_available"], false);
        assert_ne!(event["approval"], grant.approval);
        assert_ne!(grant.challenge, review(root, 3, &live)?.0.challenge);
        assert_ne!(live.challenge_domain(), b"nativebuild-session-v1");
    }
    Ok(())
}

#[test]
fn session_approval_matches_inspect_after_edits() -> R<()> {
    let project = session_fixture()?;
    let root = project.path();
    let tests = Live::Test(Active {
        guard: Guard::capture(root)?,
        host: Host::new(),
    });
    let preflight = Live::compiler(root, CompilerTask::Preflight)?;
    let verification = |share_typescript, pool| {
        Live::compiler(
            root,
            CompilerTask::Verify {
                share_typescript,
                pool,
            },
        )
    };
    let verify = verification(false, VerifyPool::Stock)?;
    let shared = verification(true, VerifyPool::Stock)?;
    let threaded = verification(false, VerifyPool::Threads)?;
    let both = verification(true, VerifyPool::Threads)?;
    let native = verification(false, VerifyPool::NativeImports)?;
    let shared_native = verification(true, VerifyPool::NativeImports)?;
    assert!(verification(false, VerifyPool::PrimedNativeImports).is_err());
    let primed = verification(true, VerifyPool::PrimedNativeImports)?;
    let domains = [
        &verify,
        &shared,
        &threaded,
        &both,
        &native,
        &shared_native,
        &primed,
    ]
    .map(Live::challenge_domain)
    .into_iter()
    .collect::<std::collections::HashSet<_>>();
    assert_eq!(domains.len(), 7);
    let mut approvals = std::collections::HashSet::new();
    for content in ["export default 0", "export default 1"] {
        std::fs::write(root.join("input.js"), content)?;
        let report = super::inspect(root, None)?;
        for (live, name, flag) in [
            (&tests, TASK, "test_session"),
            (&preflight, app::PREFLIGHT_TASK, "preflight_session"),
            (&verify, "verify-in-place", "verify_session"),
        ] {
            let plan = &report["tasks"][name];
            let (grant, event) = review(root, 2, live)?;
            assert_eq!(report["project"], event["project"]);
            assert_eq!(event["task"], name);
            assert_eq!(event[flag], true);
            assert_eq!(plan["source_hash"], event["source_hash"]);
            assert_eq!(plan["approval"], grant.approval);
            assert_ne!(event["approval"], grant.approval);
            assert!(event.get("share_typescript").is_none());
            assert!(event.get("native_imports").is_none());
            assert!(event.get("prime_vitest").is_none());
            if name == "verify-in-place" {
                assert!(event.get("pool").is_none());
                let (opt_in, extra) = review(root, 2, &shared)?;
                assert_eq!(extra["share_typescript"], true);
                assert!(extra.get("pool").is_none());
                assert!(extra.get("native_imports").is_none());
                assert!(extra.get("prime_vitest").is_none());
                assert_eq!(extra["verify_session"], true);
                assert_eq!(extra["source_hash"], event["source_hash"]);
                assert_ne!(extra["command"], event["command"]);
                assert_ne!(extra["approval"], event["approval"]);
                assert_eq!(opt_in.approval, grant.approval);
                for mode in [&threaded, &both, &native, &shared_native, &primed] {
                    let (choice, review) = review(root, 2, mode)?;
                    assert_eq!(review["pool"], "threads");
                    assert_eq!(review["verify_session"], true);
                    assert_eq!(
                        review.get("share_typescript").is_some(),
                        mode.share_typescript()
                    );
                    let command = review["command"].as_str().unwrap();
                    assert!(command.contains("--pool=threads --isolate"));
                    let native_imports = mode.verify_pool().native_imports();
                    assert_eq!(
                        command.contains("--experimental.viteModuleRunner=false"),
                        native_imports
                    );
                    assert_eq!(
                        review.get("native_imports").cloned(),
                        native_imports.then_some(Value::Bool(true))
                    );
                    let prime = mode.verify_pool() == VerifyPool::PrimedNativeImports;
                    assert_eq!(
                        review.get("prime_vitest").cloned(),
                        prime.then_some(Value::Bool(true))
                    );
                    assert_eq!(command.contains("separate child process"), prime);
                    assert_eq!(
                        command.contains("even if the type check later fails"),
                        prime
                    );
                    assert_eq!(command.contains("Scheduled requests skip priming"), prime);
                    assert_eq!(review["source_hash"], event["source_hash"]);
                    assert_eq!(choice.approval, grant.approval);
                    assert_ne!(choice.challenge, grant.challenge);
                    assert_ne!(choice.challenge, opt_in.challenge);
                }
            }
            assert!(approvals.insert(grant.approval));
        }
    }
    Ok(())
}

#[test]
fn verification_threads_require_the_full_supported_suite() -> R<()> {
    use std::fs;

    let project = session_fixture()?;
    let root = project.path();
    let verification = |pool| {
        Live::compiler(
            root,
            CompilerTask::Verify {
                share_typescript: pool == VerifyPool::PrimedNativeImports,
                pool,
            },
        )
    };
    let mut manifest = detect::manifest(root)?;
    let mut lock: Value = serde_json::from_slice(&fs::read(root.join("package-lock.json"))?)?;
    for (script, version) in [
        ("vitest run --project unit", "4.1.12"),
        ("vitest run", "4.1.13"),
    ] {
        manifest["scripts"]["test"] = json!(script);
        manifest["devDependencies"]["vitest"] = json!(version);
        lock["packages"][""]["devDependencies"]["vitest"] = json!(version);
        lock["packages"]["node_modules/vitest"]["version"] = json!(version);
        let package = root.join("node_modules/vitest/package.json");
        let mut installed = detect::manifest(package.parent().unwrap())?;
        installed["version"] = json!(version);
        fs::write(package, installed.to_string())?;
        fs::write(root.join("package.json"), manifest.to_string())?;
        fs::write(root.join("package-lock.json"), lock.to_string())?;
        review(root, 2, &verification(VerifyPool::Stock)?)?;
        for pool in [VerifyPool::Threads, VerifyPool::NativeImports] {
            let failure = review(root, 2, &verification(pool)?).err().unwrap();
            assert!(failure.to_string().contains("plain vitest run"));
        }
        let primed = verification(VerifyPool::PrimedNativeImports);
        if version == "4.1.12" {
            let failure = review(root, 2, &primed?).err().unwrap();
            assert!(failure.to_string().contains("plain vitest run"));
        } else {
            assert!(primed.is_err());
        }
    }
    Ok(())
}
