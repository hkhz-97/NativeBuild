mod agent {
    mod approval;
    pub mod approve;
    pub mod catalog;
    mod compose;
    mod image;
    pub mod install;
    pub mod mcp;
    mod metadata;
    pub mod mode;
    mod queue;
    mod runs;
    mod runtime;
    mod service;
    mod sessions;
    mod stack;
    mod volumes;
    mod watch;
}
mod bench;
mod compose;
mod dependencies;
mod detect;
mod incremental;
mod index;
mod production;
mod watch;
mod core {
    pub mod config;
    #[cfg(target_os = "macos")]
    pub mod directory;
    pub mod lease;
    pub mod monitor;
    pub mod queue;
    pub mod rebalance;
    pub mod recovery;
    pub mod scheduler;
    pub mod system;
    pub mod trace;
    pub mod workflow;
}
mod node {
    pub mod app;
    pub mod app_build;
    pub mod app_db;
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    mod app_swc;
    pub mod app_vitest;
    pub mod compiler_host;
    pub mod fast;
    pub mod gate;
    pub mod integration;
    pub mod next;
    mod next_compiler;
    pub mod session_guard;
    pub mod session_host;
    pub mod tree_hash;
    pub mod vitest;
    pub mod workflow;
}
mod services {
    pub mod postgres;
}
mod image {
    mod apple;
    mod buildkit;
    mod residue;
    pub(crate) use buildkit::apple_identity;
    mod context;
    mod oci;
    pub mod plan;
    mod registry;
    pub(crate) mod runtime;
    mod stages;
    pub mod transfer;
    mod verify;
}
mod runtime;
mod storage;
mod task;
mod timeline;
mod workspace;

use clap::{Parser, Subcommand};
use std::env;
use std::io::{self, Write};
use std::path::PathBuf;
use std::process::ExitCode;
use timeline::Timeline;

type R<T> = Result<T, Box<dyn std::error::Error>>;

#[derive(Parser)]
#[command(
    version,
    about = "Build verified OCI images and check trusted local projects"
)]
struct Cli {
    #[command(subcommand)]
    command: Action,
}

#[derive(clap::Args)]
struct Checks {
    project: PathBuf,
    /// Use isolated Vitest threads and the corresponding -threads approval
    #[arg(long)]
    threads: bool,
    /// Approval digest from inspect for the selected task
    #[arg(long)]
    approve: String,
    /// Number of Vitest workers or approved v1 workflow workers
    #[arg(long, value_parser = clap::value_parser!(u8).range(1..=4))]
    workers: Option<u8>,
    #[command(flatten)]
    scheduler: core::scheduler::Options,
}

fn workflow_variant(repeat: Option<u8>, workers: Option<u8>) -> Option<node::workflow::Variant> {
    repeat
        .map(node::workflow::Variant::Repeat)
        .or_else(|| workers.map(node::workflow::Variant::Workers))
}

impl Checks {
    fn run_workflow(mut self, repeat: Option<u8>) -> R<u8> {
        self.approve = std::thread::scope(|_scope| {
            // Overlap library startup with inspection. No state or reservation
            // is opened until the caller returns the reviewed digest.
            #[cfg(target_os = "macos")]
            let _ = std::thread::Builder::new().spawn_scoped(_scope, Timeline::initialize);
            self.review_workflow(repeat)
        })?;
        self.run_exact("verify", vec![], repeat)
    }

    fn review_workflow(&self, repeat: Option<u8>) -> R<String> {
        if self.threads {
            return Err("Inline review requires a v1 workflow without --threads".into());
        }
        let report = task::inspect(&self.project, workflow_variant(repeat, self.workers))?;
        if !report["tasks"]["verify"]["workflow"].is_object() {
            return Err("Inline review requires a v1 workflow".into());
        }
        Self::read_approval(&report, "verify", "workflow")
    }

