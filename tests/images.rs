//! Worker contracts use temporary executables and Unix sockets. No Docker or VM required.
use serde_json::Value;
use std::fs;
use std::os::unix::{fs::PermissionsExt, net::UnixListener};
use std::path::Path;
use std::process::{Command, Output};
use std::time::{Duration, Instant};
use tempfile::tempdir;
const CLI: &str = env!("CARGO_BIN_EXE_nativebuild");

fn cli(root: &Path) -> Command {
    let mut cmd = Command::new(CLI);
    cmd.current_dir(root)
        .env("HOME", root)
        .env("NATIVEBUILD_HOME", root.join("state"))
        .env("DOCKER_CONTEXT", "unapproved")
        .env("BUILDKIT_HOST", "tcp://unapproved")
        .env("PATH", format!("{}:/bin:/usr/bin", root.display()));
    cmd
}

fn fixture(root: &Path) {
    fs::create_dir(root.join("project")).unwrap();
    fs::write(
        root.join("project/Dockerfile"),
        "FROM scratch AS build\nCOPY asset /a\nFROM scratch AS runtime\nCOPY --from=build /a /a\n",
    )
    .unwrap();
    fs::write(root.join("project/asset"), "hello").unwrap();
    fs::write(root.join("project/.env"), "discard").unwrap();
    fs::write(root.join("project/test-data.json"), "discard").unwrap();
}

fn worker(root: &Path, name: &str, body: &str) {
    let exe = root.join(name);
    let script = format!(
        r#"#!/bin/sh
set -eu
[ -z "${{DOCKER_CONTEXT-}}${{BUILDKIT_HOST-}}" ]
[ -f context/asset ]
[ ! -e context/.env ]
[ ! -e context/test-data.json ]
echo "$@" >>'{}/called'
{body}
"#,
        root.display()
    );
    fs::write(&exe, script).unwrap();
    fs::set_permissions(exe, fs::Permissions::from_mode(0o700)).unwrap();
}

fn route(root: &Path, op: &str, kind: &str) -> Command {
    let mut cmd = cli(root);
    cmd.args([op, "project", "linux/arm64"]);
    if op == "build" {
        cmd.arg("result");
    }
    cmd.args([
        "--mode",
        "auto",
        "--worker",
        kind,
        "--target",
        "runtime",
        "--pull",
        "--no-cache",
    ]);
    if kind != "apple" {
        cmd.arg("--socket").arg(root.join("worker.sock"));
    }
    cmd
}

fn json(out: Output) -> Value {
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(&out.stdout).unwrap()
}

fn approve(root: &Path, kind: &str) -> String {
    let plan = json(route(root, "explain", kind).output().unwrap());
    assert_eq!(plan["worker"], kind);
    assert_eq!(
        plan["reachable_stages"],
        serde_json::json!(["build", "runtime"])
    );
    plan["approval"].as_str().unwrap().into()
}

fn rejected(root: &Path, cmd: &mut Command, why: &str) {
    let out = cmd.output().unwrap();
    let err = String::from_utf8_lossy(&out.stderr);
    assert!(!out.status.success() && err.contains(why), "{err}");
    assert!(!root.join("result").exists());
}

fn apple_calls(root: &Path, saved: bool) -> String {
    let calls = fs::read_to_string(root.join("called")).unwrap();
    let mut lines = calls.lines();
    let tag = lines
        .next()
        .unwrap()
        .strip_prefix("build --platform linux/arm64 --progress plain --tag ")
        .unwrap()
        .strip_suffix(" --target runtime --pull --no-cache context")
        .unwrap();
    let nonce = tag.strip_prefix("localhost/nativebuild:").unwrap();
    assert_eq!(nonce.len(), 32);
    assert!(nonce
        .bytes()
        .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()));
    if saved {
        assert_eq!(
            lines.next().unwrap(),
            format!("image save --platform linux/arm64 --output image.tar {tag}")
        );
    }
    assert_eq!(lines.next().unwrap(), format!("image delete --force {tag}"));
    assert!(lines.next().is_none());
    tag.to_owned()
}

