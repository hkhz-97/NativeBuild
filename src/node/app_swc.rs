//! Reuse a single project-private SWC package without linking into an install.
//! Only a build explicitly approved for private SWC reuse can take a lease.
use crate::R;
use nix::libc;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::ffi::{CString, OsString};
use std::fs::{self, DirBuilder, File, Metadata};
use std::io::{self, ErrorKind, Read, Write};
use std::os::fd::AsRawFd;
use std::os::macos::fs::MetadataExt as _;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::Command;

const PACKAGE: &str = "@next/swc-darwin-arm64";
const ADDON: &str = "next-swc.darwin-arm64.node";
const SANDBOX: &str = "/usr/bin/sandbox-exec";

// Keep the package, its ancestors and its storage location protected even
// in children remaining after the command exits. Other outputs stay writable.
const PROFILE: &str = r#"
(version 1)
(allow default)
(deny file-write*
    (subpath (param "PACKAGE"))
    (literal (param "VENDOR"))
    (literal (param "MODULES"))
    (literal (param "WORK"))
    (literal (param "TEMP"))
    (literal (param "STATE"))
    (subpath (param "STORE")))
"#;

#[derive(PartialEq, Eq)]
struct Stamp {
    dev: u64,
    ino: u64,
    ctime: (i64, i64),
    modified: (i64, i64),
    size: u64,
    mode: u32,
    owner: u32,
    group: u32,
    provenance: Vec<u8>,
}

// libSystem returns a separately allocated ACL, or ENOENT when none
// exists. An ACL can grant writes or deny execution despite the mode bits.
fn without_acl(file: &File) -> bool {
    unsafe extern "C" {
        fn acl_get_fd(fd: libc::c_int) -> *mut libc::c_void;
        fn acl_free(acl: *mut libc::c_void) -> libc::c_int;
    }
    nix::errno::Errno::clear();
    // The descriptor remains open. Free a returned ACL exactly once.
    let acl = unsafe { acl_get_fd(file.as_raw_fd()) };
    if acl.is_null() {
        return io::Error::last_os_error().raw_os_error() == Some(libc::ENOENT);
    }
    unsafe {
        acl_free(acl);
    }
    false
}

// Permit only absent attributes or matching system provenance. In particular,
// a quarantine attribute or unreadable metadata requires the ordinary clone.
fn provenance(file: &File) -> io::Result<Vec<u8>> {
    const NAME: &std::ffi::CStr = c"com.apple.provenance";
    let mut names = [0u8; NAME.to_bytes_with_nul().len()];
    // Both calls use the live descriptor, a bounded writable slice and, for
    // the value lookup, a NUL-terminated static attribute name.
    let n =
        unsafe { libc::flistxattr(file.as_raw_fd(), names.as_mut_ptr().cast(), names.len(), 0) };
    if n == 0 {
        return Ok(Vec::new());
    }
    if n != names.len() as isize || names.as_slice() != NAME.to_bytes_with_nul() {
        return Err(ErrorKind::InvalidData.into());
    }
    let mut bytes = [0u8; 256];
    let len = unsafe {
        libc::fgetxattr(
            file.as_raw_fd(),
            NAME.as_ptr(),
            bytes.as_mut_ptr().cast(),
            bytes.len(),
            0,
            0,
        )
    };
    if len <= 0 || len as usize > bytes.len() {
        return Err(ErrorKind::InvalidData.into());
    }
    Ok(bytes[..len as usize].to_vec())
}

impl Stamp {
    fn read(file: &File, meta: Metadata) -> io::Result<Self> {
        if meta.st_flags() != 0 || meta.mode() & 0o7000 != 0 {
            return Err(ErrorKind::PermissionDenied.into());
        }
        Ok(Self {
            dev: meta.dev(),
            ino: meta.ino(),
            ctime: (meta.ctime(), meta.ctime_nsec()),
            modified: (meta.mtime(), meta.mtime_nsec()),
            size: meta.len(),
            mode: meta.mode(),
            owner: meta.uid(),
            group: meta.gid(),
            provenance: provenance(file)?,
        })
    }

    fn matches_open_file(&self, file: &File) -> bool {
        file.metadata().is_ok_and(|meta| {
            meta.nlink() == 1 && Self::read(file, meta).as_ref().is_ok_and(|now| now == self)
        })
    }

