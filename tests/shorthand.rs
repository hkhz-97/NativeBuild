use serde_json::{json, Value};
use std::fs;
use std::process::Command;

const CLI: &str = env!("CARGO_BIN_EXE_nativebuild");

#[test]
fn shortcuts_keep_task_approvals_and_publish_builds() {
    let dir = tempfile::tempdir().unwrap();
    let state = tempfile::tempdir().unwrap();
    let root = dir.path();
    let cli = |name| {
        let mut cmd = Command::new(CLI);
        cmd.env("NATIVEBUILD_HOME", state.path())
            .arg(name)
            .arg(root);
        cmd
    };
    fs::write(
        root.join("package.json"),
        json!({"scripts":{"test":"node test.js","build":"node build.js"}}).to_string(),
    )
    .unwrap();
    fs::write(root.join("test.js"), "process.exit(0)").unwrap();
    fs::write(
        root.join("build.js"),
        "const fs = require('fs'); fs.mkdirSync('dist'); fs.writeFileSync('dist/asset','output')",
    )
    .unwrap();
    let out = cli("inspect").output().unwrap();
    let plan: Value = serde_json::from_slice(&out.stdout).unwrap();
    let token = |name: &str| plan["tasks"][name]["approval"].as_str().unwrap();
    for task in ["build", "test"] {
        let out = cli(task).args(["--approve", token(task)]).output().unwrap();
        assert!(out.status.success(), "{out:?}");
        let event: Value = serde_json::from_slice(
            out.stdout
                .trim_ascii()
                .rsplit(|b| *b == b'\n')
                .next()
                .unwrap(),
        )
        .unwrap();
        assert_eq!(event["task"], task);
        assert_eq!(event["status"], "passed");
        if task == "build" {
            let path = state.path().join(event["artifact"].as_str().unwrap());
            assert_eq!(fs::read(path.join("asset")).unwrap(), b"output");
            assert!(!root.join("dist").exists());
        }
    }
    for (name, args) in [
        ("build", vec![]),
        ("verify", vec!["--workers", "2"]),
        ("test", vec!["--integration"]),
        (
            "test",
            vec![
                "--affected",
                "one.ts",
                "--affected",
                "two.ts",
                "--workers",
                "4",
            ],
        ),
    ] {
        let out = cli(name)
            .args(["--approve", token("test")])
            .args(args)
            .output()
            .unwrap();
        assert_eq!(out.status.code(), Some(1), "{out:?}");
        assert!(out.stdout.is_empty());
    }
}

#[test]
fn rejects_mixed_build_modes_conflicting_test_flags_and_missing_approvals() {
    let invalid = |args: &[&str]| {
        let out = Command::new(CLI).args(args).output().unwrap();
        assert_eq!(out.status.code(), Some(2), "{args:?}: {out:?}");
    };
    for flag in [
        "--mode=native-only",
        "--target=release",
        "--worker=docker",
        "--socket=/tmp/unused",
        "--pull",
        "--no-cache",
    ] {
        invalid(&["build", "app", "--approve", "digest", flag]);
    }
    invalid(&["build", "app", "linux/arm64", "--approve", "digest"]);
    invalid(&["explain", "app"]);
    invalid(&[
        "test",
        "app",
        "--approve",
        "digest",
        "--integration",
        "--affected",
        "file.ts",
    ]);
    invalid(&["test", "app", "--approve", "digest", "--workers", "0"]);
    invalid(&[
        "test",
        "app",
        "--approve",
        "digest",
        "--threads",
        "--affected",
        "file.ts",
    ]);
    invalid(&["verify", "app", "--approve", "digest", "--workers", "5"]);
    for cmd in ["test", "verify", "build"] {
        invalid(&[cmd, "app"]);
    }
}
