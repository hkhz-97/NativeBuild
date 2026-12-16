use super::{buildkit, context, oci, stages, verify};
use crate::core::trace::{self, Phase};
use crate::{core::scheduler, task, workspace, R};
use clap::{Args, ValueEnum};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Path, PathBuf};

#[derive(Clone, Copy, PartialEq, ValueEnum)]
pub(super) enum Mode {
    NativeOnly,
    Auto,
}

#[derive(Clone, Copy, PartialEq, ValueEnum)]
pub(crate) enum Worker {
    Docker,
    Buildkit,
    Apple,
}

impl Worker {
    pub(super) fn program(self) -> &'static str {
        match self {
            Self::Docker => "docker",
            Self::Buildkit => "buildctl",
            Self::Apple => "container",
        }
    }
}

/// A review digest compares two offline observations. Only the image planner
/// can grant an executable approval, with the exact platform and context.
pub fn inventory(root: &Path, worker: Option<Worker>, expected: Option<&str>) -> R<Value> {
    let mut report = crate::detect::containers::inspect(root)?;
    report["project"] = json!(workspace::project_id(root)?);
    if let Some(worker) = worker {
        let path = crate::detect::tool(worker.program(), root);
        let identity = path
            .as_deref()
            .map(|p| crate::incremental::tool_identity(&[p]))
            .transpose()?;
        report["worker"] = json!({
            "provider":worker.to_possible_value().unwrap().get_name(),
            "found": identity.is_some(), "identity":identity,
        });
        let blockers = report["blockers"]
            .as_array_mut()
            .ok_or("Missing inventory blockers")?;
        if path.is_none() {
            blockers.push(json!("worker_missing"));
        }
        if worker == Worker::Docker {
            blockers.push(json!("docker_worker"));
            report["docker_free"] = json!(false);
        }
    } else {
        report["worker"] = Value::Null;
    }
    let digest = format!("{:x}", Sha256::digest(serde_json::to_vec(&report)?));
    if expected.is_some_and(|prior| prior != digest) {
        return Err("Container inventory or worker changed. Review the offline plan again.".into());
    }
    report["plan_digest"] = json!(digest);
    Ok(report)
}

#[derive(Args)]
#[group(requires = "platform")]
pub struct Options {
    /// Dockerfile stage name. Defaults to the last stage
    #[arg(long)]
    target: Option<String>,
    /// Auto permits delegation only with a worker and a matching approval
    #[arg(long, value_enum, default_value_t=Mode::NativeOnly)]
    mode: Mode,
    /// One trusted worker. Apple may start a Linux VM
    #[arg(long, value_enum)]
    worker: Option<Worker>,
    /// Absolute Unix socket for Docker Buildx or buildctl
    #[arg(long)]
    socket: Option<PathBuf>,
    /// Require a fresh base image resolution
    #[arg(long)]
    pull: bool,
    /// Disable worker layer cache reuse
    #[arg(long)]
    no_cache: bool,
}

pub struct Request {
    pub(super) context: PathBuf,
    pub(super) platform: String,
    pub(super) target: Option<String>,
    mode: Mode,
    pub(super) worker: Option<Worker>,
    pub(super) socket: Option<PathBuf>,
    pub(super) pull: bool,
    pub(super) no_cache: bool,
}

impl Options {
    pub fn request(self, context: PathBuf, platform: String) -> Request {
        Request {
            context,
            platform,
            target: self.target,
            mode: self.mode,
            worker: self.worker,
            socket: self.socket,
            pull: self.pull,
            no_cache: self.no_cache,
        }
    }
}

struct Plan {
    inputs: context::Context,
    report: Value,
    native: bool,
}