    fn same_access(&self, other: &Self) -> bool {
        self.mode == other.mode
            && self.owner == other.owner
            && self.group == other.group
            && self.provenance == other.provenance
    }

    fn append(&self, hash: &mut Sha256) {
        hash.update(self.dev.to_le_bytes());
        hash.update(self.ino.to_le_bytes());
        hash.update(self.ctime.0.to_le_bytes());
        hash.update(self.ctime.1.to_le_bytes());
        hash.update(self.modified.0.to_le_bytes());
        hash.update(self.modified.1.to_le_bytes());
        hash.update(self.size.to_le_bytes());
        hash.update(self.mode.to_le_bytes());
        hash.update(self.owner.to_le_bytes());
        hash.update(self.group.to_le_bytes());
        hash.update((self.provenance.len() as u64).to_le_bytes());
        hash.update(&self.provenance);
    }
}

#[derive(PartialEq, Eq)]
struct Package {
    root: Stamp,
    files: BTreeMap<OsString, Stamp>,
}

fn open(path: &Path) -> io::Result<File> {
    let file = File::options()
        .read(true)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW_ANY)
        .open(path)?;
    let m = file.metadata()?;
    if m.mode() & 0o022 != 0 || m.uid() != unsafe { libc::geteuid() } || !without_acl(&file) {
        return Err(ErrorKind::PermissionDenied.into());
    }
    Ok(file)
}

fn regular(path: &Path) -> io::Result<File> {
    let file = open(path)?;
    let m = file.metadata()?;
    if !m.is_file() || m.nlink() != 1 {
        return Err(ErrorKind::InvalidData.into());
    }
    Ok(file)
}

fn private(path: &Path) -> io::Result<File> {
    match DirBuilder::new().mode(0o700).create(path) {
        Err(err) if err.kind() == ErrorKind::AlreadyExists => {}
        other => other?,
    }
    let file = open(path)?;
    let meta = file.metadata()?;
    if !meta.is_dir() || meta.mode() & 0o077 != 0 {
        return Err(ErrorKind::PermissionDenied.into());
    }
    Ok(file)
}

impl Package {
    fn read(path: &Path) -> io::Result<Self> {
        let directory = open(path)?;
        let metadata = directory.metadata()?;
        if !metadata.is_dir() {
            return Err(ErrorKind::InvalidData.into());
        }
        let root = Stamp::read(&directory, metadata)?;
        let mut files = BTreeMap::new();
        for entry in fs::read_dir(path)? {
            let entry = entry?;
            if !entry.file_type()?.is_file() {
                return Err(ErrorKind::InvalidData.into());
            }
            let file = regular(&entry.path())?;
            files.insert(entry.file_name(), Stamp::read(&file, file.metadata()?)?);
        }
        if !files.contains_key(std::ffi::OsStr::new(ADDON))
            || !files.contains_key(std::ffi::OsStr::new("package.json"))
        {
            return Err(ErrorKind::InvalidData.into());
        }
        Ok(Self { root, files })
    }

    fn moved_to(&self, path: &Path) -> R<Self> {
        let current = Self::read(path)?;
        // A directory rename changes its ctime, but no member should change.
        if self.root.dev != current.root.dev
            || self.root.ino != current.root.ino
            || !self.root.same_access(&current.root)
            || self.files != current.files
        {
            return Err("Next compiler package changed during transfer".into());
        }
        Ok(current)
    }

    // Bind every member to the installation and protected path. This receipt
    // can reject stale slots. It never substitutes for comparing file bytes.
    fn receipt(&self, scope: &str) -> String {
        let mut hash = Sha256::new_with_prefix(scope.as_bytes());
        self.root.append(&mut hash);
        for (name, stamp) in &self.files {
            let bytes = name.as_encoded_bytes();
            hash.update((bytes.len() as u64).to_le_bytes());
            hash.update(bytes);
            stamp.append(&mut hash);
        }
        format!("{:x}", hash.finalize())
    }

