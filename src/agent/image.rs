//! Container inventory, image plans, reviewed local builds and OCI checks.
//! Only `build` creates anything, after its own host decision. Nothing is pushed.
use super::approval::{Plan, Reply};
use super::mcp::discovery::Discovery;
use serde_json::{json, Value};
use std::path::Path;

pub(super) const TOOL: &str = "nativebuild_image";
pub(super) const TASK: &str = "image";
const ROWS: usize = 40;
const REFUSED: &str = "Image plan refused. Check the context, stage, platform and worker options.";
const BLOCKED: &str = "Image build blocked. Use the explain action to see the reason.";
const OUTPUT: &str =
    "Choose a new absolute output directory outside the context, in an existing directory.";
const INPUT: &str =
    "Image refused. Use an absolute OCI layout or tar path inside an authorized root.";
const CHANGED: &str =
    "Inventory unavailable or different from check_plan. Repeat without check_plan.";

pub(super) fn tool() -> Value {
    let text = json!({"type":"string"});
    let flag = json!({"type":"boolean"});
    let platform = json!({"type":"string","enum":["linux/arm64","linux/amd64"]});
    let worker = json!({"type":"string","enum":["docker","buildkit","apple"]});
    let explain = json!({"context":text,"platform":platform,"target":text,
        "mode":{"type":"string","enum":["native-only","auto"]},
        "worker":worker,"socket":text,"pull":flag,"no_cache":flag});
    let mut build = explain.clone();
    for (key, schema) in [
        ("output", text.clone()),
        ("request_key", json!({"type":"string","maxLength":80})),
        (
            "priority",
            json!({"type":"string","enum":["background","low","normal","high"]}),
        ),
        (
            "queue_timeout",
            json!({"type":"integer","minimum":1,"maximum":4294967295u32}),
        ),
        ("no_wait", flag),
    ] {
        build[key] = schema;
    }
    let mut tool = super::queue::actions(
        TOOL,
        "Inventory containers, explain or verify an image, or build one after host approval.",
        &[
            (
                "inventory",
                json!({"project":text,"worker":worker,"check_plan":text}),
                &[],
            ),
            ("explain", explain, &["context", "platform"]),
            (
                "verify",
                json!({"input":text,"platform":platform}),
                &["input", "platform"],
            ),
            (
                "build",
                build,
                &["context", "platform", "output", "request_key"],
            ),
        ],
    );
    tool["inputSchema"]["oneOf"][3]["not"] =
        json!({"anyOf":[{"required":["no_wait","queue_timeout"]}]});
    tool
}

/// Report whether this call needs a host decision.
pub(super) fn builds(name: &str, args: &Value) -> bool {
    name == TOOL && args["action"] == "build"
}

pub(super) fn read(server: &Discovery, args: &Value) -> Reply<Value> {
    match args["action"].as_str() {
        Some("inventory") => inventory(server, args),
        Some("explain") => {
            let root = server.root(args["context"].as_str())?;
            let raw = explain(server, root, args)?;
            Ok(json!({"plan":summary(&raw),"blocked":raw["blocked"],
                "requires_worker":raw["worker"] != "local"}))
        }
        Some("verify") => verify(server, args),
        _ => Err(REFUSED),
    }
}

fn inventory(server: &Discovery, args: &Value) -> Reply<Value> {
    let root = server.root(args["project"].as_str())?;
    let mut argv = vec!["inspect".to_owned(), ".".into(), "--containers".into()];
    for (key, flag) in [("worker", "--worker"), ("check_plan", "--check-plan")] {
        if let Some(value) = args[key].as_str() {
            argv.push(format!("{flag}={value}"));
        }
    }
    let argv: Vec<_> = argv.iter().map(String::as_str).collect();
    let raw = server.read(root, &argv).map_err(|_| CHANGED)?;
    let rows = raw["tasks"].as_array().ok_or(CHANGED)?;
    let tasks: Vec<Value> = rows
        .iter()
        .take(ROWS)
        .filter_map(Value::as_object)
        .map(|row| {
            // Omit empty lists. An absent field means nothing was found.
            row.iter()
                .filter(|(_, value)| value.as_array().is_none_or(|list| !list.is_empty()))
                .map(|(key, value)| (key.clone(), value.clone()))
                .collect()
        })
        .collect();
    let mut result = json!({"plan_digest":raw["plan_digest"],"docker_free":raw["docker_free"],
        "blockers":raw["blockers"],"tasks":tasks});
    if raw["worker"].is_object() {
        result["worker"] =
            json!({"provider":raw["worker"]["provider"],"found":raw["worker"]["found"]});
    }
    if rows.len() > ROWS {
        result["omitted_tasks"] = json!(rows.len() - ROWS);
    }
    Ok(result)
}

/// Plan arguments shared by `explain` and `build`.
fn options(args: &Value) -> Vec<String> {
    let mut argv = vec![];
    for key in ["target", "mode", "worker", "socket"] {
        if let Some(value) = args[key].as_str() {
            argv.push(format!("--{key}={value}"));
        }
    }
    for (key, flag) in [("pull", "--pull"), ("no_cache", "--no-cache")] {
        if args[key] == true {
            argv.push(flag.into());
        }
    }
    argv
}

