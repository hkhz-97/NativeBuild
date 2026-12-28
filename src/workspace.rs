//! Local snapshots for trusted projects. Filename exclusions do not detect
//! secrets embedded in source. Never use these copies as upload contexts.
use crate::R;
use sha2::{Digest, Sha256};
use std::collections::{BTreeSet, HashMap};
use std::ffi::{OsStr, OsString};
use std::fs::{self, File};
use std::io::{Read, Write};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use tempfile::TempDir;

#[cfg(target_os = "macos")]
mod bulk;
mod retained;
pub(crate) use retained::{ModuleSlot, TestWorkspace};

const MAX_ENTRIES: usize = 100_000;
const MAX_INDEX_MODULE: usize = 1024 * 1024;
const MAX_BYTES: u64 = 512 * 1024 * 1024;
const NEXT_PREFIX: &[u8] = b"nativebuild-next-v1\0";
const TEMP_PREFIX: &str = ".nativebuild-snapshot-";

#[cfg(any(target_os = "linux", target_os = "macos"))]
pub(crate) fn publish_new(src: &Path, dest: &Path) -> R<()> {
    use nix::libc;
    use std::{ffi::CString, os::unix::ffi::OsStrExt};
    let src = CString::new(src.as_os_str().as_bytes())?;
    let dest = CString::new(dest.as_os_str().as_bytes())?;
    // Both names remain live throughout this call. Never replace a concurrent output.
    #[cfg(target_os = "macos")]
    let status = unsafe { libc::renamex_np(src.as_ptr(), dest.as_ptr(), libc::RENAME_EXCL) };
    #[cfg(target_os = "linux")]
    let status = unsafe {
        libc::renameat2(
            libc::AT_FDCWD,
            src.as_ptr(),
            libc::AT_FDCWD,
            dest.as_ptr(),
            libc::RENAME_NOREPLACE,
        )
    };
    if status == -1 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(())
}

pub fn project_id(root: &Path) -> R<String> {
    Ok(canonical_project_id(&root.canonicalize()?))
}

pub(crate) fn canonical_project_id(path: &Path) -> String {
    format!("{:x}", Sha256::digest(path.as_os_str().as_bytes()))
}

pub(crate) fn build_name(root: &Path) -> R<String> {
    Ok(format!("{TEMP_PREFIX}{:.12}", project_id(root)?))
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

pub fn app_hash(root: &Path) -> R<String> {
    capture(root, Capture::Hash, Inputs::App)
}

// These digests come from a fresh approval pass. Nothing in this path consults
// the advisory background index, file timestamps or a watcher.
#[derive(Default)]
pub(crate) struct SessionInputs(Vec<(PathBuf, String)>);

impl SessionInputs {
    pub(crate) const MAX_REQUEST_BYTES: usize = 256 * 1024;

    pub fn review(root: &Path) -> R<(String, Self)> {
        let mut files = Self::default();
        let hash = capture(root, Capture::Session(&mut files), Inputs::App)?;
        Ok((hash, files))
    }

    // Skip digest storage only when the complete list cannot fit. Each
    // ["path","digest"] adds 64 hex digits and eight framing bytes including
    // the comma (or final list bracket). The host checks the exact JSON size.
    fn eligible<'a>(root: &Path, mut paths: impl ExactSizeIterator<Item = &'a Path>) -> bool {
        const OVERHEAD: usize = 64 + 8;
        if root.to_str().is_none() || paths.len() > Self::MAX_REQUEST_BYTES / OVERHEAD {
            return false;
        }
        let remaining = Self::MAX_REQUEST_BYTES - paths.len() * OVERHEAD;
        paths
            .try_fold(remaining, |left, path| {
                let name = source_relative(root, path).ok()?.to_str()?;
                left.checked_sub(name.len())
            })
            .is_some()
    }

    pub(crate) fn relative_to(&self, root: &Path) -> R<Vec<(&Path, &str)>> {
        self.0
            .iter()
            .map(|(path, digest)| Ok((source_relative(root, path)?, digest.as_str())))
            .collect()
    }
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
    // Compare every private entry, including names omitted on checkout capture.
    Retained,
}

// Only newly read, small inputs expose their contents to the import parser.
type Visitor<'a> = dyn FnMut(&Path, u32, [u8; 32], Option<&[u8]>) -> R<()> + 'a;

// Advisory only. Neither inspection nor execution has access to these digests.
#[derive(Default)]
pub(crate) struct AppIndex {
    entries: HashMap<OsString, (Metadata, [u8; 32])>,
    pub(crate) files_read: usize,
    pub(crate) bytes_read: u64,
}

impl AppIndex {
    pub(crate) fn visit(
        &mut self,
        root: &Path,
        dirty: Option<&BTreeSet<PathBuf>>,
        visitor: &mut Visitor<'_>,
    ) -> R<String> {
        let mut next = Self::default();
        let result = capture(
            root,
            Capture::Index {
                previous: self,
                next: &mut next,
                dirty,
                visitor,
            },
            Inputs::App,
        );
        // A failed pass consumed its event hints. Require fresh bytes on recovery.
        *self = if result.is_ok() {
            next
        } else {
            Self::default()
        };
        result
    }

    fn reusable(
        &self,
        path: &Path,
        meta: &Metadata,
        dirty: &BTreeSet<PathBuf>,
    ) -> Option<[u8; 32]> {
        let (old, digest) = self.entries.get(path.as_os_str())?;
        // Avoid trusting a whole-second change time on coarse filesystems.
        if old != meta || meta.ctime.1 == 0 {
            return None;
        }
        // A single save needs one component-aware prefix check per file.
        let invalidated = if dirty.len() <= 1 {
            dirty.first().is_some_and(|p| path.starts_with(p))
        } else {
            path.ancestors().any(|p| dirty.contains(p))
        };
        (!invalidated).then_some(*digest)
    }
}

// Index and session entries append directory names to the canonical root.
// Check the exact bytes and separator instead of reparsing every root component.
fn source_relative<'a>(
    root: &Path,
    path: &'a Path,
) -> Result<&'a Path, std::path::StripPrefixError> {
    if let Some(name) = path
        .as_os_str()
        .as_bytes()
        .strip_prefix(root.as_os_str().as_bytes())
        .and_then(|suffix| suffix.strip_prefix(b"/"))
    {
        return Ok(Path::new(OsStr::from_bytes(name)));
    }
    path.strip_prefix(root)
}

#[derive(Default)]
struct SessionFiles {
    files: HashMap<OsString, (Metadata, std::sync::OnceLock<File>)>,
}

impl SessionFiles {
    fn budget<T>(limit: usize, mut open: impl Iterator<Item = std::io::Result<T>>) -> usize {
        let Ok(used) = open.try_fold(0, |count, entry| entry.map(|_| count + 1)) else {
            return 0;
        };
        let available = limit.saturating_sub(used);
        if available < 256 {
            0
        } else {
            (available / 4).min(2048)
        }
    }

    fn reserve(&mut self, files: &[Source]) {
        if !cfg!(target_os = "macos") || files.len() < 64 {
            return;
        }
        // SAFETY: _SC_OPEN_MAX is a valid sysconf selector with no pointers.
        let limit = unsafe { nix::libc::sysconf(nix::libc::_SC_OPEN_MAX) };
        let Ok(open) = fs::read_dir("/dev/fd") else {
            return;
        };
        let budget = Self::budget(limit.max(0) as usize, open);
        self.files.extend(
            files
                .iter()
                .filter(|f| f.meta.len <= 1024 * 1024)
                .take(budget)
                .map(|file| {
                    (
                        file.path.as_os_str().to_owned(),
                        (file.meta, std::sync::OnceLock::new()),
                    )
                }),
        );
    }

    fn slot(&self, file: &Source) -> Option<&std::sync::OnceLock<File>> {
        let (meta, slot) = self.files.get(file.path.as_os_str())?;
        (meta == &file.meta).then_some(slot)
    }
}

