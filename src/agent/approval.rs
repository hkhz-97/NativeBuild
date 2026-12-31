//! A project task needs a separate decision on a private host socket.
//! No tool argument or CLI digest can authorize it. A person answers in the
//! `nativebuild approve` window, or the launching host supplies its own socket.
use super::approve;
use super::image;
use super::mcp::discovery::{relative, Discovery};
use super::mode::{self, Mode};
use super::runs::Child;
use super::runtime;
use super::stack;
use crate::{detect, node::app, Action, Cli};
use clap::Parser;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::io::{BufRead, BufReader, Read, Write};
use std::os::unix::fs::{FileTypeExt, MetadataExt};
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

pub(super) type Reply<T> = Result<T, &'static str>;
const INVALID: &str = "Unsupported combination. Check the inspected task and tool schema.";
const MISSING: &str = "Task unavailable. Inspect again and check local prerequisites.";
const LARGE: &str = "Review too large. Narrow the request.";
/// The longest wait for a host decision.
const HOST_SECONDS: u64 = 120;
const REFUSED: &str = "Host approval unavailable or refused.";
pub(super) const STALE: &str = "The checkout, tool or plan changed. Request a new review.";

#[derive(Clone, Eq, PartialEq)]
pub(super) struct Plan {
    pub root: PathBuf,
    pub task: String,
    pub args: Vec<String>,
    pub review: Value,
    pub digest: Option<String>,
    pub inline: bool,
}

fn enabled(args: &Value, key: &str) -> bool {
    args[key] == true
}

// Parse the actual command before showing a review. All arguments here came
// from closed typed schemas and the final invocation uses the same dispatcher.
fn invocation(name: &str, args: &Value, root: &Path) -> Reply<(String, Vec<String>)> {
    let op = match name {
        "nativebuild_run_task" => "run",
        "nativebuild_build" => "build",
        "nativebuild_test" => "test",
        "nativebuild_verify" => "verify",
        "nativebuild_diagnose" => "doctor",
        "nativebuild_watch" => "watch",
        "nativebuild_bench" => "bench",
        "nativebuild_session" => match args["action"].as_str() {
            Some("test") => "test-session",
            Some("preflight") => "preflight-session",
            Some("verify") => "verify-session",
            _ => return Err(INVALID),
        },
        _ => return Err(INVALID),
    };
    let mut argv = vec![op.to_owned(), ".".to_owned()];
    if matches!(op, "run" | "watch" | "bench") {
        argv.push(args["task"].as_str().ok_or(INVALID)?.to_owned());
    }
    for (key, value) in args.as_object().ok_or(INVALID)? {
        if matches!(
            key.as_str(),
            "project" | "context" | "request_key" | "task" | "action" | "also"
        ) {
            continue;
        }
        let flag = format!("--{}", key.replace('_', "-"));
        match value {
            Value::Bool(true) => argv.push(flag),
            Value::Bool(false) => (),
            Value::Number(n) => argv.extend([flag, n.to_string()]),
            Value::String(s) => argv.extend([flag, s.clone()]),
            Value::Array(paths) => {
                if paths.is_empty() {
                    return Err(INVALID);
                }
                for item in paths {
                    let path = item.as_str().ok_or(INVALID)?;
                    relative(root, path)?;
                    argv.extend([flag.clone(), path.to_string()]);
                }
            }
            _ => return Err(INVALID),
        }
    }
    let mut parser = vec!["nativebuild".to_owned()];
    parser.extend(argv.clone());
    if op.ends_with("-session") {
        // The session names its task after it has checked the project.
        Cli::try_parse_from(parser).map_err(|_| INVALID)?;
        return Ok((String::new(), argv));
    }
    if op != "doctor" {
        parser.extend(["--approve".into(), "review".into()]);
    }
    let command = Cli::try_parse_from(parser).map_err(|_| INVALID)?.command;
    let task = match command {
        Action::Doctor { .. } => "doctor".to_owned(),
        Action::Run { task, .. } | Action::Watch { task, .. } | Action::Bench { task, .. } => task,
        other => other
            .shortcut()
            .map_err(|_| INVALID)?
            .ok_or(INVALID)?
            .to_owned(),
    };
    if matches!(task.as_str(), "test-files" | app::FILES_IN_PLACE_TASK)
        != args.get("file").is_some()
        || (args.get("changed").is_some() && !matches!(task.as_str(), "fast" | "test-affected"))
        || (task == "test-affected"
            && args.get("changed").is_none()
            && args.get("affected").is_none())
        || (enabled(args, "incremental")
            && !matches!(task.as_str(), "typecheck" | "typecheck-fast"))
    {
        return Err(INVALID);
    }
    Ok((task, argv))
}

