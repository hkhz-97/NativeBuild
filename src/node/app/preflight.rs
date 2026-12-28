use super::{
    app_vitest, incremental, next, state_dir, task, Build, Job, Run, Stage, Status, Suite,
    PREFLIGHT_TASK,
};
use crate::core::{
    scheduler::{Admission, WORKFLOW_CHILD},
    trace::{self, Phase},
};
use crate::{
    node::compiler_host::{Host, Target},
    R,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs::File;
use std::io::{self, Read};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;
use std::process::{Child, ExitStatus};
use std::time::Instant;

const MAX_DECLARATION: u64 = 32 * 1024 * 1024;

fn generated_types(work: &Path) -> R<[u8; 32]> {
    let mut digest = Sha256::new();
    for path in next::validate_generation(work)? {
        #[cfg(target_os = "macos")]
        let flags = nix::libc::O_NOFOLLOW_ANY;
        #[cfg(not(target_os = "macos"))]
        let flags = nix::libc::O_NOFOLLOW;
        let file = File::options()
            .read(true)
            .custom_flags(flags | nix::libc::O_NONBLOCK)
            .open(&path)?;
        let meta = file.metadata()?;
        if !meta.is_file() || meta.nlink() != 1 || !(1..=MAX_DECLARATION).contains(&meta.len()) {
            return Err("Expected private Next declarations up to 32 MiB each".into());
        }
        digest.update(meta.dev().to_le_bytes());
        digest.update(meta.ino().to_le_bytes());
        digest.update(meta.len().to_le_bytes());
        if io::copy(&mut file.take(meta.len() + 1), &mut digest)? != meta.len() {
            return Err("Next declarations changed during validation".into());
        }
    }
    Ok(digest.finalize().into())
}

fn publish_preflight(
    cache: &incremental::Cache,
    work: &Path,
    generated: [u8; 32],
    details: &mut Value,
    ready: impl FnOnce() -> R<bool>,
) -> R<bool> {
    cache.publish_checked(|| {
        let current = generated_types(work);
        if current.as_ref().ok() != Some(&generated) {
            details["stage"] = json!("typecheck");
            details["completed"]["typecheck"] = json!(false);
            current?;
            return Err("Next declarations changed after type generation".into());
        }
        ready()
    })
}

#[derive(Clone, Copy, PartialEq)]
enum Step {
    Lint,
    Generate,
    Compile(Instant),
    Test,
}

impl Step {
    fn stage(self) -> &'static str {
        match self {
            Self::Lint => "lint",
            Self::Generate | Self::Compile(_) => "typecheck",
            Self::Test => "test",
        }
    }

    fn next(self, overlap: bool, started: Instant) -> Option<Self> {
        match (self, overlap) {
            (Self::Lint, false) => Some(Self::Generate),
            (Self::Generate, _) => Some(Self::Compile(started)),
            (Self::Lint, true) | (Self::Compile(_), false) => Some(Self::Test),
            _ => None,
        }
    }
}

enum Worker<'a> {
    Process(Child),
    Compiler(&'a Host),
}

struct Running<'a> {
    step: Step,
    worker: Worker<'a>,
    started: Instant,
}

fn wait_for_step<'a>(
    active: &mut Vec<Running<'a>>,
    interrupted: &task::Interrupts,
    cancelled: &impl Fn() -> R<bool>,
) -> R<Option<(Running<'a>, ExitStatus)>> {
    while !cancelled()? {
        let mut control = None;
        for (index, run) in active.iter_mut().enumerate() {
            let exit = match &mut run.worker {
                Worker::Process(child) => child.try_wait()?,
                Worker::Compiler(host) => {
                    control = Some(host.control_fd()?);
                    host.poll()?
                }
            };
            if let Some(exit) = exit {
                return Ok(Some((active.remove(index), exit)));
            }
        }
        if let Some(fd) = control {
            interrupted.wait_with(fd)?;
        } else {
            interrupted.wait()?;
        }
    }
    Ok(None)
}

