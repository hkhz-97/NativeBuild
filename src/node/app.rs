//! Explicit application checks. Use the same reviewed inputs for every stage.
use super::{app_build::Build, app_db, app_vitest, compiler_host, next, tree_hash};
use crate::core::trace::{self, Phase};
use crate::{dependencies, detect, incremental, services::postgres, state_dir, task, R};
use serde_json::{json, Value};
use std::cell::LazyCell;
use std::collections::BTreeMap;
use std::os::unix::process::ExitStatusExt;
use std::path::{Path, PathBuf};
use std::process::{Command, ExitStatus};
use std::time::Instant;

mod preflight;

pub const PREFLIGHT_TASK: &str = "preflight-in-place";
const KNIP_ENTRY: &str = "bin/knip.js";
pub const NATIVE_IMPORTS_TASK: &str = "test-in-place-compile-cache-threads-native-imports";
pub const FILES_IN_PLACE_TASK: &str = "test-files-in-place-compile-cache-threads";

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Suite {
    All,
    Unit,
    Database,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) enum VerifyPool {
    Stock,
    Threads,
    NativeImports,
    PrimedNativeImports,
}

impl VerifyPool {
    pub(crate) fn native_imports(self) -> bool {
        matches!(self, Self::NativeImports | Self::PrimedNativeImports)
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Stage {
    Lint(bool),
    Knip,
    Types,
    Test(Suite),
    Build(bool),
}

impl Stage {
    fn name(&self) -> &'static str {
        match self {
            Stage::Build(_) => "build",
            Stage::Lint(_) => "lint",
            Stage::Knip => "knip",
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
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    ReuseCompiler,
    InPlace,
    Preflight,
    InPlaceCompileCache,
    InPlaceCompileCacheThreads,
    InPlaceNativeImports,
    Affected,
    Files,
    FilesInPlace,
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
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    compiler_cache: bool,
    heap: bool,
    test_origin: Option<String>,
    first_failure: bool,
    pub(crate) plain_vitest: bool,
    skip_vitest_cache: bool,
}

impl Job {
    pub(crate) fn isolated_tests(&self, selected: bool) -> bool {
        let variant = if selected {
            Variant::Files
        } else {
            Variant::Standard
        };
        self.variant == variant
            && matches!(
                self.stages.as_slice(),
                [Stage::Test(Suite::All | Suite::Unit)]
            )
    }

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

    pub fn in_place(&self) -> bool {
        matches!(self.variant, Variant::InPlace | Variant::Preflight) || self.test_compile_cache()
    }

    pub fn preflight(&self) -> bool {
        self.variant == Variant::Preflight
    }

    pub fn verify_in_place(&self) -> bool {
        self.variant == Variant::InPlace
            && matches!(
                self.stages.as_slice(),
                [
                    Stage::Lint(_),
                    Stage::Types,
                    Stage::Test(Suite::All | Suite::Unit),
                    Stage::Build(_)
                ]
            )
    }

    pub fn test_compile_cache(&self) -> bool {
        self.variant == Variant::InPlaceCompileCache || self.test_compile_cache_threads()
    }

    pub fn test_compile_cache_threads(&self) -> bool {
        matches!(
            self.variant,
            Variant::InPlaceCompileCacheThreads
                | Variant::FilesInPlace
                | Variant::InPlaceNativeImports
        )
    }

    pub fn native_imports(&self) -> bool {
        self.variant == Variant::InPlaceNativeImports
    }

    // Recheck the live inputs after admission and again under the publication lock.
    pub fn check_checkout(&self, project: &Path, snapshot: &crate::workspace::Snapshot) -> R<()> {
        if self.in_place() {
            if self.modules != project.join("node_modules") || !snapshot.matches_app(project)? {
                return Err("Application source changed after approval. Inspect again.".into());
            }
            self.check_tools()?;
            Build::check_environment(project)?;
            if self.tests() {
                Build::check_verification_environment(project)?;
            }
        }
        Ok(())
    }

    pub fn takes_paths(&self) -> bool {
        matches!(
            self.variant,
            Variant::Affected | Variant::Files | Variant::FilesInPlace
        )
    }

    pub fn tests(&self) -> bool {
        self.stages.iter().any(|s| matches!(s, Stage::Test(_)))
    }

    pub fn database(&self) -> bool {
        self.stages.contains(&Stage::Test(Suite::Database))
    }
}

pub fn jobs(
    source: &Path,
    check: &next::Check,
    packages: next::Packages,
    on_first: impl FnOnce(),
) -> R<BTreeMap<String, Job>> {
    collect_jobs(source, check, packages, None, on_first)
}

pub fn job(source: &Path, check: &next::Check, packages: next::Packages, name: &str) -> R<Job> {
    collect_jobs(source, check, packages, Some(name), || {})?
        .remove(name)
        .ok_or_else(|| "Unsupported app task. Inspect again.".into())
}

fn collect_jobs(
    source: &Path,
    check: &next::Check,
    packages: next::Packages,
    requested: Option<&str>,
    on_first: impl FnOnce(),
) -> R<BTreeMap<String, Job>> {
    let mut on_first = Some(on_first);
    let mut plans = BTreeMap::new();
    let scripts = detect::definitions(&packages.manifest)?;
    let installs = detect::installs(&packages.manifest)?;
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
    let next::Packages { manifest, lock } = packages;
    let package = |name, path| next::local_tool(&check.modules, &manifest, &lock, name, path);
    let vitest = LazyCell::new(|| package("vitest", "vitest.mjs").ok());
    let eslint = LazyCell::new(|| package("eslint", "bin/eslint.js").ok());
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

    let mut plan_tools = incremental::PlanTools::default();
    let mut add = |name: &str, variant: Variant, stages: Vec<Stage>| -> R<()> {
        let key = match variant {
            Variant::Standard => name.to_owned(),
            Variant::Threads => format!("{name}-threads"),
            Variant::Reuse => "build-reuse".to_owned(),
            #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
            Variant::ReuseCompiler => "build-reuse-compiler".to_owned(),
            Variant::InPlace => format!("{name}-in-place"),
            Variant::Preflight => PREFLIGHT_TASK.to_owned(),
            Variant::InPlaceCompileCache => "test-in-place-compile-cache".to_owned(),
            Variant::InPlaceCompileCacheThreads => "test-in-place-compile-cache-threads".to_owned(),
            Variant::InPlaceNativeImports => NATIVE_IMPORTS_TASK.to_owned(),
            Variant::Affected => "test-affected".to_owned(),
            Variant::Files => "test-files".to_owned(),
            Variant::FilesInPlace => FILES_IN_PLACE_TASK.to_owned(),
        };
        // Database plans also validate the test origin, even for an unrelated task.
        if !db && requested.is_some_and(|task| task != key) {
            return Ok(());
        }
        if (matches!(name, "integration" | "verify") && reserved(name))
            || (variant != Variant::Standard && reserved(&key))
        {
            return Ok(());
        }
        let mut test_origin = None;
        let mut first_failure = false;
        let mut plain_vitest = false;
        let mut skip_vitest_cache = false;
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
                    let Some((path, version)) = eslint.as_ref() else {
                        return Ok(());
                    };
                    tools.push(path.clone());
                    commands.push(format!(
                        "eslint@{version}{}",
                        if *strict { " --max-warnings=0" } else { "" }
                    ));
                }
                Stage::Knip => {
                    let Ok((path, version)) = package("knip", KNIP_ENTRY) else {
                        return Ok(());
                    };
                    tools.push(path);
                    commands.push(format!("knip@{version}"));
                }
                Stage::Test(scope) => {
                    let Some((path, version)) = vitest.as_ref() else {
                        return Ok(());
                    };
                    // The extra reporter, native imports and verification threads use this version.
                    let tested = version == "4.1.12";
                    plain_vitest =
                        tested && *scope == Suite::All && scripts["test"] == "vitest run";
                    // Keep project-defined ordering and cache settings on configured runs.
                    skip_vitest_cache = variant == Variant::Preflight
                        && plain_vitest
                        && manifest.get("workspaces").is_none()
                        && !app_vitest::configured(source)?;
                    if variant == Variant::InPlaceNativeImports && !tested {
                        return Ok(());
                    }
                    first_failure = variant == Variant::InPlaceNativeImports
                        || (variant == Variant::InPlaceCompileCacheThreads && plain_vitest);
                    tools.push(path.clone());
                    if *scope == Suite::Database {
                        commands.push("private PostgreSQL 18, node scripts/migrate.mjs and SQL marker verification".into());
                        test_origin = app_db::test_origin()?;
                    }
                    let action = match variant {
                        Variant::Preflight if skip_vitest_cache => "run --no-cache",
                        Variant::Affected => "related --run (fallback to run)",
                        Variant::Files | Variant::FilesInPlace => {
                            "run <selected test files> (advisory, no fallback)"
                        }
                        _ => "run",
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
                    let pool = match variant {
                        Variant::Threads => {
                            " --pool=threads --isolate (private Node compile cache)"
                        }
                        Variant::InPlaceCompileCacheThreads | Variant::FilesInPlace => {
                            " --pool=threads --isolate"
                        }
                        Variant::InPlaceNativeImports => {
                            " --pool=threads --isolate --experimental.viteModuleRunner=false"
                        }
                        _ => "",
                    };
                    let reporters = if first_failure {
                        " --reporter=default --reporter=json --reporter=<private first-failure preview on stderr>"
                    } else {
                        ""
                    };
                    commands.push(format!(
                        "{prefix}vitest@{version} {action}{unit}{pool}{reporters}"
                    ));
                }
            }
        }
        #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
        let compiler_cache = match variant {
            Variant::Reuse => super::app_swc::installed(&check.modules),
            Variant::ReuseCompiler => {
                let Some(inputs) = super::app_swc::approval_inputs(&check.modules) else {
                    return Ok(());
                };
                tools.extend(inputs);
                true
            }
            _ => false,
        };
        plans.insert(
            key,
            Job {
                stages,
                identity: plan_tools.identity(&tools)?,
                tools,
                description: match variant {
                    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
                    Variant::ReuseCompiler => format!(
                        "always run {} with optional private read-only SWC package reuse",
                        commands.join(" then ")
                    ),
                    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
                    Variant::Reuse if compiler_cache => format!(
                        "reuse matching standalone output or run {} with optional private read-only SWC package reuse",
                        commands.join(" then ")
                    ),
                    Variant::Reuse => format!(
                        "reuse matching standalone output or run {}",
                        commands.join(" then ")
                    ),
                    Variant::InPlaceCompileCache
                    | Variant::InPlaceCompileCacheThreads
                    | Variant::FilesInPlace
                    | Variant::InPlaceNativeImports => format!(
                        "{} in the live checkout with writable dependencies. Writes and reuses Node bytecode in .next/cache/nativebuild-node. Tests run every time and may change project files. External inputs are outside the approved snapshot.",
                        commands.join(" then ")
                    ),
                    Variant::Preflight => format!(
                        "Trusted preflight. Run {} then {} in the live checkout with writable dependencies. May overlap {} in a private snapshot using the same installed packages. TypeScript writes and reuses Node bytecode in private project state, even on failure. Approve only for independent checks. Project code may change checkout files. External inputs are outside the approved snapshot. No build.",
                        commands[0], commands[2], commands[1]
                    ),
                    Variant::InPlace if name == "test" => format!(
                        "{} in the live checkout with writable dependencies. Tests may change project files. External inputs are outside the approved snapshot.",
                        commands.join(" then ")
                    ),
                    Variant::InPlace => format!(
                        "{} in the live checkout with writable dependencies and a Node compile cache in .next/cache. Writes .next output and may change project files. External inputs are outside the approved snapshot.",
                        commands.join(" then ")
                    ),
                    _ => commands.join(" then "),
                },
                variant,
                node: check.node.clone(),
                modules: check.modules.clone(),
                #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
                compiler_cache,
                heap: check.heap,
                test_origin,
                first_failure,
                plain_vitest,
                skip_vitest_cache,
            },
        );
        if let Some(start) = on_first.take() {
            start();
        }
        Ok(())
    };
    if let Some(stage) = build {
        add("build", Variant::Standard, vec![stage])?;
        add("build", Variant::Reuse, vec![stage])?;
        #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
        add("build", Variant::ReuseCompiler, vec![stage])?;
        add("build", Variant::InPlace, vec![stage])?;
    }
    if let Some(stage) = lint {
        add("lint", Variant::Standard, vec![stage])?;
    }
    if !hooks("knip") && scripts.get("knip").is_some_and(|script| script == "knip") {
        add("knip", Variant::Standard, vec![Stage::Knip])?;
    }
    if let Some(scope) = suite {
        add("test", Variant::Affected, vec![Stage::Test(scope)])?;
        add("test", Variant::Files, vec![Stage::Test(scope)])?;
        if !reserved("db:migrate")
            && !reserved("test-in-place")
            && manifest["nativebuild"].get("workflow").is_none()
            && manifest["nativebuild"].get("sqlite").is_none()
        {
            add("test", Variant::InPlace, vec![Stage::Test(scope)])?;
            if let Some(lint) = lint {
                if !reserved("preflight") {
                    add(
                        "preflight",
                        Variant::Preflight,
                        vec![lint, Stage::Types, Stage::Test(scope)],
                    )?;
                }
            }
            if !reserved("test-in-place-compile-cache") {
                for variant in [
                    Variant::InPlaceCompileCache,
                    Variant::InPlaceCompileCacheThreads,
                ] {
                    add("test", variant, vec![Stage::Test(scope)])?;
                }
                if !reserved("test-in-place-compile-cache-threads") {
                    if !reserved("test-files") {
                        add("test", Variant::FilesInPlace, vec![Stage::Test(scope)])?;
                    }
                    if scope == Suite::All && scripts["test"] == "vitest run" {
                        add(
                            "test",
                            Variant::InPlaceNativeImports,
                            vec![Stage::Test(scope)],
                        )?;
                    }
                }
            }
        }
        let mode = if db { Suite::Database } else { scope };
        for variant in [Variant::Standard, Variant::Threads] {
            add("test", variant, vec![Stage::Test(scope)])?;
            if db {
                // Combined verification must not bypass a project-owned integration stage.
                if reserved("integration")
                    || (variant == Variant::Threads && reserved("integration-threads"))
                {
                    continue;
                }
                add("integration", variant, vec![Stage::Test(mode)])?;
            } else if scope == Suite::All && scripts.contains_key("db:migrate") {
                continue;
            }
            if let (Some(lint), Some(build)) = (lint, build) {
                let stages = || vec![lint, Stage::Types, Stage::Test(mode), build];
                add("verify", variant, stages())?;
                if !db
                    && variant == Variant::Standard
                    && manifest["nativebuild"].get("workflow").is_none()
                    && !detect::sqlite_enabled(source, &manifest)?
                {
                    add("verify", Variant::InPlace, stages())?;
                }
            }
        }
    }
    Ok(plans)
}

pub struct Run<'a> {
    pub project: &'a Path,
    pub project_id: &'a str,
    pub snapshot: &'a crate::workspace::Snapshot,
    pub allow_compiler_pool: bool,
    pub share_typescript: bool,
    pub verify_pool: VerifyPool,
    pub session: Option<&'a task::session::Active<super::session_host::Host>>,
    pub isolated: Option<&'a crate::workspace::ModuleSlot>,
    pub work: &'a Path,
    pub workers: u8,
    pub changed: &'a [String],
    pub details: &'a mut Value,
    pub build: &'a mut Option<Build>,
}

