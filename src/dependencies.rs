//! A project-private npm install. Only a fresh writable copy reaches the task.
use crate::R;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::env::consts::{ARCH, OS};
use std::fs::{self, DirBuilder, File, TryLockError};
use std::io::ErrorKind;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

const REGISTRY: &str = "https://registry.npmjs.org/";
pub(crate) const FLAGS: &[&str] = &[
    "ci",
    "--ignore-scripts",
    "--no-bin-links",
    "--no-audit",
    "--no-fund",
    "--no-update-notifier",
    "--include=dev",
    "--registry=https://registry.npmjs.org",
];

fn read(path: &Path) -> R<Vec<u8>> {
    let meta = path.symlink_metadata()?;
    if !meta.is_file() || meta.len() > 32 * 1024 * 1024 {
        return Err("Expected regular npm metadata up to 32 MiB".into());
    }
    Ok(fs::read(path)?)
}

// npm may consult the requested spec before checking its agreement with the lock.
fn registry_spec(value: &Value) -> bool {
    match value {
        Value::Object(entries) => entries.values().all(registry_spec),
        Value::String(spec) => {
            let spec = spec.strip_prefix("npm:").unwrap_or(spec).trim();
            let version = if spec.starts_with('@') {
                let Some((_, rest)) = spec.split_once('/') else {
                    return false;
                };
                rest
            } else {
                spec
            };
            !version.starts_with('.')
                && !version.ends_with(".tgz")
                && !version.ends_with(".tar.gz")
                && !version.contains([':', '/', '\\', '#'])
        }
        _ => false,
    }
}

fn integrity(s: &str) -> bool {
    let Some((algo, encoded)) = s.split_once('-') else {
        return false;
    };
    let (length, padding) = match algo {
        "sha512" => (88, 2),
        "sha384" => (64, 0),
        "sha256" => (44, 1),
        _ => return false,
    };
    let body = encoded.trim_end_matches('=');
    encoded.len() == length
        && body.len() == length - padding
        && body
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'+' | b'/'))
}

fn validate(manifest: &[u8], lock: &[u8]) -> R<bool> {
    let root: Value = serde_json::from_slice(manifest)?;
    let lock: Value = serde_json::from_slice(lock)?;
    let packages = lock["packages"]
        .as_object()
        .ok_or("Missing npm lock packages")?;
    if lock["lockfileVersion"] != 3
        || !packages.contains_key("")
        || lock.get("dependencies").is_some()
    {
        return Err("Expected package-lock.json v3".into());
    }
    for (name, entry) in packages
        .iter()
        .map(|(k, v)| (k.as_str(), v))
        .chain([("", &root)])
    {
        if !entry.is_object()
            || entry.get("workspaces").is_some()
            || entry.get("link").is_some()
            || [
                "dependencies",
                "devDependencies",
                "optionalDependencies",
                "peerDependencies",
                "overrides",
            ]
            .iter()
            .any(|key| entry.get(key).is_some_and(|v| !registry_spec(v)))
        {
            return Err(
                "Only registry dependencies without workspaces or links are supported".into(),
            );
        }
        if name.is_empty() {
            continue;
        }
        let tar = entry["resolved"]
            .as_str()
            .and_then(|url| url.strip_prefix(REGISTRY));
        if !name.starts_with("node_modules/")
            || entry.get("version").is_some_and(|v| !registry_spec(v))
            || name.contains('\\')
            || name.split('/').any(|p| matches!(p, "" | "." | ".."))
            || !tar.is_some_and(|p| p.ends_with(".tgz") && !p.contains(['?', '#', '\\']))
            || !entry["integrity"].as_str().is_some_and(integrity)
        {
            return Err("Expected HTTPS registry.npmjs.org tarballs with SHA-2 integrity".into());
        }
    }
    Ok(packages.len() == 1)
}