#[test]
fn no_execution_on_inspection_or_changed_approval() {
    let temp = tempdir().unwrap();
    let root = temp.path();
    fixture(root);
    let _socket = UnixListener::bind(root.join("worker.sock")).unwrap();
    worker(root, "docker", "exit 1");
    let digest = approve(root, "docker");
    rejected(
        root,
        cli(root).args(["build", "project", "linux/arm64", "result"]),
        "Line 1",
    );
    rejected(
        root,
        route(root, "build", "docker")
            .arg("--approve")
            .arg("missing"),
        "approval",
    );
    rejected(
        root,
        route(root, "build", "apple").arg("--approve").arg(&digest),
        "approval",
    );
    fs::write(root.join("project/asset"), "changed").unwrap();
    rejected(
        root,
        route(root, "build", "docker").arg("--approve").arg(&digest),
        "approval",
    );
    fs::write(
        root.join("project/Dockerfile"),
        "# syntax=external/image\nFROM scratch AS runtime\n",
    )
    .unwrap();
    rejected(root, &mut route(root, "build", "docker"), "Line 1");
    assert!(!root.join("called").exists());
}

#[test]
fn unavailable_interrupted_or_partial_exports_never_fall_back() {
    let temp = tempdir().unwrap();
    let root = temp.path();
    fixture(root);
    worker(root, "docker", "exit 1");
    let call = || {
        let mut cmd = route(root, "build", "buildkit");
        cmd.arg("--approve").arg(approve(root, "buildkit"));
        cmd
    };
    rejected(root, &mut call(), "unavailable");
    assert!(!root.join("called").exists());
    let _socket = UnixListener::bind(root.join("worker.sock")).unwrap();
    worker(root, "buildctl", "exit 7");
    rejected(root, &mut call(), "No fallback");
    worker(
        root,
        "buildctl",
        r#"echo '{"containerimage.digest":"sha256:bad"}' >metadata.json
echo partial >image.tar"#,
    );
    rejected(root, &mut call(), "archive");
    let args = fs::read_to_string(root.join("called")).unwrap();
    assert_eq!(args.lines().count(), 2);
    for flag in [
        "dockerfile.v0",
        "--opt target=runtime",
        "--opt image-resolve-mode=pull",
        "--no-cache",
    ] {
        assert!(args.contains(flag));
    }
    fs::remove_file(root.join("called")).unwrap();
    worker(
        root,
        "buildctl",
        "echo incomplete >image.tar\nexec sleep 30",
    );
    let mut process = call().spawn().unwrap();
    let deadline = Instant::now() + Duration::from_secs(5);
    while !root.join("called").exists() {
        assert!(Instant::now() < deadline);
        std::thread::sleep(Duration::from_millis(10));
    }
    use nix::sys::signal::{kill, Signal};
    kill(
        nix::unistd::Pid::from_raw(process.id() as i32),
        Signal::SIGTERM,
    )
    .unwrap();
    assert!(!process.wait().unwrap().success());
    assert!(Instant::now() < deadline);
    assert!(!root.join("result").exists());
    assert!(fs::read_dir(root).unwrap().all(|e| !e
        .unwrap()
        .file_name()
        .to_string_lossy()
        .starts_with(".tmp")));
}

fn sample_image(root: &Path) -> Output {
    fs::create_dir(root.join("scratch")).unwrap();
    fs::write(
        root.join("scratch/Dockerfile"),
        "FROM scratch\nCOPY asset /a\n",
    )
    .unwrap();
    fs::write(root.join("scratch/asset"), "hello").unwrap();
    let sample = cli(root)
        .env("NATIVEBUILD_MEASURE_SCHEDULER", "1")
        .args(["build", "scratch", "linux/arm64", "export"])
        .output()
        .unwrap();
    assert!(sample.status.success());
    let mut archive = tar::Builder::new(fs::File::create(root.join("sample.tar")).unwrap());
    archive.append_dir_all(".", root.join("export")).unwrap();
    archive.finish().unwrap();
    sample
}

