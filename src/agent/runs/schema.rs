//! Closed schemas for the reviewed project subset. Image flags and raw
//! approvals are deliberately absent. Clap validates the lowered invocation too.
use crate::agent::metadata::{PROJECT_FAMILIES, TEST_TASKS};
use serde_json::{json, Value};
use std::collections::BTreeSet;

fn tool(name: &str, mut fields: Value, required: &[&str], conflicts: &[(&str, &str)]) -> Value {
    let mut required = required.to_vec();
    let mut pairs = conflicts.to_vec();
    if name != "request" {
        fields["request_key"] = json!({"type":"string","maxLength":80});
        required.push("request_key");
        if name != "diagnose" {
            fields["priority"] =
                json!({"type":"string","enum":["background","low","normal","high"]});
            fields["queue_timeout"] = json!({"type":"integer","minimum":1,"maximum":4294967295u32});
            fields["no_wait"] = json!({"type":"boolean"});
            pairs.push(("no_wait", "queue_timeout"));
        }
    }
    let mut schema = json!({"type":"object","additionalProperties":false,"properties":fields,"required":required});
    if !pairs.is_empty() {
        let pairs: Vec<_> = pairs
            .iter()
            .map(|(a, b)| json!({"required":[a,b]}))
            .collect();
        schema["not"] = json!({"anyOf":pairs});
    }
    if name == "test" {
        schema["dependentRequired"] = json!({"compile_cache":["in_place"],"native_imports":["in_place","compile_cache","threads"]});
    }
    if name == "session" {
        schema["dependentRequired"] = json!({"file":["isolated"],"native_imports":["threads"],
            "prime_vitest":["share_typescript","threads","native_imports"]});
    }
    let description = if name == "request" {
        "Read or cancel your request."
    } else {
        "Needs host approval."
    };
    json!({"name":format!("nativebuild_{name}"),"description":description,"inputSchema":schema})
}

pub(in crate::agent) fn tools() -> Vec<Value> {
    let project = json!({"type":"string"});
    let flag = json!({"type":"boolean"});
    let workers = json!({"type":"integer","minimum":1,"maximum":4});
    let files = json!({"type":"array","minItems":1,"maxItems":128,"items":{"type":"string"}});
    let tasks = PROJECT_FAMILIES
        .iter()
        .chain(TEST_TASKS)
        .copied()
        .chain([
            "build-reuse",
            "build-reuse-compiler",
            "build-in-place",
            "verify-threads",
            "verify-in-place",
        ])
        .collect::<BTreeSet<_>>();
    vec![
        tool("diagnose", json!({"project":project}), &[], &[]),
        tool(
            "run_task",
            json!({"project":project,"task":{"type":"string","enum":tasks},
            "workers":workers,"port":{"type":"integer","minimum":0,"maximum":65535},
            "file":files,"changed":files,"incremental":flag}),
            &["project", "task"],
            &[
                ("file", "port"),
                ("file", "changed"),
                ("file", "incremental"),
                ("port", "incremental"),
            ],
        ),
        tool(
            "test",
            json!({"project":project,"workers":workers,"file":files,"affected":files,
            "in_place":flag,"threads":flag,"native_imports":flag,"compile_cache":flag,"integration":flag}),
            &["project"],
            &[
                ("file", "affected"),
                ("file", "integration"),
                ("file", "native_imports"),
                ("affected", "integration"),
                ("affected", "in_place"),
                ("affected", "threads"),
                ("in_place", "integration"),
            ],
        ),
        tool(
            "verify",
            json!({"project":project,"workers":workers,"in_place":flag,"threads":flag,
            "repeat":{"type":"integer","minimum":2,"maximum":16}}),
            &["project"],
            &[
                ("in_place", "repeat"),
                ("in_place", "threads"),
                ("threads", "repeat"),
                ("repeat", "workers"),
            ],
        ),
        tool(
            "build",
            json!({"context":project,"in_place":flag,"reuse":flag,"reuse_compiler":flag}),
            &["context"],
            &[
                ("reuse", "in_place"),
                ("reuse", "reuse_compiler"),
                ("in_place", "reuse_compiler"),
            ],
        ),
        tool(
            "bench",
            json!({"project":project,"task":{"type":"string"},
            "runs":{"type":"integer","minimum":1,"maximum":100}}),
            &["project", "task"],
            &[],
        ),
        tool(
            "session",
            json!({"project":project,"action":{"type":"string","enum":["test","preflight","verify"]},
            "workers":workers,"idle_seconds":{"type":"integer","minimum":1,"maximum":300},
            "isolated":flag,"file":files,"share_typescript":flag,"threads":flag,
            "native_imports":flag,"prime_vitest":flag}),
            &["project", "action"],
            &[],
        ),
        tool(
            "watch",
            json!({"project":project,"task":{"type":"string"},"incremental":flag,
            "also":{"type":"array","minItems":2,"maxItems":2,"items":{"type":"string"}}}),
            &["project", "task"],
            &[],
        ),
        tool(
            "request",
            json!({"handle":{"type":"string"},"cancel":flag,
            "wait_ms":{"type":"integer","minimum":0,"maximum":1000}}),
            &["handle"],
            &[],
        ),
    ]
}
