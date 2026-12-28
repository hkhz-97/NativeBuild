//! Shared validation for policy previews and opt-in admission.
use crate::R;
use nix::libc;
use serde_core::de::{Deserialize, Deserializer, Error, MapAccess, Visitor};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::fs::File;
use std::io::{ErrorKind, Read};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

const MAX_BYTES: u64 = 64 * 1024;
pub(super) const PRIORITIES: &[&str] = &["background", "low", "normal", "high"];

fn base_task(name: &str) -> Option<&str> {
    Some(match name {
        "test-affected"
        | "test-files"
        | "test-threads"
        | "test-in-place"
        | "test-in-place-compile-cache"
        | "test-in-place-compile-cache-threads"
        | crate::node::app::FILES_IN_PLACE_TASK
        | crate::node::app::NATIVE_IMPORTS_TASK => "test",
        "integration-threads" => "integration",
        "verify-threads" | "verify-in-place" | crate::node::app::PREFLIGHT_TASK => "verify",
        "build-reuse" | "build-reuse-compiler" | "build-in-place" => "build",
        "typecheck-fast" => "typecheck",
        "build" | "check" | "typecheck" | "test" | "fast" | "full" | "integration" | "verify"
        | "preview" | "journey" | "lint" | "knip" | "image" => name,
        _ => return None,
    })
}

fn allows_workers(name: &str) -> bool {
    matches!(name, "test" | "fast" | "full" | "integration" | "verify")
}

// serde_json::Value normally keeps the last occurrence of a key. Reject ambiguous
// policies before applying defaults, even for differently escaped key spellings.
struct Section(Value);
impl<'de> Deserialize<'de> for Section {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        d.deserialize_map(Section(Value::Null))
    }
}
impl<'de> Visitor<'de> for Section {
    type Value = Self;
    fn expecting(&self, fmt: &mut std::fmt::Formatter) -> std::fmt::Result {
        fmt.write_str("a configuration object")
    }
    fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> Result<Self, M::Error> {
        let mut object = Map::new();
        while let Some(key) = map.next_key::<String>()? {
            if object.contains_key(&key) {
                return Err(M::Error::custom(format!("duplicate key {key:?}")));
            }
            let section = matches!(
                key.as_str(),
                "scheduler" | "tasks" | "cpu" | "memory" | "queue" | "history"
            ) || base_task(&key).is_some();
            let value = if section {
                map.next_value::<Section>().map(|v| v.0)
            } else {
                map.next_value::<Value>()
            }
            .map_err(|e| M::Error::custom(format!("{key}.{e}")))?;
            object.insert(key, value);
        }
        Ok(Section(Value::Object(object)))
    }
}

fn trusted(meta: &std::fs::Metadata) -> bool {
    meta.mode() & 0o022 == 0 && meta.uid() == unsafe { libc::geteuid() }
}

enum Source<'a> {
    Machine(Option<&'a Path>),
    Project,
}

fn read(path: &Path, source: Source<'_>) -> R<(Value, Option<String>)> {
    let machine = matches!(source, Source::Machine(_));
    let absent = || Ok((json!({}), None));
    let dir = path.parent().ok_or("Expected a policy directory")?;
    let info = match dir.symlink_metadata() {
        Ok(info) => info,
        Err(e) if e.kind() == ErrorKind::NotFound && machine => return absent(),
        Err(e) => return Err(e.into()),
    };
    if !info.is_dir() || (machine && !trusted(&info)) {
        return Err("Expected a trusted directory, without a symlink".into());
    }
    let file = match File::options()
        .read(true)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW)
        .open(path)
    {
        Ok(file) => file,
        Err(e) if e.kind() == ErrorKind::NotFound => return absent(),
        Err(e) => return Err(e.into()),
    };
    let meta = file.metadata()?;
    if !meta.is_file() || meta.nlink() != 1 {
        return Err("Expected a regular file with one link".into());
    }
    if let Source::Machine(project) = source {
        let dir = dir.canonicalize()?;
        if !trusted(&meta) || project.is_some_and(|root| dir.starts_with(root)) {
            return Err("Machine policy must be owned by this user, outside the project and writable only by its owner".into());
        }
    }
    let mut bytes = Vec::new();
    file.take(MAX_BYTES + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > MAX_BYTES {
        return Err("Policy exceeds 64 KiB".into());
    }
    let value = serde_json::from_slice::<Section>(&bytes)?.0;
    Ok((value, Some(format!("{:x}", Sha256::digest(bytes)))))
}

