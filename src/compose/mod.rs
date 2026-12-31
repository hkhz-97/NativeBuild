//! Offline Compose preview. The private merged model can contain secrets.
//! Only the explicit, value-free projections in this module reach stdout.
mod dev;
mod files;
mod input;
mod merge;
mod plan;
mod reconcile;
mod resources;
mod service;
mod stack;
pub(crate) use stack::{Operation, Stack};

use crate::R;
use files::{relative, Files};
use serde::Serialize;
use serde_json::json;
use std::collections::{BTreeMap, BTreeSet};
use std::path::PathBuf;

#[derive(clap::Subcommand)]
pub(crate) enum Action {
    /// Resolve selected files, profiles and dependencies into a read-only JSON report
    Plan(Options),
    /// Start the services of a Compose file for local development in Apple Container
    Start {
        #[command(flatten)]
        options: Options,
        /// Start exactly the reviewed services without a question
        #[arg(long, value_name = "SHA256")]
        approve: Option<String>,
    },
    /// Stop and remove the services from `compose start`. Keeps their volumes
    Stop {
        #[arg(default_value = ".")]
        project: PathBuf,
        /// Also delete the data in this project's volumes, after a question
        #[arg(long)]
        delete_volumes: bool,
        /// Delete exactly the reviewed volumes without a question
        #[arg(long, value_name = "SHA256", requires = "delete_volumes")]
        approve: Option<String>,
    },
    /// List the services from `compose start` with their ports
    Status {
        #[arg(default_value = ".")]
        project: PathBuf,
    },
    /// Review or finish an interrupted service replacement using its saved identities
    Recover {
        project: PathBuf,
        service: String,
        /// Apply the reviewed recovery. Omit for read-only inspection
        #[arg(long, value_name = "SHA256")]
        approve: Option<String>,
    },
}

#[derive(clap::Args)]
pub(crate) struct Options {
    #[arg(default_value = ".")]
    project: PathBuf,
    /// Relative Compose path. Repeat in merge order. Disables file discovery
    #[arg(short = 'f', long = "file", value_name = "PATH")]
    files: Vec<String>,
    /// Enable a profile. Repeat to combine profiles or pass '*' for all
    #[arg(long = "profile", value_name = "NAME")]
    profiles: Vec<String>,
    /// Interpolation file relative to the project. Replaces automatic .env loading
    #[arg(long = "env-file", value_name = "PATH")]
    env_files: Vec<String>,
    /// Limit the graph to named services and their dependencies
    #[arg(long = "service", value_name = "NAME")]
    services: Vec<String>,
}

#[derive(Clone, Serialize, PartialEq, Eq, PartialOrd, Ord)]
struct Issue {
    file: String,
    service: Option<String>,
    field: String,
    code: &'static str,
}

fn identifier(s: &str) -> bool {
    s.len() <= 128
        && s.as_bytes().first().is_some_and(u8::is_ascii_alphanumeric)
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
}

fn issue(file: &str, service: Option<&str>, field: &str, code: &'static str) -> Issue {
    Issue {
        file: file.to_owned(),
        service: service.filter(|s| identifier(s)).map(str::to_owned),
        field: if field.len() <= 384
            && field
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_' | b'.' | b'$'))
        {
            field.to_owned()
        } else {
            "<field>".into()
        },
        code,
    }
}

#[derive(Default)]
struct Model {
    files: Vec<String>,
    base: String,
    vars: BTreeMap<String, String>,
    shell: BTreeSet<String>,
    services: BTreeMap<String, merge::Service>,
    networks: BTreeSet<String>,
    internal: BTreeMap<String, bool>,
    volumes: BTreeSet<String>,
    issues: BTreeSet<Issue>,
}

