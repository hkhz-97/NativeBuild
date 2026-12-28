use super::{
    apple,
    plan::{Request, Worker},
    residue::Claim,
};
use crate::{
    task::{self, Interrupts},
    R,
};
use serde_json::{json, Value};
use std::{
    env, fs, io,
    os::unix::{
        fs::{FileTypeExt, MetadataExt},
        process::CommandExt,
    },
    path::Path,
    process::{Command, Stdio},
};

pub(super) fn run(cmd: &mut Command, signals: &Interrupts) -> R<()> {
    let code =
        task::supervise(cmd, signals, || Ok(signals.cancelled()))?.ok_or("Worker cancelled")?;
    if !code.success() {
        return Err(format!("Image worker failed ({code}). No fallback attempted.").into());
    }
    Ok(())
}

const PLUGIN: &str = "/Applications/Docker.app/Contents/Resources/cli-plugins/docker-buildx";

fn identify(path: &Path) -> Option<Value> {
    let path = path.canonicalize().ok()?;
    let meta = path.metadata().ok()?;
    Some(json!({"path":path, "device":meta.dev(), "inode":meta.ino(),
        "size":meta.len(), "mtime": [meta.mtime(),meta.mtime_nsec()],
        "ctime":[meta.ctime(),meta.ctime_nsec()]}))
}

// The Apple service is per user. Unrelated writes to HOME must not invalidate approval.
fn apple_home() -> R<Value> {
    let home = env::var_os("HOME").ok_or("Missing HOME")?;
    let home = Path::new(&home);
    if !home.is_absolute() || !home.is_dir() {
        return Err("Apple Container needs an absolute home directory".into());
    }
    let path = home.canonicalize()?;
    let meta = path.metadata()?;
    Ok(json!({"path":path, "device":meta.dev(), "inode":meta.ino()}))
}

pub(crate) fn apple_identity(root: &Path) -> R<Value> {
    let cli = crate::detect::tool("container", root)
        .and_then(|path| identify(&path))
        .ok_or("Apple Container CLI unavailable outside the image layout")?;
    Ok(json!({"cli":cli,"home":apple_home()?}))
}

// Only read local metadata during planning. Recheck after queueing and before transfer.
pub(super) fn identity(request: &Request) -> R<Value> {
    let worker = request.worker.ok_or("Worker required")?;
    let program = worker.program();
    let cli = crate::detect::tool(program, &request.context).and_then(|p| identify(&p));
    let socket = request.socket.as_deref().and_then(identify);
    let plugin = if worker == Worker::Docker {
        identify(Path::new(PLUGIN))
    } else {
        None
    };
    let mut identity = json!({"cli":cli,"socket":socket,"plugin":plugin});
    if worker == Worker::Buildkit {
        identity["local_inputs"] = json!("approval-scoped-v1");
    }
    if worker == Worker::Apple {
        identity["home"] = apple_home()?;
        identity["export_method"] = json!(apple::EXPORT_METHOD);
    }
    Ok(identity)
}