fn keys(value: &Value, path: &str, allowed: &[&str]) -> R<()> {
    for name in value
        .as_object()
        .ok_or_else(|| format!("{path} must be an object"))?
        .keys()
    {
        if !allowed.contains(&name.as_str()) {
            return Err(format!("Unknown setting {path}{name:?}").into());
        }
    }
    Ok(())
}

fn number(value: &Value, key: &str, min: u64, max: u64) -> R<u64> {
    value
        .as_u64()
        .filter(|n| (min..=max).contains(n))
        .ok_or_else(|| format!("{key} must be an integer in {min}..={max}").into())
}

pub(super) fn priority_rank(value: &Value, key: &str) -> R<usize> {
    PRIORITIES
        .iter()
        .position(|&s| value == s)
        .ok_or_else(|| format!("{key} must be background, low, normal or high").into())
}

pub(super) fn hardware() -> R<(u64, u64)> {
    let count = |key| {
        u64::try_from(unsafe { libc::sysconf(key) })
            .ok()
            .filter(|&n| n > 0)
    };
    let cores = count(libc::_SC_NPROCESSORS_ONLN).ok_or("Cannot determine CPU count")?;
    let bytes = count(libc::_SC_PHYS_PAGES)
        .and_then(|n| n.checked_mul(count(libc::_SC_PAGESIZE)?))
        .ok_or("Cannot determine physical memory")?;
    Ok((cores, bytes / (1024 * 1024)))
}

fn machine(raw: &Value, sources: &mut Value) -> R<(Value, u64)> {
    keys(raw, "", &["scheduler"])?;
    let config = &raw["scheduler"];
    let mut limits = json!({
        "enabled": false,
        "strategy": "static",
        "max_concurrent": 4,
        "max_per_project": 2,
        "max_heavy": 1,
        "max_full_checks": 1,
        "max_priority": "normal",
        "max_workers": 4,
        "cpu": {"reserve_cores": 0, "target_utilization_percent": 85, "adaptive_workers": false},
        "memory": {"reserve_mib": 0, "max_usage_percent": 80, "pause_on_pressure": true},
        "queue": {
            "policy": "fair", "aging_interval_seconds": 60,
            "default_timeout_seconds": 3600, "max_pending": 100
        },
        "history": {"retention_days": 30}
    });
    let (cores, mib) = hardware()?;
    fn apply(target: &mut Value, input: &Value, path: &str, sources: &mut Value) -> R<()> {
        let defaults = target.as_object_mut().unwrap();
        if let Some(obj) = input.as_object() {
            if let Some(name) = obj.keys().find(|k| !defaults.contains_key(*k)) {
                return Err(format!("Unknown setting {path}.{name}").into());
            }
        }
        for (k, v) in defaults {
            let key = format!("{path}.{k}");
            if v.is_object() {
                apply(v, &input[k], &key, sources)?;
                continue;
            }
            let Some(x) = input.get(k) else {
                sources[key] = json!("default");
                continue;
            };
            match k.as_str() {
                "strategy" if x != "static" && x != "adaptive" => {
                    return Err(format!("{key} must be static or adaptive").into())
                }
                "policy" if x != "fair" && x != "fifo" => {
                    return Err(format!("{key} must be fair or fifo").into())
                }
                "max_priority" => {
                    priority_rank(x, &key)?;
                }
                "max_workers" => {
                    number(x, &key, 1, 4)?;
                }
                "target_utilization_percent" | "max_usage_percent" => {
                    number(x, &key, 1, 100)?;
                }
                "reserve_cores" | "reserve_mib" => {
                    number(x, &key, 0, u32::MAX.into())?;
                }
                _ if v.is_number() => {
                    number(x, &key, 1, u32::MAX.into())?;
                }
                _ if v.is_boolean() && !x.is_boolean() => {
                    return Err(format!("{key} must be a boolean").into())
                }
                _ => (),
            }
            *v = x.clone();
            sources[key] = json!("machine");
        }
        Ok(())
    }
    apply(&mut limits, config, "scheduler", sources)?;
    if config.get("max_per_project").is_none()
        && limits["max_concurrent"].as_u64() < limits["max_per_project"].as_u64()
    {
        limits["max_per_project"] = limits["max_concurrent"].clone();
        sources["scheduler.max_per_project"] = sources["scheduler.max_concurrent"].clone();
    }
    for (name, parent) in [
        ("max_per_project", "max_concurrent"),
        ("max_heavy", "max_concurrent"),
        ("max_full_checks", "max_heavy"),
    ] {
        if limits[name].as_u64() > limits[parent].as_u64() {
            return Err(format!("scheduler.{name} exceeds scheduler.{parent}").into());
        }
    }
    number(
        &limits["cpu"]["reserve_cores"],
        "scheduler.cpu.reserve_cores",
        0,
        cores - 1,
    )?;
    if limits["strategy"] == "static" && limits["cpu"]["adaptive_workers"] == true {
        return Err("scheduler.cpu.adaptive_workers requires adaptive strategy".into());
    }
    let memory = &limits["memory"];
    let reserve = number(
        &memory["reserve_mib"],
        "scheduler.memory.reserve_mib",
        0,
        mib - 1,
    )?;
    let available = (mib - reserve).min(mib * memory["max_usage_percent"].as_u64().unwrap() / 100);
    Ok((limits, available))
}

