//! Local snapshots for trusted projects. Filename exclusions do not detect
//! secrets embedded in source. Never use these copies as upload contexts.
use crate::R;
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{Read, Write};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use tempfile::TempDir;

const MAX_ENTRIES: usize = 100_000;
const MAX_BYTES: u64 = 512 * 1024 * 1024;
const NEXT_PREFIX: &[u8] = b"nativebuild-next-v1\0";
const TEMP_PREFIX: &str = ".nativebuild-snapshot-";

pub fn project_id(root: &Path) -> R<String> {
    let path = root.canonicalize()?;
    Ok(format!("{:x}", Sha256::digest(path.as_os_str().as_bytes())))
}

pub fn source_hash(root: &Path) -> R<String> {
    capture(root, Capture::Hash, Inputs::Project)
}

// Metadata is a wakeup hint only. Approval and execution always use file contents.
pub fn change_stamp(root: &Path) -> R<String> {
    capture(root, Capture::Stamp, Inputs::Project)
}

pub fn next_hash(root: &Path) -> R<String> {
    capture(root, Capture::Hash, Inputs::Next)
}

pub struct AppHashes {
    pub app: String,
    pub next: String,
}

// App adds only files. Removing those records preserves the directory order
// of a separate Next traversal, so inspect can read shared inputs once.
pub fn app_hashes(root: &Path) -> R<AppHashes> {
    let mut next = Sha256::new_with_prefix(NEXT_PREFIX);
    let app = capture(root, Capture::Inspect(&mut next), Inputs::App)?;
    Ok(AppHashes {
        app,
        next: format!("{:x}", next.finalize()),
    })
}

#[cfg(test)]
pub fn next_stamp(root: &Path) -> R<String> {
    capture(root, Capture::Stamp, Inputs::Next)
}

#[derive(Clone, Copy, PartialEq)]
enum Inputs {
    Project,
    Next,
    App,
}

enum Capture<'a> {
    Stamp,
    Hash,
    Inspect(&'a mut Sha256),
    Copy(&'a Path),
}

pub struct Snapshot {
    dir: TempDir,
    hash: String,
}

impl Snapshot {
    pub fn create(root: &Path) -> R<Self> {
        Self::with_inputs(root, Inputs::Project)
    }

    pub fn next(root: &Path) -> R<Self> {
        Self::with_inputs(root, Inputs::Next)
    }

    pub fn app(root: &Path) -> R<Self> {
        Self::with_inputs(root, Inputs::App)
    }

    pub fn build(root: &Path) -> R<Self> {
        // A stable path helps Turbopack. Keep TMPDIR short for Unix socket names.
        let name = format!("{TEMP_PREFIX}{:.12}", project_id(root)?);
        match tempfile::Builder::new()
            .prefix(&name)
            .rand_bytes(0)
            .permissions(fs::Permissions::from_mode(0o700))
            .tempdir()
        {
            Ok(dir) => Self::copy_into(root, Inputs::App, dir),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => Self::app(root),
            Err(e) => Err(e.into()),
        }
    }

    fn with_inputs(root: &Path, inputs: Inputs) -> R<Self> {
        let dir = tempfile::Builder::new()
            .prefix(TEMP_PREFIX)
            .permissions(fs::Permissions::from_mode(0o700))
            .tempdir()?;
        Self::copy_into(root, inputs, dir)
    }

    fn copy_into(root: &Path, inputs: Inputs, dir: TempDir) -> R<Self> {
        let hash = capture(root, Capture::Copy(dir.path()), inputs)?;
        Ok(Self { dir, hash })
    }

    pub fn path(&self) -> &Path {
        self.dir.path()
    }

    pub fn hash(&self) -> &str {
        &self.hash
    }

    pub fn cleanup(self) {
        #[cfg(target_os = "macos")]
        if let Ok(groups) = split_modules(self.path(), 8192) {
            std::thread::scope(|scope| {
                for dir in groups {
                    // A failed spawn drops its TempDir inline.
                    let _ = std::thread::Builder::new().spawn_scoped(scope, move || drop(dir));
                }
                drop(self);
            });
        }
    }
}

#[cfg(target_os = "macos")]
fn split_modules(snapshot: &Path, limit: usize) -> std::io::Result<Vec<TempDir>> {
    use nix::libc;
    use std::{ffi::CString, io, os::fd::AsRawFd};

    fn directory(path: &Path) -> io::Result<File> {
        File::options()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW_ANY | libc::O_DIRECTORY)
            .open(path)
    }

    // Only the allocator's parent may contain aliases (e.g. /var on macOS).
    let parent = snapshot.parent().unwrap().canonicalize()?;
    let modules = parent
        .join(snapshot.file_name().unwrap())
        .join("node_modules");
    let source = directory(&modules)?;
    let names = fs::read_dir(&modules)?
        .take(limit)
        .map(|entry| Ok(entry?.file_name()))
        .collect::<io::Result<Vec<_>>>()?;
    if names.len() < 64 {
        return Ok(Vec::new());
    }

    let groups = (0..8)
        .map(|_| {
            let dir = tempfile::Builder::new()
                .prefix(TEMP_PREFIX)
                .permissions(fs::Permissions::from_mode(0o700))
                .tempdir_in(&parent)?;
            let fd = directory(dir.path())?;
            Ok((dir, fd))
        })
        .collect::<io::Result<Vec<_>>>()?;
    for (i, name) in names.into_iter().enumerate() {
        let name = CString::new(name.as_bytes())?;
        let dst = &groups[i % groups.len()].1;
        // Both parents are pinned descriptors. A direct child name cannot
        // contain slashes, and rename never follows a final symlink.
        if unsafe {
            libc::renameatx_np(
                source.as_raw_fd(),
                name.as_ptr(),
                dst.as_raw_fd(),
                name.as_ptr(),
                libc::RENAME_EXCL,
            )
        } != 0
        {
            return Err(io::Error::last_os_error());
        }
    }

    Ok(groups.into_iter().map(|(dir, _)| dir).collect())
}

