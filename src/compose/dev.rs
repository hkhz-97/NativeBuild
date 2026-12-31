//! `nativebuild compose start`. Run the services of an ordinary Compose file for
//! local development, each in its own Apple Container VM. Unlike `up`, this pulls
//! images, passes environment values and gives guests outbound network access.
use super::{files::Files, input, merge::Service, relative, Issue, Model, Options};
use crate::{agent::mode, detect, state_dir, workspace, R};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};
use std::fs::{DirBuilder, File};
use std::io::{self, IsTerminal, Write};
use std::net::{Ipv4Addr, SocketAddr, TcpStream};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

const OWNER: &str = "org.nativebuild.compose";
const SPEC: &str = "org.nativebuild.compose.spec";
const SERVICE: &str = "org.nativebuild.compose.service";
const NAMES: &str = "org.nativebuild.compose.names";
/// The time for a service to report healthy, after its own start period.
const HEALTHY: Duration = Duration::from_secs(60);

struct Unit {
    name: String,
    container: String,
    image: String,
    pull: String,
    /// Everything for `container run` except environment values.
    args: Vec<String>,
    tail: Vec<String>,
    env: BTreeMap<String, String>,
    volumes: Vec<String>,
    ports: Vec<u16>,
    health: Vec<String>,
    patience: Duration,
    job: bool,
}

impl Unit {
    fn spec(&self) -> String {
        let all = json!([self.image, self.args, self.tail, self.env]);
        format!("{:x}", Sha256::digest(all.to_string().as_bytes()))
    }

    fn review(&self) -> Value {
        json!({"image":self.image,"environment":self.env.keys().collect::<Vec<_>>(),
            "ports":self.ports.iter().map(|p| format!("127.0.0.1:{p}")).collect::<Vec<_>>(),
            "volumes":self.volumes,"runs_once":self.job,"definition":self.spec()})
    }
}

fn scalar(value: &Value) -> Option<String> {
    match value {
        Value::String(text) => Some(text.clone()),
        Value::Bool(_) | Value::Number(_) => Some(value.to_string()),
        _ => None,
    }
}

/// Compose splits a plain string into words. Quoting needs the list form.
fn words(value: &Value) -> Option<Vec<String>> {
    let words: Option<Vec<String>> = match value {
        Value::String(text) if !text.contains(['"', '\'', '\\', '$', '`']) => {
            Some(text.split_whitespace().map(str::to_owned).collect())
        }
        Value::Array(items) => items
            .iter()
            .map(|item| item.as_str().map(str::to_owned))
            .collect(),
        _ => None,
    };
    words.filter(|words| !words.is_empty())
}

fn seconds(value: Option<&Value>) -> u64 {
    let text = value.and_then(Value::as_str).unwrap_or_default();
    let part = |unit: &str| text.strip_suffix(unit)?.parse::<u64>().ok();
    if part("ms").or(part("us")).is_some() {
        return 1;
    }
    part("s")
        .or(part("m").map(|n| n * 60))
        .or(part("h").map(|n| n * 3600))
        .unwrap_or(0)
}

/// Differences that matter less in local development. The user sees them as notes.
fn tolerated(problem: &Issue) -> Option<&'static str> {
    match (problem.field.as_str(), problem.code) {
        ("container_name", "unsupported_field") => Some("container_name is ignored"),
        ("restart", "unbounded_or_unknown_restart") => {
            Some("restart is ignored. Run compose start again after a reboot or crash")
        }
        _ => None,
    }
}

struct Stack {
    id: String,
    prefix: String,
    units: Vec<Unit>,
    notes: BTreeSet<String>,
}

