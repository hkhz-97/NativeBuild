//! Offline dependency hints. This report never authorizes a build or certifies migration.
use crate::R;
use regex::RegexSet;
use serde_json::{json, Value};
use std::collections::BTreeSet;
use std::path::Path;
use std::sync::LazyLock;

mod files;
mod recipes;
#[cfg(test)]
mod tests;

type Blockers = BTreeSet<&'static str>;

const DOCKER: &[(&str, &str)] = &[
    (
        "docker_cli",
        r"(?i)(?:^|[\s'\x22/;|&(])docker(?:-compose|\.exe)?(?:$|[\s'\x22;|&)])|\bbuildx\b|\bdocker/(?:build-push-action|login-action|setup-[\w-]+-action)\b",
    ),
    (
        "docker_sdk",
        r"(?i)\b(?:dockerode|docker-py|docker-java|testcontainers|docker\.from_env|docker\.dockerclient|docker/docker/client|docker\.dotnet|docker-modem|docker-api)\b",
    ),
    (
        "docker_host",
        r"(?i)\bDOCKER_(?:HOST|CONTEXT|TLS_VERIFY|CERT_PATH)\b",
    ),
    ("docker_socket", r"(?i)docker\.sock\b|docker_engine\b"),
    (
        "credential_helper",
        r"(?i)docker-credential-|\b(?:credsStore|credHelpers)\b",
    ),
    ("docker_engine", r"(?i)\bdockerd\b|\bdocker:[\w.-]*dind\b"),
];
fn dependencies(text: &str) -> Blockers {
    static SIGNALS: LazyLock<RegexSet> =
        LazyLock::new(|| RegexSet::new(DOCKER.iter().map(|(_, pattern)| pattern)).unwrap());
    SIGNALS
        .matches(text)
        .into_iter()
        .map(|i| DOCKER[i].0)
        .collect()
}

#[derive(Clone, Copy)]
enum Route {
    Native,
    Builder,
    Container,
    Unknown,
}

struct Task {
    kind: &'static str,
    path: String,
    name: String,
    route: Route,
    blockers: Blockers,
    targets: BTreeSet<String>,
    platforms: BTreeSet<String>,
    images: BTreeSet<String>,
    ports: BTreeSet<String>,
    mounts: Blockers,
    persistent_data: Blockers,
}

fn identifier(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"_.:-".contains(&c))
}

impl Task {
    fn new(kind: &'static str, path: &str, name: &str, route: Route) -> Self {
        let mut blockers = Blockers::new();
        let name = if identifier(name) {
            name
        } else {
            blockers.insert("unknown_name");
            "<unknown>"
        };
        Self {
            kind,
            path: path.into(),
            name: name.into(),
            route,
            blockers,
            targets: BTreeSet::new(),
            platforms: BTreeSet::new(),
            images: BTreeSet::new(),
            ports: BTreeSet::new(),
            mounts: Blockers::new(),
            persistent_data: Blockers::new(),
        }
    }
    fn observe(&mut self, text: &str) {
        self.blockers.extend(dependencies(text));
        if text.contains(['$', '\u{60}']) || text.contains("{{") {
            self.blockers.insert("dynamic_unknown");
        }
    }
    fn command(&mut self, text: &str) -> R<()> {
        self.observe(text);
        if self
            .blockers
            .iter()
            .any(|code| DOCKER.iter().any(|(name, _)| name == code))
        {
            self.route = if text.contains("docker build")
                || text.contains("docker image build")
                || text.contains("docker buildx build")
            {
                Route::Builder
            } else {
                Route::Container
            };
        }
        if self.blockers.contains("docker_cli") {
            for line in text.lines() {
                self.command_options(line)?;
            }
        }
        Ok(())
    }
    fn report(self) -> Value {
        let route = match self.route {
            Route::Native => "native",
            Route::Builder => "linux_builder",
            Route::Container => "linux_container",
            Route::Unknown => "unknown",
        };
        json!({"kind":self.kind,"path":self.path,"name":self.name,"route":route,
            "blockers":self.blockers,"targets":self.targets,"platforms":self.platforms,
            "images":self.images,"ports":self.ports,"mounts":self.mounts,"persistent_data":self.persistent_data})
    }
}

fn package(path: &str, text: &str, files: &files::Files, tasks: &mut Vec<Task>) -> R<()> {
    let pkg: Value = serde_json::from_str(text).map_err(|_| "Invalid package manifest")?;
    if !pkg.is_object() {
        return Err("Expected a package manifest object".into());
    }
    let scripts = super::definitions(&pkg)?;
    let mut manifest = Task::new("manifest", path, "dependencies", Route::Unknown);
    for field in [
        "dependencies",
        "devDependencies",
        "optionalDependencies",
        "peerDependencies",
    ] {
        if let Some(group) = pkg[field].as_object() {
            for name in group.keys() {
                manifest.blockers.extend(dependencies(name));
            }
        }
    }
    if !manifest.blockers.is_empty() {
        tasks.push(manifest)
    }
    let dir = Path::new(path).parent().unwrap();
    for (name, cmd) in scripts {
        let mut task = Task::new("script", path, &name, Route::Unknown);
        let parts: Vec<_> = cmd.split_ascii_whitespace().collect();
        match parts.as_slice() {
            ["tsc", "--noEmit"] => task.route = Route::Native,
            ["node", "--check", input, ..] => {
                if script_input(&mut task, files, dir, input)?.is_some() {
                    if parts.len() == 3 {
                        task.route = Route::Native;
                    } else {
                        task.blockers.insert("unknown_arguments");
                    }
                }
            }
            [tool, input, ..] if matches!(*tool, "node" | "sh" | "bash" | "python" | "python3") => {
                if let Some(body) = script_input(&mut task, files, dir, input)? {
                    task.route = Route::Native;
                    task.command(body)?;
                }
                task.blockers.insert("unreviewed_script");
            }
            _ => {
                task.blockers.insert("unreviewed_script");
            }
        }
        task.command(&cmd)?;
        tasks.push(task);
        if tasks.len() > 4096 {
            return Err("Too many inventory tasks".into());
        }
    }
    Ok(())
}

