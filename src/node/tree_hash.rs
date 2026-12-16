//! Content-address a private copy without following package links.

use crate::R;
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::fs::{self, File, Metadata};
use std::io::{self, Read};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

const POLL: Duration = Duration::from_millis(25);
const CHANGED: &str = "Tree changed during hashing";

struct Entry {
    path: PathBuf,
    meta: Metadata,
}

// Times and inode numbers are race checks only. Copies have different identities.
fn proof(m: &Metadata) -> (u64, u64, u32, u64, u64, i64, i64, i64, i64) {
    (
        m.dev(),
        m.ino(),
        m.mode(),
        m.nlink(),
        m.len(),
        m.mtime(),
        m.mtime_nsec(),
        m.ctime(),
        m.ctime_nsec(),
    )
}

fn check(mut cancelled: impl FnMut() -> R<bool>) -> R<()> {
    if cancelled()? {
        return Err("Tree hashing cancelled".into());
    }
    Ok(())
}

fn field(hash: &mut Sha256, path: &Path) {
    let bytes = path.as_os_str().as_encoded_bytes();
    hash.update((bytes.len() as u64).to_le_bytes());
    hash.update(bytes);
}

// Allow npm's ../package/bin and Next's ../../node_modules/package aliases.
// A parent step after an alias can escape even if the spelling looks local.
fn target(entry: &Path, root: &Path, dirs: &HashSet<&Path>) -> io::Result<PathBuf> {
    let value = fs::read_link(entry)?;
    let mut at = entry.parent().unwrap().to_owned();
    for part in value.components() {
        match part {
            Component::Normal(name) => {
                at.push(name);
            }
            Component::CurDir => (),
            Component::ParentDir if at != root && dirs.contains(at.as_path()) => {
                at.pop();
            }
            _ => {
                return Err(io::Error::other(
                    "Link escapes the tree or crosses an alias",
                ))
            }
        }
    }
    Ok(value)
}

fn content(entry: &Entry, buffer: &mut [u8], stop: &AtomicBool) -> io::Result<[u8; 32]> {
    #[cfg(target_os = "macos")]
    let flags = nix::libc::O_NOFOLLOW_ANY;
    #[cfg(not(target_os = "macos"))]
    let flags = nix::libc::O_NOFOLLOW;
    let mut file = File::options()
        .read(true)
        .custom_flags(flags | nix::libc::O_NONBLOCK)
        .open(&entry.path)?;
    let mut left = entry.meta.len();
    let mut hash = Sha256::new();
    while left > 0 {
        if stop.load(Ordering::Relaxed) {
            return Err(io::Error::other("Tree hashing cancelled"));
        }
        let size = left.min(buffer.len() as u64) as usize;
        file.read_exact(&mut buffer[..size])?;
        hash.update(&buffer[..size]);
        left -= size as u64;
    }
    if proof(&file.metadata()?) != proof(&entry.meta) {
        return Err(io::Error::other(CHANGED));
    }
    Ok(hash.finalize().into())
}

// Keep SQLite polling on the caller's thread. Joining ordered chunks makes
// the result independent of worker count and scheduling.
pub(crate) fn parallel<T: Sync, U: Send>(
    items: &[T],
    mut cancelled: impl FnMut() -> R<bool>,
    action: impl Fn(&[T], &AtomicBool) -> io::Result<U> + Sync,
) -> R<Vec<U>> {
    let stop = AtomicBool::new(false);
    std::thread::scope(|scope| {
        let (tx, rx) = std::sync::mpsc::channel::<()>();
        let mut jobs = Vec::new();
        let action = &action;
        let stop = &stop;
        for chunk in items.chunks(items.len().div_ceil(8).max(64)) {
            let done = tx.clone();
            jobs.push(scope.spawn(move || {
                let _guard = done;
                action(chunk, stop)
            }));
        }
        drop(tx);
        while matches!(
            rx.recv_timeout(POLL),
            Err(std::sync::mpsc::RecvTimeoutError::Timeout)
        ) {
            if let Err(e) = check(&mut cancelled) {
                stop.store(true, Ordering::Relaxed);
                return Err(e);
            }
        }
        jobs.into_iter()
            .map(|job| Ok(job.join().map_err(|_| "Tree hash worker failed")??))
            .collect()
    })
}

