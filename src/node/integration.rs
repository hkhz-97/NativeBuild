use super::gate::Report;
use crate::{services::postgres::Server, R};
use serde_json::{json, Value};
use std::path::Path;
use std::process::{Command, ExitStatus};

pub fn run(
    project: &Path,
    command: &mut Command,
    details: &mut Value,
    cancelled: impl Fn() -> R<bool>,
    execute: impl FnOnce(&mut Command) -> R<Option<ExitStatus>>,
) -> R<Option<ExitStatus>> {
    let report = Report::begin(
        command
            .get_current_dir()
            .ok_or("Missing integration workspace")?,
        "integration.json",
    )?;
    let server = Server::start(project, &cancelled);
    if cancelled()? {
        return Ok(None);
    }
    let mut server = server?;
    server.configure(command)?;
    let result = execute(command);
    server.stop()?;
    let status = result?;
    if status.is_some_and(|s| s.success()) {
        details["tests"] = json!(report.integration()?);
    }
    Ok(status)
}