impl Plan {
    pub fn inspect(server: &Discovery, name: &str, args: &Value) -> Reply<Self> {
        Ok(Self::open(server, name, args, false)?.0)
    }

    /// Plan a request. With `hold`, a v1 workflow keeps its CLI child waiting
    /// for the decision so that one inspection serves the review and the run.
    pub fn open(
        server: &Discovery,
        name: &str,
        args: &Value,
        hold: bool,
    ) -> Reply<(Self, Option<Child>)> {
        if image::builds(name, args) {
            return Ok((image::plan(server, args)?, None));
        }
        if let Some(plan) =
            runtime::plan(server, name, args).or_else(|| stack::plan(server, name, args))
        {
            return Ok((plan?, None));
        }
        let root = server.root(args["project"].as_str().or(args["context"].as_str()))?;
        let (task, argv) = invocation(name, args, root)?;
        // A hint for the option and launch form. The CLI validates the contract.
        let workflow = task == "verify"
            && detect::manifest(root).is_ok_and(|m| m["nativebuild"]["workflow"].is_object());
        if workflow && hold {
            let child = Child::hold(server, root, &argv)?;
            let raw = child.review().ok_or(MISSING)?;
            let plan = Self::new(server, root, name, args, (task, argv), &raw)?;
            return if plan.inline {
                Ok((plan, Some(child)))
            } else {
                Err(MISSING)
            };
        }
        let mut inspect = vec!["inspect".to_owned(), ".".to_owned()];
        for (key, applies) in [("repeat", true), ("workers", workflow)] {
            if let Some(count) = args[key].as_u64().filter(|_| applies) {
                inspect.extend([format!("--{key}"), count.to_string()]);
            }
        }
        let inspect: Vec<_> = inspect.iter().map(String::as_str).collect();
        let raw = server.read(root, &inspect)?;
        Ok((
            Self::new(server, root, name, args, (task, argv), &raw)?,
            None,
        ))
    }

    /// Plan a watch and the optional second project. Each has its own review.
    pub fn watch(server: &Discovery, args: &Value) -> Reply<(Self, Option<Self>)> {
        let one = |args: &Value| {
            let root = server.root(args["project"].as_str())?;
            let raw = server.read(root, &["inspect", "."])?;
            let options = invocation("nativebuild_watch", args, root)?;
            if raw["tasks"][&options.0]["watchable"] != true {
                return Err("Choose a watchable syntax or type check, or a cached fast suite.");
            }
            let mut plan = Self::new(server, root, "nativebuild_watch", args, options, &raw)?;
            // Later edits run without another decision, within this scope.
            plan.review["continuing"] = json!(true);
            Ok(plan)
        };
        let first = one(args)?;
        let second = match args["also"].as_array() {
            None => None,
            Some(_) if args.get("no_wait").is_some() => return Err(INVALID),
            Some(also) => {
                let mut options = json!({"project":also[0],"task":also[1]});
                for key in ["priority", "queue_timeout"] {
                    if let Some(value) = args.get(key) {
                        options[key] = value.clone();
                    }
                }
                let plan = one(&options)?;
                if plan.root == first.root {
                    return Err("Choose a different second project.");
                }
                Some(plan)
            }
        };
        Ok((first, second))
    }