impl Stack {
    fn resolve(options: &Options) -> R<Result<Self, Value>> {
        let project = options.project.canonicalize()?;
        let id = workspace::project_id(&project)?;
        let (model, report) = Model::resolve(options)?;
        let mut notes = BTreeSet::new();
        let mut blockers = BTreeSet::new();
        for problem in &model.issues {
            match tolerated(problem) {
                Some(note) => {
                    let service = problem.service.as_deref().unwrap_or("project");
                    notes.insert(format!("{service}: {note}"));
                }
                None => {
                    blockers.insert(problem.clone());
                }
            }
        }
        let mut stack = Self {
            prefix: format!("nbd-{:.12}", id),
            id,
            units: vec![],
            notes,
        };
        if blockers.is_empty() {
            let order: Vec<_> = report["order"].as_array().into_iter().flatten().collect();
            let jobs: BTreeSet<&str> = order
                .iter()
                .filter_map(|name| model.services.get(name.as_str()?))
                .flat_map(|service| service.entries("depends_on"))
                .filter(|(_, dep)| dep["condition"] == "service_completed_successfully")
                .map(|(name, _)| name.as_str())
                .collect();
            let mut files = Files::new(&project)?;
            for name in order.iter().filter_map(|name| name.as_str()) {
                let service = &model.services[name];
                let job = jobs.contains(name);
                match stack.unit(&project, &model, &mut files, service, job) {
                    Ok(unit) => stack.units.push(unit),
                    Err(problem) => {
                        blockers.insert(problem);
                    }
                }
            }
        }
        Ok(if blockers.is_empty() {
            Ok(stack)
        } else {
            Err(json!(blockers))
        })
    }

