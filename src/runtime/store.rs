//! A checkout has one lock and one atomic service registry. Keep the lock
//! inode stable even when the last service is removed.
use crate::{workspace, R};
use nix::libc;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::BTreeMap;
use std::fs::{self, File, TryLockError};
use std::io::{self, ErrorKind, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::Mutex;
use std::time::{Duration, Instant};

const MAX_BYTES: usize = 1024 * 1024;
const LOCK_WAIT: Duration = Duration::from_secs(10);
type ReplacementSnapshot = (BTreeMap<String, Value>, Option<Value>);

pub(super) fn validate_name(name: &str) -> R<()> {
    if name.len() > 48
        || !name
            .as_bytes()
            .first()
            .is_some_and(u8::is_ascii_alphanumeric)
        || !name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
    {
        return Err("Use 1 to 48 ASCII letters, digits, hyphens or underscores for the service name, starting with a letter or digit".into());
    }
    Ok(())
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Registry {
    version: u8,
    project: String,
    services: BTreeMap<String, Value>,
    // Recorded before dispatch. Rollback may remove a guest but cannot
    // establish whether its transaction committed in a different service.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    jobs: BTreeMap<String, String>,
    // Keep the inactive guest's identity alongside the active service so a
    // crash cannot leave a new service record with an old recovery intent.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    replacement: Option<Value>,
}

impl Registry {
    fn check_replacement(&self) -> R<()> {
        if let Some(journal) = &self.replacement {
            let name = journal
                .get("name")
                .and_then(Value::as_str)
                .ok_or("Missing replacement service name")?;
            validate_name(name)?;
            if self
                .services
                .get(name)
                .is_none_or(|record| record["name"] != name)
            {
                return Err("Replacement does not match the active service".into());
            }
        }
        Ok(())
    }
}

pub(super) struct Store {
    dir: PathBuf,
    project: String,
    lock: File,
    // The checkout file lock excludes other controllers. Sibling starts
    // share it, so they also need to serialize registry updates locally.
    registry: Mutex<()>,
    preparation: Mutex<()>,
    naming: Mutex<()>,
}

fn trusted(meta: &fs::Metadata, forbidden: u32) -> bool {
    meta.uid() == unsafe { libc::geteuid() } && meta.mode() & forbidden == 0
}

fn directory(path: &Path, forbidden: u32, create: bool) -> R<()> {
    if create {
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(path)?;
    }
    let meta = path.symlink_metadata()?;
    if !meta.is_dir() || !trusted(&meta, forbidden) {
        return Err("Expected a trusted service state directory without symlinks".into());
    }
    Ok(())
}

fn private_file(path: &Path, lock: bool) -> io::Result<File> {
    let file = File::options()
        .read(true)
        .write(lock)
        .create(lock)
        .truncate(false)
        .mode(0o600)
        .custom_flags(libc::O_NONBLOCK | libc::O_NOFOLLOW)
        .open(path)?;
    let meta = file.metadata()?;
    if !meta.is_file() || meta.nlink() != 1 || !trusted(&meta, 0o077) {
        return Err(ErrorKind::PermissionDenied.into());
    }
    Ok(file)
}

impl Store {
    pub(super) fn open(project: &Path) -> R<Self> {
        Self::open_in(&crate::state_dir()?, project, LOCK_WAIT)
    }

    pub(super) fn for_start(project: &Path, no_wait: bool) -> R<Self> {
        if no_wait {
            Self::open_in(&crate::state_dir()?, project, Duration::ZERO)
        } else {
            Self::open(project)
        }
    }

    fn open_in(home: &Path, project: &Path, wait: Duration) -> R<Self> {
        let store = Self::acquire(home, project, wait, true)?;
        if store.replacement()?.is_some() {
            return Err("Recover the interrupted stack replacement first".into());
        }
        Ok(store)
    }

    pub(super) fn for_replacement(project: &Path) -> R<Self> {
        Self::acquire(&crate::state_dir()?, project, LOCK_WAIT, true)
    }

    pub(super) fn preview_replacement(project: &Path) -> R<ReplacementSnapshot> {
        Self::preview_in(&crate::state_dir()?, project)
    }

    /// Read all records without creating state. `None` means no registry exists.
    pub(super) fn snapshot(project: &Path) -> R<Option<BTreeMap<String, Value>>> {
        let home = crate::state_dir()?;
        let lock = format!("{}.lock", workspace::project_id(project)?);
        match home.join("services").join(lock).symlink_metadata() {
            Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
            other => other?,
        };
        let store = Self::acquire(&home, project, LOCK_WAIT, false)?;
        Ok(Some(store.read()?.services))
    }

    fn preview_in(home: &Path, project: &Path) -> R<ReplacementSnapshot> {
        let store = Self::acquire(home, project, Duration::ZERO, false)?;
        let registry = store.read()?;
        Ok((registry.services, registry.replacement))
    }

    fn acquire(home: &Path, project: &Path, wait: Duration, create: bool) -> R<Self> {
        if !project.is_dir() {
            return Err("Expected a project directory".into());
        }
        let project = workspace::project_id(project)?;
        directory(home, 0o022, create)?;
        let dir = home.canonicalize()?.join("services");
        directory(&dir, 0o077, create)?;
        let lock = private_file(&dir.join(format!("{project}.lock")), create)?;
        let started = Instant::now();
        loop {
            match lock.try_lock() {
                Ok(()) => break,
                Err(TryLockError::WouldBlock) if started.elapsed() < wait => {
                    std::thread::sleep(Duration::from_millis(25));
                }
                Err(TryLockError::WouldBlock) if wait.is_zero() => {
                    return Err(crate::core::queue::Busy::resource_conflict().into());
                }
                Err(TryLockError::WouldBlock) => {
                    return Err("Another service operation is in progress for this checkout. Retry shortly.".into());
                }
                Err(TryLockError::Error(e)) => return Err(e.into()),
            }
        }
        Ok(Self {
            dir,
            project,
            lock,
            registry: Mutex::new(()),
            preparation: Mutex::new(()),
            naming: Mutex::new(()),
        })
    }

    fn path(&self, extension: &str) -> PathBuf {
        self.dir.join(format!("{}.{extension}", self.project))
    }

    pub(super) fn project_id(&self) -> &str {
        &self.project
    }

    pub(super) fn prepare_guest(&self) -> R<std::sync::MutexGuard<'_, ()>> {
        self.preparation
            .lock()
            .map_err(|_| "Guest preparation interrupted".into())
    }

    pub(super) fn name_guests(&self) -> R<std::sync::MutexGuard<'_, ()>> {
        self.naming
            .lock()
            .map_err(|_| "Service naming interrupted".into())
    }

    // Keep an entire stack reconciliation exclusive without holding the
    // registry lock while waiting for scheduler admission.
    pub(super) fn stack_lease(&self) -> R<File> {
        let lock = private_file(&self.path("stack.lock"), true)?;
        lock.try_lock()
            .map_err(|_| "Another stack operation is in progress")?;
        Ok(lock)
    }

    // The checkout lock serializes creation and removal of this per-instance
    // file. Hold a shared lock through the exec RPC, including after a crash.
    // Stop remains available even when a console is open.
    pub(super) fn bind_exec(&self, instance: &str, command: &mut Command) -> R<()> {
        self.check_lock()?;
        validate_name(instance)?;
        let file = private_file(&self.path(&format!("{instance}.exec")), true)?;
        file.try_lock_shared()?;
        if file.as_raw_fd() < 3 {
            return Err("Invalid execution descriptor".into());
        }
        // SAFETY: Command owns the file until spawn. Only the child changes
        // its close-on-exec flag, using an async-signal-safe syscall.
        unsafe {
            command.pre_exec(move || {
                if libc::fcntl(file.as_raw_fd(), libc::F_SETFD, 0) < 0 {
                    return Err(io::Error::last_os_error());
                }
                Ok(())
            });
        }
        Ok(())
    }

    pub(super) fn require_idle(&self, instance: &str) -> R<()> {
        self.check_lock()?;
        validate_name(instance)?;
        let path = self.path(&format!("{instance}.exec"));
        let file = match private_file(&path, false) {
            Ok(file) => file,
            Err(e) if e.kind() == ErrorKind::NotFound => return Ok(()),
            Err(e) => return Err(e.into()),
        };
        match file.try_lock() {
            Ok(()) => Ok(fs::remove_file(path)?),
            Err(TryLockError::WouldBlock) => {
                Err("Service command still active. Stop it before changing the instance.".into())
            }
            Err(TryLockError::Error(e)) => Err(e.into()),
        }
    }

    pub(super) fn control_lease(&self) -> R<File> {
        self.check_lock()?;
        if self.lock.metadata()?.len() != 0 {
            return Err("Expected an empty service lock".into());
        }
        Ok(self.lock.try_clone()?)
    }

    pub(super) fn check_lock(&self) -> R<()> {
        // A replaced directory or lock would let separate writers proceed.
        let dir = self.dir.symlink_metadata()?;
        if !dir.is_dir() || !trusted(&dir, 0o077) || self.dir.canonicalize()? != self.dir {
            return Err("Service state directory changed".into());
        }
        let current = self.path("lock").symlink_metadata()?;
        let held = self.lock.metadata()?;
        if !trusted(&current, 0o077)
            || current.nlink() != 1
            || (current.dev(), current.ino()) != (held.dev(), held.ino())
        {
            return Err("Service registry lock changed".into());
        }
        Ok(())
    }

    fn read(&self) -> R<Registry> {
        // A rename between open and metadata would invalidate the link count.
        let _guard = self
            .registry
            .lock()
            .map_err(|_| "Registry update interrupted")?;
        self.read_locked()
    }

    fn read_locked(&self) -> R<Registry> {
        self.check_lock()?;
        let file = match private_file(&self.path("json"), false) {
            Ok(file) => file,
            Err(e) if e.kind() == ErrorKind::NotFound => {
                return Ok(Registry {
                    version: 1,
                    project: self.project.clone(),
                    services: BTreeMap::new(),
                    jobs: BTreeMap::new(),
                    replacement: None,
                });
            }
            Err(e) => return Err(e.into()),
        };
        let mut bytes = Vec::new();
        file.take(MAX_BYTES as u64 + 1).read_to_end(&mut bytes)?;
        if bytes.len() > MAX_BYTES {
            return Err("Oversized service registry".into());
        }
        let registry: Registry =
            serde_json::from_slice(&bytes).map_err(|_| "Invalid service registry")?;
        registry.check_replacement()?;
        // Only accept the format written by this CLI, including unique keys.
        if registry.version != 1
            || registry.project != self.project
            || registry.jobs.iter().any(|(name, key)| {
                validate_name(name).is_err()
                    || key.len() != 64
                    || !key.bytes().all(|b| b.is_ascii_hexdigit())
            })
            || registry
                .services
                .iter()
                .any(|(name, record)| validate_name(name).is_err() || !record.is_object())
            || serde_json::to_vec(&registry)? != bytes
        {
            return Err("Invalid or incompatible service registry for this checkout".into());
        }
        Ok(registry)
    }

    fn write(&self, registry: &Registry) -> R<()> {
        registry.check_replacement()?;
        let bytes = serde_json::to_vec(registry)?;
        if bytes.len() > MAX_BYTES {
            return Err("Oversized service registry".into());
        }
        let mut temp =
            tempfile::NamedTempFile::new_in(&self.dir).map_err(|_| "Cannot stage service state")?;
        temp.write_all(&bytes)?;
        temp.as_file().sync_all()?;
        self.check_lock()?;
        temp.persist(self.path("json")).map_err(|e| e.error)?;
        File::open(&self.dir)?.sync_all()?;
        Ok(())
    }

    pub(super) fn load(&self, name: &str) -> R<Option<Value>> {
        validate_name(name)?;
        Ok(self.read()?.services.remove(name))
    }

    pub(super) fn records(&self) -> R<BTreeMap<String, Value>> {
        Ok(self.read()?.services)
    }

    pub(super) fn replacement(&self) -> R<Option<Value>> {
        Ok(self.read()?.replacement)
    }

    pub(super) fn replace(&self, name: &str, service: &Value, journal: Option<&Value>) -> R<()> {
        validate_name(name)?;
        let mut registry = self.read()?;
        if service["name"] != name
            || registry
                .services
                .get(name)
                .is_none_or(|old| old["name"] != name)
            || registry
                .replacement
                .as_ref()
                .is_some_and(|current| current["name"] != name)
            || journal.is_some_and(|next| next["name"] != name)
        {
            return Err("Replacement requires the same existing service throughout".into());
        }
        registry.services.insert(name.into(), service.clone());
        registry.replacement = journal.cloned();
        self.write(&registry)
    }

    pub(super) fn jobs(&self) -> R<BTreeMap<String, String>> {
        Ok(self.read()?.jobs)
    }

    pub(super) fn record_job(&self, name: &str, key: String) -> R<()> {
        validate_name(name)?;
        let mut registry = self.read()?;
        if registry.jobs.insert(name.into(), key).is_some() {
            return Err("Job was already dispatched".into());
        }
        self.write(&registry)
    }

    pub(super) fn forget_job(&self, name: &str, key: &str) -> R<()> {
        let mut registry = self.read()?;
        if let Some(saved) = registry.jobs.remove(name) {
            if saved != key || registry.services.contains_key(name) {
                return Err("Job identity changed or guest still exists".into());
            }
            self.write(&registry)?;
        }
        Ok(())
    }

    #[cfg(test)]
    fn names(&self) -> R<Vec<String>> {
        Ok(self.read()?.services.into_keys().collect())
    }

    pub(super) fn save(&self, name: &str, value: &Value) -> R<()> {
        validate_name(name)?;
        if !value.is_object() {
            return Err("Expected a service record".into());
        }
        // Parallel starts only write via save. Removal, replacement and jobs
        // have exclusive access and never run alongside a startup worker.
        let _guard = self
            .registry
            .lock()
            .map_err(|_| "Registry update interrupted")?;
        let mut registry = self.read_locked()?;
        registry.services.insert(name.to_owned(), value.clone());
        self.write(&registry)
    }

    pub(super) fn remove(&self, name: &str) -> R<()> {
        validate_name(name)?;
        let mut registry = self.read()?;
        if registry.services.remove(name).is_some() {
            self.write(&registry)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::os::unix::fs::{symlink, PermissionsExt};
    use tempfile::tempdir;

    #[test]
    fn names_reject_paths_and_option_like_targets() {
        for invalid in [
            "",
            "-all",
            "_db",
            "a.b",
            "../a",
            "a/b",
            "a b",
            "a\0",
            "é",
            &"1".repeat(49),
        ] {
            assert!(validate_name(invalid).is_err());
        }
        for valid in ["db", "A-1_b", "0", &"Z".repeat(48)] {
            assert!(validate_name(valid).is_ok());
        }
    }

    #[test]
    fn sibling_saves_preserve_the_other_records_and_the_checkout_lock() -> R<()> {
        let project = tempdir()?;
        let home = project.path().join("state");
        let store = Store::open_in(&home, project.path(), Duration::ZERO)?;
        let ready = std::sync::Barrier::new(4);
        std::thread::scope(|scope| {
            for name in ["api", "db", "cache", "web"] {
                let ready = &ready;
                let store = &store;
                scope.spawn(move || {
                    ready.wait();
                    for step in 0..8 {
                        let record = json!({"name":name, "generation":step});
                        store.save(name, &record).unwrap();
                        assert_eq!(store.load(name).unwrap(), Some(record));
                    }
                });
            }
        });
        assert!(Store::preview_in(&home, project.path()).is_err());
        drop(store);
        let (records, _) = Store::preview_in(&home, project.path())?;
        assert_eq!(records.len(), 4);
        assert!(records.values().all(|v| v["generation"] == 7));
        Ok(())
    }

    #[test]
    fn replacement_preview_never_creates_state_or_bypasses_the_writer() -> R<()> {
        let project = tempdir()?;
        let home = project.path().join("state");
        let preview = || Store::preview_in(&home, project.path());
        assert!(preview().is_err());
        assert!(!home.exists());
        let services = home.join("services");
        directory(&services, 0o077, true)?;
        assert!(preview().is_err());
        assert_eq!(fs::read_dir(&services)?.count(), 0);
        let store = Store::open_in(&home, project.path(), Duration::ZERO)?;
        assert!(preview().is_err());
        let path = store.path("json");
        let lock = store.path("lock");
        drop(store);
        assert_eq!(preview()?, (BTreeMap::new(), None));
        assert!(!path.exists());
        fs::remove_file(&lock)?;
        symlink(&path, &lock)?;
        assert!(preview().is_err());
        assert!(!path.exists());
        Ok(())
    }

    #[test]
    fn replacement_and_active_guest_survive_reopen_until_recovery() -> R<()> {
        let home = tempdir()?;
        let project = tempdir()?;
        let open = || Store::open_in(home.path(), project.path(), Duration::ZERO);
        let store = open()?;
        let previous = json!({"name":"web","instance":"old"});
        let candidate = json!({"name":"web","instance":"new"});
        let journal = json!({"name":"web","previous":previous});
        store.save("web", &previous)?;
        store.record_job("migrate", "a".repeat(64))?;
        store.replace("web", &candidate, Some(&journal))?;
        let path = store.path("json");
        drop(store);
        assert!(open().is_err());
        let bytes = fs::read(&path)?;
        let (records, pending) = Store::preview_in(home.path(), project.path())?;
        assert_eq!(records["web"], candidate);
        assert_eq!(pending.as_ref(), Some(&journal));
        assert_eq!(fs::read(&path)?, bytes);
        let recovery = Store::acquire(home.path(), project.path(), Duration::ZERO, true)?;
        recovery.save("web", &json!({"name":"web","state":"healthy"}))?;
        assert_eq!(recovery.replacement()?, pending);
        recovery.replace("web", &previous, None)?;
        drop(recovery);
        let restored = open()?;
        assert_eq!(restored.load("web")?, Some(previous));
        assert_eq!(restored.replacement()?, None);
        assert_eq!(restored.jobs()?["migrate"], "a".repeat(64));
        Ok(())
    }

    #[test]
    fn replacement_must_keep_the_original_target_and_an_existing_record() -> R<()> {
        let home = tempdir()?;
        let store = Store::open_in(home.path(), home.path(), Duration::ZERO)?;
        let web = json!({"name":"web"});
        let db = json!({"name":"db"});
        assert!(store.replace("web", &web, Some(&web)).is_err());
        store.save("web", &web)?;
        store.save("db", &db)?;
        assert!(store.replace("web", &db, Some(&web)).is_err());
        assert!(store.replace("web", &web, Some(&db)).is_err());
        store.replace("web", &web, Some(&web))?;
        assert!(store.replace("db", &db, None).is_err());
        assert!(store.remove("web").is_err());
        assert_eq!(store.replacement()?, Some(web));
        let path = store.path("json");
        let mut registry = store.read()?;
        for invalid in [
            json!([]),
            json!({"name":"../web"}),
            json!({"name":"missing"}),
        ] {
            registry.replacement = Some(invalid);
            fs::write(&path, serde_json::to_vec(&registry)?)?;
            assert!(store.read().is_err());
        }
        Ok(())
    }

    #[test]
    fn independent_checkouts_and_case_sensitive_names_survive_reopening() -> R<()> {
        let home = tempdir()?;
        let a = tempdir()?;
        let b = tempdir()?;
        let open = |project: &Path| Store::open_in(home.path(), project, Duration::ZERO);
        let first = open(a.path())?;
        first.save("web", &json!({"state":"starting"}))?;
        first.save("Web", &json!({"state":"stopped"}))?;
        assert!(open(&a.path().join(".")).is_err());
        let other = open(b.path())?;
        assert_eq!(other.load("web")?, None);
        other.save("web", &json!({"state":"healthy"}))?;
        drop(first);
        let recovered = open(a.path())?;
        assert_eq!(recovered.names()?, ["Web", "web"]);
        assert_eq!(recovered.load("web")?, Some(json!({"state":"starting"})));
        recovered.remove("web")?;
        recovered.remove("web")?;
        assert_eq!(recovered.names()?, ["Web"]);
        assert_eq!(other.load("web")?, Some(json!({"state":"healthy"})));
        Ok(())
    }

    #[test]
    fn bad_writes_preserve_previous_record_and_corrupt_state_blocks_mutation() -> R<()> {
        let home = tempdir()?;
        let store = Store::open_in(home.path(), home.path(), Duration::ZERO)?;
        let original = json!({"state":"stopping"});
        store.save("db", &original)?;
        let path = store.path("json");
        assert_eq!(path.metadata()?.mode() & 0o077, 0);
        assert!(store
            .save("db", &json!({"data":"x".repeat(MAX_BYTES)}))
            .is_err());
        assert!(store.save("db", &Value::Null).is_err());
        assert_eq!(store.load("db")?, Some(original));
        fs::write(&path, b"{")?;
        assert!(store.names().is_err());
        assert!(store.save("db", &json!({})).is_err());
        assert!(store.remove("db").is_err());
        assert_eq!(fs::read(&path)?, b"{");
        File::options()
            .write(true)
            .open(path)?
            .set_len(MAX_BYTES as u64 + 1)?;
        assert!(store.load("db").is_err());
        Ok(())
    }

    #[test]
    fn untrusted_state_and_replaced_lock_fail_closed() -> R<()> {
        let home = tempdir()?;
        let other = tempdir()?;
        let open = || Store::open_in(home.path(), other.path(), Duration::ZERO);
        let services = home.path().join("services");
        symlink(other.path(), &services)?;
        assert!(open().is_err());
        fs::remove_file(services)?;
        let store = open()?;
        store.save("db", &json!({"state":"healthy"}))?;
        let path = store.path("json");
        let alias = other.path().join("alias");
        fs::hard_link(&path, &alias)?;
        assert!(store.save("db", &json!({})).is_err());
        fs::remove_file(&path)?;
        symlink(&alias, &path)?;
        assert!(store.remove("db").is_err());
        fs::remove_file(&path)?;
        fs::rename(alias, &path)?;
        fs::set_permissions(&path, fs::Permissions::from_mode(0o644))?;
        assert!(store.load("db").is_err());
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600))?;
        assert!(store.load("db")?.is_some());
        fs::remove_file(store.path("lock"))?;
        let _replacement = open()?;
        assert!(store.save("db", &json!({})).is_err());
        Ok(())
    }
}
