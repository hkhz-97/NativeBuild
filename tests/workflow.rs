use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs;
use std::process::{Command, Output};
use tempfile::{tempdir, TempDir};

struct Project(TempDir);

const STAGES: [&str; 7] = [
    "migrate", "ready", "restart", "test", "worker", "output", "cleanup",
];

impl Project {
    fn new() -> Self {
        let project = Self(tempdir().unwrap());
        fs::create_dir(project.0.path().join("app")).unwrap();
        fs::create_dir(project.0.path().join("state")).unwrap();
        project.write("a.mjs", "");
        project.write("b.mjs", "");
        project.write("package.json", &package().to_string());
        project.script("");
        project
    }

    fn write(&self, name: &str, data: &str) {
        fs::write(self.0.path().join("app").join(name), data).unwrap();
    }

    fn script(&self, edit: &str) {
        self.write(
            "workflow.mjs",
            &format!(
                r#"
            import fs from "node:fs";
            import {{ spawnSync }} from "node:child_process";
            const report = {report};
            let text = "ok";
            {edit}
            fs.writeFileSync("workflow-output.txt", text);
            fs.writeFileSync("workflow-result.json", JSON.stringify(report));
        "#,
                report = proof()
            ),
        );
    }

    fn cli(&self) -> Command {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
        cmd.current_dir(self.0.path())
            .env("NATIVEBUILD_HOME", self.0.path().join("state"));
        cmd
    }

    fn json(&self, args: &[&str]) -> Value {
        let out = self.cli().args(args).output().unwrap();
        assert!(out.status.success(), "{out:?}");
        serde_json::from_slice(&out.stdout).unwrap()
    }

    fn approval(&self) -> String {
        self.json(&["inspect", "app"])["tasks"]["verify"]["approval"]
            .as_str()
            .expect("workflow.mjs must be offered as verify")
            .to_owned()
    }

    fn run(&self, approval: &str) -> Output {
        self.cli()
            .args(["verify", "app", "--approve", approval])
            .output()
            .unwrap()
    }

    fn repeat(&self, count: &str, approval: &str) -> Output {
        self.cli()
            .args(["verify", "app", "--repeat", count, "--approve", approval])
            .output()
            .unwrap()
    }

    fn event(&self, status: &str) -> Value {
        let out = self.run(&self.approval());
        assert_eq!(out.status.success(), status == "passed", "{out:?}");
        let mut events = serde_json::Deserializer::from_slice(&out.stdout).into_iter::<Value>();
        let start = events.next().unwrap().unwrap();
        let end = events.next().unwrap().unwrap();
        assert!(events.next().is_none());
        assert_eq!(start["status"], "running");
        assert_eq!(start["run_id"], end["run_id"]);
        assert_eq!(end["status"], status, "{out:?}");
        assert_eq!(end["checks"]["full"], status);
        assert_eq!(end["checks"]["database"], status);
        assert_eq!(self.json(&["history", "app"])[0], end);
        end
    }

    fn scheduled(&self) {
        fs::write(
            self.0.path().join("state/config.json"),
            r#"{"scheduler":{"enabled":true,"max_concurrent":1}}"#,
        )
        .unwrap();
    }
}

