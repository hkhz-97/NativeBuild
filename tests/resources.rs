#![cfg(target_os = "macos")]

use serde_json::Value;
use std::fs;
use std::process::Command;

#[test]
fn resource_sampling_tracks_children_without_changing_task_results() {
    let dir = tempfile::tempdir().unwrap();
    let state = dir.path().join("state");
    let project = dir.path().join("fixture");
    fs::create_dir(&project).unwrap();
    fs::write(
        project.join("package.json"),
        r#"{"scripts":{"test":"node test.js"}}"#,
    )
    .unwrap();
    fs::write(
        project.join("test.js"),
        r#"
const {spawnSync} = require('node:child_process');
const child = spawnSync(process.execPath, ['-e', 'setTimeout(()=>process.exit(7), 450)']);
require('node:fs').writeSync(2,'child failed');
process.exit(child.status);
"#,
    )
    .unwrap();
    let cli = || {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
        cmd.env("NATIVEBUILD_HOME", &state)
            .env_remove("NATIVEBUILD_MEASURE_RESOURCES");
        cmd
    };
    let inspect = cli().arg("inspect").arg(&project).output().unwrap();
    let plan: Value = serde_json::from_slice(&inspect.stdout).unwrap();
    let token = plan["tasks"]["test"]["approval"].as_str().unwrap();
    for enabled in [false, true] {
        let mut cmd = cli();
        if enabled {
            cmd.env("NATIVEBUILD_MEASURE_RESOURCES", "1");
        }
        let out = cmd
            .arg("run")
            .arg(&project)
            .args(["test", "--approve", token])
            .output()
            .unwrap();
        assert_eq!(out.status.code(), Some(7));
        let events = std::str::from_utf8(&out.stdout)
            .unwrap()
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap())
            .collect::<Vec<_>>();
        assert_eq!(events.len(), 2);
        assert_eq!(events[1]["status"], "failed");
        let text = std::str::from_utf8(&out.stderr).unwrap();
        assert!(text.contains("child failed"));
        let reports = text
            .lines()
            .filter_map(|s| s.strip_prefix("nativebuild.resources.v1 "))
            .collect::<Vec<_>>();
        assert_eq!(reports.len(), usize::from(enabled));
        if enabled {
            let report: Value = serde_json::from_str(reports[0]).unwrap();
            assert_eq!(report["interval_ms"], 100);
            let samples = report["samples"].as_array().unwrap();
            assert!(samples
                .iter()
                .any(|v| v["children"] == 1 && v["processes"] == 3 && v["rss_bytes"].is_u64()));
            assert_eq!(report["summary"]["processes"]["peak"], 3.0);
            assert!(samples
                .windows(2)
                .all(|s| s[1]["elapsed_ms"].as_f64() > s[0]["elapsed_ms"].as_f64()));
        }
    }
}
