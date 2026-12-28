use serde_json::Value;
use std::fs;
use std::io::{BufRead, BufReader};
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

fn cli(state: &Path) -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
    cmd.env("NATIVEBUILD_HOME", state)
        .env("TMPDIR", state)
        .env_remove("NATIVEBUILD_MEASURE_SCHEDULER");
    cmd
}

fn trace(stderr: &[u8]) -> Value {
    let text = std::str::from_utf8(stderr).unwrap();
    let mut reports = text
        .lines()
        .filter_map(|line| line.strip_prefix("nativebuild.scheduler.v1 "));
    let report: Value =
        serde_json::from_str(reports.next().expect("missing scheduler timing")).unwrap();
    assert!(reports.next().is_none());
    let sum: u64 = [
        "prepare",
        "admission",
        "wait",
        "execute",
        "publish",
        "cleanup",
        "other",
    ]
    .iter()
    .map(|name| report[format!("{name}_ns")].as_u64().unwrap())
    .sum();
    assert_eq!(report["total_ns"], sum);
    report
}

fn snapshots(state: &Path) -> usize {
    fs::read_dir(state)
        .unwrap()
        .filter(|entry| {
            entry
                .as_ref()
                .unwrap()
                .file_name()
                .to_string_lossy()
                .starts_with(".nativebuild-snapshot-")
        })
        .count()
}

#[test]
fn queued_build_can_be_inspected_cancelled_and_handed_off() {
    let tmp = tempfile::tempdir().unwrap();
    let state = tmp.path();
    let root = state.join("project");
    fs::create_dir(&root).unwrap();
    fs::write(
        root.join("package.json"),
        r#"{"scripts":{"build":"node build.mjs"}}"#,
    )
    .unwrap();
    fs::write(
        root.join("build.mjs"),
        r#"import fs from 'node:fs';
fs.mkdirSync("dist"); fs.writeFileSync("dist/index.html","built");"#,
    )
    .unwrap();
    let inspect = cli(state).arg("inspect").arg(&root).output().unwrap();
    assert!(inspect.status.success());
    assert!(!String::from_utf8_lossy(&inspect.stderr).contains("nativebuild.scheduler"));
    let plan: Value = serde_json::from_slice(&inspect.stdout).unwrap();
    let token = plan["tasks"]["build"]["approval"].as_str().unwrap();

    for cancel in [true, false] {
        let lock = fs::File::create(state.join("heavy.lock")).unwrap();
        lock.lock().unwrap();
        let mut job = cli(state)
            .env("NATIVEBUILD_MEASURE_SCHEDULER", "1")
            .arg("build")
            .arg(&root)
            .args(["--approve", token])
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let mut lines = BufReader::new(job.stdout.take().unwrap()).lines();
        let first: Value = serde_json::from_str(&lines.next().unwrap().unwrap()).unwrap();
        let id = first["run_id"].as_i64().unwrap();
        assert_eq!(first["status"], "running");
        assert_eq!(snapshots(state), 1);
        let history = cli(state).arg("history").arg(&root).output().unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&history.stdout).unwrap()[0],
            first
        );
        std::thread::sleep(Duration::from_millis(100));
        assert!(job.try_wait().unwrap().is_none());
        assert!(!state.join("builds").exists());
        if cancel {
            let stop = cli(state).arg("stop").arg(id.to_string()).output().unwrap();
            assert!(stop.status.success());
            let deadline = Instant::now() + Duration::from_secs(5);
            while job.try_wait().unwrap().is_none() {
                assert!(
                    Instant::now() < deadline,
                    "stop did not cancel the queued job"
                );
                std::thread::sleep(Duration::from_millis(10));
            }
        }
        drop(lock);
        let output = job.wait_with_output().unwrap();
        let last: Value = serde_json::from_str(&lines.next().unwrap().unwrap()).unwrap();
        assert!(lines.next().is_none());
        assert_eq!(last["run_id"], id);
        let metrics = trace(&output.stderr);
        assert!(metrics["prepare_ns"].as_u64().unwrap() > 0);
        assert!(metrics["admission_ns"].as_u64().unwrap() > 0);
        assert!(metrics["wait_ns"].as_u64().unwrap() > 0);
        assert!(metrics["cleanup_ns"].as_u64().unwrap() > 0);
        assert_eq!(snapshots(state), 0);
        if cancel {
            assert_eq!(output.status.code(), Some(130));
            assert_eq!(last["status"], "cancelled");
            assert_eq!(metrics["children"], 0);
            assert_eq!(metrics["execute_ns"], 0);
            assert_eq!(metrics["publish_ns"], 0);
            assert!(!state.join("builds").exists());
        } else {
            assert!(output.status.success());
            assert_eq!(last["status"], "passed");
            assert_eq!(metrics["children"], 1);
            assert!(metrics["execute_ns"].as_u64().unwrap() > 0);
            assert!(metrics["publish_ns"].as_u64().unwrap() > 0);
            let dir = state.join(last["artifact"].as_str().unwrap());
            assert_eq!(fs::read_to_string(dir.join("index.html")).unwrap(), "built");
        }
        let history = cli(state).arg("history").arg(&root).output().unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&history.stdout).unwrap()[0],
            last
        );
    }
}

