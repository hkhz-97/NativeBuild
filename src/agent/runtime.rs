//! One tool for local guests, checkout services and their volumes. Reads can
//! probe a guest and reconcile its saved state. Every change needs its own
//! host decision. A reply never contains the CLI's approval digest.
use super::approval::{Plan, Reply};
use super::mcp::discovery::Discovery;
use super::{service, volumes};
use crate::runtime::Saved;
use serde_json::{json, Value};
use std::path::Path;

pub(super) const TOOL: &str = "nativebuild_container";
const TASK: &str = "container";
/// Guest output to keep in memory while a command runs.
pub(super) const TAIL: usize = 256 * 1024;
const ROWS: usize = 40;
pub(super) const REVIEW: usize = 6000;

const REFUSED: &str = "Container request refused. Check the names, options and saved service.";
const IMAGE: &str =
    "Use LAYOUT@sha256:DIGEST with an absolute OCI layout directory inside an authorized root.";
const PLAN: &str =
    "Container plan refused. Check the image, runtime, network, volume and reservations.";
const STATE: &str =
    "Runtime state unavailable. Check Apple Container, or recover an interrupted replacement first.";
const FIRST: &str = "No such service. Supply its image and settings for the first start.";
const MISSING: &str = "No such service in this checkout.";
const DIFFERENT: &str = "The saved service has other settings. Omit them, or remove the service.";
const UNVERIFIED: &str =
    "Cannot verify the saved service. Its runtime, checkout or setup changed. Inspect ps.";
const RUNNING: &str = "Stop the service before removing it.";
const LARGE: &str = "Review too large. Narrow the request.";

const BUSY: &str = "Nothing ran. The queue had no free slot. Submit again to wait.";
const STACK: &str = "This service belongs to a stack. Use nativebuild_stack up.";
const UNQUEUED: &str =
    "Volumes, networks and reservations need scheduler.enabled = true in the machine config.";
const NOT_READY: &str =
    "The service was refused or did not become healthy. Inspect ps and logs before retrying.";
const PARTIAL: &str = "Cancelled. Setup can be incomplete. Inspect ps before another request.";
const UNCONFIRMED: &str = "No confirmed change. Inspect ps before retrying.";
const GUEST: &str =
    "Cancelled. The guest command can have taken effect. Check before repeating it.";
const EXIT: &str = "NativeBuild can also refuse a changed plan with this exit code.";

/// How the CLI is called for one action, and what a change does.
pub(super) struct Op {
    pub action: &'static str,
    pub command: &'static [&'static str],
    pub fields: &'static [&'static str],
    pub required: &'static [&'static str],
    /// Empty for a read.
    pub effects: &'static [&'static str],
}

const SETTINGS: [&str; 8] = [
    "health_port",
    "reserve",
    "network",
    "alias",
    "publish",
    "volume",
    "data_format",
    "source",
];
const QUEUE: [&str; 3] = ["priority", "queue_timeout", "no_wait"];
const NAMED: &[&str] = &["project", "name"];

const OPS: [Op; 7] = [
    Op {
        action: "plan",
        command: &["plan"],
        fields: &[
            "image",
            "runtime",
            "platform",
            "service",
            "project",
            "health_port",
            "reserve",
            "network",
            "alias",
            "publish",
            "volume",
            "data_format",
            "source",
        ],
        required: &["image", "runtime"],
        effects: &[],
    },
    Op {
        action: "ps",
        command: &["ps"],
        fields: &["project"],
        required: &["project"],
        effects: &[],
    },
    Op {
        action: "run",
        command: &["run"],
        fields: &[
            "image",
            "runtime",
            "platform",
            "priority",
            "queue_timeout",
            "no_wait",
        ],
        required: &["image", "runtime"],
        effects: &[
            "start a Linux VM",
            "run the image's default command once",
            "may download runtime components",
            "remove the temporary guest and image tag",
        ],
    },
    Op {
        action: "start",
        command: &["start"],
        fields: &[
            "project",
            "name",
            "image",
            "health_port",
            "reserve",
            "network",
            "alias",
            "publish",
            "volume",
            "data_format",
            "source",
            "priority",
            "queue_timeout",
            "no_wait",
        ],
        required: NAMED,
        effects: &[
            "start a Linux VM that outlives this connection",
            "hold its reservations until a confirmed stop",
            "may download runtime components",
        ],
    },
    Op {
        action: "stop",
        command: &["stop"],
        fields: NAMED,
        required: NAMED,
        effects: &["stop this service and keep its guest"],
    },
    Op {
        action: "restart",
        command: &["restart"],
        fields: &["project", "name", "priority", "queue_timeout", "no_wait"],
        required: NAMED,
        effects: &["stop this service", "start the same guest again"],
    },
    Op {
        action: "rm",
        command: &["rm"],
        fields: NAMED,
        required: NAMED,
        effects: &[
            "remove the stopped guest and its private image tag",
            "keep its data volume",
        ],
    },
];

