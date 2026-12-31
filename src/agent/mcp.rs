//! MCP 2025-11-25 over newline-delimited JSON-RPC. A connection has no
//! implicit authority. Project tasks require a separate host decision.
pub(super) mod discovery;
use super::compose;
use super::image;
use super::queue::{self, Queue};
use super::runtime;
use super::stack;
use super::{runs::Runs, watch::Events};
use std::sync::Arc;

use crate::R;
use discovery::Discovery;
use serde_json::{json, Value};
use std::io::{self, BufRead, Read, Write};
use std::path::PathBuf;

const VERSION: &str = "2025-11-25";
const MAX_FRAME: u64 = 64 * 1024;
const MAX_RESULT: usize = 16 * 1024;

fn tools() -> Value {
    fn tool(name: &str, description: &str, properties: Value) -> Value {
        json!({"name":name,"description":description,
            "annotations":{"readOnlyHint":true},
            "inputSchema":{"type":"object","properties":properties,"additionalProperties":false}})
    }
    let project = json!({"type":"string"});
    let mut inspect = tool(
        "nativebuild_inspect",
        "List eligible tasks and source hashes. No approvals.",
        json!({"project":project,"workers":{"type":"integer","minimum":1,"maximum":4},
              "repeat":{"type":"integer","minimum":2,"maximum":16}}),
    );
    inspect["inputSchema"]["not"] = json!({"required":["workers","repeat"]});
    let mut result = json!({"tools":[
        tool("nativebuild_discover","Read the catalog identity, or every option of one tool. Listed inputs are partial. Omit project to use the current one.",json!({"tool":{"type":"string"}})),
        inspect,
        tool("nativebuild_affected_tests","Suggest tests for relative changed paths. Advisory only.",
             json!({"project":project,"changed":{"type":"array","maxItems":256,"items":{"type":"string"}}})),
        tool("nativebuild_events","Follow advisory test suggestions. Omit watch to stop.",json!({"project":project,"watch":{"type":"boolean"}})),
        tool("nativebuild_history","Read up to five recent runs. Running status is a snapshot.",json!({"project":project}))
    ]});
    result["tools"].as_array_mut().unwrap().extend(
        super::runs::tools()
            .into_iter()
            .chain(queue::tools())
            .chain([
                compose::tool(),
                image::tool(),
                runtime::tool(),
                stack::tool(),
            ]),
    );
    result
}

// Fields that agents need for ordinary requests. The rest is on demand.
const CORE: [&str; 8] = [
    "run_id",
    "project",
    "context",
    "task",
    "action",
    "file",
    "handle",
    "request_key",
];

/// Shorten the listed schemas. Calls are still checked against the full one.
fn listing(full: &Value) -> Value {
    let mut listing = full.clone();
    for tool in listing["tools"].as_array_mut().unwrap() {
        let schema = &mut tool["inputSchema"];
        if let Some(branches) = schema["oneOf"].as_array() {
            // List the actions and leave the fields of each one on demand.
            let actions: Vec<_> = branches
                .iter()
                .map(|branch| &branch["properties"]["action"]["const"])
                .collect();
            *schema = json!({"type":"object","required":["action"],
                "properties":{"action":{"type":"string","enum":actions}}});
            continue;
        }
        let dependent = schema["dependentRequired"].clone();
        let fields = schema["properties"].as_object_mut().unwrap();
        // Short schemas list every field.
        if fields.len() >= 5 {
            fields.retain(|name, _| CORE.contains(&name.as_str()) && dependent.get(name).is_none());
        }
        if let Some(task) = fields.get_mut("task") {
            *task = json!({"type":"string"});
        }
        for field in fields.values_mut().filter_map(Value::as_object_mut) {
            for bound in ["minimum", "maximum", "maxLength", "minItems", "maxItems"] {
                field.remove(bound);
            }
        }
        let schema = schema.as_object_mut().unwrap();
        for rule in ["additionalProperties", "not", "dependentRequired"] {
            schema.remove(rule);
        }
    }
    listing
}

