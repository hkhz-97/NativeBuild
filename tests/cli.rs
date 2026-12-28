use serde_json::{json, Value};
use std::fs;
use std::path::Path;
use std::process::{Command, Output};
use tempfile::tempdir;

fn cli(state: &Path) -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
    cmd.env("NATIVEBUILD_HOME", state)
        .env("FAKE_SECRET", "sensitive-test-value");
    cmd
}
fn success(out: Output) -> Value {
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(&out.stdout).unwrap()
}
fn inspect(root: &Path, state: &Path) -> Value {
    success(cli(state).arg("inspect").arg(root).output().unwrap())
}
fn write_package(root: &Path, script: &str) {
    fs::write(
        root.join("package.json"),
        json!({"scripts":{"test":script,"deploy":"node task.js","check":"node --check task.js"}})
            .to_string(),
    )
    .unwrap();
}

#[test]
fn inspect_writes_a_complete_pretty_report_across_buffer_boundaries() {
    let root = tempdir().unwrap();
    let state = tempdir().unwrap();
    let mut scripts = json!({});
    for i in 0..512 {
        scripts[format!("package-script-{i}")] = json!("node script.js");
    }
    fs::write(
        root.path().join("package.json"),
        json!({"scripts": scripts}).to_string(),
    )
    .unwrap();
    let output = cli(state.path())
        .arg("inspect")
        .arg(root.path())
        .output()
        .unwrap();
    assert!(output.status.success());
    assert!(output.stdout.len() > 8192);
    let report: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(report["scripts"].as_array().unwrap().len(), 512);
    assert_eq!(output.stdout, format!("{report:#}\n").as_bytes());
}

#[test]
fn approval_is_bound_to_source_task_and_project() {
    let a = tempdir().unwrap();
    let b = tempdir().unwrap();
    let state = tempdir().unwrap();
    let marker = state.path().join("marker");
    for root in [a.path(), b.path()] {
        write_package(root, "node task.js");
        fs::write(
            root.join("task.js"),
            format!("require('fs').writeFileSync({:?},'ran')", marker),
        )
        .unwrap();
    }
    let report = inspect(a.path(), state.path());
    let token = report["tasks"]["test"]["approval"].as_str().unwrap();
    assert!(report["tasks"].get("deploy").is_none());
    for (root, name, args) in [
        (a.path(), "test", vec![]),
        (a.path(), "check", vec!["--approve", token]),
        (b.path(), "test", vec!["--approve", token]),
        (a.path(), "deploy", vec!["--approve", token]),
    ] {
        assert!(!cli(state.path())
            .arg("run")
            .arg(root)
            .arg(name)
            .args(args)
            .output()
            .unwrap()
            .status
            .success());
    }
    fs::write(a.path().join("package-lock.json"), "{}").unwrap();
    assert!(!cli(state.path())
        .arg("run")
        .arg(a.path())
        .args(["test", "--approve", token])
        .output()
        .unwrap()
        .status
        .success());
    assert!(!marker.exists());
    assert_eq!(fs::read_dir(state.path()).unwrap().count(), 0);
}