fn project_caps(raw: &Value, machine: &Value, sources: &mut Value) -> R<Value> {
    keys(raw, "", &["tasks", "scheduler"])?;
    if let Some(config) = raw.get("scheduler") {
        keys(
            config,
            "scheduler.",
            &["max_concurrent", "max_heavy", "max_full_checks"],
        )?;
    }
    let mut caps = json!({});
    let mut ceiling = u64::MAX;
    let mut source = json!("default");
    for (name, limit) in [
        ("max_concurrent", "max_per_project"),
        ("max_heavy", "max_heavy"),
        ("max_full_checks", "max_full_checks"),
    ] {
        let max = machine[limit].as_u64().unwrap();
        if max <= ceiling {
            ceiling = max;
            source = sources[format!("scheduler.{limit}")].clone();
        }
        if let Some(value) = raw["scheduler"].get(name) {
            ceiling = number(value, &format!("scheduler.{name}"), 1, ceiling)?;
            source = json!("project");
        }
        caps[name] = json!(ceiling);
        sources[format!("project.{name}")] = source.clone();
    }
    Ok(caps)
}

fn validate_task(name: &str, options: &Value, machine: &Value, available: u64) -> R<()> {
    let base = base_task(name).ok_or_else(|| format!("Unknown scheduler task {name:?}"))?;
    if name != base {
        return Err(format!("Use tasks.{base} instead of tasks.{name}").into());
    }
    let path = format!("tasks.{name}.");
    keys(
        options,
        &path,
        &[
            "max_workers",
            "priority",
            "estimated_memory_mib",
            "exclusive",
        ],
    )?;
    if let Some(max) = options.get("max_workers") {
        if !allows_workers(name) {
            return Err(format!("{path}max_workers only applies to test tasks").into());
        }
        number(
            max,
            &format!("{path}max_workers"),
            1,
            machine["max_workers"].as_u64().unwrap(),
        )?;
    }
    if let Some(priority) = options.get("priority") {
        if priority_rank(priority, &format!("{path}priority"))?
            > priority_rank(&machine["max_priority"], "scheduler.max_priority")?
        {
            return Err(format!("{path}priority exceeds scheduler.max_priority").into());
        }
    }
    if let Some(estimate) = options.get("estimated_memory_mib") {
        number(
            estimate,
            &format!("{path}estimated_memory_mib"),
            1,
            available,
        )?;
    }
    if let Some(list) = options.get("exclusive") {
        let names = list
            .as_array()
            .ok_or_else(|| format!("{path}exclusive must be an array"))?;
        let mut seen = std::collections::BTreeSet::new();
        for entry in names {
            let s = entry.as_str().unwrap_or_default();
            if s.is_empty()
                || s.len() > 128
                || !s
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
                || !seen.insert(s)
            {
                return Err(format!("{path}exclusive needs unique resource names (1 to 128 ASCII letters, digits, dot, dash or underscore)").into());
            }
        }
    }
    Ok(())
}