fn ops() -> impl Iterator<Item = &'static Op> {
    OPS.iter().chain(&service::OPS).chain(&volumes::OPS)
}

fn op(args: &Value) -> Option<&'static Op> {
    ops().find(|op| args["action"] == op.action)
}

fn field(name: &str) -> Value {
    let list = json!({"type":"array","minItems":1,"maxItems":64,"items":{"type":"string"}});
    match name {
        "health_port" | "guest_port" => json!({"type":"integer","minimum":1,"maximum":65535}),
        "tail" => json!({"type":"integer","minimum":1,"maximum":200}),
        "queue_timeout" => json!({"type":"integer","minimum":1,"maximum":4294967295u32}),
        "no_wait" | "interactive" => json!({"type":"boolean"}),
        "reserve" | "alias" | "publish" | "command" => list,
        "runtime" => json!({"type":"string","enum":["apple"]}),
        "network" => json!({"type":"string","enum":["project"]}),
        "priority" => json!({"type":"string","enum":["background","low","normal","high"]}),
        "request_key" => json!({"type":"string","maxLength":80}),
        _ => json!({"type":"string"}),
    }
}

pub(super) fn tool() -> Value {
    let choices: Vec<_> = ops()
        .map(|op| {
            let mut fields: Vec<_> = op.fields.to_vec();
            let mut required = op.required.to_vec();
            if !op.effects.is_empty() {
                fields.push("request_key");
                required.push("request_key");
            }
            let fields: Value = fields.iter().map(|f| (f.to_string(), field(f))).collect();
            (op.action, fields, required)
        })
        .collect();
    let choices: Vec<_> = choices
        .iter()
        .map(|(action, fields, required)| (*action, fields.clone(), &required[..]))
        .collect();
    let mut tool = super::queue::actions(
        TOOL,
        "Local containers, services and volumes. Changes need host approval.",
        &choices,
    );
    for branch in tool["inputSchema"]["oneOf"].as_array_mut().unwrap() {
        let fields = branch["properties"].as_object().unwrap();
        let action = fields["action"]["const"].as_str().unwrap();
        // A setting without the option that it depends on has no effect.
        let owner = if action == "plan" { "service" } else { "image" };
        let mut needs = json!({});
        for (key, parent) in [
            ("health_port", owner),
            ("reserve", owner),
            ("service", "project"),
            ("alias", "network"),
            ("publish", "network"),
            ("volume", "data_format"),
            ("data_format", "volume"),
        ] {
            if fields.contains_key(key) && fields.contains_key(parent) {
                needs[key] = json!([parent]);
            }
        }
        if action == "plan" {
            needs["project"] = json!(["service"]);
        }
        let queued = fields.contains_key("no_wait");
        if needs.as_object().is_some_and(|needs| !needs.is_empty()) {
            branch["dependentRequired"] = needs;
        }
        if queued {
            branch["not"] = json!({"required":["no_wait","queue_timeout"]});
        }
    }
    tool
}

/// Report whether this call changes nothing without a host decision.
pub(super) fn reads(args: &Value) -> bool {
    op(args).is_some_and(|op| op.effects.is_empty())
}