fn key(project: &str, pkg: &[u8], lock: &[u8], node: &Path, npm: &Path) -> R<String> {
    let mut hash = Sha256::new();
    hash.update(format!(
        "npm-v1/{OS}/{ARCH}/{project}\0{}",
        FLAGS.join("\0")
    ));
    for file in [pkg, lock] {
        hash.update(Sha256::digest(file));
    }
    for tool in [node, npm] {
        let path = tool.canonicalize()?;
        let meta = path.metadata()?;
        hash.update(Sha256::digest(path.as_os_str().as_encoded_bytes()));
        hash.update(meta.ino().to_le_bytes());
        hash.update(meta.len().to_le_bytes());
        hash.update(meta.mtime().to_le_bytes());
        hash.update(meta.mtime_nsec().to_le_bytes());
    }
    let npm_dir = npm
        .parent()
        .and_then(Path::parent)
        .ok_or("Missing npm installation")?;
    let package: Value = serde_json::from_slice(&read(&npm_dir.join("package.json"))?)?;
    let mut probe = Command::new(node);
    crate::core::lease::inherit(&mut probe)?;
    let version = probe
        .process_group(0)
        .arg("--version")
        .env_clear()
        .current_dir("/")
        .output()?;
    crate::core::trace::child_started();
    if !version.status.success() || version.stdout.is_empty() || package["name"] != "npm" {
        return Err("Expected Node and npm versions".into());
    }
    hash.update(version.stdout);
    hash.update(package["version"].as_str().ok_or("Missing npm version")?);
    Ok(format!("{:x}", hash.finalize()))
}

fn check(cancelled: &mut dyn FnMut() -> R<bool>) -> R<()> {
    if cancelled()? {
        return Err("npm install cancelled".into());
    }
    Ok(())
}

// A macOS volume can clone a whole tree with copy-on-write. Always validate
// the resulting entries. Fall back to a normal copy on other filesystems.
#[cfg(target_os = "macos")]
pub(crate) fn clone_tree(src: &Path, dst: &Path) -> R<bool> {
    use std::ffi::CString;
    #[cfg(test)]
    if UNSUPPORTED_CLONE.replace(false) {
        return Ok(false);
    }
    let from = CString::new(src.as_os_str().as_encoded_bytes())?;
    let to = CString::new(dst.as_os_str().as_encoded_bytes())?;
    // Both NUL-terminated paths stay alive throughout the synchronous call.
    Ok(unsafe { nix::libc::clonefile(from.as_ptr(), to.as_ptr(), 0) } == 0)
}

fn copy_modules(src: &Path, dst: &Path, cancelled: &mut impl FnMut() -> R<bool>) -> R<()> {
    copy_tree(src, dst, false, cancelled)
}

pub fn app_modules(src: &Path, dst: &Path, mut cancelled: impl FnMut() -> R<bool>) -> R<()> {
    copy_tree(src, dst, true, &mut cancelled)
}

// Reuse misses need a digest. A successful clone can validate every entry
// while hashing. An unsupported clone still takes the ordinary copying walk.
pub(crate) fn app_modules_digest(
    src: &Path,
    dst: &Path,
    mut cancelled: impl Fn() -> R<bool>,
) -> R<String> {
    #[cfg(target_os = "macos")]
    if src.symlink_metadata()?.is_dir() && clone_tree(src, dst)? {
        return crate::node::tree_hash::cloned_app_digest(dst, &cancelled);
    }
    walk(
        dst,
        true,
        false,
        &mut cancelled,
        vec![(src.to_owned(), dst.to_owned())],
    )?;
    crate::node::tree_hash::digest(dst, &cancelled)
}

fn copy_tree(src: &Path, dst: &Path, app: bool, cancelled: &mut impl FnMut() -> R<bool>) -> R<()> {
    #[cfg(target_os = "macos")]
    let cloned = src.symlink_metadata()?.is_dir() && clone_tree(src, dst)?;
    #[cfg(not(target_os = "macos"))]
    let cloned = false;
    let src = if cloned { dst } else { src };
    walk(
        dst,
        app,
        cloned,
        cancelled,
        vec![(src.to_owned(), dst.to_owned())],
    )
}