    /// Resolve the checkout, exact CLI arguments and mode of a session.
    pub fn session_options<'a>(
        server: &'a Discovery,
        name: &str,
        args: &Value,
    ) -> Reply<(&'a Path, Vec<String>, String)> {
        let root = server.root(args["project"].as_str())?;
        let (_, mut argv) = invocation(name, args, root)?;
        if args.get("idle_seconds").is_none() {
            // Outlast the host decision. The CLI default can expire first.
            argv.extend(["--idle-seconds".into(), HOST_SECONDS.to_string()]);
        }
        let mut mode = argv[0].clone();
        for key in [
            "isolated",
            "file",
            "share_typescript",
            "threads",
            "native_imports",
            "prime_vitest",
        ] {
            if args.get(key).is_some() {
                mode.push_str(" --");
                mode.push_str(key);
            }
        }
        Ok((root, argv, mode))
    }

    /// Describe a session review. Its challenge stays with the server.
    pub fn session(server: &Discovery, root: &Path, args: &[String], event: &Value) -> Reply<Self> {
        let (Some(task), Some(digest), Some(_)) = (
            event["task"].as_str(),
            event["approval"].as_str(),
            event["source_hash"].as_str(),
        ) else {
            return Err(MISSING);
        };
        if event["event"] != "review"
            || event["project"] != crate::workspace::project_id(root).map_err(|_| MISSING)?
        {
            return Err(MISSING);
        }
        server.root(root.to_str())?;
        let mut writes = vec!["local run state"];
        if event["in_place"] == true {
            writes.extend(["live checkout", "local cache"]);
        } else {
            writes.push("temporary workspace");
        }
        if task.starts_with("verify") {
            writes.push("build output if produced");
        }
        let review = json!({
            "project":root,"task":task,"source_hash":event["source_hash"],"catalog":server.fingerprint(),
            "command":event["command"],"arguments":args,"writes":writes,"install":false,
            "cache_only":false,"workers":event["workers"],
            "pending":["full","database","linux","ci","build"],"unsandboxed":true,
            "session":{"reused":event["session_reused"].as_bool().or(event["modules_available"].as_bool()),
                "retains_process":event["in_place"]},
        });
        if review.to_string().len() > 6000 {
            return Err(LARGE);
        }
        Ok(Self {
            root: root.into(),
            task: task.to_owned(),
            args: args.to_vec(),
            digest: Some(digest.to_owned()),
            review,
            inline: true,
        })
    }

    /// Describe one CLI inspection. The same report must give the same plan.
    pub fn new(
        server: &Discovery,
        root: &Path,
        name: &str,
        args: &Value,
        (task, argv): (String, Vec<String>),
        raw: &Value,
    ) -> Reply<Self> {
        let workflow = task == "verify" && raw["tasks"]["verify"]["workflow"].is_object();
        server.root(root.to_str())?;
        let doctor = task == "doctor";
        let target = &raw["tasks"][&task];
        let digest = if doctor {
            None
        } else {
            Some(target["approval"].as_str().ok_or(MISSING)?.to_owned())
        };
        let application = target["application"] == true;
        let sqlite = !application
            && !workflow
            && raw["tasks"]["journey"].is_object()
            && matches!(task.as_str(), "journey" | "verify" | "preview");
        let workers = if workflow || matches!(task.as_str(), "fast" | "full") {
            Some(1)
        } else if application
            && (task.starts_with("test")
                || task.starts_with("integration")
                || task.starts_with("verify")
                || task == app::PREFLIGHT_TASK)
        {
            Some(2)
        } else {
            None
        };
        if (args.get("port").is_some() && !sqlite)
            || (args.get("workers").is_some() && workers.is_none())
        {
            return Err(INVALID);
        }
        let inline = workflow
            || (task == app::PREFLIGHT_TASK && name == "nativebuild_run_task")
            || (name == "nativebuild_test" && target["in_place"] == true);
        let hash = if doctor {
            &raw["source_hash"]
        } else {
            &target["source_hash"]
        };
        if !hash.is_string() {
            return Err(MISSING);
        }
        let mut writes = vec![];
        if !doctor {
            writes.extend(["local run state", "temporary workspace"]);
            if target["in_place"] == true {
                writes.push("live checkout");
            }
            if task.starts_with("build") || task.starts_with("verify") {
                writes.push("build output if produced");
            }
            if target["node_compile_cache"] == true
                || enabled(args, "incremental")
                || task.contains("reuse")
            {
                writes.push("local cache");
            }
            if sqlite || target["database"] == true || task.starts_with("integration") {
                writes.push("disposable database");
            }
        }
        let bench = name == "nativebuild_bench";
        if bench && target["benchmarkable"] != true {
            return Err("Choose a syntax or type check without installation.");
        }
        let mut review = json!({
            "project":root,"task":task,"source_hash":hash,"catalog":server.fingerprint(),
            "command":if doctor{json!("probe installed tool versions")}else{target["command"].clone()},
            "arguments":argv,"writes":writes,"install":target["install"]==true,
            "cache_only":target["cache_only"]==true,
            "workers":args["workers"].as_u64().or(workers),
            "pending":["full","database","linux","ci","build"],
            "unsandboxed":true, "inline_review":inline,
        });
        if bench {
            review["repetitions"] = json!(args["runs"].as_u64().unwrap_or(5));
            review["each_repetition"] = json!("one process on a fresh copy, one after another");
        }
        if review.to_string().len() > 6000 {
            return Err(LARGE);
        }
        Ok(Self {
            root: root.into(),
            task,
            args: argv,
            review,
            digest,
            inline,
        })
    }
}