#[rustfmt::skip]
const EXCLUDED: &[&str] = &[
    ".git", ".hg", ".svn", ".ds_store", ".nativebuild", "node_modules", "target",
    "demo-oci", ".next", ".nuxt", "out", "dist", "build", "coverage", ".cache",
    ".turbo", ".vite", ".eslintcache", ".vercel", "logs", "tmp", "test-results",
    "playwright-report", "private", "secrets", ".secrets",
    ".ssh", ".aws", ".gnupg", ".npmrc", ".yarnrc", ".yarnrc.yml", ".netrc",
    ".docker", ".git-credentials", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "auth.json", "credentials", "credentials.json", ".credentials", ".pypirc",
    ".kube", ".azure", ".gcloud", ".config", ".npm", ".pnpm-store",
];

pub(crate) fn excluded(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    let name = lower.as_str();
    EXCLUDED.contains(&name)
        || name.starts_with(TEMP_PREFIX)
        || name.starts_with(".env")
        || name.starts_with("credentials.")
        || name.starts_with("secrets.")
        || [
            ".env",
            ".log",
            ".tsbuildinfo",
            ".pem",
            ".p12",
            ".pfx",
            ".key",
            ".jks",
            ".db",
            ".sqlite",
            ".sqlite3",
        ]
        .iter()
        .any(|suffix| name.ends_with(suffix))
        || [".db-", ".sqlite-", ".sqlite3-", ".log."]
            .iter()
            .any(|suffix| name.contains(suffix))
}

// Type checks keep local source, declarations, project references and config
// imports. Large documents and media never count against the snapshot limit.
#[rustfmt::skip]
const NEXT_EXTENSIONS: &[&str] = &[
    "ts", "tsx", "cts", "mts", "js", "jsx", "cjs", "mjs", "json", "jsonc",
    "json5", "yaml", "yml", "toml", "mdx", "css", "scss", "sass", "less",
    "graphql", "gql", "sql", "html", "prisma", "vue", "svelte",
];

#[rustfmt::skip]
const NEXT_SKIP: &[&str] = &[
    ".claude", ".agents", ".codex", ".cursor", ".worktrees", ".idea", ".vscode",
    ".yarn", ".swc", ".output", ".history", ".playwright", "service-account.json",
];

