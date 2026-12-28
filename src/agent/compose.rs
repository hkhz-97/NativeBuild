//! Offline Compose previews. A preview starts nothing, contacts no registry
//! and grants no permission. The stack module applies a reviewed recovery.
use super::approval::Reply;
use super::mcp::discovery::{relative, Discovery};
use serde_json::{json, Value};
use std::path::Path;

const REFUSED: &str =
    "Preview refused. Check the Compose files, names and checkout-relative paths.";
const BLOCKERS: usize = 40;

pub(super) fn tool() -> Value {
    let list = json!({"type":"array","minItems":1,"maxItems":64,"items":{"type":"string"}});
    super::queue::actions(
        "nativebuild_compose",
        "Preview a stack offline, or recover a replacement after host approval.",
        &[
            (
                "plan",
                json!({"project":{"type":"string"},"files":list,"env_files":list,"profiles":list,"services":list}),
                &[],
            ),
            (
                "recover",
                json!({"project":{"type":"string"},"service":{"type":"string"},
                    "request_key":{"type":"string","maxLength":80}}),
                &["project", "service", "request_key"],
            ),
        ],
    )
}

/// Arguments that select the same part of a stack for a preview or a change.
pub(super) fn selection(root: &Path, args: &Value) -> Reply<Vec<String>> {
    let mut argv = vec![];
    for (key, flag) in [
        ("files", "--file"),
        ("env_files", "--env-file"),
        ("profiles", "--profile"),
        ("services", "--service"),
    ] {
        for item in args[key].as_array().into_iter().flatten() {
            let value = item.as_str().ok_or(REFUSED)?;
            if key.ends_with("files") {
                relative(root, value)?;
            }
            // One argument, so that a name can never become another option.
            argv.push(format!("{flag}={value}"));
        }
    }
    Ok(argv)
}

pub(super) fn plan(server: &Discovery, args: &Value) -> Reply<Value> {
    let root = server.root(args["project"].as_str())?;
    let mut argv = vec!["compose".to_owned(), "plan".into(), ".".into()];
    argv.extend(selection(root, args)?);
    let argv: Vec<_> = argv.iter().map(String::as_str).collect();
    // The CLI exits with 1 after it reports blockers.
    let raw = server.report(root, &argv, &[0, 1]).map_err(|_| REFUSED)?;
    server.root(root.to_str())?;
    let mut result = json!({});
    for key in [
        "compatible",
        "files",
        "order",
        "inactive_services",
        "required_approvals",
        "missing_capabilities",
    ] {
        result[key] = raw[key].clone();
    }
    for key in ["blockers", "inactive_blockers"] {
        let rows = raw[key].as_array().ok_or(REFUSED)?;
        result[key] = rows.iter().take(BLOCKERS).cloned().collect();
        if rows.len() > BLOCKERS {
            result[format!("omitted_{key}")] = json!(rows.len() - BLOCKERS);
        }
    }
    result["executable"] = json!(false);
    // Service settings are long. Show them only for services named by the caller.
    if let Some(names) = args["services"].as_array() {
        result["services"] = names
            .iter()
            .filter_map(Value::as_str)
            .map(|name| (name.to_owned(), raw["services"][name].clone()))
            .collect();
    }
    Ok(result)
}