pub fn digest(root: &Path, cancelled: &impl Fn() -> R<bool>) -> R<String> {
    check(cancelled)?;
    let meta = root.symlink_metadata()?;
    if !meta.is_dir() {
        return Err("Expected a real tree root".into());
    }
    let root = root.canonicalize()?;
    let mut entries = vec![Entry {
        path: root.clone(),
        meta,
    }];
    let mut paths = Vec::new();
    let mut poll = Instant::now();
    let mut i = 0;
    while i < entries.len() {
        if poll.elapsed() >= POLL {
            check(cancelled)?;
            poll = Instant::now();
        }
        for item in fs::read_dir(&entries[i].path)? {
            if entries.len() + paths.len() >= 500_000 {
                return Err("Tree exceeds 500,000 entries".into());
            }
            if poll.elapsed() >= POLL {
                check(cancelled)?;
                poll = Instant::now();
            }
            let item = item?;
            if item.file_type()?.is_dir() {
                let meta = item.metadata()?;
                if !meta.is_dir() {
                    return Err(CHANGED.into());
                }
                entries.push(Entry {
                    path: item.path(),
                    meta,
                });
            } else {
                paths.push(item.path());
            }
        }
        i += 1;
    }
    let metadata = parallel(&paths, cancelled, |chunk, stop| {
        chunk
            .iter()
            .map(|path| {
                if stop.load(Ordering::Relaxed) {
                    return Err(io::Error::other("Tree hashing cancelled"));
                }
                let meta = path.symlink_metadata()?;
                if meta.nlink() != 1 || !(meta.is_file() || meta.is_symlink()) {
                    return Err(io::Error::other(
                        "Unexpected hard link or special file in tree",
                    ));
                }
                Ok(meta)
            })
            .collect::<io::Result<Vec<_>>>()
    })?;
    check(cancelled)?;
    entries.extend(
        paths
            .into_iter()
            .zip(metadata.into_iter().flatten())
            .map(|(path, meta)| Entry { path, meta }),
    );
    entries.sort_unstable_by(|a, b| a.path.as_os_str().cmp(b.path.as_os_str()));
    let dirs: HashSet<_> = entries
        .iter()
        .filter(|e| e.meta.is_dir())
        .map(|e| e.path.as_path())
        .collect();
    let mut hash = Sha256::new();
    hash.update(b"nativebuild-tree-v1\0");
    hash.update((entries.len() as u64).to_le_bytes());
    let mut files = Vec::new();
    for entry in &entries {
        if poll.elapsed() >= POLL {
            check(cancelled)?;
            poll = Instant::now();
        }
        field(&mut hash, entry.path.strip_prefix(&root)?);
        hash.update(entry.meta.mode().to_le_bytes()); // Includes the file type.
        if entry.meta.is_file() {
            files.push(entry);
        } else if entry.meta.is_symlink() {
            field(&mut hash, &target(&entry.path, &root, &dirs)?);
        }
    }

    let digests = parallel(&files, cancelled, |chunk, stop| {
        let mut buffer = vec![0; 128 * 1024];
        chunk
            .iter()
            .map(|entry| content(entry, &mut buffer, stop))
            .collect::<io::Result<Vec<_>>>()
    })?;
    for digest in digests.into_iter().flatten() {
        hash.update(digest);
    }
    check(cancelled)?;
    // Catch late edits, renamed entries and additions to already visited directories.
    parallel(&entries, cancelled, |chunk, stop| {
        for entry in chunk {
            if stop.load(Ordering::Relaxed)
                || proof(&entry.path.symlink_metadata()?) != proof(&entry.meta)
            {
                return Err(io::Error::other(CHANGED));
            }
        }
        Ok(())
    })?;
    Ok(format!("{:x}", hash.finalize()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::{symlink, PermissionsExt};
    use std::os::unix::net::UnixListener;
    use tempfile::tempdir;

    #[test]
    fn hashes_relative_names_contents_modes_and_targets() -> R<()> {
        let a = tempdir()?;
        let b = tempdir()?;
        for (root, names) in [(a.path(), ["x", "y"]), (b.path(), ["y", "x"])] {
            fs::create_dir(root.join(".bin"))?;
            for name in names {
                fs::write(root.join(name), "file")?;
            }
            symlink("../x", root.join(".bin/tool"))?;
        }
        let hash = digest(a.path(), &|| Ok(false))?;
        let root = b.path();
        let other = || digest(root, &|| Ok(false));
        assert_eq!(hash, other()?);
        fs::create_dir(root.join("empty"))?;
        assert_ne!(hash, other()?);
        fs::remove_dir(root.join("empty"))?;
        fs::remove_file(root.join(".bin/tool"))?;
        symlink("../y", root.join(".bin/tool"))?;
        assert_ne!(hash, other()?);
        fs::remove_file(root.join(".bin/tool"))?;
        symlink("../x", root.join(".bin/tool"))?;
        fs::write(root.join("x"), "edit")?;
        assert_ne!(hash, other()?);
        fs::write(root.join("x"), "file")?;
        assert_eq!(hash, other()?);
        fs::rename(root.join("y"), root.join("z"))?;
        assert_ne!(hash, other()?);
        fs::rename(root.join("z"), root.join("y"))?;
        fs::set_permissions(root.join("x"), fs::Permissions::from_mode(0o711))?;
        assert_ne!(hash, other()?);
        Ok(())
    }

    #[test]
    fn refuses_escaping_links_hardlinks_and_special_files() -> R<()> {
        let t = tempdir()?;
        let root = t.path();
        let path = root.join("entry");
        let rejected = || digest(root, &|| Ok(false)).is_err();
        for target in ["../outside", "/absolute", "foo/../../escape"] {
            symlink(target, &path)?;
            assert!(rejected());
            fs::remove_file(&path)?;
        }
        symlink(".", root.join("alias"))?;
        symlink("alias/../escape", &path)?;
        assert!(rejected());
        fs::remove_file(&path)?;
        fs::remove_file(root.join("alias"))?;
        fs::write(root.join("regular"), "data")?;
        fs::hard_link(root.join("regular"), &path)?;
        assert!(rejected());
        fs::remove_file(&path)?;
        let _sock = UnixListener::bind(path)?;
        assert!(rejected());
        Ok(())
    }

    #[test]
    fn cancellation_and_mutation_abort_hashing() -> R<()> {
        let t = tempdir()?;
        let root = t.path();
        let file = root.join("x");
        fs::write(&file, "original")?;
        assert!(digest(root, &|| Ok(true)).is_err());
        let calls = std::cell::Cell::new(0);
        let result = digest(root, &|| {
            calls.set(calls.get() + 1);
            if calls.get() == 2 {
                fs::write(&file, "modified")?;
            }
            Ok(false)
        });
        assert!(result.is_err());
        Ok(())
    }
}