// Enforce the closed subset even for clients without JSON Schema validation.
fn valid(schema: &Value, args: &Value) -> bool {
    let Some(fields) = args.as_object() else {
        return false;
    };
    if let Some(branches) = schema["oneOf"].as_array() {
        return branches
            .iter()
            .find(|branch| branch["properties"]["action"]["const"] == args["action"])
            .is_some_and(|branch| valid(branch, args));
    }
    let missing = |key: &Value| key.as_str().is_none_or(|k| !fields.contains_key(k));
    if schema["required"]
        .as_array()
        .is_some_and(|required| required.iter().any(missing))
    {
        return false;
    }
    // A conflict is one forbidden pair, or a list of them under anyOf.
    let banned = &schema["not"];
    let pairs = banned["anyOf"].as_array().into_iter().flatten();
    for pair in std::iter::once(banned).chain(pairs) {
        if pair["required"]
            .as_array()
            .is_some_and(|pair| !pair.iter().any(missing))
        {
            return false;
        }
    }
    fields.iter().all(|(key, value)| {
        let field = &schema["properties"][key];
        if field.get("const").is_some_and(|v| v != value)
            || field["enum"]
                .as_array()
                .is_some_and(|choices| !choices.contains(value))
            || schema["dependentRequired"][key]
                .as_array()
                .is_some_and(|requires| requires.iter().any(missing))
        {
            return false;
        }
        match field["type"].as_str() {
            Some("boolean") => value.is_boolean(),
            Some("string") => value.as_str().is_some_and(|s| {
                !s.is_empty()
                    && s.len() <= field["maxLength"].as_u64().unwrap_or(4096) as usize
                    && !s.contains(char::is_control)
            }),
            Some("integer") => value.as_i64().is_some_and(|n| {
                (field["minimum"].as_i64().unwrap()..=field["maximum"].as_i64().unwrap())
                    .contains(&n)
            }),
            Some("object") => value.is_object(),
            Some("array") => value.as_array().is_some_and(|a| {
                a.len() >= field["minItems"].as_u64().unwrap_or(0) as usize
                    && a.len() <= field["maxItems"].as_u64().unwrap() as usize
                    && a.iter().all(Value::is_string)
            }),
            _ => false,
        }
    })
}

fn failure(id: &Value, code: i32, message: &str) -> Value {
    json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":message}})
}

fn result(reply: Result<Value, &str>) -> Value {
    let message = match reply {
        Ok(value) => {
            let text = value.to_string();
            if text.len() <= MAX_RESULT {
                return json!({"content":[{"type":"text","text":text}],"structuredContent":value});
            }
            "Discovery result too large. Narrow the request."
        }
        Err(reason) => reason,
    };
    json!({"isError":true,"content":[{"type":"text","text":message}]})
}

#[derive(PartialEq)]
enum Phase {
    New,
    AwaitingReady,
    Ready,
}

struct Connection {
    phase: Phase,
    tools: Value,
    discovery: Arc<Discovery>,
    runs: Runs,
    events: Events,
    queue: Queue,
}

