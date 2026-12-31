//! `nativebuild mode`. The person chooses which requests need an answer.
//! No MCP tool can read or change this setting's file.
use crate::{state_dir, R};
use serde_json::{json, Value};
use std::fs::{self, DirBuilder};
use std::io::{self, ErrorKind, IsTerminal, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt};
use std::path::PathBuf;

#[derive(Clone, Copy, Debug, Eq, PartialEq, clap::ValueEnum)]
pub enum Mode {
    /// Ask about every request
    Ask,
    /// Allow checks and builds in a copy. Ask about anything else
    Checks,
    /// Allow every request without asking
    Bypass,
}

impl Mode {
    fn name(self) -> &'static str {
        match self {
            Self::Ask => "ask",
            Self::Checks => "checks",
            Self::Bypass => "bypass",
        }
    }

    /// Whether this mode answers a request without a person.
    pub(super) fn allows(self, review: &Value) -> bool {
        match self {
            Self::Ask => false,
            Self::Checks => routine(review),
            Self::Bypass => true,
        }
    }
}

/// Fields of a project check. A review with any other field needs a person.
const CHECK: [&str; 15] = [
    "project",
    "task",
    "source_hash",
    "catalog",
    "command",
    "arguments",
    "writes",
    "install",
    "cache_only",
    "workers",
    "pending",
    "unsandboxed",
    "inline_review",
    "repetitions",
    "each_repetition",
];

fn routine(review: &Value) -> bool {
    let Some(fields) = review.as_object() else {
        return false;
    };
    let writes = [
        "local run state",
        "temporary workspace",
        "build output if produced",
        "local cache",
        "disposable database",
    ];
    fields
        .keys()
        .all(|key| CHECK.contains(&key.as_str()) || key == "session")
        && review["task"].is_string()
        && review["source_hash"].is_string()
        && review["install"] == false
        && review["writes"].as_array().is_some_and(|items| {
            items
                .iter()
                .all(|item| item.as_str().is_some_and(|item| writes.contains(&item)))
        })
}

fn path() -> R<PathBuf> {
    Ok(state_dir()?.join("approve/mode"))
}

pub(crate) fn bypassed() -> bool {
    current() == Mode::Bypass
}

/// A missing, foreign or unreadable setting means `ask`.
pub(super) fn current() -> Mode {
    let read = || {
        let path = path().ok()?;
        let uid = unsafe { nix::libc::geteuid() };
        let dir = path.parent()?.symlink_metadata().ok()?;
        let file = path.symlink_metadata().ok()?;
        if dir.uid() != uid || dir.mode() & 0o077 != 0 || file.uid() != uid || !file.is_file() {
            return None;
        }
        match fs::read_to_string(path).ok()?.trim() {
            "checks" => Some(Mode::Checks),
            "bypass" => Some(Mode::Bypass),
            _ => None,
        }
    };
    read().unwrap_or(Mode::Ask)
}

pub(crate) fn run(mode: Option<Mode>) -> R<u8> {
    let Some(mode) = mode else {
        println!("{}", json!({"mode":current().name()}));
        return Ok(0);
    };
    let path = path()?;
    if mode == Mode::Ask {
        match fs::remove_file(&path) {
            Err(error) if error.kind() != ErrorKind::NotFound => return Err(error.into()),
            _ => (),
        }
    } else {
        if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
            return Err("Run this in your own terminal. A person must choose this mode".into());
        }
        let dir = path.parent().ok_or("Invalid state directory")?;
        DirBuilder::new().recursive(true).mode(0o700).create(dir)?;
        let mut temp = tempfile::NamedTempFile::new_in(dir)?;
        temp.write_all(mode.name().as_bytes())?;
        temp.persist(&path).map_err(|error| error.error)?;
    }
    println!(
        "{}",
        match mode {
            Mode::Ask => "Every request needs an answer in `nativebuild approve`.",
            Mode::Checks =>
                "Checks and builds in a copy run without asking. Containers, volumes, stacks, live \
                 checkouts and shared work still need `nativebuild approve`.",
            Mode::Bypass =>
                "Every request from your coding clients now runs without asking, in every project they \
                 can use. That includes deleting volumes. Undo with `nativebuild mode ask`.",
        }
    );
    Ok(0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn checks_mode_asks_about_anything_unknown() {
        let check = json!({"project":"/a","task":"test","source_hash":"x","install":false,
            "writes":["local run state","temporary workspace"]});
        assert!(Mode::Checks.allows(&check) && !Mode::Ask.allows(&check));
        for (key, value) in [
            ("writes", json!(["live checkout"])),
            ("writes", json!(["registry"])),
            ("install", json!(true)),
            ("continuing", json!(true)),
            ("container", json!("run")),
            ("stack", json!("down")),
            ("control", json!("cancel")),
            ("new_field", json!(1)),
        ] {
            let mut other = check.clone();
            other[key] = value;
            assert!(!Mode::Checks.allows(&other), "{key}");
            assert!(Mode::Bypass.allows(&other));
        }
    }
}
