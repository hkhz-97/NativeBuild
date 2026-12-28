//! Reviewed changes to a local Compose stack, and recovery of an interrupted
//! replacement. Startup, teardown, replacement and recovery each need their
//! own host decision. None of them deletes a named volume.
use super::approval::{Plan, Reply};
use super::compose;
use super::mcp::discovery::Discovery;
use super::runtime::seal;
use serde_json::{json, Map, Value};
use std::path::Path;

const TOOL: &str = "nativebuild_stack";
const TASK: &str = "stack";
/// A stack review lists every service. Leave room for the result.
const REVIEW: usize = 10 * 1024;

const REFUSED: &str = "Stack review unavailable. Check the files, names and layout paths.";
/// Replaced by the full list of blockers before a client sees it.
pub(super) const BLOCKED: &str = "Stack blocked.";
const LAYOUT: &str =
    "Use SERVICE=PATH with an absolute OCI layout directory inside an authorized root.";
const LARGE: &str = "Stack review too large. Select fewer services.";
const NONE: &str = "No verified replacement to recover for this service.";
const ENDED: &str =
    "No verified report. Inspect ps, and recover any interrupted replacement, before retrying.";
const JOB: &str =
    "A job started before and its effect is unknown. Check its data. An approved down clears the job record.";
const RECOVER: &str =
    "The replacement is incomplete. Review nativebuild_compose recover before any other change.";

pub(super) fn tool() -> Value {
    let list = json!({"type":"array","minItems":1,"maxItems":64,"items":{"type":"string"}});
    let mut fields = json!({"project":{"type":"string"},"replace":{"type":"string"},
        "workers":{"type":"integer","minimum":1,"maximum":8},
        "request_key":{"type":"string","maxLength":80}});
    for key in [
        "files",
        "env_files",
        "profiles",
        "services",
        "layouts",
        "health",
        "jobs",
        "formats",
    ] {
        fields[key] = list.clone();
    }
    let required = &["request_key"][..];
    super::queue::actions(
        TOOL,
        "Start, replace or tear down a local stack after host approval.",
        &[("up", fields.clone(), required), ("down", fields, required)],
    )
}

pub(super) fn manages(plan: &Plan) -> bool {
    plan.task == TASK
}

fn lower(server: &Discovery, root: &Path, args: &Value) -> Reply<Vec<String>> {
    let action = args["action"].as_str().ok_or(REFUSED)?;
    let mut argv = vec![action.to_owned(), ".".into()];
    argv.extend(compose::selection(root, args)?);
    for (key, flag) in [
        ("layouts", "--layout"),
        ("health", "--health-port"),
        ("jobs", "--job"),
        ("formats", "--volume-format"),
    ] {
        for item in args[key].as_array().into_iter().flatten() {
            let value = item.as_str().ok_or(REFUSED)?;
            if key == "layouts" {
                let path = Path::new(value.split_once('=').ok_or(LAYOUT)?.1);
                let real = path.canonicalize().map_err(|_| LAYOUT)?;
                if real.as_os_str() != path.as_os_str() || !server.inside_checkout(&real) {
                    return Err(LAYOUT);
                }
            }
            argv.push(format!("{flag}={value}"));
        }
    }
    if let Some(name) = args["replace"].as_str() {
        argv.push(format!("--replace={name}"));
    }
    if let Some(workers) = args["workers"].as_u64() {
        argv.push(format!("--workers={workers}"));
    }
    Ok(argv)
}

fn report(server: &Discovery, root: &Path, argv: &[String]) -> Reply<Value> {
    // The CLI exits with 1 after it reports blockers.
    let raw = server.runtime(root, argv, &[0, 1]).map_err(|_| REFUSED)?;
    serde_json::from_slice(&raw).map_err(|_| REFUSED)
}

/// Move the settings that every service shares into one object.
fn shared(rows: &mut Map<String, Value>) -> Value {
    let mut common = json!({});
    let Some(first) = rows.values().next().and_then(Value::as_object).cloned() else {
        return common;
    };
    for (key, value) in first {
        if rows.len() > 1 && rows.values().all(|row| row[&key] == value) {
            for row in rows.values_mut().filter_map(Value::as_object_mut) {
                row.remove(&key);
            }
            common[key] = value;
        }
    }
    common
}

fn summary(raw: &Value) -> Value {
    let mut result = json!({});
    for key in [
        "files",
        "execution_order",
        "workers",
        "runtime_slots",
        "scheduler",
        "replacement",
    ] {
        if !raw[key].is_null() {
            result[key] = raw[key].clone();
        }
    }
    let mut services = raw["runtime_plans"]
        .as_object()
        .cloned()
        .unwrap_or_default();
    for service in services.values_mut().filter_map(Value::as_object_mut) {
        // The host facts follow from each service identity.
        for key in ["service", "project", "runtime_identity"] {
            service.remove(key);
        }
        if let Some(Value::Object(isolation)) = service.remove("isolation") {
            service.extend(isolation);
        }
    }
    result["every_service"] = shared(&mut services);
    result["services"] = json!(services);
    result
}

