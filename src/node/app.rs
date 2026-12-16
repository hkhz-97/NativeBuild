//! Explicit application checks. Use the same reviewed inputs for every stage.
use super::{app_build::Build, app_db, app_vitest, next, tree_hash};
use crate::core::trace::{self, Phase};
use crate::{dependencies, detect, incremental, services::postgres, state_dir, task, R};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitStatus};
use std::time::Instant;

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Suite {
    All,
    Unit,
    Database,
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Stage {
    Lint(bool),
    Types,
    Test(Suite),
    Build(bool),
}

impl Stage {
    fn name(&self) -> &'static str {
        match self {
            Stage::Build(_) => "build",
            Stage::Lint(_) => "lint",
            Stage::Types => "typecheck",
            Stage::Test(Suite::Database) => "integration",
            Stage::Test(_) => "test",
        }
    }
}

#[derive(Debug, PartialEq, Clone, Copy)]
enum Variant {
    Standard,
    Reuse,
    Affected,
    Threads,
}

#[derive(Debug, PartialEq)]
pub struct Job {
    stages: Vec<Stage>,
    tools: Vec<PathBuf>,
    pub identity: String,
    pub description: String,
    variant: Variant,
    pub node: PathBuf,
    modules: PathBuf,
    heap: bool,
    test_origin: Option<String>,
}

impl Job {
    pub fn stage_names(&self) -> Vec<&'static str> {
        self.stages.iter().map(Stage::name).collect()
    }

    fn identity_of(tools: &[PathBuf]) -> R<String> {
        incremental::tool_identity(&tools.iter().map(|p| p.as_path()).collect::<Vec<_>>())
    }
    fn check_tools(&self) -> R<()> {
        if self.identity != Self::identity_of(&self.tools)? {
            return Err("Application tool changed after approval. Inspect again.".into());
        }
        Ok(())
    }

    pub fn affected(&self) -> bool {
        self.variant == Variant::Affected
    }

    pub fn tests(&self) -> bool {
        self.stages.iter().any(|s| matches!(s, Stage::Test(_)))
    }

    pub fn database(&self) -> bool {
        self.stages.contains(&Stage::Test(Suite::Database))
    }
}