// A cloned installation needs validation only. An unexpected entry (including
// a .bin link) sends the entire directory back through the ordinary walk.
#[cfg(target_os = "macos")]
fn cloned_children(
    dir: &Path,
    pending: &mut Vec<(PathBuf, PathBuf)>,
    poll: &mut impl FnMut() -> R<()>,
) -> R<bool> {
    use std::ffi::OsStr;
    use std::os::unix::ffi::OsStrExt;
    let saved = pending.len();
    let mut status = Ok(());
    let count = crate::core::directory::read_entries(dir, |name, is_dir| {
        status = poll();
        status.as_ref().ok()?;
        if is_dir {
            let child = dir.join(OsStr::from_bytes(name));
            pending.push((child.clone(), child));
        }
        Some(())
    });
    if count.is_none() {
        pending.truncate(saved);
    }
    status.map(|()| count.is_some())
}

fn walk(
    dst: &Path,
    app: bool,
    cloned: bool,
    cancelled: &mut dyn FnMut() -> R<bool>,
    mut pending: Vec<(PathBuf, PathBuf)>,
) -> R<()> {
    // Only the clone root can dispatch workers. Each worker starts strictly below it.
    let mut split = cloned && pending.len() == 1 && pending[0].0 == dst;
    let mut next = ["next", "dist", "esm"].into_iter();
    let mut links = Vec::new();
    let mut dir_modes = Vec::new();
    let mut last_poll = Instant::now();
    while let Some((from, to)) = pending.pop() {
        if !from.symlink_metadata()?.is_dir() {
            return Err("Expected an npm modules directory".into());
        }
        if !cloned {
            fs::create_dir(&to)?;
            if app {
                dir_modes.push((to.clone(), from.symlink_metadata()?.permissions()));
            }
        }
        let mut poll = || -> R<()> {
            if last_poll.elapsed() >= Duration::from_millis(50) {
                check(cancelled)?;
                last_poll = Instant::now();
            }
            Ok(())
        };
        #[cfg(target_os = "macos")]
        let validated = cloned && cloned_children(&from, &mut pending, &mut poll)?;
        #[cfg(not(target_os = "macos"))]
        let validated = false;
        if !validated {
            for entry in fs::read_dir(&from)? {
                poll()?;
                let entry = entry?;
                let src = entry.path();
                let meta = src.symlink_metadata()?;
                if meta.is_dir() {
                    pending.push((src, to.join(entry.file_name())));
                } else if meta.is_file() && meta.nlink() == 1 {
                    if !cloned {
                        fs::copy(src, to.join(entry.file_name()))?;
                    }
                } else if app && meta.is_symlink() && from.ends_with(".bin") {
                    let target = fs::read_link(&src)?;
                    if target.is_absolute() {
                        return Err("Expected relative npm bin link".into());
                    }
                    let dst = to.join(entry.file_name());
                    links.push(dst.clone());
                    if !cloned {
                        std::os::unix::fs::symlink(target, dst)?;
                    }
                } else {
                    return Err("Unexpected link or special file in npm modules".into());
                }
            }
        }
        if !split {
            continue;
        }
        // Validate the Next parents here so even small installs can share their
        // largest subtrees. Only descend into directories already checked above.
        if let Some(name) = next.next().filter(|_| app) {
            let child = from.join(name);
            if let Some(i) = pending.iter().position(|(path, _)| path == &child) {
                let dir = pending.swap_remove(i);
                pending.push(dir);
                continue;
            }
        }
        split = false;
        let expanded = app && from != dst;
        if pending.len() > 64 || (expanded && pending.len() >= 8) {
            check(cancelled)?;
            let min_chunk = if expanded { 1 } else { 64 };
            crate::node::tree_hash::parallel(
                &pending,
                min_chunk,
                &mut *cancelled,
                |dirs, stop| {
                    walk(
                        dst,
                        app,
                        true,
                        &mut || Ok(stop.load(std::sync::atomic::Ordering::Relaxed)),
                        dirs.to_vec(),
                    )
                    .map_err(|e| std::io::Error::other(e.to_string()))
                },
            )?;
            pending.clear();
        }
    }
    for (path, mode) in dir_modes.into_iter().rev() {
        fs::set_permissions(path, mode)?;
    }
    if !links.is_empty() {
        let root = dst.canonicalize()?;
        for link in links {
            if !link.canonicalize()?.starts_with(&root) || !link.is_file() {
                return Err("Expected npm bin link inside node_modules".into());
            }
        }
    }
    check(cancelled)
}

