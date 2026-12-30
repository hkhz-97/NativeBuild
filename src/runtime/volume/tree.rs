//! Offline volume copies. Only metadata and contents below the private root
//! enter the backup digest. Filesystem identities are for race detection.
use crate::R;
use nix::{errno::Errno, libc};
use sha2::{Digest, Sha256};
use std::ffi::{CStr, CString, OsStr};
use std::fs::{File, Metadata, Permissions};
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd, IntoRawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Component, Path, PathBuf};

const CHANGED: &str = "Volume changed during snapshot";
const MAX_ENTRIES: usize = 500_000;
const MAX_DEPTH: usize = 64;

fn open(parent: &File, name: &CStr, flags: i32) -> R<File> {
    let flags = flags | libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK;
    let fd = unsafe { libc::openat(parent.as_raw_fd(), name.as_ptr(), flags, 0o600_i32) };
    if fd < 0 {
        return Err(io::Error::last_os_error().into());
    }
    // A successful openat returns an owned descriptor.
    Ok(unsafe { File::from_raw_fd(fd) })
}

fn root(path: &Path) -> R<File> {
    if !path.is_absolute() || path.parent().is_none() {
        return Err("Expected an absolute volume directory".into());
    }
    let mut dir = File::open("/")?;
    for component in path.components().skip(1) {
        let Component::Normal(name) = component else {
            return Err("Invalid volume path".into());
        };
        dir = open(&dir, &CString::new(name.as_bytes())?, libc::O_DIRECTORY)?;
    }
    Ok(dir)
}

fn names(dir: &File, remaining: &mut usize) -> R<Vec<CString>> {
    struct Stream(*mut libc::DIR);
    impl Drop for Stream {
        fn drop(&mut self) {
            unsafe {
                libc::closedir(self.0);
            }
        }
    }
    let file = dir.try_clone()?;
    let raw = unsafe { libc::fdopendir(file.as_raw_fd()) };
    if raw.is_null() {
        return Err(io::Error::last_os_error().into());
    }
    // fdopendir takes ownership on success. Copy d_name before the next readdir.
    let _ = file.into_raw_fd();
    let stream = Stream(raw);
    let mut entries = Vec::new();
    loop {
        Errno::clear();
        let entry = unsafe { libc::readdir(stream.0) };
        if entry.is_null() {
            if Errno::last_raw() != 0 {
                return Err(io::Error::last_os_error().into());
            }
            break;
        }
        let name = unsafe { CStr::from_ptr((*entry).d_name.as_ptr()) };
        if !matches!(name.to_bytes(), b"." | b"..") {
            *remaining = remaining.checked_sub(1).ok_or("Too many volume entries")?;
            entries.push(name.to_owned());
        }
    }
    entries.sort_unstable();
    Ok(entries)
}

fn child(dir: &File, name: &CStr, device: u64) -> R<(File, Metadata)> {
    let mut stat = std::mem::MaybeUninit::uninit();
    let result = unsafe {
        libc::fstatat(
            dir.as_raw_fd(),
            name.as_ptr(),
            stat.as_mut_ptr(),
            libc::AT_SYMLINK_NOFOLLOW,
        )
    };
    if result != 0 {
        return Err(io::Error::last_os_error().into());
    }
    let before = unsafe { stat.assume_init() };
    let flags = match before.st_mode & libc::S_IFMT {
        libc::S_IFDIR => libc::O_DIRECTORY,
        libc::S_IFREG if before.st_nlink == 1 => libc::O_RDONLY,
        _ => return Err("Volumes cannot contain links or special files".into()),
    };
    let file = open(dir, name, flags)?;
    let meta = file.metadata()?;
    if meta.dev() != device
        || meta.ino() != before.st_ino
        || !(meta.is_dir() || (meta.is_file() && meta.nlink() == 1))
    {
        return Err(CHANGED.into());
    }
    Ok((file, meta))
}