pub fn jobs(source: &Path, check: &next::Check) -> R<BTreeMap<String, Job>> {
    let mut plans = BTreeMap::new();
    let scripts = detect::scripts(source)?;
    let installs = detect::install_tasks(source)?;
    let hooks = |name: &str| {
        scripts.contains_key(&format!("pre{name}"))
            || scripts.contains_key(&format!("post{name}"))
            || installs.iter().any(|s| s == name)
    };
    let reserved = |name: &str| scripts.contains_key(name) || hooks(name);
    let exact = |name: &str| {
        if hooks(name) {
            return None;
        }
        scripts.get(name).map(|s| s.trim())
    };
    let build = match exact("build") {
        Some("next build") => Some(Stage::Build(false)),
        Some("next build --turbopack") => Some(Stage::Build(true)),
        _ => None,
    };
    let suite = match exact("test") {
        Some("vitest run") => Some(Suite::All),
        Some("vitest run --project unit") => Some(Suite::Unit),
        _ => None,
    };
    let lint = match exact("lint") {
        Some("eslint") => Some(Stage::Lint(false)),
        Some("eslint --max-warnings=0") => Some(Stage::Lint(true)),
        _ => None,
    };
    let manifest = detect::manifest(source)?;
    let lock: Value = serde_json::from_slice(&std::fs::read(source.join("package-lock.json"))?)?;
    let package = |name, path| next::local_tool(&check.modules, &manifest, &lock, name, path);
    let vitest = package("vitest", "vitest.mjs").ok();
    let eslint = package("eslint", "bin/eslint.js").ok();
    let db = suite == Some(Suite::All)
        && matches!(
            exact("db:migrate"),
            Some(
                "node --env-file-if-exists=.env.local scripts/migrate.mjs"
                    | "node scripts/migrate.mjs"
            )
        )
        && source
            .join("scripts/migrate.mjs")
            .symlink_metadata()
            .is_ok_and(|m| m.is_file())
        && source
            .join("migrations")
            .symlink_metadata()
            .is_ok_and(|m| m.is_dir());

    let mut add = |name: &str, variant: Variant, stages: Vec<Stage>| -> R<()> {
        let key = match variant {
            Variant::Standard => name.to_owned(),
            Variant::Threads => format!("{name}-threads"),
            Variant::Reuse => "build-reuse".to_owned(),
            Variant::Affected => "test-affected".to_owned(),
        };
        if (matches!(name, "integration" | "verify") && reserved(name))
            || (variant != Variant::Standard && reserved(&key))
        {
            return Ok(());
        }
        let mut test_origin = None;
        let mut tools = vec![check.node.clone()];
        let mut commands = Vec::new();
        for stage in &stages {
            match stage {
                Stage::Build(turbo) => {
                    tools.push(check.next.clone());
                    let flag = if *turbo { " --turbopack" } else { "" };
                    commands.push(format!(
                        "next@{} build{flag} (standalone)",
                        check.next_version
                    ));
                }
                Stage::Types => {
                    tools.extend([check.next.clone(), check.compiler.clone()]);
                    commands.push(format!(
                        "{} (project typescript@{}, private incremental state)",
                        scripts["typecheck"], check.version
                    ));
                }
                Stage::Lint(strict) => {
                    let Some((path, version)) = &eslint else {
                        return Ok(());
                    };
                    tools.push(path.clone());
                    commands.push(format!(
                        "eslint@{version}{}",
                        if *strict { " --max-warnings=0" } else { "" }
                    ));
                }
                Stage::Test(scope) => {
                    let Some((path, version)) = &vitest else {
                        return Ok(());
                    };
                    tools.push(path.clone());
                    if *scope == Suite::Database {
                        commands.push("private PostgreSQL 18, node scripts/migrate.mjs and SQL marker verification".into());
                        test_origin = app_db::test_origin()?;
                    }
                    let action = if variant == Variant::Affected {
                        "related --run (fallback to run)"
                    } else {
                        "run"
                    };
                    let unit = if *scope == Suite::Unit {
                        " --project unit"
                    } else {
                        ""
                    };
                    let prefix = test_origin
                        .as_ref()
                        .map(|value| format!("APP_URL={value} "))
                        .unwrap_or_default();
                    let pool = if variant == Variant::Threads {
                        " --pool=threads --isolate (private Node compile cache)"
                    } else {
                        ""
                    };
                    commands.push(format!("{prefix}vitest@{version} {action}{unit}{pool}"));
                }
            }
        }
        plans.insert(
            key,
            Job {
                stages,
                identity: Job::identity_of(&tools)?,
                tools,
                description: if variant == Variant::Reuse {
                    format!(
                        "reuse matching standalone output or run {}",
                        commands.join(" then ")
                    )
                } else {
                    commands.join(" then ")
                },
                variant,
                node: check.node.clone(),
                modules: check.modules.clone(),
                heap: check.heap,
                test_origin,
            },
        );
        Ok(())
    };
    if let Some(stage) = build {
        add("build", Variant::Standard, vec![stage])?;
        add("build", Variant::Reuse, vec![stage])?;
    }
    if let Some(stage) = lint {
        add("lint", Variant::Standard, vec![stage])?;
    }
    if let Some(scope) = suite {
        add("test", Variant::Affected, vec![Stage::Test(scope)])?;
        let mode = if db { Suite::Database } else { scope };
        for variant in [Variant::Standard, Variant::Threads] {
            add("test", variant, vec![Stage::Test(scope)])?;
            if db {
                if variant == Variant::Threads
                    && (reserved("integration") || reserved("integration-threads"))
                {
                    continue;
                }
                add("integration", variant, vec![Stage::Test(mode)])?;
            } else if scope == Suite::All && scripts.contains_key("db:migrate") {
                continue;
            }
            if let (Some(lint), Some(build)) = (lint, build) {
                add(
                    "verify",
                    variant,
                    vec![lint, Stage::Types, Stage::Test(mode), build],
                )?;
            }
        }
    }
    Ok(plans)
}

pub struct Run<'a> {
    pub project: &'a Path,
    pub project_id: &'a str,
    pub source_hash: &'a str,
    pub work: &'a Path,
    pub workers: u8,
    pub changed: &'a [String],
    pub details: &'a mut Value,
    pub build: &'a mut Option<Build>,
}