    fn unit(
        &self,
        project: &Path,
        model: &Model,
        files: &mut Files,
        service: &Service,
        job: bool,
    ) -> Result<Unit, Issue> {
        let fail = |field: &str, code| service.problem(field, code);
        let text = |field: &str| service.data.get(field).and_then(Value::as_str);
        let name = service.name.clone();
        if name.len() > 40 {
            return Err(fail("", "service_name_too_long"));
        }
        let Some(image) = text("image").filter(|_| !service.data.contains_key("build")) else {
            return Err(fail("build", "build_the_image_first"));
        };
        let container = format!("{}-{name}", self.prefix);
        let mut names = vec![name.clone()];
        for (network, settings) in service.entries("networks") {
            if model.internal.get(network) == Some(&true) {
                return Err(fail(
                    &format!("networks.{network}"),
                    "internal_network_unsupported",
                ));
            }
            names.extend(
                settings["aliases"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(Value::as_str)
                    .map(str::to_owned),
            );
        }
        if model.internal.get("default") == Some(&true) {
            return Err(fail("networks", "internal_network_unsupported"));
        }
        let mut args: Vec<String> = ["--name", &container, "--platform", "linux/arm64"]
            .map(str::to_owned)
            .into();
        let mut add = |items: &[&str]| args.extend(items.iter().map(|item| item.to_string()));
        add(&["--network", &self.prefix]);
        add(&["--label", &format!("{OWNER}={}", self.id)]);
        add(&["--label", &format!("{SERVICE}={name}")]);
        add(&["--label", &format!("{NAMES}={}", names.join(" "))]);
        let mut ports = vec![];
        for port in service.list("ports") {
            let published = port["published"].as_u64().unwrap_or_default() as u16;
            add(&[
                "--publish",
                &format!("127.0.0.1:{published}:{}", port["target"]),
            ]);
            ports.push(published);
        }
        let mut volumes = vec![];
        for kind in ["volumes", "tmpfs"] {
            for (i, mount) in service.list(kind).iter().enumerate() {
                let field = format!("{kind}.{i}");
                let target = mount["target"].as_str().unwrap_or_default();
                let mode = if mount["read_only"] == true {
                    ":ro"
                } else {
                    ""
                };
                match (mount["type"].as_str(), mount["source"].as_str()) {
                    (Some("tmpfs"), _) => add(&["--tmpfs", target]),
                    (Some("volume"), Some(source)) => {
                        let volume = format!("{}-{source}", self.prefix);
                        add(&["--volume", &format!("{volume}:{target}{mode}")]);
                        volumes.push(volume);
                    }
                    (Some("volume"), None) => return Err(fail(&field, "named_volume_required")),
                    (Some("bind"), Some(source)) => {
                        let path = relative(&model.base, source)
                            .map(|path| project.join(path))
                            .filter(|path| !path.to_string_lossy().contains(':'))
                            .ok_or_else(|| fail(&field, "unsafe_or_missing_bind"))?;
                        add(&["--volume", &format!("{}:{target}{mode}", path.display())]);
                    }
                    _ => return Err(fail(&field, "unsupported_mount_type")),
                }
            }
        }
        if let Some(user) = service.data.get("user").and_then(scalar) {
            add(&["--user", &user]);
        }
        if let Some(dir) = text("working_dir") {
            add(&["--workdir", dir]);
        }
        let mut tail = vec![];
        if let Some(value) = service.data.get("entrypoint").filter(|v| !v.is_null()) {
            let mut parts = words(value).ok_or_else(|| fail("entrypoint", "use_a_list"))?;
            add(&["--entrypoint", &parts.remove(0)]);
            tail = parts;
        }
        if let Some(value) = service.data.get("command").filter(|v| !v.is_null()) {
            tail.extend(words(value).ok_or_else(|| fail("command", "use_a_list"))?);
        }
        let check = service.data.get("healthcheck");
        let health = match check.map(|check| &check["test"]) {
            _ if check.is_some_and(|check| check["disable"] == true) => vec![],
            Some(Value::String(script)) => {
                vec!["/bin/sh".into(), "-c".into(), script.clone()]
            }
            Some(Value::Array(items)) => {
                let items: Vec<_> = items.iter().filter_map(scalar).collect();
                match items.first().map(String::as_str) {
                    Some("CMD") => items[1..].to_vec(),
                    Some("CMD-SHELL") => {
                        vec!["/bin/sh".into(), "-c".into(), items[1..].join(" ")]
                    }
                    _ => vec![],
                }
            }
            _ => vec![],
        };
        Ok(Unit {
            env: environment(model, files, service)?,
            patience: HEALTHY
                + Duration::from_secs(seconds(check.and_then(|check| check.get("start_period")))),
            pull: text("pull_policy").unwrap_or("missing").to_owned(),
            image: image.to_owned(),
            name,
            container,
            args,
            tail,
            volumes,
            ports,
            health,
            job,
        })
    }
}

/// The values that the preview deliberately leaves out.
fn environment(
    model: &Model,
    files: &mut Files,
    service: &Service,
) -> Result<BTreeMap<String, String>, Issue> {
    let mut values = BTreeMap::new();
    for (i, name) in service.list("env_file").iter().enumerate() {
        let fail = |code| service.problem(&format!("env_file.{i}"), code);
        let path = name
            .as_str()
            .and_then(|path| relative(&model.base, path))
            .ok_or_else(|| fail("unsafe_env_file"))?;
        let text = files.read(&path).map_err(fail)?;
        let read = input::dotenv(&text, &model.vars, &values, &mut files.budget)
            .map_err(|problem| fail(problem.code))?;
        for (key, value) in read {
            match value {
                Some(value) => values.insert(key, value),
                None => values.remove(&key),
            };
        }
    }
    for (key, value) in service.entries("environment") {
        let value = scalar(value)
            .or_else(|| model.vars.get(key).cloned())
            .ok_or_else(|| service.problem(&format!("environment.{key}"), "missing_variable"))?;
        values.insert(key.clone(), value);
    }
    Ok(values)
}

struct Runtime {
    cli: PathBuf,
}

/// A container of this project as the runtime reports it.
struct Live {
    container: String,
    service: String,
    names: String,
    spec: String,
    running: bool,
    address: Option<Ipv4Addr>,
    ports: Vec<u64>,
}

impl Runtime {
    fn open(project: &Path) -> R<Self> {
        let cli = detect::tool("container", project).ok_or(
            "Install Apple Container first: https://github.com/apple/container/releases/latest",
        )?;
        Ok(Self { cli })
    }