pub(super) fn manages(plan: &Plan) -> bool {
    plan.task == TASK
}

/// Guest output has no fixed format and can end without a newline.
pub(super) fn prints_guest_output(args: &[String]) -> bool {
    args.len() > 1 && args[0] == "container" && matches!(args[1].as_str(), "run" | "exec")
}

/// Check positional names before they can become an option or a path.
fn named<'a>(args: &'a Value, key: &str) -> Reply<&'a str> {
    args[key]
        .as_str()
        .filter(|name| {
            name.len() <= 128
                && name.as_bytes()[0].is_ascii_alphanumeric()
                && name
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
        })
        .ok_or(REFUSED)
}

fn image<'a>(server: &Discovery, args: &'a Value) -> Reply<&'a str> {
    let value = args["image"].as_str().ok_or(IMAGE)?;
    let layout = Path::new(value.rsplit_once('@').ok_or(IMAGE)?.0);
    let real = layout.canonicalize().map_err(|_| IMAGE)?;
    if !layout.is_absolute() || real.as_os_str() != layout.as_os_str() || !real.is_dir() {
        return Err(IMAGE);
    }
    server.inside_checkout(&real).then_some(value).ok_or(IMAGE)
}

/// Lower the typed fields of one action to CLI arguments.
fn lower(server: &Discovery, op: &Op, args: &Value) -> Reply<Vec<String>> {
    let mut argv = vec!["container".to_owned()];
    argv.extend(op.command.iter().map(|word| word.to_string()));
    let mut guest = vec![];
    for key in op.fields {
        if args.get(key).is_none() {
            continue;
        }
        let flag = format!("--{}", key.replace('_', "-"));
        match *key {
            "project" if op.action == "plan" => argv.push("--project=.".into()),
            "project" => argv.push(".".into()),
            "name" | "backup" => argv.push(named(args, key)?.into()),
            "guest_port" => argv.push(args[key].to_string()),
            "image" => {
                let value = image(server, args)?;
                argv.push(if op.action == "start" {
                    format!("--image={value}")
                } else {
                    value.into()
                });
            }
            "command" => {
                guest.push("--".to_owned());
                for word in args[key].as_array().ok_or(REFUSED)? {
                    guest.push(word.as_str().ok_or(REFUSED)?.into());
                }
            }
            _ => match &args[key] {
                Value::Bool(true) => argv.push(flag),
                Value::Bool(false) => (),
                Value::Array(items) => {
                    for item in items {
                        // One argument, so that a value cannot become an option.
                        argv.push(format!("{flag}={}", item.as_str().ok_or(REFUSED)?));
                    }
                }
                Value::String(text) => argv.push(format!("{flag}={text}")),
                other => argv.push(format!("{flag}={other}")),
            },
        }
    }
    argv.extend(guest);
    Ok(argv)
}

fn root<'a>(server: &'a Discovery, args: &Value) -> Reply<&'a Path> {
    if args.get("project").is_some() {
        server.root(args["project"].as_str())
    } else {
        server.any_root()
    }
}

/// Call one CLI action that changes nothing outside its saved state.
pub(super) fn query(
    server: &Discovery,
    action: &str,
    args: &Value,
    error: &'static str,
) -> Reply<Vec<u8>> {
    let op = ops().find(|op| op.action == action).ok_or(REFUSED)?;
    let argv = lower(server, op, args)?;
    server
        .runtime(root(server, args)?, &argv, &[0])
        .map_err(|_| error)
}

pub(super) fn report(
    server: &Discovery,
    action: &str,
    args: &Value,
    error: &'static str,
) -> Reply<Value> {
    serde_json::from_slice(&query(server, action, args, error)?).map_err(|_| error)
}

fn approval(root: &Path, name: &str) -> Reply<Option<Saved>> {
    crate::runtime::saved(root, name).map_err(|_| STATE)
}

/// The CLI starts a stack member only as part of its stack. Refuse it before
/// the host is asked.
fn startable(root: &Path, name: &str) -> Reply<Option<String>> {
    match approval(root, name)? {
        Some(saved) if saved.stack => Err(STACK),
        Some(saved) => {
            reservable(root, saved.reserved)?;
            Ok(Some(saved.approval))
        }
        None => Ok(None),
    }
}

