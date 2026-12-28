//! Two explicit Next checks. Both run the project's Next entry point. Only the
//! separately approved fast task substitutes a compiler.
use crate::{detect, R};
use serde_json::Value;
use std::collections::BTreeMap;
use std::fs;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

mod lockfile;

const NATIVE_VERSION: &str = "7.0.2";
pub(super) const HEAP: &str = "--max-old-space-size=4096";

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

fn declaration(manifest: &Value, name: &str) -> Option<&'static str> {
    ["dependencies", "devDependencies"]
        .into_iter()
        .find(|key| manifest[*key][name].is_string())
}

pub(super) fn local_tool(
    modules: &Path,
    manifest: &Value,
    lock: &Value,
    name: &str,
    file: &str,
) -> R<(PathBuf, String)> {
    let section = declaration(manifest, name)
        .ok_or_else(|| format!("Expected a declared {name} dependency"))?;
    if manifest[section][name] != lock["packages"][""][section][name] {
        return Err(format!("The {name} declaration differs from package-lock.json").into());
    }
    let version = lock["packages"][format!("node_modules/{name}")]["version"]
        .as_str()
        .ok_or_else(|| format!("Missing locked {name} version"))?;
    Ok((entry(modules, name, file, version)?, version.into()))
}

// A single inline test invocation resolves the same lock twice, first from
// the checkout and then from the independent snapshot. Keep only the pure
// parse result and its inputs until the second read. Never reuse tool checks.
enum LockReview {
    Inspect,
    Parsed {
        bytes: Vec<u8>,
        dependencies: Value,
        dev_dependencies: Value,
        lock: Value,
    },
}

thread_local! {
    static REVIEW: std::cell::Cell<Option<LockReview>> = const { std::cell::Cell::new(None) };
}

pub fn with_lock_review<T>(run: impl FnOnce() -> T) -> T {
    struct Reset;
    impl Drop for Reset {
        fn drop(&mut self) {
            REVIEW.set(None);
        }
    }

    let _reset = Reset;
    REVIEW.set(Some(LockReview::Inspect));
    run()
}

fn parse_lock(bytes: Vec<u8>, manifest: &Value) -> serde_json::Result<Value> {
    match REVIEW.take() {
        // Bound the bytes retained while the operator reviews the plan.
        Some(LockReview::Inspect) if bytes.len() <= 4 * 1024 * 1024 => {
            let lock = lockfile::read(&bytes, manifest)?;
            REVIEW.set(Some(LockReview::Parsed {
                bytes,
                dependencies: manifest["dependencies"].clone(),
                dev_dependencies: manifest["devDependencies"].clone(),
                lock: lock.clone(),
            }));
            Ok(lock)
        }
        Some(LockReview::Parsed {
            bytes: previous,
            dependencies,
            dev_dependencies,
            lock,
        }) if previous == bytes
            && dependencies == manifest["dependencies"]
            && dev_dependencies == manifest["devDependencies"] =>
        {
            Ok(lock)
        }
        _ => lockfile::read(&bytes, manifest),
    }
}

// Resolved once per inspection or preparation, never retained in a task plan.
pub struct Packages {
    pub(super) manifest: Value,
    pub(super) lock: Value,
}

impl Check {
    pub fn project(source: &Path, project: &Path, heap: bool) -> R<Self> {
        Ok(Self::resolve(source, project, heap, || detect::manifest(source))?.0)
    }

    pub fn resolve(
        source: &Path,
        project: &Path,
        heap: bool,
        load_manifest: impl FnOnce() -> R<Value>,
    ) -> R<(Self, Packages)> {
        let modules = project.canonicalize()?.join("node_modules");
        if !modules.symlink_metadata().is_ok_and(|m| m.is_dir()) {
            return Err("Next checks require an existing local npm installation".into());
        }
        let manifest = load_manifest()?;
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
        let lock = parse_lock(fs::read(lockfile)?, &manifest)?;
        let local = |name: &str, file: &str| local_tool(&modules, &manifest, &lock, name, file);
        let (next, next_version) = local("next", "dist/bin/next")?;
        let (compiler, version) = local("typescript", "bin/tsc")?;
        let check = Self {
            node: detect::tool("node", project).ok_or("Missing trusted Node executable on PATH")?,
            modules,
            next,
            next_version,
            compiler,
            version,
            heap,
            fast: false,
        };
        Ok((check, Packages { manifest, lock }))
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

    pub fn configure(
        &self,
        cmd: &mut std::process::Command,
        work: &Path,
        allow_pool: bool,
    ) -> R<()> {
        std::os::unix::fs::symlink(&self.modules, work.join("node_modules"))?;
        if self.fast {
            incremental_flags(cmd, crate::incremental::INFO);
        } else {
            // tsc enables Node's bytecode cache in TMPDIR. This one-shot snapshot
            // is removed after checking, so only the TS build info can be reused.
            cmd.env("NODE_DISABLE_COMPILE_CACHE", "1");
            project_compiler(
                cmd,
                &self.compiler,
                self.heap,
                crate::incremental::INFO,
                allow_pool,
            );
        }
        Ok(())
    }
}

fn compiler_pool(allow_pool: bool, apple_silicon: bool, cores: usize) -> Option<&'static str> {
    (allow_pool && apple_silicon && cores >= 10).then_some("--v8-pool-size=8")
}

