use super::{gate::Report, vitest::Selection};
use crate::R;
use serde_json::{json, Value};
use std::path::Path;
use std::process::{Command, ExitStatus};
use std::time::Instant;

pub fn run(
    work: &Path,
    selection: &Selection,
    minimum: u64,
    workers: u8,
    summary: &mut Value,
    mut command: impl FnMut() -> Command,
    mut execute: impl FnMut(&mut Command, bool) -> R<Option<ExitStatus>>,
) -> R<Option<ExitStatus>> {
    eprintln!("Vitest selection: {}", selection.reason);
    let mut stages = Vec::new();
    if !selection.direct.is_empty() {
        stages.push(("direct", &selection.direct[..]));
    }
    if !selection.related.is_empty() {
        stages.push(("related", &selection.related[..]));
    }
    stages.push(("broad", &[]));
    let mut broad = selection.broad || stages.len() == 1;
    let mut last = None;
    for (stage, files) in stages {
        if stage == "broad" && !broad {
            break;
        }
        summary["stage"] = json!(stage);
        let file = format!("{stage}.json");
        let report = Report::begin(work, &file)?;
        let start = Instant::now();
        eprintln!(
            "Vitest {stage}: {}",
            if files.is_empty() {
                "all tests".to_owned()
            } else {
                files.join(", ")
            }
        );
        let mut cmd = command();
        cmd.arg("node_modules/vitest/vitest.mjs");
        if stage == "related" {
            cmd.args(["related", "--run", "--passWithNoTests"]);
        } else {
            cmd.arg("run");
        }
        cmd.args(files)
            .args(["--reporter=default", "--reporter=json"])
            .arg(format!("--outputFile.json=.nativebuild/{file}"))
            .arg(format!("--maxWorkers={workers}"));
        let status = execute(&mut cmd, stage == "broad")?;
        let elapsed = start.elapsed().as_millis() as u64;
        summary[stage] = json!({"elapsed_ms":elapsed});
        if !status.is_some_and(|s| s.success()) {
            return Ok(status);
        }
        let count = if stage == "related" && !work.join(".nativebuild").join(&file).try_exists()? {
            0
        } else {
            report.tests(match stage {
                "broad" => minimum,
                "related" => 0,
                _ => 1,
            })?
        };
        summary[stage]["tests"] = json!(count);
        eprintln!("Vitest {stage}: {count} passed in {elapsed} ms");
        if count == 0 {
            summary["reason"] = json!("empty related selection");
            eprintln!("No related tests found. Running all tests.");
            broad = true;
        }
        last = status;
    }
    Ok(last)
}