type Status = Option<ExitStatus>;

// Until the first project check takes over, a failed typegen, validation or
// cache restore must not leave the new host alive for another approval.
struct Preload<'a>(Option<&'a compiler_host::Host>);

impl Drop for Preload<'_> {
    fn drop(&mut self) {
        if let Some(host) = self.0.take() {
            if let Err(error) = host.stop() {
                eprintln!("Compiler preload cleanup failed: {error}");
            }
        }
    }
}

fn generate_during_import(
    cmd: &mut Command,
    prime: Option<&mut Command>,
    host: &compiler_host::Host,
    interrupted: &task::Interrupts,
    cancelled: &impl Fn() -> R<bool>,
) -> R<Status> {
    let mut primer = prime.map(task::spawn_child).transpose()?;
    let result = supervise_generation(cmd, &mut primer, host, interrupted, cancelled);
    if let Some(mut child) = primer {
        task::stop_group(&mut child)?;
    }
    result
}

fn supervise_generation(
    cmd: &mut Command,
    primer: &mut Option<std::process::Child>,
    host: &compiler_host::Host,
    interrupted: &task::Interrupts,
    cancelled: &impl Fn() -> R<bool>,
) -> R<Status> {
    let started = Instant::now();
    let mut loaded = false;
    // Keep watching both imports even when next typegen finishes first.
    let mut imports_ready = || -> R<bool> {
        if let Some(child) = primer.as_mut() {
            if let Some(status) = child.try_wait()? {
                *primer = None;
                if !status.success() {
                    return Err(format!("Vitest bytecode preparation failed: {status}").into());
                }
            } else if started.elapsed() >= std::time::Duration::from_secs(60) {
                return Err("Vitest bytecode preparation timed out".into());
            }
        }
        if !loaded {
            match host.poll()? {
                None => {
                    interrupted.wait_with(host.control_fd()?)?;
                    return Ok(false);
                }
                Some(status) if status.success() => loaded = true,
                Some(_) => return Err("TypeScript import failed".into()),
            }
        }
        if primer.is_some() {
            interrupted.wait()?;
            return Ok(false);
        }
        Ok(true)
    };
    let generated = task::supervise_with(cmd, cancelled, || {
        if imports_ready()? {
            interrupted.wait()?;
        }
        Ok(())
    })?;
    if !generated.is_some_and(|s| s.success()) {
        // A nonzero typegen exit permits another approval on this connection.
        // Require successful cleanup before returning that status.
        host.stop()?;
        return Ok(generated);
    }
    while !imports_ready()? {
        if cancelled()? {
            return Ok(None);
        }
    }
    Ok(generated)
}