fn next_input(entry: &fs::DirEntry, nested: bool) -> R<bool> {
    let name = entry.file_name().to_string_lossy().to_ascii_lowercase();
    let kind = entry.file_type()?;
    if !nested && name == "next-env.d.ts" {
        // Require fresh output from typegen even when the checkout has a stale copy.
        return Ok(false);
    }
    // Generated directory names can also be legitimate routes or modules.
    if nested
        && kind.is_dir()
        && matches!(
            name.as_str(),
            "private"
                | "build"
                | "out"
                | "target"
                | "dist"
                | "coverage"
                | "logs"
                | "tmp"
                | "test-results"
                | "playwright-report"
        )
    {
        return Ok(true);
    }
    // Only the local Next profile can use this module. The shared exclusion
    // policy used for Docker contexts and ordinary tasks remains stricter.
    if nested && !kind.is_dir() && name == "credentials.ts" {
        return Ok(true);
    }
    if excluded(&name)
        || NEXT_SKIP.contains(&name.as_str())
        || name.starts_with(".credentials.")
        || name.starts_with(".secrets.")
    {
        return Ok(false);
    }
    // Visit directories and let the metadata check reject links and devices.
    Ok(!kind.is_file()
        || matches!(
            name.as_str(),
            ".node-version" | ".nvmrc" | ".browserslistrc" | "yarn.lock" | "bun.lock" | "bun.lockb"
        )
        || name
            .rsplit_once('.')
            .is_some_and(|(_, ext)| NEXT_EXTENSIONS.contains(&ext)))
}

// Tests can read docs and repository policies. Keep large reference media out
// of the snapshot while including assets imported by the application.
fn app_only_input(entry: &fs::DirEntry, root: &Path) -> R<bool> {
    let path = entry.path();
    let relative = path.strip_prefix(root)?;
    let name = entry.file_name().to_string_lossy().to_ascii_lowercase();
    if excluded(&name)
        || !entry.file_type()?.is_file()
        || NEXT_SKIP.contains(&name.as_str())
        || name.starts_with(".credentials.")
        || name.starts_with(".secrets.")
        || relative == Path::new("next-env.d.ts")
    {
        return Ok(false);
    }
    Ok(
        matches!(name.as_str(), "dockerfile" | ".gitignore" | ".dockerignore")
            || name.rsplit_once('.').is_some_and(|(_, ext)| {
                matches!(
                    ext,
                    "sh" | "zsh" | "md" | "txt" | "tsv" | "snap" | "xml" | "csv" | "svg"
                )
            })
            || [
                "public",
                "src",
                "app",
                "pages",
                "test",
                "tests",
                "models",
                "assets",
                "fonts",
                "fixtures",
                "scripts",
                "db",
                "migrations",
                "infra",
            ]
            .iter()
            .any(|dir| relative.starts_with(dir)),
    )
}

fn proof(meta: &fs::Metadata) -> (u64, u64, u64, i64, i64, i64, i64) {
    (
        meta.dev(),
        meta.ino(),
        meta.len(),
        meta.mtime(),
        meta.mtime_nsec(),
        meta.ctime(),
        meta.ctime_nsec(),
    )
}