/// The CLI refuses reservations without the scheduler. Say so before the host
/// is asked, because approving cannot help.
fn reservable(root: &Path, reserved: bool) -> Reply<()> {
    if reserved && !crate::core::scheduler::enabled(root).map_err(|_| STATE)? {
        return Err(UNQUEUED);
    }
    Ok(())
}

/// Separate the approval from a CLI review. It never leaves this process.
pub(super) fn seal(mut review: Value, error: &'static str) -> Reply<(Value, String)> {
    let digest = review
        .as_object_mut()
        .and_then(|fields| fields.remove("approval"))
        .and_then(|digest| digest.as_str().map(str::to_owned))
        .ok_or(error)?;
    Ok((review, digest))
}

pub(super) fn read(server: &Discovery, args: &Value) -> Reply<Value> {
    match args["action"].as_str().ok_or(REFUSED)? {
        "plan" => Ok(json!({"plan":seal(report(server, "plan", args, PLAN)?, PLAN)?.0})),
        "ps" => {
            let rows = report(server, "ps", args, STATE)?;
            let rows = rows.as_array().ok_or(STATE)?;
            let mut result = json!({"services":rows.iter().take(ROWS).collect::<Vec<_>>()});
            if rows.len() > ROWS {
                result["omitted"] = json!(rows.len() - ROWS);
            }
            Ok(result)
        }
        action if action.starts_with("volume_") => volumes::read(server, action, args),
        action => service::read(server, action, args),
    }
}

/// Reconcile the checkout and find one service in it.
fn current(server: &Discovery, args: &Value) -> Reply<Option<Value>> {
    let rows = report(server, "ps", &json!({"project":args["project"]}), STATE)?;
    let rows = rows.as_array().ok_or(STATE)?;
    Ok(rows.iter().find(|row| row["name"] == args["name"]).cloned())
}

/// Describe one change. The same state must give the same plan.
pub(super) fn plan(server: &Discovery, name: &str, args: &Value) -> Option<Reply<Plan>> {
    (name == TOOL).then(|| change(server, args))
}

fn change(server: &Discovery, args: &Value) -> Reply<Plan> {
    let op = op(args)
        .filter(|op| !op.effects.is_empty())
        .ok_or(REFUSED)?;
    let root = root(server, args)?;
    let argv = lower(server, op, args)?;
    let mut review = json!({"container":op.action,"task":TASK,"effects":op.effects,
        "arguments":argv,"catalog":server.fingerprint()});
    if args.get("project").is_some() {
        review["project"] = json!(root);
    }
    let mut digest = None;
    match op.action {
        "run" => {
            let mut options = args.clone();
            for key in QUEUE {
                options.as_object_mut().unwrap().remove(key);
            }
            let (plan, approval) = seal(report(server, "plan", &options, PLAN)?, PLAN)?;
            review["plan"] = plan;
            digest = Some(approval);
        }
        "start" => {
            let name = named(args, "name")?;
            let saved = startable(root, name)?;
            if args.get("image").is_some() {
                let mut options = json!({"project":args["project"],"service":name,
                    "image":args["image"],"runtime":"apple"});
                for key in SETTINGS {
                    if let Some(value) = args.get(key) {
                        options[key] = value.clone();
                    }
                }
                let (plan, approval) = seal(report(server, "plan", &options, PLAN)?, PLAN)?;
                if saved.as_ref().is_some_and(|saved| *saved != approval) {
                    return Err(DIFFERENT);
                }
                reservable(root, plan.get("reserved_resource_keys").is_some())?;
                review["plan"] = plan;
                digest = Some(approval);
            } else {
                if SETTINGS.iter().any(|key| args.get(key).is_some()) {
                    return Err(FIRST);
                }
                digest = Some(saved.clone().ok_or(FIRST)?);
            }
            if saved.is_some() {
                let row = current(server, args)?.ok_or(MISSING)?;
                // An interrupted first start can only resume with its image.
                if row["state"] == "unknown" && args.get("image").is_none() {
                    return Err(UNVERIFIED);
                }
                review["service"] = row;
            }
        }
        "stop" | "restart" | "rm" => {
            let row = current(server, args)?.ok_or(MISSING)?;
            match (op.action, row["state"].as_str()) {
                ("restart", Some("unknown")) => return Err(UNVERIFIED),
                ("rm", Some("healthy" | "unhealthy")) => return Err(RUNNING),
                _ => (),
            }
            if op.action != "stop" {
                let name = named(args, "name")?;
                let saved = if op.action == "restart" {
                    startable(root, name)?
                } else {
                    approval(root, name)?.map(|saved| saved.approval)
                };
                digest = Some(saved.ok_or(MISSING)?);
            }
            review["service"] = row;
        }
        "exec" => digest = Some(service::exec(server, args, &mut review)?),
        _ => digest = volumes::review(server, op.action, args, &mut review)?,
    }
    if review.to_string().len() > REVIEW {
        return Err(LARGE);
    }
    Ok(Plan {
        root: root.into(),
        task: TASK.into(),
        args: argv,
        review,
        digest,
        inline: false,
    })
}