    fn review_in_place(&self, name: &str, compile_cache: bool) -> R<String> {
        let report = task::inspect(&self.project, None)?;
        let plan = &report["tasks"][name];
        if plan["application"] != true
            || plan["in_place"] != true
            || plan["database"] != false
            || plan["install"] != false
            || plan["node_compile_cache"].as_bool() != compile_cache.then_some(true)
            || plan["pool"].as_str() != self.threads.then_some("threads")
            || plan["native_imports"].as_bool()
                != (name == node::app::NATIVE_IMPORTS_TASK).then_some(true)
        {
            return Err(format!("Inline review requires the generated {name} task").into());
        }
        let kind = if name == node::app::PREFLIGHT_TASK {
            "preflight"
        } else {
            "test"
        };
        Self::read_approval(&report, name, kind)
    }

    fn run_reviewed(mut self, name: &str, compile_cache: bool, files: Vec<String>) -> R<u8> {
        node::next::with_lock_review(|| {
            self.approve = self.review_in_place(name, compile_cache)?;
            self.run_exact(name, files, None)
        })
    }

    fn read_approval(report: &serde_json::Value, name: &str, kind: &str) -> R<String> {
        use std::io::{BufRead, IsTerminal, Read};

        let digest = report["tasks"][name]["approval"]
            .as_str()
            .ok_or_else(|| format!("Missing {kind} approval"))?;
        let mut output = serde_json::to_vec(report)?;
        output.push(b'\n');
        io::stdout().write_all(&output)?;
        io::stdout().flush()?;
        let stdin = io::stdin();
        if stdin.is_terminal() {
            eprintln!("Review the {kind} and enter the tasks.{name}.approval digest to run it.");
        }
        let mut line = String::new();
        stdin.lock().take(66).read_line(&mut line)?;
        if !line.ends_with('\n') || line.lines().next() != Some(digest) {
            return Err(format!("Expected the displayed {kind} approval digest on stdin").into());
        }
        Ok(digest.to_owned())
    }

    fn run_exact(self, name: &str, changed: Vec<String>, repeat: Option<u8>) -> R<u8> {
        task::run(
            &self.project,
            name,
            &self.approve,
            repeat.map_or(
                task::Mode::Run {
                    port: None,
                    incremental: false,
                    workers: self.workers,
                },
                task::Mode::Repeat,
            ),
            changed,
            &self.scheduler,
        )
    }
}

#[derive(Subcommand)]
enum Scheduler {
    /// Rebalance ordinary live-test workers from a JSON plan on stdin. Does not run tests.
    Rebalance,
    /// Show current scheduler slots and resource budgets
    Status {
        #[arg(default_value = ".")]
        project: PathBuf,
        #[arg(long)]
        json: bool,
    },
    /// Check scheduler policy, leases and state directory
    Doctor {
        #[arg(default_value = ".")]
        project: PathBuf,
        #[arg(long)]
        json: bool,
    },
    /// Preview policy only. This does not inspect a project's supported commands or workers.
    Config {
        #[arg(default_value = ".")]
        project: PathBuf,
        /// Task or variant to resolve
        #[arg(long, default_value = "build")]
        task: String,
        #[arg(long, value_parser = ["background", "low", "normal", "high"])]
        priority: Option<String>,
        /// Requested test workers, subject to machine and project limits
        #[arg(long, value_parser = clap::value_parser!(u8).range(1..=4))]
        workers: Option<u8>,
    },
}

#[derive(clap::Args)]
struct CompilerSession {
    project: PathBuf,
    /// Vitest workers per approved request
    #[arg(long, default_value_t = 2, value_parser = clap::value_parser!(u8).range(1..=4))]
    workers: u8,
    /// Stop after this many seconds waiting for the next command
    #[arg(long, default_value_t = 30, value_parser = clap::value_parser!(u64).range(1..=300))]
    idle_seconds: u64,
    #[command(flatten)]
    scheduler: core::scheduler::Options,
}

impl CompilerSession {
    fn run(self, task: task::session::CompilerTask) -> R<u8> {
        task::session::run_compiler(
            &self.project,
            self.workers,
            self.idle_seconds,
            &self.scheduler,
            task,
        )
    }
}