pub fn install(
    work: &Path,
    project_id: &str,
    state: &Path,
    node: &Path,
    npm: &Path,
    mut cancelled: impl FnMut() -> R<bool>,
    mut execute: impl FnMut(&mut Command) -> R<bool>,
) -> R<bool> {
    check(&mut cancelled)?;
    if !node.is_absolute()
        || !npm.is_absolute()
        || !work.symlink_metadata()?.is_dir()
        || !matches!(work.join("npm-shrinkwrap.json").symlink_metadata(), Err(e) if e.kind() == ErrorKind::NotFound)
    {
        return Err("Expected absolute tools and a snapshot without npm-shrinkwrap.json".into());
    }
    let pkg = read(&work.join("package.json"))?;
    let lock = read(&work.join("package-lock.json"))?;
    let empty = validate(&pkg, &lock)?;
    let id = key(project_id, &pkg, &lock, node, npm)?;
    let cache = state.join("dependencies");
    for path in [state, &cache] {
        DirBuilder::new().recursive(true).mode(0o700).create(path)?;
        let meta = path.symlink_metadata()?;
        if !meta.is_dir() || meta.mode() & (if path == cache { 0o077 } else { 0o022 }) != 0 {
            return Err("Expected a trusted npm cache directory".into());
        }
    }
    let guard = File::options()
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .custom_flags(nix::libc::O_NOFOLLOW | nix::libc::O_NONBLOCK)
        .open(cache.join(format!("{id}.lock")))?;
    let guard_meta = guard.metadata()?;
    if !guard_meta.is_file() || guard_meta.nlink() != 1 {
        return Err("Invalid npm install lock".into());
    }
    loop {
        check(&mut cancelled)?;
        match guard.try_lock() {
            Ok(()) => break,
            Err(TryLockError::WouldBlock) => std::thread::sleep(Duration::from_millis(50)),
            Err(TryLockError::Error(err)) => return Err(err.into()),
        }
    }
    let saved = cache.join(id);
    let modules = work.join("node_modules");
    if !matches!(saved.symlink_metadata(), Err(e) if e.kind() == ErrorKind::NotFound) {
        drop(guard);
        copy_modules(&saved, &modules, &mut cancelled)?;
        return Ok(true);
    }

    let stage = tempfile::tempdir_in(&cache)?;
    let home = stage.path();
    let input = home.join("project");
    fs::create_dir(&input)?;
    fs::write(input.join("package.json"), pkg)?;
    fs::write(input.join("package-lock.json"), lock)?;
    let mut command = Command::new(node);
    command
        .arg(npm)
        .args(FLAGS)
        .current_dir(&input)
        .env_clear()
        .env("HOME", home)
        .env("TMPDIR", home)
        .env("PATH", node.parent().unwrap())
        .env("NPM_CONFIG_USERCONFIG", home.join("user.npmrc"))
        .env("NPM_CONFIG_GLOBALCONFIG", home.join("global.npmrc"))
        .stdin(Stdio::null())
        .stdout(Stdio::from(std::io::stderr()))
        .process_group(0);
    if !execute(&mut command)? {
        return Err("npm ci failed".into());
    }
    check(&mut cancelled)?;
    let installed = input.join("node_modules");
    // With no dependencies, npm ci succeeds without creating node_modules.
    if empty && !installed.try_exists()? {
        fs::create_dir(&installed)?;
    }
    // Validate every entry before publishing the installation.
    copy_modules(&installed, &modules, &mut cancelled)?;
    fs::rename(installed, saved)?;
    Ok(false)
}

