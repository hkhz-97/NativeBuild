//! A foreground isolated test session owns at most one private installation.
//! Only a fully revalidated source tree and dependency copy can be reused.
use super::{
    app_hash, capture, cleanup_application, publish_new, Capture, Cleanup, Inputs, Snapshot,
};
use crate::{dependencies, node::tree_hash, R};
use std::cell::RefCell;
use std::fs::{self, File};
use std::io::ErrorKind;
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use tempfile::TempDir;

#[derive(Default)]
pub(crate) struct ModuleSlot(RefCell<Option<TempDir>>);

#[derive(Default)]
pub(crate) struct TestWorkspace {
    source: RefCell<Option<(Snapshot, File)>>,
    pub modules: ModuleSlot,
}

fn same_directory(snapshot: &Snapshot, parent: &File) -> R<bool> {
    let path = snapshot.path().symlink_metadata()?;
    let pinned = parent.metadata()?;
    Ok(path.is_dir()
        && path.mode() & 0o7777 == 0o700
        && (path.dev(), path.ino()) == (pinned.dev(), pinned.ino()))
}

impl TestWorkspace {
    // Successful requests have a fresh report directory. Remove it through
    // the pinned descriptor, without following a replacement link.
    pub fn park(&self, snapshot: Snapshot, parent: File) {
        self.modules.park(&parent);
        let discard = || -> R<()> {
            let dir = Snapshot::private_dir()?;
            let target = File::open(dir.path())?;
            nix::fcntl::renameat(&parent, ".nativebuild", target, "report")?;
            Ok(())
        };
        if discard().is_ok() && same_directory(&snapshot, &parent).unwrap_or(false) {
            self.source.replace(Some((snapshot, parent)));
            return;
        }
        snapshot.cleanup();
    }

    pub fn snapshot(&self, root: &Path, reviewed: &str) -> R<(Snapshot, bool)> {
        if let Some((snapshot, parent)) = self.source.take() {
            if snapshot.hash() == reviewed && same_directory(&snapshot, &parent).unwrap_or(false) {
                let matches = std::thread::scope(|scope| -> R<bool> {
                    let check = std::thread::Builder::new().spawn_scoped(scope, || {
                        capture(snapshot.path(), Capture::Hash, Inputs::Retained)
                            .is_ok_and(|hash| hash == reviewed)
                    });
                    if app_hash(root)? != reviewed {
                        return Err(
                            "Approval does not match the project, task or snapshot. Inspect again."
                                .into(),
                        );
                    }
                    Ok(check.is_ok_and(|worker| worker.join().unwrap_or(false)))
                })?;
                if matches && same_directory(&snapshot, &parent)? {
                    return Ok((snapshot, true));
                }
            }
            // On an edit the replacement is independent of the old copy.
            // Finish both operations before the new request can launch.
            return std::thread::scope(|scope| {
                let _ = std::thread::Builder::new().spawn_scoped(scope, move || snapshot.cleanup());
                Ok((Snapshot::app(root)?, false))
            });
        }
        Ok((Snapshot::app(root)?, false))
    }
}

impl ModuleSlot {
    pub fn available(&self) -> bool {
        self.0.borrow().is_some()
    }

    // Only the pinned snapshot descriptor and a newly allocated private
    // directory participate. renameat never follows a final symlink.
    pub fn park(&self, parent: &File) {
        let Ok(dir) = Snapshot::private_dir() else {
            return;
        };
        let Ok(target) = File::open(dir.path()) else {
            return;
        };
        if nix::fcntl::renameat(parent, "node_modules", target, "node_modules").is_ok() {
            self.0.replace(Some(dir));
        }
    }

    pub fn prepare(
        &self,
        installed: &Path,
        destination: &Path,
        cancelled: &impl Fn() -> R<bool>,
    ) -> R<bool> {
        if cancelled()? {
            return Err("Test installation cancelled".into());
        }
        if let Some(dir) = self.0.take() {
            let modules = dir.path().join("node_modules");
            let hit = dir.path().symlink_metadata().is_ok_and(|m| m.is_dir())
                && reusable(installed, &modules, cancelled).unwrap_or(false)
                && !cancelled()?
                && publish_new(&modules, destination).is_ok();
            if hit {
                return Ok(true);
            }
            cleanup_application(dir, Cleanup::default());
        }
        if cancelled()? {
            return Err("Test installation cancelled".into());
        }
        dependencies::app_modules(installed, destination, cancelled)?;
        Ok(false)
    }
}