#[test]
fn only_publish_verified_worker_output() {
    let temp = tempdir().unwrap();
    let root = temp.path();
    fixture(root);
    let sample = sample_image(root);
    let timing = |output: &Output| -> Value {
        let stderr = String::from_utf8_lossy(&output.stderr);
        let line = stderr
            .lines()
            .last()
            .unwrap()
            .strip_prefix("nativebuild.scheduler.v1 ")
            .unwrap();
        serde_json::from_str(line).unwrap()
    };
    let local = timing(&sample);
    assert_eq!(local["admission_ns"], 0);
    assert_eq!(local["children"], 0);
    assert!(local["execute_ns"].as_u64().unwrap() > 0);
    assert!(local["publish_ns"].as_u64().unwrap() > 0);
    let digest = String::from_utf8(sample.stdout).unwrap();
    let _socket = UnixListener::bind(root.join("worker.sock")).unwrap();
    let body = format!("cp -R '{}/export' image.tar", root.display());
    worker(
        root,
        "buildctl",
        &format!("{body}\necho '{{\"containerimage.digest\":\"sha256:bad\"}}' >metadata.json"),
    );
    rejected(
        root,
        route(root, "build", "buildkit")
            .arg("--approve")
            .arg(approve(root, "buildkit")),
        "metadata",
    );
    fs::remove_file(root.join("called")).unwrap();
    worker(
        root,
        "container",
        r#"if [ "$1" = image ] && [ "$2" = save ]; then cp "$HOME/sample.tar" image.tar; fi"#,
    );
    let out = route(root, "build", "apple")
        .env("NATIVEBUILD_MEASURE_SCHEDULER", "1")
        .arg("--approve")
        .arg(approve(root, "apple"))
        .output()
        .unwrap();
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let delegated = timing(&out);
    assert!(delegated["admission_ns"].as_u64().unwrap() > 0);
    assert_eq!(delegated["wait_ns"], 0);
    assert_eq!(delegated["children"], 3);
    assert!(delegated["cleanup_ns"].as_u64().unwrap() > 0);
    assert_eq!(String::from_utf8(out.stdout).unwrap(), digest);
    apple_calls(root, true);
    let info = json(
        cli(root)
            .args(["verify-image", "result", "linux/arm64"])
            .output()
            .unwrap(),
    );
    assert_eq!(info["manifest_digest"], digest.trim());
    assert!(!cli(root)
        .args(["verify-image", "result", "linux/amd64"])
        .status()
        .unwrap()
        .success());
}

#[test]
fn apple_rejects_stale_incomplete_and_failed_exports() {
    let temp = tempdir().unwrap();
    let root = temp.path();
    fixture(root);
    sample_image(root);
    let mut tags = std::collections::HashSet::new();
    let export = r#"cp "$HOME/sample.tar" image.tar"#;
    for (build, save, delete, error) in [
        ("exit 7", "", ":", "No fallback"),
        (export, "", ":", "before save"),
        (":", ":", ":", "no regular OCI archive"),
        (":", "echo partial >image.tar", ":", "archive"),
        (
            ":",
            r#"cp "$HOME/sample.tar" image.tar; exit 7"#,
            ":",
            "No fallback",
        ),
        (":", export, "exit 7", "cleanup"),
    ] {
        worker(
            root,
            "container",
            &format!(
                r#"case "$1 $2" in
    "build --platform") {build} ;;
    "image save") {save} ;;
    "image delete") {delete} ;;
    *) exit 99 ;;
esac"#
            ),
        );
        rejected(
            root,
            route(root, "build", "apple")
                .arg("--approve")
                .arg(approve(root, "apple")),
            error,
        );
        assert!(tags.insert(apple_calls(root, !save.is_empty())));
        fs::remove_file(root.join("called")).unwrap();
    }
}

#[test]
fn apple_never_runs_a_replaced_cli_for_save_or_cleanup() {
    let temp = tempdir().unwrap();
    let root = temp.path();
    fixture(root);
    worker(
        root,
        "container",
        r#"cp "$0" "$HOME/replacement"
mv "$HOME/replacement" "$0""#,
    );
    rejected(
        root,
        route(root, "build", "apple")
            .arg("--approve")
            .arg(approve(root, "apple")),
        "Worker changed",
    );
    let calls = fs::read_to_string(root.join("called")).unwrap();
    assert_eq!(calls.lines().count(), 1);
    assert!(calls.starts_with("build "));
}

