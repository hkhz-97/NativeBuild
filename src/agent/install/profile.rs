//! Where each client reads skills and MCP servers.
use super::entry::{self, Entry, Format, SERVER};
use super::tree::Files;
use super::Record;
use crate::R;
use serde_json::json;
use std::path::{Path, PathBuf};

macro_rules! skills {
    ($($path:literal),* $(,)?) => {
        &[$(($path, include_bytes!(concat!("../../../skills/", $path)))),*]
    };
}

/// The skill tree ships inside the binary, so both always match.
const SKILLS: &[(&str, &[u8])] = skills![
    "nativebuild/SKILL.md",
    "nativebuild/scripts/plan.py",
    "nativebuild-build/SKILL.md",
    "nativebuild-build/references/options.md",
    "nativebuild-compose/SKILL.md",
    "nativebuild-compose/references/options.md",
    "nativebuild-containers/SKILL.md",
    "nativebuild-containers/references/options.md",
    "nativebuild-debug/SKILL.md",
    "nativebuild-debug/references/options.md",
    "nativebuild-performance/SKILL.md",
    "nativebuild-performance/references/options.md",
    "nativebuild-runtime/SKILL.md",
    "nativebuild-runtime/references/options.md",
    "nativebuild-scheduler/SKILL.md",
    "nativebuild-scheduler/references/options.md",
    "nativebuild-storage/SKILL.md",
    "nativebuild-storage/references/options.md",
    "nativebuild-test/SKILL.md",
    "nativebuild-test/references/options.md",
    "nativebuild-verify/SKILL.md",
    "nativebuild-verify/references/options.md",
];

#[derive(Clone, Copy, clap::ValueEnum)]
pub(super) enum Client {
    ClaudeCode,
    Codex,
    Cursor,
    Opencode,
}

impl Client {
    pub const ALL: [Self; 4] = [Self::ClaudeCode, Self::Codex, Self::Cursor, Self::Opencode];

    pub fn id(self) -> &'static str {
        match self {
            Self::ClaudeCode => "claude-code",
            Self::Codex => "codex",
            Self::Cursor => "cursor",
            Self::Opencode => "opencode",
        }
    }

    /// Clients whose installed release loaded this package in a trial.
    pub fn qualified(self) -> bool {
        matches!(self, Self::ClaudeCode | Self::Codex)
    }
}

pub(super) struct Profile {
    client: Client,
    home: PathBuf,
    config: PathBuf,
    pub tree: PathBuf,
}

impl Profile {
    pub fn locate(client: Client) -> R<Self> {
        let home = PathBuf::from(std::env::var_os("HOME").ok_or("Set HOME")?);
        let named = |name: &str| std::env::var_os(name).map(PathBuf::from);
        let (config, tree) = match client {
            Client::ClaudeCode => {
                let dir = named("CLAUDE_CONFIG_DIR").unwrap_or(home.join(".claude"));
                // Claude Code loads a plugin from here without a marketplace.
                let tree = dir.join("skills/nativebuild");
                (dir, tree)
            }
            Client::Codex => {
                let dir = named("CODEX_HOME").unwrap_or(home.join(".codex"));
                let tree = dir.join("skills/nativebuild");
                (dir, tree)
            }
            Client::Cursor => {
                let dir = home.join(".cursor");
                let tree = dir.join("plugins/local/nativebuild");
                (dir, tree)
            }
            Client::Opencode => {
                let dir = home.join(".config/opencode");
                let tree = dir.join("skills/nativebuild");
                (dir, tree)
            }
        };
        if !config.is_absolute() || !config.is_dir() {
            return Err(format!(
                "No {} profile at {}. Start the client once first",
                client.id(),
                config.display()
            )
            .into());
        }
        Ok(Self {
            client,
            home,
            config,
            tree,
        })
    }

    /// Other copies of these skills that the client would also list.
    pub fn duplicates(&self) -> Vec<PathBuf> {
        let mut places = vec![self.home.join(".agents/skills/nativebuild")];
        match self.client {
            Client::ClaudeCode => places.clear(),
            Client::Opencode => places.push(self.home.join(".claude/skills/nativebuild")),
            _ => (),
        }
        places.retain(|path| path.exists());
        places
    }

    pub fn files(&self, binary: &Path, args: &[String]) -> R<Files> {
        let nested = matches!(self.client, Client::ClaudeCode | Client::Cursor);
        let mut files: Files = SKILLS
            .iter()
            .map(|(path, bytes)| {
                let path = if nested {
                    format!("skills/{path}")
                } else {
                    path.to_string()
                };
                (path, bytes.to_vec())
            })
            .collect();
        let (manifest, servers) = match self.client {
            Client::ClaudeCode => (".claude-plugin/plugin.json", ".mcp.json"),
            Client::Cursor => (".cursor-plugin/plugin.json", "mcp.json"),
            Client::Codex | Client::Opencode => return Ok(files),
        };
        let about = json!({"name":SERVER,"version":env!("CARGO_PKG_VERSION"),
            "description":"Reviewed local builds, tests and containers"});
        let server = json!({"mcpServers":{SERVER:{"type":"stdio","command":text(binary)?,
            "args":args}}});
        files.insert(manifest.into(), serde_json::to_vec_pretty(&about)?);
        files.insert(servers.into(), serde_json::to_vec_pretty(&server)?);
        Ok(files)
    }

    pub fn entry(
        &self,
        binary: &Path,
        args: &[String],
        record: Option<&Record>,
    ) -> R<Option<Entry>> {
        let known: Vec<_> = record
            .into_iter()
            .flat_map(Record::known)
            .filter_map(|item| item.entry.as_ref())
            .collect();
        let command = text(binary)?;
        let (file, format, value) = match self.client {
            Client::ClaudeCode | Client::Cursor => return Ok(None),
            // JSON strings and arrays of strings are also valid TOML.
            Client::Codex => (
                "config.toml",
                Format::Toml,
                format!(
                    "[mcp_servers.{SERVER}]\ncommand = {}\nargs = {}\ntool_timeout_sec = 600\n",
                    json!(command),
                    json!(args)
                ),
            ),
            Client::Opencode => {
                let mut line = vec![command];
                line.extend(args.iter().map(String::as_str));
                let name = if self.config.join("opencode.jsonc").exists() {
                    "opencode.jsonc"
                } else {
                    "opencode.json"
                };
                (
                    name,
                    Format::Json,
                    format!("\"{SERVER}\": {}", json!({"type":"local","command":line})),
                )
            }
        };
        let file = self.config.join(file);
        entry::prepare(file, format, &value, &known).map(Some)
    }
}

fn text(path: &Path) -> R<&str> {
    path.to_str()
        .filter(|path| !path.chars().any(char::is_control))
        .ok_or_else(|| "Use paths without control characters".into())
}

pub fn arguments(roots: &[PathBuf], current_project: bool) -> R<Vec<String>> {
    let mut args = vec!["mcp".to_owned()];
    if current_project {
        args.push("--current-project".to_owned());
    }
    for root in roots {
        args.extend(["--root".to_owned(), text(root)?.to_owned()]);
    }
    Ok(args)
}