pub(super) fn machine_priority_limit(home: &Path) -> R<usize> {
    let (global, _) = read(&home.join("config.json"), Source::Machine(None))?;
    let (limits, _) = machine(&global, &mut json!({}))?;
    priority_rank(&limits["max_priority"], "scheduler.max_priority")
}

pub fn resolve(
    home: &Path,
    project: &Path,
    task: &str,
    priority: Option<&str>,
    workers: Option<u8>,
) -> R<Value> {
    let root = project.canonicalize()?;
    let machine_path = home.join("config.json");
    let machine_file = read(&machine_path, Source::Machine(Some(&root)))
        .map_err(|e| format!("{}: {e}", machine_path.display()))?;
    settings(home, &root, task, priority, workers, machine_file)
}

pub fn execution(home: &Path, root: &Path, task: &str) -> R<Option<Value>> {
    Ok(execution_at(home, root, task)?.map(|(_, policy)| policy))
}

pub(super) fn execution_at(home: &Path, root: &Path, task: &str) -> R<Option<(PathBuf, Value)>> {
    let path = home.join("config.json");
    // The compatibility path must work without creating any scheduler state.
    if let Err(e) = path.symlink_metadata() {
        if e.kind() == ErrorKind::NotFound {
            return Ok(None);
        }
        return Err(e.into());
    }
    let _policy = super::trace::enter(super::trace::Phase::Admission);
    let root = root.canonicalize()?;
    let file = read(&path, Source::Machine(Some(&root)))
        .map_err(|e| format!("{}: {e}", path.display()))?;
    match file.0["scheduler"].get("enabled") {
        None | Some(Value::Bool(false)) => Ok(None),
        Some(Value::Bool(true)) => {
            let policy = settings(home, &root, task, None, None, file)?;
            Ok(Some((root, policy)))
        }
        _ => Err("scheduler.enabled must be a boolean".into()),
    }
}