#[test]
fn apple_cancellation_still_deletes_its_tag() {
    use nix::sys::signal::{kill, Signal};
    for phase in ["build", "save"] {
        let dir = tempdir().unwrap();
        let root = dir.path();
        fixture(root);
        worker(
            root,
            "container",
            &format!(
                r#"if [ "$1" = {phase} ] || [ "$2" = {phase} ]; then
    touch "$HOME/waiting"
    exec sleep 30
fi"#
            ),
        );
        let mut job = route(root, "build", "apple")
            .arg("--approve")
            .arg(approve(root, "apple"))
            .spawn()
            .unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        while !root.join("waiting").exists() {
            assert!(job.try_wait().unwrap().is_none() && Instant::now() < deadline);
            std::thread::sleep(Duration::from_millis(10));
        }
        kill(nix::unistd::Pid::from_raw(job.id() as i32), Signal::SIGTERM).unwrap();
        assert!(!job.wait().unwrap().success());
        assert!(Instant::now() < deadline);
        assert!(!root.join("result").exists());
        apple_calls(root, phase == "save");
    }
}

#[test]
fn replacing_the_worker_endpoint_invalidates_the_approval() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    fixture(root);
    let path = root.join("worker.sock");
    let _old = UnixListener::bind(&path).unwrap();
    worker(root, "buildctl", "exit 1");
    let old = approve(root, "buildkit");
    fs::remove_file(&path).unwrap();
    let _new = UnixListener::bind(&path).unwrap();
    rejected(
        root,
        route(root, "build", "buildkit").arg("--approve").arg(old),
        "approval",
    );
    assert!(!root.join("called").exists());
    let mut cmd = route(root, "explain", "buildkit");
    let project = root.join("project");
    worker(&project, "buildctl", "exit 1");
    cmd.env("PATH", &project);
    let plan = json(cmd.output().unwrap());
    assert!(plan["worker_identity"]["cli"].is_null());
}

#[test]
fn unreferenced_layout_entries_block_publication() {
    let temp = tempdir().unwrap();
    let root = temp.path();
    fixture(root);
    fs::create_dir(root.join("scratch")).unwrap();
    fs::write(
        root.join("scratch/Dockerfile"),
        "FROM scratch\nCOPY asset /a\n",
    )
    .unwrap();
    fs::write(root.join("scratch/asset"), "test").unwrap();
    assert!(cli(root)
        .args(["build", "scratch", "linux/arm64", "export"])
        .output()
        .unwrap()
        .status
        .success());
    std::os::unix::fs::symlink("/tmp", root.join("export/stray")).unwrap();
    rejected(
        root,
        cli(root).args(["verify-image", "export", "linux/arm64"]),
        "Unexpected",
    );
}

#[test]
fn ambiguous_or_unapproved_routes_never_publish() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    fixture(root);
    let command = |platform: &str| {
        let mut cmd = cli(root);
        cmd.args(["build", "project", platform, "result"]);
        cmd
    };
    rejected(
        root,
        command("linux/arm64").args(["--mode", "auto"]),
        "Select a trusted worker",
    );
    rejected(
        root,
        command("linux/amd64").args(["--mode", "auto", "--worker", "apple"]),
        "linux/arm64",
    );
    rejected(
        root,
        command("linux/arm64").args([
            "--mode", "auto", "--worker", "docker", "--socket", "relative",
        ]),
        "absolute Unix socket",
    );
    fs::write(
        root.join("project/Dockerfile"),
        "FROM scratch\nCOPY asset /a\nCOPY asset /a/path\n",
    )
    .unwrap();
    rejected(root, &mut command("linux/arm64"), "Line 3");
    fs::write(
        root.join("project/Dockerfile"),
        "FROM scratch\nCOPY .env /a\n",
    )
    .unwrap();
    rejected(root, &mut command("linux/arm64"), "Line 2");
}