#[test]
fn failed_tasks_keep_their_exit_code_and_timing() {
    let root = tempfile::tempdir().unwrap();
    let state = tempfile::tempdir().unwrap();
    fs::write(
        root.path().join("package.json"),
        r#"{"scripts":{"test":"node test.js"}}"#,
    )
    .unwrap();
    fs::write(
        root.path().join("test.js"),
        "require('node:fs').writeSync(2,'unterminated'); process.exit(7)",
    )
    .unwrap();
    let inspect = cli(state.path())
        .arg("inspect")
        .arg(root.path())
        .output()
        .unwrap();
    let plan: Value = serde_json::from_slice(&inspect.stdout).unwrap();
    let token = plan["tasks"]["test"]["approval"].as_str().unwrap();
    let out = cli(state.path())
        .env("NATIVEBUILD_MEASURE_SCHEDULER", "1")
        .arg("run")
        .arg(root.path())
        .args(["test", "--approve", token])
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(7));
    let metrics = trace(&out.stderr);
    assert_eq!(metrics["children"], 1);
    assert_eq!(metrics["wait_ns"], 0);
    assert_eq!(metrics["admission_ns"], 0);
    assert_eq!(metrics["publish_ns"], 0);
    assert_eq!(snapshots(state.path()), 0);
}

fn requests(state: &Path) -> Value {
    let out = cli(state).args(["queue", "--json"]).output().unwrap();
    assert!(out.status.success(), "{out:?}");
    serde_json::from_slice::<Value>(&out.stdout).unwrap()["requests"].take()
}

fn wait_for(state: &Path, blocked: usize) -> Value {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let rows = requests(state);
        if rows
            .as_array()
            .unwrap()
            .iter()
            .filter(|r| r["status"] == "queued")
            .count()
            == blocked
        {
            return rows;
        }
        assert!(Instant::now() < deadline, "{rows}");
        std::thread::sleep(Duration::from_millis(10));
    }
}

fn approved_build(state: &Path, root: &Path) -> Command {
    let check = cli(state).arg("inspect").arg(root).output().unwrap();
    assert!(check.status.success(), "{check:?}");
    let report: Value = serde_json::from_slice(&check.stdout).unwrap();
    let mut cmd = cli(state);
    cmd.arg("build")
        .arg(root)
        .args([
            "--approve",
            report["tasks"]["build"]["approval"].as_str().unwrap(),
        ])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    cmd
}

fn build_root(script: &str) -> tempfile::TempDir {
    let dir = tempfile::tempdir().unwrap();
    fs::write(
        dir.path().join("package.json"),
        r#"{"scripts":{"build":"node build.mjs"}}"#,
    )
    .unwrap();
    fs::write(dir.path().join("build.mjs"), script).unwrap();
    dir
}