#[derive(Subcommand)]
enum Action {
    /// Serve checkout-scoped tools over stdio. Execution requires independent host approval
    Mcp {
        /// Canonical absolute checkout path (repeatable). Omit for catalog only
        #[arg(long, value_name = "PATH")]
        root: Vec<PathBuf>,
        /// Also offer the Git checkout around the working directory, and use it by default
        #[arg(long)]
        current_project: bool,
    },
    /// Allow or refuse requests from your coding clients in this terminal
    Approve,
    /// Show or choose which requests need your answer
    Mode {
        #[arg(value_enum)]
        mode: Option<agent::mode::Mode>,
    },
    /// Install the skills and MCP entry for a coding client
    #[command(subcommand)]
    Agent(agent::install::Action),
    /// Describe the installed commands without inspecting a project
    Capabilities {
        /// Emit the versioned command catalog
        #[arg(long, required = true)]
        json: bool,
    },
    /// Preview a Compose stack offline without starting services
    #[command(subcommand)]
    Compose(compose::Action),
    /// Review or start a checkout stack from verified local ARM64 images
    Up(compose::Stack),
    /// Review or remove selected stack services in reverse dependency order
    Down(compose::Stack),
    /// Index application imports and suggest Vitest files without running project code
    Index {
        #[arg(default_value = ".")]
        project: PathBuf,
        /// Include this relative path in the changes to consider (repeatable)
        #[arg(long, value_name = "PATH")]
        changed: Vec<String>,
        /// Stream suggestions for edits since startup as JSON lines
        #[arg(long)]
        watch: bool,
    },
    /// Inspect and control waiting and active scheduler requests
    Queue(core::queue::cli::Queue),
    /// Inspect scheduler settings or plan a live-test split
    #[command(subcommand)]
    Scheduler(Scheduler),
    /// Review or run a verified local OCI layout on Apple silicon
    #[command(subcommand)]
    Container(runtime::Action),
    /// Explain an image build offline, including the files a worker would receive
    Explain {
        context: PathBuf,
        platform: String,
        #[command(flatten)]
        image: image::plan::Options,
    },
    /// Run an approved project build, or build an OCI layout with PLATFORM and OUTPUT
    Build {
        #[arg(value_name = "PROJECT_OR_CONTEXT")]
        context: PathBuf,
        #[arg(requires = "output")]
        platform: Option<String>,
        #[arg(requires = "platform")]
        output: Option<PathBuf>,
        #[command(flatten)]
        image: image::plan::Options,
        /// Reuse matching standalone output. The build-reuse approval describes any private compiler cache
        #[arg(long, conflicts_with = "platform")]
        reuse: bool,
        /// Always build fresh with optional private SWC reuse (Apple silicon, build-reuse-compiler approval)
        #[arg(long, conflicts_with_all = ["platform", "reuse", "in_place"])]
        reuse_compiler: bool,
        /// Run Next in the live checkout with writable dependencies and .next using build-in-place approval
        #[arg(long, conflicts_with_all = ["platform", "reuse"])]
        in_place: bool,
        /// Approval digest from inspect for a project or explain for a delegated image
        #[arg(long, required_unless_present = "platform")]
        approve: Option<String>,
        #[command(flatten)]
        scheduler: core::scheduler::Options,
    },
    /// Keep TypeScript loaded for approved preflights. Read inspect, run DIGEST or quit on stdin
    PreflightSession(CompilerSession),
    /// Keep TypeScript loaded for approved verify-in-place runs, including fresh production builds
    VerifySession {
        #[command(flatten)]
        session: CompilerSession,
        /// Experimental: reuse the project compiler for the pinned Next.js type check
        #[arg(long)]
        share_typescript: bool,
        /// Experimental: run the full Vitest 4.1.12 suite with isolated thread workers
        #[arg(long)]
        threads: bool,
        /// Experimental: use Node's native imports for compatible Vitest suites
        #[arg(long, requires = "threads")]
        native_imports: bool,
        /// Experimentally cache bytecode by running the installed Vitest Node API module once
        /// in a separate child during cold type generation, even if type checking later fails.
        /// The suite waits for lint and type checks to pass. Scheduled requests skip priming
        #[arg(long, requires_all = ["share_typescript", "threads", "native_imports"])]
        prime_vitest: bool,
    },
    /// Run approved Vitest requests. Read inspect, run DIGEST or quit on stdin
    TestSession {
        project: PathBuf,
        /// Start a fresh Vitest process per snapshot and reuse verified private dependencies
        #[arg(long)]
        isolated: bool,
        /// With --isolated, select exact Vitest files for the lifetime of this session
        #[arg(long, value_name = "PATH", requires = "isolated")]
        file: Vec<String>,
        /// Vitest workers per approved request
        #[arg(long, default_value_t = 2, value_parser = clap::value_parser!(u8).range(1..=4))]
        workers: u8,
        /// Stop after this many seconds waiting for the next command
        #[arg(long, default_value_t = 30, value_parser = clap::value_parser!(u64).range(1..=300))]
        idle_seconds: u64,
        #[command(flatten)]
        scheduler: core::scheduler::Options,
    },
    /// Run a declared test suite, an advisory selection or integration with its matching approval
    Test {
        #[command(flatten)]
        checks: Checks,
        /// Changed project-relative path. Repeat for multiple files
        #[arg(long, value_name = "PATH", conflicts_with_all = ["integration", "threads"])]
        affected: Vec<String>,
        /// Select an exact Vitest file. Repeat for more. In-place selection requires --compile-cache --threads and its own approval
        #[arg(long, value_name = "PATH", conflicts_with_all = ["affected", "integration", "native_imports"])]
        file: Vec<String>,
        /// Run Vitest in a trusted, writable checkout. Use --approve - to review and enter its digest on stdin
        #[arg(long, conflicts_with_all = ["integration", "affected"])]
        in_place: bool,
        /// Reuse Node bytecode in a trusted checkout. Add --threads for the separately approved isolated thread pool
        #[arg(long, requires = "in_place")]
        compile_cache: bool,
        /// Use experimental native ESM imports for compatible Vitest suites with a separate approval
        #[arg(long, requires_all = ["in_place", "compile_cache", "threads"])]
        native_imports: bool,
        /// Run the integration task
        #[arg(long)]
        integration: bool,
    },
    /// Run the approved verify task. Use --approve - to review a v1 workflow and enter its digest on stdin
    Verify {
        #[command(flatten)]
        checks: Checks,
        /// Run a trusted non-database application in its live checkout with verify-in-place approval
        #[arg(long, conflicts_with_all = ["threads", "repeat"])]
        in_place: bool,
        /// Run a trusted v1 workflow in fresh workers under one Node host
        #[arg(long, value_parser = clap::value_parser!(u8).range(2..=16), conflicts_with_all = ["threads", "workers"])]
        repeat: Option<u8>,
    },
    /// Verify a single-platform OCI layout or tar archive without executing it
    VerifyImage { input: PathBuf, platform: String },
    /// Show space used by NativeBuild, or remove one reviewed compiler cache
    Storage {
        /// Cache ID from the list
        #[arg(long, value_name = "ID", requires = "approve")]
        clean: Option<String>,
        /// Approval digest of that cache from the list
        #[arg(long, requires = "clean")]
        approve: Option<String>,
    },
    /// Download one image from a registry into a new OCI layout after review
    Pull {
        /// HOST/REPOSITORY:TAG or HOST/REPOSITORY@sha256:DIGEST
        source: String,
        platform: String,
        output: PathBuf,
        #[command(flatten)]
        transfer: image::transfer::Options,
    },
    /// Publish one verified OCI layout to a registry tag after review
    Push {
        input: PathBuf,
        platform: String,
        /// HOST/REPOSITORY:TAG
        destination: String,
        #[command(flatten)]
        transfer: image::transfer::Options,
    },
    /// Report Node, npm and TypeScript versions without installing dependencies
    Doctor {
        #[arg(default_value = ".")]
        project: PathBuf,
    },
    /// Read project metadata and preview eligible tasks without executing them
    Inspect {
        #[arg(default_value = ".")]
        project: PathBuf,
        /// Bind approval to this many v1 workflow runs under one Node host
        #[arg(long, value_parser = clap::value_parser!(u8).range(2..=16), conflicts_with = "containers")]
        repeat: Option<u8>,
        /// Bind v1 workflow approval to this worker budget
        #[arg(long, value_parser = clap::value_parser!(u8).range(1..=4), conflicts_with_all = ["containers", "repeat"])]
        workers: Option<u8>,
        /// Inventory container dependencies offline, without executing tools
        #[arg(long)]
        containers: bool,
        /// Bind one provider's local tool identity to the offline review
        #[arg(long, value_enum, requires = "containers")]
        worker: Option<image::plan::Worker>,
        /// Fail if the offline review digest has changed
        #[arg(long, requires = "containers", value_name = "SHA256")]
        check_plan: Option<String>,
    },
    /// Execute a trusted inspected task, emitting JSON lines. Tasks marked in_place in inspect use the live checkout
    Run {
        project: PathBuf,
        task: String,
        /// Approval digest from inspect, or - for inline review of preflight-in-place or a v1 workflow
        #[arg(long)]
        approve: String,
        /// Request a specific loopback port for a SQLite task
        #[arg(long, conflicts_with = "incremental")]
        port: Option<u16>,
        /// Reuse isolated TypeScript compiler state (automatic for Next checks)
        #[arg(long)]
        incremental: bool,
        /// Changed project-relative path for fast or test-affected. Repeat for multiple files
        #[arg(long)]
        changed: Vec<String>,
        /// Select a project-relative Vitest file for either test-files task. Repeat for multiple paths
        #[arg(long, value_name = "PATH", conflicts_with_all = ["changed", "port", "incremental"])]
        file: Vec<String>,
        /// Number of Vitest workers or approved v1 workflow workers
        #[arg(long, value_parser = clap::value_parser!(u8).range(1..=4))]
        workers: Option<u8>,
        #[command(flatten)]
        scheduler: core::scheduler::Options,
    },
    /// Recheck trusted source edits until interrupted or configuration changes
    Watch {
        project: PathBuf,
        task: String,
        /// Approval digest for the initial snapshot and task
        #[arg(long)]
        approve: String,
        /// Reuse isolated TypeScript compiler state
        #[arg(long)]
        incremental: bool,
        /// Run a second watcher with its own project, task and approval
        #[arg(long, num_args=3, value_names=["PROJECT","TASK","DIGEST"])]
        also: Vec<String>,
        #[command(flatten)]
        scheduler: core::scheduler::Options,
    },
    /// Compare repeated syntax or type checks, emitting aggregate timings
    Bench {
        project: PathBuf,
        task: String,
        #[arg(long)]
        approve: String,
        #[arg(long, default_value_t=5, value_parser=clap::value_parser!(u32).range(1..=100))]
        runs: u32,
        #[command(flatten)]
        scheduler: core::scheduler::Options,
    },
    /// Show the most recent 50 runs for this project, newest first
    History {
        #[arg(default_value = ".")]
        project: PathBuf,
    },
    /// Ask the owner of a running task to stop its process group
    Stop { run_id: i64 },
}