#[test]
fn native_platform_checked_before_buildx() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    fixture(root);
    let _socket = UnixListener::bind(root.join("worker.sock")).unwrap();
    worker(root, "docker", "echo linux/amd64");
    rejected(
        root,
        route(root, "build", "docker")
            .arg("--approve")
            .arg(approve(root, "docker")),
        "native platform",
    );
    let calls = fs::read_to_string(root.join("called")).unwrap();
    assert!(calls.contains(" version "));
    assert!(!calls.contains(" buildx "));
}

#[test]
fn delegated_and_native_images_cannot_claim_the_same_destination() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    fixture(root);
    fs::create_dir(root.join("state")).unwrap();
    fs::write(
        root.join("state/config.json"),
        r#"{"scheduler":{"enabled":true,"max_heavy":2}}"#,
    )
    .unwrap();
    fs::create_dir(root.join("scratch")).unwrap();
    fs::write(
        root.join("scratch/Dockerfile"),
        "FROM scratch\nCOPY asset /a\n",
    )
    .unwrap();
    fs::write(root.join("scratch/asset"), "test").unwrap();
    let _socket = UnixListener::bind(root.join("worker.sock")).unwrap();
    worker(
        root,
        "buildctl",
        &format!(
            "for i in $(seq 1 200); do [ -f '{}' ] && break; sleep .05; done\nexit 7",
            root.join("release").display()
        ),
    );
    let mut delegated = route(root, "build", "buildkit")
        .arg("--approve")
        .arg(approve(root, "buildkit"))
        .spawn()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(8);
    while !root.join("called").exists() {
        assert!(Instant::now() < deadline);
        std::thread::sleep(Duration::from_millis(5));
    }
    let mut native = cli(root)
        .args(["build", "scratch", "linux/arm64", "./result"])
        .spawn()
        .unwrap();
    loop {
        let queue = json(cli(root).args(["queue", "--json"]).output().unwrap());
        if queue["requests"][1]["status"] == "queued" {
            assert_eq!(queue["requests"][1]["reason"], "resource_conflict");
            break;
        }
        assert!(Instant::now() < deadline);
        std::thread::sleep(Duration::from_millis(5));
    }
    assert!(!root.join("result").exists());
    fs::write(root.join("release"), "").unwrap();
    assert!(!delegated.wait().unwrap().success());
    assert!(native.wait().unwrap().success());
    assert!(root.join("result/index.json").is_file());
    assert_eq!(
        json(cli(root).args(["queue", "--json"]).output().unwrap())["requests"],
        serde_json::json!([])
    );
}

#[test]
fn offline_inventory_review_binds_the_project_tool_and_configuration() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    fixture(root);
    let provider = root.join("container");
    fs::write(&provider, "#!/bin/sh\ntouch called\n").unwrap();
    fs::set_permissions(&provider, fs::Permissions::from_mode(0o700)).unwrap();
    let inspect = || {
        let mut cmd = cli(root);
        cmd.args(["inspect", "project", "--containers", "--worker", "apple"]);
        cmd
    };
    let report = json(inspect().output().unwrap());
    assert_eq!(report["offline"], true);
    assert_eq!(report["worker"]["found"], true);
    assert!(report.get("approval").is_none());
    let review = report["plan_digest"].as_str().unwrap();
    let recheck = || inspect().args(["--check-plan", review]).output().unwrap();
    assert!(recheck().status.success());
    assert!(!inspect()
        .args(["--worker", "buildkit"])
        .output()
        .unwrap()
        .status
        .success());
    let changed = root.join("project/compose.yaml");
    fs::write(&changed, "services:\n  app:\n    image: ${TOKEN}\n").unwrap();
    let stale = recheck();
    assert!(!stale.status.success() && stale.stdout.is_empty());
    assert!(!String::from_utf8_lossy(&stale.stderr).contains("TOKEN"));
    fs::remove_file(changed).unwrap();
    assert!(recheck().status.success());
    let timestamp = fs::metadata(&provider).unwrap().modified().unwrap();
    fs::write(&provider, "#!/bin/sh\ntouch edited\n").unwrap();
    fs::File::open(&provider)
        .unwrap()
        .set_modified(timestamp)
        .unwrap();
    assert!(!recheck().status.success());
    assert!(!root.join("called").exists() && !root.join("edited").exists());
    assert!(!root.join("state").exists());
    assert!(!cli(root)
        .args(["inspect", "project", "--check-plan", review])
        .output()
        .unwrap()
        .status
        .success());
}