impl Run<'_> {
    pub fn preflight(
        &mut self,
        job: &Job,
        interrupted: &task::Interrupts,
        admission: &Admission,
        session: Option<&task::session::Active<Host>>,
        cancelled: impl Fn() -> R<bool>,
    ) -> R<Status> {
        let [Stage::Lint(strict), Stage::Types, Stage::Test(scope)] = job.stages.as_slice() else {
            return Err("Invalid preflight stages".into());
        };
        let prepare = trace::enter(Phase::Prepare);
        let state = state_dir()?;
        let mut checkout = Build::test_checkout(self.project, &state, self.work)?;
        let check_inputs = |checkout: &mut Build| -> R<()> {
            checkout.prepare_verification(false)?;
            job.check_checkout(self.project, self.snapshot)?;
            if let Some(active) = session {
                active.guard.check(self.project)?;
            }
            Ok(())
        };
        check_inputs(&mut checkout)?;
        let compiler = job.modules.join("typescript/bin/tsc");
        let mut scope_key = format!("{}/{PREFLIGHT_TASK}/{}", self.project_id, job.identity);
        if let Some(active) = session {
            scope_key.push_str("/session-v1/");
            scope_key.push_str(active.guard.identity());
        }
        let cache =
            incremental::Cache::prepare(&state, &scope_key, self.work, &job.node, &compiler)?;
        std::os::unix::fs::symlink(&job.modules, self.work.join("node_modules"))?;
        let lint_home = tempfile::tempdir()?;
        let test_home = tempfile::tempdir()?;
        let path = std::env::join_paths([
            job.node.parent().ok_or("Missing Node directory")?,
            Path::new("/usr/bin"),
            Path::new("/bin"),
        ])?;
        let node = |work: &Path| {
            let mut cmd = task::node_command(&job.node, work);
            cmd.env("NEXT_TELEMETRY_DISABLED", "1").env("PATH", &path);
            cmd
        };
        let unit = *scope == Suite::Unit;
        let overlap = admission.preflight_overlap();
        self.details["overlap"] = json!(overlap);
        self.details["workers"] = json!(self.workers);
        self.details["selection"] = json!(if unit { "unit" } else { "all" });
        self.details["typecheck_cache_restored"] = json!(cache.restored());
        drop(prepare);

        let mut active = Vec::with_capacity(2);
        let mut ready = vec![Step::Lint];
        if overlap {
            ready.push(Step::Generate);
        }
        let mut report = None;
        let mut generated = None;
        let result = (|| -> R<Status> {
            loop {
                for step in ready.drain(..) {
                    if cancelled()? {
                        return Ok(None);
                    }
                    self.details["stage"] = json!(step.stage());
                    let mut cmd = match step {
                        Step::Lint => {
                            let mut cmd = node(lint_home.path());
                            cmd.current_dir(self.project)
                                .env("NODE_DISABLE_COMPILE_CACHE", "1")
                                .arg(job.modules.join("eslint/bin/eslint.js"));
                            if *strict {
                                cmd.arg("--max-warnings=0");
                            }
                            cmd
                        }
                        Step::Generate => {
                            let mut cmd = node(self.work);
                            cmd.arg(job.modules.join("next/dist/bin/next"))
                                .arg("typegen");
                            cmd
                        }
                        Step::Compile(_) => {
                            let mut cmd = node(self.work);
                            cmd.env("NODE_COMPILE_CACHE", cache.compiler_bytecode()?);
                            if let Some(session) = session {
                                if job.heap {
                                    cmd.env("NODE_OPTIONS", next::HEAP);
                                }
                                cmd.env(WORKFLOW_CHILD, "1");
                                let started = Instant::now();
                                session.host.start(
                                    self.project,
                                    self.work,
                                    cmd,
                                    &checkout,
                                    Target::Snapshot,
                                )?;
                                active.push(Running {
                                    step,
                                    started,
                                    worker: Worker::Compiler(&session.host),
                                });
                                continue;
                            }
                            next::project_compiler(
                                &mut cmd,
                                &compiler,
                                job.heap,
                                incremental::INFO,
                                false,
                            );
                            cmd
                        }
                        Step::Test => {
                            let mut cmd = node(test_home.path());
                            let mut evidence = app_vitest::configure(
                                &mut cmd,
                                &job.modules.join("vitest/vitest.mjs"),
                                unit,
                                Some(self.workers),
                                &[],
                            )?;
                            if job.skip_vitest_cache {
                                cmd.arg("--no-cache");
                            }
                            self.details["vitest_no_cache"] = json!(job.skip_vitest_cache);
                            evidence.set_test_root(self.project);
                            cmd.current_dir(self.project);
                            report = Some(evidence);
                            cmd
                        }
                    };
                    cmd.env(WORKFLOW_CHILD, "1");
                    checkout.inherit_checkout(&mut cmd)?;
                    active.push(Running {
                        step,
                        started: Instant::now(),
                        worker: Worker::Process(task::spawn_child(&mut cmd)?),
                    });
                }
                let Some((run, exit)) = wait_for_step(&mut active, interrupted, &cancelled)? else {
                    return Ok(None);
                };
                let name = run.step.stage();
                self.details["stage"] = json!(name);
                let elapsed = run.started.elapsed().as_millis();
                let duration = match run.step {
                    Step::Generate => {
                        self.details["typegen_ms"] = json!(elapsed);
                        elapsed
                    }
                    Step::Compile(start) => {
                        self.details["compiler_ms"] = json!(elapsed);
                        start.elapsed().as_millis()
                    }
                    _ => elapsed,
                };
                self.details["durations_ms"][name] = json!(duration);
                if run.step == Step::Test {
                    let evidence = report.take().ok_or("Missing preflight test report")?;
                    if exit.success() {
                        let counts = evidence.counts(true)?;
                        if counts["passed"] == 0 {
                            return Err("No Vitest tests ran".into());
                        }
                        self.details["tests"] = counts;
                    } else if let Ok(counts) = evidence.counts(false) {
                        self.details["tests"] = counts;
                    }
                }
                if !exit.success() {
                    return Ok(Some(exit));
                }
                if run.step == Step::Generate {
                    generated = Some(generated_types(self.work)?);
                } else {
                    self.details["completed"][name] = json!(true);
                }
                if let Some(next) = run.step.next(overlap, run.started) {
                    check_inputs(&mut checkout)?;
                    ready.push(next);
                } else if let Some(remaining) = active.first() {
                    self.details["stage"] = json!(remaining.step.stage());
                } else {
                    let generated = generated.ok_or("Missing preflight declarations")?;
                    let published =
                        publish_preflight(&cache, self.work, generated, self.details, || {
                            admission.revalidate()?;
                            check_inputs(&mut checkout)?;
                            Ok(!cancelled()?)
                        })?;
                    return Ok(published.then_some(exit));
                }
            }
        })();
        let mut cleanup = Ok(());
        for run in &mut active {
            let stopped = match &mut run.worker {
                Worker::Process(child) => task::stop_group(child),
                Worker::Compiler(host) => host.stop(),
            };
            if let Err(error) = stopped {
                cleanup = Err(error);
            }
        }
        cleanup?;
        result
    }
}