#[test]
fn policy_changes_timeout_and_queue_cancel_never_start_a_run() {
    let tmp = tempfile::tempdir().unwrap();
    let home = tmp.path();
    let project = build_root("throw Error('must never execute')");
    let lock = fs::File::create(home.join("heavy.lock")).unwrap();
    for action in ["cancel", "timeout", "policy", "tool", "repository"] {
        let policy = home.join("config.json");
        fs::write(
            &policy,
            format!(
                r#"{{"scheduler":{{"enabled":true,"queue":{{"default_timeout_seconds":{}}}}}}}"#,
                if action == "timeout" { 1 } else { 15 }
            ),
        )
        .unwrap();
        let mut cmd = approved_build(home, project.path());
        let tools = tempfile::tempdir().unwrap();
        let node = tools.path().join("node");
        if action == "tool" {
            fs::copy("/bin/echo", &node).unwrap();
            cmd.env("PATH", tools.path());
        }
        lock.lock().unwrap();
        let child = cmd.spawn().unwrap();
        let rows = wait_for(home, 1);
        assert!(rows[0]["run_id"].is_null());
        assert_eq!(snapshots(home), 0);
        match action {
            "cancel" => {
                let id = rows[0]["request_id"].to_string();
                let cancel = || cli(home).args(["queue", "cancel", &id]).output().unwrap();
                assert!(cancel().status.success());
                assert!(!cancel().status.success());
            }
            "policy" => {
                fs::write(
                    &policy,
                    r#"{"scheduler":{"enabled":true,"max_concurrent":1}}"#,
                )
                .unwrap();
                lock.unlock().unwrap();
            }
            "tool" => {
                fs::copy("/bin/sh", &node).unwrap();
                lock.unlock().unwrap();
            }
            "repository" => {
                fs::create_dir(project.path().join(".git")).unwrap();
                lock.unlock().unwrap();
            }
            _ => {}
        }
        let out = child.wait_with_output().unwrap();
        lock.unlock().unwrap();
        assert_eq!(
            out.status.code(),
            Some(if action == "cancel" { 130 } else { 1 }),
            "{out:?}"
        );
        let error = String::from_utf8_lossy(&out.stderr);
        match action {
            "policy" | "repository" => {
                assert!(error.contains("policy or worktree changed"), "{error}")
            }
            "tool" => assert!(error.contains("tool changed"), "{error}"),
            "timeout" => assert!(error.contains("timeout"), "{error}"),
            _ => {}
        }
        assert!(out.stdout.is_empty(), "{out:?}");
        assert_eq!(snapshots(home), 0);
        assert_eq!(requests(home), serde_json::json!([]));
        let history = cli(home)
            .arg("history")
            .arg(project.path())
            .output()
            .unwrap();
        assert_eq!(
            serde_json::from_slice::<Value>(&history.stdout).unwrap(),
            serde_json::json!([])
        );
    }
}

