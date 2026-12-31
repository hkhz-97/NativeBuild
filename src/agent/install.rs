//! Install the skills and a local MCP entry for one coding client. Each client
//! gets one directory that this module owns and at most one entry in a shared
//! configuration file. Nothing here grants trust or permission to run code.
mod entry;
mod profile;
mod tree;

use super::catalog;
use crate::{state_dir, R};
use clap::{Args, Subcommand};
use profile::{Client, Profile};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{ErrorKind, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use tree::Files;

#[derive(Subcommand)]
pub enum Action {
    /// Review or install the skills and MCP entry for one client
    Install {
        #[command(flatten)]
        target: Target,
        /// Canonical absolute checkout path to offer (repeatable). Omit for catalog only
        #[arg(long, value_name = "PATH")]
        root: Vec<PathBuf>,
        /// Offer the Git checkout in which the client is open, in every project
        #[arg(long)]
        current_project: bool,
    },
    /// Report installed clients, manual edits and version differences
    Status,
    /// Review or replace an installation with this binary's version
    Upgrade {
        #[command(flatten)]
        target: Target,
    },
    /// Review or remove only what the installer added
    Uninstall {
        #[command(flatten)]
        target: Target,
    },
}

#[derive(Args)]
pub struct Target {
    #[arg(value_enum)]
    client: Client,
    /// Approval digest from the review. Omit for a dry run
    #[arg(long)]
    approve: Option<String>,
}

/// What an installation put in place.
#[derive(Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct Installed {
    binary: PathBuf,
    fingerprint: String,
    roots: Vec<PathBuf>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    current_project: bool,
    tree: PathBuf,
    /// SHA-256 per relative path.
    files: std::collections::BTreeMap<String, String>,
    entry: Option<entry::Entry>,
}

/// `next` is set while a change is incomplete. Either side is then ours.
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Record {
    version: u8,
    current: Option<Installed>,
    next: Option<Installed>,
}

impl Record {
    fn known(&self) -> impl Iterator<Item = &Installed> {
        self.current.iter().chain(&self.next)
    }
}

fn store() -> R<PathBuf> {
    let dir = state_dir()?.join("agent");
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(&dir)?;
    Ok(dir)
}

fn load(client: Client) -> R<Option<Record>> {
    let path = state_dir()?
        .join("agent")
        .join(format!("{}.json", client.id()));
    match fs::read(&path) {
        Ok(raw) => {
            let record: Record = serde_json::from_slice(&raw)
                .map_err(|_| "Unreadable installation record. Nothing was changed")?;
            if record.version != 1 {
                return Err("The installation record needs a newer NativeBuild".into());
            }
            Ok(Some(record))
        }
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error.into()),
    }
}

fn save(client: Client, record: &Record) -> R<()> {
    let dir = store()?;
    let mut temp = tempfile::NamedTempFile::new_in(&dir)?;
    temp.write_all(&serde_json::to_vec(record)?)?;
    temp.as_file().sync_all()?;
    temp.persist(dir.join(format!("{}.json", client.id())))
        .map_err(|error| error.error)?;
    Ok(())
}

fn fingerprint() -> R<String> {
    Ok(catalog::generate()?["fingerprint"]
        .as_str()
        .ok_or("Missing catalog fingerprint")?
        .to_owned())
}