// One traversal hashes the same bytes we write, with explicit record boundaries.
fn capture(root: &Path, mut operation: Capture<'_>, inputs: Inputs) -> R<String> {
    if !root.symlink_metadata()?.is_dir() {
        return Err("expected a project directory".into());
    }
    let canonical = (inputs != Inputs::Project)
        .then(|| root.canonicalize())
        .transpose()?;
    let root = canonical.as_deref().unwrap_or(root);
    let mut hash = Sha256::new();
    match inputs {
        Inputs::Next => hash.update(NEXT_PREFIX),
        Inputs::App => hash.update(b"nativebuild-app-v1\0"),
        Inputs::Project => (),
    }
    let mut remaining = MAX_BYTES;
    let mut count = 0;
    let mut next_count = 0u64;
    let stamp = matches!(operation, Capture::Stamp);
    let mut buffer = vec![0; 64 * 1024];
    let mut dir_modes = Vec::new();
    let mut pending = Vec::new();
    let mut dirs = vec![root.to_path_buf()];
    while let Some(dir) = dirs.pop() {
        let mut paths = Vec::new();
        if inputs != Inputs::Project && !dir.symlink_metadata()?.is_dir() {
            return Err("Next input directory changed during snapshot".into());
        }
        for entry in fs::read_dir(&dir)? {
            let entry = entry?;
            let shared = match inputs {
                Inputs::Project => !excluded(&entry.file_name().to_string_lossy()),
                Inputs::Next | Inputs::App => next_input(&entry, dir != root)?,
            };
            if !shared && !(inputs == Inputs::App && app_only_input(&entry, root)?) {
                continue;
            }
            count += 1;
            if count > MAX_ENTRIES {
                return Err("project exceeds snapshot entry limit".into());
            }
            paths.push((entry.path(), shared));
        }
        paths.sort_unstable();
        for (path, shared) in paths {
            let relative = path.strip_prefix(root)?;
            let bytes = relative.as_os_str().as_bytes();
            let meta = path.symlink_metadata()?;
            let mode = meta.mode() & 0o777;
            let output = match operation {
                Capture::Copy(dest) => Some(dest.join(relative)),
                _ => None,
            };
            let record = |hash: &mut Sha256| {
                hash.update((bytes.len() as u64).to_le_bytes());
                hash.update(bytes);
                hash.update([u8::from(meta.is_dir())]);
                hash.update(mode.to_le_bytes());
                if !meta.is_dir() && !stamp {
                    hash.update(meta.len().to_le_bytes());
                }
            };
            record(&mut hash);
            if let (true, Capture::Inspect(next)) = (shared, &mut operation) {
                record(next);
                next_count += 1;
            }
            if meta.is_dir() {
                if let Some(output) = output {
                    fs::create_dir(&output)?;
                    dir_modes.push((output, mode));
                }
                dirs.push(path);
                continue;
            }
            if !meta.is_file() || (inputs != Inputs::Project && meta.nlink() != 1) {
                return Err(format!("unsupported snapshot entry: {}", relative.display()).into());
            }
            remaining = remaining
                .checked_sub(meta.len())
                .ok_or("project exceeds snapshot byte limit")?;
            if stamp {
                hash.update(meta.ino().to_le_bytes());
                hash.update(meta.len().to_le_bytes());
                hash.update(meta.mtime().to_le_bytes());
                hash.update(meta.mtime_nsec().to_le_bytes());
                hash.update(meta.ctime().to_le_bytes());
                hash.update(meta.ctime_nsec().to_le_bytes());
                continue;
            }
            let item = Source {
                path,
                meta,
                output,
                shared,
            };
            if inputs != Inputs::Project {
                pending.push(item);
            } else {
                item.stream(&mut hash, &mut buffer, inputs)?;
            }
        }
    }
    if inputs != Inputs::Project {
        hash.update((count as u64).to_le_bytes());
    }
    if let Capture::Inspect(next) = &mut operation {
        next.update(next_count.to_le_bytes());
    }
    if !pending.is_empty() {
        next_files(&mut hash, &pending, operation)?;
    }
    for (path, mode) in dir_modes.into_iter().rev() {
        fs::set_permissions(path, fs::Permissions::from_mode(mode))?;
    }
    Ok(format!("{:x}", hash.finalize()))
}

struct Source {
    path: PathBuf,
    meta: fs::Metadata,
    output: Option<PathBuf>,
    shared: bool,
}

impl Source {
    fn stream(&self, hash: &mut Sha256, buffer: &mut [u8], inputs: Inputs) -> std::io::Result<()> {
        let mut input = if inputs != Inputs::Project {
            #[cfg(target_os = "macos")]
            let flags = nix::libc::O_NOFOLLOW_ANY;
            #[cfg(not(target_os = "macos"))]
            let flags = nix::libc::O_NOFOLLOW;
            File::options()
                .read(true)
                .custom_flags(flags | nix::libc::O_NONBLOCK)
                .open(&self.path)?
        } else {
            let input = File::open(&self.path)?;
            let opened = input.metadata()?;
            if (self.meta.dev(), self.meta.ino()) != (opened.dev(), opened.ino()) {
                return Err(std::io::Error::other("input changed during snapshot"));
            }
            input
        };
        let mut file = self.output.as_ref().map(File::create_new).transpose()?;
        let mut left = self.meta.len();
        while left > 0 {
            let len = (left as usize).min(buffer.len());
            let chunk = &mut buffer[..len];
            input.read_exact(chunk)?;
            hash.update(&*chunk);
            if let Some(file) = &mut file {
                file.write_all(chunk)?;
            }
            left -= chunk.len() as u64;
        }
        if inputs != Inputs::Project {
            if proof(&self.meta) != proof(&input.metadata()?) {
                return Err(std::io::Error::other("Next source changed during snapshot"));
            }
        } else if input.read(&mut buffer[..1])? != 0 {
            return Err(std::io::Error::other("input grew during snapshot"));
        }
        if let Some(file) = file {
            file.set_permissions(fs::Permissions::from_mode(self.meta.mode() & 0o777))?;
        }
        Ok(())
    }
}

