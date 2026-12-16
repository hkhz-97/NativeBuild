use serde_json::{json, Value};
use std::fs;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

#[test]
fn explicit_install_skips_lifecycle_scripts_and_reuses_the_empty_tree() {
    let source = tempfile::tempdir().unwrap();
    let state = tempfile::tempdir().unwrap();
    let root = source.path();
    let marker = state.path().join("lifecycle-ran");
    let script = format!(
        "node -e \"require('node:fs').writeFileSync(process.argv[1], 'ran')\" {:?}",
        marker
    );
    fs::write(
        root.join("package.json"),
        json!({
            "name": "offline-install",
            "private": true,
            "scripts": {"check": "node --check app.js", "postinstall": script},
            "nativebuild": {"install": ["check"]}
        })
        .to_string(),
    )
    .unwrap();
    // Real npm ci has nothing to fetch, even with an empty user cache.
    fs::write(
        root.join("package-lock.json"),
        json!({"lockfileVersion":3, "packages":{"":{"name":"offline-install","hasInstallScript":true}}}).to_string(),
    ).unwrap();
    fs::write(root.join("app.js"), "const ready = true").unwrap();

    let cli = |action| {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
        cmd.env("NATIVEBUILD_HOME", state.path())
            .arg(action)
            .arg(root);
        cmd
    };
    let inspect = cli("inspect").output().unwrap();
    assert!(inspect.status.success(), "{inspect:?}");
    let report: Value = serde_json::from_slice(&inspect.stdout).unwrap();
    let plan = &report["tasks"]["check"];
    assert_eq!(plan["install"], true);
    assert_eq!(plan["watchable"], false);
    assert_eq!(plan["benchmarkable"], false);
    let args = ["check", "--approve", plan["approval"].as_str().unwrap()];

    for action in ["watch", "bench"] {
        let mut child = cli(action)
            .args(args)
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let start = Instant::now();
        while child.try_wait().unwrap().is_none() {
            if start.elapsed() > Duration::from_secs(5) {
                let _ = child.kill();
                child.wait().unwrap();
                panic!("{action} did not reject the install task in time");
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        let out = child.wait_with_output().unwrap();
        assert!(!out.status.success(), "{action} accepted an install task");
        assert!(
            String::from_utf8_lossy(&out.stderr).contains("without installation"),
            "{out:?}"
        );
        assert!(!state.path().join("dependencies").exists());
    }
    for message in ["npm dependencies: installed", "npm dependencies: cache hit"] {
        let out = cli("run").args(args).output().unwrap();
        assert!(out.status.success(), "{out:?}");
        assert!(
            String::from_utf8_lossy(&out.stderr).contains(message),
            "{out:?}"
        );
        assert!(!marker.exists(), "npm ran the postinstall hook");
        assert!(!root.join("node_modules").exists());
    }
}
