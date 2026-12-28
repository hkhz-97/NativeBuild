//! Shared scheduler and queue access. Reading needs no decision. Every change
//! to another request, a run or admission needs its own host decision. A
//! client stops its own work through the request handle instead.
use super::approval::{Plan, Reply, STALE};
use super::mcp::discovery::Discovery;
use super::runs::Child;
use super::watch::Listener;
use crate::timeline::Timeline;
use serde_json::{json, Value};

const ROWS: usize = 40;
/// The CLI's limit for one live-test plan.
pub(super) const PLAN: u64 = 1024 * 1024;
const CLOSED: &str = "Queue unavailable. Check the private state directory and scheduler policy.";
const MISSING: &str = "Request not found or already finished. List the queue again.";
const REJECTED: &str = "No confirmed change. List the queue before another request.";
pub(super) const CONTROLS: [&str; 2] = ["nativebuild_queue_control", "nativebuild_stop"];

/// Describe a tool with one closed object for each action.
pub(super) fn actions(name: &str, description: &str, choices: &[(&str, Value, &[&str])]) -> Value {
    let branches: Vec<_> = choices
        .iter()
        .map(|(action, fields, required)| {
            let mut fields = fields.clone();
            fields["action"] = json!({"type":"string","const":action});
            let names: Vec<_> = std::iter::once(&"action").chain(*required).collect();
            json!({"type":"object","additionalProperties":false,"properties":fields,"required":names})
        })
        .collect();
    json!({"name":name,"description":description,"inputSchema":{"type":"object","oneOf":branches}})
}

pub(super) fn tools() -> Vec<Value> {
    let project = json!({"type":"string"});
    let priority = json!({"type":"string","enum":["background","low","normal","high"]});
    let id = json!({"type":"integer","minimum":1,"maximum":i64::MAX});
    let key = json!({"type":"string","maxLength":80});
    vec![
        json!({"name":"nativebuild_queue",
            "description":"List shared work. Releases requests with no live owner. Set watch to wait for changes.",
            "inputSchema":{"type":"object","additionalProperties":false,
                "properties":{"watch":{"type":"boolean"}}}}),
        actions(
            "nativebuild_queue_control",
            "Explain a wait, or change shared work after host approval.",
            &[
                ("explain", json!({"request_id":id}), &["request_id"][..]),
                (
                    "cancel",
                    json!({"request_id":id,"request_key":key}),
                    &["request_id", "request_key"],
                ),
                (
                    "priority",
                    json!({"request_id":id,"priority":priority,"request_key":key}),
                    &["request_id", "priority", "request_key"],
                ),
                ("pause", json!({"request_key":key}), &["request_key"]),
                ("resume", json!({"request_key":key}), &["request_key"]),
            ],
        ),
        json!({"name":"nativebuild_stop",
            "description":"Stop an active run by run_id after host approval.",
            "inputSchema":{"type":"object","additionalProperties":false,
                "properties":{"run_id":{"type":"integer","minimum":i64::MIN,"maximum":i64::MAX},"request_key":key},
                "required":["run_id","request_key"]}}),
        actions(
            "nativebuild_scheduler",
            "Read shared slots, policy checks or a policy preview.",
            &[
                ("status", json!({"project":project}), &[][..]),
                ("doctor", json!({"project":project}), &[]),
                (
                    "config",
                    json!({"project":project,"task":{"type":"string"},"priority":priority,
                    "workers":{"type":"integer","minimum":1,"maximum":4}}),
                    &[],
                ),
                (
                    "rebalance",
                    json!({"document":{"type":"object",
                    "description":"Version 1 plan with optional history. At most 1 MiB."}}),
                    &["document"],
                ),
            ],
        ),
    ]
}

/// Name a configured checkout. Never identify any other one.
fn checkout(server: &Discovery, id: &Value) -> Value {
    server
        .roots()
        .find(|root| crate::workspace::project_id(root).is_ok_and(|known| *id == known))
        .map_or(json!("other"), |root| json!(root))
}

fn pick(row: &Value, keys: &[&str]) -> Value {
    keys.iter()
        .map(|k| (k.to_string(), row[*k].clone()))
        .collect()
}

fn request(server: &Discovery, row: &Value) -> Value {
    let mut result = pick(
        row,
        &[
            "request_id",
            "run_id",
            "status",
            "reason",
            "priority",
            "queued_ms",
            "elapsed_ms",
            "heavy",
            "full",
        ],
    );
    result["project"] = checkout(server, &row["project"]);
    result["task"] = server.task(&row["task"]);
    result
}

fn services(server: &Discovery, rows: &Value) -> Value {
    rows.as_array()
        .into_iter()
        .flatten()
        .take(ROWS)
        .map(|row| {
            let mut result = pick(
                row,
                &["phase", "millicores", "memory_mib", "exclusive_count"],
            );
            result["project"] = checkout(server, &row["checkout"]);
            result
        })
        .collect()
}