    fn command(&self, args: &[&str]) -> Command {
        let mut command = Command::new(&self.cli);
        command.env_clear().env("PATH", "/usr/bin:/bin");
        if let Some(home) = std::env::var_os("HOME") {
            command.env("HOME", home);
        }
        command.args(args).stdin(Stdio::null());
        command
    }

    fn capture(&self, args: &[&str]) -> R<Vec<u8>> {
        let output = self.command(args).output()?;
        if !output.status.success() {
            let text = String::from_utf8_lossy(&output.stderr);
            let last = text.trim().lines().last().unwrap_or("no message");
            return Err(
                format!("container {}: {last}", args[..args.len().min(2)].join(" ")).into(),
            );
        }
        Ok(output.stdout)
    }

    fn rows(&self, args: &[&str]) -> R<Vec<Value>> {
        Ok(serde_json::from_slice(&self.capture(args)?)?)
    }

    fn ready(&self) -> bool {
        self.capture(&["system", "status"]).is_ok()
    }

    fn wake(&self) -> R<()> {
        if !self.ready() {
            println!("Starting Apple Container");
            self.capture(&["system", "start", "--disable-kernel-install"])
                .map_err(|_| "Apple Container does not start. Run: container system start")?;
        }
        Ok(())
    }

    fn list(&self, id: &str) -> R<Vec<Live>> {
        let mut found = vec![];
        for row in self.rows(&["list", "--all", "--format", "json"])? {
            let config = &row["configuration"];
            let label = |key: &str| {
                config["labels"][key]
                    .as_str()
                    .unwrap_or_default()
                    .to_owned()
            };
            if label(OWNER) != id {
                continue;
            }
            found.push(Live {
                container: config["id"]
                    .as_str()
                    .ok_or("Missing container ID")?
                    .to_owned(),
                service: label(SERVICE),
                names: label(NAMES),
                spec: label(SPEC),
                running: row["status"]["state"] == "running",
                address: row["status"]["networks"][0]["ipv4Address"]
                    .as_str()
                    .and_then(|text| text.split('/').next()?.parse().ok()),
                ports: config["publishedPorts"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(|port| port["hostPort"].as_u64())
                    .collect(),
            });
        }
        Ok(found)
    }

    /// The owner label of each volume or network, by name.
    fn owners(&self, kind: &str) -> R<BTreeMap<String, String>> {
        Ok(self
            .rows(&[kind, "list", "--format", "json"])?
            .iter()
            .filter_map(|row| {
                let owner = row["configuration"]["labels"][OWNER]
                    .as_str()
                    .unwrap_or_default();
                Some((row["id"].as_str()?.to_owned(), owner.to_owned()))
            })
            .collect())
    }

    /// Returns true if it created the resource.
    fn ensure(&self, kind: &str, name: &str, id: &str) -> R<bool> {
        match self.owners(kind)?.get(name) {
            Some(owner) if owner == id => Ok(false),
            Some(_) => {
                Err(format!("The {kind} {name} exists and NativeBuild did not create it").into())
            }
            None => {
                self.capture(&[kind, "create", "--label", &format!("{OWNER}={id}"), name])?;
                Ok(true)
            }
        }
    }

    fn pull(&self, unit: &Unit) -> R<()> {
        let present = self.capture(&["image", "inspect", &unit.image]).is_ok();
        match (unit.pull.as_str(), present) {
            ("never", false) => {
                return Err(format!("{} is not available locally", unit.image).into())
            }
            ("always", _) | (_, false) => {
                println!("Pulling {}", unit.image);
                self.capture(&["image", "pull", "--platform", "linux/arm64", &unit.image])?;
            }
            _ => (),
        }
        Ok(())
    }

    fn volumes(&self, unit: &Unit, id: &str) -> R<()> {
        for name in &unit.volumes {
            if self.ensure("volume", name, id)? {
                // Databases refuse a directory that holds this ext4 folder.
                let mount = format!("{name}:/nativebuild-volume");
                let _ = self.capture(&[
                    "run",
                    "--rm",
                    "--progress",
                    "none",
                    "--platform",
                    "linux/arm64",
                    "--user",
                    "0",
                    "--entrypoint",
                    "rmdir",
                    "--volume",
                    &mount,
                    &unit.image,
                    "/nativebuild-volume/lost+found",
                ]);
            }
        }
        Ok(())
    }

    fn launch(&self, unit: &Unit, id: &str) -> R<Command> {
        let mut command = self.command(&["run", "--progress", "none"]);
        command.arg(if unit.job { "--rm" } else { "--detach" });
        command.args(&unit.args);
        let names = hosts(id)?;
        let names = names
            .to_str()
            .filter(|path| !path.contains(':'))
            .ok_or("Use a NATIVEBUILD_HOME without colons")?;
        command.args(["--volume", &format!("{names}:/etc/hosts:ro")]);
        command.args(["--label", &format!("{SPEC}={}", unit.spec())]);
        for (key, value) in &unit.env {
            // Values stay out of the process list. The CLI itself needs these two.
            if matches!(key.as_str(), "PATH" | "HOME") {
                command.args(["--env", &format!("{key}={value}")]);
            } else {
                command.env(key, value).args(["--env", key]);
            }
        }
        command.arg(&unit.image).args(&unit.tail);
        Ok(command)
    }

    /// Every guest mounts this file as /etc/hosts and sees a change at once.
    /// Write it in place, because a replaced file would stay hidden from them.
    fn publish(&self, id: &str) -> R<()> {
        let mut text = String::from("127.0.0.1 localhost\n");
        for item in self.list(id)?.iter().filter(|item| item.running) {
            if let Some(address) = item.address {
                text.push_str(&format!("{address} {} {}\n", item.names, item.container));
            }
        }
        let mut file = File::options()
            .create(true)
            .truncate(false)
            .write(true)
            .mode(0o644)
            .open(hosts(id)?)?;
        file.write_all(text.as_bytes())?;
        file.set_len(text.len() as u64)?;
        Ok(())
    }

    fn healthy(&self, unit: &Unit) -> R<bool> {
        if unit.health.is_empty() {
            return Ok(true);
        }
        // The PostgreSQL image first runs a private server for its setup scripts.
        // It only listens on a socket, so ask for the final server over TCP.
        let mut command = self.command(&["exec", "--env", "PGHOST=127.0.0.1", &unit.container]);
        let mut child = command
            .args(&unit.health)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()?;
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if let Some(status) = child.try_wait()? {
                return Ok(status.success());
            }
            if Instant::now() >= deadline {
                child.kill()?;
                child.wait()?;
                return Ok(false);
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    fn wait(&self, unit: &Unit, id: &str) -> R<()> {
        let deadline = Instant::now() + unit.patience;
        if unit.health.is_empty() {
            // Notice a program that ends at once.
            std::thread::sleep(Duration::from_millis(500));
        }
        loop {
            let running = self
                .list(id)?
                .iter()
                .any(|item| item.container == unit.container && item.running);
            let reason = if !running {
                "stopped"
            } else if self.healthy(unit)? {
                return Ok(());
            } else if Instant::now() >= deadline {
                "did not become healthy"
            } else {
                std::thread::sleep(Duration::from_millis(200));
                continue;
            };
            return Err(format!(
                "{} {reason}. Read its output with: container logs {}",
                unit.name, unit.container
            )
            .into());
        }
    }

    fn remove(&self, container: &str) -> R<()> {
        self.capture(&["stop", "--time", "10", container])?;
        self.capture(&["delete", container])?;
        Ok(())
    }

    fn start(&self, unit: &Unit, id: &str) -> R<()> {
        self.publish(id)?;
        self.volumes(unit, id)?;
        if unit.job {
            println!("Running {}", unit.name);
            return if self.launch(unit, id)?.status()?.success() {
                Ok(())
            } else {
                Err(format!("{} failed", unit.name).into())
            };
        }
        for port in &unit.ports {
            let address = SocketAddr::from((Ipv4Addr::LOCALHOST, *port));
            if TcpStream::connect_timeout(&address, Duration::from_millis(500)).is_ok() {
                return Err(format!(
                    "Port {port} is in use. Stop the other program first, for example the same database in Docker"
                )
                .into());
            }
        }
        println!("Starting {}", unit.name);
        let output = self.launch(unit, id)?.stdout(Stdio::null()).output()?;
        if !output.status.success() {
            let text = String::from_utf8_lossy(&output.stderr);
            // The runtime keeps a container whose start failed.
            let _ = self.capture(&["delete", &unit.container]);
            return Err(format!("{}: {}", unit.name, text.trim()).into());
        }
        self.publish(id)
    }
}

fn folder() -> R<PathBuf> {
    let dir = state_dir()?.join("compose");
    DirBuilder::new().recursive(true).mode(0o700).create(&dir)?;
    Ok(dir)
}

fn hosts(id: &str) -> R<PathBuf> {
    Ok(folder()?.join(format!("{id}.hosts")))
}

fn lock(id: &str) -> R<File> {
    let file = File::options()
        .create(true)
        .truncate(false)
        .write(true)
        .mode(0o600)
        .open(folder()?.join(format!("{id}.lock")))?;
    file.try_lock()
        .map_err(|_| "Another compose command is running for this project")?;
    Ok(file)
}

/// Decide with a digest, the bypass mode or a person at this terminal.
/// Returns false after printing a review.
fn agreed(review: Value, approve: Option<&str>, question: &str) -> R<bool> {
    let digest = format!("{:x}", Sha256::digest(review.to_string().as_bytes()));
    if let Some(approve) = approve {
        return if approve == digest {
            Ok(true)
        } else {
            Err("The review changed. Run the command without --approve again".into())
        };
    }
    if mode::bypassed() {
        return Ok(true);
    }
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
        let mut review = review;
        review["approval"] = json!(digest);
        println!("{review}");
        return Ok(false);
    }
    print!("{question} [y/N] ");
    io::stdout().flush()?;
    let mut answer = String::new();
    io::stdin().read_line(&mut answer)?;
    if matches!(answer.trim(), "y" | "Y" | "yes") {
        return Ok(true);
    }
    println!("Nothing changed.");
    Ok(false)
}

pub(super) fn start(options: &Options, approve: Option<&str>) -> R<u8> {
    let stack = match Stack::resolve(options)? {
        Ok(stack) => stack,
        Err(blockers) => {
            println!("{}", json!({"action":"start","blockers":blockers}));
            return Ok(1);
        }
    };
    let services: BTreeMap<_, _> = stack
        .units
        .iter()
        .map(|unit| (&unit.name, unit.review()))
        .collect();
    let review = json!({"action":"start","project":stack.id,"services":services,
        "notes":stack.notes,"effects":["pull missing images","start one VM per service",
            "allow outbound network access","publish ports on 127.0.0.1 only",
            "replace a changed container and keep its volumes"]});
    let interactive = io::stdout().is_terminal();
    if interactive && approve.is_none() {
        for unit in &stack.units {
            let ports: Vec<_> = unit
                .ports
                .iter()
                .map(|p| format!("localhost:{p}"))
                .collect();
            println!("  {}  {}  {}", unit.name, unit.image, ports.join(" "));
        }
        for note in &stack.notes {
            println!("  Note: {note}");
        }
    }
    if !agreed(review, approve, "Start these services?")? {
        return Ok(0);
    }
    let _lock = lock(&stack.id)?;
    let runtime = Runtime::open(&options.project.canonicalize()?)?;
    runtime.wake()?;
    runtime.ensure("network", &stack.prefix, &stack.id)?;
    for unit in &stack.units {
        let live = runtime.list(&stack.id)?;
        if let Some(old) = live.iter().find(|item| item.container == unit.container) {
            if old.running && old.spec == unit.spec() {
                runtime.wait(unit, &stack.id)?;
                println!("{} is already running", unit.name);
                continue;
            }
            runtime.remove(&old.container)?;
        }
        runtime.pull(unit)?;
        runtime.start(unit, &stack.id)?;
        if !unit.job {
            runtime.wait(unit, &stack.id)?;
            println!("{} is ready", unit.name);
        }
    }
    Ok(0)
}

pub(super) fn stop(project: &Path, volumes: bool, approve: Option<&str>) -> R<u8> {
    let project = project.canonicalize()?;
    let id = workspace::project_id(&project)?;
    let _lock = lock(&id)?;
    let runtime = Runtime::open(&project)?;
    if !runtime.ready() {
        if volumes {
            return Err("Apple Container is not running. Run: container system start".into());
        }
        println!("Nothing is running.");
        return Ok(0);
    }
    let owned = |kind: &str| -> R<Vec<String>> {
        Ok(runtime
            .owners(kind)?
            .into_iter()
            .filter(|(_, owner)| *owner == id)
            .map(|(name, _)| name)
            .collect())
    };
    let data = if volumes { owned("volume")? } else { vec![] };
    if !data.is_empty() {
        let review = json!({"action":"stop","project":id,"deletes_volumes":data});
        let question = format!("Permanently delete the data in {}?", data.join(", "));
        if !agreed(review, approve, &question)? {
            return Ok(0);
        }
    }
    for item in runtime.list(&id)? {
        runtime.remove(&item.container)?;
        println!("Stopped {}", item.service);
    }
    match std::fs::remove_file(hosts(&id)?) {
        Err(error) if error.kind() != io::ErrorKind::NotFound => return Err(error.into()),
        _ => (),
    }
    for name in owned("network")? {
        runtime.capture(&["network", "delete", &name])?;
    }
    for name in data {
        runtime.capture(&["volume", "delete", &name])?;
        println!("Deleted {name}");
    }
    Ok(0)
}

pub(super) fn status(project: &Path) -> R<u8> {
    let project = project.canonicalize()?;
    let id = workspace::project_id(&project)?;
    let runtime = Runtime::open(&project)?;
    let live = if runtime.ready() {
        runtime.list(&id)?
    } else {
        vec![]
    };
    let rows: Vec<_> = live
        .iter()
        .map(|item| {
            json!({"service":item.service,"running":item.running,"container":item.container,
                "ports":item.ports.iter().map(|p| format!("127.0.0.1:{p}")).collect::<Vec<_>>()})
        })
        .collect();
    println!("{}", json!({"services":rows}));
    Ok(0)
}

#[cfg(test)]
mod tests {
    use super::super::issue;
    use super::*;

    #[test]
    fn splits_only_plain_commands() {
        assert_eq!(
            words(&json!("redis-server --save 60")).unwrap(),
            ["redis-server", "--save", "60"]
        );
        assert_eq!(words(&json!(["a", "b c"])).unwrap(), ["a", "b c"]);
        for bad in [json!("sh -c 'x'"), json!(""), json!([]), json!([1])] {
            assert!(words(&bad).is_none(), "{bad}");
        }
        assert_eq!(seconds(Some(&json!("2m"))), 120);
        assert_eq!(seconds(None), 0);
        assert!(tolerated(&issue("f", None, "privileged", "unsupported_field")).is_none());
    }
}