fn state_dir() -> R<PathBuf> {
    let path = match env::var_os("NATIVEBUILD_HOME") {
        Some(dir) => PathBuf::from(dir),
        None => PathBuf::from(env::var_os("HOME").ok_or("Set HOME or NATIVEBUILD_HOME")?)
            .join(".nativebuild"),
    };
    if !path.is_absolute() {
        return Err("Use an absolute timeline directory".into());
    }
    Ok(path)
}

fn timeline() -> R<Timeline> {
    Timeline::open(&state_dir()?)
}

fn control_timeline() -> R<Timeline> {
    let home = state_dir()?;
    let db = Timeline::open(&home)?;
    core::recovery::reconcile(&db)?;
    services::postgres::sweep();
    if db.has_queue()? {
        core::queue::recover(&db, &home)?;
    }
    Ok(db)
}

impl Action {
    /// Resolve project shortcuts in one place for CLI execution and host review.
    fn shortcut(&self) -> R<Option<&'static str>> {
        use node::app::{FILES_IN_PLACE_TASK, NATIVE_IMPORTS_TASK};
        Ok(Some(match self {
            Self::Build {
                platform: None,
                output: None,
                in_place,
                reuse,
                reuse_compiler,
                ..
            } => {
                if *in_place {
                    "build-in-place"
                } else if *reuse {
                    "build-reuse"
                } else if *reuse_compiler {
                    "build-reuse-compiler"
                } else {
                    "build"
                }
            }
            Self::Test {
                checks,
                affected,
                file,
                integration,
                in_place,
                compile_cache,
                native_imports,
            } => {
                if !file.is_empty() && *in_place != checks.threads {
                    return Err(
                        "Use --file alone or with --in-place --compile-cache --threads".into(),
                    );
                }
                if *in_place {
                    if checks.threads && !compile_cache {
                        return Err(
                            "In-place threads require --compile-cache and their own approval"
                                .into(),
                        );
                    }
                    if !file.is_empty() {
                        FILES_IN_PLACE_TASK
                    } else if *native_imports {
                        NATIVE_IMPORTS_TASK
                    } else if checks.threads {
                        "test-in-place-compile-cache-threads"
                    } else if *compile_cache {
                        "test-in-place-compile-cache"
                    } else {
                        "test-in-place"
                    }
                } else if !file.is_empty() {
                    "test-files"
                } else if *integration && checks.threads {
                    "integration-threads"
                } else if *integration {
                    "integration"
                } else if !affected.is_empty() {
                    "test-affected"
                } else if checks.threads {
                    "test-threads"
                } else {
                    "test"
                }
            }
            Self::Verify {
                checks, in_place, ..
            } => {
                if *in_place {
                    "verify-in-place"
                } else if checks.threads {
                    "verify-threads"
                } else {
                    "verify"
                }
            }
            _ => return Ok(None),
        }))
    }
}