impl Connection {
    fn handle(&mut self, request: Value) -> Option<Value> {
        let id = &request["id"];
        if request["jsonrpc"] != "2.0"
            || !request["method"].is_string()
            || (request.get("id").is_some() && !(id.is_string() || id.is_i64() || id.is_u64()))
        {
            return Some(failure(&Value::Null, -32600, "Invalid request"));
        }
        let method = request["method"].as_str().unwrap();
        let params = &request["params"];
        if id.is_null() {
            if method == "notifications/initialized" && self.phase == Phase::AwaitingReady {
                self.phase = Phase::Ready;
            }
            return None;
        }
        let invalid = || {
            Some(failure(
                id,
                -32602,
                "Invalid parameters. Read this tool in nativebuild_discover.",
            ))
        };
        if request.get("params").is_some() && !params.is_object() {
            return invalid();
        }
        let response = match method {
            "ping" => json!({}),
            "initialize" if self.phase == Phase::New => {
                if !params["protocolVersion"].is_string()
                    || !params["capabilities"].is_object()
                    || !params["clientInfo"]["name"].is_string()
                    || !params["clientInfo"]["version"].is_string()
                {
                    return invalid();
                }
                self.phase = Phase::AwaitingReady;
                json!({"protocolVersion":VERSION,"capabilities":{"tools":{}},
                    "serverInfo":{"name":"nativebuild","version":env!("CARGO_PKG_VERSION")}})
            }
            "initialize" => return Some(failure(id, -32600, "Already initialized")),
            _ if self.phase != Phase::Ready => {
                return Some(failure(id, -32002, "Initialize this connection first."))
            }
            "tools/list" => {
                if params.get("cursor").is_some() {
                    return invalid();
                }
                if let Err(message) = self.discovery.current() {
                    return Some(failure(id, -32001, message));
                }
                listing(&self.tools)
            }
            "tools/call" => {
                let Some(name) = params["name"].as_str() else {
                    return invalid();
                };
                let Some(tool) = self.tools["tools"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .find(|t| t["name"] == name)
                else {
                    return invalid();
                };
                let mut args = params.get("arguments").cloned().unwrap_or(json!({}));
                // A disabled flag is the same request as an absent one.
                if let Some(fields) = args.as_object_mut() {
                    let schema = &tool["inputSchema"]["properties"];
                    fields.retain(|key, value| {
                        *value != false || schema[key.as_str()]["type"] != "boolean"
                    });
                }
                let args = &args;
                if !valid(&tool["inputSchema"], args) {
                    return invalid();
                }
                result(match name {
                    "nativebuild_discover" if args.get("tool").is_some() => self.tools["tools"]
                        .as_array()
                        .unwrap()
                        .iter()
                        .find(|tool| tool["name"] == args["tool"])
                        .map(|tool| json!({"name":tool["name"],"inputSchema":tool["inputSchema"]}))
                        .ok_or("Unknown tool. Check tools/list."),
                    "nativebuild_events" => self.events.call(&self.discovery, args),
                    "nativebuild_queue" => self.queue.call(&self.discovery, args),
                    image::TOOL if !image::builds(name, args) => image::read(&self.discovery, args),
                    runtime::TOOL if runtime::reads(args) => runtime::read(&self.discovery, args),
                    "nativebuild_compose" if args["action"] == "plan" => {
                        compose::plan(&self.discovery, args)
                    }
                    "nativebuild_scheduler" => queue::scheduler(&self.discovery, args),
                    "nativebuild_queue_control" if args["action"] == "explain" => {
                        queue::explain(&self.discovery, args)
                    }
                    "nativebuild_discover"
                    | "nativebuild_inspect"
                    | "nativebuild_history"
                    | "nativebuild_affected_tests" => self.discovery.call(name, args),
                    "nativebuild_request" => self.runs.request(args),
                    _ => self.runs.submit(&self.discovery, name, args),
                })
            }
            _ => return Some(failure(id, -32601, "Method not found")),
        };
        Some(json!({"jsonrpc":"2.0","id":id,"result":response}))
    }
}

pub fn run(roots: Vec<PathBuf>, current: bool) -> R<u8> {
    let mut connection = Connection {
        phase: Phase::New,
        tools: tools(),
        discovery: Arc::new(Discovery::open(roots, current)?),
        runs: Runs::default(),
        events: Events::default(),
        queue: Queue::default(),
    };
    let mut input = io::stdin().lock();
    let mut output = io::stdout().lock();
    let mut frame = Vec::new();
    loop {
        frame.clear();
        let count = input
            .by_ref()
            .take(MAX_FRAME + queue::PLAN + 1)
            .read_until(b'\n', &mut frame)?;
        if count == 0 {
            break;
        }
        let response = if count as u64 > MAX_FRAME + queue::PLAN {
            if !frame.ends_with(b"\n") {
                input.skip_until(b'\n')?;
            }
            Some(failure(
                &Value::Null,
                -32600,
                "Request exceeds the size limit",
            ))
        } else {
            match serde_json::from_slice(&frame) {
                // Only a live-test plan needs more than an ordinary request.
                Ok(value) if count as u64 > MAX_FRAME && !queue::carries_plan(&value) => {
                    Some(failure(&Value::Null, -32600, "Request exceeds 64 KiB"))
                }
                Ok(value) => connection.handle(value),
                Err(_) if count as u64 > MAX_FRAME => {
                    Some(failure(&Value::Null, -32600, "Request exceeds 64 KiB"))
                }
                Err(_) => Some(failure(&Value::Null, -32700, "Parse error")),
            }
        };
        if let Some(value) = response {
            serde_json::to_writer(&mut output, &value)?;
            writeln!(output)?;
            output.flush()?;
        }
    }
    Ok(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn bounded_results_and_closed_inputs() {
        assert_eq!(result(Ok(json!("x".repeat(MAX_RESULT))))["isError"], true);
        let schema = &tools()["tools"][1]["inputSchema"];
        assert!(valid(schema, &json!({"workers":4})));
        for args in [
            json!({"workers":0}),
            json!({"workers":true}),
            json!({"workers":1,"repeat":2}),
            json!({"approve":"yes"}),
            json!({"containers":true}),
        ] {
            assert!(!valid(schema, &args));
        }
    }
}