fn listing(server: &Discovery, raw: &Value) -> Reply<Value> {
    let rows = raw["requests"].as_array().ok_or(CLOSED)?;
    let mut result = json!({"paused":raw["paused"]==true,
        "requests":rows.iter().take(ROWS).map(|row| request(server,row)).collect::<Vec<_>>()});
    if rows.len() > ROWS {
        result["omitted"] = json!(rows.len() - ROWS);
    }
    if raw["services"].is_array() {
        result["services"] = services(server, &raw["services"]);
    }
    Ok(result)
}

fn read(server: &Discovery, args: &[&str]) -> Reply<Value> {
    let root = server.any_root()?;
    server.state(root, args, &[0]).map_err(|_| CLOSED)
}

/// At most one queue follower for each connection.
#[derive(Default)]
pub(super) struct Queue(Option<Listener>);

impl Queue {
    /// List shared work. With `watch`, wait briefly for the next change.
    pub fn call(&mut self, server: &Discovery, args: &Value) -> Reply<Value> {
        if args["watch"] != true {
            self.0 = None;
            return listing(server, &read(server, &["queue", "--json"])?);
        }
        if self.0.is_none() {
            let args = ["queue", "--json", "--watch"].map(String::from);
            self.0 = Some(Listener::new(Child::listen(
                server,
                server.any_root()?,
                &args,
            )?));
        }
        let follower = self.0.as_mut().unwrap();
        let updated = match follower.poll() {
            Ok(Some(event)) => {
                follower.latest = listing(server, &event)?;
                true
            }
            Ok(None) => false,
            Err(()) => {
                self.0 = None;
                return Err(CLOSED);
            }
        };
        let mut reply = follower.latest.clone();
        reply["updated"] = json!(updated);
        Ok(reply)
    }
}

pub(super) fn explain(server: &Discovery, args: &Value) -> Reply<Value> {
    let id = args["request_id"].to_string();
    let raw = server
        .state(
            server.any_root()?,
            &["queue", "--json", "explain", &id],
            &[0],
        )
        .map_err(|_| MISSING)?;
    let mut result = pick(
        &raw,
        &[
            "request_id",
            "run_id",
            "status",
            "reason",
            "blocking_request_ids",
        ],
    );
    result["task"] = server.task(&raw["task"]);
    if raw["blocking_services"].is_array() {
        result["blocking_services"] = services(server, &raw["blocking_services"]);
    }
    Ok(result)
}

/// Ask for a live-test split. The runner decides whether to use it.
fn rebalance(server: &Discovery, document: &Value) -> Reply<Value> {
    let input = document.to_string();
    if input.len() as u64 > PLAN {
        return Err("Live-test plan exceeds 1 MiB.");
    }
    let raw = server
        .send(server.any_root()?, &["scheduler", "rebalance"], input)
        .map_err(|_| "Plan refused. Check version 1, distinct file IDs, groups and timings.")?;
    let mut result = pick(&raw, &["reason", "before_ms", "after_ms", "plan"]);
    result["advisory"] = json!(true);
    result["estimated"] = json!(raw["after_ms"].is_u64());
    result["changed"] = json!(raw["plan"]["lanes"] != document["plan"]["lanes"]);
    Ok(result)
}

/// Report whether this request can exceed the ordinary size limit.
pub(super) fn carries_plan(request: &Value) -> bool {
    request["params"]["name"] == "nativebuild_scheduler"
        && request["params"]["arguments"]["action"] == "rebalance"
}

pub(super) fn scheduler(server: &Discovery, args: &Value) -> Reply<Value> {
    let action = args["action"].as_str().ok_or(CLOSED)?;
    if action == "rebalance" {
        return rebalance(server, &args["document"]);
    }
    let root = server.root(args["project"].as_str())?;
    if action != "config" {
        // The CLI exits with 1 after it reports a policy problem.
        let raw = server.state(root, &["scheduler", action, ".", "--json"], &[0, 1])?;
        let mut result = raw.clone();
        if let Some(fields) = result.as_object_mut() {
            fields.remove("summary");
        }
        if raw["services"].is_array() {
            result["services"] = services(server, &raw["services"]);
        }
        return Ok(result);
    }
    let mut argv = vec!["scheduler", "config", "."];
    let workers = args["workers"].to_string();
    for (flag, value) in [
        ("--task", args["task"].as_str()),
        ("--priority", args["priority"].as_str()),
        ("--workers", args.get("workers").map(|_| workers.as_str())),
    ] {
        if let Some(value) = value {
            argv.extend([flag, value]);
        }
    }
    let raw = server
        .state(root, &argv, &[0])
        .map_err(|_| "Policy preview refused. Check the task, limits and configuration.")?;
    // Report where a setting came from only if it is not a default.
    let sources: serde_json::Map<_, _> = raw["sources"]
        .as_object()
        .into_iter()
        .flatten()
        .filter(|(_, source)| **source != "default")
        .map(|(key, source)| (key.clone(), source.clone()))
        .collect();
    let mut task = pick(
        &raw["task"],
        &["estimated_memory_mib", "max_workers", "priority", "workers"],
    );
    task["name"] = server.task(&raw["task"]["name"]);
    task["exclusive_count"] = json!(raw["task"]["exclusive"].as_array().map_or(0, Vec::len));
    Ok(
        json!({"preview":true,"scheduler":raw["scheduler"],"project":raw["project"],"task":task,
        "sources":sources,"task_support":raw["task_support"]}),
    )
}

