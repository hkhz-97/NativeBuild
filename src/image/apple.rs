//! Explicit opt-in only. Apple's CLI manages its own VM and image store.
use super::{buildkit::run, plan::Request, residue::Claim};
use crate::{
    task::{self, Interrupts},
    R,
};
use std::{
    io::ErrorKind,
    path::Path,
    process::Command,
    time::{Duration, Instant},
};

pub(super) const EXPORT_METHOD: &str = "apple-tag-save-v1";

// Apple Container 1.7.1 loads OCI builds into its image store. Use its save
// command for the archive and give each build its own disposable reference.
pub(super) fn export(
    request: &Request,
    root: &Path,
    signals: &Interrupts,
    claim: &Claim,
    command: impl Fn() -> R<Command>,
) -> R<()> {
    // Give deletion its own deadline even when cancellation is pending.
    let delete = |tag: &str| -> R<()> {
        let mut delete = command()?;
        delete.args(["image", "delete", "--force", tag]);
        let deadline = Instant::now() + Duration::from_secs(10);
        let status = task::supervise(&mut delete, signals, || Ok(Instant::now() >= deadline))?
            .ok_or("timed out")?;
        if !status.success() {
            return Err(status.to_string().into());
        }
        Ok(())
    };
    claim.sweep(delete);
    let tag = &claim.tag;
    let mut build = command()?;
    build.args([
        "build",
        "--platform",
        &request.platform,
        "--progress",
        "plain",
        "--tag",
        tag,
    ]);
    if let Some(target) = &request.target {
        build.args(["--target", target]);
    }
    if request.pull {
        build.arg("--pull");
    }
    if request.no_cache {
        build.arg("--no-cache");
    }
    let result = run(build.arg("context"), signals).and_then(|()| {
        let archive = root.join("image.tar");
        match archive.symlink_metadata() {
            Err(error) if error.kind() == ErrorKind::NotFound => (),
            Err(error) => return Err(error.into()),
            Ok(_) => return Err("Unexpected Apple archive before save".into()),
        }
        run(
            command()?.args([
                "image",
                "save",
                "--platform",
                &request.platform,
                "--output",
                "image.tar",
                tag,
            ]),
            signals,
        )?;
        if !archive.symlink_metadata().is_ok_and(|m| m.is_file()) {
            return Err("Apple image save produced no regular OCI archive".into());
        }
        Ok(())
    });

    // A cancelled or failed build may already have registered its tag.
    if let Err(error) = delete(tag) {
        claim.retain();
        let reason = result.err().map(|e| format!("{e}. ")).unwrap_or_default();
        return Err(format!("{reason}Apple image cleanup failed for {tag}: {error}").into());
    }
    result
}