impl Model {
    fn load(&mut self, options: &Options, files: &mut Files) -> Result<(), Issue> {
        let fail = |code| issue("<project>", None, "files", code);
        if options.files.len() > 32 || options.env_files.len() > 32 {
            return Err(fail("limit_exceeded"));
        }
        self.files = if options.files.is_empty() {
            files.defaults().map_err(fail)?
        } else {
            options
                .files
                .iter()
                .map(|name| {
                    relative("", name)
                        .filter(|s| !s.is_empty())
                        .ok_or_else(|| fail("unsafe_file"))
                })
                .collect::<Result<_, _>>()?
        };
        self.base = self.files[0].rsplit_once('/').map_or("", |x| x.0).into();
        for (key, value) in std::env::vars_os() {
            if let (Ok(key), Ok(value)) = (key.into_string(), value.into_string()) {
                if input::valid_var(&key) {
                    self.shell.insert(key.clone());
                    self.vars.insert(key, value);
                }
            }
        }
        let defaults = [".env".to_owned()];
        let envs = if options.env_files.is_empty() {
            &defaults[..]
        } else {
            &options.env_files[..]
        };
        let mut project_env = BTreeMap::new();
        for name in envs {
            let path = relative("", name)
                .ok_or_else(|| issue("<project>", None, "env_file", "unsafe_file"))?;
            let text = match files.read(&path) {
                Err("missing_file") if options.env_files.is_empty() => continue,
                Err(code) => return Err(issue(&path, None, "env_file", code)),
                Ok(text) => text,
            };
            let values = input::dotenv(&text, &self.vars, &project_env, &mut files.budget)
                .map_err(|e| issue(&path, None, &e.field, e.code))?;
            for (key, value) in values {
                if !self.shell.contains(&key) {
                    if let Some(value) = value {
                        project_env.insert(key, value);
                    } else {
                        project_env.remove(&key);
                    }
                }
            }
        }
        self.vars.extend(project_env);
        for file in self.files.clone() {
            let text = files
                .read(&file)
                .map_err(|code| issue(&file, None, "$", code))?;
            let doc = input::document(&text, &self.vars, &mut files.budget)
                .map_err(|e| issue(&file, e.service.as_deref(), &e.field, e.code))?;
            self.overlay(&file, doc);
            if self.services.len() > 1024 || self.issues.len() > 4096 {
                return Err(issue(&file, None, "services", "limit_exceeded"));
            }
        }
        Ok(())
    }
}

impl Model {
    fn resolve(options: &Options) -> R<(Self, serde_json::Value)> {
        let mut model = Model::default();
        let mut report = json!({
            "version":1,"executable":false,"services":{},"order":[],
            "inactive_services":[], "inactive_blockers":[],
            "required_approvals":[],"missing_capabilities":["stack_reconciliation"]
        });
        let result = Files::new(&options.project)
            .map_err(|_| issue("<project>", None, "project", "unsafe_project"))
            .and_then(|mut files| {
                model.load(options, &mut files)?;
                model.preview(options, &mut files, &mut report);
                Ok(())
            });
        if let Err(problem) = result {
            model.issues.insert(problem);
        }
        let blocked = !model.issues.is_empty();
        report["compatible"] = json!(!blocked);
        report["files"] = json!(model.files);
        report["blockers"] = serde_json::to_value(&model.issues)?;
        Ok((model, report))
    }
}

impl Action {
    pub(crate) fn execute(self) -> R<u8> {
        let options = match self {
            Self::Plan(options) => options,
            Self::Start { options, approve } => return dev::start(&options, approve.as_deref()),
            Self::Stop {
                project,
                delete_volumes,
                approve,
            } => return dev::stop(&project, delete_volumes, approve.as_deref()),
            Self::Status { project } => return dev::status(&project),
            Self::Recover {
                project,
                service,
                approve,
            } => return stack::recover(&project, &service, approve),
        };
        let (model, report) = Model::resolve(&options)?;
        println!("{report}");
        Ok(u8::from(!model.issues.is_empty()))
    }
}