// A missing or invalid peer leaves all plans in review-only mode. An open
// approval window counts from the next request, without a client restart.
pub(super) fn socket(server: &Discovery) -> Option<PathBuf> {
    let Some(path) = std::env::var_os("NATIVEBUILD_MCP_REVIEW_SOCKET") else {
        let dir = approve::path().ok()?.parent()?.canonicalize().ok()?;
        let path = private(server, dir.join("socket"))?;
        // A closed window can leave its socket behind.
        return UnixStream::connect(&path).is_ok().then_some(path);
    };
    private(server, path.into())
}

fn private(server: &Discovery, path: PathBuf) -> Option<PathBuf> {
    if !path.is_absolute()
        || path.canonicalize().ok()?.as_os_str() != path.as_os_str()
        || server.inside_checkout(&path)
    {
        return None;
    }
    let dir = path.parent()?.symlink_metadata().ok()?;
    let file = path.symlink_metadata().ok()?;
    let uid = unsafe { nix::libc::geteuid() };
    (dir.uid() == uid
        && dir.mode() & 0o077 == 0
        && file.uid() == uid
        && file.file_type().is_socket())
    .then_some(path)
}

/// A host with its own reviewer decides on everything.
fn mode() -> Mode {
    if std::env::var_os("NATIVEBUILD_MCP_REVIEW_SOCKET").is_some() {
        Mode::Ask
    } else {
        mode::current()
    }
}

/// Whether some request can run now, or this one if its review is known.
pub(super) fn available(server: &Discovery, review: Option<&Value>) -> bool {
    let decided = match review {
        Some(review) => mode().allows(review),
        None => mode() != Mode::Ask,
    };
    decided || socket(server).is_some()
}

pub(super) fn authorize(
    server: &Discovery,
    plan: &Plan,
    handle: &str,
    cancel: &AtomicBool,
) -> Reply<()> {
    if mode().allows(&plan.review) {
        return Ok(());
    }
    let path = socket(server).ok_or(REFUSED)?;
    let mut stream = UnixStream::connect(path).map_err(|_| REFUSED)?;
    stream
        .set_write_timeout(Some(Duration::from_secs(2)))
        .map_err(|_| REFUSED)?;
    stream
        .set_read_timeout(Some(Duration::from_millis(100)))
        .map_err(|_| REFUSED)?;
    let binding = json!([handle, plan.review, plan.digest]);
    let seal = format!("{:x}", Sha256::digest(binding.to_string().as_bytes()));
    let request = json!({"review":plan.review,"handle":handle,"binding":seal});
    writeln!(stream, "{request}").map_err(|_| REFUSED)?;
    let mut reader = BufReader::new(stream.take(256));
    let mut reply = Vec::new();
    let start = Instant::now();
    while start.elapsed() < Duration::from_secs(HOST_SECONDS) && !cancel.load(Ordering::Acquire) {
        match reader.read_until(b'\n', &mut reply) {
            Ok(0) => break,
            Ok(_) if reply.ends_with(b"\n") => {
                let decision: Value = serde_json::from_slice(&reply).map_err(|_| REFUSED)?;
                return if decision == json!({"allow":seal}) {
                    Ok(())
                } else {
                    Err(REFUSED)
                };
            }
            Err(e)
                if matches!(
                    e.kind(),
                    std::io::ErrorKind::WouldBlock | std::io::ErrorKind::TimedOut
                ) =>
            {
                continue
            }
            _ => break,
        }
    }
    Err(REFUSED)
}
