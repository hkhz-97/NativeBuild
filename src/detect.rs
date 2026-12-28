pub mod containers;

use crate::R;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::{env, fs, io, process::Command};

fn present(path: &Path, directory: bool) -> R<bool> {
    match path.symlink_metadata() {
        Ok(m) if directory && m.is_dir() || !directory && m.is_file() => Ok(true),
        Ok(_) => Err(format!("Unexpected file type or symlink: {}", path.display()).into()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e.into()),
    }
}

fn read(path: &Path) -> R<Option<String>> {
    if !present(path, false)? {
        return Ok(None);
    }
    if path.symlink_metadata()?.len() > 1024 * 1024 {
        return Err("Project metadata exceeds 1 MiB".into());
    }
    Ok(Some(fs::read_to_string(path)?))
}

pub fn manifest(root: &Path) -> R<Value> {
    if !present(root, true)? {
        return Err("Project directory missing".into());
    }
    let Some(raw) = read(&root.join("package.json"))? else {
        return Ok(Value::Null);
    };
    let package: Value = serde_json::from_str(&raw)?;
    if !package.is_object() {
        return Err("Expected an object in package.json".into());
    }
    Ok(package)
}

pub(crate) fn definitions(package: &Value) -> R<BTreeMap<String, String>> {
    match package.get("scripts") {
        None => Ok(BTreeMap::new()),
        Some(s) => Ok(serde_json::from_value(s.clone())
            .map_err(|_| "Expected package.json scripts to map names to commands")?),
    }
}

pub fn scripts(root: &Path) -> R<BTreeMap<String, String>> {
    definitions(&manifest(root)?)
}

pub fn install_tasks(root: &Path) -> R<Vec<String>> {
    installs(&manifest(root)?)
}

pub(crate) fn installs(package: &Value) -> R<Vec<String>> {
    match package["nativebuild"].get("install") {
        None => Ok(Vec::new()),
        Some(list) => Ok(serde_json::from_value(list.clone())
            .map_err(|_| "nativebuild.install must be an array of task names")?),
    }
}

pub fn sqlite_enabled(root: &Path, package: &Value) -> R<bool> {
    Ok(package["nativebuild"]["sqlite"] == "web.mjs"
        && present(&root.join("web.mjs"), false)?
        && present(&root.join(".node-version"), false)?)
}

fn ci_files(root: &Path) -> R<Vec<String>> {
    let mut files = vec![];
    if present(&root.join(".gitlab-ci.yml"), false)? {
        files.push(".gitlab-ci.yml".into());
    }
    let workflows = root.join(".github/workflows");
    if present(&root.join(".github"), true)? && present(&workflows, true)? {
        for entry in fs::read_dir(workflows)? {
            let entry = entry?;
            let name = entry.file_name();
            let name = name.to_string_lossy();
            if (name.ends_with(".yml") || name.ends_with(".yaml")) && present(&entry.path(), false)?
            {
                files.push(format!(".github/workflows/{name}"));
            }
        }
    }
    files.sort();
    Ok(files)
}

pub fn inspect(root: &Path, p: &Value) -> R<Value> {
    let names = definitions(p)?.into_keys().collect::<Vec<_>>();
    let mut locks = vec![];
    for file in [
        "bun.lock",
        "bun.lockb",
        "npm-shrinkwrap.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
    ] {
        if present(&root.join(file), false)? {
            locks.push(file);
        }
    }
    let node = match read(&root.join(".node-version"))? {
        Some(pin) => Some(pin),
        None => read(&root.join(".nvmrc"))?,
    };
    let node = node
        .as_deref()
        .map(str::trim)
        .or_else(|| p["volta"]["node"].as_str())
        .or_else(|| p["engines"]["node"].as_str());
    let npm = p["packageManager"]
        .as_str()
        .and_then(|v| v.strip_prefix("npm@"))
        .map(|v| v.split('+').next().unwrap_or(v))
        .or_else(|| p["volta"]["npm"].as_str())
        .or_else(|| p["engines"]["npm"].as_str());
    let path = root.canonicalize()?;
    Ok(json!({
        "name": p["name"].as_str().or_else(|| path.file_name()?.to_str()),
        "package_json": p.is_object(),
        "scripts": names,
        "lockfiles": locks,
        "dockerfile": present(&root.join("Dockerfile"), false)?,
        "tsconfig": present(&root.join("tsconfig.json"), false)?,
        "ci": ci_files(root)?,
        "pins": {"node": node, "npm": npm}
    }))
}

// PATH is supplied by the caller. Never resolve a tool relative to the project.
pub fn tool(name: &str, root: &Path) -> Option<PathBuf> {
    tool_for_canonical_project(name, &root.canonicalize().ok()?)
}