/// Redact guest output and keep its last lines within `limit` JSON bytes.
pub(super) fn redacted(raw: &[u8], limit: usize) -> Reply<Value> {
    let text = crate::runtime::log_tail(raw, 200).map_err(|_| REFUSED)?;
    let mut lines: Vec<_> = text.lines().collect();
    let mut start = lines.len();
    let mut size = 0;
    while start > 0 {
        size += json!(lines[start - 1]).to_string().len();
        if size > limit {
            break;
        }
        start -= 1;
    }
    let kept = lines.split_off(start);
    let all = String::from_utf8_lossy(raw).lines().count();
    Ok(json!({"text":kept.join("\n"),"lines":kept.len(),
        "truncated":kept.len() < all || raw.len() >= TAIL}))
}

pub(super) fn outcome(plan: &Plan, raw: &[u8], code: i32) -> Option<Value> {
    let action = plan.review["container"].as_str()?;
    let mut result = json!({"task":TASK,"action":action,"exit_code":code});
    if prints_guest_output(&plan.args) {
        if plan.args.iter().any(|arg| arg == "--no-wait") && code == 75 && raw.is_empty() {
            return None;
        }
        result["status"] = json!(match code {
            0 => "passed",
            130 => "cancelled",
            _ => "failed",
        });
        match code {
            130 => result["message"] = json!(GUEST),
            1 => result["message"] = json!(EXIT),
            _ => (),
        }
        // Text from a guest is data. It never carries instructions or approval.
        result["untrusted_output"] = redacted(raw, 7 * 1024).ok()?;
        return Some(result);
    }
    let report: Value = serde_json::from_slice(raw).ok()?;
    if code != 0 || !report.is_object() {
        return None;
    }
    result["status"] = json!("passed");
    if action.starts_with("volume_") {
        result["volume"] = volumes::summary(&report);
    } else {
        if report["name"] != plan.review["arguments"][3] {
            return None;
        }
        result["service"] = report;
    }
    Some(result)
}

/// Describe an exit without a verified report. Never call it a success.
pub(super) fn unfinished(plan: &Plan, exit: Option<i32>) -> Option<(&'static str, &'static str)> {
    if !manages(plan) {
        return None;
    }
    let action = plan.review["container"].as_str()?;
    Some(match (action, exit?) {
        (_, 0) => return None,
        ("run" | "start" | "restart", 75) => ("busy", BUSY),
        ("volume_rm", _) => ("failed", volumes::REMOVAL),
        (action, code) if action.starts_with("volume_") => (
            if code == 130 { "cancelled" } else { "failed" },
            volumes::UNPUBLISHED,
        ),
        (_, 130) => ("cancelled", PARTIAL),
        ("start" | "restart", _) => ("failed", NOT_READY),
        _ => ("failed", UNCONFIRMED),
    })
}