fn create(parent: &File, name: &CStr, directory: bool) -> R<File> {
    if directory {
        if unsafe { libc::mkdirat(parent.as_raw_fd(), name.as_ptr(), 0o700) } != 0 {
            return Err(io::Error::last_os_error().into());
        }
        open(parent, name, libc::O_DIRECTORY)
    } else {
        open(parent, name, libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL)
    }
}

// Hand one entry to the drive. On macOS `sync_all` also empties the whole drive
// cache, which costs milliseconds per file. `snapshot` does that once at the end.
fn hand_over(file: &File) -> R<()> {
    #[cfg(target_os = "macos")]
    if unsafe { libc::fsync(file.as_raw_fd()) } == 0 {
        return Ok(());
    }
    // Other systems need the full call. On macOS it retries or reports the failure.
    Ok(file.sync_all()?)
}

struct Walk {
    remaining: usize,
    proof: Sha256,
    contents: Option<Sha256>,
    buffer: Vec<u8>,
}

impl Walk {
    fn new(read_contents: bool) -> Self {
        Self {
            remaining: MAX_ENTRIES,
            proof: Sha256::new(),
            contents: read_contents.then(Sha256::new),
            buffer: vec![0; 128 * 1024],
        }
    }

    fn record(&mut self, path: &Path, meta: &Metadata) {
        let bytes = path.as_os_str().as_bytes();
        for hash in std::iter::once(&mut self.proof).chain(self.contents.iter_mut()) {
            hash.update((bytes.len() as u64).to_le_bytes());
            hash.update(bytes);
            hash.update(meta.mode().to_le_bytes());
            if meta.is_file() {
                hash.update(meta.len().to_le_bytes());
            }
        }
        self.identity(meta);
    }

    fn identity(&mut self, meta: &Metadata) {
        self.proof.update(meta.dev().to_le_bytes());
        self.proof.update(meta.ino().to_le_bytes());
        self.proof.update(meta.ctime().to_le_bytes());
        self.proof.update(meta.ctime_nsec().to_le_bytes());
        self.proof.update(meta.mtime().to_le_bytes());
        self.proof.update(meta.mtime_nsec().to_le_bytes());
    }

    fn visit(
        &mut self,
        dir: &File,
        dest: Option<&File>,
        path: &mut PathBuf,
        depth: usize,
    ) -> R<()> {
        if depth > MAX_DEPTH {
            return Err("Volume tree too deep".into());
        }
        let parent = dir.metadata()?;
        let entries = names(dir, &mut self.remaining)?;
        // A failed copy must be removable without changing the source modes.
        if !entries.is_empty() && parent.mode() & 0o300 != 0o300 {
            return Err("Nonempty volume directories need owner write and search access".into());
        }
        for name in entries {
            let (mut file, meta) = child(dir, &name, parent.dev())?;
            path.push(OsStr::from_bytes(name.to_bytes()));
            self.record(path, &meta);
            #[cfg(target_os = "macos")]
            if let Some(target) = dest.filter(|_| meta.is_file() && meta.len() >= 128 * 1024) {
                // Both descriptors are pinned. The kernel creates a new file
                // or leaves the name free for the exclusive streaming copy.
                let result = unsafe {
                    libc::fclonefileat(file.as_raw_fd(), target.as_raw_fd(), name.as_ptr(), 0)
                };
                if result == 0 {
                    hand_over(&open(target, &name, libc::O_RDONLY)?)?;
                    path.pop();
                    continue;
                }
            }
            let mut out = dest.map(|d| create(d, &name, meta.is_dir())).transpose()?;
            if meta.is_dir() {
                self.visit(&file, out.as_ref(), path, depth + 1)?;
            } else if self.contents.is_some() || out.is_some() {
                let mut left = meta.len();
                while left > 0 {
                    let len = left.min(self.buffer.len() as u64) as usize;
                    let data = &mut self.buffer[..len];
                    file.read_exact(data)?;
                    if let Some(hash) = &mut self.contents {
                        hash.update(&*data);
                    }
                    if let Some(dest) = &mut out {
                        dest.write_all(data)?;
                    }
                    left -= len as u64;
                }
            }
            if let Some(dest) = out {
                dest.set_permissions(Permissions::from_mode(meta.mode() & 0o7777))?;
                hand_over(&dest)?;
            }
            path.pop();
        }
        Ok(())
    }