#[test]
fn run_reports_a_failure_without_persisting_output() {
    let dir = tempdir().unwrap();
    let state = tempdir().unwrap();
    let root = dir.path();
    write_package(root, "node task.js");
    fs::write(root.join("task.js"),"if (process.env.FAKE_SECRET) process.exit(44); require('fs').writeFileSync('marker','ok'); console.log('sensitive-test-value'); process.exit(7)").unwrap();
    let report = inspect(root, state.path());
    let token = report["tasks"]["test"]["approval"].as_str().unwrap();
    let out = cli(state.path())
        .arg("run")
        .arg(root)
        .args(["test", "--approve", token])
        .output()
        .unwrap();
    assert_eq!(
        out.status.code(),
        Some(7),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let events: Vec<Value> = String::from_utf8(out.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(events.len(), 2);
    assert_eq!(events[0]["status"], "running");
    assert_eq!(events[1]["status"], "failed");
    assert_eq!(events[1]["checks"]["full"], "pending");
    assert!(String::from_utf8_lossy(&out.stderr).contains("sensitive-test-value"));
    assert!(!root.join("marker").exists());
    let saved = success(cli(state.path()).arg("history").arg(root).output().unwrap());
    assert_eq!(saved[0], events[1]);
    let bytes = fs::read(state.path().join("timeline.sqlite3")).unwrap();
    assert!(!String::from_utf8_lossy(&bytes).contains("sensitive-test-value"));
}

#[test]
fn doctor_and_inspect_never_run_a_project_tool() {
    use std::os::unix::fs::PermissionsExt;
    let root = tempdir().unwrap();
    let state = tempdir().unwrap();
    let marker = state.path().join("marker");
    write_package(root.path(), "node task.js");
    fs::write(root.path().join(".node-version"), "999.0.0").unwrap();
    let fake = root.path().join("node");
    fs::write(&fake, format!("#!/bin/sh\ntouch {:?}\n", marker)).unwrap();
    fs::set_permissions(&fake, fs::Permissions::from_mode(0o755)).unwrap();
    let doctor = success(
        cli(state.path())
            .arg("doctor")
            .arg(root.path())
            .env("PATH", root.path())
            .output()
            .unwrap(),
    );
    assert_eq!(doctor["ok"], false);
    assert_eq!(doctor["tools"][0]["status"], "missing");
    let other = success(
        cli(state.path())
            .arg("doctor")
            .arg(root.path())
            .output()
            .unwrap(),
    );
    assert_eq!(other["tools"][0]["status"], "mismatch");
    assert_eq!(
        inspect(root.path(), state.path())["pins"]["node"],
        "999.0.0"
    );
    assert!(!marker.exists());
}

#[test]
fn bench_is_aggregate_only_and_refuses_executable_scripts() {
    let dir = tempdir().unwrap();
    let state = tempdir().unwrap();
    let root = dir.path();
    write_package(root, "node task.js");
    let marker = state.path().join("marker");
    fs::write(
        root.join("task.js"),
        format!("require('fs').writeFileSync({:?},'ran')", marker),
    )
    .unwrap();
    let report = inspect(root, state.path());
    for name in ["test", "check"] {
        let token = report["tasks"][name]["approval"].as_str().unwrap();
        let out = cli(state.path())
            .arg("bench")
            .arg(root)
            .args([name, "--approve", token, "--runs", "2"])
            .output()
            .unwrap();
        if name == "test" {
            assert!(!out.status.success());
        } else {
            let result = success(out);
            assert_eq!(result["runs"], 2);
            assert!(result["total"]["median_ms"].is_number());
            assert_eq!(result.as_object().unwrap().len(), 3);
        }
    }
    assert_eq!(fs::read_dir(state.path()).unwrap().count(), 0);
}

#[test]
fn stop_releases_child_port_without_stopping_another_project() {
    use std::{
        io::{BufRead, BufReader},
        net::TcpListener,
        process::Stdio,
        time::Instant,
    };
    let project = tempdir().unwrap();
    let state = tempdir().unwrap();
    let root = project.path();
    write_package(root, "node task.js");
    fs::write(
        root.join("task.js"),
        r#"
const {spawn}=require('node:child_process');
spawn(process.execPath,['child.js'],{stdio:'inherit'});
"#,
    )
    .unwrap();
    fs::write(
        root.join("child.js"),
        r#"
process.on('SIGTERM', () => {});
const server = require('node:net').createServer();
server.listen(0, '127.0.0.1', () => console.log(server.address().port));
setTimeout(() => process.exit(1), 8000);
"#,
    )
    .unwrap();
    let foreign = TcpListener::bind("127.0.0.1:0").unwrap();
    let report = inspect(root, state.path());
    let token = report["tasks"]["test"]["approval"].as_str().unwrap();
    let mut child = cli(state.path())
        .env("NATIVEBUILD_MEASURE_SCHEDULER", "1")
        .arg("run")
        .arg(root)
        .args(["test", "--approve", token])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut lines = BufReader::new(child.stdout.take().unwrap()).lines();
    let started: Value = serde_json::from_str(&lines.next().unwrap().unwrap()).unwrap();
    let id = started["run_id"].to_string();
    let mut stderr = BufReader::new(child.stderr.take().unwrap()).lines();
    let port = stderr.next().unwrap().unwrap().parse::<u16>().unwrap();
    assert!(TcpListener::bind(("127.0.0.1", port)).is_err());
    let start = Instant::now();
    let response = success(cli(state.path()).args(["stop", &id]).output().unwrap());
    assert_eq!(response["stop_requested"], true);
    assert!(start.elapsed().as_secs_f64() < 2.);
    let exit = child.wait().unwrap();
    if exit.code() != Some(130) {
        let output = stderr.map(Result::unwrap).collect::<Vec<_>>();
        panic!("Expected exit 130 after cancellation, got {exit}: {output:?}");
    }
    let timing = stderr
        .map(Result::unwrap)
        .find_map(|line| {
            line.strip_prefix("nativebuild.scheduler.v1 ")
                .map(str::to_owned)
        })
        .expect("missing cancellation timing");
    let timing: Value = serde_json::from_str(&timing).unwrap();
    assert!(timing["cleanup_ns"].as_u64().unwrap() >= 300_000_000);
    let end: Value = serde_json::from_str(&lines.next().unwrap().unwrap()).unwrap();
    assert_eq!(end["status"], "cancelled");
    assert_eq!(end["run_id"], started["run_id"]);
    assert!(TcpListener::bind(("127.0.0.1", port)).is_ok());
    assert!(TcpListener::bind(foreign.local_addr().unwrap()).is_err());
}