/// Describe one stack change. The same state must give the same plan.
pub(super) fn plan(server: &Discovery, name: &str, args: &Value) -> Option<Reply<Plan>> {
    match name {
        TOOL => Some(change(server, args)),
        "nativebuild_compose" => Some(recover(server, args)),
        _ => None,
    }
}

fn change(server: &Discovery, args: &Value) -> Reply<Plan> {
    let root = server.root(args["project"].as_str())?;
    let argv = lower(server, root, args)?;
    let raw = report(server, root, &argv)?;
    if raw["approval"].is_null() {
        return Err(BLOCKED);
    }
    let (raw, digest) = seal(raw, REFUSED)?;
    let down = args["action"] == "down";
    let jobs = args.get("jobs").is_some();
    let mut effects = vec![];
    if down {
        effects.extend([
            "stop and remove these services in this order",
            "remove their private image tags",
            "keep named volumes and unselected services",
        ]);
        if raw["clears_job_receipts"] == true {
            effects.push("clear these job records, so a later start can run the jobs again");
        }
    } else if args.get("replace").is_some() {
        effects.extend([
            "stop this service before its replacement starts",
            "lose its temporary data",
            "recreate the prior guest if the replacement fails",
        ]);
    } else {
        effects.extend([
            "start Linux VMs that outlive this connection",
            "remove only guests created by this request if startup fails",
        ]);
        if jobs {
            effects.push("run each job once, a rollback cannot undo its changes to data");
        }
    }
    let review = json!({"stack":args["action"],"task":TASK,"project":root,"effects":effects,
        "plan":summary(&raw),"arguments":argv,"catalog":server.fingerprint()});
    finish(root, argv, review, digest)
}

fn finish(root: &Path, args: Vec<String>, review: Value, digest: String) -> Reply<Plan> {
    if review.to_string().len() > REVIEW {
        return Err(LARGE);
    }
    Ok(Plan {
        root: root.into(),
        task: TASK.into(),
        args,
        review,
        digest: Some(digest),
        inline: false,
    })
}

/// Report why a stack cannot change. Nothing is submitted.
pub(super) fn blockers(server: &Discovery, name: &str, args: &Value) -> Reply<Value> {
    if name != TOOL {
        return Err(REFUSED);
    }
    let root = server.root(args["project"].as_str())?;
    let raw = report(server, root, &lower(server, root, args)?)?;
    let rows = raw["blockers"].as_array().ok_or(REFUSED)?;
    Ok(
        json!({"status":"blocked","done":true,"blockers":rows.iter().take(40).collect::<Vec<_>>(),
        "omitted":rows.len().saturating_sub(40)}),
    )
}

/// Inspect the saved identities of an interrupted replacement. The Compose
/// files can be missing.
fn recover(server: &Discovery, args: &Value) -> Reply<Plan> {
    let root = server.root(args["project"].as_str())?;
    let service = args["service"]
        .as_str()
        .filter(|name| name.as_bytes()[0].is_ascii_alphanumeric())
        .ok_or(NONE)?;
    let argv = vec![
        "compose".to_owned(),
        "recover".into(),
        ".".into(),
        service.into(),
    ];
    let (plan, digest) = seal(report(server, root, &argv)?, NONE)?;
    let effects = if plan["recovery"] == "retire" {
        ["remove the prior guest", "keep the replacement"]
    } else {
        ["remove the replacement", "restore the prior guest"]
    };
    let review = json!({"stack":"recover","task":TASK,"project":root,"effects":effects,
        "plan":plan,"arguments":argv,"catalog":server.fingerprint()});
    finish(root, argv, review, digest)
}

pub(super) fn outcome(raw: &[u8], code: i32) -> Option<Value> {
    let report: Value = serde_json::from_slice(raw).ok()?;
    let status = match (report["status"].as_str()?, code) {
        ("ok", 0) => "passed",
        ("cancelled", 130) => "cancelled",
        ("failed", 1) => "failed",
        _ => return None,
    };
    let codes = report["errors"].as_object().into_iter().flatten();
    let has = |code: &str| report["error"] == code || codes.clone().any(|(_, value)| value == code);
    let mut result = json!({"task":TASK,"status":status,"exit_code":code});
    if has("job_outcome_requires_review") {
        result["message"] = json!(JOB);
    } else if has("replacement_recovery_required") {
        result["message"] = json!(RECOVER);
    }
    result["report"] = report;
    Some(result)
}

/// A lost report proves nothing about the guests.
pub(super) fn unfinished(plan: &Plan, exit: Option<i32>) -> Option<(&'static str, &'static str)> {
    let code = exit.filter(|code| manages(plan) && *code != 0)?;
    Some((if code == 130 { "cancelled" } else { "failed" }, ENDED))
}
