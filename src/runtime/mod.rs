//! Approved one-shot execution and service lifecycle management of local OCI images. Planning never calls a runtime.
mod apple;
mod lifecycle;
pub(crate) use lifecycle::{log_tail, saved, stack, Saved};
mod network;
pub(crate) use network::valid_label;
mod store;
mod volume;

use crate::{
    core::queue::service::Claim,
    core::scheduler::{self, Claims, Class},
    image, task, workspace, R,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::path::PathBuf;

const PLATFORM: &str = "linux/arm64";

#[derive(clap::Subcommand)]
pub(crate) enum Action {
    /// Manage persistent service data and detached backups offline
    Volume {
        #[command(subcommand)]
        command: volume::Command,
    },
    /// Verify a local layout and review the fixed isolation settings offline
    Plan {
        #[command(flatten)]
        options: Options,
        /// Scope the approval to this service and checkout instead of a one-shot run
        #[arg(long, requires = "project")]
        service: Option<String>,
        #[arg(long, requires = "service")]
        project: Option<PathBuf>,
        /// Require HTTP 200 on the guest's loopback /health endpoint using Node
        #[arg(long, requires="service", value_parser=clap::value_parser!(u16).range(1..))]
        health_port: Option<u16>,
        /// Scheduler exclusion only. Repeat for port:N, database, volume:NAME or named:NAME
        #[arg(long, requires = "service", value_name = "RESOURCE")]
        reserve: Vec<String>,
        #[command(flatten)]
        network: NetworkArgs,
        #[command(flatten)]
        storage: volume::StorageArgs,
    },
    /// Start or reconnect to an approved checkout service
    Start {
        #[command(flatten)]
        target: Target,
        /// Required on first start. Use the same image reference as in container plan
        #[arg(long, value_name = "LAYOUT@sha256:DIGEST")]
        image: Option<String>,
        #[arg(long, requires="image",value_parser=clap::value_parser!(u16).range(1..))]
        health_port: Option<u16>,
        /// Repeat the resource claims from the service plan
        #[arg(long, requires = "image", value_name = "RESOURCE")]
        reserve: Vec<String>,
        #[command(flatten)]
        network: NetworkArgs,
        #[command(flatten)]
        storage: volume::StorageArgs,
        #[command(flatten)]
        scheduler: scheduler::Options,
        #[arg(long)]
        approve: String,
    },
    /// Inspect live state and reconcile interrupted transitions for this checkout
    Ps { project: PathBuf },
    /// List saved services, volumes, backups and networks without contacting the runtime
    Inventory { project: PathBuf },
    /// Measure the memory and CPU time of this checkout's running guests
    Usage { project: PathBuf },
    /// Resolve a healthy service or alias to an address inside the checkout network
    Resolve(Target),
    /// Resolve a healthy service's published TCP port for a native client
    Endpoint {
        #[command(flatten)]
        target: Target,
        #[arg(value_parser=clap::value_parser!(u16).range(1..))]
        guest_port: u16,
    },
    /// Request a graceful stop and retain the instance
    Stop(Target),
    /// Stop and start the same approved instance
    Restart {
        #[command(flatten)]
        options: Approved,
        #[command(flatten)]
        scheduler: scheduler::Options,
    },
    /// Remove an owned stopped service and its private image tag
    Rm(Approved),
    /// Show a bounded tail of the service log with sensitive lines redacted
    Logs {
        #[command(flatten)]
        target: Target,
        #[arg(long, default_value_t=50,value_parser=clap::value_parser!(u16).range(1..=200))]
        tail: u16,
    },
    /// Review a command for one live service generation
    ExecPlan(Execution),
    /// Run an approved command in one service and return its exit code
    Exec {
        #[command(flatten)]
        execution: Execution,
        #[arg(long)]
        approve: String,
    },
    /// Import, create, inspect and run one container, then remove its temporary resources
    Run {
        #[command(flatten)]
        options: Options,
        /// Approval digest from container plan for this exact manifest and runtime
        #[arg(long, value_name = "SHA256")]
        approve: String,
        #[command(flatten)]
        scheduler: scheduler::Options,
    },
}

#[derive(clap::Args)]
pub(crate) struct Options {
    /// Local OCI layout directory and verified manifest digest
    #[arg(value_name = "LAYOUT@sha256:DIGEST")]
    image: String,
    /// Explicit local runtime, with no fallback
    #[arg(long, value_parser = ["apple"])]
    runtime: String,
    #[arg(long, default_value = PLATFORM)]
    platform: String,
}

#[derive(clap::Args)]
pub(crate) struct NetworkArgs {
    /// Attach to the checkout's host-only Apple network. Defaults to no networking
    #[arg(long, value_parser = ["project"])]
    network: Option<String>,
    /// Additional short name inside the checkout network. Repeatable
    #[arg(long, requires = "network", value_name = "NAME")]
    alias: Vec<String>,
    /// Publish TCP on IPv4 loopback only. Requires scheduling. Repeatable
    #[arg(long, requires = "network", value_name = "HOST:GUEST")]
    publish: Vec<String>,
}

impl NetworkArgs {
    fn plan(&self, checkout: &str, name: &str) -> R<Option<network::Network>> {
        self.network
            .as_ref()
            .map(|_| network::Network::plan(checkout, name, &self.alias, &self.publish))
            .transpose()
    }
}

#[derive(clap::Args)]
pub(crate) struct Target {
    project: PathBuf,
    name: String,
}

#[derive(clap::Args)]
pub(crate) struct Approved {
    #[command(flatten)]
    target: Target,
    #[arg(long)]
    approve: String,
}

#[derive(clap::Args)]
pub(crate) struct Execution {
    #[command(flatten)]
    target: Target,
    /// Forward stdin without a TTY. This setting is covered by approval
    #[arg(long)]
    interactive: bool,
    #[arg(last=true, required=true, num_args=1.., value_name="COMMAND")]
    command: Vec<String>,
}

struct Request {
    layout: PathBuf,
    manifest: String,
    identity: Value,
    report: Value,
}

impl Options {
    fn request(self) -> R<Request> {
        if self.platform != PLATFORM {
            return Err("Runtime platform mismatch. Expected linux/arm64".into());
        }
        let (layout, digest) = self
            .image
            .rsplit_once('@')
            .ok_or("Expected LAYOUT@sha256:DIGEST")?;
        if layout.is_empty()
            || !digest.strip_prefix("sha256:").is_some_and(|s| {
                s.len() == 64
                    && s.bytes()
                        .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
            })
        {
            return Err("Expected LAYOUT@sha256:DIGEST with 64 lowercase hex digits".into());
        }
        let layout = PathBuf::from(layout);
        if !layout.symlink_metadata()?.is_dir() {
            return Err("Expected an OCI layout directory without symlinks".into());
        }
        let layout = layout.canonicalize()?;
        let identity = image::apple_identity(&layout)?;
        let mut report = json!({
            "runtime": self.runtime, "required_cli_version": apple::VERSION,
            "runtime_identity": identity, "layout_id": workspace::project_id(&layout)?,
            "manifest_digest": digest, "platform": PLATFORM, "isolation": apple::profile(),
            "command": "image defaults", "temporary_image": true, "temporary_container": true,
            "may_download_runtime_components": true,
            "approval": Value::Null,
        });
        report["approval"] = json!(format!(
            "{:x}",
            Sha256::digest(serde_json::to_vec(&report)?)
        ));
        Ok(Request {
            layout,
            manifest: digest.to_owned(),
            identity,
            report,
        })
    }
}

impl Action {
    pub(crate) fn execute(self) -> R<u8> {
        match self {
            Self::Volume { command } => command.execute(),
            Self::Plan {
                options,
                project,
                service,
                health_port,
                reserve,
                network,
                storage,
            } => {
                if storage.requested() && service.is_none() {
                    return Err("Storage requires --project and --service".into());
                }
                if network.network.is_some() && service.is_none() {
                    return Err("Project networking requires --project and --service".into());
                }
                let request = options.request()?;
                image::runtime::review(&request.layout, &request.manifest)?;
                let report = if let (Some(project), Some(name)) = (project, service) {
                    let network = network.plan(&workspace::project_id(&project)?, &name)?;
                    let mounts = storage.plan(&project)?;
                    let resources =
                        lifecycle::resources(&project, &reserve, network.as_ref(), &mounts)?;
                    lifecycle::plan(
                        &project,
                        &name,
                        &request,
                        health_port,
                        &resources,
                        network.as_ref(),
                        &mounts,
                    )?
                    .report
                } else {
                    request.report
                };
                println!("{report}");
                Ok(0)
            }
            Self::Run {
                options,
                approve,
                scheduler,
            } => {
                let signals = task::interrupts()?;
                let request = options.request()?;
                if request.report["approval"] != approve {
                    return Err(
                        "Missing or stale runtime approval. Review container plan again.".into(),
                    );
                }
                admitted(&request.layout, &scheduler, &signals, None, || {
                    apple::run(&request, &signals)
                })
            }
            Self::Inventory { project } => {
                println!("{}", lifecycle::inventory(&project)?);
                Ok(0)
            }
            service => lifecycle::execute(service),
        }
    }
}

fn admitted(
    root: &std::path::Path,
    scheduler: &scheduler::Options,
    signals: &task::Interrupts,
    service: Option<&Claim>,
    run: impl FnOnce() -> R<u8>,
) -> R<u8> {
    // The heavy worker slot covers import through readiness. The service
    // claim continues independently after the short-lived admission exits.
    let Some(admission) = scheduler::enter(
        root,
        "image",
        scheduler,
        || {
            let mut claims = Claims::new(Class::Heavy);
            claims.exclusive("worker", "apple");
            if let Some(service) = service {
                claims.service(service);
            }
            Ok(claims)
        },
        || Ok(signals.cancelled()),
    )?
    else {
        return Ok(130);
    };
    admission.validate(Class::Heavy, None)?;
    let _slot = if admission.legacy() {
        if service.is_some_and(|s| !s.resources().is_empty()) {
            return Err("Explicit service reservations require scheduler.enabled = true".into());
        }
        let Some(slot) = image::plan::legacy_slot(signals)? else {
            return Ok(130);
        };
        Some(slot)
    } else {
        None
    };
    admission.scope(run)
}