impl Drop for ModuleSlot {
    fn drop(&mut self) {
        if let Some(dir) = self.0.take() {
            cleanup_application(dir, Cleanup::default());
        }
    }
}

fn reusable(installed: &Path, modules: &Path, cancelled: &impl Fn() -> R<bool>) -> R<bool> {
    if !installed.symlink_metadata()?.is_dir() || !modules.symlink_metadata()?.is_dir() {
        return Ok(false);
    }
    // A configured Vitest may update results or create temporary config files.
    // Replace those trees with fresh copies before comparing *all* entries.
    for name in [".vite", ".vite-temp", ".vitest-cache"] {
        let output = modules.join(name);
        match output.symlink_metadata() {
            Ok(m) if m.is_dir() => fs::remove_dir_all(&output)?,
            Ok(_) => return Ok(false),
            Err(e) if e.kind() == ErrorKind::NotFound => (),
            Err(e) => return Err(e.into()),
        }
        let source = installed.join(name);
        match source.symlink_metadata() {
            Ok(m) if m.is_dir() => dependencies::app_modules(&source, &output, cancelled)?,
            Ok(_) => return Ok(false),
            Err(e) if e.kind() == ErrorKind::NotFound => (),
            Err(e) => return Err(e.into()),
        }
    }
    let stop = std::sync::atomic::AtomicBool::new(false);
    std::thread::scope(|scope| {
        let private = std::thread::Builder::new().spawn_scoped(scope, || {
            tree_hash::cloned_app_digest(modules, &|| {
                Ok(stop.load(std::sync::atomic::Ordering::Relaxed))
            })
            .ok()
        })?;
        let digest = tree_hash::cloned_app_digest(installed, cancelled);
        if digest.is_err() {
            stop.store(true, std::sync::atomic::Ordering::Relaxed);
        }
        Ok(private.join().ok().flatten() == Some(digest?))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::{symlink, PermissionsExt};

    fn fixture() -> R<TempDir> {
        let root = tempfile::tempdir()?;
        let installed = root.path().join("installed");
        fs::create_dir_all(installed.join(".bin"))?;
        fs::write(installed.join("tool"), b"good")?;
        symlink("../tool", installed.join(".bin/tool"))?;
        fs::create_dir(installed.join(".vite"))?;
        fs::write(installed.join(".vite/result"), b"initial")?;
        Ok(root)
    }

    #[test]
    fn source_copy_must_match_every_entry_and_the_new_approval() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let original = root.join("input.ts");
        fs::write(&original, b"good")?;
        let reviewed = app_hash(root)?;
        let workspace = TestWorkspace::default();
        let (mut copy, hit) = workspace.snapshot(root, &reviewed)?;
        assert!(!hit);
        for case in 0..7 {
            let path = copy.path().to_owned();
            let parent = File::open(&path)?;
            let input = path.join("input.ts");
            let report = path.join(".nativebuild");
            fs::create_dir(&report)?;
            fs::write(report.join("result"), b"stale")?;
            match case {
                0 => (),
                1 => fs::write(&input, b"evil")?,
                2 => fs::write(path.join(".env"), b"stale")?,
                3 => fs::create_dir(path.join(".next"))?,
                4 => fs::set_permissions(&input, fs::Permissions::from_mode(0o711))?,
                5 => {
                    fs::remove_file(&input)?;
                    symlink(&original, &input)?;
                }
                _ => fs::hard_link(&input, root.join("alias"))?,
            }
            workspace.park(copy, parent);
            assert!(!report.exists());
            let (next, reused) = workspace.snapshot(root, &reviewed)?;
            assert_eq!(reused, case == 0);
            assert_eq!(path == next.path(), reused);
            assert_eq!(fs::read(next.path().join("input.ts"))?, b"good");
            assert_eq!(fs::read(&original)?, b"good");
            copy = next;
        }
        let parent = File::open(copy.path())?;
        fs::create_dir(copy.path().join(".nativebuild"))?;
        workspace.park(copy, parent);
        fs::write(&original, b"edit")?;
        assert!(workspace.snapshot(root, &reviewed).is_err());
        let (next, reused) = workspace.snapshot(root, &app_hash(root)?)?;
        assert!(!reused);
        assert_eq!(fs::read(next.path().join("input.ts"))?, b"edit");
        Ok(())
    }

    #[test]
    fn only_a_matching_installation_moves_between_snapshots() -> R<()> {
        let root = fixture()?;
        let installed = root.path().join("installed");
        let work = root.path().join("node_modules");
        let parent = File::open(root.path())?;
        let slot = ModuleSlot::default();
        assert!(!slot.prepare(&installed, &work, &|| Ok(false))?);
        fs::write(work.join(".vite/result"), b"stale")?;
        fs::write(root.path().join("report.json"), b"private")?;
        slot.park(&parent);
        assert!(slot.available() && !work.exists());
        let next = tempfile::tempdir()?;
        let dst = next.path().join("node_modules");
        assert!(slot.prepare(&installed, &dst, &|| Ok(false))?);
        assert!(!next.path().join("report.json").exists());
        assert_eq!(fs::read(dst.join(".vite/result"))?, b"initial");
        assert!(!slot.available());
        slot.park(&File::open(next.path())?);
        let private = slot.0.borrow().as_ref().unwrap().path().to_owned();
        drop(slot);
        assert!(!private.exists());
        Ok(())
    }

    #[test]
    fn changes_on_either_side_force_a_clean_copy() -> R<()> {
        let root = fixture()?;
        let installed = root.path().join("installed");
        let work = root.path().join("node_modules");
        let parent = File::open(root.path())?;
        let slot = ModuleSlot::default();
        slot.prepare(&installed, &work, &|| Ok(false))?;
        for case in 0..8 {
            let tool = work.join("tool");
            match case {
                0 => fs::write(&tool, b"evil")?,
                1 => fs::set_permissions(&tool, fs::Permissions::from_mode(0o711))?,
                2 => fs::write(work.join(".extra"), b"")?,
                3 => fs::remove_file(tool)?,
                4 => {
                    fs::remove_file(&tool)?;
                    symlink(installed.join("tool"), tool)?;
                }
                5 => {
                    fs::remove_file(&tool)?;
                    fs::hard_link(installed.join("tool"), tool)?;
                }
                6 => {
                    fs::remove_dir_all(work.join(".vite"))?;
                    symlink(installed.join(".vite"), work.join(".vite"))?;
                }
                _ => fs::write(installed.join("tool"), b"edit")?,
            }
            slot.park(&parent);
            assert!(
                !slot.prepare(&installed, &work, &|| Ok(false))?,
                "case {case}"
            );
            assert_eq!(
                fs::read(work.join(".bin/tool"))?,
                if case == 7 { b"edit" } else { b"good" }
            );
            assert!(!work.join(".extra").exists());
            assert_eq!(fs::read(installed.join(".vite/result"))?, b"initial");
        }
        Ok(())
    }

    #[test]
    fn cancellation_and_invalid_installation_cannot_replay_a_good_copy() -> R<()> {
        let root = fixture()?;
        let installed = root.path().join("installed");
        let work = root.path().join("node_modules");
        let parent = File::open(root.path())?;
        let slot = ModuleSlot::default();
        slot.prepare(&installed, &work, &|| Ok(false))?;
        slot.park(&parent);
        assert!(slot.prepare(&installed, &work, &|| Ok(true)).is_err());
        assert!(!work.exists());
        slot.prepare(&installed, &work, &|| Ok(false))?;
        slot.park(&parent);
        symlink("../other", installed.join("link"))?;
        assert!(slot.prepare(&installed, &work, &|| Ok(false)).is_err());
        assert!(!slot.available());
        Ok(())
    }
}