type Status = Option<ExitStatus>;

impl Run<'_> {
    fn try_reuse(
        &mut self,
        job: &Job,
        state: &Path,
        cancelled: &impl Fn() -> R<bool>,
    ) -> R<Option<i64>> {
        use std::env::consts::{ARCH, OS};
        let key = format!(
            "standalone-v1/{OS}/{ARCH}/{}/{}",
            job.identity, job.description
        );
        self.details["reuse_key"] = json!(key);
        let Some((id, inputs, output)) =
            crate::timeline()?.prior_build(self.project_id, self.source_hash, &key)?
        else {
            return Ok(None);
        };
        let builds = state.join("builds");
        use std::os::unix::fs::MetadataExt;
        if !builds
            .symlink_metadata()
            .is_ok_and(|m| m.is_dir() && m.mode() & 0o022 == 0)
        {
            return Ok(None);
        }
        let artifact = builds.join(id.to_string());
        if !artifact.symlink_metadata().is_ok_and(|m| m.is_dir())
            || tree_hash::digest(&job.modules, cancelled)? != inputs
            || tree_hash::digest(&artifact, cancelled).ok().as_ref() != Some(&output)
        {
            return Ok(None);
        }
        job.check_tools()?;
        Ok(Some(id))
    }

    pub fn execute(
        &mut self,
        job: &Job,
        cancelled: impl Fn() -> R<bool>,
        execute: impl Fn(&mut Command) -> R<Status>,
    ) -> R<Status> {
        let prepare = trace::enter(Phase::Prepare);
        let state = state_dir()?;
        self.details["application"] = json!(true);
        if job.database() && !postgres::available(self.project) {
            self.details["stage"] = json!("integration");
            self.details["skip_reason"] =
                json!("PostgreSQL 18 initdb and postgres missing from PATH");
            return Err("Integration requires PostgreSQL 18 on PATH".into());
        }
        if job.variant == Variant::Reuse {
            let start = Instant::now();
            let hit = self.try_reuse(job, &state, &cancelled)?;
            self.details["lookup_ms"] = json!(start.elapsed().as_millis());
            if cancelled()? {
                return Ok(None);
            }
            if let Some(id) = hit {
                self.details["reused_from_run_id"] = json!(id);
                eprintln!("Reusing verified local output from run {id}");
                return Ok(Some(ExitStatus::from_raw(0)));
            }
        }
        // Derive both cache keys before populating node_modules or .next.
        let type_key = if job.stages.contains(&Stage::Types) {
            Some(incremental::key(
                &format!("{}/verify/{}", self.project_id, job.identity),
                self.work,
                &job.node,
                &job.modules.join("typescript/bin/tsc"),
            )?)
        } else {
            None
        };
        let modules = self.work.join("node_modules");
        if job.stages.iter().any(|s| matches!(s, Stage::Build(_))) {
            let key = incremental::key(
                &format!("{}/app-build", self.project_id),
                self.work,
                &job.node,
                &job.modules.join("next/dist/bin/next"),
            )?;
            let build = Build::prepare(self.work, &state, &key)?;
            self.details["cache_restored"] = json!(build.restored());
            *self.build = Some(build);
        }
        let start = Instant::now();
        let copied = dependencies::app_modules(&job.modules, &modules, &cancelled);
        if cancelled()? {
            return Ok(None);
        }
        copied?;
        if job.variant == Variant::Reuse {
            self.details["modules_digest"] = json!(tree_hash::digest(&modules, &cancelled)?);
        }
        job.check_tools()?;
        self.details["modules_ms"] = json!(start.elapsed().as_millis());
        let path = std::env::join_paths([
            job.node.parent().ok_or("Missing Node directory")?,
            Path::new("/usr/bin"),
            Path::new("/bin"),
        ])?;
        let command = || {
            let mut cmd = task::node_command(&job.node, self.work);
            cmd.env("NEXT_TELEMETRY_DISABLED", "1").env("PATH", &path);
            cmd
        };
        let next = modules.join("next/dist/bin/next");
        let mut result = None;
        drop(prepare);
        for stage in &job.stages {
            if cancelled()? {
                return Ok(None);
            }
            let start = Instant::now();
            let name = stage.name();
            self.details["stage"] = json!(name);
            eprintln!("Running {name}");
            let mut cmd = command();
            result = match stage {
                Stage::Lint(strict) => {
                    cmd.arg(modules.join("eslint/bin/eslint.js"));
                    if *strict {
                        cmd.arg("--max-warnings=0");
                    }
                    execute(&mut cmd)?
                }
                Stage::Types => {
                    let generated = execute(cmd.arg(&next).arg("typegen"))?;
                    if !generated.is_some_and(|s| s.success()) {
                        return Ok(generated);
                    }
                    next::validate_generation(self.work)?;
                    let cache = incremental::Cache::restore_for_verify(
                        &state,
                        type_key.as_deref().ok_or("Missing type check cache key")?,
                        self.work,
                    )?;
                    self.details["typecheck_cache_restored"] = json!(cache.restored());
                    let mut compiler = command();
                    next::project_compiler(
                        &mut compiler,
                        &modules.join("typescript/bin/tsc"),
                        job.heap,
                        incremental::VERIFY_INFO,
                    );
                    let status = execute(&mut compiler)?;
                    if status.is_some_and(|s| s.success()) && !cancelled()? {
                        cache.publish()?;
                    }
                    status
                }
                Stage::Test(scope) => {
                    let vitest = modules.join("vitest/vitest.mjs");
                    let mut changed = self.changed;
                    let unit = *scope == Suite::Unit;
                    self.details["workers"] = json!(self.workers);
                    loop {
                        let related = app_vitest::related(self.work, changed)?;
                        self.details["selection"] = json!(if related {
                            "related"
                        } else if unit {
                            "unit"
                        } else {
                            "all"
                        });
                        let mut tests = command();
                        let report = app_vitest::configure(
                            &mut tests,
                            &vitest,
                            unit,
                            Some(self.workers),
                            changed,
                        )?;
                        let threads = job.variant == Variant::Threads;
                        if threads {
                            self.details["pool"] = json!("threads");
                        }
                        let status = if *scope == Suite::Database {
                            let mut migrate = command();
                            migrate.arg("scripts/migrate.mjs");
                            app_db::run(
                                self.project,
                                &mut migrate,
                                &mut tests,
                                app_db::TestSettings {
                                    origin: job.test_origin.as_deref(),
                                    threads,
                                },
                                self.details,
                                &cancelled,
                                &execute,
                            )?
                        } else {
                            if threads {
                                app_vitest::configure_threads(&mut tests)?;
                            }
                            execute(&mut tests)?
                        };
                        if status.is_some_and(|s| s.success()) {
                            let counts = match report.counts() {
                                Ok(None) if related => {
                                    changed = &[];
                                    self.details["fallback"] = json!("No related tests");
                                    continue;
                                }
                                other => other?.ok_or("No Vitest tests ran")?,
                            };
                            self.details["tests"] = counts;
                            if *scope == Suite::Database
                                && (self.details["tests"]["skipped"] != 0
                                    || self.details["tests"]["todo"] != 0
                                    || self.details["tests"]["pending_suites"] != 0
                                    || self.details["tests"]["skipped_files"] != 0)
                            {
                                self.details["skip_reason"] =
                                    json!("Database suite left skipped or todo tests");
                                return Err("Incomplete database test suite".into());
                            }
                        }
                        break status;
                    }
                }
                Stage::Build(turbo) => {
                    if let Some(key) = &type_key {
                        // Tests can modify the workspace. Hand Next only the state saved by tsc.
                        incremental::Cache::restore_for_verify(&state, key, self.work)?;
                    }
                    cmd.env("NODE_ENV", "production").arg(&next).arg("build");
                    if *turbo {
                        cmd.arg("--turbopack");
                    }
                    execute(&mut cmd)?
                }
            };
            self.details["durations_ms"][name] = json!(start.elapsed().as_millis());
            if !result.is_some_and(|s| s.success()) {
                return Ok(result);
            }
            if !matches!(stage, Stage::Build(_)) {
                self.details["completed"][name] = json!(true);
            }
        }
        Ok(result)
    }
}