pub(super) fn export(
    request: &Request,
    root: &Path,
    signals: &Interrupts,
    report: &Value,
    claim: &Claim,
) -> R<Option<String>> {
    let approved = &report["worker_identity"];
    let worker = request.worker.ok_or("Worker required")?;
    let check = || -> R<()> {
        if &identity(request)? != approved {
            return Err("Worker changed after approval. Review explain again.".into());
        }
        Ok(())
    };
    check()?;
    if worker != Worker::Apple && approved["socket"].is_null() {
        return Err("Approved worker socket unavailable".into());
    }
    let program = approved["cli"]["path"]
        .as_str()
        .ok_or("Worker CLI unavailable outside the project")?;
    let path = "/usr/bin:/bin:/usr/sbin:/sbin";
    let client = root.join("client");
    fs::create_dir(&client)?;
    let command = || {
        let mut cmd = Command::new(program);
        cmd.current_dir(root)
            .env_clear()
            .env("PATH", path)
            .env("HOME", root)
            .env("DOCKER_CONFIG", &client)
            .stdin(Stdio::null())
            .stdout(Stdio::from(io::stderr()))
            .process_group(0);
        cmd
    };
    if worker == Worker::Apple {
        let home = approved["home"]["path"]
            .as_str()
            .ok_or("Missing approved Apple home")?;
        apple::export(request, root, signals, claim, || {
            check()?;
            let mut cmd = command();
            cmd.env("HOME", home).stdin(claim.stdin()?);
            Ok(cmd)
        })?;
        check()?;
        return Ok(None);
    }
    claim.sweep(|_| Ok(()));
    let mut cmd = command();
    cmd.stdin(claim.stdin()?);
    let socket = Path::new(
        approved["socket"]["path"]
            .as_str()
            .ok_or("Missing worker socket")?,
    );
    if !socket.metadata().is_ok_and(|m| m.file_type().is_socket()) {
        return Err("Approved worker socket unavailable".into());
    }
    let addr = format!("unix://{}", socket.display());
    if worker == Worker::Docker {
        // A shared file-sync key can reuse stale inputs when an edit preserves
        // both size and mtime. Scope Buildx's node ID to the reviewed snapshot.
        let id = report["approval"]
            .as_str()
            .ok_or("Missing worker approval")?;
        fs::create_dir(client.join("buildx"))?;
        fs::write(client.join("buildx/.buildNodeID"), &id[..16])?;
        let plugin = Path::new(PLUGIN);
        if plugin.is_file() {
            fs::create_dir(client.join("cli-plugins"))?;
            std::os::unix::fs::symlink(plugin, client.join("cli-plugins/docker-buildx"))?;
        }
        let platform = root.join("platform");
        run(
            command()
                .args([
                    "--host",
                    &addr,
                    "version",
                    "--format",
                    "{{.Server.Os}}/{{.Server.Arch}}",
                ])
                .stdout(fs::File::create_new(&platform)?),
            signals,
        )?;
        if fs::read_to_string(platform)?.trim() != request.platform {
            return Err("Docker worker does not match the requested native platform".into());
        }
        cmd.args([
            "--host",
            &addr,
            "buildx",
            "build",
            "--builder",
            "default",
            "--platform",
            &request.platform,
            "--progress",
            "plain",
            "--provenance=false",
            "--output",
            "type=oci,dest=image.tar",
            "--metadata-file",
            "metadata.json",
        ]);
        if let Some(target) = &request.target {
            cmd.args(["--target", target]);
        }
        if request.pull {
            cmd.arg("--pull");
        }
        if request.no_cache {
            cmd.arg("--no-cache");
        }
        cmd.arg("context");
    } else {
        // BuildKit can reuse old bytes when size and mtime match. Give each
        // approved snapshot its own local sources. A worker that skips the
        // policy cannot request a default context from this client.
        let approval = report["approval"]
            .as_str()
            .ok_or("Missing worker approval")?;
        let mut rules = Vec::new();
        cmd.args(["--addr", &addr, "build", "--frontend", "dockerfile.v0"]);
        for name in ["context", "dockerfile"] {
            let key = format!("nb-{name}-{}", &approval[..32]);
            cmd.arg("--local").arg(format!("{key}=context"));
            rules.push(json!({
                "action":"CONVERT",
                "selector":{"identifier":format!("local://{name}")},
                "updates":{"identifier":format!("local://{key}")}
            }));
        }
        serde_json::to_writer(
            fs::File::create_new(root.join("source-policy.json"))?,
            &json!({"rules":rules}),
        )?;
        cmd.args([
            "--source-policy-file",
            "source-policy.json",
            "--opt",
            &format!("platform={}", request.platform),
            "--output",
            "type=oci,dest=image.tar",
            "--metadata-file",
            "metadata.json",
            "--progress",
            "plain",
        ]);
        if let Some(target) = &request.target {
            cmd.args(["--opt", &format!("target={target}")]);
        }
        if request.pull {
            cmd.args(["--opt", "image-resolve-mode=pull"]);
        }
        if request.no_cache {
            cmd.arg("--no-cache");
        }
    }
    check()?;
    run(&mut cmd, signals)?;
    let metadata: Value = serde_json::from_slice(&fs::read(root.join("metadata.json"))?)?;
    Ok(Some(
        metadata["containerimage.digest"]
            .as_str()
            .ok_or("Worker did not report an image digest")?
            .to_owned(),
    ))
}
