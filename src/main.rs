mod bench;
mod dependencies;
mod detect;
mod incremental;
mod production;
mod watch;
mod core {
    pub mod config;
    pub mod lease;
    pub mod monitor;
    pub mod queue;
    pub mod scheduler;
    pub mod system;
    pub mod trace;
    pub mod workflow;
}
mod node {
    pub mod app;
    pub mod app_build;
    pub mod app_db;
    pub mod app_vitest;
    pub mod fast;
    pub mod gate;
    pub mod integration;
    pub mod next;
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
    mod context;
    mod oci;
    pub mod plan;
    mod stages;
    mod verify;
}
mod task;
mod timeline;
mod workspace;

use clap::{Parser, Subcommand};
use std::env;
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
    /// Number of Vitest workers
    #[arg(long, value_parser = clap::value_parser!(u8).range(1..=4))]
    workers: Option<u8>,
    #[command(flatten)]
    scheduler: core::scheduler::Options,
}

impl Checks {
    fn run(self, name: &str, changed: Vec<String>, repeat: Option<u8>) -> R<u8> {
        let threaded = self.threads.then(|| format!("{name}-threads"));
        task::run(
            &self.project,
            threaded.as_deref().unwrap_or(name),
            &self.approve,
            repeat.map_or(
                task::Mode::Run {
                    port: None,
                    incremental: false,
                },
                task::Mode::Repeat,
            ),
            changed,
            self.workers,
            &self.scheduler,
        )
    }
}

#[derive(Subcommand)]
enum Scheduler {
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

#[derive(Subcommand)]
enum Action {
    /// Inspect and control waiting and active scheduler requests
    Queue(core::queue::cli::Queue),
    /// Inspect scheduler settings
    #[command(subcommand)]
    Scheduler(Scheduler),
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
        /// Use the build-reuse approval to reuse an identical local standalone build
        #[arg(long, conflicts_with = "platform")]
        reuse: bool,
        /// Approval digest from inspect for a project or explain for a delegated image
        #[arg(long, required_unless_present = "platform")]
        approve: Option<String>,
        #[command(flatten)]
        scheduler: core::scheduler::Options,
    },
    /// Run test, test-affected or integration with its matching approval
    Test {
        #[command(flatten)]
        checks: Checks,
        /// Changed project-relative path. Repeat for multiple files
        #[arg(long, value_name = "PATH", conflicts_with_all = ["integration", "threads"])]
        affected: Vec<String>,
        /// Run the integration task
        #[arg(long)]
        integration: bool,
    },
    /// Run the project's approved verify task
    Verify {
        #[command(flatten)]
        checks: Checks,
        /// Run a trusted v1 workflow in fresh workers under one Node host
        #[arg(long, value_parser = clap::value_parser!(u8).range(2..=16), conflicts_with_all = ["threads", "workers"])]
        repeat: Option<u8>,
    },
    /// Verify a single-platform OCI layout or tar archive without executing it
    VerifyImage { input: PathBuf, platform: String },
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
    /// Execute a trusted task from an inspected snapshot, emitting JSON lines
    Run {
        project: PathBuf,
        task: String,
        /// Approval digest from inspect for this task and source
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
        /// Number of Vitest workers for test tasks and application verification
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
    if db.has_queue()? {
        core::queue::recover(&db, &home)?;
    }
    Ok(db)
}

fn run(command: Action) -> R<u8> {
    let output = match command {
        Action::Queue(queue) => return queue.run(),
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
        Action::Build {
            context,
            platform,
            output,
            image,
            reuse,
            approve,
            scheduler,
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
                .run(if reuse { "build-reuse" } else { "build" }, vec![], None)
            }
            _ => return Err("Image builds require both PLATFORM and OUTPUT".into()),
        },
        Action::Test {
            checks,
            affected,
            integration,
        } => {
            let name = if integration {
                "integration"
            } else if affected.is_empty() {
                "test"
            } else {
                "test-affected"
            };
            return checks.run(name, affected, None);
        }
        Action::Verify { checks, repeat } => return checks.run("verify", vec![], repeat),
        Action::Doctor { project } => detect::doctor(&project)?,
        Action::Inspect {
            project,
            repeat,
            containers,
            worker,
            check_plan,
        } => {
            if containers {
                image::plan::inventory(&project, worker, check_plan.as_deref())?
            } else {
                task::inspect(&project, repeat)?
            }
        }
        Action::Run {
            project,
            task,
            approve,
            port,
            incremental,
            changed,
            workers,
            scheduler,
        } => {
            return task::run(
                &project,
                &task,
                &approve,
                task::Mode::Run { port, incremental },
                changed,
                workers,
                &scheduler,
            )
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
        Action::History { project } => {
            control_timeline()?.history(&workspace::project_id(&project)?)?
        }
        Action::Stop { run_id } => {
            let db = control_timeline()?;
            db.request_stop(run_id)?;
            db.event(run_id)?
        }
    };
    println!("{output:#}");
    Ok(0)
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