// File contents follow the ordered metadata records as fixed-size hashes.
// Join in traversal order so scheduling and CPU count cannot affect approval.
fn next_files(hash: &mut Sha256, files: &[Source], mut operation: Capture<'_>) -> R<()> {
    let chunk_size = files.len().div_ceil(6).max(64);
    std::thread::scope(|scope| -> R<()> {
        let mut jobs = Vec::new();
        for chunk in files.chunks(chunk_size) {
            jobs.push(scope.spawn(move || -> std::io::Result<_> {
                let mut buffer = vec![0; 64 * 1024];
                let mut digests = Vec::with_capacity(chunk.len());
                for file in chunk {
                    let mut content = Sha256::new();
                    file.stream(&mut content, &mut buffer, Inputs::Next)?;
                    digests.push((content.finalize(), file.shared));
                }
                Ok(digests)
            }));
        }
        for job in jobs {
            for (digest, shared) in job.join().map_err(|_| "Next snapshot worker failed")?? {
                hash.update(digest);
                if let (true, Capture::Inspect(next)) = (shared, &mut operation) {
                    next.update(digest);
                }
            }
        }
        Ok(())
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use std::os::unix::net::UnixListener;

    #[test]
    fn builds_recreate_empty_directories_and_never_adopt_an_existing_path() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let first = Snapshot::build(root)?;
        let path = first.path().to_owned();
        assert_eq!(path.file_name().unwrap().len(), TEMP_PREFIX.len() + 12);
        assert_eq!(path.metadata()?.mode() & 0o077, 0);
        fs::write(path.join("old"), "private")?;
        let queued = Snapshot::build(root)?;
        assert_ne!(queued.path(), path);
        assert!(!queued.path().join("old").exists());
        assert_eq!(fs::read(path.join("old"))?, b"private");
        first.cleanup();
        assert!(!path.exists());
        let next = Snapshot::build(root)?;
        assert_eq!(next.path(), path);
        assert!(!path.join("old").exists());
        assert_eq!(next.hash(), queued.hash());
        next.cleanup();
        symlink(root, &path)?;
        let fallback = Snapshot::build(root);
        fs::remove_file(&path)?;
        assert_ne!(fallback?.path(), path);
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn pruning_modules_joins_workers_and_never_follows_package_links() -> R<()> {
        let parent = tempfile::tempdir()?;
        let snapshot = tempfile::tempdir_in(parent.path())?;
        let modules = snapshot.path().join("node_modules");
        fs::create_dir(&modules)?;
        let outside = parent.path().join("outside");
        fs::create_dir(&outside)?;
        fs::write(outside.join("keep"), "keep")?;
        for i in 0..64 {
            let package = modules.join(i.to_string());
            fs::create_dir(&package)?;
            symlink(&outside, package.join("outside"))?;
        }
        symlink(&outside, modules.join("alias"))?;
        let path = snapshot.path().to_owned();
        Snapshot {
            dir: snapshot,
            hash: String::new(),
        }
        .cleanup();
        assert!(!path.exists());
        assert_eq!(fs::read_dir(parent.path())?.count(), 1);
        assert_eq!(fs::read(outside.join("keep"))?, b"keep");
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn pruning_rejects_replaced_parents_and_leaves_fallback_cleanup() -> R<()> {
        let parent = tempfile::tempdir()?;
        let source = parent.path().join("node_modules");
        fs::create_dir(&source)?;
        for i in 0..64 {
            fs::write(source.join(i.to_string()), "keep")?;
        }
        let snapshot = Snapshot::app(parent.path())?;
        let path = snapshot.path().to_owned();
        symlink(&source, path.join("node_modules"))?;
        assert!(split_modules(&path, 64).is_err());
        drop(snapshot);
        assert!(!path.exists());
        let alias = parent.path().join("alias");
        symlink(parent.path(), &alias)?;
        assert!(split_modules(&alias, 64).is_err());
        assert_eq!(fs::read_dir(source)?.count(), 64);
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn partial_pruning_leaves_the_remainder_to_the_snapshot() -> R<()> {
        let parent = tempfile::tempdir()?;
        let snapshot = tempfile::tempdir_in(parent.path())?;
        let modules = snapshot.path().join("node_modules");
        fs::create_dir(&modules)?;
        let outside = parent.path().join("original");
        fs::write(&outside, "keep")?;
        for i in 0..65 {
            fs::hard_link(&outside, modules.join(i.to_string()))?;
        }
        split_modules(snapshot.path(), 64)?;
        assert_eq!(fs::read_dir(&modules)?.count(), 1);
        snapshot.close()?;
        assert_eq!(fs::read_dir(parent.path())?.count(), 1);
        assert_eq!(outside.metadata()?.nlink(), 1);
        Ok(())
    }

    #[test]
    fn stable_copy_tracks_lockfile_content_path_and_mode() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let lock = root.join("package-lock.json");
        fs::write(&lock, "a")?;
        fs::create_dir(root.join("src"))?;
        fs::set_permissions(root.join("src"), fs::Permissions::from_mode(0o700))?;
        fs::write(root.join("src/main.ts"), vec![1; 100_000])?;
        let copy = Snapshot::create(root)?;
        assert_eq!(copy.hash(), source_hash(root)?);
        assert_eq!(copy.hash(), source_hash(copy.path())?);
        fs::write(&lock, "b")?;
        let edit = source_hash(root)?;
        assert_ne!(copy.hash(), edit);
        assert_eq!(
            fs::read_to_string(copy.path().join("package-lock.json"))?,
            "a"
        );
        fs::set_permissions(&lock, fs::Permissions::from_mode(0o755))?;
        let executable = source_hash(root)?;
        assert_ne!(edit, executable);
        fs::rename(lock, root.join("other.json"))?;
        assert_ne!(executable, source_hash(root)?);
        let path = copy.path().to_owned();
        drop(copy);
        assert!(!path.exists());
        Ok(())
    }

    #[test]
    fn identical_names_and_sources_still_have_distinct_project_ids() -> R<()> {
        let parent = tempfile::tempdir()?;
        let a = parent.path().join("a/app");
        let b = parent.path().join("b/app");
        fs::create_dir_all(&a)?;
        fs::create_dir_all(&b)?;
        assert_ne!(project_id(&a)?, project_id(&b)?);
        assert_eq!(project_id(&a)?, project_id(&a.join("."))?);
        assert_eq!(source_hash(&a)?, source_hash(&b)?);
        Ok(())
    }

    #[test]
    fn skips_sensitive_and_generated_files_and_nested_output() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let before = source_hash(root)?;
        let stamp = change_stamp(root)?;
        for name in [
            ".env.local",
            ".npmrc",
            "private.key",
            "dev.sqlite3-wal",
            "data.db",
            "debug.log",
            "app.tsbuildinfo",
        ] {
            fs::write(root.join(name), "excluded")?;
        }
        for name in [".git", "node_modules", ".next", "private"] {
            fs::create_dir(root.join(name))?;
            fs::write(root.join(name).join("file"), "excluded")?;
        }
        let output = tempfile::Builder::new()
            .prefix(TEMP_PREFIX)
            .tempdir_in(root)?;
        assert_eq!(
            before,
            capture(root, Capture::Copy(output.path()), Inputs::Project)?
        );
        assert_eq!(stamp, change_stamp(root)?);
        assert_eq!(fs::read_dir(output.path())?.count(), 0);
        Ok(())
    }

    #[test]
    fn rejects_special_entries_and_oversized_files() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let path = root.join("entry");
        symlink("missing", &path)?;
        assert!(Snapshot::create(root).is_err());
        fs::remove_file(&path)?;
        let _socket = UnixListener::bind(&path)?;
        assert!(source_hash(root).is_err());
        fs::remove_file(&path)?;
        File::create(path)?.set_len(MAX_BYTES + 1)?;
        assert!(source_hash(root).is_err());
        Ok(())
    }

    #[test]
    fn application_assets_are_reviewed_and_large_reference_media_stays_out() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let wanted = [
            "src/auth/credentials.ts",
            "docs/design/header.svg",
            "docs/readme.md",
            "Dockerfile",
            "public/font.woff",
            "tests/render.snap",
            "migrations/start.sql",
        ];
        let private = [
            "public/.env",
            "src/auth/credentials.json",
            "docs/.env.local",
            "src/private.key",
        ];
        for file in wanted.iter().chain(&private) {
            let path = root.join(file);
            fs::create_dir_all(path.parent().unwrap())?;
            fs::write(path, "example")?;
        }
        let hashes = app_hashes(root)?;
        assert_eq!(hashes.next, next_hash(root)?);
        let hash = hashes.app;
        File::create(root.join("docs/recording.bin"))?.set_len(650 * 1024 * 1024)?;
        let copy = Snapshot::app(root)?;
        assert_eq!(copy.hash(), hash);
        for file in wanted {
            assert!(copy.path().join(file).is_file(), "{file}");
        }
        for file in private {
            assert!(!copy.path().join(file).exists(), "{file}");
        }
        fs::write(root.join("docs/design/header.svg"), "changed")?;
        let edited = app_hashes(root)?;
        assert_ne!(edited.app, hash);
        assert_eq!(edited.next, hashes.next);
        std::os::unix::fs::symlink("font.woff", root.join("public/other.woff"))?;
        assert!(Snapshot::app(root).is_err());
        Ok(())
    }

    #[test]
    fn next_keeps_modules_tests_and_config_outside_document_and_tool_trees() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let wanted = [
            ".node-version",
            "package.json",
            "package-lock.json",
            "next.config.mjs",
            "config/locales.json",
            "config/plugin.cjs",
            "base/tsconfig.jsonc",
            "src/auth/credentials.ts",
            "src/app/docs/page.tsx",
            "src/app/private/page.tsx",
            "src/build/tool.ts",
            "src/logs/view.tsx",
            "src/app/theme.module.css",
            "src/defs.d.ts",
            "tests/sub/unit.test.ts",
            "src/util.mts",
        ];
        let private = [
            "credentials.ts",
            "next-env.d.ts",
            "src/auth/credentials.json",
            "src/auth/credentials.prod.ts",
            "private/local.ts",
            ".env.local",
            ".env.dev.json",
            "src/.env",
            "private.key",
            "src/signing.pem",
            "service-account.json",
            "next.tsbuildinfo",
            ".next/dev/app.js",
            ".claude/worktrees/copy/config.ts",
            ".codex/state.json",
            "node_modules/vendor/file.ts",
            "docs/sample.pdf",
            "public/media.mp4",
        ];
        for file in wanted.iter().chain(&private) {
            let path = root.join(file);
            fs::create_dir_all(path.parent().unwrap())?;
            fs::write(path, "synthetic")?;
        }
        let ordinary = Snapshot::create(root)?;
        assert!(!ordinary.path().join("src/auth/credentials.ts").exists());
        assert!(excluded("credentials.ts"));
        let hash = next_hash(root)?;
        let stamp = next_stamp(root)?;
        File::create(root.join("docs/recording.bin"))?.set_len(650 * 1024 * 1024)?;
        assert_eq!(next_hash(root)?, hash);
        assert_eq!(next_stamp(root)?, stamp);
        let copy = Snapshot::next(root)?;
        assert_eq!(copy.hash(), hash);
        assert_eq!(next_hash(copy.path())?, hash);
        for file in wanted {
            assert!(copy.path().join(file).is_file(), "{file}");
        }
        for file in private {
            assert!(!copy.path().join(file).exists(), "{file}");
        }
        assert!(!copy.path().join("docs/recording.bin").exists());
        assert!(source_hash(root).is_err());
        Ok(())
    }

    #[test]
    fn next_checks_content_even_with_identical_size_and_mtime() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let src = root.join("app.ts");
        fs::write(&src, "const n = 1;")?;
        let original = Snapshot::next(root)?;
        let modified = src.metadata()?.modified()?;
        fs::write(&src, "const n = 2;")?;
        File::options()
            .write(true)
            .open(&src)?
            .set_modified(modified)?;
        assert_eq!(modified, src.metadata()?.modified()?);
        assert_ne!(original.hash(), next_hash(root)?);
        assert_eq!(
            fs::read_to_string(original.path().join("app.ts"))?,
            "const n = 1;"
        );
        assert_eq!(Snapshot::next(root)?.hash(), next_hash(root)?);
        Ok(())
    }

    #[test]
    fn next_never_traverses_linked_sources() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let sub = root.join("src");
        fs::create_dir(&sub)?;
        let key = root.join(".env");
        fs::write(&key, "excluded")?;
        let alias = sub.join("credentials.ts");
        symlink(&key, &alias)?;
        assert!(Snapshot::next(root).is_err());
        fs::remove_file(&alias)?;
        fs::hard_link(&key, &alias)?;
        assert!(next_hash(root).is_err());
        fs::remove_file(&alias)?;
        symlink(root, sub.join("nested"))?;
        assert!(next_stamp(root).is_err());
        assert!(Snapshot::next(root).is_err());
        Ok(())
    }

    #[test]
    fn next_parallel_copy_uses_ordered_file_digests() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        for index in 0..130 {
            fs::write(root.join(format!("{index:03}.ts")), [index])?;
        }
        let copy = Snapshot::next(root)?;
        assert_eq!(copy.hash(), next_hash(root)?);
        assert_eq!(copy.hash(), next_hash(copy.path())?);
        fs::write(root.join("000.ts"), [129])?;
        fs::write(root.join("129.ts"), [0])?;
        assert_ne!(copy.hash(), next_hash(root)?);
        Ok(())
    }

    #[test]
    fn inspect_matches_separate_snapshots_across_worker_chunks() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let routes = root.join("src/app/private");
        fs::create_dir_all(&routes)?;
        for index in 0..150 {
            let ext = if index % 3 == 0 { "svg" } else { "tsx" };
            fs::write(routes.join(format!("{index:03}.{ext}")), [index])?;
        }
        let check = || -> R<AppHashes> {
            let hashes = app_hashes(root)?;
            assert_eq!(hashes.app, Snapshot::app(root)?.hash());
            assert_eq!(hashes.next, Snapshot::next(root)?.hash());
            Ok(hashes)
        };
        let initial = check()?;
        fs::set_permissions(routes.join("001.tsx"), fs::Permissions::from_mode(0o755))?;
        let changed = check()?;
        assert_ne!(initial.next, changed.next);
        assert_ne!(initial.app, changed.app);
        File::create(routes.join("large.bin"))?.set_len(MAX_BYTES + 1)?;
        assert!(app_hashes(root).is_err());
        assert_eq!(changed.next, next_hash(root)?);
        Ok(())
    }

    #[test]
    #[ignore = "explicit synthetic timing sample"]
    fn measure_next_inputs() -> R<()> {
        use std::time::Instant;
        let project = tempfile::tempdir()?;
        let root = project.path();
        for folder in 0..55 {
            let dir = root.join(format!("module{folder}"));
            fs::create_dir(&dir)?;
            for item in 0..100 {
                fs::write(dir.join(format!("input{item}.ts")), [b' '; 4096])?;
            }
        }
        let mut hash_ms = vec![];
        let mut stamp_ms = vec![];
        let mut copy_ms = vec![];
        let mut drop_ms = vec![];
        for _ in 0..5 {
            let t = Instant::now();
            let _ = next_stamp(root)?;
            stamp_ms.push(t.elapsed().as_millis());
            let t = Instant::now();
            let hash = next_hash(root)?;
            hash_ms.push(t.elapsed().as_millis());
            let t = Instant::now();
            let snapshot = Snapshot::next(root)?;
            copy_ms.push(t.elapsed().as_millis());
            assert_eq!(snapshot.hash(), hash);
            let t = Instant::now();
            drop(snapshot);
            drop_ms.push(t.elapsed().as_millis());
        }
        eprintln!("5500 x 4096 bytes, ms: stamp {stamp_ms:?}, hash {hash_ms:?}, snapshot {copy_ms:?}, drop {drop_ms:?}");
        Ok(())
    }
}