#[test]
fn queued_compiler_aliases_reject_a_replaced_launcher_or_package() {
    use std::os::unix::fs::PermissionsExt;
    let state = tempfile::tempdir().unwrap();
    let home = state.path();
    fs::write(
        home.join("config.json"),
        r#"{"scheduler":{"enabled":true,"max_concurrent":1}}"#,
    )
    .unwrap();
    let holder = build_root(&format!(
        r#"
        import fs from "node:fs";
        const stop={};
        for(let i=0;i<500 && !fs.existsSync(stop);i++) await new Promise(r=>setTimeout(r,20));
        fs.mkdirSync("dist"); fs.writeFileSync("dist/index.html","built");
    "#,
        serde_json::to_string(&home.join("stop")).unwrap()
    ));
    let mut running = approved_build(home, holder.path()).spawn().unwrap();
    let project = tempfile::tempdir().unwrap();
    let root = project.path();
    fs::write(
        root.join("package.json"),
        r#"{"scripts":{"check":"tsc --noEmit","test":"tsc --noEmit"}}"#,
    )
    .unwrap();
    fs::write(root.join("tsconfig.json"), "{}").unwrap();
    let tools = tempfile::tempdir().unwrap();
    let bin = tools.path().join("bin");
    fs::create_dir(&bin).unwrap();
    let launcher = bin.join("tsc");
    fs::write(&launcher, "process.exit(0)").unwrap();
    fs::set_permissions(&launcher, fs::Permissions::from_mode(0o700)).unwrap();
    let package = tools.path().join("package.json");
    fs::write(&package, r#"{"name":"typescript","version":"5.0.0"}"#).unwrap();
    let path = std::env::join_paths(
        std::iter::once(bin).chain(std::env::split_paths(&std::env::var_os("PATH").unwrap())),
    )
    .unwrap();
    let inspect = cli(home)
        .arg("inspect")
        .arg(root)
        .env("PATH", &path)
        .output()
        .unwrap();
    let details: Value = serde_json::from_slice(&inspect.stdout).unwrap();
    let deadline = Instant::now() + Duration::from_secs(8);
    while requests(home)[0]["status"] != "running" {
        assert!(Instant::now() < deadline);
        std::thread::sleep(Duration::from_millis(5));
    }
    let mut waiting = vec![];
    for (i, name) in ["check", "test"].iter().enumerate() {
        let task = cli(home)
            .env("PATH", &path)
            .arg("run")
            .arg(root)
            .args([
                *name,
                "--approve",
                details["tasks"][name]["approval"].as_str().unwrap(),
            ])
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        waiting.push(task);
        wait_for(home, i + 1);
        if i == 0 {
            fs::write(&launcher, "process.exit(1)").unwrap();
        }
    }
    fs::write(package, r#"{"name":"typescript","version":"5.1.0"}"#).unwrap();
    fs::write(home.join("stop"), "").unwrap();
    assert!(running.wait().unwrap().success());
    for task in waiting {
        let result = task.wait_with_output().unwrap();
        assert!(
            !result.status.success()
                && result.stdout.is_empty()
                && String::from_utf8_lossy(&result.stderr).contains("tool changed"),
            "{result:?}"
        );
    }
    assert_eq!(requests(home), serde_json::json!([]));
}

#[test]
fn shared_database_and_linked_checkouts_obey_independent_limits() {
    let tmp = tempfile::tempdir().unwrap();
    let home = tmp.path();
    fs::write(
        home.join("config.json"),
        r#"{"scheduler":{"enabled":true,"max_heavy":3,"max_per_project":1}}"#,
    )
    .unwrap();
    let gate = home.join("release");
    let script = format!(
        r#"import fs from 'node:fs';
        for(let i=0;i<500 && !fs.existsSync({});i++) await new Promise(r=>setTimeout(r,20));
        fs.mkdirSync("dist"); fs.writeFileSync("dist/index.html","ok");"#,
        serde_json::to_string(&gate).unwrap()
    );
    let owner = build_root(&script);
    let linked = build_root(&script);
    let restart = build_root("throw Error('restart must stay queued')");
    let admin = owner.path().join(".git/worktrees/peer");
    fs::create_dir_all(&admin).unwrap();
    fs::write(
        linked.path().join(".git"),
        format!("gitdir: {}\n", admin.display()),
    )
    .unwrap();
    for (project, resources) in [
        (&owner, ["database", "schema"]),
        (&restart, ["schema", "database"]),
    ] {
        let config = serde_json::json!({"tasks":{"build":{"exclusive":resources}}});
        fs::write(project.path().join("nativebuild.json"), config.to_string()).unwrap();
    }
    let mut first = approved_build(home, owner.path()).spawn().unwrap();
    let deadline = Instant::now() + Duration::from_secs(8);
    while requests(home)[0]["status"] != "running" {
        assert!(Instant::now() < deadline);
        std::thread::sleep(Duration::from_millis(5));
    }
    let mut second = approved_build(home, linked.path()).spawn().unwrap();
    let rows = wait_for(home, 1);
    assert_eq!(rows[1]["project"], rows[0]["project"]);
    assert_eq!(rows[1]["reason"], "project_limit");
    let mut third = approved_build(home, restart.path()).spawn().unwrap();
    let rows = wait_for(home, 2);
    assert_eq!(rows[2]["reason"], "resource_conflict");
    let id = rows[2]["request_id"].to_string();
    assert!(cli(home)
        .args(["queue", "cancel", &id])
        .output()
        .unwrap()
        .status
        .success());
    assert_eq!(third.wait().unwrap().code(), Some(130));
    fs::write(gate, "").unwrap();
    assert!(first.wait().unwrap().success());
    assert!(second.wait().unwrap().success());
    assert_eq!(requests(home), serde_json::json!([]));
}
