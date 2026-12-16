//! Two explicit Next checks. Both run the project's Next entry point. Only the
//! separately approved fast task substitutes a compiler.
use crate::{detect, R};
use serde_json::Value;
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

const NATIVE_VERSION: &str = "7.0.2";
const HEAP: &str = "--max-old-space-size=4096";

pub fn supported(scripts: &BTreeMap<String, String>) -> Option<bool> {
    if scripts.contains_key("pretypecheck") || scripts.contains_key("posttypecheck") {
        return None;
    }
    match scripts.get("typecheck")?.trim() {
        "next typegen && tsc --noEmit" => Some(false),
        "next typegen && NODE_OPTIONS=--max-old-space-size=4096 tsc --noEmit" => Some(true),
        _ => None,
    }
}

#[derive(Debug, PartialEq)]
pub struct Check {
    pub(super) modules: PathBuf,
    pub node: PathBuf,
    pub next: PathBuf,
    pub next_version: String,
    pub compiler: PathBuf,
    pub version: String,
    pub fast: bool,
    pub(super) heap: bool,
}

fn entry(modules: &Path, name: &str, file: &str, version: &str) -> R<PathBuf> {
    let dir = modules.join(name);
    let path = dir.join(file);
    if dir.canonicalize().ok().as_ref() != Some(&dir)
        || path.canonicalize().ok().as_ref() != Some(&path)
        || !path.is_file()
    {
        return Err(format!("Expected a local {name}/{file} without symlinks").into());
    }
    let package = detect::manifest(&dir)?;
    if package["name"] != name || package["version"] != version {
        return Err(format!("Expected {name}@{version} in node_modules").into());
    }
    Ok(path)
}

fn native_compiler(root: &Path) -> R<PathBuf> {
    let dir = match std::env::var_os("NATIVEBUILD_TYPESCRIPT_ROOT") {
        Some(dir) => PathBuf::from(dir),
        None => {
            // In a source build the binary lives under target/{debug,release}.
            let exe = std::env::current_exe()?;
            let base = exe
                .ancestors()
                .nth(3)
                .ok_or("Set NATIVEBUILD_TYPESCRIPT_ROOT")?;
            base.join("tools/typescript")
        }
    };
    if !dir.is_absolute() {
        return Err("Use an absolute NATIVEBUILD_TYPESCRIPT_ROOT".into());
    }
    let modules = dir.join("node_modules").canonicalize().map_err(|_| {
        "Run npm ci --prefix tools/typescript --ignore-scripts to enable typecheck-fast"
    })?;
    if modules.starts_with(root.canonicalize()?) {
        return Err("Install the native compiler outside the checked project".into());
    }
    let platform = match std::env::consts::OS {
        "macos" => "darwin",
        other => other,
    };
    let arch = match std::env::consts::ARCH {
        "aarch64" => "arm64",
        "x86_64" => "x64",
        other => other,
    };
    let name = format!("@typescript/typescript-{platform}-{arch}");
    let binary = entry(&modules, &name, "lib/tsc", NATIVE_VERSION)?;
    use std::os::unix::fs::PermissionsExt;
    if binary.metadata()?.permissions().mode() & 0o111 == 0 {
        return Err("Native TypeScript compiler is not executable".into());
    }
    Ok(binary)
}

pub(super) fn local_tool(
    modules: &Path,
    manifest: &Value,
    lock: &Value,
    name: &str,
    file: &str,
) -> R<(PathBuf, String)> {
    let section = ["dependencies", "devDependencies"]
        .into_iter()
        .find(|key| manifest[*key][name].is_string())
        .ok_or_else(|| format!("Expected a declared {name} dependency"))?;
    if manifest[section][name] != lock["packages"][""][section][name] {
        return Err(format!("The {name} declaration differs from package-lock.json").into());
    }
    let version = lock["packages"][format!("node_modules/{name}")]["version"]
        .as_str()
        .ok_or_else(|| format!("Missing locked {name} version"))?;
    Ok((entry(modules, name, file, version)?, version.into()))
}

impl Check {
    pub fn project(source: &Path, project: &Path, heap: bool) -> R<Self> {
        let modules = project.canonicalize()?.join("node_modules");
        if !modules.symlink_metadata().is_ok_and(|m| m.is_dir()) {
            return Err("Next checks require an existing local npm installation".into());
        }
        let manifest = detect::manifest(source)?;
        let lockfile = source.join("package-lock.json");
        if !source
            .join("tsconfig.json")
            .symlink_metadata()
            .is_ok_and(|m| m.is_file())
            || !lockfile
                .symlink_metadata()
                .is_ok_and(|m| m.is_file() && m.len() <= 32 * 1024 * 1024)
        {
            return Err(
                "Next checks require tsconfig.json and package-lock.json (up to 32 MiB)".into(),
            );
        }
        let lock: Value = serde_json::from_slice(&fs::read(lockfile)?)?;
        let local = |name: &str, file: &str| local_tool(&modules, &manifest, &lock, name, file);
        let (next, next_version) = local("next", "dist/bin/next")?;
        let (compiler, version) = local("typescript", "bin/tsc")?;
        Ok(Self {
            node: detect::tool("node", project).ok_or("Missing trusted Node executable on PATH")?,
            modules,
            next,
            next_version,
            compiler,
            version,
            heap,
            fast: false,
        })
    }

    pub fn fast(&self, project: &Path) -> R<Self> {
        Ok(Self {
            node: self.node.clone(),
            modules: self.modules.clone(),
            next: self.next.clone(),
            next_version: self.next_version.clone(),
            compiler: native_compiler(project)?,
            version: NATIVE_VERSION.into(),
            fast: true,
            heap: false,
        })
    }

    pub fn identity(&self) -> R<String> {
        crate::incremental::tool_identity(&[&self.node, &self.next, &self.compiler])
    }

    pub fn description(&self) -> String {
        let flavor = if self.fast { "native" } else { "project" };
        let heap = if self.heap {
            format!("NODE_OPTIONS={HEAP} ")
        } else {
            String::new()
        };
        format!("installed next@{} typegen then {heap}{flavor} typescript@{} --noEmit (private incremental state)", self.next_version, self.version)
    }

    pub fn configure(&self, cmd: &mut std::process::Command, work: &Path) -> R<()> {
        std::os::unix::fs::symlink(&self.modules, work.join("node_modules"))?;
        if self.fast {
            incremental_flags(cmd, crate::incremental::INFO);
        } else {
            project_compiler(cmd, &self.compiler, self.heap, crate::incremental::INFO);
        }
        Ok(())
    }
}

pub(super) fn project_compiler(
    cmd: &mut std::process::Command,
    compiler: &Path,
    heap: bool,
    info: &str,
) {
    if heap {
        cmd.env("NODE_OPTIONS", HEAP);
    }
    cmd.arg(compiler);
    incremental_flags(cmd, info);
}

fn incremental_flags(cmd: &mut std::process::Command, info: &str) {
    cmd.args(["--noEmit", "--incremental", "--tsBuildInfoFile", info]);
}

pub fn validate_generation(work: &Path) -> R<()> {
    for name in ["next-env.d.ts", ".next/types/routes.d.ts"] {
        let file = work.join(name);
        if !file
            .symlink_metadata()
            .is_ok_and(|m| m.is_file() && m.len() > 0)
            || file.canonicalize()? != work.canonicalize()?.join(name)
        {
            return Err(format!("Next typegen did not produce {name}").into());
        }
    }
    Ok(())
}