    fn run(&mut self, source: &Path, dest: Option<&File>) -> R<()> {
        let dir = root(source)?;
        self.identity(&dir.metadata()?);
        self.visit(&dir, dest, &mut PathBuf::new(), 0)
    }

    fn finish(self, source: &Path) -> R<String> {
        // An earlier file can change without touching its parent directory.
        let mut check = Walk::new(false);
        check.run(source, None)?;
        if self.proof.finalize() != check.proof.finalize() {
            return Err(CHANGED.into());
        }
        Ok(format!("{:x}", self.contents.unwrap().finalize()))
    }
}

pub(super) fn snapshot(source: &Path, destination: Option<&Path>) -> R<String> {
    let dest = if let Some(path) = destination {
        let dir = root(path)?;
        if path.starts_with(source) || source.starts_with(path) || !names(&dir, &mut 1)?.is_empty()
        {
            return Err("Expected a separate empty destination".into());
        }
        Some(dir)
    } else {
        None
    };
    let mut first = Walk::new(dest.is_none());
    first.run(source, dest.as_ref())?;
    if let (Some(dir), Some(path)) = (dest, destination) {
        // Every entry reached the drive above. This also empties its cache, so the
        // whole copy is durable before the caller publishes it.
        dir.sync_all()?;
        let current = root(path)?.metadata()?;
        let held = dir.metadata()?;
        if (held.dev(), held.ino()) != (current.dev(), current.ino()) {
            return Err("Snapshot destination changed".into());
        }
        return std::thread::scope(|scope| {
            let copied = scope.spawn(|| snapshot(path, None).map_err(|e| e.to_string()));
            let mut original = Walk::new(true);
            original.run(source, None)?;
            if original.proof.clone().finalize() != first.proof.finalize() {
                return Err(CHANGED.into());
            }
            let digest = original.finish(source)?;
            if copied
                .join()
                .map_err(|_| "Snapshot verification failed")??
                != digest
            {
                return Err("Copied data differs from source".into());
            }
            Ok(digest)
        });
    }
    first.finish(source)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs::{self, Permissions};
    use std::os::unix::fs::{symlink, PermissionsExt};
    use std::os::unix::net::UnixListener;
    use tempfile::tempdir;

    #[test]
    fn snapshot_preserves_sorted_contents_directories_and_modes() -> R<()> {
        let temp = tempdir()?;
        let root = temp.path().canonicalize()?;
        let source = root.join("source");
        let copy = root.join("copy");
        fs::create_dir_all(source.join("empty"))?;
        fs::create_dir_all(source.join("nested"))?;
        fs::create_dir(&copy)?;
        fs::write(source.join("nested/data"), vec![1; 200_000])?;
        fs::write(source.join("a"), b"new")?;
        fs::set_permissions(source.join("nested/data"), Permissions::from_mode(0o640))?;
        fs::set_permissions(source.join("empty"), Permissions::from_mode(0o500))?;
        let digest = snapshot(&source, Some(&copy))?;
        assert_eq!(digest.len(), 64);
        assert!(digest
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()));
        assert_eq!(digest, snapshot(&copy, None)?);
        assert_eq!(digest, snapshot(&source, None)?);
        assert_eq!(fs::read(copy.join("nested/data"))?, vec![1; 200_000]);
        assert_eq!(
            fs::metadata(copy.join("nested/data"))?.permissions().mode() & 0o777,
            0o640
        );
        assert_eq!(
            fs::metadata(copy.join("empty"))?.permissions().mode() & 0o777,
            0o500
        );
        fs::write(source.join("a"), b"old")?;
        assert_ne!(digest, snapshot(&source, None)?);
        fs::write(source.join("a"), b"new")?;
        assert_eq!(digest, snapshot(&source, None)?);
        fs::set_permissions(source.join("empty"), Permissions::from_mode(0o700))?;
        assert_ne!(digest, snapshot(&source, None)?);
        fs::remove_dir(copy.join("empty"))?;
        assert_ne!(digest, snapshot(&copy, None)?);
        Ok(())
    }

    #[test]
    fn rechecks_content_changes_and_directory_replacement() -> R<()> {
        let temp = tempdir()?;
        let root = temp.path().canonicalize()?;
        let source = root.join("source");
        fs::create_dir_all(source.join("sub"))?;
        let data = source.join("sub/data");
        fs::write(&data, b"before")?;
        let mut pass = Walk::new(true);
        pass.run(&source, None)?;
        fs::write(&data, b"after")?;
        assert_eq!(pass.finish(&source).unwrap_err().to_string(), CHANGED);

        let mut pass = Walk::new(true);
        pass.run(&source, None)?;
        fs::rename(source.join("sub"), root.join("moved"))?;
        symlink(root.join("moved"), source.join("sub"))?;
        assert!(pass.finish(&source).is_err());
        Ok(())
    }

    #[test]
    fn checks_device_before_reading_contents_and_limits_depth() -> R<()> {
        let temp = tempdir()?;
        let source = temp.path().canonicalize()?;
        fs::write(source.join("data"), b"content")?;
        let dir = root(&source)?;
        let other = dir.metadata()?.dev().wrapping_add(1);
        assert!(child(&dir, c"data", other).is_err());
        let mut path = source.clone();
        for _ in 0..=MAX_DEPTH {
            path.push("d");
            fs::create_dir(&path)?;
        }
        assert!(snapshot(&source, None).is_err());
        Ok(())
    }

    #[test]
    fn refuses_linked_roots_descendants_and_non_files() -> R<()> {
        let temp = tempdir()?;
        let root = temp.path().canonicalize()?;
        let source = root.join("source");
        let outside = root.join("outside");
        fs::create_dir_all(source.join("sub"))?;
        fs::create_dir_all(outside.join("sub"))?;
        fs::write(outside.join("private"), b"secret")?;
        symlink(&outside, root.join("link"))?;
        assert!(snapshot(&root.join("link/sub"), None).is_err());
        assert!(snapshot(&source, Some(&root.join("link/sub"))).is_err());
        assert!(snapshot(&source, Some(&source.join("sub"))).is_err());
        let target = source.join("escape");
        symlink(&outside, &target)?;
        assert!(snapshot(&source, None).is_err());
        fs::remove_file(&target)?;
        fs::hard_link(outside.join("private"), &target)?;
        assert!(snapshot(&source, None).is_err());
        fs::remove_file(&target)?;
        let _socket = UnixListener::bind(&target)?;
        assert!(snapshot(&source, None).is_err());
        Ok(())
    }

    #[test]
    fn refuses_existing_output_and_keeps_source_after_copy_failure() -> R<()> {
        let temp = tempdir()?;
        let root = temp.path().canonicalize()?;
        let source = root.join("source");
        let copy = root.join("copy");
        fs::create_dir(&source)?;
        fs::create_dir(&copy)?;
        fs::write(source.join("a"), b"original")?;
        fs::write(copy.join("a"), b"existing")?;
        assert!(snapshot(&source, Some(&copy)).is_err());
        assert_eq!(fs::read(copy.join("a"))?, b"existing");
        fs::remove_file(copy.join("a"))?;
        symlink(&source, source.join("z"))?;
        assert!(snapshot(&source, Some(&copy)).is_err());
        assert_eq!(fs::read(source.join("a"))?, b"original");
        assert!(!copy.join("z").exists());
        Ok(())
    }
}
