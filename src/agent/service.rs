//! Addresses, logs and commands of a running service. Guest output is
//! untrusted. A command is bound to one live generation of its service.
use super::approval::Reply;
use super::mcp::discovery::Discovery;
use super::runtime::{query, redacted, report, seal, Op};
use serde_json::{json, Value};

const ADDRESS: &str =
    "No verified address. The service must be healthy and attached to the checkout network.";
const ENDPOINT: &str =
    "No verified endpoint. The service must be healthy and publish this guest port.";
const LOGS: &str = "Logs unavailable. Check the service name and its state.";
const EXEC: &str = "Command refused. The service must be running. Name the executable first.";
const INTERACTIVE: &str =
    "Interactive execution is unavailable over MCP. Use the CLI in a terminal.";

pub(super) const OPS: [Op; 5] = [
    Op {
        action: "resolve",
        command: &["resolve"],
        fields: &["project", "name"],
        required: &["project", "name"],
        effects: &[],
    },
    Op {
        action: "endpoint",
        command: &["endpoint"],
        fields: &["project", "name", "guest_port"],
        required: &["project", "name", "guest_port"],
        effects: &[],
    },
    Op {
        action: "logs",
        command: &["logs"],
        fields: &["project", "name", "tail"],
        required: &["project", "name"],
        effects: &[],
    },
    Op {
        action: "exec_plan",
        command: &["exec-plan"],
        fields: &["project", "name", "interactive", "command"],
        required: &["project", "name", "command"],
        effects: &[],
    },
    Op {
        action: "exec",
        command: &["exec"],
        fields: &["project", "name", "interactive", "command"],
        required: &["project", "name", "command"],
        effects: &[
            "run this command in the guest",
            "may change the service's data volume",
        ],
    },
];

fn generation(server: &Discovery, args: &Value) -> Reply<(Value, String)> {
    let (mut review, digest) = seal(report(server, "exec_plan", args, EXEC)?, EXEC)?;
    review
        .as_object_mut()
        .ok_or(EXEC)?
        .remove("service_approval");
    review["command"] = args["command"].clone();
    Ok((review, digest))
}

pub(super) fn read(server: &Discovery, action: &str, args: &Value) -> Reply<Value> {
    match action {
        "resolve" => {
            let mut result = report(server, action, args, ADDRESS)?;
            // Only guests on this network can use the address.
            result["scope"] = json!("checkout network");
            Ok(result)
        }
        "endpoint" => {
            let mut result = report(server, action, args, ENDPOINT)?;
            result["scope"] = json!("host loopback");
            Ok(result)
        }
        "logs" => {
            let raw = query(server, action, args, LOGS)?;
            Ok(json!({"service":args["name"],"untrusted_output":redacted(&raw, 12 * 1024)?}))
        }
        "exec_plan" => {
            let mut plan = generation(server, args)?.0;
            plan["available"] = json!(args["interactive"] != true);
            Ok(json!({"plan":plan}))
        }
        _ => Err(EXEC),
    }
}

/// Bind the exact arguments to the running generation.
pub(super) fn exec(server: &Discovery, args: &Value, review: &mut Value) -> Reply<String> {
    if args["interactive"] == true {
        return Err(INTERACTIVE);
    }
    let (plan, digest) = generation(server, args)?;
    review["plan"] = plan;
    Ok(digest)
}