enum Capture<'a> {
    Index {
        previous: &'a AppIndex,
        next: &'a mut AppIndex,
        dirty: Option<&'a BTreeSet<PathBuf>>,
        visitor: &'a mut Visitor<'a>,
    },
    Stamp,
    Hash,
    Inspect(&'a mut Sha256),
    Session(&'a mut SessionInputs),
    LiveTest(&'a Path, Option<&'a mut SessionFiles>),
    Recheck(&'a SessionFiles),
    Copy(&'a Path, &'a mut Cleanup, Option<&'a mut SessionFiles>),
}

type Prune = (PathBuf, Vec<OsString>);

#[derive(Default)]
struct Cleanup {
    workflow: Option<Prune>,
    #[cfg(target_os = "macos")]
    sources: Vec<Prune>,
}

pub struct Snapshot {
    readers: Option<SessionFiles>,
    prune: Cleanup,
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

    pub fn preflight(root: &Path) -> R<Self> {
        Self::copy_into(
            root,
            Inputs::App,
            Self::private_dir()?,
            Some(SessionFiles::default()),
        )
    }

    pub fn verification(root: &Path, session: bool) -> R<Self> {
        // Keep a full copy for the compiler cache key and published assets.
        // As in preflight, readers belong to this request's snapshot.
        if cfg!(target_os = "macos") && session {
            Self::preflight(root)
        } else {
            Self::app(root)
        }
    }

    pub fn live_test(root: &Path, session: bool) -> R<Self> {
        let dir = Self::private_dir()?;
        let mut readers = session.then(SessionFiles::default);
        let hash = capture(
            root,
            Capture::LiveTest(dir.path(), readers.as_mut()),
            Inputs::App,
        )?;
        Ok(Self {
            dir,
            hash,
            readers: readers.filter(|set| !set.files.is_empty()),
            prune: Cleanup::default(),
        })
    }

    pub(crate) fn matches_app(&self, root: &Path) -> R<bool> {
        let current = match &self.readers {
            Some(readers) => capture(root, Capture::Recheck(readers), Inputs::App)?,
            None => app_hash(root)?,
        };
        Ok(current == self.hash)
    }

    pub fn build(root: &Path) -> R<Self> {
        // A stable path helps Turbopack. Keep TMPDIR short for Unix socket names.
        let name = build_name(root)?;
        match tempfile::Builder::new()
            .prefix(&name)
            .rand_bytes(0)
            .permissions(fs::Permissions::from_mode(0o700))
            .tempdir()
        {
            Ok(dir) => Self::copy_into(root, Inputs::App, dir, None),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => Self::app(root),
            Err(e) => Err(e.into()),
        }
    }

    fn with_inputs(root: &Path, inputs: Inputs) -> R<Self> {
        Self::copy_into(root, inputs, Self::private_dir()?, None)
    }

    fn private_dir() -> std::io::Result<TempDir> {
        tempfile::Builder::new()
            .prefix(TEMP_PREFIX)
            .permissions(fs::Permissions::from_mode(0o700))
            .tempdir()
    }

    fn copy_into(
        root: &Path,
        inputs: Inputs,
        dir: TempDir,
        mut readers: Option<SessionFiles>,
    ) -> R<Self> {
        let mut prune = Cleanup::default();
        let hash = capture(
            root,
            Capture::Copy(dir.path(), &mut prune, readers.as_mut()),
            inputs,
        )?;
        Ok(Self {
            dir,
            hash,
            prune,
            readers: readers.filter(|set| !set.files.is_empty()),
        })
    }

    pub fn path(&self) -> &Path {
        self.dir.path()
    }

    pub fn hash(&self) -> &str {
        &self.hash
    }

    pub fn cleanup(self) {
        if self.prune.workflow.is_some() {
            return self.cleanup_workflow();
        }
        cleanup_application(self.dir, self.prune);
    }

    pub fn cleanup_workflow(mut self) {
        if let Some(_prune) = self.prune.workflow.take() {
            #[cfg(target_os = "macos")]
            if let Ok(groups) = split_workflow(self.path(), _prune) {
                remove_groups(self.dir, groups);
            }
        }
    }
}

fn cleanup_application(_dir: TempDir, _prune: Cleanup) {
    #[cfg(target_os = "macos")]
    if let Ok(groups) = split_modules(_dir.path(), 8192, &_prune.sources) {
        remove_groups(_dir, groups);
    }
}

#[cfg(target_os = "macos")]
fn remove_groups(root: TempDir, groups: Vec<TempDir>) {
    std::thread::scope(|scope| {
        for dir in groups {
            // A failed spawn drops its TempDir inline.
            let _ = std::thread::Builder::new().spawn_scoped(scope, move || drop(dir));
        }
        drop(root);
    });
}

// Four workers shortened cleanup on both measured installs. The minimum
// subtree width is independent of this count.
#[cfg(target_os = "macos")]
const MODULE_GROUPS: usize = 4;

// Siblings are contiguous in the creation log. Give a helper every other
// directory in the widest group. Leave the rest for the calling thread.
fn workflow_prune(dest: &Path, dirs: &[(PathBuf, u32)]) -> Option<Prune> {
    let children = dirs
        .chunk_by(|a, b| a.0.parent() == b.0.parent())
        .filter(|dirs| dirs.len() >= 8)
        .max_by_key(|dirs| dirs.len())?;
    let relative = children[0].0.parent()?.strip_prefix(dest).ok()?.to_owned();
    let names = children
        .iter()
        .step_by(2)
        .take(128)
        .map(|(dir, _)| dir.file_name().unwrap().to_owned())
        .collect();
    Some((relative, names))
}

// On large trees the main thread can outlive every dependency worker.
// Sibling names are contiguous in the creation log. Redistribute only
// second-level directories so no group can contain another group.
#[cfg(target_os = "macos")]
fn application_groups(dest: &Path, dirs: &[(PathBuf, u32)]) -> Vec<Prune> {
    let mut groups = Vec::new();
    let mut remaining = 128;
    for siblings in dirs.chunk_by(|a, b| a.0.parent() == b.0.parent()) {
        if remaining == 0 {
            break;
        }
        let parent = siblings[0].0.parent().unwrap();
        if parent.parent() != Some(dest) {
            continue;
        }
        let names: Vec<_> = siblings
            .iter()
            .take(remaining)
            .map(|(dir, _)| dir.file_name().unwrap().to_owned())
            .collect();
        remaining -= names.len();
        groups.push((PathBuf::from(parent.file_name().unwrap()), names));
    }
    groups
}

#[cfg(target_os = "macos")]
fn directory(path: &Path) -> std::io::Result<File> {
    use nix::libc;
    File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW_ANY | libc::O_DIRECTORY)
        .open(path)
}

#[cfg(target_os = "macos")]
fn split_workflow(snapshot: &Path, (relative, names): Prune) -> std::io::Result<Vec<TempDir>> {
    let parent = snapshot.parent().unwrap().canonicalize()?;
    let source = directory(&parent.join(snapshot.file_name().unwrap()).join(relative))?;
    split_groups(&parent, vec![(source, names)], 1)
}

#[cfg(target_os = "macos")]
fn split_modules(snapshot: &Path, limit: usize, extra: &[Prune]) -> std::io::Result<Vec<TempDir>> {
    use std::io;

    // Only the allocator's parent may contain aliases (e.g. /var on macOS).
    let parent = snapshot.parent().unwrap().canonicalize()?;
    let snapshot = parent.join(snapshot.file_name().unwrap());
    let modules = snapshot.join("node_modules");
    // A small install can still contain thousands of files under Next.
    // Move children before their parents, sharing one budget and worker pool.
    let mut sources = Vec::new();
    let mut remaining = limit;
    for path in [
        modules.join("next/dist/esm"),
        modules.join("next/dist"),
        snapshot.join(".next/standalone/node_modules/next/dist"),
        modules.clone(),
    ] {
        // Once Next needs workers, spread smaller package lists across them too.
        let threshold = if path == modules && sources.is_empty() {
            64
        } else {
            8
        };
        if remaining < threshold {
            continue;
        }
        let source = match directory(&path) {
            Err(e) if path != modules && e.kind() == io::ErrorKind::NotFound => continue,
            other => other?,
        };
        let names = fs::read_dir(path)?
            .take(remaining)
            .map(|entry| Ok(entry?.file_name()))
            .collect::<io::Result<Vec<_>>>()?;
        if names.len() >= threshold {
            remaining -= names.len();
            sources.push((source, names));
        }
    }
    // Reuse the same workers and budget. A test may have removed or replaced
    // a source directory. Open only the recorded parent without following links.
    if !sources.is_empty() {
        for (relative, children) in extra {
            if remaining == 0 {
                break;
            }
            if let Ok(source) = directory(&snapshot.join(relative)) {
                let count = remaining.min(children.len());
                remaining -= count;
                sources.push((source, children[..count].to_vec()));
            }
        }
    }
    split_groups(&parent, sources, MODULE_GROUPS)
}

#[cfg(target_os = "macos")]
fn split_groups(
    parent: &Path,
    sources: Vec<(File, Vec<OsString>)>,
    group_count: usize,
) -> std::io::Result<Vec<TempDir>> {
    use nix::libc;
    use std::{ffi::CString, io, os::fd::AsRawFd};

    if sources.is_empty() {
        return Ok(Vec::new());
    }

    let groups = (0..group_count)
        .map(|_| {
            let dir = tempfile::Builder::new()
                .prefix(TEMP_PREFIX)
                .permissions(fs::Permissions::from_mode(0o700))
                .tempdir_in(parent)?;
            let fd = directory(dir.path())?;
            Ok((dir, fd))
        })
        .collect::<io::Result<Vec<_>>>()?;
    let mut moved = 0;
    for (source, names) in sources {
        for name in names {
            let name = CString::new(name.as_bytes())?;
            let dst = &groups[moved % groups.len()].1;
            // The same package name can occur at every level.
            let target = CString::new(moved.to_string())?;
            // Both parents are pinned descriptors. A direct child name cannot
            // contain slashes, and rename never follows a final symlink.
            if unsafe {
                libc::renameatx_np(
                    source.as_raw_fd(),
                    name.as_ptr(),
                    dst.as_raw_fd(),
                    target.as_ptr(),
                    libc::RENAME_EXCL,
                )
            } != 0
            {
                return Err(io::Error::last_os_error());
            }
            moved += 1;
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

pub(crate) fn excluded_source(lower: &str) -> bool {
    excluded(lower)
        || NEXT_SKIP.contains(&lower)
        || lower.starts_with(".credentials.")
        || lower.starts_with(".secrets.")
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Kind {
    Directory,
    File,
    Other,
}

impl From<fs::FileType> for Kind {
    fn from(kind: fs::FileType) -> Self {
        if kind.is_dir() {
            Self::Directory
        } else if kind.is_file() {
            Self::File
        } else {
            Self::Other
        }
    }
}

fn included(name: &OsStr, kind: Kind, parent: &Path, inputs: Inputs) -> Option<bool> {
    let lower = name.to_string_lossy().to_ascii_lowercase();
    let shared = next_input(&lower, kind, !parent.as_os_str().is_empty());
    (shared
        || (inputs == Inputs::App
            && kind == Kind::File
            && app_only_input(&lower, &parent.join(name))))
    .then_some(shared)
}

pub(crate) fn next_directory(lower: &str, nested: bool) -> bool {
    next_input(lower, Kind::Directory, nested)
}

fn next_input(name: &str, kind: Kind, nested: bool) -> bool {
    if !nested && name == "next-env.d.ts" {
        // Require fresh output from typegen even when the checkout has a stale copy.
        return false;
    }
    // Generated directory names can also be legitimate routes or modules.
    if nested
        && kind == Kind::Directory
        && matches!(
            name,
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
        return true;
    }
    // Only the local Next profile can use this module. The shared exclusion
    // policy used for Docker contexts and ordinary tasks remains stricter.
    if nested && kind != Kind::Directory && name == "credentials.ts" {
        return true;
    }
    if excluded_source(name) {
        return false;
    }
    // Visit directories and let the metadata check reject links and devices.
    kind != Kind::File
        || matches!(
            name,
            ".node-version" | ".nvmrc" | ".browserslistrc" | "yarn.lock" | "bun.lock" | "bun.lockb"
        )
        || name
            .rsplit_once('.')
            .is_some_and(|(_, ext)| NEXT_EXTENSIONS.contains(&ext))
}

// Tests can read docs and repository policies. Keep large reference media out
// of the snapshot while including assets imported by the application.
fn app_only_input(name: &str, relative: &Path) -> bool {
    if excluded_source(name) || relative == Path::new("next-env.d.ts") {
        return false;
    }
    // Vitest can discover .test.mtsx and similar names outside test roots.
    // Bind these candidates to the same application proof as ordinary tests.
    crate::node::app_vitest::test_file(name, true)
        || matches!(name, "dockerfile" | ".gitignore" | ".dockerignore")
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
        .any(|dir| relative.starts_with(dir))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Metadata {
    kind: Kind,
    mode: u32,
    links: u64,
    dev: u64,
    ino: u64,
    len: u64,
    mtime: (i64, i64),
    ctime: (i64, i64),
}

impl From<fs::Metadata> for Metadata {
    fn from(meta: fs::Metadata) -> Self {
        Self {
            kind: meta.file_type().into(),
            mode: meta.mode() & 0o777,
            links: meta.nlink(),
            dev: meta.dev(),
            ino: meta.ino(),
            len: meta.len(),
            mtime: (meta.mtime(), meta.mtime_nsec()),
            ctime: (meta.ctime(), meta.ctime_nsec()),
        }
    }
}

const DIRECTORY_BATCH: usize = 4096;

type PathEntry = (PathBuf, bool);

struct Directory {
    nofollow: bool,
    paths: Vec<PathEntry>,
    metadata: Vec<Option<std::io::Result<Metadata>>>,
}

// Every path has the same parent and one normal final component. Raw Unix
// bytes give the same order without parsing components on each comparison.
fn sibling_order((a, left): &PathEntry, (b, right): &PathEntry) -> std::cmp::Ordering {
    (a.as_os_str(), left).cmp(&(b.as_os_str(), right))
}

fn entries(dir: &Path, root: &Path, inputs: Inputs, limit: usize) -> R<Directory> {
    let parent = dir.strip_prefix(root)?;
    #[cfg(target_os = "macos")]
    if matches!(inputs, Inputs::App | Inputs::Retained) {
        if let Some(paths) = bulk::read(dir, parent, limit, inputs) {
            return Ok(paths);
        }
    }
    let mut paths = Vec::new();
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        let name = entry.file_name();
        let selection = match inputs {
            Inputs::Retained => {
                if entry.metadata()?.mode() & 0o7000 != 0 {
                    return Err("Unexpected mode on a retained input".into());
                }
                Some(true)
            }
            Inputs::Project => (!excluded(&name.to_string_lossy())).then_some(true),
            _ => included(&name, entry.file_type()?.into(), parent, inputs),
        };
        if let Some(shared) = selection {
            if paths.len() == limit {
                return Err("project exceeds snapshot entry limit".into());
            }
            paths.push((entry.path(), shared));
        }
    }
    paths.sort_unstable_by(sibling_order);
    let metadata = directory_metadata(&paths, inputs);
    Ok(Directory {
        paths,
        metadata,
        nofollow: false,
    })
}

// Fetch metadata for wide directories in up to four chunks. Keep errors in
// their sorted slots so earlier validation failures still take precedence.
fn directory_metadata(
    paths: &[PathEntry],
    inputs: Inputs,
) -> Vec<Option<std::io::Result<Metadata>>> {
    if !cfg!(target_os = "macos") || inputs == Inputs::Project || paths.len() < 128 {
        return Vec::new();
    }
    // Limit temporary storage even if a single directory hits MAX_ENTRIES.
    // Remaining entries use the same serial path as a failed spawn.
    let paths = &paths[..paths.len().min(DIRECTORY_BATCH)];
    let mut results = Vec::new();
    results.resize_with(paths.len(), || None);
    let width = paths.len().div_ceil(4);
    std::thread::scope(|scope| {
        let chunks = paths.chunks(width).zip(results.chunks_mut(width));
        for (index, (entries, slots)) in chunks.enumerate().rev() {
            let read = move || {
                for ((path, _), slot) in entries.iter().zip(slots) {
                    *slot = Some(path.symlink_metadata().map(Metadata::from));
                }
            };
            if index == 0 {
                read();
            } else {
                // A failed spawn leaves empty slots for the caller to read.
                let _ = std::thread::Builder::new().spawn_scoped(scope, read);
            }
        }
    });
    results
}

// Standalone tests run in the locked checkout. Their private plan needs only
// the Next inputs and the markers for migration and SQLite discovery.
fn live_test_input(path: &[u8], directory: bool) -> bool {
    let names: &[&str] = if directory {
        &["scripts", "migrations"]
    } else {
        &[
            "package.json",
            "package-lock.json",
            "tsconfig.json",
            "scripts/migrate.mjs",
            "web.mjs",
            ".node-version",
        ]
    };
    names
        .iter()
        .any(|name| path.eq_ignore_ascii_case(name.as_bytes()))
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
        Inputs::App | Inputs::Retained => hash.update(b"nativebuild-app-v1\0"),
        Inputs::Project => (),
    }
    let mut remaining = MAX_BYTES;
    let mut count = 0;
    let mut next_count = 0u64;
    let stamp = matches!(operation, Capture::Stamp);
    let raw_relative = matches!(
        operation,
        Capture::Index { .. }
            | Capture::Session(_)
            | Capture::LiveTest(_, Some(_))
            | Capture::Copy(_, _, Some(_))
            | Capture::Recheck(_)
    );
    let mut buffer = vec![0; 64 * 1024];
    let mut dir_modes = Vec::new();
    let mut pending = Vec::new();
    let mut writes = Vec::new();
    let mut dirs = vec![root.to_path_buf()];
    #[cfg(target_os = "macos")]
    let mut parents = Vec::new();
    while let Some(dir) = dirs.pop() {
        if inputs != Inputs::Project {
            let meta = dir.symlink_metadata()?;
            if !meta.is_dir() {
                return Err("Next input directory changed during snapshot".into());
            }
            #[cfg(target_os = "macos")]
            if matches!(operation, Capture::Recheck(_)) {
                parents.push((dir.clone(), Metadata::from(meta)));
            }
        }
        let Directory {
            paths,
            metadata,
            nofollow,
        } = entries(&dir, root, inputs, MAX_ENTRIES - count)?;
        if !nofollow && matches!(operation, Capture::Recheck(_)) {
            operation = Capture::Hash;
        }
        count += paths.len();
        let mut metadata = metadata.into_iter();
        for (path, shared) in paths {
            let relative = if raw_relative {
                source_relative(root, &path)?
            } else {
                path.strip_prefix(root)?
            };
            let bytes = relative.as_os_str().as_bytes();
            let meta = metadata
                .next()
                .flatten()
                .unwrap_or_else(|| path.symlink_metadata().map(Metadata::from))?;
            let mode = meta.mode;
            let output = match operation {
                Capture::Copy(dest, ..) => Some(dest.join(relative)),
                Capture::LiveTest(dest, _)
                    if live_test_input(bytes, meta.kind == Kind::Directory) =>
                {
                    Some(dest.join(relative))
                }
                _ => None,
            };
            let record = |hash: &mut Sha256| {
                hash.update((bytes.len() as u64).to_le_bytes());
                hash.update(bytes);
                hash.update([u8::from(meta.kind == Kind::Directory)]);
                hash.update(mode.to_le_bytes());
                if meta.kind != Kind::Directory && !stamp {
                    hash.update(meta.len.to_le_bytes());
                }
            };
            record(&mut hash);
            if let (true, Capture::Inspect(next)) = (shared, &mut operation) {
                record(next);
                next_count += 1;
            }
            if meta.kind == Kind::Directory {
                if let Some(output) = output {
                    fs::create_dir(&output)?;
                    dir_modes.push((output, mode));
                }
                dirs.push(path);
                continue;
            }
            if meta.kind != Kind::File || (inputs != Inputs::Project && meta.links != 1) {
                return Err(format!("unsupported snapshot entry: {}", relative.display()).into());
            }
            remaining = remaining
                .checked_sub(meta.len)
                .ok_or("project exceeds snapshot byte limit")?;
            if stamp {
                hash.update(meta.ino.to_le_bytes());
                hash.update(meta.len.to_le_bytes());
                hash.update(meta.mtime.0.to_le_bytes());
                hash.update(meta.mtime.1.to_le_bytes());
                hash.update(meta.ctime.0.to_le_bytes());
                hash.update(meta.ctime.1.to_le_bytes());
                continue;
            }
            let mut item = Source {
                path,
                meta,
                output,
                shared,
            };
            if inputs != Inputs::Project {
                pending.push(item);
            } else if let Some(path) = item.output.take_if(|_| count > 64 && item.meta.len <= 8192)
            {
                // Keep the original raw-byte digest in traversal order. Buffer
                // one complete file per read and parallelize only private writes.
                let mut bytes = vec![0; item.meta.len as usize];
                item.stream(&mut hash, &mut bytes, inputs)?;
                writes.push((path, mode, bytes));
                if writes.len() == 256 {
                    write_files(&writes)?;
                    writes.clear();
                }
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
    if let Capture::Copy(dest, prune, readers) = &mut operation {
        let checked_app = inputs == Inputs::App && readers.is_some();
        if cfg!(target_os = "macos")
            && ((inputs == Inputs::Project && count >= 512) || (checked_app && count >= 256))
        {
            prune.workflow = workflow_prune(dest, &dir_modes);
        }
        #[cfg(target_os = "macos")]
        if inputs == Inputs::App && !checked_app && dir_modes.len() >= 1024 {
            prune.sources = application_groups(dest, &dir_modes);
        }
    }
    if let Capture::Index {
        previous,
        next,
        dirty,
        visitor,
    } = operation
    {
        let parallel = cfg!(target_os = "macos") && pending.len() >= 16;
        next.entries.reserve(pending.len());
        let mut record =
            |path: &Path, meta: Metadata, digest: [u8; 32], bytes: Option<&[u8]>| -> R<()> {
                hash.update(digest);
                visitor(path, meta.mode, digest, bytes)?;
                next.entries
                    .insert(path.as_os_str().to_owned(), (meta, digest));
                Ok(())
            };
        let mut batch = Vec::new();
        let mut size = 0;
        for file in pending {
            let path = source_relative(root, &file.path)?;
            let cached = dirty.and_then(|paths| previous.reusable(path, &file.meta, paths));
            // Only startup and invalidated subtrees justify another reader.
            // Periodic reconciliation and file saves reuse the serial buffer.
            let batch_read = parallel
                && cached.is_none()
                && (previous.entries.is_empty()
                    || dirty
                        .is_some_and(|paths| path.ancestors().skip(1).any(|p| paths.contains(p))));
            if !batch.is_empty()
                && (!batch_read
                    || batch.len() == 1024
                    || size + file.index_bytes() > MAX_INDEX_MODULE)
            {
                read_index_batch(root, &mut batch, size, &mut buffer, &mut record)?;
                size = 0;
            }
            if let Some(digest) = cached {
                record(path, file.meta, digest, None)?;
            } else {
                next.files_read += 1;
                next.bytes_read += file.meta.len;
                if batch_read {
                    size += file.index_bytes();
                    batch.push(file);
                } else {
                    let len = file.meta.len as usize;
                    if file.index_bytes() > buffer.len() {
                        buffer.resize(file.index_bytes().next_power_of_two(), 0);
                    }
                    let digest = file.index_digest(&mut buffer)?;
                    record(path, file.meta, digest, buffer.get(..len))?;
                }
            }
        }
        if !batch.is_empty() {
            read_index_batch(root, &mut batch, size, &mut buffer, &mut record)?;
        }
    } else if !pending.is_empty() {
        if matches!(operation, Capture::Session(_))
            && !SessionInputs::eligible(root, pending.iter().map(|file| file.path.as_path()))
        {
            operation = Capture::Hash;
        }
        next_files(&mut hash, &pending, operation, inputs)?;
    }
    #[cfg(all(test, target_os = "macos"))]
    tests::swap_after_read()?;
    #[cfg(target_os = "macos")]
    for (path, expected) in parents {
        if Metadata::from(directory(&path)?.metadata()?) != expected {
            return Err("Application directory changed during recheck".into());
        }
    }
    write_files(&writes)?;
    for (path, mode) in dir_modes.into_iter().rev() {
        // Avoid dirtying each new inode a second time when the creation mode
        // already matches. Check the actual result, including special bits.
        if !cfg!(target_os = "macos")
            || inputs != Inputs::App
            || path.symlink_metadata()?.mode() & 0o7777 != mode
        {
            fs::set_permissions(path, fs::Permissions::from_mode(mode))?;
        }
    }
    Ok(format!("{:x}", hash.finalize()))
}

// Bound staged contents to 2 MiB. Join before setting directory permissions.
fn write_files(files: &[(PathBuf, u32, Vec<u8>)]) -> R<()> {
    let write = |chunk: &[(PathBuf, u32, Vec<u8>)]| -> std::io::Result<()> {
        for (path, mode, bytes) in chunk {
            let mut output = File::create_new(path)?;
            output.write_all(bytes)?;
            output.set_permissions(fs::Permissions::from_mode(*mode))?;
        }
        Ok(())
    };
    if files.len() < 64 {
        return write(files).map_err(Into::into);
    }
    std::thread::scope(|scope| {
        let mut jobs = Vec::new();
        let size = files.len().div_ceil(4);
        let (local, rest) = files.split_at(size);
        for chunk in rest.chunks(size) {
            match std::thread::Builder::new().spawn_scoped(scope, move || write(chunk)) {
                Ok(job) => jobs.push(job),
                Err(_) => write(chunk)?,
            }
        }
        write(local)?;
        for job in jobs {
            job.join().map_err(|_| "Snapshot writer failed")??;
        }
        Ok(())
    })
}

struct Source {
    path: PathBuf,
    meta: Metadata,
    output: Option<PathBuf>,
    shared: bool,
}

impl Source {
    fn index_bytes(&self) -> usize {
        let len = self.meta.len as usize;
        if len <= MAX_INDEX_MODULE {
            len
        } else {
            // Oversized modules are opaque. Stream only their digest.
            64 * 1024
        }
    }

    fn index_digest(&self, bytes: &mut [u8]) -> std::io::Result<[u8; 32]> {
        let mut content = Sha256::new();
        self.stream(&mut content, bytes, Inputs::App)?;
        Ok(content.finalize().into())
    }

    fn stream(
        &self,
        hash: &mut Sha256,
        buffer: &mut [u8],
        inputs: Inputs,
    ) -> std::io::Result<File> {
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
            if (self.meta.dev, self.meta.ino) != (opened.dev(), opened.ino()) {
                return Err(std::io::Error::other("input changed during snapshot"));
            }
            input
        };
        let mut file = self.output.as_ref().map(File::create_new).transpose()?;
        let mut left = self.meta.len;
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
            if self.meta != Metadata::from(input.metadata()?) {
                return Err(std::io::Error::other("Next source changed during snapshot"));
            }
        } else if input.read(&mut [0])? != 0 {
            return Err(std::io::Error::other("input grew during snapshot"));
        }
        if let Some(file) = file {
            if !cfg!(target_os = "macos")
                || inputs != Inputs::App
                || file.metadata()?.mode() & 0o7777 != self.meta.mode
            {
                file.set_permissions(fs::Permissions::from_mode(self.meta.mode))?;
            }
        }
        Ok(input)
    }

    fn reread(&self, file: &File, hash: &mut Sha256, buffer: &mut [u8]) -> std::io::Result<()> {
        use std::os::unix::fs::FileExt;
        let mut offset = 0;
        while offset < self.meta.len {
            let len = buffer.len().min((self.meta.len - offset) as usize);
            file.read_exact_at(&mut buffer[..len], offset)?;
            hash.update(&buffer[..len]);
            offset += len as u64;
        }
        if self.meta != Metadata::from(file.metadata()?) {
            return Err(std::io::Error::other("Next source changed during snapshot"));
        }
        Ok(())
    }
}

fn read_index_batch(
    root: &Path,
    files: &mut Vec<Source>,
    size: usize,
    buffer: &mut Vec<u8>,
    record: &mut impl FnMut(&Path, Metadata, [u8; 32], Option<&[u8]>) -> R<()>,
) -> R<()> {
    if size > buffer.len() {
        buffer.resize(size.next_power_of_two(), 0);
    }
    let mut remaining = buffer.as_mut_slice();
    let mut results = Vec::with_capacity(files.len());
    for file in files.drain(..) {
        let (bytes, rest) = remaining.split_at_mut(file.index_bytes());
        remaining = rest;
        results.push((file, bytes, [0; 32]));
    }
    fn read(jobs: &mut [(Source, &mut [u8], [u8; 32])]) -> std::io::Result<()> {
        for (file, bytes, digest) in jobs {
            *digest = file.index_digest(bytes)?;
        }
        Ok(())
    }
    let mut done = false;
    if results.len() >= 16 && (results.len() > 64 || size >= 512 * 1024) {
        std::thread::scope(|scope| -> R<()> {
            let split = results.len() / 2;
            let (left, right) = results.split_at_mut(split);
            if let Ok(job) = std::thread::Builder::new().spawn_scoped(scope, move || read(right)) {
                let local = read(left);
                job.join().map_err(|_| "Index reader failed")??;
                local?;
                done = true;
            }
            Ok(())
        })?;
    }
    if !done {
        read(&mut results)?;
    }
    for (file, bytes, digest) in results {
        let len = file.meta.len as usize;
        record(
            source_relative(root, &file.path)?,
            file.meta,
            digest,
            bytes.get(..len),
        )?;
    }
    Ok(())
}

fn app_hash_readers(sizes: impl ExactSizeIterator<Item = u64>) -> usize {
    let by_count = sizes.len().div_ceil(64);
    if by_count >= 6 {
        return 6;
    }

    // A file belongs to one reader. Cap its contribution so a single
    // large asset cannot recruit a whole pool for an otherwise tiny tree.
    const PER_READER: u64 = 256 * 1024;
    let bytes = sizes.map(|size| size.min(PER_READER)).sum::<u64>();
    by_count.max((bytes / PER_READER) as usize).min(6)
}

const SIZE_BUCKET: u64 = 128 * 1024;

fn macos_app_readers(files: &[Source], operation: &Capture<'_>) -> usize {
    // Opening many small files scales poorly beyond four concurrent readers.
    // Keep the existing pool for long reads and open-handle rechecks.
    if files.len() >= 1024
        && matches!(
            operation,
            Capture::Session(_) | Capture::LiveTest(_, Some(_))
        )
        && files.iter().all(|file| file.meta.len < SIZE_BUCKET)
    {
        return 4;
    }

    match operation {
        Capture::Copy(..) | Capture::LiveTest(..) => match files.len() {
            0..=7 => 1,
            8..=64 => 4,
            _ => 6,
        },
        Capture::Hash | Capture::Inspect(_) | Capture::Session(_) | Capture::Recheck(_) => {
            app_hash_readers(files.iter().map(|file| file.meta.len))
        }
        _ => files.len().div_ceil(64).min(6),
    }
}

// File contents follow the ordered metadata records as fixed-size hashes.
// Record in traversal order so scheduling and CPU count cannot affect approval.
fn next_files(
    hash: &mut Sha256,
    files: &[Source],
    operation: Capture<'_>,
    inputs: Inputs,
) -> R<()> {
    let workers = if cfg!(target_os = "macos") && matches!(inputs, Inputs::App | Inputs::Retained) {
        macos_app_readers(files, &operation)
    } else {
        files.len().div_ceil(64).min(6)
    };
    let (readers, mut stamps, mut inspected) = match operation {
        Capture::Session(inputs) => (None, Some(inputs), None),
        Capture::Inspect(hasher) => (None, None, Some(hasher)),
        Capture::LiveTest(_, Some(reads)) | Capture::Copy(_, _, Some(reads)) => {
            reads.reserve(files);
            (Some(&*reads), None, None)
        }
        Capture::Recheck(reads) => (Some(reads), None, None),
        _ => (None, None, None),
    };
    let read = |file: &Source, buffer: &mut [u8]| -> std::io::Result<[u8; 32]> {
        let mut content = Sha256::new();
        let slot = readers.and_then(|reads| reads.slot(file));
        if let Some(input) = slot.and_then(|s| s.get()) {
            file.reread(input, &mut content, buffer)?;
        } else {
            let input = file.stream(&mut content, buffer, inputs)?;
            if let Some(s) = slot {
                let _ = s.set(input);
            }
        }
        Ok(content.finalize().into())
    };
    let mut record = |file: &Source, digest: [u8; 32]| {
        hash.update(digest);
        // Bound both the retained map and the control message on large trees.
        if let Some(session) = &mut stamps {
            session.0.push((
                file.path.clone(),
                format!("{:x}", sha2::digest::Output::<Sha256>::from(digest)),
            ));
        }
        if let (true, Some(next)) = (file.shared, &mut inspected) {
            next.update(digest);
        }
    };
    if workers <= 1 {
        let mut buffer = vec![0; 64 * 1024];
        for file in files {
            record(file, read(file, &mut buffer)?);
        }
        return Ok(());
    }

    // Start long reads early so other workers can drain the small files.
    // Keep each file paired with its original slot, even when reordered.
    let mut digests = vec![[0; 32]; files.len()];
    let mut jobs = files.iter().zip(&mut digests);
    let mut ordered = Vec::new();
    if files
        .iter()
        .skip(workers)
        .any(|file| file.meta.len >= SIZE_BUCKET)
    {
        ordered.extend(jobs.by_ref());
        ordered.sort_unstable_by_key(|(file, _)| std::cmp::Reverse(file.meta.len / SIZE_BUCKET));
    }
    let pending = std::sync::Mutex::new(ordered.into_iter().chain(jobs));
    let worker = || -> std::io::Result<()> {
        let mut buffer = vec![0; 64 * 1024];
        loop {
            let item = pending
                .lock()
                .map_err(|_| std::io::Error::other("Next snapshot worker failed"))?
                .next();
            let Some((file, digest)) = item else {
                return Ok(());
            };
            *digest = read(file, &mut buffer)?;
        }
    };
    std::thread::scope(|scope| -> R<()> {
        let mut jobs = Vec::new();
        for _ in 1..workers {
            match std::thread::Builder::new().spawn_scoped(scope, worker) {
                Ok(job) => jobs.push(job),
                Err(_) => break,
            }
        }
        worker()?;
        for job in jobs {
            job.join().map_err(|_| "Next snapshot worker failed")??;
        }
        Ok(())
    })?;
    for (file, digest) in files.iter().zip(digests) {
        record(file, digest);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use std::os::unix::net::UnixListener;

    #[test]
    fn session_file_budget_preserves_headroom_and_caps_retention() {
        let budget = |limit| SessionFiles::budget(limit, std::iter::once(Ok(())));
        assert_eq!(budget(0), 0);
        assert_eq!(budget(256), 0);
        assert_eq!(budget(257), 64);
        assert_eq!(budget(1025), 256);
        assert_eq!(budget(8193), 2048);
        assert_eq!(budget(16_385), 2048);
    }

    #[test]
    fn session_file_budget_rejects_an_incomplete_descriptor_count() {
        let open = [Ok(()), Err(std::io::Error::other("read failed")), Ok(())];
        assert_eq!(SessionFiles::budget(8192, open.into_iter()), 0);
    }

    #[test]
    fn session_inputs_match_fresh_app_hashes_and_file_bytes() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        let dir = root.join("src/sub dir");
        fs::create_dir_all(&dir)?;
        let file = dir.join("雪.mjs");
        let mut last = String::new();
        for bytes in ["export default 0", "export default 1"] {
            fs::write(&file, bytes)?;
            let (hash, inputs) = SessionInputs::review(&root)?;
            assert_eq!(hash, app_hash(&root)?);
            let snapshot = Snapshot::live_test(&root, true)?;
            assert_eq!(snapshot.hash(), hash);
            assert!(snapshot.matches_app(&root)?);
            assert_ne!(hash, last);
            assert_eq!(
                inputs.0,
                [(file.clone(), format!("{:x}", Sha256::digest(bytes)))]
            );
            let relative = inputs.relative_to(&root)?;
            assert_eq!(root.join(relative[0].0), file);
            assert_eq!(relative[0].1, inputs.0[0].1);
            assert!(inputs.relative_to(&root.join("elsewhere")).is_err());
            last = hash;
        }
        Ok(())
    }

    #[test]
    fn session_inputs_never_publish_an_incomplete_file_list() {
        let root = Path::new("/project");
        let path = root.join("visible.js");
        let bad = root.join(OsStr::from_bytes(b"bad-\xff.js"));
        assert!(!SessionInputs::eligible(
            root,
            [path.as_path(), &bad].into_iter()
        ));
        let fits =
            |name: &Path, count| SessionInputs::eligible(root, std::iter::repeat_n(name, count));
        assert!(fits(&path, 2049));
        assert!(!fits(&path, 4096));
        assert!(!fits(&root.join("雪".repeat(20)), 2048));
    }

    #[test]
    fn index_preserves_order_contents_and_limits_across_read_batches() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        fs::create_dir(root.join("src"))?;
        let mut bytes = 0;
        for i in 0..140 {
            let len = match i {
                2 => 0,
                64 => 1024 * 1024,
                65 => 1024 * 1024 + 1,
                66 => 1024 * 1024,
                _ => i + 1,
            };
            fs::write(root.join(format!("src/{i:03}.ts")), vec![i as u8; len])?;
            bytes += len as u64;
        }
        let mut cache = AppIndex::default();
        let expected = app_hash(root)?;
        let dirty = BTreeSet::from([PathBuf::from("src/000.ts"), PathBuf::from("src/067.ts")]);
        let subtree = BTreeSet::from([PathBuf::from("src")]);
        for hints in [None, Some(&dirty), Some(&subtree), None] {
            let all = hints != Some(&dirty);
            let mut visits = 0;
            let hash = cache.visit(root, hints, &mut |path, _, digest, contents| {
                assert_eq!(path, Path::new(&format!("src/{visits:03}.ts")));
                let source = root.join(path);
                let data = fs::read(&source)?;
                assert_eq!(digest, <[u8; 32]>::from(Sha256::digest(&data)));
                let read = all || dirty.contains(path) || source.metadata()?.ctime_nsec() == 0;
                assert_eq!(
                    contents,
                    (read && data.len() <= 1024 * 1024).then_some(data.as_slice())
                );
                visits += 1;
                Ok(())
            })?;
            assert_eq!(hash, expected);
            assert_eq!(visits, 140);
            if all {
                assert_eq!((cache.files_read, cache.bytes_read), (140, bytes));
            }
        }
        Ok(())
    }

    #[test]
    fn index_reuses_only_unhinted_files_and_reconciles_every_byte() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        fs::create_dir(root.join("src"))?;
        fs::write(root.join("src/a.ts"), b"one")?;
        fs::write(root.join("src/b.ts"), b"four")?;
        fs::write(root.join("main.ts"), b"main")?;
        let mut cache = AppIndex::default();
        let expected = app_hash(root)?;
        for (hint, forced) in [
            (None, vec!["main.ts", "src/a.ts", "src/b.ts"]),
            (Some("src/a.ts"), vec!["src/a.ts"]),
            (Some("src"), vec!["src/a.ts", "src/b.ts"]),
            (Some("src/./a.ts"), vec!["src/a.ts"]),
            (Some("src/a"), vec![]),
            (Some("sr"), vec![]),
            (Some("other"), vec![]),
            (None, vec!["main.ts", "src/a.ts", "src/b.ts"]),
        ] {
            let dirty = hint.map(|name| BTreeSet::from([PathBuf::from(name)]));
            let mut visits = 0;
            let mut reads = 0;
            let mut size = 0;
            let hash = cache.visit(root, dirty.as_ref(), &mut |path, _, _, bytes| {
                visits += 1;
                let file = root.join(path);
                let read =
                    forced.contains(&path.to_str().unwrap()) || file.metadata()?.ctime_nsec() == 0;
                assert_eq!(bytes.is_some(), read, "{path:?}");
                if let Some(bytes) = bytes {
                    assert_eq!(bytes, fs::read(file)?);
                    reads += 1;
                    size += bytes.len() as u64;
                }
                Ok(())
            })?;
            assert_eq!(hash, expected);
            assert_eq!(visits, 3);
            assert_eq!((cache.files_read, cache.bytes_read), (reads, size));
        }
        Ok(())
    }

    #[test]
    fn index_detects_missed_replacements_and_drops_invalid_generations() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let path = root.join("source.ts");
        fs::write(&path, "old")?;
        let stamp = path.metadata()?.modified()?;
        let mut cache = AppIndex::default();
        let dirty = BTreeSet::new();
        let scan = |cache: &mut AppIndex| cache.visit(root, Some(&dirty), &mut |_, _, _, _| Ok(()));
        let original = scan(&mut cache)?;
        let replacement = root.join("new");
        fs::write(&replacement, "new")?;
        File::open(&replacement)?.set_modified(stamp)?;
        fs::rename(replacement, &path)?;
        let changed = scan(&mut cache)?;
        assert_ne!(original, changed);
        assert_eq!(changed, app_hash(root)?);
        assert_eq!((cache.files_read, cache.bytes_read), (1, 3));

        let link = root.join("link.ts");
        fs::hard_link(&path, &link)?;
        assert!(scan(&mut cache).is_err());
        fs::remove_file(link)?;
        assert_eq!(scan(&mut cache)?, changed);
        assert!(cache
            .visit(root, None, &mut |_, _, _, _| Err("stop".into()))
            .is_err());
        assert_eq!(scan(&mut cache)?, changed);
        assert_eq!(cache.files_read, 1);
        fs::remove_file(path)?;
        assert_eq!(scan(&mut cache)?, app_hash(root)?);
        assert_eq!((cache.files_read, cache.bytes_read), (0, 0));
        Ok(())
    }

    #[test]
    fn sibling_order_matches_path_order_for_raw_names() {
        use std::ffi::OsStr;

        let parent = Path::new("./src/nested/");
        let mut paths = [
            (b"a\xff.ts".as_slice(), true),
            (b"a.ts", true),
            (b"a", false),
            (b".a", true),
            (b"a\xfe.ts", false),
            (b"a.ts", false),
        ]
        .into_iter()
        .map(|(name, shared)| (parent.join(OsStr::from_bytes(name)), shared))
        .collect::<Vec<_>>();
        let mut previous = paths.clone();
        previous.sort_unstable();
        paths.sort_unstable_by(sibling_order);
        assert_eq!(paths, previous);
    }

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
    fn preflight_cleanup_splits_at_256_entries_and_joins_before_returning() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        for i in 0..8 {
            fs::create_dir(root.join(i.to_string()))?;
        }
        for i in 0..247 {
            fs::write(root.join(format!("{}/{i}.ts", i % 8)), "keep")?;
        }
        let small = Snapshot::preflight(root)?;
        assert!(small.prune.workflow.is_none());
        small.cleanup();

        fs::write(root.join("7/247.ts"), "keep")?;
        assert!(Snapshot::app(root)?.prune.workflow.is_none());
        assert!(Snapshot::create(root)?.prune.workflow.is_none());
        let parent = tempfile::tempdir()?;
        let dir = tempfile::tempdir_in(parent.path())?;
        let copy = Snapshot::copy_into(root, Inputs::App, dir, Some(SessionFiles::default()))?;
        let (relative, names) = copy.prune.workflow.as_ref().unwrap();
        assert_eq!(relative, Path::new(""));
        assert_eq!(names.len(), 4);
        let approved = copy.hash().to_owned();
        copy.cleanup();
        assert_eq!(fs::read_dir(parent.path())?.count(), 0);
        assert_eq!(app_hash(root)?, approved);
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn workflow_cleanup_bounds_moves_and_joins_before_returning() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().join("packages/components");
        fs::create_dir_all(&root)?;
        for i in 0..8 {
            fs::create_dir(root.join(i.to_string()))?;
        }
        let tiny = Snapshot::create(project.path())?;
        assert!(tiny.prune.workflow.is_none());
        tiny.cleanup_workflow();

        for i in 0..257 {
            let child = root.join(i.to_string());
            fs::create_dir_all(&child)?;
            for name in ["a", "b", "c"] {
                fs::write(child.join(name), "keep")?;
            }
        }
        let parent = tempfile::tempdir()?;
        let dir = tempfile::tempdir_in(parent.path())?;
        let copy = Snapshot::copy_into(project.path(), Inputs::Project, dir, None)?;
        assert_eq!(copy.hash(), source_hash(project.path())?);
        let (relative, names) = copy.prune.workflow.as_ref().unwrap();
        assert_eq!(relative, Path::new("packages/components"));
        assert_eq!(names.len(), 128);
        let child = copy.path().join(relative).join(&names[0]);
        fs::remove_dir_all(&child)?;
        symlink(&root, &child)?;
        copy.cleanup_workflow();
        assert_eq!(fs::read_dir(parent.path())?.count(), 0);
        assert_eq!(fs::read(root.join("0/a"))?, b"keep");
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn workflow_cleanup_rejects_replaced_parent_and_falls_back_after_partial_moves() -> R<()> {
        let parent = tempfile::tempdir()?;
        let outside = parent.path().join("outside");
        fs::create_dir(&outside)?;
        fs::write(outside.join("first"), "keep")?;
        for replaced in [true, false] {
            let dir = tempfile::tempdir_in(parent.path())?;
            let src = dir.path().join("children");
            if replaced {
                symlink(&outside, &src)?;
            } else {
                fs::create_dir(&src)?;
                fs::write(src.join("first"), "remove")?;
            }
            let prune = ("children".into(), vec!["first".into(), "missing".into()]);
            assert!(split_workflow(dir.path(), prune).is_err());
            assert_eq!(src.join("first").exists(), replaced);
            dir.close()?;
            assert_eq!(fs::read_dir(parent.path())?.count(), 1);
            assert_eq!(fs::read(outside.join("first"))?, b"keep");
        }
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn application_groups_only_move_bounded_second_level_directories() -> R<()> {
        let parent = tempfile::tempdir()?;
        let snapshot = tempfile::tempdir_in(parent.path())?;
        let root = snapshot.path();
        let packages = root.join("packages");
        let modules = root.join("node_modules");
        fs::create_dir(&packages)?;
        fs::create_dir(&modules)?;
        let mut dirs = vec![(packages.clone(), 0o755)];
        for i in 0..132 {
            let path = packages.join(i.to_string());
            fs::create_dir(&path)?;
            dirs.push((path, 0o755));
        }
        let nested = packages.join("0/inside");
        fs::create_dir(&nested)?;
        dirs.push((nested, 0o755));
        let extra = application_groups(root, &dirs);
        assert_eq!(extra.len(), 1);
        assert_eq!(extra[0].0, Path::new("packages"));
        assert_eq!(extra[0].1.len(), 128);
        assert!(split_modules(root, 8192, &extra)?.is_empty());
        for i in 0..64 {
            fs::write(modules.join(i.to_string()), "remove")?;
        }
        let groups = split_modules(root, 70, &extra)?;
        assert_eq!(groups.len(), MODULE_GROUPS);
        assert_eq!(fs::read_dir(&packages)?.count(), 126);
        assert!(!packages.join("0").exists());
        drop(groups);
        snapshot.close()?;
        assert_eq!(fs::read_dir(parent.path())?.count(), 0);
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn application_cleanup_does_not_follow_replaced_source_roots_or_children() -> R<()> {
        let parent = tempfile::tempdir()?;
        let outside = tempfile::tempdir()?;
        fs::write(outside.path().join("keep"), "original")?;
        let dir = tempfile::tempdir_in(parent.path())?;
        let root = dir.path();
        fs::create_dir(root.join("node_modules"))?;
        for i in 0..64 {
            fs::write(root.join("node_modules").join(i.to_string()), "remove")?;
        }
        symlink(outside.path(), root.join("alias"))?;
        fs::create_dir(root.join("real"))?;
        symlink(outside.path(), root.join("real/child"))?;
        let sources = vec![
            ("alias".into(), vec!["keep".into()]),
            ("real".into(), vec!["child".into()]),
        ];
        Snapshot {
            readers: None,
            prune: Cleanup {
                workflow: None,
                sources,
            },
            dir,
            hash: String::new(),
        }
        .cleanup();
        assert_eq!(fs::read_dir(parent.path())?.count(), 0);
        assert_eq!(fs::read(outside.path().join("keep"))?, b"original");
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
            readers: None,
            dir: snapshot,
            prune: Cleanup::default(),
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
        assert!(split_modules(&path, 64, &[]).is_err());
        drop(snapshot);
        assert!(!path.exists());
        let alias = parent.path().join("alias");
        symlink(parent.path(), &alias)?;
        assert!(split_modules(&alias, 64, &[]).is_err());
        assert_eq!(fs::read_dir(source)?.count(), 64);
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn pruning_next_shares_groups_and_budget_across_duplicate_names() -> R<()> {
        // Each Next level has eight entries. The root includes Next itself.
        for (root_packages, limit, per_group, root_left) in
            [(0, 128, 4, 1), (63, 128, 20, 0), (63, 12, 2, 64)]
        {
            let snapshot = tempfile::tempdir()?;
            let modules = snapshot.path().join("node_modules");
            let dist = modules.join("next/dist");
            let esm = dist.join("esm");
            fs::create_dir_all(&esm)?;
            for (root, count) in [(&esm, 8), (&dist, 7), (&modules, root_packages)] {
                for i in 0..count {
                    fs::create_dir(root.join(i.to_string()))?;
                }
            }
            let groups = split_modules(snapshot.path(), limit, &[])?;
            assert_eq!(groups.len(), 4);
            for group in groups {
                assert_eq!(fs::read_dir(group.path())?.count(), per_group);
            }
            assert_eq!(fs::read_dir(&modules)?.count(), root_left);
            if limit == 12 {
                assert_eq!(fs::read_dir(&esm)?.count(), 0);
                assert_eq!(fs::read_dir(&dist)?.count(), 8);
            }
        }
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn pruning_shares_workers_with_standalone_next_and_smaller_installs() -> R<()> {
        let snapshot = tempfile::tempdir()?;
        let modules = snapshot.path().join("node_modules");
        fs::create_dir(&modules)?;
        for i in 0..7 {
            fs::create_dir(modules.join(i.to_string()))?;
        }
        let dist = modules.join("next/dist");
        fs::create_dir_all(&dist)?;
        assert!(split_modules(snapshot.path(), 64, &[])?.is_empty());
        let standalone = snapshot
            .path()
            .join(".next/standalone/node_modules/next/dist");
        fs::create_dir_all(&standalone)?;
        for i in 0..8 {
            fs::create_dir(dist.join(i.to_string()))?;
            fs::create_dir(standalone.join(i.to_string()))?;
        }
        let groups = split_modules(snapshot.path(), 24, &[])?;
        assert_eq!(groups.len(), 4);
        assert_eq!(fs::read_dir(&modules)?.count(), 0);
        assert_eq!(fs::read_dir(&standalone)?.count(), 0);
        for group in groups {
            assert_eq!(fs::read_dir(group.path())?.count(), 6);
        }
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn pruning_next_skips_tiny_trees_and_rejects_replaced_ancestors() -> R<()> {
        let snapshot = tempfile::tempdir()?;
        let modules = snapshot.path().join("node_modules");
        let esm = modules.join("next/dist/esm");
        fs::create_dir_all(&esm)?;
        for i in 0..7 {
            fs::write(esm.join(i.to_string()), "small")?;
        }
        assert!(split_modules(snapshot.path(), 64, &[])?.is_empty());
        for i in 0..7 {
            fs::remove_file(esm.join(i.to_string()))?;
        }
        let outside = tempfile::tempdir()?;
        for i in 0..8 {
            fs::write(outside.path().join(i.to_string()), "keep")?;
        }
        for name in ["next/dist/esm", "next/dist", "next"] {
            let path = modules.join(name);
            fs::remove_dir(&path)?;
            symlink(outside.path(), &path)?;
            assert!(split_modules(snapshot.path(), 64, &[]).is_err());
            fs::remove_file(path)?;
        }
        symlink(outside.path(), snapshot.path().join(".next"))?;
        assert!(split_modules(snapshot.path(), 64, &[]).is_err());
        assert_eq!(fs::read_dir(outside.path())?.count(), 8);
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn cleanup_joins_nested_next_groups_without_following_child_links() -> R<()> {
        let parent = tempfile::tempdir()?;
        let snapshot = tempfile::tempdir_in(parent.path())?;
        let dist = snapshot.path().join("node_modules/next/dist");
        fs::create_dir_all(&dist)?;
        let outside = parent.path().join("outside");
        fs::create_dir(&outside)?;
        fs::write(outside.join("keep"), "keep")?;
        for i in 0..8 {
            symlink(&outside, dist.join(i.to_string()))?;
        }
        Snapshot {
            readers: None,
            dir: snapshot,
            prune: Cleanup::default(),
            hash: String::new(),
        }
        .cleanup();
        assert_eq!(fs::read_dir(parent.path())?.count(), 1);
        assert_eq!(fs::read(outside.join("keep"))?, b"keep");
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
        split_modules(snapshot.path(), 64, &[])?;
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
    fn project_copy_preserves_approval_modes_and_bytes_across_batches() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        for i in 0..353 {
            let file = root.join(format!("file-{i}"));
            let len = [0, 17, 8192, 8193][i % 4];
            fs::write(&file, vec![i as u8; len])?;
            fs::set_permissions(
                &file,
                fs::Permissions::from_mode(if i % 2 == 0 { 0o700 } else { 0o640 }),
            )?;
        }
        let hash = source_hash(root)?;
        let copy = Snapshot::create(root)?;
        assert_eq!(copy.hash(), hash);
        assert_eq!(source_hash(copy.path())?, hash);
        let conflict = tempfile::tempdir()?;
        fs::write(conflict.path().join("file-102"), "original")?;
        assert!(capture(
            root,
            Capture::Copy(conflict.path(), &mut Cleanup::default(), None),
            Inputs::Project
        )
        .is_err());
        assert_eq!(fs::read(conflict.path().join("file-102"))?, b"original");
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
            capture(
                root,
                Capture::Copy(output.path(), &mut Cleanup::default(), None),
                Inputs::Project
            )?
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
    fn application_and_next_approvals_match_v1_sha256_vectors() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        for (name, contents, mode) in [
            ("README.md", "# Example\n", 0o644),
            ("index.ts", "export const answer = 42;\n", 0o640),
        ] {
            let path = root.join(name);
            fs::write(&path, contents)?;
            fs::set_permissions(path, fs::Permissions::from_mode(mode))?;
        }

        // Pin approvals across SHA-256 backends. Only the app includes README.md.
        let app = "ea67e16cdc1760c73c340eda4ecc005edd7ee9733c27cdcaafffdf12cd244922";
        let next = "b640b4bd3ec8e9e4939efa5240ff1fe59c3d3d657bd469a951c2fe8b087e04af";
        let inspected = app_hashes(root)?;
        assert_eq!(inspected.app, app);
        assert_eq!(inspected.next, next);
        assert_eq!(app_hash(root)?, app);
        assert_eq!(next_hash(root)?, next);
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
        assert_eq!(app_hash(root)?, edited.app);
        assert_eq!(edited.next, hashes.next);
        std::os::unix::fs::symlink("font.woff", root.join("public/other.woff"))?;
        assert!(Snapshot::app(root).is_err());
        assert!(app_hash(root).is_err());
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
        assert!(app_hash(root).is_err());
        fs::remove_file(&alias)?;
        symlink(root, sub.join("nested"))?;
        assert!(next_stamp(root).is_err());
        assert!(Snapshot::next(root).is_err());
        assert!(app_hash(root).is_err());
        Ok(())
    }

    #[test]
    fn wide_directory_rejects_the_first_link_in_path_order() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        for index in 0..128 {
            fs::write(root.join(format!("{index:03}.ts")), [index])?;
        }
        symlink("000.ts", root.join("z.ts"))?;
        symlink("000.ts", root.join("050-link.ts"))?;
        for result in [next_hash(root), app_hash(root)] {
            assert_eq!(
                result.unwrap_err().to_string(),
                "unsupported snapshot entry: 050-link.ts"
            );
        }
        Ok(())
    }

    #[test]
    fn app_hash_readers_count_only_independent_work() {
        let mut sizes = [4 * 1024; 60];
        sizes[0] = 8 * 1024 * 1024;
        assert_eq!(app_hash_readers(sizes.into_iter()), 1);
        sizes[1] = 256 * 1024;
        assert_eq!(app_hash_readers(sizes.into_iter()), 2);
        assert_eq!(app_hash_readers([64 * 1024; 12].into_iter()), 3);
        assert_eq!(app_hash_readers([1024 * 1024; 8].into_iter()), 6);
        assert_eq!(app_hash_readers([1; 64].into_iter()), 1);
        assert_eq!(app_hash_readers([1; 65].into_iter()), 2);
        assert_eq!(app_hash_readers([1; 321].into_iter()), 6);
    }

    #[test]
    fn macos_limits_only_session_review_and_snapshot_of_many_small_files() -> R<()> {
        let root = Path::new("/");
        let mut meta = Metadata::from(fs::metadata(root)?);
        meta.len = SIZE_BUCKET - 1;
        let mut files: Vec<_> = (0..1024)
            .map(|index| Source {
                path: root.join(format!("{index}.ts")),
                meta,
                output: None,
                shared: false,
            })
            .collect();
        let mut inputs = SessionInputs::default();
        let mut readers = SessionFiles::default();
        let review = Capture::Session(&mut inputs);
        let snapshot = Capture::LiveTest(root, Some(&mut readers));
        for operation in [&review, &snapshot] {
            assert_eq!(macos_app_readers(&files[..1023], operation), 6);
            assert_eq!(macos_app_readers(&files, operation), 4);
            files[0].meta.len = SIZE_BUCKET;
            assert_eq!(macos_app_readers(&files, operation), 6);
            files[0].meta.len = SIZE_BUCKET - 1;
        }
        assert_eq!(macos_app_readers(&files, &Capture::Hash), 6);
        let ordinary = Capture::LiveTest(root, None);
        assert_eq!(macos_app_readers(&files, &ordinary), 6);
        let mut held = SessionFiles::default();
        let mut prune = Cleanup::default();
        let preflight = Capture::Copy(root, &mut prune, Some(&mut held));
        assert_eq!(macos_app_readers(&files, &preflight), 6);
        let recheck = Capture::Recheck(&held);
        assert_eq!(macos_app_readers(&files, &recheck), 6);
        Ok(())
    }

    #[test]
    fn next_files_match_serial_digests_at_the_worker_boundary() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        let mut files = Vec::new();
        let mut expected = Sha256::new();
        let mut shared = Sha256::new();
        for index in 0..387u16 {
            let path = root.join(format!("{index:03}.ts"));
            let repeats = match index {
                16..=28 => 32769,
                64 => 65536,
                386 => 196609,
                _ => 1,
            };
            let bytes = index.to_le_bytes().repeat(repeats);
            fs::write(&path, &bytes)?;
            files.push(Source {
                meta: path.symlink_metadata()?.into(),
                path,
                output: None,
                shared: index % 2 == 0,
            });
            let digest = Sha256::digest(bytes);
            expected.update(digest);
            if index % 2 == 0 {
                shared.update(digest);
            }
            if matches!(files.len(), 23 | 24 | 64 | 65 | 387) {
                let mut app = Sha256::new();
                let mut next = Sha256::new();
                next_files(&mut app, &files, Capture::Inspect(&mut next), Inputs::App)?;
                assert_eq!(app.finalize(), expected.clone().finalize());
                assert_eq!(next.finalize(), shared.clone().finalize());
            }
            if matches!(files.len(), 64 | 65) {
                let mut check = Sha256::new();
                next_files(&mut check, &files, Capture::Hash, Inputs::Next)?;
                assert_eq!(check.finalize(), expected.clone().finalize());
            }
        }
        fs::write(&files[386].path, "changed")?;
        assert!(next_files(&mut Sha256::new(), &files, Capture::Hash, Inputs::Next).is_err());
        fs::remove_file(&files[64].path)?;
        assert!(next_files(
            &mut Sha256::new(),
            &files[..65],
            Capture::Hash,
            Inputs::Next
        )
        .is_err());
        fs::remove_file(&files[0].path)?;
        assert!(next_files(
            &mut Sha256::new(),
            &files[..64],
            Capture::Hash,
            Inputs::Next
        )
        .is_err());
        Ok(())
    }

    #[test]
    fn application_copy_preserves_file_and_directory_modes() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        for (i, (dir_mode, file_mode)) in [
            (0o700, 0o600),
            (0o755, 0o755),
            (0o750, 0o640),
            (0o711, 0o400),
        ]
        .into_iter()
        .enumerate()
        {
            let dir = root.join(format!("package-{i}"));
            fs::create_dir(&dir)?;
            fs::write(dir.join("tool.js"), "data")?;
            fs::set_permissions(dir.join("tool.js"), fs::Permissions::from_mode(file_mode))?;
            fs::set_permissions(dir, fs::Permissions::from_mode(dir_mode))?;
        }
        let copy = Snapshot::app(root)?;
        assert_eq!(copy.hash(), app_hash(root)?);
        assert_eq!(copy.hash(), app_hash(copy.path())?);
        Ok(())
    }

    #[test]
    fn app_copy_preserves_contents_with_large_trailing_inputs() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        for index in 0..65u8 {
            let len = match index {
                63 => 128 * 1024,
                64 => 512 * 1024 + 1,
                _ => 13,
            };
            fs::write(root.join(format!("{index:02}.ts")), vec![index; len])?;
        }
        let snapshot = Snapshot::app(&root)?;
        assert_eq!(snapshot.hash(), app_hash(&root)?);
        for entry in fs::read_dir(&root)? {
            let entry = entry?;
            assert_eq!(
                fs::read(entry.path())?,
                fs::read(snapshot.path().join(entry.file_name()))?
            );
        }
        Ok(())
    }

    #[test]
    fn live_test_stages_plan_inputs_and_hashes_the_whole_app() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let staged = [
            "package.json",
            "package-lock.json",
            "tsconfig.json",
            "scripts/migrate.mjs",
            "web.mjs",
            ".node-version",
        ];
        let unstaged = [
            "test/cart.test.mjs",
            "src/cart.mjs",
            "next.config.mjs",
            "scripts/dev.mjs",
            "scripts/nested/migrate.mjs",
            "migrations/example.sql",
        ];
        for name in staged.into_iter().chain(unstaged) {
            let path = root.join(name);
            fs::create_dir_all(path.parent().unwrap())?;
            fs::write(path, "old")?;
        }
        let live = Snapshot::live_test(root, false)?;
        let isolated = Snapshot::app(root)?;
        assert_eq!(live.path().metadata()?.mode() & 0o777, 0o700);
        assert_eq!(live.hash(), isolated.hash());
        assert_eq!(live.hash(), app_hashes(root)?.app);
        for name in staged {
            assert_eq!(fs::read(live.path().join(name))?, b"old");
        }
        assert!(live.path().join("migrations").is_dir());
        assert!(!live.path().join("scripts/nested").exists());
        for input in unstaged {
            assert!(!live.path().join(input).exists());
            assert_eq!(fs::read(isolated.path().join(input))?, b"old");
            fs::write(root.join(input), "new")?;
            assert_ne!(
                Snapshot::live_test(root, false)?.hash(),
                live.hash(),
                "{input}"
            );
            fs::write(root.join(input), "old")?;
        }
        fs::hard_link(root.join("scripts/dev.mjs"), root.join("src/alias.mjs"))?;
        assert!(Snapshot::live_test(root, false).is_err());
        Ok(())
    }

    // A held file remains readable across a parent rename. Force the race
    // after reading the approved bytes but before the last directory check.
    #[cfg(target_os = "macos")]
    thread_local! {
        static SWAP: std::cell::Cell<Option<PathBuf>> = const { std::cell::Cell::new(None) };
    }

    #[cfg(target_os = "macos")]
    pub(super) fn swap_after_read() -> R<()> {
        if let Some(dir) = SWAP.take() {
            fs::rename(&dir, dir.with_file_name("original"))?;
            fs::create_dir(&dir)?;
            fs::write(dir.join("file.js"), b"edited")?;
        }
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn session_rejects_parent_swap_after_reading_approved_bytes() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        let dir = root.join("src");
        fs::create_dir(&dir)?;
        let path = dir.join("file.js");
        fs::write(&path, b"before")?;
        // Exercise the held file even when the process has a low open-file limit.
        let file = File::open(&path)?;
        let mut readers = SessionFiles::default();
        readers.files.insert(
            path.as_os_str().to_owned(),
            (file.metadata()?.into(), file.into()),
        );
        let check = || capture(&root, Capture::Recheck(&readers), Inputs::App);
        assert_eq!(check()?, app_hash(&root)?);
        SWAP.set(Some(dir));
        let error = check().unwrap_err();
        assert_eq!(
            error.to_string(),
            "Application directory changed during recheck"
        );
        assert_eq!(fs::read(path)?, b"edited");
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn preflight_preserves_full_copy_and_rechecks_live_inputs() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        let dir = root.join("src");
        fs::create_dir(&dir)?;
        let path = dir.join("file1.js");
        fs::write(&path, b"before")?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o640))?;
        let small = Snapshot::preflight(&root)?;
        assert!(small.readers.is_none());
        assert!(small.matches_app(&root)?);
        for i in 2..=64 {
            fs::write(dir.join(format!("file{i}.js")), b"before")?;
        }
        let snapshot = Snapshot::preflight(&root)?;
        let ordinary = Snapshot::app(&root)?;
        assert_eq!(snapshot.hash(), ordinary.hash());
        assert_eq!(snapshot.hash(), app_hashes(&root)?.app);
        assert_eq!(app_hash(snapshot.path())?, app_hash(ordinary.path())?);
        let copy = snapshot.path().join("src/file1.js");
        assert_eq!(fs::metadata(&copy)?.mode() & 0o777, 0o640);
        if let Some(readers) = &snapshot.readers {
            assert_eq!(readers.files.len(), 64);
            assert!(readers.files.values().all(|(_, slot)| slot.get().is_some()));
        }
        for _ in 0..4 {
            assert!(snapshot.matches_app(&root)?);
        }
        check_live_edits(&root, &path, &snapshot)?;
        assert!(Snapshot::preflight(&root).is_err());
        assert_eq!(fs::read(&copy)?, b"before");
        snapshot.cleanup();
        assert!(!copy.exists());
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn verification_session_rechecks_sources_and_preserves_private_build_inputs() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        for dir in ["src", "public", "config", "a", "b", "c", "d", "e"] {
            fs::create_dir(root.join(dir))?;
        }
        for i in 1..=246 {
            fs::write(root.join(format!("src/file{i}.js")), b"before")?;
        }
        fs::write(root.join("config/base.jsonc"), b"{}")?;
        fs::write(root.join("public/asset.bin"), b"asset")?;

        let once = Snapshot::verification(&root, false)?;
        assert!(once.readers.is_none() && once.prune.workflow.is_none());
        let session = Snapshot::verification(&root, true)?;
        // The split cleanup also identifies the full preflight copy on low FD limits.
        assert!(session.prune.workflow.is_some());
        assert_eq!(session.hash(), once.hash());
        assert_eq!(app_hash(session.path())?, app_hash(once.path())?);
        if let Some(readers) = &session.readers {
            assert!(readers.files.values().all(|(_, slot)| slot.get().is_some()));
        }
        assert!(session.matches_app(&root)?);
        for path in ["config/base.jsonc", "public/asset.bin"] {
            let original = fs::read(root.join(path))?;
            fs::write(root.join(path), b"changed")?;
            assert!(!session.matches_app(&root)?);
            assert_eq!(fs::read(session.path().join(path))?, original);
            fs::write(root.join(path), original)?;
        }
        check_live_edits(&root, &root.join("src/file1.js"), &session)?;
        let copy = session.path().to_owned();
        session.cleanup();
        assert!(!copy.exists());
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn session_handles_never_replace_content_or_path_checks() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        let dir = root.join("src");
        fs::create_dir(&dir)?;
        for i in 0..70 {
            fs::write(dir.join(format!("file{i}.js")), b"before")?;
        }
        let path = dir.join("file1.js");
        let ordinary = Snapshot::live_test(&root, false)?;
        assert!(ordinary.readers.is_none());
        let snapshot = Snapshot::live_test(&root, true)?;
        assert_eq!(snapshot.hash(), ordinary.hash());
        assert!(snapshot.matches_app(&root)?);
        if let Some(readers) = &snapshot.readers {
            let mut input = readers.files[path.as_os_str()]
                .1
                .get()
                .expect("expected an open source");
            // Move the shared offset. A recheck still has to read from byte zero.
            use std::io::{Seek, SeekFrom};
            input.seek(SeekFrom::Start(2))?;
            assert!(snapshot.matches_app(&root)?);
            assert_eq!(input.stream_position()?, 2);
        }
        check_live_edits(&root, &path, &snapshot)
    }

    #[cfg(target_os = "macos")]
    fn check_live_edits(root: &Path, path: &Path, snapshot: &Snapshot) -> R<()> {
        let original = fs::metadata(path)?;
        fs::write(path, b"edited")?;
        File::options()
            .write(true)
            .open(path)?
            .set_modified(original.modified()?)?;
        assert!(!snapshot.matches_app(root)?);
        fs::write(path, b"before")?;
        assert!(snapshot.matches_app(root)?);
        let replacement = root.join("swap");
        fs::write(&replacement, b"edited")?;
        fs::set_permissions(&replacement, original.permissions())?;
        fs::rename(&replacement, path)?;
        assert!(!snapshot.matches_app(root)?);
        fs::remove_file(path)?;
        symlink("file2.js", path)?;
        assert!(snapshot.matches_app(root).is_err());
        Ok(())
    }

    #[test]
    fn live_test_inputs_match_complete_paths_and_entry_types() {
        for path in ["Scripts", "MIGRATIONS"] {
            assert!(live_test_input(path.as_bytes(), true));
            assert!(!live_test_input(path.as_bytes(), false));
        }
        for path in ["Package.JSON", "SCRIPTS/Migrate.MJS", ".NODE-version"] {
            assert!(live_test_input(path.as_bytes(), false));
            assert!(!live_test_input(path.as_bytes(), true));
        }
        assert!(!live_test_input(b"nested/package.json", false));
        assert!(!live_test_input(b"scripts/migrate.mjs.old", false));
    }

    #[test]
    fn live_test_reviews_public_assets_without_staging_them() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let asset = "public/assets/icon.bin";
        let path = root.join(asset);
        fs::create_dir_all(path.parent().unwrap())?;
        fs::write(&path, "old")?;
        let live = Snapshot::live_test(root, false)?;
        let isolated = Snapshot::app(root)?;
        assert!(!live.path().join("public").exists());
        assert_eq!(fs::read(isolated.path().join(asset))?, b"old");
        assert_eq!(live.hash(), isolated.hash());
        assert_eq!(live.hash(), app_hashes(root)?.app);

        fs::write(&path, "new")?;
        let edited = Snapshot::live_test(root, false)?;
        assert_ne!(edited.hash(), live.hash());
        assert_eq!(edited.hash(), app_hash(root)?);
        fs::hard_link(&path, root.join("public/alias.bin"))?;
        assert!(Snapshot::live_test(root, false).is_err());
        Ok(())
    }

    #[test]
    fn small_app_copies_match_read_only_hashes_across_worker_boundaries() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        for count in 1..=65 {
            fs::write(root.join(format!("{count:02}.ts")), [count])?;
            if matches!(count, 7 | 8 | 64 | 65) {
                let copy = Snapshot::app(root)?;
                assert_eq!(copy.hash(), app_hash(root)?);
                assert_eq!(copy.hash(), app_hash(copy.path())?);
            }
        }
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
            assert_eq!(hashes.app, app_hash(root)?);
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
        assert!(app_hash(root).is_err());
        assert_eq!(changed.next, next_hash(root)?);
        Ok(())
    }

    #[test]
    #[ignore = "explicit synthetic timing sample"]
    fn measure_checkout_rechecks() -> R<()> {
        use std::time::Instant;

        for assets in [0, 24] {
            let project = tempfile::tempdir()?;
            let root = project.path();
            for module in 0..70 {
                let dir = root.join(format!("src/module{module:02}"));
                fs::create_dir_all(&dir)?;
                for item in 0..20 {
                    fs::write(dir.join(format!("file{item:02}.ts")), [b' '; 4096])?;
                }
            }
            if assets > 0 {
                let dir = root.join("public");
                fs::create_dir(&dir)?;
                let bytes = vec![b'x'; 1024 * 1024];
                for item in 0..assets {
                    fs::write(dir.join(format!("asset{item:02}.bin")), &bytes)?;
                }
            }

            let mut previous = String::new();
            for round in 1..=7 {
                if round > 1 {
                    fs::write(root.join("src/module00/file00.ts"), [b'0' + round; 4096])?;
                }
                let expected = app_hashes(root)?.app;
                assert_ne!(previous, expected);
                let start = Instant::now();
                for _ in 0..7 {
                    assert_eq!(app_hash(root)?, expected);
                }
                let ms = start.elapsed().as_secs_f64() * 1000.0;
                eprintln!("assets={assets} round={round} checks=7 total_ms={ms:.3}");
                previous = expected;
            }
        }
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
