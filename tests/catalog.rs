use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::process::{Command, Output, Stdio};
use tempfile::tempdir;

fn cli(home: &Path) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
    command
        .env_clear()
        .env("HOME", home)
        .env("NATIVEBUILD_HOME", home.join("state"))
        .env("PATH", "/usr/bin:/bin")
        .current_dir(home)
        .stdin(Stdio::null());
    command
}

fn success(output: &Output) -> Value {
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).unwrap()
}

fn record<'a>(catalog: &'a Value, path: &[&str]) -> &'a Value {
    let path = json!(path);
    catalog["commands"]
        .as_array()
        .unwrap()
        .iter()
        .find(|row| row["path"] == path)
        .unwrap_or_else(|| panic!("missing catalog entry for {path}"))
}

fn argument<'a>(command: &'a Value, id: &str) -> &'a Value {
    command["arguments"]
        .as_array()
        .unwrap()
        .iter()
        .find(|arg| arg["id"] == id)
        .unwrap_or_else(|| panic!("missing {id} on {}", command["path"]))
}

#[test]
fn capabilities_describe_the_installed_parser() {
    let home = tempdir().unwrap();
    let output = cli(home.path())
        .args(["capabilities", "--json"])
        .output()
        .unwrap();
    let catalog = success(&output);
    assert_eq!(catalog["schema_version"], 1);
    assert_eq!(catalog["binary_version"], env!("CARGO_PKG_VERSION"));
    let fingerprint = catalog["fingerprint"].as_str().unwrap();
    assert_eq!(fingerprint.len(), 64);
    assert!(fingerprint
        .bytes()
        .all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f')));
    let mut body = catalog.clone();
    body.as_object_mut().unwrap().remove("fingerprint");
    let digest = Sha256::digest(serde_json::to_vec(&body).unwrap());
    assert_eq!(fingerprint, format!("{digest:x}"));
    assert_eq!(
        record(&catalog, &["stop"])["ranges"]["run_id"],
        json!([i64::MIN.to_string(), i64::MAX.to_string()])
    );
    record(&catalog, &[]);
    let balance = record(&catalog, &["scheduler", "rebalance"]);
    assert!(!balance["effects"].as_array().unwrap().is_empty());
    let index = record(&catalog, &["index"]);
    assert_eq!(argument(index, "project")["defaults"], json!(["."]));
    assert_eq!(argument(index, "changed")["long"], "--changed");
    assert_eq!(argument(index, "changed")["repeatable"], true);
    let session = record(&catalog, &["test-session"]);
    assert_eq!(argument(session, "file")["requires"], json!(["isolated"]));
    assert_eq!(argument(session, "file")["repeatable"], true);
    assert_eq!(
        session["session_modes"]["isolated-files"],
        json!(["isolated", "file"])
    );
    assert!(session["task_families"]
        .as_array()
        .unwrap()
        .contains(&json!("test-files")));
    let build = record(&catalog, &["build"]);
    assert_eq!(
        argument(build, "approve")["required_unless"],
        json!(["platform"])
    );
    let run = record(&catalog, &["run"]);
    assert_eq!(argument(run, "project")["required"], true);
    assert!(argument(run, "project")["long"].is_null());
    assert_eq!(argument(run, "approve")["required"], true);
    assert_eq!(argument(run, "changed")["conflicts"], json!(["file"]));
    assert!(argument(run, "file")["conflicts"]
        .as_array()
        .unwrap()
        .contains(&json!("changed")));
    let config = record(&catalog, &["scheduler", "config"]);
    assert_eq!(
        argument(config, "priority")["allowed_values"],
        json!(["background", "low", "normal", "high"])
    );
    let session = record(&catalog, &["verify-session"]);
    assert!(!session["rules"].as_array().unwrap().is_empty());
}

#[test]
fn discovery_is_stable_without_project_access_state_or_tool_probes() {
    let home = tempdir().unwrap();
    let root = home.path();
    let args = ["capabilities", "--json"];
    let first = cli(root).args(args).output().unwrap();
    success(&first);
    assert_eq!(fs::read_dir(root).unwrap().count(), 0);

    let probes = root.join("probes");
    fs::create_dir(&probes).unwrap();
    for tool in [
        "node",
        "npm",
        "git",
        "tsc",
        "postgres",
        "docker",
        "container",
    ] {
        let path = probes.join(tool);
        fs::write(&path, "#!/bin/sh\n: > \"$HOME/probed\"\nexit 1\n").unwrap();
        fs::set_permissions(path, fs::Permissions::from_mode(0o700)).unwrap();
    }
    let project = root.join("untrusted");
    fs::create_dir(&project).unwrap();
    fs::write(project.join("package.json"), "invalid manifest").unwrap();
    fs::write(project.join("nativebuild.json"), "invalid settings").unwrap();
    let second = cli(root)
        .current_dir(&project)
        .env("PATH", probes)
        .args(args)
        .output()
        .unwrap();
    success(&second);
    assert_eq!(first.stdout, second.stdout);
    assert!(first.stderr.is_empty() && second.stderr.is_empty());
    assert!(!root.join("probed").exists());
    assert!(!root.join("state").exists());
    assert_eq!(fs::read_dir(&project).unwrap().count(), 2);
}

#[test]
fn capabilities_requires_json_and_does_not_accept_a_project() {
    let home = tempdir().unwrap();
    for args in [vec!["capabilities"], vec!["capabilities", "--json", "."]] {
        let output = cli(home.path()).args(args).output().unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
    }
    assert_eq!(fs::read_dir(home.path()).unwrap().count(), 0);
}

fn copy_sources(src: &Path, dst: &Path) {
    fs::create_dir(dst).unwrap();
    for item in fs::read_dir(src).unwrap() {
        let item = item.unwrap();
        let name = item.file_name();
        if matches!(
            name.to_str(),
            Some("node_modules" | ".next" | ".nativebuild" | ".git")
        ) {
            continue;
        }
        let kind = item.file_type().unwrap();
        if kind.is_dir() {
            copy_sources(&item.path(), &dst.join(name));
        } else if kind.is_file() {
            fs::copy(item.path(), dst.join(name)).unwrap();
        }
    }
}

#[test]
fn inspection_decides_eligibility_even_when_index_suggests_tests() {
    let home = tempdir().unwrap();
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("fixtures");
    let root = home.path();
    for (name, available, absent) in [
        ("sqlite-web", "journey", "fast"),
        ("postgres-suite", "fast", "journey"),
    ] {
        copy_sources(&fixtures.join(name), &root.join(name));
        let plan = success(&cli(root).args(["inspect", name]).output().unwrap());
        let tasks = plan["tasks"].as_object().unwrap();
        assert!(tasks.contains_key(available));
        assert!(!tasks.contains_key(absent));
    }
    copy_sources(&fixtures.join("quick-app"), &root.join("quick-app"));
    let suggestion = success(
        &cli(root)
            .args(["index", "quick-app", "--changed", "src/cart.mjs"])
            .output()
            .unwrap(),
    );
    assert_eq!(suggestion["advisory"], true);
    assert!(suggestion["tests"]
        .as_array()
        .unwrap()
        .contains(&json!("test/cart.test.mjs")));
    let plan = success(&cli(root).args(["inspect", "quick-app"]).output().unwrap());
    assert!(plan["tasks"].as_object().unwrap().is_empty());
    assert!(plan["next_unavailable"]
        .as_str()
        .unwrap()
        .contains("local npm installation"));
}