fn sha(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

/// One reviewed change. `next` is absent for a removal.
struct Plan {
    client: Client,
    files: Files,
    next: Option<Installed>,
    record: Option<Record>,
    review: Value,
}

fn plan(client: Client, action: &str, offer: Option<(&[PathBuf], bool)>) -> R<Plan> {
    let record = load(client)?;
    let installed = record
        .as_ref()
        .and_then(|record| record.next.as_ref().or(record.current.as_ref()));
    if action != "install" && installed.is_none() {
        return Err("Not installed for this client".into());
    }
    let mut files = Files::new();
    let mut next = None;
    let mut duplicates = vec![];
    if action != "uninstall" {
        let (roots, current_project) = match offer {
            Some(offer) => offer,
            None => {
                let installed = installed.ok_or("Not installed for this client")?;
                (installed.roots.as_slice(), installed.current_project)
            }
        };
        let roots = checked(roots)?;
        let args = profile::arguments(&roots, current_project)?;
        let binary = std::env::current_exe()?.canonicalize()?;
        if roots.iter().any(|root| binary.starts_with(root)) {
            return Err(
                "Install from a binary outside the authorized checkouts. An edit could replace it"
                    .into(),
            );
        }
        let profile = Profile::locate(client)?;
        duplicates = profile.duplicates();
        files = profile.files(&binary, &args)?;
        next = Some(Installed {
            fingerprint: fingerprint()?,
            tree: profile.tree.clone(),
            files: tree::hashes(&files),
            entry: profile.entry(&binary, &args, record.as_ref())?,
            binary,
            roots,
            current_project,
        });
    }
    let place = next.as_ref().or(installed).ok_or("Nothing to change")?;
    for known in record.iter().flat_map(Record::known) {
        if known.tree != place.tree {
            return Err(
                "The client profile moved. Uninstall with its earlier settings first".into(),
            );
        }
    }
    let owned: Vec<_> = record.iter().flat_map(Record::known).collect();
    let state = tree::inspect(&place.tree, owned.iter().map(|item| &item.files))?;
    let config = owned
        .iter()
        .filter_map(|item| item.entry.as_ref())
        .chain(next.iter().filter_map(|item| item.entry.as_ref()))
        .next();
    let entries: Vec<_> = owned
        .iter()
        .filter_map(|item| item.entry.as_ref())
        .collect();
    let entry = config
        .map(|item| entry::inspect(&item.file, item.format, &entries))
        .transpose()?;
    let settled = record.as_ref().is_some_and(|record| {
        record.next.is_none() && record.current == next && state == tree::State::Owned(0)
    }) && entry.as_ref().is_none_or(|found| found.is_some());
    let mut review = json!({"action":action,"client":client.id(),"changed":!settled,
        "directory":place.tree,"directory_before":state.label(),
        "effects":if action == "uninstall" {
            ["remove this directory", "remove only the installed configuration entry"]
        } else {
            ["write this directory", "add one configuration entry if the client needs it"]
        },
        "grants":"No project trust and no permission to run code. Tools stay review-only until you allow a request in nativebuild approve or choose another nativebuild mode."});
    if let Some(next) = &next {
        review["binary"] = json!(next.binary);
        review["catalog"] = json!(next.fingerprint);
        review["roots"] = json!(next.roots);
        review["current_project"] = json!(next.current_project);
        review["files"] = json!(next.files);
    }
    if let Some(config) = config {
        review["configuration"] = json!({"file":config.file,"present":entry.flatten().is_some(),
            "add":next.as_ref().and_then(|item| item.entry.as_ref()).map(|item| &item.text)});
    }
    if !duplicates.is_empty() {
        review["duplicate_skills"] = json!(duplicates);
    }
    if !client.qualified() {
        review["qualification"] =
            json!("Requests, approval and cancellation have not been tried in this client.");
    }
    let approval = sha(&serde_json::to_vec(&json!([review, record]))?);
    review["approval"] = json!(approval);
    Ok(Plan {
        client,
        files,
        next,
        record,
        review,
    })
}

fn checked(roots: &[PathBuf]) -> R<Vec<PathBuf>> {
    let mut result = vec![];
    for root in roots {
        let real = root
            .canonicalize()
            .map_err(|_| "Each --root must be an existing checkout")?;
        if !root.is_absolute() || real.as_os_str() != root.as_os_str() || !real.is_dir() {
            return Err("Each --root must be a canonical absolute directory".into());
        }
        root.to_str().ok_or("Each --root must be valid UTF-8")?;
        result.push(real);
    }
    result.sort();
    result.dedup();
    Ok(result)
}

impl Plan {
    fn apply(&self) -> R<()> {
        let prior = self
            .record
            .as_ref()
            .and_then(|record| record.current.clone());
        let place = self
            .next
            .as_ref()
            .or(prior.as_ref())
            .or(self.record.as_ref().and_then(|record| record.next.as_ref()))
            .ok_or("Nothing to change")?;
        // Record both sides first. A crash then leaves only recognized content.
        let pending = self.next.clone().or_else(|| {
            self.record
                .as_ref()
                .and_then(|record| record.next.clone().or(record.current.clone()))
        });
        save(
            self.client,
            &Record {
                version: 1,
                current: prior.clone(),
                next: pending,
            },
        )?;
        let swap = tree::Swap::start(&place.tree, self.next.as_ref().map(|_| &self.files))?;
        let owned: Vec<_> = self
            .record
            .iter()
            .flat_map(Record::known)
            .filter_map(|item| item.entry.as_ref())
            .collect();
        let entry = self.next.as_ref().and_then(|item| item.entry.as_ref());
        let result = entry::replace(&owned, entry).and_then(|()| match &self.next {
            Some(next) => verify(next),
            None => Ok(()),
        });
        if let Err(error) = result {
            swap.undo()?;
            let back = prior.as_ref().and_then(|item| item.entry.as_ref());
            entry::replace(&entry.into_iter().chain(back).collect::<Vec<_>>(), back)?;
            match &self.record {
                Some(record) => save(self.client, record)?,
                None => forget(self.client)?,
            }
            return Err(format!("{error}. The prior installation was restored").into());
        }
        swap.finish()?;
        match &self.next {
            Some(next) => save(
                self.client,
                &Record {
                    version: 1,
                    current: Some(next.clone()),
                    next: None,
                },
            ),
            None => forget(self.client),
        }
    }
}

fn forget(client: Client) -> R<()> {
    match fs::remove_file(store()?.join(format!("{}.json", client.id()))) {
        Err(error) if error.kind() != ErrorKind::NotFound => Err(error.into()),
        _ => Ok(()),
    }
}

/// Ask the installed binary for its catalog. It reads no project.
fn probe(binary: &Path) -> Option<String> {
    let output = Command::new(binary)
        .args(["capabilities", "--json"])
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output()
        .ok()
        .filter(|output| output.status.success())?;
    let catalog: Value = serde_json::from_slice(&output.stdout).ok()?;
    catalog["fingerprint"].as_str().map(str::to_owned)
}

fn verify(next: &Installed) -> R<()> {
    if probe(&next.binary).as_ref() != Some(&next.fingerprint) {
        return Err("The installed binary reports a different catalog".into());
    }
    Ok(())
}

fn status() -> R<Value> {
    let mut rows = vec![];
    for client in Client::ALL {
        let Some(record) = load(client)? else {
            rows.push(json!({"client":client.id(),"state":"absent"}));
            continue;
        };
        let known: Vec<_> = record.known().collect();
        let item = *known.last().ok_or("Empty installation record")?;
        let tree = tree::inspect(&item.tree, known.iter().map(|item| &item.files));
        let entries: Vec<_> = known
            .iter()
            .filter_map(|item| item.entry.as_ref())
            .collect();
        let entry = entries
            .first()
            .map(|first| entry::inspect(&first.file, first.format, &entries));
        let catalog = probe(&item.binary);
        let state = if record.next.is_some() {
            "incomplete"
        } else if !matches!(tree, Ok(tree::State::Owned(_)))
            || matches!(entry, Some(Err(_) | Ok(None)))
        {
            "edited"
        } else if catalog.is_none() {
            "missing_binary"
        } else if catalog.as_ref() != Some(&item.fingerprint) {
            "changed_binary"
        } else if item.fingerprint != fingerprint()? {
            "other_version"
        } else {
            "installed"
        };
        rows.push(
            json!({"client":client.id(),"state":state,"directory":item.tree,
            "binary":item.binary,"catalog":item.fingerprint,"roots":item.roots,"current_project":item.current_project}),
        );
    }
    Ok(json!({"clients":rows}))
}

impl Action {
    pub fn execute(self) -> R<u8> {
        let (action, target, offer) = match self {
            Self::Status => {
                println!("{}", status()?);
                return Ok(0);
            }
            Self::Install {
                target,
                root,
                current_project,
            } => ("install", target, Some((root, current_project))),
            Self::Upgrade { target } => ("upgrade", target, None),
            Self::Uninstall { target } => ("uninstall", target, None),
        };
        let offer = offer
            .as_ref()
            .map(|(roots, current)| (roots.as_slice(), *current));
        let Some(approval) = target.approve else {
            println!("{}", plan(target.client, action, offer)?.review);
            return Ok(0);
        };
        let lock = File::options()
            .create(true)
            .truncate(false)
            .write(true)
            .mode(0o600)
            .open(store()?.join("lock"))?;
        lock.try_lock()
            .map_err(|_| "Another installation is running")?;
        let plan = plan(target.client, action, offer)?;
        if plan.review["approval"] != approval {
            return Err("The review changed. Run the command without --approve again".into());
        }
        let changed = plan.review["changed"] == true;
        if changed {
            plan.apply()?;
        }
        println!(
            "{}",
            json!({"action":action,"client":target.client.id(),"changed":changed,
                "restart_client":changed})
        );
        Ok(0)
    }
}