impl Request {
    fn plan(&self) -> R<Plan> {
        oci::architecture(&self.platform)?;
        if self.target.as_ref().is_some_and(|s| {
            s.is_empty()
                || s.starts_with('-')
                || !s
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
        }) {
            return Err("Invalid target stage name".into());
        }
        let inputs = context::scan(&self.context)?;
        let dockerfile = fs::read_to_string(self.context.join("Dockerfile"))?;
        let graph = stages::analyze(&dockerfile, self.target.as_deref())?;
        let reason = match oci::parse(&self.context, &inputs.files) {
            Ok(_) if self.pull || self.no_cache => {
                Some("Requested worker cache or pull policy".to_string())
            }
            Ok(_) => None,
            Err(e) => Some(e.to_string()),
        };
        let native = reason.is_none();
        let mut blocked = None;
        let worker = if native {
            "local"
        } else if self.mode == Mode::NativeOnly {
            blocked = reason.as_deref();
            "none"
        } else {
            match self.worker {
                None => {
                    blocked =
                        Some("Select a trusted worker and review its approval before building");
                    "none"
                }
                Some(Worker::Apple) => {
                    if self.platform != "linux/arm64" || self.socket.is_some() {
                        return Err(
                            "Apple Container requires linux/arm64 and no socket option".into()
                        );
                    }
                    "apple"
                }
                Some(w) => {
                    if !self
                        .socket
                        .as_ref()
                        .is_some_and(|p| p.is_absolute() && p.to_str().is_some())
                    {
                        return Err("Specify an absolute Unix socket with --socket".into());
                    }
                    if w == Worker::Docker {
                        "docker"
                    } else {
                        "buildkit"
                    }
                }
            }
        };
        let project = workspace::project_id(&self.context)?;
        let identity = if !native && blocked.is_none() {
            buildkit::identity(self)?
        } else {
            Value::Null
        };
        let mut report = json!({
            "worker_identity": identity,
            "project":project, "platform":self.platform, "target":graph.target,
            "requested_target":self.target, "reachable_stages":graph.reachable, "unknown":graph.unknown,
            "context":{"files":inputs.files,"bytes":inputs.bytes,"digest":inputs.digest},
            "mode":if self.mode==Mode::Auto {"auto"} else {"native-only"},
            "worker":worker, "socket":if native { None } else {self.socket.as_ref()},
            "pull":self.pull, "no_cache":self.no_cache,
            "reason":reason.as_deref().unwrap_or("Supported local FROM scratch recipe"),
            "blocked":blocked, "approval":Value::Null,
        });
        if !native && blocked.is_none() {
            report["approval"] = json!(format!(
                "{:x}",
                Sha256::digest(serde_json::to_vec(&report)?)
            ));
        }
        Ok(Plan {
            inputs,
            report,
            native,
        })
    }

    pub fn explain(&self) -> R<Value> {
        Ok(self.plan()?.report)
    }

    pub fn build(&self, out: &Path, approval: Option<&str>, options: &scheduler::Options) -> R<u8> {
        use scheduler::{Claims, Class};
        let signals = task::interrupts()?;
        let parent = out.parent().ok_or("Expected a new output directory")?;
        let parent = if parent.as_os_str().is_empty() {
            Path::new(".")
        } else {
            parent
        }
        .canonicalize()?;
        if parent.starts_with(self.context.canonicalize()?) || out.symlink_metadata().is_ok() {
            return Err("Choose a new output directory outside the context".into());
        }
        let destination = parent.join(out.file_name().ok_or("Expected an output name")?);
        let Some(admission) = scheduler::enter(
            &self.context,
            "image",
            options,
            || {
                let class = if approval.is_some() {
                    Class::Heavy
                } else {
                    Class::Light
                };
                let mut claims = Claims::new(class);
                claims.exclusive("output", destination.as_os_str().as_encoded_bytes());
                if let Some(socket) = &self.socket {
                    let endpoint = socket.canonicalize().unwrap_or_else(|_| socket.clone());
                    claims.exclusive("worker", endpoint.as_os_str().as_encoded_bytes());
                } else if self.worker == Some(Worker::Apple) {
                    claims.exclusive("worker", "apple");
                }
                Ok(claims)
            },
            || Ok(signals.cancelled()),
        )?
        else {
            return Ok(130);
        };
        if destination.symlink_metadata().is_ok() || parent.canonicalize()? != parent {
            return Err("Image output changed while queued".into());
        }
        let prepare = trace::enter(Phase::Prepare);
        let plan = self.plan()?;
        if let Some(reason) = plan.report["blocked"].as_str() {
            return Err(reason.to_owned().into());
        }
        if approval != plan.report["approval"].as_str() {
            return Err(
                "Missing or stale image approval. Review explain for this source and worker."
                    .into(),
            );
        }
        admission.validate(
            if plan.native {
                Class::Light
            } else {
                Class::Heavy
            },
            None,
        )?;
        let _slot = if plan.native || !admission.legacy() {
            None
        } else {
            let home = crate::state_dir()?;
            use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
            fs::DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(&home)?;
            let info = home.symlink_metadata()?;
            if !info.is_dir() || info.permissions().mode() & 0o022 != 0 {
                return Err("Expected a trusted state directory".into());
            }
            Some(
                scheduler::acquire(&home, || Ok(signals.cancelled()))?
                    .ok_or("Image build cancelled")?,
            )
        };
        let temp = tempfile::tempdir_in(parent)?;
        drop(prepare);
        let result =
            admission.scope(|| self.build_staged(&plan, &signals, temp.path(), &destination));
        let _cleanup = trace::enter(Phase::Cleanup);
        drop(temp);
        result.map(|()| 0)
    }