fn run(command: Action) -> R<u8> {
    let shortcut = command.shortcut()?;
    let output = match command {
        Action::Mcp {
            root,
            current_project,
        } => return agent::mcp::run(root, current_project),
        Action::Approve => return agent::approve::run(),
        Action::Mode { mode } => return agent::mode::run(mode),
        Action::Agent(command) => return command.execute(),
        Action::Capabilities { .. } => return agent::catalog::print(),
        Action::Compose(command) => return command.execute(),
        Action::Up(stack) => return stack.execute(compose::Operation::Up),
        Action::Down(stack) => return stack.execute(compose::Operation::Down),
        Action::Container(command) => return command.execute(),
        Action::PreflightSession(args) => return args.run(task::session::CompilerTask::Preflight),
        Action::VerifySession {
            session,
            share_typescript,
            threads,
            native_imports,
            prime_vitest,
        } => {
            use node::app::VerifyPool;
            let pool = if prime_vitest {
                VerifyPool::PrimedNativeImports
            } else if native_imports {
                VerifyPool::NativeImports
            } else if threads {
                VerifyPool::Threads
            } else {
                VerifyPool::Stock
            };
            return session.run(task::session::CompilerTask::Verify {
                share_typescript,
                pool,
            });
        }
        Action::TestSession {
            project,
            isolated,
            file,
            workers,
            idle_seconds,
            scheduler,
        } => {
            if isolated {
                return task::session::run_isolated(
                    &project,
                    workers,
                    idle_seconds,
                    &scheduler,
                    file,
                );
            }
            return task::session::run(&project, workers, idle_seconds, &scheduler);
        }
        Action::Index {
            project,
            changed,
            watch,
        } => return index::run(&project, changed, watch),
        Action::Queue(queue) => return queue.run(),
        Action::Scheduler(Scheduler::Rebalance) => core::rebalance::plan(io::stdin().lock())?,
        Action::Scheduler(Scheduler::Status { project, json }) => {
            return core::queue::cli::report(
                core::queue::diagnostics::status(&state_dir()?, &project)?,
                json,
            )
        }
        Action::Scheduler(Scheduler::Doctor { project, json }) => {
            return core::queue::cli::report(
                core::queue::diagnostics::doctor(&state_dir()?, &project)?,
                json,
            )
        }
        Action::Scheduler(Scheduler::Config {
            project,
            task,
            priority,
            workers,
        }) => {
            let _admission = core::trace::enter(core::trace::Phase::Admission);
            core::config::resolve(&state_dir()?, &project, &task, priority.as_deref(), workers)?
        }
        Action::Explain {
            context,
            platform,
            image,
        } => image.request(context, platform).explain()?,
        Action::VerifyImage { input, platform } => image::plan::inspect_image(&input, &platform)?,
        Action::Pull {
            source,
            platform,
            output,
            transfer,
        } => return image::transfer::pull(&source, &platform, &output, &transfer),
        Action::Push {
            input,
            platform,
            destination,
            transfer,
        } => return image::transfer::push(&input, &platform, &destination, &transfer),
        Action::Build {
            context,
            platform,
            output,
            image,
            approve,
            scheduler,
            ..
        } => match (platform, output) {
            (Some(platform), Some(output)) => {
                return image.request(context, platform).build(
                    &output,
                    approve.as_deref(),
                    &scheduler,
                );
            }
            (None, None) => {
                return Checks {
                    project: context,
                    approve: approve.ok_or("Missing project approval")?,
                    threads: false,
                    workers: None,
                    scheduler,
                }
                .run_exact(shortcut.ok_or("Missing project task")?, vec![], None);
            }
            _ => return Err("Image builds require both PLATFORM and OUTPUT".into()),
        },
        Action::Test {
            checks,
            affected,
            file,
            in_place,
            compile_cache,
            ..
        } => {
            let task = shortcut.ok_or("Missing test task")?;
            if in_place && checks.approve == "-" {
                return checks.run_reviewed(task, compile_cache, file);
            }
            return checks.run_exact(task, if file.is_empty() { affected } else { file }, None);
        }
        Action::Verify {
            checks,
            in_place,
            repeat,
        } => {
            if in_place {
                if checks.approve == "-" {
                    return Err(
                        "In-place verification requires the verify-in-place approval".into(),
                    );
                }
                return checks.run_exact("verify-in-place", vec![], None);
            }
            if checks.approve == "-" {
                return checks.run_workflow(repeat);
            }
            return checks.run_exact(shortcut.ok_or("Missing verification task")?, vec![], repeat);
        }
        Action::Doctor { project } => detect::doctor(&project)?,
        Action::Inspect {
            project,
            repeat,
            workers,
            containers,
            worker,
            check_plan,
        } => {
            if containers {
                image::plan::inventory(&project, worker, check_plan.as_deref())?
            } else {
                task::inspect(&project, workflow_variant(repeat, workers))?
            }
        }
        Action::Run {
            project,
            task,
            approve,
            port,
            incremental,
            changed,
            file,
            workers,
            scheduler,
        } => {
            if matches!(task.as_str(), "test-files" | node::app::FILES_IN_PLACE_TASK)
                == file.is_empty()
            {
                return Err("Supply --file paths only for a test-files task".into());
            }
            if approve == "-" && matches!(task.as_str(), node::app::PREFLIGHT_TASK | "verify") {
                if port.is_some() || incremental || !changed.is_empty() {
                    return Err(format!(
                        "Inline review of {task} does not support --port, --incremental or --changed"
                    )
                    .into());
                }
                let checks = Checks {
                    project,
                    threads: false,
                    approve,
                    workers,
                    scheduler,
                };
                return if task == "verify" {
                    checks.run_workflow(None)
                } else {
                    checks.run_reviewed(&task, false, vec![])
                };
            }
            return task::run(
                &project,
                &task,
                &approve,
                task::Mode::Run {
                    port,
                    incremental,
                    workers,
                },
                if file.is_empty() { changed } else { file },
                &scheduler,
            );
        }
        Action::Watch {
            project,
            task,
            approve,
            incremental,
            also,
            scheduler,
        } => return task::watch(&project, &task, &approve, incremental, &also, &scheduler),
        Action::Bench {
            project,
            task,
            approve,
            runs,
            scheduler,
        } => match bench::measure(&project, &task, &approve, runs, &scheduler)? {
            Some(report) => report,
            None => return Ok(130),
        },
        Action::Storage { clean, approve } => match (clean, approve) {
            (Some(id), Some(approval)) => storage::clean(&state_dir()?, &id, &approval)?,
            _ => storage::list(&state_dir()?)?,
        },
        Action::History { project } => {
            control_timeline()?.history(&workspace::project_id(&project)?)?
        }
        Action::Stop { run_id } => {
            let db = control_timeline()?;
            db.request_stop(run_id)?;
            db.event(run_id)?
        }
    };
    // Buffer complete reports so line-buffered stdout does not flush every JSON field.
    let mut stdout = io::BufWriter::new(io::stdout().lock());
    serde_json::to_writer_pretty(&mut stdout, &output)?;
    writeln!(stdout)?;
    stdout.flush()?;
    Ok(0)
}