fn settings(
    home: &Path,
    root: &Path,
    task: &str,
    priority: Option<&str>,
    workers: Option<u8>,
    (global, machine_revision): (Value, Option<String>),
) -> R<Value> {
    let base = base_task(task).ok_or_else(|| format!("Unknown scheduler task {task:?}"))?;
    let machine_path = home.join("config.json");
    let project_path = root.join("nativebuild.json");
    let mut sources = json!({});
    let (scheduler, available) =
        machine(&global, &mut sources).map_err(|e| format!("{}: {e}", machine_path.display()))?;
    let (raw, project_revision) = read(&project_path, Source::Project)
        .map_err(|e| format!("{}: {e}", project_path.display()))?;
    let project = project_caps(&raw, &scheduler, &mut sources)
        .map_err(|e| format!("{}: {e}", project_path.display()))?;
    if let Some(tasks) = raw["tasks"].as_object() {
        for (name, settings) in tasks {
            validate_task(name, settings, &scheduler, available)
                .map_err(|e| format!("{}: {e}", project_path.display()))?;
        }
    }
    let selected = &raw["tasks"][base];
    let max_priority = priority_rank(&scheduler["max_priority"], "scheduler.max_priority")?;
    let default_priority = PRIORITIES[max_priority.min(2)];
    let mut request = json!({
        "name": task, "base": base,
        "priority": default_priority, "workers": workers,
        "max_workers": null, "estimated_memory_mib": null, "exclusive": []
    });
    sources["task.priority"] = if max_priority < 2 {
        json!("machine")
    } else {
        json!("default")
    };
    sources["task.estimated_memory_mib"] = json!("default");
    sources["task.exclusive"] = json!("default");
    if allows_workers(base) {
        request["max_workers"] = scheduler["max_workers"].clone();
        sources["task.max_workers"] = sources["scheduler.max_workers"].clone();
    }
    if let Some(settings) = selected.as_object() {
        for (key, val) in settings {
            request[key] = val.clone();
            sources[format!("task.{key}")] = json!("project");
        }
    }
    if base == "verify" {
        if task == crate::node::app::PREFLIGHT_TASK {
            request["preflight_overlap"] = json!(super::workflow::preflight_overlap(
                &raw["tasks"],
                &scheduler,
                &project
            ));
        }
        super::workflow::Verification::preview(root, task)?.reserve(
            &raw["tasks"],
            &mut request,
            &mut sources,
        );
    }
    if let Some(p) = priority {
        let cli = json!(p);
        if priority_rank(&cli, "--priority")? > max_priority {
            return Err("--priority exceeds scheduler.max_priority".into());
        }
        request["priority"] = cli;
        sources["task.priority"] = json!("cli");
    }
    if let Some(n) = workers {
        let cap = request["max_workers"]
            .as_u64()
            .ok_or("--workers only applies to test tasks")?;
        number(&json!(n), "--workers", 1, cap)?;
        sources["task.workers"] = json!("cli");
    }
    Ok(json!({
        "schema_version": 1, "mode": "preview", "state_dir": home.to_string_lossy(),
        "task_support": "unchecked",
        "machine_revision": machine_revision, "project_revision": project_revision,
        "scheduler": scheduler, "project": project, "task": request, "sources": sources
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::fs::{symlink, PermissionsExt};

    #[test]
    fn missing_files_leave_no_state() -> R<()> {
        let project = tempfile::tempdir()?;
        let home = project.path().join("unused");
        let v = resolve(&home, project.path(), "build", None, None)?;
        let local = resolve(&home, project.path(), "build-in-place", None, None)?;
        assert_eq!(local["task"]["base"], "build");
        let fresh = resolve(&home, project.path(), "build-reuse-compiler", None, None)?;
        assert_eq!(fresh["task"]["base"], "build");
        assert_eq!(v["scheduler"]["strategy"], "static");
        assert_eq!(v["scheduler"]["max_heavy"], 1);
        assert_eq!(v["sources"]["scheduler.max_heavy"], "default");
        assert!(v["project_revision"].is_null());
        assert!(!home.exists());
        Ok(())
    }

    #[test]
    fn preflight_reserves_only_independent_lanes_within_the_caps() -> R<()> {
        let home = tempfile::tempdir()?;
        let root = tempfile::tempdir()?;
        let machine = home.path().join("config.json");
        let project = root.path().join("nativebuild.json");
        let get = |workers| {
            resolve(
                home.path(),
                root.path(),
                crate::node::app::PREFLIGHT_TASK,
                None,
                workers,
            )
        };
        let mut policy = json!({"tasks":{
            "verify":{"exclusive":["parent"],"max_workers":3},
            "lint":{"exclusive":["shared"],"estimated_memory_mib":850},
            "typecheck":{"exclusive":["types"],"estimated_memory_mib":300},
            "test":{"exclusive":["shared"],"estimated_memory_mib":900,"max_workers":2},
            "build":{"exclusive":["unused"]}
        }});
        fs::write(&project, policy.to_string())?;
        assert_eq!(get(None)?["task"]["preflight_overlap"], false);
        fs::write(&machine, r#"{"scheduler":{"enabled":true}}"#)?;
        let task = &get(Some(2))?["task"];
        assert_eq!(task["base"], "verify");
        assert_eq!(
            task["workflow_stages"],
            json!(["lint", "typecheck", "test"])
        );
        assert_eq!(task["exclusive"], json!(["parent", "shared", "types"]));
        assert_eq!(task["preflight_overlap"], true);
        assert_eq!(task["stage_memory_mib"], 1200);
        assert_eq!(task["max_workers"], 2);
        assert!(get(Some(3)).is_err());
        for stage in ["lint", "test"] {
            policy["tasks"][stage]["exclusive"] = json!(["types"]);
            fs::write(&project, policy.to_string())?;
            assert_eq!(get(None)?["task"]["preflight_overlap"], false);
            policy["tasks"][stage]["exclusive"] = json!(["shared"]);
        }
        policy["scheduler"] = json!({"max_concurrent":1});
        fs::write(&project, policy.to_string())?;
        assert_eq!(get(None)?["task"]["preflight_overlap"], false);
        policy.as_object_mut().unwrap().remove("scheduler");
        fs::write(&project, policy.to_string())?;
        for limits in [
            json!({"enabled":true,"max_concurrent":1}),
            json!({"enabled":true,"strategy":"adaptive"}),
        ] {
            fs::write(&machine, json!({"scheduler":limits}).to_string())?;
            let task = &get(None)?["task"];
            assert_eq!(task["preflight_overlap"], false);
            assert_eq!(task["stage_memory_mib"], 900);
        }
        Ok(())
    }

    #[test]
    fn caps_and_variants_follow_source_revisions() -> R<()> {
        let home = tempfile::tempdir()?;
        let root = tempfile::tempdir()?;
        let machine = home.path().join("config.json");
        let project = root.path().join("nativebuild.json");
        fs::write(
            &machine,
            r#"{"scheduler":{"max_heavy":2,"max_full_checks":2,"max_priority":"high","max_workers":3}}"#,
        )?;
        fs::write(
            &project,
            r#"{"scheduler":{"max_concurrent":1},"tasks":{"test":{"max_workers":2,"priority":"high","exclusive":["db"]},"knip":{"exclusive":["analysis"]}}}"#,
        )?;
        let get =
            |task, priority, workers| resolve(home.path(), root.path(), task, priority, workers);
        let first = get("test-threads", None, Some(2))?;
        assert_eq!(first["task"]["priority"], "high");
        assert_eq!(first["task"]["max_workers"], 2);
        assert_eq!(first["task"]["exclusive"][0], "db");
        assert_eq!(first["project"]["max_heavy"], 1);
        assert_eq!(first["project"]["max_full_checks"], 1);
        assert_eq!(first["scheduler"]["max_full_checks"], 2);
        for name in [
            "test-affected",
            "test-files",
            "test-in-place",
            "test-in-place-compile-cache",
            "test-in-place-compile-cache-threads",
            crate::node::app::FILES_IN_PLACE_TASK,
            crate::node::app::NATIVE_IMPORTS_TASK,
        ] {
            assert!(get(name, None, Some(3)).is_err());
            let variant = get(name, None, Some(2))?;
            for key in ["priority", "max_workers", "exclusive", "base"] {
                assert_eq!(variant["task"][key], first["task"][key]);
            }
        }
        assert!(get("build", None, Some(1)).is_err());
        assert_eq!(get("knip", None, None)?["task"]["exclusive"][0], "analysis");
        assert!(get("knip", None, Some(1)).is_err());
        assert!(get("test", None, Some(0)).is_err());
        assert!(get("other", None, None).is_err());
        let next = get("test", Some("low"), Some(1))?;
        assert_eq!(next["sources"]["task.priority"], "cli");
        assert_eq!(next["task"]["priority"], "low");
        assert_eq!(next["project_revision"], first["project_revision"]);
        fs::write(&project, "{}")?;
        let reset = get("test", None, None)?;
        assert_ne!(reset["project_revision"], first["project_revision"]);
        assert_eq!(reset["task"]["max_workers"], 3);
        fs::write(&machine, r#"{"scheduler":{"max_concurrent":1}}"#)?;
        let lower = get("test", None, None)?;
        assert_ne!(reset["machine_revision"], lower["machine_revision"]);
        assert_eq!(lower["scheduler"]["max_per_project"], 1);
        assert!(get("test", Some("high"), None).is_err());
        Ok(())
    }

    #[test]
    fn rejects_invalid_and_ambiguous_values_with_source() -> R<()> {
        let home = tempfile::tempdir()?;
        let project = tempfile::tempdir()?;
        let bad = |machine: bool, input: &str, key: &str| -> R<()> {
            let path = if machine {
                home.path().join("config.json")
            } else {
                project.path().join("nativebuild.json")
            };
            fs::write(&path, input)?;
            let msg = resolve(home.path(), project.path(), "test", None, None)
                .unwrap_err()
                .to_string();
            assert!(
                msg.contains(key) && msg.contains(path.to_str().unwrap()),
                "{msg}"
            );
            fs::remove_file(path)?;
            Ok(())
        };
        for (key, input) in [
            ("max_pending", r#"{"queue":{"max_pending":0}}"#),
            ("adaptive_workers", r#"{"cpu":{"adaptive_workers":null}}"#),
            ("adaptive_workers", r#"{"cpu":{"adaptive_workers":true}}"#),
            ("max_heavy", r#"{"max_heavy":0,"max_\u0068eavy":1}"#),
            ("max_full_checks", r#"{"max_full_checks":2}"#),
            (
                "max_usage_percent",
                r#"{"memory":{"max_usage_percent":101}}"#,
            ),
            ("reserve_cores", r#"{"cpu":{"reserve_cores":100000}}"#),
            ("max_concurrent", r#"{"max_concurrent":"3"}"#),
            ("memory", r#"{"memory":false}"#),
            ("strategy", r#"{"strategy":"random"}"#),
            ("priority", r#"{"priority":"high"}"#),
        ] {
            bad(true, &format!(r#"{{"scheduler":{input}}}"#), key)?;
        }
        bad(false, r#"{"scheduler":{"max_heavy":2}}"#, "max_heavy")?;
        bad(
            false,
            r#"{"scheduler":{"max_concurrent":3}}"#,
            "max_concurrent",
        )?;
        for (key, input) in [
            (
                "estimated_memory_mib",
                r#"{"build":{"estimated_memory_mib":9223372036854775807}}"#,
            ),
            ("max_workers", r#"{"test":{"max_workers":5}}"#),
            ("run", r#"{"test":{"run":"script"}}"#),
            ("priority", r#"{"lint":{"priority":"high"}}"#),
            ("exclusive", r#"{"test":{"exclusive":["db","db"]}}"#),
            ("test-threads", r#"{"test-threads":{"max_workers":3}}"#),
            ("test-files", r#"{"test-files":{"max_workers":3}}"#),
            ("test-in-place", r#"{"test-in-place":{"max_workers":3}}"#),
            (
                "test-in-place-compile-cache",
                r#"{"test-in-place-compile-cache":{"max_workers":3}}"#,
            ),
            (
                "test-in-place-compile-cache-threads",
                r#"{"test-in-place-compile-cache-threads":{"max_workers":3}}"#,
            ),
            (
                crate::node::app::FILES_IN_PLACE_TASK,
                r#"{"test-files-in-place-compile-cache-threads":{"max_workers":3}}"#,
            ),
            (
                crate::node::app::NATIVE_IMPORTS_TASK,
                r#"{"test-in-place-compile-cache-threads-native-imports":{"max_workers":3}}"#,
            ),
            (
                "max_workers",
                r#"{"test":{"max_workers":2,"max_workers":3}}"#,
            ),
            ("priority", r#"{"test":{"priority":"critical"}}"#),
        ] {
            bad(false, &format!(r#"{{"tasks":{input}}}"#), key)?;
        }
        Ok(())
    }

    #[test]
    fn rejects_untrusted_files_and_oversize_input() -> R<()> {
        let home = tempfile::tempdir()?;
        let root = tempfile::tempdir()?;
        let machine = home.path().join("config.json");
        let project = root.path().join("nativebuild.json");
        let get = || resolve(home.path(), root.path(), "check", None, None);
        fs::write(&machine, "{}")?;
        assert!(resolve(home.path(), home.path(), "test", None, None).is_err());
        fs::set_permissions(&machine, fs::Permissions::from_mode(0o666))?;
        assert!(get().is_err());
        fs::set_permissions(&machine, fs::Permissions::from_mode(0o600))?;
        symlink(&machine, &project)?;
        assert!(get().is_err());
        fs::remove_file(&project)?;
        fs::write(&project, " ".repeat(65536) + "{}")?;
        assert!(get().is_err());
        fs::remove_file(&project)?;
        fs::create_dir(&project)?;
        assert!(get().is_err());
        Ok(())
    }
}