#[test]
fn apple_approval_binds_user_home_without_binding_unrelated_writes() {
    use sha2::{Digest, Sha256};
    let dir = tempdir().unwrap();
    let root = dir.path();
    fixture(root);
    worker(root, "container", "exit 1");
    let digest = approve(root, "apple");
    let mut old = json(route(root, "explain", "apple").output().unwrap());
    let identity = old["worker_identity"].as_object_mut().unwrap();
    assert_eq!(
        identity.remove("export_method").unwrap(),
        "apple-tag-save-v1"
    );
    old["approval"] = Value::Null;
    let old_digest = format!("{:x}", Sha256::digest(serde_json::to_vec(&old).unwrap()));
    rejected(
        root,
        route(root, "build", "apple")
            .arg("--approve")
            .arg(old_digest),
        "approval",
    );
    let other = root.join("other");
    fs::create_dir(&other).unwrap();
    assert_eq!(approve(root, "apple"), digest);
    rejected(
        root,
        route(root, "build", "apple")
            .env("HOME", other)
            .arg("--approve")
            .arg(digest),
        "approval",
    );
    assert!(!root.join("called").exists());
}

#[test]
fn buildkit_scopes_both_local_inputs_to_the_approved_snapshot() {
    let temp = tempdir().unwrap();
    let root = temp.path();
    fixture(root);
    let _socket = UnixListener::bind(root.join("worker.sock")).unwrap();
    worker(
        root,
        "buildctl",
        &format!("cp source-policy.json '{}/policy'\nexit 7", root.display()),
    );
    let build = || {
        let approval = approve(root, "buildkit");
        rejected(
            root,
            route(root, "build", "buildkit")
                .arg("--approve")
                .arg(&approval),
            "No fallback",
        );
        let calls = fs::read_to_string(root.join("called")).unwrap();
        let command = calls.lines().last().unwrap();
        assert!(command.contains("--source-policy-file source-policy.json "));
        assert!(!command.contains("--local context="));
        assert!(!command.contains("--local dockerfile="));
        let policy: Value =
            serde_json::from_slice(&fs::read(root.join("policy")).unwrap()).unwrap();
        let mut rules = vec![];
        for local in ["context", "dockerfile"] {
            let key = format!("nb-{local}-{}", &approval[..32]);
            assert!(
                command.contains(&format!("--local {key}=context ")),
                "{command}"
            );
            rules.push(serde_json::json!({"action":"CONVERT",
                "selector":{"identifier":format!("local://{local}")},
                "updates":{"identifier":format!("local://{key}")}}));
        }
        assert_eq!(policy, serde_json::json!({"rules":rules}));
        approval
    };
    let first = build();
    assert_eq!(build(), first);
    let asset = root.join("project/asset");
    let modified = asset.metadata().unwrap().modified().unwrap();
    fs::write(&asset, "world").unwrap();
    fs::File::open(&asset)
        .unwrap()
        .set_modified(modified)
        .unwrap();
    assert_ne!(build(), first);
}

#[test]
fn same_length_worker_and_input_edits_require_fresh_approval() {
    let dir = tempdir().unwrap();
    let root = dir.path();
    fixture(root);
    let _socket = UnixListener::bind(root.join("worker.sock")).unwrap();
    for (provider, binary) in [("apple", "container"), ("buildkit", "buildctl")] {
        worker(root, binary, "exit 1");
        for (path, replacement) in [
            (root.join(binary), "exit 2"),
            (root.join("project/asset"), "world"),
        ] {
            let old = approve(root, provider);
            let modified = path.metadata().unwrap().modified().unwrap();
            if path.ends_with("asset") {
                fs::write(&path, replacement).unwrap();
            } else {
                worker(root, binary, replacement);
            }
            fs::File::open(&path)
                .unwrap()
                .set_modified(modified)
                .unwrap();
            rejected(
                root,
                route(root, "build", provider).arg("--approve").arg(old),
                "approval",
            );
        }
        fs::write(root.join("project/asset"), "hello").unwrap();
    }
    assert!(!root.join("called").exists());
}