    fn build_staged(
        &self,
        plan: &Plan,
        signals: &task::Interrupts,
        root: &Path,
        out: &Path,
    ) -> R<()> {
        let prepare = trace::enter(Phase::Prepare);
        let staged = root.join("context");
        let layout = root.join("image");
        plan.inputs.stage(&self.context, &staged)?;
        if signals.cancelled() {
            return Err("Image build cancelled".into());
        }
        drop(prepare);
        let _execute = trace::enter(Phase::Execute);
        let expected = if plan.native {
            oci::build(
                oci::parse(&staged, &plan.inputs.files)?,
                &self.platform,
                &layout,
            )?;
            None
        } else {
            // Validate directives on the exact bytes that will leave the host.
            stages::analyze(
                &fs::read_to_string(staged.join("Dockerfile"))?,
                self.target.as_deref(),
            )?;
            let digest = buildkit::export(self, root, signals, &plan.report)?;
            let archive = root.join("image.tar");
            if archive.symlink_metadata()?.is_dir() {
                fs::rename(archive, &layout)?;
            } else {
                fs::create_dir(&layout)?;
                verify::unpack(&archive, &layout)?;
            }
            digest
        };
        let checked = verify::verify(&layout, &self.platform)?;
        if expected.is_some_and(|digest| checked["root_digest"] != digest) {
            return Err("Worker metadata does not match the exported image digest".into());
        }
        if signals.cancelled() {
            return Err("Image build cancelled".into());
        }
        let digest = checked["manifest_digest"]
            .as_str()
            .ok_or("Missing verified digest")?;
        {
            let _publish = trace::enter(Phase::Publish);
            publish(&layout, out)?;
        }
        println!("{digest}");
        Ok(())
    }
}

pub fn inspect_image(input: &Path, platform: &str) -> R<Value> {
    if input.symlink_metadata()?.is_dir() {
        return verify::verify(input, platform);
    }
    let stage = tempfile::tempdir()?;
    verify::unpack(input, stage.path())?;
    verify::verify(stage.path(), platform)
}

#[cfg(any(target_os = "linux", target_os = "macos"))]
fn publish(src: &Path, dest: &Path) -> R<()> {
    use nix::libc;
    use std::{ffi::CString, os::unix::ffi::OsStrExt};
    let src = CString::new(src.as_os_str().as_bytes())?;
    let dest = CString::new(dest.as_os_str().as_bytes())?;
    // Both names remain live throughout this call. Never replace a concurrent output.
    #[cfg(target_os = "macos")]
    let status = unsafe { libc::renamex_np(src.as_ptr(), dest.as_ptr(), libc::RENAME_EXCL) };
    #[cfg(target_os = "linux")]
    let status = unsafe {
        libc::renameat2(
            libc::AT_FDCWD,
            src.as_ptr(),
            libc::AT_FDCWD,
            dest.as_ptr(),
            libc::RENAME_NOREPLACE,
        )
    };
    if status == -1 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(())
}
