use serde_json::{json, Value};
use std::{fs, path::Path, process::Command};

fn cli(state: &Path) -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
    cmd.env("NATIVEBUILD_HOME", state);
    cmd
}

fn approved(state: &Path, project: &Path, cmd: &str, name: &str) -> Command {
    let out = cli(state).arg("inspect").arg(project).output().unwrap();
    assert!(out.status.success(), "{out:?}");
    let report: Value = serde_json::from_slice(&out.stdout).unwrap();
    let token = report["tasks"][name]["approval"]
        .as_str()
        .expect("eligible task");
    let mut c = cli(state);
    c.arg(cmd).arg(project).args([name, "--approve", token]);
    c
}

#[test]
fn export_isolated_builds_reject_bad_outputs_and_unapproved_changes() {
    let root = tempfile::tempdir().unwrap();
    let state = tempfile::tempdir().unwrap();
    let (p, s) = (root.path(), state.path());
    fs::write(
        p.join("package.json"),
        r#"{"scripts":{"build":"node build.mjs"}}"#,
    )
    .unwrap();
    let file = p.join("build.mjs");
    fs::write(
        &file,
        "import fs from 'node:fs'; fs.mkdirSync('dist'); fs.writeFileSync('dist/index.html','v1');",
    )
    .unwrap();
    let mut stale = approved(s, p, "run", "build");
    for action in ["bench", "watch"] {
        assert!(!approved(s, p, action, "build")
            .output()
            .unwrap()
            .status
            .success());
    }
    let out = approved(s, p, "run", "build").output().unwrap();
    assert!(out.status.success(), "{out:?}");
    let result: Value = serde_json::from_str(
        std::str::from_utf8(&out.stdout)
            .unwrap()
            .lines()
            .last()
            .unwrap(),
    )
    .unwrap();
    assert_eq!(result["checks"]["build"], "passed");
    assert_eq!(result["checks"]["fast"], "pending");
    let artifact = s
        .join(result["artifact"].as_str().unwrap())
        .join("index.html");
    assert_eq!(fs::read_to_string(&artifact).unwrap(), "v1");
    assert!(!p.join("dist").exists());
    for src in [
        "",
        "fs.mkdirSync('dist');",
        "fs.mkdirSync('dist'); fs.symlinkSync('../package.json','dist/link');",
        "fs.mkdirSync('dist'); fs.writeFileSync('dist/partial','bad'); process.exit(1);",
    ] {
        fs::write(&file, format!("import fs from 'node:fs'; {src}")).unwrap();
        let failed = approved(s, p, "run", "build").output().unwrap();
        assert!(!failed.status.success());
        let event: Value = serde_json::from_slice(
            failed
                .stdout
                .trim_ascii()
                .rsplit(|b| *b == b'\n')
                .next()
                .unwrap(),
        )
        .unwrap();
        assert_eq!(event["checks"]["build"], "failed");
        assert!(event.get("artifact").is_none());
    }
    assert!(!stale.output().unwrap().status.success());
    assert_eq!(fs::read_to_string(artifact).unwrap(), "v1");
    assert_eq!(fs::read_dir(s.join("builds")).unwrap().count(), 1);
}

#[test]
fn watch_rechecks_edits_and_stops_before_running_changed_scripts() {
    use std::{
        io::{BufRead, BufReader},
        process::Stdio,
        sync::mpsc,
        time::Duration,
    };
    let root = tempfile::tempdir().unwrap();
    let state = tempfile::tempdir().unwrap();
    let (p, s) = (root.path(), state.path());
    let manifest = p.join("package.json");
    fs::write(&manifest, r#"{"scripts":{"check":"node --check file.js"}}"#).unwrap();
    let source = p.join("file.js");
    fs::write(&source, "const x=1;").unwrap();
    let mut child = approved(s, p, "watch", "check")
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let lines = BufReader::new(child.stdout.take().unwrap()).lines();
    let (tx, rx) = mpsc::channel();
    let reader = std::thread::spawn(move || {
        for line in lines {
            tx.send(line.unwrap()).unwrap();
        }
    });
    let mut receive = || match rx.recv_timeout(Duration::from_secs(8)) {
        Ok(line) => Some(serde_json::from_str::<Value>(&line).unwrap()),
        Err(mpsc::RecvTimeoutError::Disconnected) => None,
        Err(_) => {
            let _ = child.kill();
            child.wait().unwrap();
            panic!("Timed out waiting for watch");
        }
    };
    for (status, new_text) in [("passed", "const x="), ("failed", "const x=3;")] {
        assert_eq!(receive().unwrap()["status"], "running");
        assert_eq!(receive().unwrap()["status"], status);
        fs::write(&source, new_text).unwrap();
    }
    assert_eq!(receive().unwrap()["status"], "running");
    assert_eq!(receive().unwrap()["status"], "passed");
    fs::write(
        &manifest,
        json!({"scripts":{"check":"node file.js"}}).to_string(),
    )
    .unwrap();
    assert!(receive().is_none());
    reader.join().unwrap();
    let out = child.wait_with_output().unwrap();
    assert!(!out.status.success());
    assert!(String::from_utf8_lossy(&out.stderr).contains("Inspect again"));
}
