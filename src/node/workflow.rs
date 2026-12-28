//! One approved Node entry point and its exact, fresh coverage contract.
use crate::{core::workflow::Verification, detect, incremental, task, workspace::Snapshot, R};
use nix::libc;
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use std::fs::File;
use std::io::{Read, Write};
use std::net::Shutdown;
use std::os::fd::OwnedFd;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::process::{Command, ExitStatus};
use std::time::Duration;

pub const ENTRY: &str = "workflow.mjs";
pub const REPEAT: &str = include_str!("repeat.mjs");
const OUTPUT: &str = "workflow-output.txt";
const REPORT: &str = "workflow-result.json";
const LIMIT: u64 = 1024 * 1024;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Package {
    name: String,
    private: bool,
    nativebuild: Settings,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Settings {
    workflow: Contract,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Contract {
    version: u8,
    entry: String,
    tests: Vec<Test>,
    output_sha256: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Test {
    path: String,
    title: String,
}

#[derive(Deserialize, Serialize, PartialEq, Debug)]
#[serde(deny_unknown_fields)]
struct ResultRow {
    path: String,
    title: String,
    status: String,
}

#[derive(Deserialize, Serialize, PartialEq, Debug)]
#[serde(deny_unknown_fields)]
struct Report {
    version: u8,
    stages: Vec<String>,
    tests: Vec<ResultRow>,
    skipped: u64,
    pending: u64,
    output_sha256: String,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Variant {
    Repeat(u8),
    Workers(u8),
}

#[derive(Debug, PartialEq)]
pub struct Plan {
    pub node_identity: String,
    pub variant: Option<Variant>,
    expected: Report,
}

fn read(path: &Path) -> R<Vec<u8>> {
    let file = File::options()
        .read(true)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW)
        .open(path)?;
    let meta = file.metadata()?;
    if !meta.is_file() || meta.nlink() != 1 || meta.len() > LIMIT {
        return Err("Expected a regular workflow file with one link up to 1 MiB".into());
    }
    let mut bytes = vec![];
    file.take(LIMIT + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 != meta.len() {
        return Err("Workflow file changed during validation".into());
    }
    Ok(bytes)
}

fn parse<T: DeserializeOwned + Serialize>(path: &Path) -> R<T> {
    let bytes = read(path)?;
    // Typed decoding rejects duplicate fields. Reject positional arrays too,
    // including arrays where an individual test object is required.
    let parsed = serde_json::from_slice::<T>(&bytes)?;
    if serde_json::to_value(&parsed)? != serde_json::from_slice::<Value>(&bytes)? {
        return Err("Expected named workflow fields".into());
    }
    Ok(parsed)
}

impl Plan {
    pub fn read(work: &Path, project: &Path) -> R<Self> {
        let package: Package = parse(&work.join("package.json"))?;
        let contract = package.nativebuild.workflow;
        if !package.private
            || package.name.trim().is_empty()
            || contract.version != 1
            || contract.entry != ENTRY
            || !work.join(ENTRY).symlink_metadata()?.is_file()
            || contract.output_sha256.len() != 64
            || !contract
                .output_sha256
                .bytes()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
        {
            return Err(
                "Expected a private v1 workflow with workflow.mjs and an output SHA-256".into(),
            );
        }
        for file in [OUTPUT, REPORT] {
            match work.join(file).symlink_metadata() {
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
                Err(e) => return Err(e.into()),
                Ok(_) => return Err("Workflow output and report paths must be fresh".into()),
            }
        }
        let mut paths = BTreeSet::new();
        let mut names = BTreeSet::new();
        for test in &contract.tests {
            if !crate::task::entry(&test.path)
                || test.path.split('/').any(crate::workspace::excluded)
                || test.title.trim().is_empty()
                || !test
                    .title
                    .bytes()
                    .all(|b| b.is_ascii_graphic() || b == b' ')
                || !names.insert((test.path.to_ascii_lowercase(), &test.title))
            {
                return Err("Expected distinct relative workflow test paths and titles".into());
            }
            paths.insert(test.path.to_ascii_lowercase());
            if !work.join(&test.path).symlink_metadata()?.is_file() {
                return Err("Missing workflow test file".into());
            }
        }
        if paths.len() < 2 {
            return Err("Expected at least two isolated workflow test groups".into());
        }
        let expected = Report {
            version: 1,
            stages: Verification::Workflow
                .stages()
                .iter()
                .map(|s| s.to_string())
                .collect(),
            tests: contract
                .tests
                .into_iter()
                .map(|test| ResultRow {
                    path: test.path,
                    title: test.title,
                    status: "passed".into(),
                })
                .collect(),
            skipped: 0,
            pending: 0,
            output_sha256: contract.output_sha256,
        };
        if serde_json::to_vec(&expected)?.len() as u64 > LIMIT {
            return Err("Expected workflow report exceeds 1 MiB".into());
        }
        let node =
            detect::tool("node", project).ok_or("Missing trusted Node executable on PATH")?;
        Ok(Self {
            node_identity: incremental::tool_identity(&[&node])?,
            variant: None,
            expected,
        })
    }

    pub fn describe(&self) -> Value {
        let mut description = json!({"entry":ENTRY,"node_identity":self.node_identity,"expected_result":self.expected});
        match self.variant {
            Some(Variant::Repeat(count)) => {
                description["repetitions"] = json!(count);
                description["runner_sha256"] = json!(format!("{:x}", Sha256::digest(REPEAT)));
            }
            Some(Variant::Workers(count)) => description["workers"] = json!(count),
            None => (),
        }
        description
    }

    pub fn repeat(
        &self,
        count: u8,
        command: &mut Command,
        source: &Snapshot,
        details: &mut Value,
        interrupted: &task::Interrupts,
        cancelled: impl Fn() -> R<bool>,
    ) -> R<Option<ExitStatus>> {
        let (control, host) = UnixStream::pair()?;
        control.set_read_timeout(Some(Duration::from_millis(50)))?;
        command.stdin(OwnedFd::from(host));

        let mut active: Option<Snapshot> = None;
        let mut completed = 0;
        let mut result = Value::Null;
        let status = task::supervise_with(command, &cancelled, || {
            if completed == count {
                return interrupted.wait();
            }
            let Some(copy) = active.as_ref() else {
                let copy = Snapshot::create(source.path())?;
                if copy.hash() != source.hash() {
                    return Err("Workflow snapshot changed between repetitions".into());
                }
                if !cancelled()? {
                    let root = copy.path().canonicalize()?;
                    writeln!(&control, "{}", serde_json::to_string(&root)?)?;
                    active = Some(copy);
                }
                return Ok(());
            };
            match task::wait_byte(&control)? {
                None => return Ok(()),
                Some(b'+') => (),
                Some(_) => return Err("Unexpected workflow host response".into()),
            }
            result = self.verify(copy.path()).inspect_err(|_| {
                details["skip_reason"] = json!("Incomplete workflow evidence");
            })?;
            active = None;
            completed += 1;
            details["workflow_repetitions"] = json!(completed);
            if completed == count {
                control.shutdown(Shutdown::Write)?;
            }
            Ok(())
        })?;
        if status.is_some_and(|s| s.success()) {
            if completed != count {
                return Err("Workflow host exited before all repetitions finished".into());
            }
            details["workflow_result"] = result;
        }
        Ok(status)
    }

    pub fn verify(&self, work: &Path) -> R<Value> {
        let actual: Report = parse(&work.join(REPORT))?;
        if actual != self.expected {
            return Err("Missing or unexpected workflow coverage".into());
        }
        let digest = format!("{:x}", Sha256::digest(read(&work.join(OUTPUT))?));
        if digest != self.expected.output_sha256 {
            return Err("Workflow output did not match the approved digest".into());
        }
        Ok(serde_json::to_value(actual)?)
    }
}
