//! Only accept the trusted CLI envelope for this project, task and input.
//! No project log, error string, command line or absolute artifact path escapes.
use super::Plan;
use crate::agent::{image, runtime, stack};
use serde_json::{json, Value};
use std::path::Path;

fn doctor(report: &Value, exit: i32) -> Option<Value> {
    let ok = report["ok"].as_bool()?;
    let list = report["tools"].as_array()?;
    let mut tools = json!({});
    for row in list {
        let name = row["name"].as_str()?;
        if matches!(
            name,
            "node"
                | "tsc"
                | "npm"
                | "next"
                | "project-typescript"
                | "native-typescript"
                | "next-typecheck"
        ) {
            tools[name] = match row["status"].as_str() {
                Some("ok" | "missing" | "unavailable" | "mismatch" | "unsupported-pin") => {
                    row["status"].clone()
                }
                _ => json!("unknown"),
            };
        }
    }
    Some(
        json!({"task":"doctor","exit_code":exit,"tools":tools,"status":if ok && exit==0{"passed"}else{"failed"}}),
    )
}

pub(super) fn terminal(plan: &Plan, raw: &[u8], exit: Option<i32>) -> Option<Value> {
    let code = exit?;
    if plan.task == "doctor" {
        return doctor(&serde_json::from_slice(raw).ok()?, code);
    }
    if runtime::manages(plan) {
        return runtime::outcome(plan, raw, code);
    }
    if stack::manages(plan) {
        return stack::outcome(raw, code);
    }
    if !raw.ends_with(b"\n") {
        return None;
    }
    if plan.task == image::TASK {
        return image::outcome(plan, raw, code);
    }
    if plan.args.first().is_some_and(|name| name == "bench") {
        return bench(plan, &serde_json::from_slice(raw).ok()?, code);
    }
    let mut lines = raw[..raw.len() - 1].split(|b| *b == b'\n');
    let first: Value = serde_json::from_slice(lines.next()?).ok()?;
    let last: Value = serde_json::from_slice(lines.next()?).ok()?;
    if lines.next().is_some() {
        return None;
    }
    let source = plan.review["source_hash"].as_str()?;
    let result = record(&plan.root, &plan.task, source, &first, &last)?;
    match result["status"].as_str()? {
        "passed" if code == 0 => (),
        "cancelled" if code == 130 => (),
        "failed" | "incomplete" if code != 0 => (),
        _ => return None,
    }
    Some(result)
}

/// Accept one complete summary. Its clocks exclude this connection.
fn bench(plan: &Plan, report: &Value, code: i32) -> Option<Value> {
    let runs = plan.review["repetitions"].as_u64()?;
    if code != 0 || report["runs"] != runs {
        return None;
    }
    let mut timings = json!({});
    for key in ["check", "total"] {
        for field in ["min_ms", "median_ms", "max_ms"] {
            timings[key][field] = json!(report[key][field].as_f64()?);
        }
        let p95 = &report[key]["p95_ms"];
        if p95.is_f64() != (runs >= 20) {
            return None;
        }
        timings[key]["p95_ms"] = p95.clone();
    }
    Some(
        json!({"task":plan.task,"status":"passed","exit_code":0,"repetitions":runs,"timings":timings,
        "timing_scope":{"check":"the task process","total":"snapshot, approval check, queue and task"}}),
    )
}

/// Reduce the start and terminal events of one run.
pub(in crate::agent) fn record(
    root: &Path,
    task: &str,
    source: &str,
    first: &Value,
    last: &Value,
) -> Option<Value> {
    if first["status"] != "running"
        || last["run_id"].as_u64().is_none()
        || last["task"] != task
        || last["source_hash"] != source
        || last["project"] != crate::workspace::project_id(root).ok()?
        || ["run_id", "task", "source_hash", "project"]
            .iter()
            .any(|k| first[*k] != last[*k])
    {
        return None;
    }
    let status = last["status"].as_str()?;
    let code = match status {
        "passed" if last["exit_code"] == 0 => 0,
        "cancelled" => 130,
        "failed" | "incomplete" => last["exit_code"].as_i64().filter(|c| *c != 0).unwrap_or(1),
        _ => return None,
    };
    let d = &last["details"];
    let mut tests = json!({});
    for key in [
        "passed",
        "failed",
        "total",
        "skipped",
        "files",
        "todo",
        "skipped_files",
        "pending_suites",
    ] {
        if let Some(n) = d["tests"][key].as_u64() {
            tests[key] = json!(n);
        }
    }
    if let Some(id) = d["tests"]["identity_sha256"]
        .as_str()
        .filter(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        tests["identity_sha256"] = json!(id);
    }
    if let Some(results) = d["workflow_result"]["tests"].as_array() {
        let passed = results
            .iter()
            .filter(|row| row["status"] == "passed")
            .count();
        tests = json!({"total":results.len(),"passed":passed,"skipped":d["workflow_result"]["skipped"].as_u64()});
    }
    let mut checks = json!({});
    for key in [
        "fast",
        "full",
        "database",
        "linux",
        "ci",
        "build",
        "test",
        "typecheck",
        "lint",
        "preview",
        "knip",
    ] {
        if matches!(
            last["checks"][key].as_str(),
            Some(
                "passed" | "pending" | "failed" | "cancelled" | "incomplete" | "skipped" | "cached"
            )
        ) {
            checks[key] = last["checks"][key].clone();
        }
    }
    if task.contains("test-files") || task == "preflight-in-place" {
        checks["build"] = json!("pending");
    }
    let artifact = last["artifact"].as_str().filter(|s| {
        s.strip_prefix("builds/")
            .is_some_and(|v| v.parse::<u64>().is_ok())
    });
    let mut reuse = json!({});
    for key in ["session_reused", "source_reused", "modules_reused"] {
        if d[key].is_boolean() {
            reuse[key] = d[key].clone();
        }
    }
    Some(
        json!({"task":task,"status":status,"exit_code":code,"run_id":last["run_id"],
        "tests":tests,"checks":checks,"reuse":reuse,"cache_hit":d["reused_from_run_id"].is_u64(),
        "queue_ms":d["queue_ms"].as_u64(),"execution_ms":last["elapsed_ms"].as_u64(),
        "artifact":artifact,"repetitions":d["workflow_repetitions"].as_u64()}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn require_complete_matching_results() {
        let project = tempfile::tempdir().unwrap();
        let plan = Plan {
            root: project.path().to_owned(),
            task: "test".into(),
            args: vec![],
            review: json!({"source_hash":"source"}),
            digest: None,
            inline: false,
        };
        let first = json!({"task":"test","project":crate::workspace::project_id(&plan.root).unwrap(),
            "run_id":42,"status":"running","source_hash":"source"});
        let mut last = first.clone();
        last["status"] = json!("passed");
        last["exit_code"] = json!(0);
        let full = format!("{first}\n{last}\n");
        assert!(terminal(&plan, full.as_bytes(), Some(0)).is_some());
        assert!(terminal(&plan, full.as_bytes(), Some(1)).is_none());
        for truncated in [0, first.to_string().len() + 1, full.len() - 1] {
            assert!(terminal(&plan, &full.as_bytes()[..truncated], Some(0)).is_none());
        }
        last["run_id"] = json!(43);
        assert!(terminal(&plan, format!("{first}\n{last}\n").as_bytes(), Some(0)).is_none());
    }
}