#[test]
fn repeats_require_a_matching_workflow_and_count() {
    let project = Project::new();
    let plan = project.json(&["inspect", "app", "--repeat", "3"]);
    let task = &plan["tasks"]["verify"];
    let approval = task["approval"].as_str().unwrap();
    assert_eq!(task["workflow"]["repetitions"], 3);
    assert_eq!(
        task["workflow"]["runner_sha256"].as_str().unwrap().len(),
        64
    );
    for rejected in [
        project.run(approval),
        project.repeat("3", &project.approval()),
        project.repeat("2", approval),
    ] {
        assert!(
            !rejected.status.success() && rejected.stdout.is_empty(),
            "{rejected:?}"
        );
    }
    for invalid in ["0", "1", "17"] {
        let out = project
            .cli()
            .args(["inspect", "app", "--repeat", invalid])
            .output()
            .unwrap();
        assert!(!out.status.success());
    }
    project.write("b.mjs", "export const change = 1;");
    let out = project.repeat("3", approval);
    assert!(!out.status.success() && out.stdout.is_empty());
    project.write("package.json", r#"{"scripts":{"test":"node b.mjs"}}"#);
    let out = project
        .cli()
        .args(["inspect", "app", "--repeat", "3"])
        .output()
        .unwrap();
    assert!(!out.status.success());
}

#[test]
fn repeated_checks_have_fresh_state_and_one_history_entry() {
    let project = Project::new();
    project.scheduled();
    project.script(
        r#"
        import assert from "node:assert/strict";
        assert.equal(process.env.HOME, process.cwd());
        assert.equal(process.env.TMPDIR, process.cwd());
        assert.equal(process.argv[1], process.cwd() + "/workflow.mjs");
        assert.equal(globalThis.touched, undefined);
        globalThis.touched = true;
        fs.writeFileSync("private", "ok", {flag: "wx"});
        console.log("attempt", process.pid, process.cwd());
    "#,
    );
    let plan = project.json(&["inspect", "app", "--repeat", "3"]);
    let out = project.repeat("3", plan["tasks"]["verify"]["approval"].as_str().unwrap());
    assert!(out.status.success(), "{out:?}");
    let log = String::from_utf8(out.stderr).unwrap();
    let attempts: Vec<_> = log
        .lines()
        .filter_map(|s| s.strip_prefix("attempt "))
        .collect();
    assert_eq!(attempts.len(), 3);
    let (pid, _) = attempts[0].split_once(' ').unwrap();
    let mut roots = std::collections::BTreeSet::new();
    for attempt in attempts {
        let (process, root) = attempt.split_once(' ').unwrap();
        assert_eq!(process, pid);
        assert!(roots.insert(root));
        assert!(!std::path::Path::new(root).exists());
    }
    let history = project.json(&["history", "app"]);
    assert_eq!(history.as_array().unwrap().len(), 1);
    assert_eq!(history[0]["status"], "passed");
    assert_eq!(history[0]["details"]["workflow_repetitions_requested"], 3);
    assert_eq!(history[0]["details"]["workflow_repetitions"], 3);
    assert_eq!(history[0]["details"]["workflow_result"], proof());
    assert_eq!(project.json(&["queue", "--json"])["requests"], json!([]));
}

#[test]
fn a_bad_middle_attempt_stops_before_the_next_check() {
    let project = Project::new();
    let counter = project.0.path().join("attempts");
    for (fault, status) in [
        ("report.tests.pop()", "incomplete"),
        ("text = 'stale'", "incomplete"),
        ("process.exit(7)", "failed"),
        ("throw Error('worker fault')", "failed"),
    ] {
        fs::write(&counter, "").unwrap();
        project.script(&format!(
            r#"
            const counter = {};
            fs.appendFileSync(counter, "x");
            if (fs.statSync(counter).size === 2) {{ {fault} }}
        "#,
            json!(counter)
        ));
        let plan = project.json(&["inspect", "app", "--repeat", "3"]);
        let out = project.repeat("3", plan["tasks"]["verify"]["approval"].as_str().unwrap());
        assert!(!out.status.success(), "{out:?}");
        assert_eq!(fs::read_to_string(&counter).unwrap(), "xx");
        let event = &project.json(&["history", "app"])[0];
        assert_eq!(event["status"], status, "{out:?}");
        assert_eq!(event["details"]["workflow_repetitions_requested"], 3);
        assert_eq!(event["details"]["workflow_repetitions"], 1);
        assert!(event["details"]["workflow_result"].is_null());
        assert_ne!(event["checks"]["full"], "passed");
    }
}

fn package() -> Value {
    json!({"name":"example","private":true,"nativebuild":{"workflow":{
        "version":1,"entry":"workflow.mjs","tests":[
            {"path":"a.mjs","title":"read"},
            {"path":"b.mjs","title":"write"}
        ],"output_sha256":format!("{:x}", Sha256::digest("ok"))
    }}})
}

fn proof() -> Value {
    json!({"version":1,"stages":STAGES,"skipped":0,"pending":0,"tests":[
        {"path":"a.mjs","title":"read","status":"passed"},
        {"path":"b.mjs","title":"write","status":"passed"}
    ],"output_sha256":format!("{:x}", Sha256::digest("ok"))})
}

#[test]
fn one_admission_covers_the_approved_workflow_and_its_evidence() {
    let project = Project::new();
    project.scheduled();
    project.write(
        "nativebuild.json",
        r#"{"tasks":{"test":{"max_workers":1},"integration":{"exclusive":["store"]}}}"#,
    );
    let task = &project.json(&["scheduler", "config", "app", "--task", "verify"])["task"];
    assert_eq!(task["workflow_stages"], json!(STAGES));
    assert_eq!(task["max_workers"], 1);
    assert_eq!(task["exclusive"], json!(["store"]));
    let event = project.event("passed");
    let details = &event["details"];
    assert_eq!(details["workflow_result"], proof());
    assert_eq!(details["workflow_id"], event["run_id"]);
    assert_eq!(details["workflow_stages"], json!(STAGES));
    assert!(details["request_id"].is_i64());
    assert_eq!(project.json(&["queue", "--json"])["requests"], json!([]));
}

#[test]
fn missing_partial_or_stale_proof_never_passes_on_exit_zero() {
    let project = Project::new();
    for edit in [
        "process.exit(0)",
        "report.stages.pop()",
        "report.tests.reverse()",
        "report.tests.pop()",
        "report.tests[0].status = 'skipped'",
        "report.tests[1].title = 'wrong'",
        "report.pending = 1",
        "report.skipped = 1",
        "report.unexpected = true",
        "text = 'stale'",
        r#"fs.writeFileSync("workflow-output.txt",text);fs.writeFileSync("workflow-result.json", JSON.stringify(report).replace('{', '{"skipped":2,')); process.exit(0)"#,
        "text = 'x'.repeat(1024 * 1024 + 1)",
        "fs.writeFileSync('workflow-result.json',' '.repeat(1024 * 1024 + 1));process.exit(0)",
        "fs.writeFileSync('workflow-output.txt',text);fs.linkSync('workflow-output.txt','hardlink');fs.writeFileSync('workflow-result.json', JSON.stringify(report));process.exit(0)",
        "fs.symlinkSync('a.mjs','workflow-result.json');process.exit(0)",
    ] {
        project.script(edit);
        let event = project.event("incomplete");
        assert!(event["skip_reason"].is_string());
        assert!(event["details"]["workflow_result"].is_null());
    }
    project.script("process.exit(7)");
    assert_eq!(project.event("failed")["exit_code"], 7);
}

#[test]
fn neither_mode_permits_recursive_admission_from_the_workflow() {
    let project = Project::new();
    project.script(&format!(
        r#"
        const child = spawnSync({}, ["verify", ".", "--approve", "invalid"], {{
            encoding: "utf8", timeout: 5000,
        }});
        if (child.status !== 1 || !child.stderr.includes("Nested scheduler entry")) process.exit(8);
    "#,
        json!(env!("CARGO_BIN_EXE_nativebuild"))
    ));
    project.event("passed");
    project.scheduled();
    project.event("passed");
    assert_eq!(
        project.json(&["history", "app"]).as_array().unwrap().len(),
        2
    );
}

#[test]
fn workflow_approval_follows_the_snapshot_and_trusted_node() {
    use std::os::unix::fs::PermissionsExt;
    let project = Project::new();
    let task = &project.json(&["inspect", "app"])["tasks"]["verify"];
    assert_eq!(task["workflow"]["expected_result"], proof());
    assert_eq!(task["workflow"]["entry"], "workflow.mjs");
    assert_eq!(
        task["workflow"]["node_identity"].as_str().unwrap().len(),
        64
    );
    let approval = task["approval"].as_str().unwrap();
    let node = project.0.path().join("node");
    fs::write(&node, "#!/bin/sh\necho unexpected >&2\nexit 0\n").unwrap();
    fs::set_permissions(&node, fs::Permissions::from_mode(0o700)).unwrap();
    let out = project
        .cli()
        .env("PATH", project.0.path())
        .args(["verify", "app", "--approve", approval])
        .output()
        .unwrap();
    assert!(!out.status.success() && out.stdout.is_empty(), "{out:?}");
    assert!(
        String::from_utf8_lossy(&out.stderr).contains("Approval does not match"),
        "{out:?}"
    );
    project.write("a.mjs", "// edited");
    let out = project.run(approval);
    assert!(!out.status.success() && out.stdout.is_empty(), "{out:?}");
    project.event("passed");
}

#[test]
fn rejects_ambiguous_or_unsupported_contracts_and_existing_evidence() {
    let project = Project::new();
    let reject = || {
        let out = project.cli().args(["inspect", "app"]).output().unwrap();
        assert!(!out.status.success() && out.stdout.is_empty(), "{out:?}");
    };
    let original = package().to_string();
    fs::create_dir(project.0.path().join("app/dist")).unwrap();
    project.write("dist/test.mjs", "");
    for bad in [
        original.replace("a.mjs", "dist/test.mjs"),
        original.replace("workflow.mjs", "npm run verify"),
        original.replace("a.mjs", "../outside.mjs"),
        original.replace("a.mjs", "b.mjs"),
        original.replace("a.mjs", "missing.mjs"),
        original.replace(r#""entry":"#, r#""entry":"other.mjs","entry":"#),
        original.replace(r#""version":1"#, r#""version":2"#),
        original.replace(r#""workflow":"#, r#""install":["verify"],"workflow":"#),
        original.replace(r#""name":"#, r#""dependencies":{"db":"latest"},"name":"#),
        original.replace(
            r#""private":"#,
            r#""scripts":{"verify":"npm test"},"private":"#,
        ),
        original.replace(
            r#""path":"a.mjs","title":"read""#,
            r#""path":"b.mjs","title":"write""#,
        ),
    ] {
        project.write("package.json", &bad);
        reject();
    }
    project.write("package.json", &original);
    for path in ["workflow-result.json", "workflow-output.txt"] {
        project.write(path, "old");
        reject();
        fs::remove_file(project.0.path().join("app").join(path)).unwrap();
    }
    project.event("passed");
}
