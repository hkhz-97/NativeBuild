//! Assemble standalone builds and private compiler caches in separate staging trees.
use crate::R;
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::fs::{self, DirBuilder, File};
use std::io::ErrorKind;
use std::os::fd::AsRawFd;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, PermissionsExt};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicUsize, Ordering};

#[cfg(target_os = "macos")]
mod node_cache;
#[cfg(target_os = "macos")]
use node_cache::versioned_cache;

pub struct Build {
    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    pub(super) compiler: Option<super::app_swc::Compiler>,
    work: PathBuf,
    state: PathBuf,
    mode: Mode,
    restored: bool,
}

enum Mode {
    Isolated {
        key: String,
    },
    InPlace {
        checkout: File,
        public: PathBuf,
        public_digest: Option<String>,
        previous: HashSet<Stamp>,
        test_only: bool,
    },
}

// Next can be configured to emit the same build ID on every invocation.
// Check file identity and change time, not the contents of the ID.
#[derive(PartialEq, Eq, Hash)]
struct Stamp(u64, u64, i64, i64);

fn stamp(m: &fs::Metadata) -> Stamp {
    Stamp(m.dev(), m.ino(), m.ctime(), m.ctime_nsec())
}

fn stale_output(path: &Path) -> String {
    format!("Stale Next.js output: {}", path.display())
}

fn dir(path: &Path) -> R<()> {
    if !path.symlink_metadata()?.is_dir() {
        return Err(format!("Expected a directory without links: {}", path.display()).into());
    }
    Ok(())
}

fn private(path: &Path) -> R<()> {
    DirBuilder::new().recursive(true).mode(0o700).create(path)?;
    dir(path)?;
    if path.symlink_metadata()?.mode() & 0o022 != 0 {
        return Err("Expected a trusted NativeBuild state directory".into());
    }
    Ok(())
}

fn present(path: &Path) -> R<bool> {
    match path.symlink_metadata() {
        Ok(_) => Ok(true),
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e.into()),
    }
}

fn public_digest(path: &Path) -> R<Option<String>> {
    if present(path)? {
        return super::tree_hash::digest(path, &|| Ok(false)).map(Some);
    }
    Ok(None)
}

fn env_file(name: &[u8]) -> bool {
    name.len() >= 4
        && name[..4].eq_ignore_ascii_case(b".env")
        && matches!(name.get(4), None | Some(b'.'))
}

fn regular(path: &Path) -> R<u64> {
    Ok(regular_metadata(path)?.len())
}

fn regular_metadata(path: &Path) -> R<fs::Metadata> {
    check_regular(path.symlink_metadata()?, || path.to_owned())
}

fn check_regular(m: fs::Metadata, path: impl FnOnce() -> PathBuf) -> R<fs::Metadata> {
    if !m.is_file() || m.nlink() != 1 {
        return Err(format!(
            "Expected a regular file without links: {}",
            path().display()
        )
        .into());
    }
    Ok(m)
}

// Next aliases external packages by hash. Never dereference a link while exporting.
fn package_link(root: &Path, path: &Path) -> R<PathBuf> {
    let target = fs::read_link(path)?;
    let package = target
        .to_str()
        .and_then(|s| s.strip_prefix("../../node_modules/"))
        .ok_or("Unexpected Next package link target")?;
    let alias = path
        .file_name()
        .and_then(|s| s.to_str())
        .and_then(|s| s.rsplit_once('-'));
    if !matches!(alias, Some((name, hash)) if !name.is_empty() && hash.len() == 16 && hash.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        return Err("Unexpected Next package alias".into());
    }
    let valid = |s: &str| {
        !s.is_empty()
            && !s.starts_with('.')
            && s.bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_.~".contains(&b))
    };
    let modules = root.join("node_modules");
    dir(&modules)?;
    match package.split_once('/') {
        Some((scope, name)) if scope.strip_prefix('@').is_some_and(valid) && valid(name) => {
            dir(&modules.join(scope))?
        }
        None if valid(package) => (),
        _ => return Err("Invalid Next package path".into()),
    }
    dir(&modules.join(package))?;
    Ok(target)
}

// A rename would leave the published output writable through old file descriptors.
// Validate before cloning (to catch hard links) and check the new private copy.
fn transfer(from: &Path, to: &Path) -> R<usize> {
    #[cfg(target_os = "macos")]
    if crate::dependencies::clone_tree(from, to)? {
        return walk(to, None, false);
    }
    fs::create_dir(to)?;
    walk(from, Some(to), false)
}

const REPLACED: [&str; 3] = [".next/cache", ".next/static", "public"];

// In-place publication checks the assembled export in full before commit.
// First check the directories we will write through and the branches that
// will have been removed by the time the final validation runs.
#[cfg(target_os = "macos")]
fn check_overlay(out: &Path) -> R<()> {
    dir(out)?;
    let bundle = out.join(".next");
    if present(&bundle)? {
        dir(&bundle)?;
    }
    for name in REPLACED {
        let path = out.join(name);
        if present(&path)? {
            walk(&path, None, false)?;
        }
    }
    Ok(())
}

// Validate and optionally copy. The destination is always in private staging.
fn walk(from: &Path, to: Option<&Path>, standalone: bool) -> R<usize> {
    let bundle = standalone.then_some(from);
    match to {
        Some(destination) => walk_dirs(
            &mut vec![(from.to_owned(), Some(destination.to_owned()))],
            bundle,
            Visit::Count,
            false,
        ),
        None => scan_tree(from, bundle, Visit::Count),
    }
}

type Visitor<'a> = dyn Fn(&fs::DirEntry, &fs::Metadata) -> R<()> + Sync + 'a;