    fn matches(
        &self,
        path: &Path,
        other: &Self,
        saved: &Path,
        cancelled: &impl Fn() -> R<bool>,
    ) -> R<bool> {
        if !self.root.same_access(&other.root) || self.files.len() != other.files.len() {
            return Ok(false);
        }
        let mut left = vec![0; 256 * 1024];
        let mut right = vec![0; left.len()];
        for (name, entry) in &self.files {
            let Some(copy) = other.files.get(name) else {
                return Ok(false);
            };
            if entry.size != copy.size
                || !entry.same_access(copy)
                || entry.modified != copy.modified
            {
                return Ok(false);
            }
            let (Ok(mut a), Ok(mut b)) = (regular(&path.join(name)), regular(&saved.join(name)))
            else {
                return Ok(false);
            };
            let mut remaining = entry.size;
            while remaining > 0 {
                if (entry.size - remaining).is_multiple_of(4 * 1024 * 1024) && cancelled()? {
                    return Ok(false);
                }
                let n = remaining.min(left.len() as u64) as usize;
                if a.read_exact(&mut left[..n]).is_err()
                    || b.read_exact(&mut right[..n]).is_err()
                    || left[..n] != right[..n]
                {
                    return Ok(false);
                }
                remaining -= n as u64;
            }
            // An enclosing directory can change and return between path checks.
            // Bind the compared bytes to the actual descriptors before closing them.
            if !entry.matches_open_file(&a) || !copy.matches_open_file(&b) {
                return Ok(false);
            }
        }
        Ok(true)
    }
}