fn explain(server: &Discovery, root: &Path, args: &Value) -> Reply<Value> {
    let platform = args["platform"].as_str().ok_or(REFUSED)?;
    let options = options(args);
    let mut argv = vec!["explain", ".", platform];
    argv.extend(options.iter().map(String::as_str));
    let raw = server.read_home(root, &argv).map_err(|_| REFUSED)?;
    server.root(root.to_str())?;
    Ok(raw)
}

/// Everything a reader needs to judge a build. The CLI digest stays here.
fn summary(raw: &Value) -> Value {
    let mut result = json!({});
    for key in [
        "platform", "target", "worker", "socket", "pull", "no_cache", "reason", "unknown",
    ] {
        result[key] = raw[key].clone();
    }
    let files = raw["context"]["files"]
        .as_array()
        .map_or(&[][..], Vec::as_slice);
    result["context"] = json!({"digest":raw["context"]["digest"],"bytes":raw["context"]["bytes"],
        "file_count":files.len(),"files":files.iter().take(ROWS).collect::<Vec<_>>()});
    if files.len() > ROWS {
        result["context"]["omitted_files"] = json!(files.len() - ROWS);
    }
    let identity = &raw["worker_identity"];
    if identity.is_object() {
        result["worker_cli"] = identity["cli"]["path"].clone();
        if raw["worker"] != "apple" {
            result["socket_found"] = json!(!identity["socket"].is_null());
        }
    }
    result
}

fn verify(server: &Discovery, args: &Value) -> Reply<Value> {
    let (Some(input), Some(platform)) = (args["input"].as_str(), args["platform"].as_str()) else {
        return Err(INPUT);
    };
    let input = Path::new(input);
    let path = input.canonicalize().map_err(|_| INPUT)?;
    if !input.is_absolute() || path != input || !server.inside_checkout(&path) {
        return Err(INPUT);
    }
    let argv = ["verify-image", path.to_str().ok_or(INPUT)?, platform];
    let mut result = server
        .read(server.any_root()?, &argv)
        .map_err(|_| "Verification failed. The image is invalid or has another platform.")?;
    result["verified"] = json!(true);
    Ok(result)
}

/// Bind the context, worker and destination of one build to a host decision.
pub(super) fn plan(server: &Discovery, args: &Value) -> Reply<Plan> {
    let root = server.root(args["context"].as_str())?;
    let output = Path::new(args["output"].as_str().ok_or(OUTPUT)?);
    let parent = output
        .parent()
        .filter(|_| output.is_absolute() && output.file_name().is_some())
        .and_then(|dir| dir.canonicalize().ok().filter(|real| real == dir))
        .ok_or(OUTPUT)?;
    if parent.starts_with(root) || output.symlink_metadata().is_ok() {
        return Err(OUTPUT);
    }
    let raw = explain(server, root, args)?;
    if !raw["blocked"].is_null() {
        return Err(BLOCKED);
    }
    let delegated = raw["worker"] != "local";
    let digest = raw["approval"].as_str().map(str::to_owned);
    if delegated != digest.is_some() {
        return Err(REFUSED);
    }
    let mut argv = vec![
        "build".to_owned(),
        ".".into(),
        args["platform"].as_str().ok_or(REFUSED)?.into(),
        output.to_str().ok_or(OUTPUT)?.into(),
    ];
    argv.extend(options(args));
    if let Some(priority) = args["priority"].as_str() {
        argv.push(format!("--priority={priority}"));
    }
    if let Some(seconds) = args["queue_timeout"].as_u64() {
        argv.push(format!("--queue-timeout={seconds}"));
    }
    if args["no_wait"] == true {
        argv.push("--no-wait".into());
    }
    let mut effects = vec!["create the output directory"];
    if delegated {
        effects.extend([
            "send the listed files to the worker",
            "run Dockerfile commands in the worker",
            "may download base images and dependencies",
            "may keep worker cache",
        ]);
    }
    if raw["worker"] == "apple" {
        effects.push("may start a Linux VM");
    }
    let review = json!({"project":root,"task":TASK,"output":output,"image":summary(&raw),
        "effects":effects,"pushes_image":false,"arguments":argv,"catalog":server.fingerprint()});
    if review.to_string().len() > 6000 {
        return Err("Review too large. Reduce the build context.");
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

/// The CLI prints one digest after it has verified and published the layout.
pub(super) fn outcome(plan: &Plan, raw: &[u8], code: i32) -> Option<Value> {
    let digest = std::str::from_utf8(raw).ok()?.strip_suffix('\n')?;
    let valid = digest.strip_prefix("sha256:").is_some_and(|hex| {
        hex.len() == 64
            && hex
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    });
    (code == 0 && valid).then(|| {
        json!({"task":TASK,"status":"passed","exit_code":0,"manifest_digest":digest,
            "output":plan.review["output"],"platform":plan.review["image"]["platform"],
            "worker":plan.review["image"]["worker"],"pending":["runtime","ci"]})
    })
}
