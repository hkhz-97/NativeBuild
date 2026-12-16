//! Explicit opt-in only. Apple's CLI manages its own VM and image store.
use super::plan::Request;
use std::process::Command;

pub(super) fn configure(cmd: &mut Command, request: &Request) {
    cmd.args([
        "build",
        "--platform",
        &request.platform,
        "--progress",
        "plain",
        "--output",
        "type=oci,dest=image.tar",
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
}
