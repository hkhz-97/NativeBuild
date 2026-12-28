//! NativeBuild owns the directory around each volume. Guests only see data/.
//! Serialize attachment, backup and removal with the service registry lock.
mod mounts;
mod tree;

use super::{apple, lifecycle, store::Store, Target};
use crate::{workspace, R};
pub(crate) use mounts::StorageArgs;
pub(super) use mounts::{legacy_volume_key, volume_key, Mounts};
use nix::libc;
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

#[derive(clap::Subcommand)]
pub(crate) enum Command {
    /// Create an empty, private volume. Never replace existing data
    Create {
        #[command(flatten)]
        target: Target,
        /// files, sqlite3 or postgresql-MAJOR
        #[arg(long)]
        data_format: String,
    },
    /// Verify the checkout, owner and data directory
    Inspect(Target),
    /// Copy a detached volume to a verified local backup
    Backup(Target),
    /// Verify a local backup and restore into a new volume
    Restore {
        project: PathBuf,
        backup: String,
        name: String,
        #[arg(long)]
        data_format: String,
    },
    /// Review permanent removal of this exact detached volume and its contents
    RmPlan(Target),
    /// Permanently remove a detached volume. Retain all backups
    Rm {
        #[command(flatten)]
        target: Target,
        #[arg(long)]
        approve: String,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Directory {
    device: u64,
    inode: u64,
}

impl Directory {
    fn read(path: &Path, private: bool) -> R<Self> {
        let meta = path.symlink_metadata()?;
        if !meta.is_dir()
            || path.canonicalize()? != path
            || (private && (meta.uid() != unsafe { libc::geteuid() } || meta.mode() & 0o077 != 0))
        {
            return Err("Expected an owned directory without symlinks or wider permissions".into());
        }
        Ok(Self {
            device: meta.dev(),
            inode: meta.ino(),
        })
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct Volume {
    version: u8,
    project: String,
    name: String,
    id: String,
    data_format: String,
    directory: Directory,
    data: Directory,
    restored_from: Option<String>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Backup {
    volume: Volume,
    tree: String,
}

fn validate_name(name: &str) -> R<()> {
    super::store::validate_name(name)?;
    if name.bytes().any(|b| b.is_ascii_uppercase()) {
        return Err("Volume names must be lowercase".into());
    }
    Ok(())
}

fn hex(value: &str, len: usize) -> bool {
    value.len() == len
        && value
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}

fn check_format(format: &str) -> R<()> {
    if !matches!(format, "files" | "sqlite3")
        && !format.strip_prefix("postgresql-").is_some_and(|s| {
            s.len() == 2 && !s.starts_with('0') && s.bytes().all(|b| b.is_ascii_digit())
        })
    {
        return Err("Use files, sqlite3 or postgresql-MAJOR with a two-digit major version".into());
    }
    Ok(())
}

/// Apple Container shows a mount's top folder as owned by root, and PostgreSQL
/// refuses a data directory of another user. Its cluster can use this folder.
const CLUSTER: &str = "pgdata";

fn check_database(data: &Path, format: &str) -> R<()> {
    let postgres = format.strip_prefix("postgresql-");
    let nested = data.join(CLUSTER);
    let cluster = if nested.symlink_metadata().is_ok_and(|meta| meta.is_dir())
        && !data.join("PG_VERSION").exists()
    {
        &nested
    } else {
        data
    };
    match (postgres, read_small(&cluster.join("PG_VERSION"), 32)) {
        (Some(expected), Ok(value)) if std::str::from_utf8(&value)?.trim_end() == expected => {
            Ok(())
        }
        (_, Ok(_)) => Err("PostgreSQL version does not match the declared data format".into()),
        (_, Err(e)) if e.kind() == std::io::ErrorKind::NotFound => {
            if postgres.is_some() && fs::read_dir(data)?.next().is_some() {
                return Err(
                    "Expected PG_VERSION in the PostgreSQL volume or its pgdata folder".into(),
                );
            }
            Ok(())
        }
        (_, Err(e)) => Err(e.into()),
    }
}

fn read_small(path: &Path, max: u64) -> std::io::Result<Vec<u8>> {
    let file = File::options()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let meta = file.metadata()?;
    if !meta.is_file()
        || meta.nlink() != 1
        || meta.uid() != unsafe { libc::geteuid() }
        || meta.len() > max
    {
        return Err(std::io::ErrorKind::InvalidData.into());
    }
    let mut bytes = Vec::new();
    file.take(max + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 != meta.len() {
        return Err(std::io::ErrorKind::InvalidData.into());
    }
    Ok(bytes)
}

fn digest(value: &impl Serialize) -> R<String> {
    Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(value)?)))
}

fn metadata<T: DeserializeOwned>(path: &Path) -> R<T> {
    Directory::read(path, true)?;
    Ok(serde_json::from_slice(&read_small(
        &path.join("metadata.json"),
        8192,
    )?)?)
}

fn private_dir(path: &Path) -> R<()> {
    match fs::DirBuilder::new().mode(0o700).create(path) {
        Err(err) if err.kind() == std::io::ErrorKind::AlreadyExists => (),
        other => other?,
    }
    Directory::read(path, true)?;
    Ok(())
}

fn parent(project: &str, kind: &str, create: bool) -> R<PathBuf> {
    let home = crate::state_dir()?.canonicalize()?;
    let dir = home.join(kind);
    let scope = dir.join(project);
    for path in [&dir, &scope] {
        if create {
            private_dir(path)?;
        } else {
            Directory::read(path, true)?;
        }
    }
    Ok(scope)
}

fn stage(parent: &Path) -> R<tempfile::TempDir> {
    let temp = tempfile::Builder::new()
        .prefix(".staging-")
        .permissions(std::os::unix::fs::PermissionsExt::from_mode(0o700))
        .tempdir_in(parent)?;
    private_dir(&temp.path().join("data"))?;
    Ok(temp)
}

fn publish(store: &Store, temp: tempfile::TempDir, dest: &Path, value: &impl Serialize) -> R<()> {
    let mut file = File::options()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(temp.path().join("metadata.json"))?;
    file.write_all(&serde_json::to_vec(value)?)?;
    file.sync_all()?;
    File::open(temp.path().join("data"))?.sync_all()?;
    File::open(temp.path())?.sync_all()?;
    store.check_lock()?;
    workspace::publish_new(temp.path(), dest)?;
    File::open(dest.parent().ok_or("Missing volume parent")?)?.sync_all()?;
    Ok(())
}

impl Volume {
    fn validate(&self, project: &str) -> R<()> {
        validate_name(&self.name)?;
        check_format(&self.data_format)?;
        if self.version != 1
            || self.project != project
            || !hex(&self.id, 32)
            || self.restored_from.as_ref().is_some_and(|id| !hex(id, 64))
        {
            return Err("Invalid or foreign volume identity".into());
        }
        Ok(())
    }

    fn path(&self) -> R<PathBuf> {
        Ok(crate::state_dir()?
            .canonicalize()?
            .join("volumes")
            .join(&self.project)
            .join(&self.name)
            .join("data"))
    }

    fn load(project: &str, name: &str) -> R<Self> {
        validate_name(name)?;
        let dir = parent(project, "volumes", false)?.join(name);
        Self::at(&dir, project, name)
    }

    fn at(dir: &Path, project: &str, name: &str) -> R<Self> {
        let volume: Self = metadata(dir)?;
        volume.validate(project)?;
        if volume.name != name
            || volume.directory != Directory::read(dir, true)?
            || volume.data != Directory::read(&dir.join("data"), true)?
        {
            return Err("Volume or data directory has been replaced".into());
        }
        Ok(volume)
    }

    fn create(store: &Store, name: &str, format: &str, restore: Option<&str>) -> R<Self> {
        validate_name(name)?;
        check_format(format)?;
        let project = store.project_id();
        let base = parent(project, "volumes", true)?;
        let dest = base.join(name);
        if dest.symlink_metadata().is_ok() {
            return Err("Use a fresh volume name".into());
        }
        let temp = stage(&base)?;
        let data = temp.path().join("data");
        if let Some(id) = restore {
            let (backup, path) = Backup::load(project, id)?;
            if backup.volume.data_format != format {
                return Err("Backup format differs from the requested format".into());
            }
            if tree::snapshot(&path, Some(&data))? != backup.tree {
                return Err("Backup content verification failed".into());
            }
        }
        check_database(&data, format)?;
        let volume = Self {
            version: 1,
            project: project.into(),
            name: name.into(),
            id: apple::nonce()?,
            data_format: format.into(),
            directory: Directory::read(temp.path(), true)?,
            data: Directory::read(&data, true)?,
            restored_from: restore.map(str::to_owned),
        };
        publish(store, temp, &dest, &volume)?;
        Self::load(project, name)
    }

    fn backup(&self, store: &Store) -> R<String> {
        let base = parent(&self.project, "backups", true)?;
        let temp = stage(&base)?;
        let source = self.path()?;
        check_database(&source, &self.data_format)?;
        let data = temp.path().join("data");
        let tree = tree::snapshot(&source, Some(&data))?;
        if Self::load(&self.project, &self.name)? != *self {
            return Err("Volume changed during backup or copy verification failed".into());
        }
        let backup = Backup {
            volume: self.clone(),
            tree,
        };
        let id = digest(&backup)?;
        let dest = base.join(&id);
        if dest.symlink_metadata().is_ok() {
            let (existing, path) = Backup::load(&self.project, &id)?;
            if tree::snapshot(&path, None)? != existing.tree {
                return Err("Existing backup is damaged".into());
            }
        } else {
            publish(store, temp, &dest, &backup)?;
        }
        Ok(id)
    }

    fn removal_plan(&self, dir: &Path) -> R<Value> {
        if Self::at(dir, &self.project, &self.name)? != *self {
            return Err("Volume identity changed".into());
        }
        for entry in fs::read_dir(dir)? {
            if !matches!(entry?.file_name().to_str(), Some("data" | "metadata.json")) {
                return Err("Unreviewed files beside the volume data prevent removal".into());
            }
        }
        let tree = tree::snapshot(&dir.join("data"), None)?;
        Ok(json!({"action":"remove-volume","volume":self,"tree":tree,"keep_backups":true}))
    }

    fn removal(&self, store: &Store, approval: Option<&str>) -> R<Value> {
        let base = parent(&self.project, "volumes", false)?;
        let original = base.join(&self.name);
        let plan = self.removal_plan(&original)?;
        let expected = digest(&plan)?;
        let Some(given) = approval else {
            let mut report = plan;
            report["approval"] = json!(expected);
            return Ok(report);
        };
        if given != expected {
            return Err("Stale volume removal approval".into());
        }
        let removed = base.join(format!(".removed-{}", self.id));
        store.check_lock()?;
        workspace::publish_new(&original, &removed)?;
        if !matches!(self.removal_plan(&removed),Ok(current) if current==plan) {
            workspace::publish_new(&removed, &original)?;
            return Err("Volume changed during removal".into());
        }
        fs::remove_dir_all(removed.join("data"))?;
        fs::remove_file(removed.join("metadata.json"))?;
        fs::remove_dir(removed)?;
        File::open(base)?.sync_all()?;
        Ok(json!({"name":self.name,"state":"removed"}))
    }
}

impl Backup {
    fn load(project: &str, id: &str) -> R<(Self, PathBuf)> {
        if !hex(id, 64) {
            return Err("Invalid backup digest".into());
        }
        let dir = parent(project, "backups", false)?.join(id);
        let backup: Self = metadata(&dir)?;
        backup.volume.validate(project)?;
        if !hex(&backup.tree, 64) || digest(&backup)? != id {
            return Err("Backup identity mismatch".into());
        }
        let data = dir.join("data");
        Directory::read(&data, true)?;
        Ok((backup, data))
    }
}

fn names(project: &str, kind: &str) -> R<Vec<String>> {
    let path = crate::state_dir()?.join(kind).join(project);
    if matches!(path.symlink_metadata(), Err(e) if e.kind() == std::io::ErrorKind::NotFound) {
        return Ok(vec![]);
    }
    let mut names = vec![];
    for entry in fs::read_dir(parent(project, kind, false)?)? {
        let name = entry?.file_name();
        let name = name.to_str().ok_or("Unexpected entry in volume state")?;
        // Staging and removal use hidden names.
        if !name.starts_with('.') {
            names.push(name.to_owned());
        }
    }
    names.sort();
    Ok(names)
}

/// Check each identity without reading guest data. Report a damaged entry instead of hiding it.
pub(super) fn saved(project: &str) -> R<(Vec<Value>, Vec<Value>)> {
    let volumes = names(project, "volumes")?
        .iter()
        .map(|name| match Volume::load(project, name) {
            Ok(v) => json!({"name":name,"valid":true,"data_format":v.data_format,
                "restored_from":v.restored_from}),
            Err(_) => json!({"name":name,"valid":false}),
        })
        .collect();
    let backups = names(project, "backups")?
        .iter()
        .map(|id| match Backup::load(project, id) {
            Ok((b, _)) => json!({"backup":id,"valid":true,"volume":b.volume.name,
                "data_format":b.volume.data_format}),
            Err(_) => json!({"backup":id,"valid":false}),
        })
        .collect();
    Ok((volumes, backups))
}

impl Command {
    pub(super) fn execute(self) -> R<u8> {
        let value = match self {
            Self::Create {
                target,
                data_format,
            } => {
                let store = Store::open(&target.project)?;
                serde_json::to_value(Volume::create(&store, &target.name, &data_format, None)?)?
            }
            Self::Restore {
                project,
                backup,
                name,
                data_format,
            } => {
                let store = Store::open(&project)?;
                serde_json::to_value(Volume::create(&store, &name, &data_format, Some(&backup))?)?
            }
            Self::Inspect(ref target)
            | Self::Backup(ref target)
            | Self::RmPlan(ref target)
            | Self::Rm { ref target, .. } => {
                let store = Store::open(&target.project)?;
                let volume = Volume::load(store.project_id(), &target.name)?;
                let mut value = serde_json::to_value(&volume)?;
                if !matches!(self, Self::Inspect(_)) {
                    lifecycle::require_detached(&store, &target.project, &target.name)?;
                }
                match self {
                    Self::Inspect(_) => value,
                    Self::Backup(_) => {
                        value["backup"] = json!(volume.backup(&store)?);
                        value
                    }
                    Self::RmPlan(_) => volume.removal(&store, None)?,
                    Self::Rm { approve, .. } => volume.removal(&store, Some(&approve))?,
                    _ => unreachable!(),
                }
            }
        };
        println!("{value}");
        Ok(0)
    }
}