pub(crate) fn tool_for_canonical_project(name: &str, project: &Path) -> Option<PathBuf> {
    if !matches!(
        name,
        "node" | "npm" | "tsc" | "buildctl" | "docker" | "container"
    ) {
        return None;
    }
    env::split_paths(&env::var_os("PATH")?)
        .filter(|dir| dir.is_absolute())
        .find_map(|dir| {
            let candidate = dir.join(name);
            if !candidate.is_file() {
                return None;
            }
            let path = candidate.canonicalize().ok()?;
            if path.starts_with(project) {
                return None;
            }
            // A project-owned symlink can point to an external tool directory.
            if dir
                .ancestors()
                .any(|a| a.canonicalize().as_deref().ok() == Some(project))
            {
                return None;
            }
            let m = path.metadata().ok()?;
            (m.is_file() && m.permissions().mode() & 0o111 != 0).then_some(path)
        })
}

fn version(name: &str, path: &Path) -> Option<String> {
    if matches!(name, "npm" | "tsc") {
        // Avoid executing package manager hooks or loading project configuration.
        let dir = path.parent()?.parent()?;
        let package: Value = serde_json::from_str(&read(&dir.join("package.json")).ok()??).ok()?;
        let expected = if name == "npm" { "npm" } else { "typescript" };
        if package["name"] != expected {
            return None;
        }
        return package["version"].as_str().map(str::to_owned);
    }
    let out = Command::new(path)
        .arg("--version")
        .current_dir("/")
        .env_clear()
        .output()
        .ok()?;
    crate::core::trace::child_started();
    if !out.status.success() {
        return None;
    }
    Some(
        String::from_utf8(out.stdout)
            .ok()?
            .trim()
            .trim_start_matches('v')
            .to_owned(),
    )
}

pub fn typescript_installed(path: &Path) -> bool {
    version("tsc", path).is_some()
}

fn status(actual: Option<&str>, expected: Option<&str>) -> &'static str {
    let Some(actual) = actual else {
        return "unknown-version";
    };
    let Some(pin) = expected else {
        return "ok";
    };
    if let Some(minimum) = pin.strip_prefix(">=") {
        if let (Ok(required), Some(major)) = (
            minimum.parse::<u64>(),
            actual
                .split('.')
                .next()
                .and_then(|part| part.parse::<u64>().ok()),
        ) {
            return if major >= required { "ok" } else { "mismatch" };
        }
    }
    let pin = pin.trim_start_matches('v').trim_end_matches(".x");
    if pin.split('.').count() > 3 || !pin.split('.').all(|part| part.parse::<u64>().is_ok()) {
        return "unsupported-pin";
    }
    if actual == pin
        || actual
            .strip_prefix(pin)
            .is_some_and(|rest| rest.starts_with('.'))
    {
        "ok"
    } else {
        "mismatch"
    }
}

pub fn doctor(root: &Path) -> R<Value> {
    let project = inspect(root, &manifest(root)?)?;
    let mut tools = vec![];
    let mut ok = true;
    let scripts = scripts(root)?;
    let typecheck = scripts.values().any(|cmd| cmd.trim() == "tsc --noEmit");
    for name in ["node", "npm", "tsc"] {
        let expected = project["pins"][name].as_str();
        let required = if name == "tsc" {
            typecheck
        } else {
            project["package_json"] == true || expected.is_some()
        };
        let path = tool(name, root);
        let installed = path.as_deref().and_then(|p| version(name, p));
        let state = if path.is_none() {
            "missing"
        } else {
            status(installed.as_deref(), expected)
        };
        ok &= !required || state == "ok";
        tools.push(
            json!({"name": name, "required": required, "expected": expected,
            "installed": installed, "status": state}),
        );
    }
    if let Some(heap) = crate::node::next::supported(&scripts) {
        match crate::node::next::Check::project(root, root, heap) {
            Ok(check) => {
                for (name, version) in [
                    ("next", &check.next_version),
                    ("project-typescript", &check.version),
                ] {
                    tools.push(
                        json!({"name":name, "required":true,"installed":version,"status":"ok"}),
                    );
                }
                match check.fast(root) {
                    Ok(fast) => tools.push(json!({"name":"native-typescript","required":false,"installed":fast.version,"status":"ok"})),
                    Err(err) => tools.push(json!({"name":"native-typescript","required":false,"status":"unavailable","reason":err.to_string()})),
                }
            }
            Err(err) => {
                ok = false;
                tools.push(json!({"name":"next-typecheck","required":true,"status":"unavailable","reason":err.to_string()}));
            }
        }
    }
    Ok(json!({"ok": ok, "tools": tools}))
}