pub(super) fn project_compiler(
    cmd: &mut std::process::Command,
    compiler: &Path,
    heap: bool,
    info: &str,
    allow_pool: bool,
) {
    if heap {
        cmd.env("NODE_OPTIONS", HEAP);
    }
    // Keep Node defaults for managed jobs sharing the scheduler CPU budget.
    cmd.args(compiler_pool(
        allow_pool,
        cfg!(all(target_os = "macos", target_arch = "aarch64")),
        std::thread::available_parallelism().map_or(0, usize::from),
    ));
    cmd.arg(compiler);
    incremental_flags(cmd, info);
}

fn incremental_flags(cmd: &mut std::process::Command, info: &str) {
    cmd.args(["--noEmit", "--incremental", "--tsBuildInfoFile", info]);
}

pub fn validate_generation(work: &Path) -> R<[PathBuf; 2]> {
    let root = work.canonicalize()?;
    let names = ["next-env.d.ts", ".next/types/routes.d.ts"];
    let files = names.map(|name| root.join(name));
    for (name, file) in names.into_iter().zip(&files) {
        if !file
            .symlink_metadata()
            .is_ok_and(|m| m.is_file() && m.nlink() == 1 && m.len() > 0)
            || file.canonicalize()? != *file
        {
            return Err(format!("Next typegen did not produce {name}").into());
        }
    }
    Ok(files)
}

#[test]
fn generated_declarations_require_nonempty_private_files() -> R<()> {
    let work = tempfile::tempdir()?;
    let outside = tempfile::tempdir()?;
    let root = work.path();
    fs::create_dir_all(root.join(".next/types"))?;
    fs::write(root.join("next-env.d.ts"), "env")?;
    fs::write(root.join(".next/types/routes.d.ts"), "routes")?;
    let alias = outside.path().join("alias");
    for path in validate_generation(root)? {
        fs::hard_link(&path, &alias)?;
        assert!(validate_generation(root).is_err());
        fs::remove_file(&alias)?;
        fs::write(&path, "")?;
        assert!(validate_generation(root).is_err());
        fs::write(&path, "valid")?;
    }
    let types = root.join(".next/types");
    fs::rename(&types, &alias)?;
    std::os::unix::fs::symlink(&alias, types)?;
    assert!(validate_generation(root).is_err());
    Ok(())
}

#[test]
fn inline_lock_review_requires_identical_inputs_and_ends_on_error() {
    use serde_json::json;

    let bytes = br#"{"packages":{"node_modules/pkg":{"version":"1"}}}"#;
    let manifest = json!({"dependencies":{"pkg":"1"}});
    let parse = || parse_lock(bytes.to_vec(), &manifest).unwrap();
    let expected = parse();
    assert!(REVIEW.take().is_none());
    with_lock_review(|| {
        assert_eq!(parse(), expected);
        // Distinguish a cache hit from an identical second parse.
        let mut cached = REVIEW.take();
        if let Some(LockReview::Parsed { lock, .. }) = &mut cached {
            lock["marker"] = true.into();
        }
        REVIEW.set(cached);
        assert_eq!(parse()["marker"], true);
        assert!(REVIEW.take().is_none());
        assert_eq!(parse(), expected);
    });

    let changed = br#"{"packages":{"node_modules/pkg":{"version":"2"}}}"#;
    assert_eq!(bytes.len(), changed.len());
    with_lock_review(|| {
        parse();
        let other = parse_lock(changed.to_vec(), &manifest).unwrap();
        assert_eq!(other["packages"]["node_modules/pkg"]["version"], "2");
    });
    for section in ["dependencies", "devDependencies"] {
        with_lock_review(|| {
            parse_lock(bytes.to_vec(), &json!({section: {"pkg": "1"}})).unwrap();
            let other = parse_lock(bytes.to_vec(), &json!({})).unwrap();
            assert!(other["packages"].get("node_modules/pkg").is_none());
        });
    }

    let result: Result<(), &str> = with_lock_review(|| {
        parse();
        Err("approval declined")
    });
    assert!(result.is_err());
    assert!(REVIEW.take().is_none());
}

#[test]
fn compiler_pool_only_expands_for_unmanaged_jobs_on_large_apple_silicon_hosts() {
    assert_eq!(compiler_pool(true, true, 10), Some("--v8-pool-size=8"));
    assert_eq!(compiler_pool(true, true, 16), Some("--v8-pool-size=8"));
    assert_eq!(compiler_pool(true, true, 9), None);
    assert_eq!(compiler_pool(true, true, 0), None);
    assert_eq!(compiler_pool(true, false, 16), None);
    assert_eq!(compiler_pool(false, true, 16), None);
}