/// Describe one change to shared state. The same state must give the same plan.
pub(super) fn plan(server: &Discovery, name: &str, args: &Value) -> Reply<Plan> {
    let root = server.any_root()?;
    let queue = read(server, &["queue", "--json"])?;
    let rows = queue["requests"].as_array().ok_or(CLOSED)?;
    let stop = name == "nativebuild_stop";
    let action = if stop {
        "stop"
    } else {
        args["action"].as_str().ok_or(CLOSED)?
    };
    let mut argv = if stop {
        vec!["stop".to_owned()]
    } else {
        vec!["queue".into(), "--json".into(), action.into()]
    };
    let mut review = json!({"control":action,"catalog":server.fingerprint()});
    let target = if stop {
        let run = &args["run_id"];
        argv.push(run.to_string());
        review["effects"] = json!(["stop this run and its processes"]);
        Some(
            match rows
                .iter()
                .find(|row| row["run_id"] == *run && row["status"] == "running")
            {
                Some(row) => row.clone(),
                None => active(server, run).ok_or("Run not found or already finished.")?,
            },
        )
    } else if let Some(id) = args.get("request_id") {
        argv.push(id.to_string());
        if let Some(priority) = args["priority"].as_str() {
            argv.push(priority.into());
            review["new_priority"] = json!(priority);
            review["effects"] = json!(["change the order of waiting work"]);
        } else {
            review["effects"] = json!(["cancel this waiting request"]);
        }
        let row = rows
            .iter()
            .find(|row| row["request_id"] == *id)
            .ok_or(MISSING)?;
        if row["status"] != "queued" {
            return Err("This request is already active. Use nativebuild_stop with its run_id.");
        }
        Some(row.clone())
    } else {
        let paused = queue["paused"] == true;
        if paused == (action == "pause") {
            return Err("Admission is already in this state.");
        }
        review["scope"] = json!("every project that shares this queue");
        review["effects"] = json!([if paused {
            "admit waiting work again"
        } else {
            "hold all new work until someone resumes it"
        }]);
        None
    };
    if let Some(row) = target {
        let mut shown = pick(&row, &["request_id", "run_id", "priority"]);
        shown["task"] = server.task(&row["task"]);
        shown["project"] = checkout(server, &row["project"]);
        review["scope"] = json!(if shown["project"] == "other" {
            "another checkout"
        } else {
            "configured checkout"
        });
        review["target"] = shown;
    }
    review["arguments"] = json!(argv);
    Ok(Plan {
        root: root.to_owned(),
        task: action.to_owned(),
        args: argv,
        review,
        digest: None,
        inline: false,
    })
}

/// Find an active run that holds no scheduler slot.
fn active(server: &Discovery, run: &Value) -> Option<Value> {
    let home = crate::state_dir().ok()?;
    server.roots().find_map(|root| {
        let rows = Timeline::discovery_history(&home, root).ok()?;
        let row = rows.as_array()?.iter().find(|row| row["run_id"] == *run && row["status"] == "running")?;
        Some(json!({"run_id":run,"task":row["task"],"project":crate::workspace::project_id(root).ok()?}))
    })
}

/// Apply an approved change if its target is still the reviewed one.
pub(super) fn apply(server: &Discovery, name: &str, args: &Value, reviewed: &Plan) -> Reply<Value> {
    if plan(server, name, args).as_ref() != Ok(reviewed) {
        return Err(STALE);
    }
    // The CLI repeats the check for a waiting or active target in its transaction.
    let argv: Vec<_> = reviewed.args.iter().map(String::as_str).collect();
    let raw = server
        .state(&reviewed.root, &argv, &[0])
        .map_err(|_| REJECTED)?;
    Ok(match reviewed.task.as_str() {
        // The owner stops the process group. The run can still be ending.
        "stop" => json!({"run_id":raw["run_id"],"stop_requested":true,"run_status":raw["status"]}),
        _ => pick(&raw, &["request_id", "status", "priority", "paused"])
            .as_object()
            .unwrap()
            .iter()
            .filter(|(_, value)| !value.is_null())
            .map(|(key, value)| (key.clone(), value.clone()))
            .collect(),
    })
}