#[derive(Clone, Copy)]
enum Visit<'a> {
    Count,
    Test(&'a Path),
    TestTypes,
    Metadata(&'a Visitor<'a>),
    Fresh(&'a HashSet<Stamp>),
    Inventory(&'a std::sync::Mutex<&'a mut HashSet<Stamp>>),
    Export,
}

fn validate_tree(
    from: &Path,
    bundle: Option<&Path>,
    visit: impl Fn(&fs::DirEntry, &fs::Metadata) -> R<()> + Sync,
) -> R<usize> {
    scan_tree(from, bundle, Visit::Metadata(&visit))
}

// Split read-only checks only after validating their common directories.
// Inventory shares this traversal. Copies with a destination stay serial.
fn scan_tree(from: &Path, bundle: Option<&Path>, visit: Visit<'_>) -> R<usize> {
    let mut dirs = vec![(from.to_owned(), None)];
    let count = walk_dirs(&mut dirs, bundle, visit, cfg!(target_os = "macos"))?;
    if dirs.is_empty() {
        return Ok(count);
    }
    // Adjacent branches can differ by hundreds of files. Use the chunk
    // size to bound the worker count, then claim one subtree at a time.
    let next = AtomicUsize::new(0);
    let counts = super::tree_hash::parallel(
        &dirs,
        dirs.len().div_ceil(6).max(6),
        || Ok(false),
        |_, _| {
            let mut stack = Vec::new();
            let mut files = 0;
            while let Some(branch) = dirs.get(next.fetch_add(1, Ordering::Relaxed)) {
                stack.push(branch.clone());
                files += walk_dirs(&mut stack, bundle, visit, false)
                    .map_err(|e| std::io::Error::other(e.to_string()))?;
            }
            Ok(files)
        },
    )?;
    Ok(count + counts.into_iter().sum::<usize>())
}

fn inventory(next: &Path, previous: &mut HashSet<Stamp>) -> R<()> {
    let stamps = std::sync::Mutex::new(&mut *previous);
    scan_tree(
        next,
        Some(&next.join("standalone")),
        Visit::Inventory(&stamps),
    )?;
    Ok(())
}

fn walk_dirs(
    dirs: &mut Vec<(PathBuf, Option<PathBuf>)>,
    bundle: Option<&Path>,
    visit: Visit<'_>,
    mut split: bool,
) -> R<usize> {
    const SPLIT_AT: usize = 12;
    let aliases = bundle.map(|root| root.join(".next/node_modules"));
    // Inventory starts one level above the standalone bundle.
    let start = dirs.last().map(|(path, _)| path.as_path());
    let mut expand = bundle
        .filter(|root| root.parent() == start)
        .and_then(|root| root.file_name()?.to_str())
        .into_iter()
        .chain(["node_modules", "next", "dist", "server"]);
    let mut files = 0;
    while let Some((src, dst)) = dirs.pop() {
        // The post-build cache check only needs a count of single-link files.
        #[cfg(target_os = "macos")]
        if matches!(visit, Visit::Count)
            && dst.is_none()
            && src.ends_with(".next/cache/nativebuild-node")
        {
            if let Some(count) = versioned_cache(&src) {
                files += count;
                continue;
            }
        }
        dir(&src)?;
        // The entire generated types tree is checked on each pass. Even
        // its root can use a batch because no children are deferred here.
        #[cfg(target_os = "macos")]
        if matches!(visit, Visit::TestTypes) && dst.is_none() {
            if let Some(count) = node_cache::export_dir(&src, dirs) {
                files += count;
                if split && dirs.len() >= SPLIT_AT {
                    break;
                }
                // A single app/ directory may contain many route subtrees.
                split &= dirs.len() == 1;
                continue;
            }
        }
        // Standalone tests check both trees immediately before launch.
        // Match direct children by exact spelling, never a nested lookalike.
        let deferred = match visit {
            Visit::Test(next) if src == next => Some("types"),
            Visit::Test(next) if src.parent() == Some(next) && src.ends_with("cache") => {
                Some("nativebuild-node")
            }
            _ => None,
        };
        // A nonstandard batch leaves the stack unchanged. The ordinary
        // traversal below handles package aliases and checks every other link.
        #[cfg(target_os = "macos")]
        if !split && dst.is_none() && deferred.is_none() {
            match visit {
                Visit::Export | Visit::Test(_) => {
                    if let Some(count) = node_cache::export_dir(&src, dirs) {
                        files += count;
                        continue;
                    }
                }
                Visit::Fresh(previous) => {
                    if let Some(count) = node_cache::fresh_dir(&src, dirs, previous)? {
                        files += count;
                        continue;
                    }
                }
                Visit::Inventory(stamps) => {
                    if let Some(batch) = node_cache::inventory_dir(&src, dirs) {
                        if !batch.is_empty() {
                            files += batch.len();
                            stamps
                                .lock()
                                .map_err(|_| "Next inventory lock poisoned")?
                                .extend(batch);
                        }
                        continue;
                    }
                }
                _ => (),
            }
        }
        for entry in fs::read_dir(&src)? {
            let item = entry?;
            if deferred.is_some_and(|name| item.file_name() == name) {
                dir(&item.path())?;
                continue;
            }
            let out = dst.as_ref().map(|d| d.join(item.file_name()));
            let kind = item.file_type()?;
            if kind.is_dir() {
                if let Some(path) = &out {
                    fs::create_dir(path)?;
                }
                dirs.push((item.path(), out));
            } else if kind.is_symlink() && aliases.as_ref() == Some(&src) {
                let target = package_link(bundle.unwrap(), &item.path())?;
                if let Some(path) = out {
                    std::os::unix::fs::symlink(target, path)?;
                }
            } else {
                if let Some(path) = out {
                    let input = item.path();
                    regular(&input)?;
                    fs::copy(input, path)?;
                } else {
                    // DirEntry metadata never follows links. On macOS it resolves
                    // the name relative to the open directory.
                    let metadata = check_regular(item.metadata()?, || item.path())?;
                    match visit {
                        Visit::Metadata(visit) => visit(&item, &metadata)?,
                        Visit::Fresh(previous) if previous.contains(&stamp(&metadata)) => {
                            return Err(stale_output(&item.path()).into());
                        }
                        Visit::Inventory(stamps) => {
                            stamps
                                .lock()
                                .map_err(|_| "Next inventory lock poisoned")?
                                .insert(stamp(&metadata));
                        }
                        Visit::Export if env_file(item.file_name().as_encoded_bytes()) => {
                            return Err("Refusing to publish an environment file".into());
                        }
                        _ => (),
                    }
                }
                files += 1;
            }
        }
        if split {
            // Next's own package can dominate an otherwise narrow standalone
            // tree. Inspect its common parents here, then split the children.
            if let Some(name) = expand.next().filter(|_| bundle.is_some()) {
                let child = src.join(name);
                if let Some(i) = dirs.iter().position(|(path, _)| path == &child) {
                    let branch = dirs.swap_remove(i);
                    dirs.push(branch);
                    continue;
                }
            }
            if dirs.len() >= SPLIT_AT {
                break;
            }
            split = matches!(visit, Visit::TestTypes) && dirs.len() == 1;
        }
    }
    Ok(files)
}

impl Build {
    pub fn prepare(work: &Path, state: &Path, key: &str) -> R<Self> {
        if key.is_empty() {
            return Err("Missing Next build cache key".into());
        }
        dir(work)?;
        let next = work.join(".next");
        fs::create_dir(&next)?;
        let mut build = Self {
            #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
            compiler: None,
            work: work.to_owned(),
            state: state.to_owned(),
            mode: Mode::Isolated {
                key: format!("{:x}", Sha256::digest(key.as_bytes())),
            },
            restored: false,
        };
        let (saved, _guard) = build.lock_cache()?;
        if present(&saved)? {
            let cache = next.join("cache");
            walk(&saved, None, false)?;
            build.restored = transfer(&saved, &cache)? > 0;
        }
        Ok(build)
    }

    pub fn check_environment(root: &Path) -> R<()> {
        for name in [
            ".env",
            ".env.local",
            ".env.production",
            ".env.production.local",
        ] {
            if present(&root.join(name))? {
                return Err(
                    "In-place builds cannot use unreviewed Next.js environment files".into(),
                );
            }
        }
        Ok(())
    }

    pub(super) fn check_verification_environment(root: &Path) -> R<()> {
        for name in [
            ".env.test",
            ".env.test.local",
            ".env.development",
            ".env.development.local",
        ] {
            if present(&root.join(name))? {
                return Err("In-place verification cannot use unreviewed environment files".into());
            }
        }
        Ok(())
    }

    pub fn in_place(work: &Path, state: &Path, snapshot: &Path) -> R<Self> {
        Self::open_checkout(work, state, snapshot, false)
    }

    pub(super) fn test_checkout(work: &Path, state: &Path, snapshot: &Path) -> R<Self> {
        Self::open_checkout(work, state, snapshot, true)
    }

    fn open_checkout(work: &Path, state: &Path, snapshot: &Path, test_only: bool) -> R<Self> {
        dir(work)?;
        let checkout = File::open(work)?;
        let builds = state.join("builds");
        if present(&builds)? && builds.canonicalize()? == work.canonicalize()? {
            return Err("The checkout cannot be the build publication directory".into());
        }
        checkout
            .try_lock()
            .map_err(|e| format!("Cannot lock checkout for an in-place build: {e}"))?;
        Self::check_environment(work)?;
        let types = work.join("next-env.d.ts");
        if present(&types)? {
            regular(&types)?;
        }
        let next = work.join(".next");
        let mut previous = HashSet::new();
        if present(&next)? {
            // Only a publishing command needs the old file identities.
            // For a standalone test, finish checking the two writable trees
            // under this lock in prepare_verification before starting Vitest.
            if test_only {
                scan_tree(&next, Some(&next.join("standalone")), Visit::Test(&next))?;
            } else {
                inventory(&next, &mut previous)?;
            }
        }
        let cache = next.join("cache");
        let restored = present(&cache)? && fs::read_dir(cache)?.next().transpose()?.is_some();
        let public = snapshot.join("public");
        let public_digest = if test_only {
            // The locked checkout hash covers the assets. Only a publishing
            // build needs a second digest of the private export source.
            let assets = work.join("public");
            if present(&assets)? {
                dir(&assets)?;
            }
            None
        } else {
            public_digest(&public)?
        };
        Ok(Self {
            #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
            compiler: None,
            work: work.to_owned(),
            state: state.to_owned(),
            mode: Mode::InPlace {
                checkout,
                public,
                public_digest,
                previous,
                test_only,
            },
            restored,
        })
    }

    pub(super) fn prepare_verification(&mut self, building: bool) -> R<()> {
        self.check_stage::<false>(building).map(drop)
    }

    // Return the exact cache directory only if every entry was checked and
    // none of its files can match a Vitest filter.
    pub(super) fn prepare_file_tests(&mut self) -> R<Option<PathBuf>> {
        self.check_stage::<true>(false)
    }

    fn check_stage<const CHECK_NAMES: bool>(&mut self, building: bool) -> R<Option<PathBuf>> {
        let Mode::InPlace {
            checkout,
            previous,
            test_only,
            ..
        } = &mut self.mode
        else {
            return Err("Expected an in-place checkout".into());
        };
        if building && *test_only {
            return Err("A test checkout cannot build".into());
        }
        let path = self.work.symlink_metadata()?;
        let held = checkout.metadata()?;
        if !path.is_dir() || (path.dev(), path.ino()) != (held.dev(), held.ino()) {
            return Err("Locked checkout changed during verification".into());
        }
        let types = self.work.join("next-env.d.ts");
        if present(&types)? {
            regular(&types)?;
        }
        let next = self.work.join(".next");
        if present(&next)? {
            if building {
                // Tests can write output. Neither the old export nor test-created files
                // may substitute for the result of the following production command.
                inventory(&next, previous)?;
            } else {
                dir(&next)?;
                let cache = next.join("cache");
                if present(&cache)? {
                    dir(&cache)?;
                }
                let types = next.join("types");
                if present(&types)? {
                    let visit = if *test_only {
                        Visit::TestTypes
                    } else {
                        Visit::Count
                    };
                    scan_tree(&types, None, visit)?;
                }
                let node_cache = cache.join("nativebuild-node");
                if present(&node_cache)? {
                    #[cfg(target_os = "macos")]
                    if let Some((_, plain)) = node_cache::checked_cache::<CHECK_NAMES>(&node_cache)
                    {
                        return Ok(plain.then_some(node_cache));
                    }
                    walk(&node_cache, None, false)?;
                }
            }
        }
        Ok(None)
    }

    pub fn inherit_checkout(&self, command: &mut Command) -> R<()> {
        let Mode::InPlace { checkout, .. } = &self.mode else {
            return Err("Expected an in-place checkout".into());
        };
        // Keep the lock in Next if the CLI dies. The command owns its duplicate
        // so descriptor reuse cannot redirect the child to an unrelated file.
        let guard = checkout.try_clone()?;
        if guard.as_raw_fd() < 3 {
            return Err("Invalid checkout descriptor".into());
        }
        // Only the child changes close-on-exec. fcntl is async-signal-safe.
        unsafe {
            command.pre_exec(move || {
                if nix::libc::fcntl(guard.as_raw_fd(), nix::libc::F_SETFD, 0) < 0 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
        Ok(())
    }

    fn public(&self) -> PathBuf {
        match &self.mode {
            Mode::Isolated { .. } => self.work.join("public"),
            Mode::InPlace { public, .. } => public.clone(),
        }
    }

    pub fn restored(&self) -> bool {
        self.restored
    }

    fn lock_cache(&self) -> R<(PathBuf, File)> {
        let Mode::Isolated { key } = &self.mode else {
            return Err("In-place builds cannot access the isolated compiler cache".into());
        };
        private(&self.state)?;
        let root = self.state.join("next-cache");
        private(&root)?;
        let dir = root.join(key);
        private(&dir)?;
        let guard = File::open(&dir)?;
        guard.lock()?;
        Ok((dir.join("cache"), guard))
    }

    #[cfg(test)]
    fn validate(&self) -> R<()> {
        self.prepare_standalone(None)
    }

    fn prepare_standalone(&self, out: Option<&Path>) -> R<()> {
        dir(&self.work)?;
        let next = self.work.join(".next");
        dir(&next)?;
        let standalone = next.join("standalone");
        dir(&standalone)?;
        let id = next.join("BUILD_ID");
        let info = regular_metadata(&id)?;
        if let Mode::InPlace { previous, .. } = &self.mode {
            if previous.contains(&stamp(&info)) {
                return Err(stale_output(&id).into());
            }
        }
        let check_export = |root: &Path, bundle: Option<&Path>| match &self.mode {
            Mode::InPlace { previous, .. } => scan_tree(root, bundle, Visit::Fresh(previous)),
            Mode::Isolated { .. } => validate_tree(root, bundle, |_, _| Ok(())),
        };
        if !(1..=1024).contains(&info.len())
            || fs::read_to_string(&id)?.trim().is_empty()
            || regular(&standalone.join("server.js"))? == 0
        {
            return Err("Missing Next build ID or standalone server".into());
        }
        check_export(&standalone, Some(&standalone))?;
        let marker = standalone.join(".next/BUILD_ID");
        if present(&marker)? && (regular(&marker)? > 1024 || fs::read(&marker)? != fs::read(&id)?) {
            return Err("Standalone build ID differs from Next output".into());
        }
        let check_assets = || -> R<()> {
            if check_export(&next.join("static"), None)? == 0 {
                return Err("Empty .next/static directory".into());
            }
            for source in [self.public(), next.join("cache")] {
                if present(&source)? {
                    walk(&source, None, false)?;
                }
            }
            Ok(())
        };
        let Some(out) = out else {
            return check_assets();
        };

        // Only clone the already validated standalone tree. The independent
        // asset checks must finish before any overlay writes, even on failure.
        #[cfg(target_os = "macos")]
        let cloned = std::thread::scope(|scope| -> R<bool> {
            if matches!(self.mode, Mode::InPlace { .. }) {
                let worker = std::thread::Builder::new()
                    .spawn_scoped(scope, || check_assets().map_err(|e| e.to_string()));
                if let Ok(worker) = worker {
                    let cloned = crate::dependencies::clone_tree(&standalone, out);
                    worker
                        .join()
                        .map_err(|_| "Asset validation worker failed")??;
                    return cloned;
                }
            }
            check_assets()?;
            crate::dependencies::clone_tree(&standalone, out)
        })?;
        #[cfg(target_os = "macos")]
        if cloned {
            if matches!(self.mode, Mode::InPlace { .. }) {
                return check_overlay(out);
            }
            walk(out, None, true)?;
            return Ok(());
        }
        #[cfg(not(target_os = "macos"))]
        check_assets()?;
        fs::create_dir(out)?;
        walk(&standalone, Some(out), true)?;
        Ok(())
    }

    fn stage(&self, out: &Path) -> R<()> {
        self.prepare_standalone(Some(out))?;
        let next = self.work.join(".next");
        fs::set_permissions(out, fs::Permissions::from_mode(0o700))?;
        let bundle = out.join(".next");
        fs::create_dir_all(&bundle)?;
        let target = bundle.join("BUILD_ID");
        if !present(&target)? {
            fs::copy(next.join("BUILD_ID"), target)?;
        }
        // Never ship a traced compiler cache or stale public/static files.
        for name in REPLACED {
            let path = out.join(name);
            if present(&path)? {
                fs::remove_dir_all(path)?;
            }
        }
        transfer(&next.join("static"), &bundle.join("static"))?;
        let public = self.public();
        if let Mode::InPlace {
            public_digest: reviewed,
            ..
        } = &self.mode
        {
            // The build has write access to its private HOME and TMPDIR.
            if &public_digest(&public)? != reviewed {
                return Err("Public assets changed during the build".into());
            }
        }
        if present(&public)? {
            transfer(&public, &out.join("public"))?;
        }
        if matches!(self.mode, Mode::InPlace { .. }) {
            scan_tree(out, Some(out), Visit::Export)?;
        }
        Ok(())
    }

    // Keep the previous cache until the output has its final name. No other
    // build may restore the pending cache while publication can still fail.
    fn commit(&self, publish: impl FnOnce() -> R<()>) -> R<()> {
        if matches!(self.mode, Mode::InPlace { .. }) {
            return publish();
        }
        let cache = self.work.join(".next/cache");
        if !present(&cache)? {
            return publish();
        }
        let (saved, _guard) = self.lock_cache()?;
        let stage = tempfile::tempdir_in(saved.parent().unwrap())?;
        let pending = stage.path().join("cache");
        transfer(&cache, &pending)?;
        fs::set_permissions(&pending, fs::Permissions::from_mode(0o700))?;
        let old = stage.path().join("previous");
        let had_cache = present(&saved)?;
        if had_cache {
            dir(&saved)?;
            fs::rename(&saved, &old)?;
        }
        let result = fs::rename(&pending, &saved)
            .map_err(Into::into)
            .and_then(|_| publish());
        if result.is_err() {
            let rollback = || -> R<()> {
                if !present(&pending)? {
                    fs::rename(&saved, &pending)?;
                }
                if had_cache {
                    fs::rename(&old, &saved)?;
                }
                Ok(())
            };
            if let Err(e) = rollback() {
                let backup = stage.keep();
                return Err(
                    format!("Cache rollback failed ({e}). Backup: {}", backup.display()).into(),
                );
            }
        }
        result
    }

    #[cfg(test)]
    fn publish(&self, id: i64) -> R<PathBuf> {
        self.publish_checked(id, |_| Ok(()))
    }

    pub fn publish_checked(
        &self,
        id: i64,
        before_commit: impl FnOnce(&Path) -> R<()>,
    ) -> R<PathBuf> {
        if matches!(
            self.mode,
            Mode::InPlace {
                test_only: true,
                ..
            }
        ) {
            return Err("A test checkout cannot publish".into());
        }
        private(&self.state)?;
        let builds = self.state.join("builds");
        private(&builds)?;
        let path = builds.join(id.to_string());
        if present(&path)? {
            return Err("Build output already exists".into());
        }
        let stage = tempfile::tempdir_in(&builds)?;
        let out = stage.path().join("output");
        self.stage(&out)?;
        self.commit(|| {
            let guard = File::open(&builds)?;
            guard.lock()?;
            if present(&path)? {
                return Err("Build output already exists".into());
            }
            // A stop request can arrive while waiting for the publication lock.
            before_commit(&out)?;
            Ok(fs::rename(&out, &path)?)
        })?;
        Ok(path)
    }

    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    pub(crate) fn verify_compiler(&self) -> R<()> {
        if let Some(addon) = &self.compiler {
            addon.verify()?;
        }
        Ok(())
    }

    #[cfg(all(target_os = "macos", target_arch = "aarch64"))]
    pub(crate) fn retain_compiler(&mut self) {
        if let Some(addon) = self.compiler.take() {
            // The final event and independent artifact are already committed.
            // A cache write error must not turn a verified build into a failure.
            if addon.save().is_err() {
                eprintln!("Could not retain the private SWC package for a later build");
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use tempfile::tempdir;

    fn output(work: &Path) -> R<()> {
        let next = work.join(".next");
        fs::create_dir_all(next.join("standalone/.next/static"))?;
        fs::create_dir_all(next.join("static/chunks"))?;
        fs::write(next.join("BUILD_ID"), "release-1")?;
        fs::write(next.join("standalone/server.js"), "start()")?;
        fs::write(next.join("standalone/.next/static/obsolete"), "stale")?;
        fs::write(next.join("static/chunks/app.js"), "ok")?;
        Ok(())
    }

    #[test]
    fn in_place_locks_the_checkout_and_exports_reviewed_public_files() -> R<()> {
        let state = tempdir()?;
        let other = tempdir()?;
        let work = tempdir()?;
        let snapshot = tempdir()?;
        for root in [work.path(), snapshot.path()] {
            fs::create_dir(root.join("public"))?;
        }
        fs::write(work.path().join("public/change"), "unreviewed")?;
        fs::write(snapshot.path().join("public/icon"), "reviewed")?;
        let build = Build::in_place(work.path(), state.path(), snapshot.path())?;
        assert!(Build::in_place(work.path(), other.path(), snapshot.path()).is_err());
        assert!(build.lock_cache().is_err());
        output(work.path())?;
        let out = build.publish(1)?;
        assert_eq!(fs::read_to_string(out.join("public/icon"))?, "reviewed");
        assert!(!out.join("public/change").exists());
        assert!(!state.path().join("next-cache").exists());
        drop(build);
        // A parallel test can retain a duplicate of the checkout descriptor
        // between fork and exec. Wait only for that lock, then exercise the
        // real nonblocking checkout open once, with the other state directory.
        let probe = File::open(work.path())?;
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        loop {
            match probe.try_lock() {
                Ok(()) => break,
                Err(std::fs::TryLockError::WouldBlock) if std::time::Instant::now() < deadline => {
                    std::thread::sleep(std::time::Duration::from_millis(5));
                }
                Err(err) => return Err(err.into()),
            }
        }
        probe.unlock()?;
        Build::in_place(work.path(), other.path(), snapshot.path())?;
        assert!(
            Build::in_place(&state.path().join("builds"), state.path(), snapshot.path()).is_err()
        );
        Ok(())
    }

    #[test]
    fn in_place_export_preserves_aliases_and_replaces_traced_assets() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let root = work.path();
        fs::create_dir(root.join("public"))?;
        fs::write(root.join("public/icon"), "current")?;
        let build = Build::in_place(root, state.path(), root)?;
        output(root)?;
        let bundle = root.join(".next/standalone");
        for name in ["public", ".next/cache"] {
            fs::create_dir(bundle.join(name))?;
            fs::write(bundle.join(name).join("obsolete"), "old")?;
        }
        let alias = ".next/node_modules/pg-587764f78a6c7a9c";
        let target = "../../node_modules/pg";
        fs::create_dir_all(bundle.join("node_modules/pg"))?;
        fs::create_dir(bundle.join(".next/node_modules"))?;
        fs::write(bundle.join("node_modules/pg/index.js"), "ok")?;
        symlink(target, bundle.join(alias))?;

        let check = |out: PathBuf| -> R<()> {
            assert_eq!(fs::read_link(out.join(alias))?, Path::new(target));
            assert_eq!(fs::read_to_string(out.join(alias).join("index.js"))?, "ok");
            assert_eq!(fs::read_to_string(out.join("public/icon"))?, "current");
            assert_eq!(
                fs::read_to_string(out.join(".next/static/chunks/app.js"))?,
                "ok"
            );
            for path in [".next/cache", "public/obsolete", ".next/static/obsolete"] {
                assert!(!out.join(path).exists(), "{path}");
            }
            Ok(())
        };
        check(build.publish(1)?)?;
        #[cfg(target_os = "macos")]
        {
            use crate::dependencies::UNSUPPORTED_CLONE;
            UNSUPPORTED_CLONE.set(true);
            check(build.publish(2)?)?;
            assert!(!UNSUPPORTED_CLONE.get(), "clone was never attempted");
        }
        Ok(())
    }

    #[test]
    fn checkout_lock_survives_the_parent_until_node_exits() -> R<()> {
        use std::io::Read;
        use std::process::Stdio;
        let work = tempdir()?;
        let state = tempdir()?;
        let snapshot = tempdir()?;
        let open = || Build::in_place(work.path(), state.path(), snapshot.path());
        let mut child = {
            let build = open()?;
            let mut command = Command::new("node");
            command.args(["-e", "process.stdin.resume(); process.stdout.write('ready'); setTimeout(() => process.exit(1), 5000).unref()"])
                .stdin(Stdio::piped()).stdout(Stdio::piped());
            build.inherit_checkout(&mut command)?;
            command.spawn()?
        };
        let mut ready = [0; 5];
        child.stdout.take().unwrap().read_exact(&mut ready)?;
        assert_eq!(&ready, b"ready");
        let locked = open().is_err();
        assert!(child.wait()?.success());
        assert!(locked);
        open()?;
        Ok(())
    }

    #[test]
    fn test_checkout_requires_a_real_public_directory_when_present() -> R<()> {
        let work = tempdir()?;
        let state = tempdir()?;
        let snapshot = tempdir()?;
        let open = || Build::test_checkout(work.path(), state.path(), snapshot.path());
        let assets = work.path().join("public");
        fs::write(&assets, "file")?;
        assert!(open().is_err());
        fs::remove_file(&assets)?;
        symlink(state.path(), &assets)?;
        assert!(open().is_err());
        fs::remove_file(&assets)?;
        fs::create_dir(&assets)?;
        fs::write(assets.join("icon"), "reviewed")?;
        open()?.prepare_verification(false)?;
        Ok(())
    }

    #[test]
    fn in_place_publication_still_rejects_changed_public_assets() -> R<()> {
        let work = tempdir()?;
        let state = tempdir()?;
        let snapshot = tempdir()?;
        let assets = snapshot.path().join("public");
        fs::create_dir(&assets)?;
        fs::write(assets.join("icon"), "old")?;
        let build = Build::in_place(work.path(), state.path(), snapshot.path())?;
        output(work.path())?;
        fs::write(assets.join("icon"), "new")?;
        let error = build.publish(1).unwrap_err();
        assert!(error.to_string().contains("Public assets changed"));
        assert!(!state.path().join("builds/1").exists());
        Ok(())
    }

    #[test]
    fn test_checkout_defers_only_the_two_prelaunch_trees() -> R<()> {
        let work = tempdir()?;
        let state = tempdir()?;
        let open = || Build::test_checkout(work.path(), state.path(), work.path());
        let next = work.path().join(".next");
        fs::create_dir_all(next.join("cache"))?;
        for name in ["types", "cache/nativebuild-node"] {
            let path = next.join(name);
            File::create(&path)?;
            assert!(open().is_err());
            fs::remove_file(&path)?;
            symlink(state.path(), &path)?;
            assert!(open().is_err());
            fs::remove_file(&path)?;
            fs::create_dir(&path)?;
            symlink(state.path(), path.join("unsafe"))?;
            let mut checkout = open()?;
            assert!(checkout.prepare_verification(false).is_err());
            drop(checkout);
            assert!(Build::in_place(work.path(), state.path(), work.path()).is_err());
            let nested = next.join("nested").join(name);
            fs::create_dir_all(nested.parent().unwrap())?;
            fs::rename(&path, nested)?;
            assert!(open().is_err());
            fs::remove_dir_all(next.join("nested"))?;
        }
        Ok(())
    }

    #[test]
    fn standalone_test_checkout_cannot_build_or_publish_a_valid_bundle() -> R<()> {
        let work = tempdir()?;
        let state = tempdir()?;
        let root = work.path();
        let open = || Build::test_checkout(root, state.path(), root);
        let mut checkout = open()?;
        output(root)?;
        checkout.prepare_verification(false)?;
        assert!(checkout.prepare_verification(true).is_err());
        assert!(checkout.publish(1).is_err());
        assert!(!state.path().join("builds").exists());
        drop(checkout);

        let bundle = root.join(".next/standalone");
        let aliases = bundle.join(".next/node_modules");
        fs::create_dir_all(&aliases)?;
        fs::create_dir_all(bundle.join("node_modules/pg"))?;
        let link = aliases.join("pg-587764f78a6c7a9c");
        symlink("../../node_modules/pg", &link)?;
        drop(open()?);
        fs::remove_file(&link)?;
        symlink("../../../node_modules/pg", &link)?;
        assert!(open().is_err());
        Ok(())
    }

    #[test]
    fn verification_rechecks_files_under_generated_types_and_compiler_cache() -> R<()> {
        let work = tempdir()?;
        let state = tempdir()?;
        let mut build = Build::in_place(work.path(), state.path(), work.path())?;
        let outside = state.path().join("file");
        fs::write(&outside, "external")?;
        for dir in [".next/types", ".next/cache/nativebuild-node"] {
            let root = work.path().join(dir);
            fs::create_dir_all(&root)?;
            let file = root.join("entry");
            fs::write(&file, "local")?;
            build.prepare_verification(false)?;
            fs::remove_file(&file)?;
            symlink(&outside, &file)?;
            assert!(build.prepare_verification(false).is_err());
            fs::remove_file(&file)?;
            fs::hard_link(&outside, &file)?;
            assert!(build.prepare_verification(false).is_err());
            fs::remove_file(&file)?;
        }
        Ok(())
    }

    #[test]
    fn standalone_tests_recheck_generated_types_across_batches_and_branches() -> R<()> {
        let work = tempdir()?;
        let state = tempdir()?;
        let root = work.path().join(".next/types");
        let app = root.join("app");
        fs::create_dir_all(&app)?;
        File::create(root.join("routes.d.ts"))?;
        File::create(root.join("validator.ts"))?;
        for i in 0..538 {
            File::create(app.join(format!("generated-route-{i:03}.d.ts")))?;
        }
        for i in 0..12 {
            let route = app.join(format!("route-{i}/types"));
            fs::create_dir_all(&route)?;
            File::create(route.join("page.d.ts"))?;
        }
        let mut checkout = Build::test_checkout(work.path(), state.path(), work.path())?;
        checkout.prepare_file_tests()?;
        let mut pending = vec![(root.clone(), None)];
        assert_eq!(walk_dirs(&mut pending, None, Visit::TestTypes, true)?, 540);
        assert_eq!(pending.len(), 12);
        assert_eq!(scan_tree(&root, None, Visit::TestTypes)?, 552);

        let outside = state.path().join("outside");
        File::create(&outside)?;
        for dir in [root.clone(), app.join("route-11/types")] {
            let entry = dir.join("added.d.ts");
            fs::hard_link(&outside, &entry)?;
            assert!(checkout.prepare_verification(false).is_err());
            fs::remove_file(&entry)?;
            symlink(state.path(), &entry)?;
            assert!(checkout.prepare_file_tests().is_err());
            fs::remove_file(&entry)?;
        }

        // An environment filename requires the ordinary walk. A retry must
        // neither duplicate queued branches nor bypass export restrictions.
        File::create(root.join(".env.local"))?;
        assert_eq!(scan_tree(&root, None, Visit::TestTypes)?, 553);
        assert!(scan_tree(&root, None, Visit::Export).is_err());
        checkout.prepare_verification(false)?;
        fs::rename(&root, work.path().join("old-types"))?;
        symlink(state.path(), &root)?;
        assert!(checkout.prepare_verification(false).is_err());
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn versioned_cache_checks_all_batches_and_falls_back_for_links_and_directories() -> R<()> {
        let work = tempdir()?;
        let state = tempdir()?;
        let mut build = Build::in_place(work.path(), state.path(), work.path())?;
        let root = work.path().join(".next/cache/nativebuild-node");
        let first = root.join("v26.12.1-arm64");
        let second = root.join(".other-version");
        fs::create_dir_all(&first)?;
        fs::create_dir(&second)?;
        let next = work.path().join(".next");
        let mut expected = HashSet::new();
        for index in 0..835 {
            let item = first.join(index.to_string());
            File::create(&item)?;
            expected.insert(stamp(&regular_metadata(&item)?));
        }
        let hidden = second.join(".hidden");
        File::create(&hidden)?;
        expected.insert(stamp(&regular_metadata(&hidden)?));
        // Some volumes require the regular walk even for flat caches.
        if let Some(files) = versioned_cache(&root) {
            assert_eq!(files, 836);
        }
        let mut dirs = Vec::new();
        if let Some(batch) = node_cache::inventory_dir(&first, &mut dirs) {
            assert!(dirs.is_empty());
            assert_eq!(batch.len(), 835);
            assert!(batch.iter().all(|stamp| expected.contains(stamp)));
        }
        let mut previous = HashSet::new();
        inventory(&next, &mut previous)?;
        assert!(previous == expected);
        fs::rename(&hidden, work.path().join("old"))?;
        File::create(&hidden)?;
        expected.insert(stamp(&regular_metadata(&hidden)?));
        inventory(&next, &mut previous)?;
        assert_eq!(previous.len(), 837);
        assert!(previous == expected);
        build.prepare_verification(false)?;

        let outside = state.path().join("outside");
        File::create(&outside)?;
        for version in [&first, &second] {
            let link = version.join("zzz-link");
            fs::hard_link(&outside, &link)?;
            assert_eq!(versioned_cache(&root), None);
            assert!(node_cache::inventory_dir(version, &mut dirs).is_none());
            assert!(inventory(&next, &mut previous).is_err());
            assert!(build.prepare_verification(false).is_err());
            fs::remove_file(&link)?;
            symlink(&outside, &link)?;
            assert_eq!(versioned_cache(&root), None);
            assert!(node_cache::inventory_dir(version, &mut dirs).is_none());
            assert!(inventory(&next, &mut previous).is_err());
            assert!(build.prepare_verification(false).is_err());
            fs::remove_file(link)?;
        }
        let alias = root.join("alias");
        symlink(&first, &alias)?;
        assert_eq!(versioned_cache(&root), None);
        assert!(node_cache::inventory_dir(&root, &mut dirs).is_none());
        assert!(dirs.is_empty());
        assert!(inventory(&next, &mut previous).is_err());
        assert!(build.prepare_verification(false).is_err());
        fs::remove_file(alias)?;
        let nested = second.join("nested");
        fs::create_dir(&nested)?;
        assert_eq!(versioned_cache(&root), None);
        if let Some(batch) = node_cache::inventory_dir(&second, &mut dirs) {
            assert_eq!(dirs, [(nested.clone(), None)]);
            assert_eq!(batch.len(), 1);
            assert!(batch[0] == stamp(&regular_metadata(&hidden)?));
        }
        let extra = nested.join("extra");
        File::create(&extra)?;
        expected.insert(stamp(&regular_metadata(&extra)?));
        inventory(&next, &mut previous)?;
        assert!(previous == expected);
        build.prepare_verification(false)?;
        symlink(&outside, nested.join("link"))?;
        assert!(inventory(&next, &mut previous).is_err());
        assert!(build.prepare_verification(false).is_err());
        Ok(())
    }

    #[test]
    fn cache_validation_preserves_siblings_visitors_and_link_checks() -> R<()> {
        let work = tempdir()?;
        let cache = work.path().join(".next/cache");
        let version = cache.join("nativebuild-node/v1");
        fs::create_dir_all(&version)?;
        fs::write(cache.join("sibling"), "other")?;
        let file = version.join(".env.local");
        fs::write(&file, "data")?;
        assert_eq!(walk(&cache, None, false)?, 2);
        assert!(scan_tree(&cache, None, Visit::Export).is_err());
        let mut previous = HashSet::new();
        inventory(&work.path().join(".next"), &mut previous)?;
        assert!(previous.contains(&stamp(&file.symlink_metadata()?)));

        let nested = version.join("subdir");
        fs::create_dir(&nested)?;
        fs::write(nested.join("entry"), "ok")?;
        assert_eq!(walk(&cache, None, false)?, 3);
        symlink(&file, nested.join("link"))?;
        assert!(walk(&cache, None, false).is_err());
        fs::remove_dir_all(&nested)?;
        fs::hard_link(&file, version.join("hard"))?;
        assert!(walk(&cache, None, false).is_err());
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn staged_batches_check_mixed_directories_without_following_links() -> R<()> {
        let work = tempdir()?;
        let root = work.path().join("export");
        let nested = root.join("a");
        fs::create_dir_all(&nested)?;
        let file = root.join("server.js");
        File::create(&file)?;
        File::create(root.join(".environment"))?;
        File::create(nested.join("index.js"))?;
        let mut dirs = Vec::new();
        if let Some(files) = node_cache::export_dir(&root, &mut dirs) {
            assert_eq!(files, 2);
            assert_eq!(dirs, [(nested.clone(), None)]);
        } else {
            assert!(dirs.is_empty());
        }
        let check = |path: &Path| {
            walk_dirs(
                &mut vec![(path.to_owned(), None)],
                Some(&root),
                Visit::Export,
                false,
            )
        };
        assert_eq!(check(&root)?, 3);
        assert!(check(&file).is_err());
        let alias = work.path().join("alias");
        symlink(&root, &alias)?;
        assert_eq!(node_cache::export_dir(&alias, &mut Vec::new()), None);
        assert!(check(&alias).is_err());

        let outside = work.path().join("outside");
        fs::create_dir(&outside)?;
        let link = nested.join("link");
        symlink(&outside, &link)?;
        assert!(check(&root).is_err());
        fs::remove_file(&link)?;
        fs::hard_link(&file, &link)?;
        assert!(check(&nested).is_err());
        fs::remove_file(&link)?;
        File::create(nested.join(".env"))?;
        assert!(check(&root).is_err());
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn staged_batches_preserve_alias_checks_and_reject_mixed_case_env_files() -> R<()> {
        let work = tempdir()?;
        let root = work.path();
        let aliases = root.join(".next/node_modules");
        fs::create_dir_all(&aliases)?;
        for i in 0..16 {
            fs::create_dir_all(root.join(format!("module{i}/nested")))?;
            File::create(root.join(format!("module{i}/nested/.environment")))?;
        }
        let alias = aliases.join("pg-587764f78a6c7a9c");
        fs::create_dir_all(root.join("node_modules/pg"))?;
        fs::create_dir(aliases.join("other"))?;
        File::create(aliases.join("other/index.js"))?;
        symlink("../../node_modules/pg", &alias)?;
        let mut dirs = vec![(root.to_owned(), None)];
        assert!(node_cache::inventory_dir(&aliases, &mut dirs).is_none());
        assert_eq!(dirs, [(root.to_owned(), None)]);
        assert_eq!(node_cache::export_dir(&aliases, &mut dirs), None);
        assert_eq!(dirs, [(root.to_owned(), None)]);
        let check = || scan_tree(root, Some(root), Visit::Export);
        assert_eq!(check()?, 17);
        let mut previous = HashSet::new();
        let stamps = std::sync::Mutex::new(&mut previous);
        assert_eq!(scan_tree(root, Some(root), Visit::Inventory(&stamps))?, 17);
        assert_eq!(stamps.lock().unwrap().len(), 17);
        for name in [".ENV", ".eNv.LoCaL"] {
            let path = root.join("module8/nested").join(name);
            File::create(&path)?;
            assert!(check().is_err());
            fs::remove_file(path)?;
        }
        fs::remove_file(&alias)?;
        symlink("../../other", &alias)?;
        assert!(check().is_err());
        assert!(scan_tree(root, Some(root), Visit::Inventory(&stamps)).is_err());
        Ok(())
    }

    #[test]
    fn inventory_keeps_all_prior_and_test_created_files_across_wide_branches() -> R<()> {
        let work = tempdir()?;
        let next = work.path().join(".next");
        let dist = next.join("standalone/node_modules/next/dist");
        let mut expected = HashSet::new();
        for path in [next.join("BUILD_ID"), next.join("cache/other")] {
            fs::create_dir_all(path.parent().unwrap())?;
            fs::write(&path, "old")?;
            expected.insert(stamp(&regular_metadata(&path)?));
        }
        let mut previous = HashSet::new();
        for pass in ["prior", "test"] {
            for i in 0..40 {
                let branch = dist.join(format!("module{i}"));
                fs::create_dir_all(&branch)?;
                let file = branch.join(pass);
                fs::write(&file, pass)?;
                expected.insert(stamp(&regular_metadata(&file)?));
            }
            inventory(&next, &mut previous)?;
            assert!(previous == expected);
            if pass == "prior" {
                fs::remove_dir_all(&dist)?;
            }
        }
        let link = dist.join("module19/link");
        let external = work.path().join("external");
        fs::write(&external, "outside")?;
        symlink(&external, &link)?;
        assert!(inventory(&next, &mut previous).is_err());
        fs::remove_file(&link)?;
        fs::hard_link(external, link)?;
        assert!(inventory(&next, &mut previous).is_err());
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn staged_clone_rejects_linked_parents_and_unsafe_replacements() -> R<()> {
        let stage = tempdir()?;
        let outside = tempdir()?;
        let root = stage.path().join("export");
        symlink(outside.path(), &root)?;
        assert!(check_overlay(&root).is_err());
        fs::remove_file(&root)?;
        fs::create_dir(&root)?;
        check_overlay(&root)?;
        let bundle = root.join(".next");
        symlink(outside.path(), &bundle)?;
        assert!(check_overlay(&root).is_err());
        fs::remove_file(&bundle)?;
        fs::create_dir(bundle)?;
        let external = outside.path().join("private");
        fs::write(&external, "secret")?;
        for name in REPLACED {
            let path = root.join(name);
            symlink(outside.path(), &path)?;
            assert!(check_overlay(&root).is_err(), "{name}");
            fs::remove_file(&path)?;
            fs::create_dir(&path)?;
            let file = path.join("data");
            fs::hard_link(&external, &file)?;
            assert!(check_overlay(&root).is_err(), "{name}");
            fs::remove_file(file)?;
        }
        check_overlay(&root)?;
        Ok(())
    }

    #[test]
    fn fresh_markers_do_not_authorize_leftovers_or_environment_files() -> R<()> {
        for file in [
            "static/old.js",
            "standalone/old.bin",
            "standalone/.env.local",
            "static/.env.local",
            "standalone/node_modules/next/dist/.env.local",
        ] {
            let work = tempdir()?;
            let state = tempdir()?;
            let path = work.path().join(".next").join(file);
            fs::create_dir_all(path.parent().unwrap())?;
            if !file.ends_with(".env.local") {
                fs::write(&path, "old")?;
            }
            let build = Build::in_place(work.path(), state.path(), work.path())?;
            output(work.path())?;
            if file.ends_with(".env.local") {
                fs::write(&path, "new")?;
            }
            assert!(build.publish(1).is_err(), "{file}");
            assert!(!state.path().join("builds/1").exists());
        }
        Ok(())
    }

    #[test]
    fn invalid_cache_aborts_an_in_place_export_before_commit() -> R<()> {
        let work = tempdir()?;
        let state = tempdir()?;
        let build = Build::in_place(work.path(), state.path(), work.path())?;
        output(work.path())?;
        let cache = work.path().join(".next/cache");
        fs::create_dir(&cache)?;
        let link = cache.join("linked");
        symlink(work.path(), &link)?;
        let error = build
            .publish_checked(1, |_| panic!("unexpected commit"))
            .unwrap_err();
        assert!(error.to_string().contains("linked"));
        assert!(fs::read_dir(state.path().join("builds"))?.next().is_none());
        fs::remove_file(link)?;
        assert!(build.publish(1)?.join("server.js").is_file());
        Ok(())
    }

    #[test]
    fn publishes_assets_and_restores_only_a_private_cache() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let root = work.path();
        let build = Build::prepare(root, state.path(), "key")?;
        assert!(!build.restored());
        output(root)?;
        fs::create_dir(root.join("public"))?;
        fs::write(root.join("public/icon.svg"), "<svg/>")?;
        fs::create_dir_all(root.join(".next/cache"))?;
        fs::write(root.join(".next/cache/entry"), "v1")?;
        build.validate()?;
        let out = build.publish(1)?;
        assert_eq!(out, state.path().join("builds/1"));
        for file in [
            "server.js",
            ".next/static/chunks/app.js",
            "public/icon.svg",
            ".next/BUILD_ID",
        ] {
            assert!(out.join(file).is_file(), "{file}");
        }
        assert!(!out.join(".next/static/obsolete").exists());
        assert!(!out.join(".next/cache").exists());
        assert!(build.publish(1).is_err());
        let again = tempdir()?;
        let second = Build::prepare(again.path(), state.path(), "key")?;
        assert!(second.restored());
        assert!(!again.path().join(".next/BUILD_ID").exists());
        fs::write(again.path().join(".next/cache/entry"), "v2")?;
        let other = tempdir()?;
        assert!(Build::prepare(other.path(), state.path(), "key")?.restored());
        assert_eq!(
            fs::read_to_string(other.path().join(".next/cache/entry"))?,
            "v1"
        );
        output(again.path())?;
        second.publish(2)?;
        let last = tempdir()?;
        assert!(Build::prepare(last.path(), state.path(), "key")?.restored());
        assert_eq!(
            fs::read_to_string(last.path().join(".next/cache/entry"))?,
            "v2"
        );
        assert!(!Build::prepare(tempdir()?.path(), state.path(), "other")?.restored());
        Ok(())
    }

    #[test]
    fn surviving_writers_cannot_mutate_an_export_or_saved_cache() -> R<()> {
        use std::io::Write;
        let state = tempdir()?;
        let work = tempdir()?;
        let build = Build::prepare(work.path(), state.path(), "key")?;
        output(work.path())?;
        let next = work.path().join(".next");
        fs::create_dir_all(next.join("cache"))?;
        fs::write(next.join("cache/code"), "original")?;
        let writable = |p| File::options().write(true).open(next.join(p));
        let mut server = writable("standalone/server.js")?;
        let mut cache = writable("cache/code")?;
        let out = build.publish(1)?;
        server.write_all(b"changed")?;
        cache.write_all(b"changed")?;
        assert_eq!(fs::read_to_string(out.join("server.js"))?, "start()");
        let saved = build.lock_cache()?.0;
        assert_eq!(fs::read_to_string(saved.join("code"))?, "original");
        Ok(())
    }

    #[test]
    fn rejected_staged_output_keeps_the_previous_cache() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let build = Build::prepare(work.path(), state.path(), "key")?;
        output(work.path())?;
        let cache = work.path().join(".next/cache");
        fs::create_dir_all(&cache)?;
        fs::write(cache.join("key"), "first")?;
        build.publish(1)?;
        fs::write(cache.join("key"), "second")?;
        let failed = build.publish_checked(2, |out| {
            assert!(out.join("server.js").is_file());
            assert!(!state.path().join("builds/2").exists());
            assert!(matches!(
                File::open(state.path().join("builds"))?.try_lock(),
                Err(std::fs::TryLockError::WouldBlock)
            ));
            Err("Interrupted hashing".into())
        });
        assert!(failed.is_err());
        assert!(!state.path().join("builds/2").exists());
        assert_eq!(
            fs::read_to_string(build.lock_cache()?.0.join("key"))?,
            "first"
        );
        Ok(())
    }

    #[test]
    fn late_conflict_preserves_output_and_last_successful_cache() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let first = Build::prepare(work.path(), state.path(), "key")?;
        output(work.path())?;
        let next = work.path().join(".next");
        fs::create_dir(next.join("cache"))?;
        fs::write(next.join("cache/data"), "good")?;
        fs::create_dir_all(next.join("standalone/public"))?;
        fs::write(next.join("standalone/public/obsolete"), "old")?;
        let out = first.publish(1)?;
        assert!(!out.join("public").exists());
        assert_eq!(out.metadata()?.mode() & 0o777, 0o700);

        let other = tempdir()?;
        let second = Build::prepare(other.path(), state.path(), "key")?;
        output(other.path())?;
        fs::write(other.path().join(".next/cache/data"), "bad")?;
        assert!(second.publish(1).is_err());
        let stage = tempdir()?;
        second.stage(&stage.path().join("bundle"))?;
        assert!(second.commit(|| Err("late conflict".into())).is_err());
        let third = tempdir()?;
        assert!(Build::prepare(third.path(), state.path(), "key")?.restored());
        assert_eq!(
            fs::read_to_string(third.path().join(".next/cache/data"))?,
            "good"
        );
        assert_eq!(fs::read_to_string(out.join("server.js"))?, "start()");
        Ok(())
    }

    #[test]
    fn rejects_external_hard_links_before_transfer_or_clone() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let build = Build::prepare(work.path(), state.path(), "key")?;
        output(work.path())?;
        let external = state.path().join("external");
        fs::write(&external, "private")?;
        fs::hard_link(&external, work.path().join(".next/static/linked"))?;
        assert!(build.publish(1).is_err());
        assert!(!state.path().join("builds/1").exists());

        let saved = build.lock_cache()?.0;
        fs::create_dir(&saved)?;
        fs::hard_link(&external, saved.join("linked"))?;
        let other = tempdir()?;
        assert!(Build::prepare(other.path(), state.path(), "key").is_err());
        assert!(!other.path().join(".next/cache/linked").exists());
        Ok(())
    }

    #[test]
    fn rejects_stale_incomplete_and_linked_outputs() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let root = work.path();
        let build = Build::prepare(root, state.path(), "key")?;
        assert!(build.validate().is_err());
        output(root)?;
        assert!(Build::prepare(root, state.path(), "key").is_err());
        let marker = root.join(".next/standalone/.next/BUILD_ID");
        fs::write(&marker, "stale")?;
        assert!(build.validate().is_err());
        assert!(build.publish(1).is_err());
        fs::write(&marker, "release-1")?;
        build.validate()?;
        for path in [
            ".next/standalone/server.js",
            ".next/BUILD_ID",
            ".next/static/chunks/app.js",
        ] {
            let item = root.join(path);
            let bytes = fs::read(&item)?;
            fs::remove_file(&item)?;
            assert!(build.publish(1).is_err(), "{path}");
            fs::write(item, bytes)?;
        }
        for path in [
            ".next/cache",
            "public",
            ".next/static/link",
            ".next/standalone/link",
        ] {
            let item = root.join(path);
            symlink(state.path(), &item)?;
            assert!(build.publish(1).is_err(), "{path}");
            assert!(!state.path().join("builds/1").exists());
            fs::remove_file(item)?;
        }
        build.publish(1)?;
        Ok(())
    }

    #[test]
    fn exports_only_relative_next_package_aliases() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let root = work.path();
        let build = Build::prepare(root, state.path(), "key")?;
        output(root)?;
        let bundle = root.join(".next/standalone");
        let aliases = bundle.join(".next/node_modules");
        fs::create_dir_all(&aliases)?;
        let packages = bundle.join("node_modules");
        for name in ["pg", "@scope/pkg"] {
            fs::create_dir_all(packages.join(name))?;
            fs::write(packages.join(name).join("index.js"), "ok")?;
        }
        let alias = "pg-587764f78a6c7a9c";
        let link = aliases.join(alias);
        let target = "../../node_modules/pg";
        for bad in [
            "../../../node_modules/pg",
            "../../node_modules/../node_modules/pg",
            "../../node_modules/@scope",
            "../../node_modules/pg/index.js",
            "../../node_modules/missing",
            packages.join("pg").to_str().unwrap(),
        ] {
            symlink(bad, &link)?;
            assert!(build.validate().is_err(), "{bad}");
            assert!(build.publish(1).is_err(), "{bad}");
            fs::remove_file(&link)?;
        }
        for sub in [
            ".next/cache",
            "public",
            ".next/static",
            ".next/standalone/public",
        ] {
            let path = root.join(sub);
            fs::create_dir_all(path.join(".next/node_modules"))?;
            fs::create_dir_all(path.join("node_modules/pg"))?;
            let wrong = path.join(".next/node_modules").join(alias);
            symlink(target, &wrong)?;
            assert!(build.publish(1).is_err(), "{sub}");
            fs::remove_file(wrong)?;
        }
        symlink(target, &link)?;
        let scoped = ".next/node_modules/pkg-1234567890abcdef";
        symlink("../../node_modules/@scope/pkg", bundle.join(scoped))?;
        for part in ["pg", "@scope", ""] {
            let original = if part.is_empty() {
                packages.clone()
            } else {
                packages.join(part)
            };
            let aside = bundle.join("aside");
            fs::rename(&original, &aside)?;
            symlink(&aside, &original)?;
            assert!(build.validate().is_err());
            fs::remove_file(&original)?;
            fs::rename(&aside, original)?;
        }
        build.validate()?;
        let out = build.publish(1)?;
        let copied = out.join(".next/node_modules").join(alias);
        assert_eq!(fs::read_link(&copied)?, Path::new(target));
        for path in [copied, out.join(scoped)] {
            assert_eq!(fs::read_to_string(path.join("index.js"))?, "ok");
        }
        // A subsequent in-place build must accept the same valid aliases.
        Build::in_place(root, state.path(), root)?;
        Ok(())
    }

    #[test]
    fn validation_visits_each_server_branch_and_sibling_once() -> R<()> {
        let bundle = tempdir()?;
        let dist = bundle.path().join("node_modules/next/dist");
        let mut expected = HashSet::new();
        for path in [
            "compiled/index.js",
            "server/index.js",
            "lib/nested/index.js",
        ]
        .into_iter()
        .map(|name| dist.join(name))
        .chain((0..40).map(|i| dist.join(format!("server/module{i}/index.js"))))
        {
            fs::create_dir_all(path.parent().unwrap())?;
            fs::write(&path, "ok")?;
            expected.insert(path);
        }
        let aliases = bundle.path().join(".next/node_modules");
        fs::create_dir_all(&aliases)?;
        let alias = aliases.join("next-1234567890abcdef");
        symlink("../../node_modules/next", &alias)?;
        let seen = std::sync::Mutex::new(HashSet::new());
        let count = validate_tree(bundle.path(), Some(bundle.path()), |entry, _| {
            assert!(seen.lock().unwrap().insert(entry.path()));
            Ok(())
        })?;
        assert_eq!(count, expected.len());
        assert_eq!(seen.into_inner().unwrap(), expected);
        fs::remove_file(&alias)?;
        symlink("../../../node_modules/next", alias)?;
        assert!(validate_tree(bundle.path(), Some(bundle.path()), |_, _| Ok(())).is_err());
        Ok(())
    }

    #[test]
    fn in_place_exports_identify_stale_standalone_and_static_files() -> R<()> {
        let work = tempdir()?;
        let state = tempdir()?;
        let root = work.path();
        let next = root.join(".next");
        let server = next.join("standalone/node_modules/next/dist/server");
        let assets = next.join("static");
        for tree in [&server, &assets] {
            for i in 0..16 {
                fs::create_dir_all(tree.join(format!("branch{i}")))?;
            }
        }
        let old = server.join("branch7/old.js");
        let generated = assets.join("branch12/test.js");
        fs::write(&old, "previous build")?;
        let mut build = Build::in_place(root, state.path(), root)?;
        fs::write(&generated, "from test")?;
        build.prepare_verification(true)?;
        output(root)?;
        for path in [old, generated] {
            let error = build.publish(1).unwrap_err();
            assert!(error
                .to_string()
                .contains(&format!("Stale Next.js output: {}", path.display())));
            assert!(!state.path().join("builds/1").exists());
            fs::remove_file(path)?;
        }
        build.publish(1)?;
        Ok(())
    }

    #[test]
    fn large_exports_reject_unsafe_entries_in_any_branch() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let build = Build::in_place(work.path(), state.path(), work.path())?;
        output(work.path())?;
        let bundle = work.path().join(".next/standalone");
        let dist = bundle.join("node_modules/next/dist");
        for i in 0..40 {
            let branch = dist.join(format!("module{i}"));
            fs::create_dir_all(&branch)?;
            fs::write(branch.join("entry.js"), "ok")?;
        }
        let external = state.path().join("unreviewed");
        fs::write(&external, "private")?;
        for i in [0, 19, 39] {
            let branch = dist.join(format!("module{i}"));
            for name in [".env.local", "linked", "hard"] {
                let path = branch.join(name);
                match name {
                    ".env.local" => fs::write(&path, "private")?,
                    "linked" => symlink(&external, &path)?,
                    _ => fs::hard_link(&external, &path)?,
                }
                assert!(build.publish(1).is_err(), "{i}: {name}");
                assert!(!state.path().join("builds/1").exists());
                fs::remove_file(path)?;
            }
        }
        let output = build.publish(1)?;
        for i in 0..40 {
            assert_eq!(
                fs::read(output.join(format!("node_modules/next/dist/module{i}/entry.js")))?,
                b"ok"
            );
        }
        Ok(())
    }

    #[test]
    #[ignore = "explicit synthetic timing sample"]
    fn measure_in_place_verification() -> R<()> {
        use std::time::Instant;

        let state = tempdir()?;
        let work = tempdir()?;
        let other = tempdir()?;
        let files: Vec<_> = (0..1000)
            .map(|i| format!("node_modules/next/dist/group{}/{i}.js", i / 25))
            .collect();
        for (root, tag) in [(work.path(), "a"), (other.path(), "b")] {
            output(root)?;
            let bundle = root.join(".next/standalone");
            for path in ["public", ".next/cache"] {
                fs::create_dir(bundle.join(path))?;
                fs::write(bundle.join(path).join("obsolete"), "old")?;
            }
            for file in &files {
                let path = bundle.join(file);
                fs::create_dir_all(path.parent().unwrap())?;
                fs::write(path, tag)?;
            }
            let cache = root.join(".next/cache/nativebuild-node/runtime");
            fs::create_dir_all(&cache)?;
            for i in 0..800 {
                fs::write(cache.join(i.to_string()), "compiled")?;
            }
        }

        let next = work.path().join(".next");
        let upcoming = other.path().join(".next");
        let old = other.path().join("previous");
        fs::create_dir(work.path().join("public"))?;
        for round in 1..=7 {
            let version = round.to_string();
            fs::write(upcoming.join("BUILD_ID"), &version)?;
            fs::write(upcoming.join("static/chunks/app.js"), &version)?;
            fs::write(work.path().join("public/icon"), &version)?;
            let start = Instant::now();
            let mut build = Build::in_place(work.path(), state.path(), work.path())?;
            let checked = Instant::now();
            for _ in 0..4 {
                build.prepare_verification(false)?;
            }
            let prepared = Instant::now();
            build.prepare_verification(true)?;
            let rescanned = Instant::now();

            // Simulate fresh compiler output without timing the swap.
            assert!(build
                .validate()
                .unwrap_err()
                .to_string()
                .contains("Stale Next.js output"));
            fs::rename(&next, &old)?;
            fs::rename(&upcoming, &next)?;
            fs::rename(&old, &upcoming)?;
            let publish = Instant::now();
            let out = build.publish(round)?;
            let done = Instant::now();

            for path in [
                ".next/BUILD_ID",
                ".next/static/chunks/app.js",
                "public/icon",
            ] {
                assert_eq!(fs::read_to_string(out.join(path))?, version);
            }
            assert_eq!(fs::read_to_string(out.join("server.js"))?, "start()");
            for path in [".next/cache", "public/obsolete", ".next/static/obsolete"] {
                assert!(!out.join(path).exists(), "{path}");
            }
            let expected = if round % 2 == 1 { "b" } else { "a" };
            for file in &files {
                assert_eq!(fs::read_to_string(out.join(file))?, expected);
            }
            let ms = |time: std::time::Duration| time.as_secs_f64() * 1000.0;
            let inventory = checked - start;
            let checks = prepared - checked;
            let rescan = rescanned - prepared;
            let publication = done - publish;
            eprintln!(
                "round={round} inventory_ms={:.3} checks_ms={:.3} rescan_ms={:.3} publish_ms={:.3} total_ms={:.3}",
                ms(inventory),
                ms(checks),
                ms(rescan),
                ms(publication),
                ms(inventory + checks + rescan + publication)
            );
        }
        Ok(())
    }

    #[test]
    #[ignore = "explicit synthetic timing sample"]
    fn measure_build_materialization() -> R<()> {
        use std::time::Instant;
        for _ in 0..5 {
            let state = tempdir()?;
            let work = tempdir()?;
            let build = Build::prepare(work.path(), state.path(), "key")?;
            output(work.path())?;
            for (base, folders) in [
                (".next/standalone/node_modules", 40),
                (".next/static", 8),
                ("public", 8),
                (".next/cache", 12),
            ] {
                for n in 0..folders {
                    let dir = work.path().join(base).join(format!("module{n}"));
                    fs::create_dir_all(&dir)?;
                    for i in 0..100 {
                        fs::write(dir.join(format!("file{i}")), [b' '; 4096])?;
                    }
                }
            }
            let start = Instant::now();
            let out = build.publish(1)?;
            let published = Instant::now();
            work.close()?;
            let dropped = Instant::now();
            let again = tempdir()?;
            assert!(Build::prepare(again.path(), state.path(), "key")?.restored());
            let done = Instant::now();
            assert!(out.join("node_modules/module39/file99").is_file());
            assert!(again.path().join(".next/cache/module11/file99").is_file());
            eprintln!(
                "6800 x 4096 bytes, ms: publish {}, drop {}, restore {}, total {}",
                (published - start).as_millis(),
                (dropped - published).as_millis(),
                (done - dropped).as_millis(),
                (done - start).as_millis()
            );
        }
        Ok(())
    }
}
