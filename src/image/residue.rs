//! Remove what a killed image build leaves behind. A build keeps a locked record
//! of its staging directory and temporary tag. The worker inherits the lock, so a
//! free lock means that both the controller and its worker are gone.
use crate::R;
use serde_json::{json, Value};
use std::{
    fs,
    io::{Read, Seek, Write},
    os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    process::Stdio,
};

const TAG: &str = "localhost/nativebuild:";

pub(super) struct Claim {
    lock: fs::File,
    path: PathBuf,
    pub(super) tag: String,
    apple: bool,
    keep: std::cell::Cell<bool>,
}

impl Claim {
    pub(super) fn new(stage: &Path, apple: bool) -> R<Self> {
        Self::new_in(&crate::state_dir()?.join("exports"), stage, apple)
    }

    fn new_in(dir: &Path, stage: &Path, apple: bool) -> R<Self> {
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(dir)?;
        let meta = dir.symlink_metadata()?;
        if !own(&meta) || meta.mode() & 0o077 != 0 {
            return Err("Expected a private exports directory".into());
        }
        let mut nonce = [0; 16];
        fs::File::open("/dev/urandom")?.read_exact(&mut nonce)?;
        let nonce = format!("{:032x}", u128::from_be_bytes(nonce));
        let path = dir.join(&nonce);
        // Publish the record under its final name only when it is locked and complete.
        let mut record = tempfile::NamedTempFile::new_in(dir)?;
        record.as_file().try_lock()?;
        let meta = stage.symlink_metadata()?;
        write!(
            record,
            "{}",
            json!({"apple":apple,"stage":stage,"device":meta.dev(),"inode":meta.ino()})
        )?;
        Ok(Self {
            lock: record.persist_noclobber(&path)?,
            path,
            tag: format!("{TAG}{nonce}"),
            apple,
            keep: false.into(),
        })
    }

    /// The worker holds the lock through stdin. It reads an empty stream because
    /// the shared offset is already at the end of the record.
    pub(super) fn stdin(&self) -> R<Stdio> {
        Ok(self.lock.try_clone()?.into())
    }

    /// The tag may still exist. Leave the record for the next build.
    pub(super) fn retain(&self) {
        self.keep.set(true);
    }

    /// Clean up after earlier builds that use the same kind of worker.
    pub(super) fn sweep(&self, delete: impl Fn(&str) -> R<()>) {
        let Some(Ok(entries)) = self.path.parent().map(fs::read_dir) else {
            return;
        };
        for entry in entries.flatten() {
            if entry.path() != self.path {
                let _ = reclaim(&entry.path(), self.apple, &delete);
            }
        }
    }
}

impl Drop for Claim {
    fn drop(&mut self) {
        if !self.keep.get() {
            let _ = fs::remove_file(&self.path);
        }
    }
}

fn own(meta: &fs::Metadata) -> bool {
    // SAFETY: geteuid has no preconditions and cannot fail.
    meta.is_dir() && meta.uid() == unsafe { nix::libc::geteuid() }
}

fn reclaim(path: &Path, apple: bool, delete: &impl Fn(&str) -> R<()>) -> R<()> {
    let nonce = path
        .file_name()
        .and_then(|name| name.to_str())
        .filter(|name| name.len() == 32 && name.bytes().all(|c| c.is_ascii_hexdigit()))
        .ok_or("Not an export record")?;
    let mut lock = fs::File::options()
        .read(true)
        .custom_flags(nix::libc::O_NOFOLLOW)
        .open(path)?;
    lock.try_lock()?;
    let mut text = String::new();
    lock.rewind()?;
    (&lock).take(16384).read_to_string(&mut text)?;
    let record: Value = serde_json::from_str(&text)?;
    if record["apple"] != apple {
        return Ok(());
    }
    if apple {
        delete(&format!("{TAG}{nonce}"))?;
    }
    if let Some(stage) = record["stage"].as_str().map(Path::new) {
        let same = stage.symlink_metadata().is_ok_and(|meta| {
            own(&meta) && record["device"] == meta.dev() && record["inode"] == meta.ino()
        });
        if same {
            fs::remove_dir_all(stage)?;
        }
    }
    fs::remove_file(path)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::RefCell;

    #[test]
    fn only_dead_builds_of_this_worker_are_removed() -> R<()> {
        let home = tempfile::tempdir()?;
        let records = home.path().join("exports");
        let build = |apple| -> R<(Claim, PathBuf)> {
            let stage = tempfile::tempdir_in(home.path())?.keep();
            fs::write(stage.join("image.tar"), "partial")?;
            Ok((Claim::new_in(&records, &stage, apple)?, stage))
        };
        let crash = |claim: Claim| {
            claim.retain();
            claim.tag.clone()
        };
        let (live, live_stage) = build(true)?;
        let (dead, dead_stage) = build(true)?;
        let dead = crash(dead);
        let (docker, docker_stage) = build(false)?;
        crash(docker);
        let (surviving, surviving_stage) = build(true)?;
        let worker = surviving.lock.try_clone()?;
        let surviving = crash(surviving);
        let (replaced, replaced_stage) = build(true)?;
        let replaced = crash(replaced);
        fs::rename(&replaced_stage, home.path().join("moved"))?;
        fs::create_dir(&replaced_stage)?;

        let (current, _) = build(true)?;
        let deleted = RefCell::new(Vec::new());
        let delete = |tag: &str| -> R<()> {
            deleted.borrow_mut().push(tag.to_owned());
            Ok(())
        };
        current.sweep(|_| Err("runtime unavailable".into()));
        assert!(dead_stage.exists(), "A failed deletion is retried later");
        current.sweep(delete);
        deleted.borrow_mut().sort();
        let mut expected = [dead, replaced];
        expected.sort();
        assert_eq!(*deleted.borrow(), expected);
        assert!(!dead_stage.exists());
        for stage in [
            &live_stage,
            &docker_stage,
            &surviving_stage,
            &replaced_stage,
        ] {
            assert!(stage.exists());
        }

        drop(worker);
        current.sweep(delete);
        assert_eq!(deleted.borrow().last(), Some(&surviving));
        assert!(!surviving_stage.exists() && live_stage.exists());
        drop((live, current));
        assert_eq!(
            fs::read_dir(&records)?.count(),
            1,
            "Only the Docker record is left"
        );
        Ok(())
    }
}