// Fail exactly one clone on this test thread without depending on the volume.
#[cfg(all(test, target_os = "macos"))]
thread_local! {
    pub(crate) static UNSUPPORTED_CLONE: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use tempfile::{tempdir, TempDir};

    fn fixture() -> R<TempDir> {
        let work = tempdir()?;
        fs::write(work.path().join("package.json"), "{}")?;
        fs::write(
            work.path().join("package-lock.json"),
            r#"{"lockfileVersion":3,"packages":{"":{}}}"#,
        )?;
        Ok(work)
    }

    fn tools(root: &Path) -> R<(std::path::PathBuf, std::path::PathBuf)> {
        // Only the --version probe runs in these tests.
        let node = std::path::PathBuf::from("/bin/echo");
        let dir = root.join("npm");
        fs::create_dir_all(dir.join("bin"))?;
        fs::write(dir.join("package.json"), r#"{"name":"npm","version":"1"}"#)?;
        let npm = dir.join("bin/npm-cli.js");
        fs::write(&npm, "")?;
        Ok((node, npm))
    }

    fn fake_install(cmd: &mut Command) -> R<bool> {
        let input = cmd.get_current_dir().unwrap();
        assert_eq!(fs::read_dir(input)?.count(), 2);
        assert!(cmd.get_args().skip(1).eq(FLAGS.iter().copied()));
        let dir = input.join("node_modules/demo");
        fs::create_dir_all(&dir)?;
        fs::write(dir.join("data"), "original")?;
        Ok(true)
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn unsupported_clone_copies_and_validates_before_hashing() -> R<()> {
        use std::os::unix::fs::symlink;
        let tmp = tempdir()?;
        let src = tmp.path().join("node_modules");
        fs::create_dir_all(src.join(".bin"))?;
        fs::write(src.join("cli"), "original")?;
        symlink(".././cli", src.join(".bin/tool"))?;
        let copy = |name: &str| {
            UNSUPPORTED_CLONE.set(true);
            let result = app_modules_digest(&src, &tmp.path().join(name), || Ok(false));
            assert!(!UNSUPPORTED_CLONE.get(), "clone was never attempted");
            result
        };
        let expected = crate::node::tree_hash::cloned_app_digest(&src, &|| Ok(false))?;
        assert_eq!(copy("fallback")?, expected);
        let bin = tmp.path().join("fallback/.bin/tool");
        assert_eq!(fs::read_link(&bin)?.as_os_str(), ".././cli");
        fs::write(bin, "private")?;
        assert_eq!(fs::read(src.join("cli"))?, b"original");

        // A generic artifact digest accepts this local alias. The npm walk must not.
        symlink("cli", src.join("alias"))?;
        assert!(copy("alias-copy").is_err());
        fs::remove_file(src.join("alias"))?;
        fs::hard_link(src.join("cli"), src.join("second"))?;
        assert!(copy("linked-copy").is_err());
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn cloned_directory_batches_discard_partial_results_and_propagate_cancellation() -> R<()> {
        let parent = tempdir()?;
        let root = parent.path().join("modules");
        fs::create_dir(&root)?;
        for i in 0..64 {
            fs::create_dir(root.join(format!("package-{i}")))?;
        }
        fs::write(root.join("regular"), "data")?;
        let previous = vec![(parent.path().to_owned(), parent.path().to_owned())];
        let mut pending = previous.clone();
        if cloned_children(&root, &mut pending, &mut || Ok(()))? {
            assert_eq!(pending.len(), 65);
            assert!(pending[1..].iter().all(|(a, b)| a == b && a.is_dir()));
            pending.truncate(1);
            let mut visits = 0;
            let error = cloned_children(&root, &mut pending, &mut || {
                visits += 1;
                if visits == 8 {
                    return Err("interrupted".into());
                }
                Ok(())
            });
            assert_eq!(error.unwrap_err().to_string(), "interrupted");
            assert_eq!(pending, previous);
        }

        let alias = root.join("alias");
        fs::hard_link(root.join("regular"), &alias)?;
        assert!(!cloned_children(&root, &mut pending, &mut || Ok(()))?);
        assert_eq!(pending, previous);
        fs::remove_file(&alias)?;
        std::os::unix::fs::symlink("regular", &alias)?;
        assert!(!cloned_children(&root, &mut pending, &mut || Ok(()))?);
        assert_eq!(pending, previous);
        fs::remove_file(&alias)?;
        nix::unistd::mkfifo(&alias, nix::sys::stat::Mode::S_IRUSR)?;
        assert!(!cloned_children(&root, &mut pending, &mut || Ok(()))?);
        assert_eq!(pending, previous);
        Ok(())
    }

    #[test]
    fn copied_npm_bin_links_must_stay_inside_the_destination() -> R<()> {
        let tmp = tempdir()?;
        let root = tmp.path().join("app/node_modules");
        fs::create_dir_all(root.join(".bin"))?;
        fs::create_dir_all(root.join("pkg"))?;
        fs::write(root.join("pkg/cli"), "example")?;
        let link = root.join(".bin/tool");
        std::os::unix::fs::symlink("../pkg/cli", &link)?;
        app_modules(&root, &tmp.path().join("good"), || Ok(false))?;
        let copied = tmp.path().join("reuse");
        let digest = app_modules_digest(&root, &copied, || Ok(false))?;
        assert_eq!(
            digest,
            crate::node::tree_hash::digest(&tmp.path().join("good"), &|| Ok(false))?
        );
        fs::write(copied.join(".bin/tool"), "private")?;
        assert_eq!(fs::read(root.join("pkg/cli"))?, b"example");
        assert_eq!(
            fs::read_to_string(tmp.path().join("good/.bin/tool"))?,
            "example"
        );
        fs::remove_file(&link)?;
        std::os::unix::fs::symlink("../../../app/node_modules/pkg/cli", &link)?;
        assert!(app_modules(&root, &tmp.path().join("bad"), || Ok(false)).is_err());
        assert!(app_modules_digest(&root, &tmp.path().join("bad-reuse"), || Ok(false)).is_err());
        Ok(())
    }

    #[test]
    fn wide_clones_check_nested_files_and_cross_package_bin_links() -> R<()> {
        use std::os::unix::fs::symlink;
        let temp = tempdir()?;
        let root = temp.path().join("node_modules");
        fs::create_dir_all(root.join(".bin"))?;
        for i in 0..130 {
            fs::create_dir(root.join(format!("pkg-{i}")))?;
        }
        let tool = root.join("pkg-120/cli");
        fs::write(&tool, "example")?;
        let link = root.join(".bin/tool");
        symlink("../pkg-120/cli", &link)?;
        let validate = || {
            walk(
                &root,
                true,
                true,
                &mut || Ok(false),
                vec![(root.clone(), root.clone())],
            )
        };
        validate()?;
        let invalid = root.join("pkg-10/link");
        fs::hard_link(&tool, &invalid)?;
        assert!(validate().is_err());
        fs::remove_file(&invalid)?;
        symlink("../pkg-120/cli", &invalid)?;
        assert!(validate().is_err());
        fs::remove_file(&invalid)?;
        fs::remove_file(&link)?;
        fs::write(temp.path().join("outside"), "outside")?;
        symlink("../../outside", &link)?;
        assert!(validate().is_err());
        Ok(())
    }

    #[test]
    fn small_next_clones_validate_parents_workers_and_bin_targets() -> R<()> {
        use std::os::unix::fs::symlink;
        let temp = tempdir()?;
        let root = temp.path().join("node_modules");
        fs::create_dir_all(root.join(".bin"))?;
        for i in 0..10 {
            fs::create_dir_all(root.join(format!("next/dist/esm/pkg-{i}")))?;
        }
        let tool = root.join("next/dist/esm/pkg-0/cli");
        fs::write(&tool, "example")?;
        symlink("../next/dist/esm/pkg-0/cli", root.join(".bin/tool"))?;
        let validate = |cancelled| {
            walk(
                &root,
                true,
                true,
                &mut || Ok(cancelled),
                vec![(root.clone(), root.clone())],
            )
        };
        validate(false)?;
        assert!(validate(true).is_err());
        let invalid = root.join("next/dist/esm/pkg-9/link");
        fs::hard_link(&tool, &invalid)?;
        assert!(validate(false).is_err());
        fs::remove_file(&invalid)?;
        for dir in ["next", "next/dist", "next/dist/esm", "next/dist/esm/pkg-9"] {
            let link = root.join(dir).join("invalid");
            symlink("missing", &link)?;
            assert!(validate(false).is_err());
            fs::remove_file(link)?;
        }
        fs::remove_file(tool)?;
        assert!(validate(false).is_err());
        Ok(())
    }

    #[test]
    fn isolates_writes_and_invalidates_inputs() -> R<()> {
        let state = tempdir()?;
        let (node, npm) = tools(state.path())?;
        let run = |work: &Path, id| {
            install(
                work,
                id,
                state.path(),
                &node,
                &npm,
                || Ok(false),
                fake_install,
            )
        };
        let first = fixture()?;
        assert!(!run(first.path(), "a")?);
        fs::write(first.path().join("node_modules/demo/data"), "edited")?;
        let next = fixture()?;
        assert!(run(next.path(), "a")?);
        assert_eq!(
            fs::read_to_string(next.path().join("node_modules/demo/data"))?,
            "original"
        );
        assert!(!run(fixture()?.path(), "b")?);
        let changed = fixture()?;
        fs::write(changed.path().join("package.json"), r#"{"name":"updated"}"#)?;
        assert!(!run(changed.path(), "a")?);
        let lock = fixture()?;
        fs::write(
            lock.path().join("package-lock.json"),
            r#"{"lockfileVersion":3,"packages":{"":{"name":"changed"}}}"#,
        )?;
        assert!(!run(lock.path(), "a")?);
        fs::write(
            npm.parent().unwrap().parent().unwrap().join("package.json"),
            r#"{"name":"npm","version":"2"}"#,
        )?;
        assert!(!run(fixture()?.path(), "a")?);
        Ok(())
    }

    #[test]
    fn failure_or_link_never_publishes() -> R<()> {
        let state = tempdir()?;
        let (node, npm) = tools(state.path())?;
        let run = |execute: fn(&mut Command) -> R<bool>| {
            install(
                fixture()?.path(),
                "a",
                state.path(),
                &node,
                &npm,
                || Ok(false),
                execute,
            )
        };
        assert!(run(|cmd| {
            fake_install(cmd)?;
            Ok(false)
        })
        .is_err());
        assert!(run(|cmd| {
            fake_install(cmd)?;
            std::os::unix::fs::symlink(
                ".",
                cmd.get_current_dir().unwrap().join("node_modules/link"),
            )?;
            Ok(true)
        })
        .is_err());
        assert!(!run(fake_install)?);
        Ok(())
    }

    #[test]
    fn concurrent_install_waits_and_can_be_cancelled() -> R<()> {
        let state = tempdir()?;
        let (node, npm) = tools(state.path())?;
        let first = fixture()?;
        let second = fixture()?;
        let mut polls = 0;
        install(
            first.path(),
            "a",
            state.path(),
            &node,
            &npm,
            || Ok(false),
            |cmd| {
                let waiting = install(
                    second.path(),
                    "a",
                    state.path(),
                    &node,
                    &npm,
                    || {
                        polls += 1;
                        Ok(polls >= 3)
                    },
                    |_| panic!("concurrent npm ci"),
                );
                assert!(waiting.is_err());
                assert!(polls >= 3);
                fake_install(cmd)
            },
        )?;
        assert!(install(
            second.path(),
            "a",
            state.path(),
            &node,
            &npm,
            || Ok(false),
            |_| panic!("expected cache hit")
        )?);
        Ok(())
    }

    #[test]
    fn checks_lock_sources_before_running_npm() {
        let mut lock = json!({"lockfileVersion":3,"packages":{"":{},"node_modules/demo":{
            "resolved":"https://registry.npmjs.org/demo/-/demo-1.tgz","integrity":format!("sha512-{}==","A".repeat(86))
        }}});
        assert!(validate(b"{}", lock.to_string().as_bytes()).is_ok());
        for source in [
            "file:../project",
            "git+ssh://repo",
            "owner/name",
            "workspace:*",
        ] {
            let manifest = json!({"dependencies":{"demo":source}});
            assert!(
                validate(manifest.to_string().as_bytes(), lock.to_string().as_bytes()).is_err()
            );
        }
        lock["packages"]["node_modules/demo"]["resolved"] = json!("https://example.org/demo.tgz");
        assert!(validate(b"{}", lock.to_string().as_bytes()).is_err());
    }
}