fn transfer(from: &Path, to: &Path, mode: u32) -> io::Result<()> {
    let from = CString::new(from.as_os_str().as_encoded_bytes())?;
    let to = CString::new(to.as_os_str().as_encoded_bytes())?;
    // Both paths stay NUL-terminated throughout the atomic rename.
    if unsafe { libc::renamex_np(from.as_ptr(), to.as_ptr(), mode) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

pub(super) fn installed(modules: &Path) -> bool {
    modules
        .join(PACKAGE)
        .join(ADDON)
        .symlink_metadata()
        .is_ok_and(|m| m.is_file())
}

// A compiler-only approval is specific to the eligible installed package.
// As with Next itself, recheck these tool identities after copying the install.
// The lease still validates all bytes independently against the private clone.
pub(super) fn approval_inputs(modules: &Path) -> Option<Vec<PathBuf>> {
    if !installed(modules) || !Path::new(SANDBOX).is_file() {
        return None;
    }
    let path = modules.join(PACKAGE);
    let package = Package::read(&path).ok()?;
    let mut inputs = vec![path.clone()];
    inputs.extend(package.files.into_keys().map(|name| path.join(name)));
    Some(inputs)
}

pub(super) struct Compiler {
    local: PathBuf,
    slot: PathBuf,
    scope: String,
    active: Package,
    lease: File,
    pub(super) restored: bool,
}

impl Drop for Compiler {
    fn drop(&mut self) {
        // An unrelated fork can hold a duplicate until exec. Only the
        // compiler owner should keep the slot locked.
        let _ = self.lease.unlock();
    }
}

impl Compiler {
    fn select(work: &Path, state: &Path, project: &Path) -> Option<Self> {
        // A collision falls back to a random snapshot. It is not a protected
        // location known to surviving children of any previous invocation.
        let expected = std::env::temp_dir().join(crate::workspace::build_name(project).ok()?);
        if work != expected
            || !work.symlink_metadata().ok()?.is_dir()
            || !Path::new(SANDBOX).is_file()
        {
            return None;
        }
        let work = work.canonicalize().ok()?;
        if open(&work).ok()?.metadata().ok()?.mode() & 0o077 != 0 {
            return None;
        }
        let local = work.join("node_modules").join(PACKAGE);
        let active = Package::read(&local).ok()?;
        let origin = project
            .canonicalize()
            .ok()?
            .join("node_modules")
            .join(PACKAGE);
        let source = Package::read(&origin).ok()?;
        let id = crate::workspace::project_id(project).ok()?;
        let scope = source.receipt(&format!(
            "{id}{}",
            crate::workspace::project_id(&work).ok()?
        ));
        let root = state.canonicalize().ok()?.join("next-swc-v1");
        private(&root).ok()?;
        let dir = root.join(id);
        let lease = private(&dir).ok()?;
        lease.try_lock().ok()?;
        if lease.metadata().ok()?.dev() != active.root.dev {
            return None;
        }
        Some(Self {
            local,
            // Reinstalling a package creates a new lease. Leave stale or foreign
            // entries alone instead of overwriting them or blocking later builds.
            slot: dir.join(&scope),
            scope,
            active,
            lease,
            restored: false,
        })
    }

    fn current_lease(&self) -> bool {
        let Ok(at) = open(self.slot.parent().unwrap()).and_then(|f| f.metadata()) else {
            return false;
        };
        self.lease
            .metadata()
            .is_ok_and(|m| at.mode() & 0o077 == 0 && at.dev() == m.dev() && at.ino() == m.ino())
    }

    fn staged(&self) -> io::Result<tempfile::TempDir> {
        if !self.current_lease() {
            return Err(ErrorKind::PermissionDenied.into());
        }
        tempfile::Builder::new()
            .permissions(fs::Permissions::from_mode(0o700))
            .tempdir_in(self.slot.parent().unwrap())
    }

    fn known(&self, path: &Path) -> Option<Package> {
        let meta = open(path).ok()?.metadata().ok()?;
        if !meta.is_dir() || meta.mode() & 0o077 != 0 || fs::read_dir(path).ok()?.count() != 2 {
            return None;
        }
        let package = Package::read(&path.join("package")).ok()?;
        let mut proof = regular(&path.join("scope")).ok()?;
        let mut bytes = [0; 64];
        if proof.metadata().ok()?.len() != 64
            || proof.read_exact(&mut bytes).is_err()
            || package.receipt(&self.scope).as_bytes() != bytes
        {
            return None;
        }
        Some(package)
    }

    pub(super) fn verify(&self) -> R<()> {
        if Package::read(&self.local)? != self.active {
            return Err("Next compiler changed during execution".into());
        }
        Ok(())
    }

    pub(super) fn prepare(
        work: &Path,
        state: &Path,
        project: &Path,
        cancelled: &impl Fn() -> R<bool>,
    ) -> R<Option<Self>> {
        let Some(mut slot) = Self::select(work, state, project) else {
            return Ok(None);
        };
        // Check before touching any retained package or running project code.
        // A build that started under the profile must never be attempted twice.
        if cancelled()?
            || !slot
                .command(Path::new("/usr/bin/true"), work)
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .status()
                .is_ok_and(|s| s.success())
        {
            return Ok(None);
        }
        match slot.slot.symlink_metadata() {
            Err(e) if e.kind() == ErrorKind::NotFound => (),
            Err(_) => return Ok(None),
            Ok(_) => {
                let Some(cached) = slot.known(&slot.slot) else {
                    return Ok(None);
                };
                if !slot.active.matches(
                    &slot.local,
                    &cached,
                    &slot.slot.join("package"),
                    cancelled,
                )? || cancelled()?
                {
                    return Ok(None);
                }
                let Ok(staging) = slot.staged() else {
                    return Ok(None);
                };
                let old = staging.path().join("previous");
                // Claim the complete proven slot. If anything was replaced in
                // the meantime, return it without overwriting another writer.
                if transfer(&slot.slot, &old, libc::RENAME_EXCL).is_err() {
                    return Ok(None);
                }
                let parked = old.join("package");
                if slot.known(&old).as_ref() != Some(&cached)
                    || slot.verify().is_err()
                    || transfer(&slot.local, &parked, libc::RENAME_SWAP).is_err()
                {
                    if transfer(&old, &slot.slot, libc::RENAME_EXCL).is_err() {
                        let _ = staging.keep();
                    }
                    return Ok(None);
                }
                // The old receipt and the unused fresh clone retire here. A
                // failed command leaves only the ordinary snapshot to clean.
                slot.active.moved_to(&parked)?;
                slot.active = cached.moved_to(&slot.local)?;
                slot.restored = true;
            }
        }
        slot.verify()?;
        Ok(Some(slot))
    }

    pub(super) fn command(&self, node: &Path, work: &Path) -> Command {
        let mut cmd = crate::task::node_command(Path::new(SANDBOX), work);
        let workspace = ["PACKAGE", "VENDOR", "MODULES", "WORK", "TEMP"]
            .into_iter()
            .zip(self.local.ancestors());
        let storage = ["STORE", "STATE"]
            .into_iter()
            .zip(self.slot.ancestors().skip(2));
        for (name, path) in workspace.chain(storage) {
            let mut parameter = OsString::from(format!("{name}="));
            parameter.push(path);
            cmd.arg("-D").arg(parameter);
        }
        cmd.args(["-p", PROFILE]).arg(node);
        cmd
    }

    // Only after validation, publication and a terminal success. A stale
    // writer cannot claim a different slot or overwrite a competing object.
    pub(super) fn save(self) -> R<()> {
        self.verify()?;
        let staging = self.staged()?;
        let dest = staging.path().join("package");
        transfer(&self.local, &dest, libc::RENAME_EXCL)?;
        let package = self.active.moved_to(&dest)?;
        File::options()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(staging.path().join("scope"))?
            .write_all(package.receipt(&self.scope).as_bytes())?;
        if !self.current_lease() || self.known(staging.path()).as_ref() != Some(&package) {
            return Err("Next compiler cache changed before commit".into());
        }
        transfer(staging.path(), &self.slot, libc::RENAME_EXCL)?;
        let _ = staging.keep();
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use tempfile::{tempdir, TempDir};

    fn write(path: &Path, contents: &str) -> R<()> {
        fs::write(path, contents)?;
        File::open(path)?
            .set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(123456))?;
        Ok(())
    }

    fn package(root: &Path) -> R<PathBuf> {
        let path = root.join("node_modules").join(PACKAGE);
        fs::create_dir_all(&path)?;
        write(&path.join(ADDON), "fixture")?;
        write(&path.join("package.json"), "{}")?;
        write(&path.join("README.md"), "tested")?;
        Ok(path)
    }

    struct Fixture {
        state: TempDir,
        project: TempDir,
        work: TempDir,
        local: PathBuf,
    }

    impl Fixture {
        fn new() -> R<Self> {
            let state = tempdir()?;
            let project = tempdir()?;
            let work = tempfile::Builder::new()
                .prefix(&crate::workspace::build_name(project.path())?)
                .rand_bytes(0)
                .permissions(fs::Permissions::from_mode(0o700))
                .tempdir()?;
            package(project.path())?;
            let local = package(work.path())?;
            Ok(Self {
                state,
                project,
                work,
                local,
            })
        }
        fn acquire(&self) -> R<Option<Compiler>> {
            Compiler::prepare(
                self.work.path(),
                self.state.path(),
                self.project.path(),
                &|| Ok(false),
            )
        }
        fn warm(&self) -> R<PathBuf> {
            let first = self.acquire()?.unwrap();
            assert!(!first.restored);
            let slot = first.slot.clone();
            first.save()?;
            assert!(!self.local.exists());
            package(self.work.path())?;
            Ok(slot)
        }
    }

    #[test]
    fn only_a_passed_owner_can_return_a_package() -> R<()> {
        let f = Fixture::new()?;
        let original = f.local.join(ADDON).metadata()?.ino();
        let slot = f.warm()?;
        let saved = slot.join("package").join(ADDON);
        assert_eq!(saved.metadata()?.ino(), original);
        let warm = f.acquire()?.unwrap();
        assert!(warm.restored);
        assert_eq!(f.local.join(ADDON).metadata()?.ino(), original);
        assert!(f.acquire()?.is_none());
        assert!(!slot.exists());
        warm.save()?;
        assert_eq!(saved.metadata()?.ino(), original);
        package(f.work.path())?;
        let failed = f.acquire()?.unwrap();
        assert!(failed.restored);
        drop(failed);
        assert!(!slot.exists());
        assert!(f.local.join(ADDON).exists());
        Ok(())
    }

    #[test]
    fn reinstall_starts_cold_and_can_warm_again_without_touching_the_previous_slot() -> R<()> {
        let f = Fixture::new()?;
        let old = f.warm()?;
        let source = f
            .project
            .path()
            .join("node_modules")
            .join(PACKAGE)
            .join(ADDON);
        fs::rename(&source, f.project.path().join("old"))?;
        write(&source, "fixture")?;
        let current = f.warm()?;
        assert_ne!(old, current);
        assert!(f.acquire()?.unwrap().restored);
        assert!(old.join("package").join(ADDON).exists());
        Ok(())
    }

    #[test]
    fn stale_receipts_unknown_contents_and_unsafe_links_are_untouched() -> R<()> {
        for edit in [
            "hard-link",
            "missing-proof",
            "extra",
            "symlink",
            "foreign",
            "mode",
            "wrong-project",
        ] {
            let f = Fixture::new()?;
            let slot = f.warm()?;
            let saved = slot.join("package");
            let addon = saved.join(ADDON);
            let inode = f.local.join(ADDON).metadata()?.ino();
            match edit {
                "hard-link" => {
                    let link = saved.join("other");
                    fs::hard_link(&addon, &link)?;
                    assert!(f.acquire()?.is_none());
                    fs::remove_file(link)?;
                    // Both operations change stamps. Removing the alias does not restore the receipt.
                }
                "missing-proof" => fs::remove_file(slot.join("scope"))?,
                "extra" => fs::write(slot.join("foreign"), "do not remove")?,
                "symlink" => symlink(&addon, saved.join("other"))?,
                "foreign" => {
                    fs::rename(&slot, slot.with_extension("old"))?;
                    symlink(slot.with_extension("old"), &slot)?;
                }
                "mode" => fs::set_permissions(&addon, fs::Permissions::from_mode(0o666))?,
                _ => fs::write(slot.join("scope"), "a".repeat(64))?,
            }
            assert!(f.acquire()?.is_none(), "{edit}");
            assert_eq!(f.local.join(ADDON).metadata()?.ino(), inode);
            assert_eq!(fs::read(&addon)?, b"fixture");
            assert!(slot.exists());
        }
        Ok(())
    }

    #[test]
    fn extra_attributes_and_acls_leave_the_ordinary_clone_in_place() -> R<()> {
        for edit in ["file-attribute", "directory-attribute", "acl"] {
            let f = Fixture::new()?;
            let saved = f.warm()?.join("package");
            let addon = saved.join(ADDON);
            let fresh = f.local.join(ADDON).metadata()?.ino();
            let status = if edit == "acl" {
                Command::new("/bin/chmod")
                    .args(["+a", "everyone allow read"])
                    .arg(&addon)
                    .status()?
            } else {
                Command::new("/usr/bin/xattr")
                    .args(["-w", "com.nativebuild.test", "extra"])
                    .arg(if edit == "file-attribute" {
                        &addon
                    } else {
                        &saved
                    })
                    .status()?
            };
            assert!(status.success(), "{edit}");
            assert!(Package::read(&saved).is_err(), "{edit}");
            assert!(f.acquire()?.is_none(), "{edit}");
            assert_eq!(f.local.join(ADDON).metadata()?.ino(), fresh);
            assert!(addon.exists());
        }
        Ok(())
    }

    #[test]
    fn matching_bytes_require_matching_access_metadata_in_the_receipt_and_copy() -> R<()> {
        let f = Fixture::new()?;
        let saved = f.warm()?.join("package");
        let local = f.local.canonicalize()?;
        let fresh = Package::read(&local)?;
        for edit in ["owner", "group", "root-group", "provenance"] {
            let mut cached = Package::read(&saved)?;
            assert!(fresh.matches(&local, &cached, &saved, &|| Ok(false))?);
            let receipt = cached.receipt("test");
            // Model changes without requiring chown or modifying protected OS attributes.
            let file = cached.files.get_mut(std::ffi::OsStr::new(ADDON)).unwrap();
            match edit {
                "owner" => file.owner ^= 1,
                "group" => file.group ^= 1,
                "root-group" => cached.root.group ^= 1,
                _ => file.provenance.push(0),
            }
            assert_ne!(cached.receipt("test"), receipt, "{edit}");
            assert!(
                !fresh.matches(&local, &cached, &saved, &|| Ok(false))?,
                "{edit}"
            );
        }
        Ok(())
    }

    #[test]
    fn equivalent_replacement_files_cannot_validate_the_original_package() -> R<()> {
        let f = Fixture::new()?;
        let saved = f.warm()?.join("package");
        let local = f.local.canonicalize()?;
        let fresh = Package::read(&local)?;
        let cached = Package::read(&saved)?;
        assert!(fresh.matches(&local, &cached, &saved, &|| Ok(false))?);

        // A new directory provides the same names, modes, mtimes and bytes
        // through the original path, but its files were never inspected.
        let other = tempdir()?;
        let replacement = package(other.path())?;
        transfer(&saved, &replacement, libc::RENAME_SWAP)?;
        assert!(!fresh.matches(&local, &cached, &saved, &|| Ok(false))?);
        assert!(!cached.matches(&saved, &fresh, &local, &|| Ok(false))?);
        Ok(())
    }

    #[test]
    fn even_a_recomputed_receipt_requires_matching_bytes_in_every_member() -> R<()> {
        for (name, value) in [
            (ADDON, "changed"),
            ("package.json", "[]"),
            ("README.md", "edited"),
        ] {
            let f = Fixture::new()?;
            let slot = f.warm()?;
            let saved = slot.join("package");
            write(&saved.join(name), value)?;
            let selected =
                Compiler::select(f.work.path(), f.state.path(), f.project.path()).unwrap();
            fs::write(
                slot.join("scope"),
                Package::read(&saved)?.receipt(&selected.scope),
            )?;
            assert!(selected.known(&slot).is_some());
            drop(selected);
            assert!(f.acquire()?.is_none());
            assert_ne!(fs::read(f.local.join(name))?, value.as_bytes());
            assert_eq!(fs::read(saved.join(name))?, value.as_bytes());
        }
        Ok(())
    }

    #[test]
    fn duplicate_descriptor_cannot_extend_the_compiler_lease() -> R<()> {
        let f = Fixture::new()?;
        let select = || Compiler::select(f.work.path(), f.state.path(), f.project.path());
        let owner = select().unwrap();
        let inherited = owner.lease.try_clone()?;
        assert!(select().is_none());
        drop(owner);
        let next = select().expect("the released slot should be available before exec");
        drop(inherited);
        assert!(select().is_none());
        drop(next);
        Ok(())
    }

    #[test]
    fn fallback_cancellation_and_changed_leases_never_replace_another_slot() -> R<()> {
        let f = Fixture::new()?;
        let slot = f.warm()?;
        let other = tempdir()?;
        package(other.path())?;
        assert!(
            Compiler::prepare(other.path(), f.state.path(), f.project.path(), &|| Ok(
                false
            ))?
            .is_none()
        );
        let polls = std::cell::Cell::new(0);
        let result = Compiler::prepare(f.work.path(), f.state.path(), f.project.path(), &|| {
            polls.set(polls.get() + 1);
            Ok(polls.get() == 2)
        })?;
        assert!(result.is_none());
        assert_eq!(polls.get(), 2);
        let warm = f.acquire()?.unwrap();
        assert!(warm.restored);
        fs::create_dir(&slot)?;
        fs::write(slot.join("foreign"), "keep")?;
        assert!(warm.save().is_err());
        assert_eq!(fs::read(slot.join("foreign"))?, b"keep");
        Ok(())
    }

    #[test]
    fn a_stale_writer_is_detected_before_publication() -> R<()> {
        let f = Fixture::new()?;
        let slot = f.warm()?;
        let mut writer = File::options()
            .write(true)
            .open(slot.join("package").join(ADDON))?;
        let warm = f.acquire()?.unwrap();
        writer.write_all(b"changed")?;
        assert!(warm.verify().is_err());
        assert!(warm.save().is_err());
        assert!(!slot.exists());
        Ok(())
    }

    #[test]
    fn child_cannot_write_the_package_but_other_dependencies_remain_private_and_writable() -> R<()>
    {
        let f = Fixture::new()?;
        let compiler = f.acquire()?.unwrap();
        let saved = compiler.slot.join("package").join(ADDON);
        let status = compiler
            .command(Path::new("/bin/sh"), f.work.path())
            .args([
                "-c",
                r#"
                set -eu
                test "$(/bin/cat "$1")" = fixture
                if (exec 4>"$1") 2>/dev/null; then exit 1; fi
                if /bin/ln "$1" alias 2>/dev/null; then exit 2; fi
                if /bin/mv node_modules/@next moved 2>/dev/null; then exit 3; fi
                if /bin/sh -c 'echo changed > "$1"' child "$1" 2>/dev/null; then exit 4; fi
                echo allowed > node_modules/ordinary-output
            "#,
                "guard",
            ])
            .arg(f.local.join(ADDON))
            .status()?;
        assert!(status.success());
        let mut child = compiler
            .command(Path::new("/bin/sh"), f.work.path())
            .args([
                "-c",
                r#"
                read ready || exit 1
                test "$(/bin/cat "$1")" = fixture || exit 2
                if (exec 4>"$1") 2>/dev/null; then exit 3; fi
            "#,
                "guard",
            ])
            .arg(&saved)
            .stdin(std::process::Stdio::piped())
            .spawn()?;
        compiler.save()?;
        child.stdin.take().unwrap().write_all(b"ready\n")?;
        assert!(child.wait()?.success());
        assert_eq!(fs::read(saved)?, b"fixture");
        Ok(())
    }
}