fn script_input<'a>(
    task: &mut Task,
    files: &'a files::Files,
    dir: &Path,
    arg: &str,
) -> R<Option<&'a str>> {
    let literal = arg.trim_matches(['\'', '"']);
    if task.local(literal)? && !literal.starts_with('-') {
        let path = dir.join(literal.trim_start_matches("./"));
        if let Some(body) = path.to_str().and_then(|name| files.text.get(name)) {
            return Ok(Some(body));
        }
    }
    task.blockers.insert("unreviewed_input");
    Ok(None)
}

fn dockerfile(name: &str) -> bool {
    name.split('.')
        .any(|p| matches!(p, "dockerfile" | "containerfile"))
        && !name.ends_with("dockerignore")
}

fn compose(name: &str) -> bool {
    (name.ends_with(".yml") || name.ends_with(".yaml"))
        && name
            .split('.')
            .any(|p| matches!(p, "compose" | "docker-compose"))
}

fn recipe(name: &str) -> bool {
    dockerfile(name) || compose(name)
}

fn executable_source(name: &str) -> bool {
    matches!(
        name,
        "go.mod"
            | "cargo.toml"
            | "pyproject.toml"
            | "pom.xml"
            | "requirements.txt"
            | "gemfile"
            | "composer.json"
    ) || name.rsplit_once('.').is_some_and(|(_, ext)| {
        matches!(
            ext,
            "js" | "cjs"
                | "mjs"
                | "ts"
                | "tsx"
                | "jsx"
                | "py"
                | "go"
                | "java"
                | "rs"
                | "php"
                | "rb"
                | "cs"
                | "kt"
                | "scala"
                | "swift"
                | "gradle"
                | "kts"
                | "c"
                | "cc"
                | "cpp"
                | "h"
                | "fs"
                | "csproj"
                | "groovy"
        )
    })
}

pub fn inspect(root: &Path) -> R<Value> {
    let files = files::Files::scan(root)?;
    let mut tasks = Vec::new();
    let mut unreviewed = files.skipped;
    for (path, text) in &files.text {
        let filename = path.rsplit('/').next().unwrap();
        let name = filename.to_ascii_lowercase();
        let yaml = name.ends_with(".yml") || name.ends_with(".yaml");
        if name == "package.json" {
            package(path, text, &files, &mut tasks)?;
        } else if dockerfile(&name) {
            tasks.push(recipes::dockerfile(path, filename, text)?);
        } else if compose(&name) {
            recipes::compose(path, text, &mut tasks)?;
        } else if (yaml
            && (path.contains(".github/workflows/")
                || path.contains(".gitlab")
                || path.contains(".circleci/")
                || name.starts_with("azure-pipelines")))
            || name == "jenkinsfile"
        {
            recipes::ci(path, text, &mut tasks)?;
        } else {
            let script = matches!(
                name.rsplit('.').next(),
                Some("sh" | "bash" | "zsh" | "ps1" | "service")
            ) || name == "makefile"
                || text.starts_with("#!");
            if !script && !executable_source(&name) {
                unreviewed = true;
                continue;
            }
            if script || !dependencies(text).is_empty() {
                let mut task = Task::new(
                    if script { "script" } else { "source" },
                    path,
                    filename,
                    Route::Unknown,
                );
                task.command(text)?;
                if script {
                    task.blockers.insert("unreviewed_script");
                }
                tasks.push(task);
            }
        }
        if tasks.len() > 4096 {
            return Err("Too many inventory tasks".into());
        }
    }
    let mut blockers: Blockers = tasks
        .iter()
        .flat_map(|t| t.blockers.iter().copied())
        .collect();
    if unreviewed {
        blockers.insert("unreviewed_files");
    }
    if tasks.is_empty() {
        blockers.insert("unknown_project");
    }
    let blocked = DOCKER.iter().any(|(code, _)| blockers.contains(code));
    let count = files.count;
    let fingerprint = files.fingerprint();
    Ok(
        json!({"schema_version":1,"offline":true,"fingerprint":fingerprint,
        "fingerprint_scope":"scanned_files_only","scanned_files":count,"blockers":blockers,"docker_free":blocked.then_some(false),
        "tasks":tasks.into_iter().map(Task::report).collect::<Vec<_>>()}),
    )
}