#[test]
fn changed_generation_keeps_the_last_good_compiler_cache() -> R<()> {
    use std::fs;

    let dir = tempfile::tempdir()?;
    let root = dir.path();
    let state = root.join("state");
    let work = root.join("work");
    let tool = root.join("tool");
    fs::write(&tool, "compiler")?;
    fs::create_dir_all(work.join(".next/types"))?;
    let cache = incremental::Cache::prepare(&state, "project", &work, &tool, &tool)?;
    let info = work.join(incremental::INFO);
    let routes = work.join(".next/types/routes.d.ts");
    fs::write(work.join("next-env.d.ts"), "env")?;
    fs::write(&routes, "before")?;
    let generated = generated_types(&work)?;
    fs::write(&info, "good")?;
    let mut details = json!({"stage":"test","completed":{"typecheck":true}});
    let publish = |details: &mut Value, ready| {
        publish_preflight(&cache, &work, generated, details, || Ok(ready))
    };
    assert!(publish(&mut details, true)?);
    fs::write(&info, "bad")?;
    assert!(!publish(&mut details, false)?);
    fs::write(&routes, "edited")?;
    assert!(publish(&mut details, true).is_err());
    assert_eq!(details["stage"], "typecheck");
    assert_eq!(details["completed"]["typecheck"], false);
    fs::remove_file(&routes)?;
    assert!(publish(&mut details, true).is_err());
    File::create(&routes)?.set_len(MAX_DECLARATION + 1)?;
    assert!(generated_types(&work).is_err());
    fs::remove_file(&info)?;
    incremental::Cache::prepare(&state, "project", &work, &tool, &tool)?;
    assert_eq!(fs::read(info)?, b"good");
    Ok(())
}