fn timed<T>(slot: Option<&mut Value>, action: impl FnOnce() -> R<T>) -> R<T> {
    let Some(slot) = slot else {
        return action();
    };
    let start = Instant::now();
    let result = action()?;
    *slot = json!(start.elapsed().as_nanos());
    Ok(result)
}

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
            crate::timeline()?.prior_build(self.project_id, self.snapshot.hash(), &key)?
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
        verification: Option<(
            &task::session::Active<compiler_host::Host>,
            &task::Interrupts,
        )>,
    ) -> R<Status> {
        let prepare = trace::enter(Phase::Prepare);
        let state = state_dir()?;
        self.details["application"] = json!(true);
        if self.verify_pool != VerifyPool::Stock && (verification.is_none() || !job.plain_vitest) {
            return Err("Verification threads require plain vitest run with vitest@4.1.12".into());
        }
        if verification.is_some() {
            if !job.verify_in_place() || self.session.is_some() {
                return Err("A compiler session requires in-place verification".into());
            }
            self.details["workers"] = json!(self.workers);
        }
        if job.native_imports() {
            self.details["native_imports"] = json!(true);
        }
        let mut files = (job.variant == Variant::Files)
            .then(|| app_vitest::select_files(self.work, None, self.changed))
            .transpose()?;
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
        let live_tests = job.in_place() && job.tests();
        if self.session.is_some()
            && !(job.variant == Variant::InPlaceCompileCacheThreads
                && job.first_failure
                && job.stages == [Stage::Test(Suite::All)])
        {
            return Err(
                "Session requires a plain in-place Vitest suite with isolated threads".into(),
            );
        }
        let workspace = if live_tests { self.project } else { self.work };
        let type_key = if job.stages.contains(&Stage::Types) {
            let scope = if let Some((active, _)) = verification {
                format!("verify-session/{}", active.guard.identity())
            } else if live_tests {
                "verify-in-place".to_owned()
            } else {
                "verify".to_owned()
            };
            Some(incremental::key(
                &format!("{}/{scope}/{}", self.project_id, job.identity),
                self.work,
                &job.node,
                &job.modules.join("typescript/bin/tsc"),
            )?)
        } else {
            None
        };
        // Only builds handed back to the caller can publish an artifact.
        // A standalone live test holds the same checkout lock locally.
        let test_only = live_tests && matches!(job.stages.as_slice(), [Stage::Test(_)]);
        let mut vitest_timings = (live_tests && trace::enabled()).then(|| json!({}));
        let mut test_checkout = None;
        let modules = if job.in_place() {
            let mut clocks = vitest_timings.as_mut().filter(|_| test_only);
            let build = timed(clocks.as_deref_mut().map(|t| &mut t["open"]), || {
                if test_only {
                    Build::test_checkout(self.project, &state, self.work)
                } else {
                    Build::in_place(self.project, &state, self.work)
                }
            })?;
            if live_tests {
                timed(clocks.map(|t| &mut t["inputs"]), || {
                    job.check_checkout(self.project, self.snapshot)?;
                    if job.variant == Variant::FilesInPlace {
                        files = Some(app_vitest::stage_checkout(
                            self.work,
                            self.project,
                            self.changed,
                        )?);
                    }
                    Ok(())
                })?;
            }
            if test_only {
                test_checkout = Some(build);
            } else {
                self.details["workspace_cache_present"] = json!(build.restored());
                *self.build = Some(build);
            }
            job.modules.clone()
        } else {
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
            let copied = if let Some(slot) = self.isolated {
                if !job.isolated_tests(!self.changed.is_empty())
                    || job.modules != self.project.join("node_modules")
                {
                    return Err("Expected a local isolated test installation".into());
                }
                slot.prepare(&job.modules, &modules, &cancelled).map(|hit| {
                    self.details["modules_reused"] = json!(hit);
                    None
                })
            } else if job.variant == Variant::Reuse {
                dependencies::app_modules_digest(&job.modules, &modules, &cancelled).map(Some)
            } else {
                dependencies::app_modules(&job.modules, &modules, &cancelled).map(|_| None)
            };
            if cancelled()? {
                return Ok(None);
            }
            if let Some(digest) = copied? {
                self.details["modules_digest"] = json!(digest);
            }
            job.check_tools()?;
            self.details["modules_ms"] = json!(start.elapsed().as_millis());
            modules
        };
        let path = std::env::join_paths([
            job.node.parent().ok_or("Missing Node directory")?,
            Path::new("/usr/bin"),
            Path::new("/bin"),
        ])?;
        #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
        let compiler = if job.compiler_cache {
            let start = Instant::now();
            let compiler =
                super::app_swc::Compiler::prepare(self.work, &state, self.project, &cancelled)?;
            if let Some(addon) = &compiler {
                self.details["swc_restored"] = json!(addon.restored);
                self.details["swc_setup_ms"] = json!(start.elapsed().as_millis());
            }
            compiler
        } else {
            None
        };
        let command = || {
            let ordinary = || task::node_command(&job.node, self.work);
            #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
            let mut cmd = compiler
                .as_ref()
                .map_or_else(ordinary, |addon| addon.command(&job.node, self.work));
            #[cfg(not(all(target_os = "macos", target_arch = "aarch64")))]
            let mut cmd = ordinary();
            cmd.env("NEXT_TELEMETRY_DISABLED", "1").env("PATH", &path);
            if self.isolated.is_some() {
                // Report::begin creates this request's directory before launch.
                // Vitest can also write to the user's Library on macOS.
                let scratch = self.work.join(".nativebuild");
                cmd.env("HOME", &scratch).env("TMPDIR", &scratch);
            }
            cmd
        };
        let compiler_command = || {
            let mut compiler = command();
            if verification.is_some() {
                if job.heap {
                    compiler.env("NODE_OPTIONS", next::HEAP);
                }
                compiler.env(crate::core::scheduler::WORKFLOW_CHILD, "1");
            } else {
                next::project_compiler(
                    &mut compiler,
                    &modules.join("typescript/bin/tsc"),
                    job.heap,
                    incremental::VERIFY_INFO,
                    self.allow_compiler_pool,
                );
            }
            compiler
        };
        let use_checkout = |cmd: &mut Command, cache: bool| {
            cmd.current_dir(self.project);
            if cache {
                cmd.env(
                    "NODE_COMPILE_CACHE",
                    self.project.join(".next/cache/nativebuild-node"),
                );
            }
        };
        let preload = verification.filter(|(active, _)| {
            self.share_typescript && self.allow_compiler_pool && !active.host.started()
        });
        let prime_vitest = self.verify_pool == VerifyPool::PrimedNativeImports;
        let mut pending = Preload(None);
        enum Step {
            Program,
            Typegen,
            Compiler,
            Build,
        }
        let shared_next = std::cell::Cell::new(super::next_compiler::Shared::default());
        #[cfg(target_os = "macos")]
        let compiler_start = std::cell::Cell::new(0);
        let mut vitest_exit = None;
        let mut to_build = None;
        // Configure the Vitest report in the private snapshot before switching cwd.
        // Every live stage holds the checkout lock and must leave the approved inputs intact.
        let mut run = |mut cmd: Command,
                       step: Step,
                       timer: Option<&mut Value>,
                       mut vitest: Option<&mut Value>|
         -> R<Status> {
            let compiler = verification.filter(|_| matches!(step, Step::Compiler));
            if let Some((active, _)) = verification {
                active.guard.check(self.project)?;
            }
            if job.in_place() {
                let checkout = test_checkout
                    .as_mut()
                    .or(self.build.as_mut())
                    .ok_or("Missing checkout lock")?;
                if live_tests {
                    let clocks = vitest.as_deref_mut().filter(|_| test_only);
                    timed(clocks.map(|t| &mut t["before"]), || {
                        if let Some(files) = &files {
                            let checked = checkout.prepare_file_tests()?;
                            files.finish_checkout(self.project, self.changed, checked.as_deref())
                        } else {
                            checkout.prepare_verification(matches!(step, Step::Build))
                        }
                    })?;
                } else {
                    job.check_checkout(self.project, self.snapshot)?;
                }
                // A retained host must not keep this request's checkout lock between runs.
                if self.session.is_none() && compiler.is_none() {
                    checkout.inherit_checkout(&mut cmd)?;
                }
                // HOME and TMPDIR stay in the private source snapshot.
                use_checkout(
                    &mut cmd,
                    test_checkout.is_none() || job.test_compile_cache(),
                );
            }
            let invoke = || {
                if let Some((active, interrupted)) =
                    preload.filter(|_| matches!(step, Step::Typegen))
                {
                    if cancelled()? {
                        return Ok(None);
                    }
                    let mut loader = compiler_command();
                    use_checkout(&mut loader, true);
                    let checkout = self
                        .build
                        .as_ref()
                        .ok_or("Missing verification checkout lock")?;
                    // Import the installed Node API in a separate process. The real
                    // suite still starts after compilation with its original argv.
                    let mut prime = if prime_vitest {
                        let mut child = command();
                        use_checkout(&mut child, true);
                        child
                            .env(crate::core::scheduler::WORKFLOW_CHILD, "1")
                            .args(["--input-type=module", "--eval"])
                            .arg("import { pathToFileURL } from 'node:url'; await import(pathToFileURL(process.argv[1]).href);")
                            .arg("--")
                            .arg(modules.join("vitest/dist/node.js"));
                        checkout.inherit_checkout(&mut child)?;
                        Some(child)
                    } else {
                        None
                    };
                    active
                        .host
                        .preload(self.project, self.work, loader, checkout)?;
                    pending.0 = Some(&active.host);
                    generate_during_import(
                        &mut cmd,
                        prime.as_mut(),
                        &active.host,
                        interrupted,
                        &cancelled,
                    )
                } else if let Some((active, interrupted)) = compiler {
                    if cancelled()? {
                        return Ok(None);
                    }
                    active.host.start(
                        self.project,
                        self.work,
                        cmd,
                        self.build
                            .as_ref()
                            .ok_or("Missing verification checkout lock")?,
                        compiler_host::Target::Checkout,
                    )?;
                    pending.0 = None;
                    active.host.wait(interrupted, &cancelled)
                } else if self.share_typescript && matches!(step, Step::Build) {
                    let (active, interrupted) =
                        verification.ok_or("Missing verification session")?;
                    let checkout = self
                        .build
                        .as_ref()
                        .ok_or("Missing verification checkout lock")?;
                    let (status, shared) = super::next_compiler::supervise(
                        &mut cmd,
                        &active.host,
                        self.project,
                        self.work,
                        checkout,
                        interrupted,
                        &cancelled,
                    )?;
                    shared_next.set(shared);
                    Ok(status)
                } else if let Some(session) = self.session {
                    session.guard.check(self.project)?;
                    session.host.run(
                        self.project,
                        &job.node,
                        &self.work.join(".nativebuild/app-all.json"),
                        self.workers,
                        test_checkout
                            .as_ref()
                            .ok_or("Missing session checkout lock")?,
                        &cancelled,
                    )
                } else {
                    execute(&mut cmd)
                }
            };
            // Measure across the stage boundary, including the report, source
            // validation and checkout preparation before dispatching Next.js.
            if matches!(step, Step::Build) {
                to_build = vitest_exit.map(|exit: Instant| exit.elapsed());
            }
            let traced_test = vitest.is_some() && (test_only || verification.is_some());
            let timer = match vitest.as_deref_mut() {
                Some(t) => Some(&mut t["vitest"]),
                None => timer,
            };
            #[cfg(target_os = "macos")]
            if timer.is_some() && compiler.is_some() {
                // Match the diagnostic reader's clock. Only traced stages have a timer.
                // SAFETY: mach_absolute_time takes no arguments and returns a tick count.
                #[allow(deprecated)]
                let ticks = unsafe { nix::libc::mach_absolute_time() };
                compiler_start.set(ticks);
            }
            let status = match (traced_test, timer) {
                (true, Some(slot)) => {
                    let start = Instant::now();
                    let status = invoke()?;
                    let end = Instant::now();
                    *slot = json!(end.duration_since(start).as_nanos());
                    if test_only && status.is_some() {
                        trace::test_window(start, end);
                    } else if verification.is_some() {
                        vitest_exit = Some(end);
                    }
                    status
                }
                (_, slot) => timed(slot, invoke)?,
            };
            // Only a passing stage can start another command or publish. Keep the
            // real exit status and diagnostics if a failing script also wrote a file.
            if live_tests
                && status.is_some_and(|s| {
                    s.success() || self.session.is_some() || verification.is_some()
                })
            {
                if let Some((active, _)) = verification {
                    active.guard.check(self.project)?;
                }
                if let Some(session) = self.session {
                    session.guard.check(self.project)?;
                }
                if let Some(checkout) = &mut test_checkout {
                    timed(vitest.as_deref_mut().map(|t| &mut t["after"]), || {
                        checkout.prepare_verification(false)
                    })?;
                }
                timed(vitest.map(|t| &mut t["recheck"]), || {
                    job.check_checkout(self.project, self.snapshot)
                })?;
            }
            Ok(status)
        };
        let next = modules.join("next/dist/bin/next");
        let mut result = None;
        let mut timings = (type_key.is_some() && trace::enabled()).then(|| json!({}));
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
                    if !job.in_place() {
                        cmd.env("NODE_DISABLE_COMPILE_CACHE", "1");
                    }
                    cmd.arg(modules.join("eslint/bin/eslint.js"));
                    if *strict {
                        cmd.arg("--max-warnings=0");
                    }
                    run(cmd, Step::Program, None, None)?
                }
                Stage::Knip => {
                    cmd.arg(modules.join("knip").join(KNIP_ENTRY));
                    run(cmd, Step::Program, None, None)?
                }
                Stage::Types => {
                    cmd.arg(&next).arg("typegen");
                    let generated = run(
                        cmd,
                        Step::Typegen,
                        timings.as_mut().map(|t| &mut t["typegen"]),
                        None,
                    )?;
                    if !generated.is_some_and(|s| s.success()) {
                        return Ok(generated);
                    }
                    if preload.is_some() {
                        self.details["compiler_preloaded"] = json!(true);
                        if prime_vitest {
                            self.details["vitest_primed"] = json!(true);
                        }
                    }
                    timed(timings.as_mut().map(|t| &mut t["validate"]), || {
                        next::validate_generation(workspace)
                    })?;
                    let key = type_key.as_deref().ok_or("Missing type check cache key")?;
                    let cache = timed(timings.as_mut().map(|t| &mut t["restore"]), || {
                        incremental::Cache::restore_for_verify(&state, key, workspace)
                    })?;
                    self.details["typecheck_cache_restored"] = json!(cache.restored());
                    let status = run(
                        compiler_command(),
                        Step::Compiler,
                        timings.as_mut().map(|t| &mut t["tsc"]),
                        None,
                    )?;
                    #[cfg(target_os = "macos")]
                    if compiler_start.get() > 0
                        && status.is_some_and(|s| !s.success())
                        && !cancelled()?
                    {
                        if let Some(clocks) = timings.take() {
                            self.details["failed_typecheck_timings_ns"] = clocks;
                            self.details["compiler_start_mach_ticks"] = json!(compiler_start.get());
                        }
                    }
                    if status.is_some_and(|s| s.success()) && !cancelled()? {
                        timed(timings.as_mut().map(|t| &mut t["publish"]), || {
                            cache.publish()
                        })?;
                    }
                    status
                }
                Stage::Test(scope) => {
                    let vitest = modules.join("vitest/vitest.mjs");
                    let mut changed = self.changed;
                    let unit = *scope == Suite::Unit;
                    self.details["workers"] = json!(self.workers);
                    loop {
                        let related = files.is_none() && app_vitest::related(self.work, changed)?;
                        self.details["selection"] = json!(if files.is_some() {
                            "files"
                        } else if related {
                            "related"
                        } else if unit {
                            "unit"
                        } else {
                            "all"
                        });
                        let mut tests = command();
                        let mut report = match &files {
                            Some(files) => {
                                files.configure(&mut tests, &vitest, unit, Some(self.workers))?
                            }
                            None => app_vitest::configure(
                                &mut tests,
                                &vitest,
                                unit,
                                Some(self.workers),
                                changed,
                            )?,
                        };
                        if live_tests {
                            report.set_test_root(workspace);
                        }
                        let checkout_threads = job.test_compile_cache_threads()
                            || self.verify_pool != VerifyPool::Stock;
                        let threads = job.variant == Variant::Threads || checkout_threads;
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
                            if checkout_threads {
                                tests.args(["--pool=threads", "--isolate"]);
                                if self.verify_pool.native_imports() {
                                    self.details["native_imports"] = json!(true);
                                }
                                if job.native_imports() || self.verify_pool.native_imports() {
                                    tests.arg("--experimental.viteModuleRunner=false");
                                }
                                if job.first_failure && self.session.is_none() {
                                    app_vitest::configure_first_failure(&mut tests)?;
                                }
                            } else if threads {
                                app_vitest::configure_threads(&mut tests)?;
                            }
                            run(tests, Step::Program, None, vitest_timings.as_mut())?
                        };
                        if status.is_some_and(|s| s.success()) {
                            let counts =
                                timed(vitest_timings.as_mut().map(|t| &mut t["report"]), || {
                                    report.counts(true)
                                })?;
                            if counts["passed"] == 0 && related {
                                changed = &[];
                                self.details["fallback"] = json!("No related tests");
                                continue;
                            }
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
                            if self.details["tests"]["passed"] == 0 {
                                return Err("No Vitest tests ran".into());
                            }
                        } else if status.and_then(|s| s.code()).is_some()
                            && (*scope != Suite::Database || self.details["vitest_ms"].is_u64())
                        {
                            // Diagnostics must never replace a failed Vitest process's exit code.
                            if self.session.is_some() {
                                // Only a verified failing suite may leave the session usable.
                                self.details["tests"] = report.counts(false)?;
                            } else if let Ok(counts) = report.counts(false) {
                                self.details["tests"] = counts;
                            }
                        }
                        break status;
                    }
                }
                Stage::Build(turbo) => {
                    if let Some(key) = &type_key {
                        // Tests can modify the workspace. Hand Next only the state saved by tsc.
                        timed(timings.as_mut().map(|t| &mut t["handoff"]), || {
                            incremental::Cache::restore_for_verify(&state, key, workspace)
                        })?;
                    }
                    let _preload = self
                        .share_typescript
                        .then(|| super::next_compiler::preload(&mut cmd, self.work))
                        .transpose()?;
                    cmd.env("NODE_ENV", "production").arg(&next).arg("build");
                    if *turbo {
                        cmd.arg("--turbopack");
                    }
                    let status = run(cmd, Step::Build, None, None)?;
                    if self.share_typescript && status.is_some() {
                        let shared = shared_next.get();
                        if shared.check.is_some() {
                            self.details["next_typescript"] = json!("shared");
                        } else if status.is_some_and(|s| s.success()) {
                            self.details["next_typescript"] = json!("stock");
                        }
                        if let Some(config) = shared.config {
                            self.details["next_show_config"] = json!("shared");
                            if trace::enabled() {
                                self.details["next_compiler_timings_ns"] = json!({
                                    "show_config": config.as_nanos(),
                                    "no_emit": shared.check.map(|d| d.as_nanos()),
                                });
                            }
                        }
                    }
                    status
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
        #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
        if compiler.is_some() {
            self.build
                .as_mut()
                .ok_or("Missing isolated build")?
                .compiler = compiler;
        }
        if let Some(timings) = timings {
            self.details["typecheck_timings_ns"] = timings;
        }
        if let Some(mut timings) = vitest_timings {
            if let Some(gap) = to_build {
                timings["to_build"] = json!(gap.as_nanos());
            }
            let key = if test_only {
                "test_timings_ns"
            } else {
                "vitest_timings_ns"
            };
            self.details[key] = timings;
        }
        Ok(result)
    }
}

#[test]
fn inspection_starts_hashing_only_after_the_first_eligible_job() -> R<()> {
    let root = tempfile::tempdir()?;
    let tool = root.path().join("tool");
    std::fs::write(&tool, b"stub")?;
    let check = next::Check {
        modules: root.path().join("node_modules"),
        node: tool.clone(),
        next: tool.clone(),
        compiler: tool,
        next_version: "16".into(),
        version: "5".into(),
        fast: false,
        heap: false,
    };
    for (build, eligible) in [("custom", false), ("next build", true)] {
        let packages = next::Packages {
            manifest: json!({"scripts":{"build":build, "lint":"eslint", "test":"vitest run"}}),
            lock: Value::Null,
        };
        let mut starts = 0;
        let found = jobs(root.path(), &check, packages, || starts += 1)?;
        assert_eq!(starts, usize::from(eligible));
        if eligible {
            assert!(found.len() > 1);
        } else {
            assert!(found.is_empty());
        }
    }
    Ok(())
}