#[test]
fn session_file_selection_requires_isolation() {
    let args = ["nativebuild", "test-session", ".", "--file", "a.test.ts"];
    assert!(matches!(
        Cli::try_parse_from(args),
        Err(e) if e.kind() == clap::error::ErrorKind::MissingRequiredArgument
    ));
    assert!(matches!(
        Cli::try_parse_from(args.into_iter().chain(["--isolated", "--file", "b.test.ts"]))
            .unwrap()
            .command,
        Action::TestSession { isolated: true, file, .. } if file == ["a.test.ts", "b.test.ts"]
    ));
}

#[test]
fn verification_native_imports_require_threads() {
    let args = ["nativebuild", "verify-session", ".", "--native-imports"];
    assert!(matches!(
        Cli::try_parse_from(args),
        Err(e) if e.kind() == clap::error::ErrorKind::MissingRequiredArgument
    ));
    assert!(matches!(
        Cli::try_parse_from(args.into_iter().chain(["--threads"]))
            .unwrap()
            .command,
        Action::VerifySession {
            threads: true,
            native_imports: true,
            prime_vitest: false,
            ..
        }
    ));
}

#[test]
fn vitest_priming_requires_shared_typescript_and_threaded_native_imports() {
    let args = ["nativebuild", "verify-session", ".", "--prime-vitest"];
    let required = ["--share-typescript", "--threads", "--native-imports"];
    for missing in required {
        let flags = required.into_iter().filter(|flag| *flag != missing);
        assert!(matches!(
            Cli::try_parse_from(args.into_iter().chain(flags)),
            Err(e) if e.kind() == clap::error::ErrorKind::MissingRequiredArgument
        ));
    }
    assert!(matches!(
        Cli::try_parse_from(args.into_iter().chain(required))
            .unwrap()
            .command,
        Action::VerifySession {
            share_typescript: true,
            threads: true,
            native_imports: true,
            prime_vitest: true,
            ..
        }
    ));
}

fn main() -> ExitCode {
    core::trace::start();
    let command = Cli::parse().command;
    let code = match core::monitor::measure(|| run(command)) {
        Ok(code) => ExitCode::from(code),
        Err(error) => {
            eprintln!("{error}");
            if error.is::<core::queue::Busy>() {
                ExitCode::from(75)
            } else {
                ExitCode::FAILURE
            }
        }
    };
    core::trace::finish();
    code
}
