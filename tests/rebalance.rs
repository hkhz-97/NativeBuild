use serde_json::{json, Value};
use std::fs;
use std::io::{Seek, Write};
use std::process::{Command, Output};

fn request() -> Value {
    json!({
        "version": 1,
        "plan": {
            "scenario": "scenario", "lanes": [["a", "b", "c"], ["d"]],
            "serial": ["end"], "together": [["a", "b"]]
        },
        "history": {
            "started_ms": 1000, "ready_ms": 5, "success": true, "passed": 6,
            "scenario": "scenario", "scenario_ms": 10, "serial": ["end"],
            "serial_ms": 10, "total_ms": 150,
            "lanes": [
                {"overhead_ms": 1, "files": [["a", 30], ["b", 30], ["c", 30]]},
                {"overhead_ms": 1, "files": [["d", 10]]}
            ]
        }
    })
}

fn invoke(input: &str) -> Output {
    let root = tempfile::tempdir().unwrap();
    fs::write(root.path().join("package.json"), "invalid manifest").unwrap();
    let mut stdin = tempfile::tempfile().unwrap();
    stdin.write_all(input.as_bytes()).unwrap();
    stdin.rewind().unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_nativebuild"))
        .args(["scheduler", "rebalance"])
        .current_dir(root.path())
        .env("NATIVEBUILD_HOME", root.path().join("state"))
        .stdin(stdin)
        .output()
        .unwrap();
    assert_eq!(fs::read_dir(root.path()).unwrap().count(), 1);
    output
}

fn plan(input: &Value, reason: &str) -> Value {
    let out = invoke(&input.to_string());
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    let report: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(report["version"], 1);
    assert_eq!(report["reason"], reason);
    for key in ["scenario", "serial", "together"] {
        assert_eq!(report["plan"][key], input["plan"][key]);
    }
    if reason != "faster" {
        assert_eq!(report["plan"], input["plan"]);
    }
    report
}

#[test]
fn changes_only_ordinary_lanes_and_charges_each_workers_overhead() {
    let mut input = request();
    let report = plan(&input, "faster");
    assert_eq!(report["plan"]["lanes"], json!([["a", "b"], ["c", "d"]]));
    assert_eq!(report["before_ms"], 91);
    assert_eq!(report["after_ms"], 61);

    input["history"]["lanes"][0]["overhead_ms"] = json!(31);
    let report = plan(&input, "faster");
    assert_eq!(report["plan"]["lanes"], json!([["c", "d"], ["a", "b"]]));
    assert_eq!(report["before_ms"], 121);
    assert_eq!(report["after_ms"], 71);
}

#[test]
fn scenario_on_the_critical_path_prevents_pointless_moves() {
    let mut input = request();
    input["history"]["scenario_ms"] = json!(130);
    let report = plan(&input, "no_gain");
    assert_eq!(report["before_ms"], 130);
    assert_eq!(report["after_ms"], 130);
}

#[test]
fn a_skipped_lane_has_no_launch_cost_and_its_plan_is_reusable() {
    let mut input = request();
    input["history"]["lanes"][1]["overhead_ms"] = json!(115);
    let result = plan(&input, "faster");
    assert_eq!(result["before_ms"], 125);
    assert_eq!(result["after_ms"], 101);
    assert_eq!(result["plan"]["lanes"], json!([["a", "b", "c", "d"], []]));
    input["plan"] = result["plan"].clone();
    input["history"]["lanes"][0]["files"] = json!([["a", 30], ["b", 30], ["c", 30], ["d", 10]]);
    input["history"]["lanes"][1]["files"] = json!([]);
    assert_eq!(plan(&input, "no_gain")["before_ms"], 101);
}

#[test]
fn absent_failed_or_stale_history_preserves_the_declared_split() {
    let mut input = request();
    input.as_object_mut().unwrap().remove("history");
    plan(&input, "no_history");
    let mut input = request();
    input["history"]["success"] = json!(false);
    plan(&input, "failed_history");
    for key in ["/scenario", "/serial/0", "/lanes/0/files/2/0"] {
        let mut input = request();
        *input["history"].pointer_mut(key).unwrap() = json!("renamed");
        plan(&input, "history_mismatch");
    }
}

fn reject(input: &str) {
    let out = invoke(input);
    assert!(!out.status.success());
    assert!(out.stdout.is_empty());
    let error = String::from_utf8_lossy(&out.stderr);
    assert!(!error.is_empty() && !error.contains("private-marker"));
}

#[test]
fn invalid_plans_fail_without_echoing_private_input() {
    for (field, value) in [
        ("/plan/serial/0", json!("a")),
        ("/plan/scenario", json!("end")),
        ("/plan/lanes", json!([[], []])),
        ("/plan/lanes/1/0", json!("../private-marker")),
        ("/plan/lanes/1/0", json!("-private-marker")),
        ("/plan/together", json!([["a", "d"]])),
        ("/plan/together", json!([["b", "a"]])),
        ("/plan/together", json!([["a", "b"], ["b", "c"]])),
        ("/history/total_ms", json!(100)),
        ("/history/ready_ms", json!(0)),
        ("/history/serial_ms", json!(0)),
        ("/history/lanes/1", json!([1, [["d", 10]]])),
        ("/history/lanes/0/files/0/1", json!(u64::MAX)),
    ] {
        let mut input = request();
        *input.pointer_mut(field).unwrap() = value;
        reject(&input.to_string());
    }
    let mut unknown = request();
    unknown["private-marker"] = json!(true);
    reject(&unknown.to_string());
    reject("{");
    reject(r#"[1,["s",[["a"]],["end"],[]],null]"#);
    reject(&request().to_string().replacen('{', "{\"version\":1,", 1));
    reject(&format!("{}{}", request(), " ".repeat(1024 * 1024)));
}
