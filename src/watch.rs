//! Poll only snapshot inputs. Do not retain open files or walk generated trees.
use crate::{
    workspace::{change_stamp, source_hash},
    R,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::cell::Cell;
use std::path::Path;
use std::time::{Duration, Instant};

const TICK: Duration = Duration::from_millis(50);
const RECONCILE: Duration = Duration::from_secs(3);

// Each watch job owns its pending edit. The first snapshot is a fresh, private
// directory. Its name distinguishes concurrent owners with the same scope.
pub struct Session {
    id: String,
    pub key: String,
    generation: u64,
    pending: Option<String>,
}

impl Session {
    pub fn new(owner: &Path, task: &str, key: String) -> Self {
        let mut hash = Sha256::new_with_prefix(b"watch-v1\0");
        hash.update(owner.as_os_str().as_encoded_bytes());
        hash.update([0]);
        hash.update(task);
        hash.update([0]);
        hash.update(&key);
        Self {
            id: format!("{:x}", hash.finalize()),
            key,
            generation: 1,
            pending: None,
        }
    }

    pub fn enqueue(&mut self, hash: String) {
        self.generation += 1;
        self.pending = Some(hash);
    }

    // Only compare an admitted, reapproved snapshot. A queue of saves shares
    // this watcher's one pending request, with its original age and priority.
    pub fn admit(&mut self, source: &str, request_id: i64) -> Value {
        let replaced = self.pending.take().is_some_and(|pending| pending != source);
        let superseded = replaced.then_some(self.generation);
        if replaced {
            self.generation += 1;
        }
        json!({
            "session_id": self.id,
            "generation": self.generation,
            "superseded_generation": superseded,
            "superseded_request_id": replaced.then_some(request_id)
        })
    }
}

#[derive(Debug)]
pub struct StaleFallback;

impl std::fmt::Display for StaleFallback {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Fast test inputs changed while waiting for the broad suite. Inspect again.")
    }
}

impl std::error::Error for StaleFallback {}

pub struct Attempt<'a> {
    root: &'a Path,
    stamp: &'a str,
    source: &'a str,
    next: Cell<Instant>,
    superseded: Cell<bool>,
}

impl Attempt<'_> {
    pub fn stale(&self, finishing: bool) -> R<bool> {
        if !self.superseded.get() && (finishing || Instant::now() >= self.next.get()) {
            let before = Instant::now();
            if (finishing || change_stamp(self.root)? != self.stamp)
                && source_hash(self.root)? != self.source
            {
                self.superseded.set(true);
            }
            self.next
                .set(Instant::now() + Duration::from_millis(100).max(before.elapsed() * 10));
        }
        Ok(self.superseded.get())
    }

    // The full hash at broad promotion can observe a change between polls.
    pub fn outcome<T>(&self, result: R<Option<T>>) -> R<Option<T>> {
        match result {
            Err(error) if error.is::<StaleFallback>() => {
                self.superseded.set(true);
                Ok(None)
            }
            other => other,
        }
    }

    pub fn superseded(&self) -> bool {
        self.superseded.get()
    }

    pub fn stopped(&self) {
        self.superseded.set(false);
    }
}

pub struct Watch<'a> {
    root: &'a Path,
    stamp: String,
}

impl<'a> Watch<'a> {
    pub fn new(root: &'a Path) -> R<Self> {
        Ok(Self {
            root,
            stamp: change_stamp(root)?,
        })
    }

    pub fn attempt<'b>(&'b self, source: &'b str) -> Attempt<'b> {
        Attempt {
            root: self.root,
            stamp: &self.stamp,
            source,
            next: Cell::new(Instant::now()),
            superseded: Cell::new(false),
        }
    }

    pub fn next(&mut self, stopped: impl Fn() -> bool) -> R<bool> {
        let deadline = Instant::now() + RECONCILE;
        let mut delay = TICK * 3;
        let mut changed = 0;
        loop {
            let until = (Instant::now() + delay).min(deadline);
            while Instant::now() < until {
                if stopped() {
                    return Ok(false);
                }
                std::thread::sleep(TICK.min(until.saturating_duration_since(Instant::now())));
            }
            if Instant::now() >= deadline {
                return Ok(!stopped());
            }
            let start = Instant::now();
            let stamp = change_stamp(self.root)?;
            if self.stamp != stamp {
                self.stamp = stamp;
                changed += 1;
                // Group nearby saves without waiting indefinitely for a quiet editor.
                if changed == 4 {
                    return Ok(true);
                }
                delay = TICK;
            } else if changed > 0 {
                return Ok(true);
            } else {
                // Back off for large projects. Periodically verify the full hash.
                delay = (TICK * 3).max(start.elapsed() * 10);
            }
        }
    }
}

// Compare immutable source copies before any tools create output in them.
#[derive(Default)]
pub struct Files(std::collections::BTreeMap<String, [u8; 32]>);

impl Files {
    pub fn read(snapshot: &Path) -> R<Self> {
        use sha2::{Digest, Sha256};
        let mut files = Self::default();
        let mut dirs = vec![snapshot.to_owned()];
        while let Some(dir) = dirs.pop() {
            for item in std::fs::read_dir(dir)? {
                let item = item?;
                let file = item.path();
                if item.file_type()?.is_dir() {
                    dirs.push(file);
                    continue;
                }
                let name = file
                    .strip_prefix(snapshot)?
                    .to_str()
                    .ok_or("Expected UTF-8 test paths")?;
                let mut hash = Sha256::new();
                std::io::copy(&mut std::fs::File::open(&file)?, &mut hash)?;
                files.0.insert(name.to_owned(), hash.finalize().into());
            }
        }
        Ok(files)
    }

    pub fn changes(&self, previous: &Self) -> Vec<String> {
        self.0
            .keys()
            .filter(|name| self.0.get(*name) != previous.0.get(*name))
            .chain(previous.0.keys().filter(|name| !self.0.contains_key(*name)))
            .cloned()
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn one_pending_request_keeps_only_the_latest_approved_generation() {
        let mut session = Session::new(Path::new("first-snapshot"), "check", "scope".into());
        let first = session.admit("initial", 11);
        assert_eq!(first["generation"], 1);
        assert!(first["superseded_generation"].is_null());
        session.enqueue("edit".into());
        let next = session.admit("newer", 12);
        assert_eq!(next["session_id"], first["session_id"]);
        assert_eq!(next["generation"], 3);
        assert_eq!(next["superseded_generation"], 2);
        assert_eq!(next["superseded_request_id"], 12);
        session.enqueue("last".into());
        let last = session.admit("last", 14);
        assert_eq!(last["generation"], 4);
        assert!(last["superseded_generation"].is_null());
        assert!(last["superseded_request_id"].is_null());
    }

    #[test]
    fn distinct_owners_tasks_and_approvals_do_not_replace_each_other() {
        let mut ids = std::collections::BTreeSet::new();
        for (owner, name, key) in [
            ("owner-a", "check", "project-and-tools-a"),
            ("owner-b", "check", "project-and-tools-a"),
            ("owner-a", "test", "project-and-tools-a"),
            ("owner-a", "check", "project-and-tools-b"),
        ] {
            let mut session = Session::new(Path::new(owner), name, key.into());
            let first = session.admit("source", 1);
            assert!(ids.insert(first["session_id"].as_str().unwrap().to_owned()));
            assert_eq!(first["generation"], 1);
        }
    }

    #[test]
    fn promotion_can_supersede_between_polls_but_cannot_mask_an_execution_error() -> R<()> {
        let project = tempfile::tempdir()?;
        let watcher = Watch::new(project.path())?;
        let attempt = watcher.attempt("source");
        assert!(attempt.outcome::<()>(Err("worker failed".into())).is_err());
        assert!(!attempt.superseded());
        assert_eq!(attempt.outcome::<()>(Err(StaleFallback.into()))?, None);
        assert!(attempt.superseded());
        attempt.stopped();
        assert!(!attempt.superseded());
        Ok(())
    }

    #[test]
    fn final_watch_check_compares_content_even_at_same_size_and_mtime() -> R<()> {
        let project = tempfile::tempdir()?;
        let path = project.path().join("main.ts");
        fs::write(&path, "let i = 1")?;
        let mtime = path.metadata()?.modified()?;
        let previous = crate::workspace::source_hash(project.path())?;
        let watcher = Watch::new(project.path())?;
        let attempt = watcher.attempt(&previous);
        assert!(!attempt.stale(false)?);
        fs::write(&path, "let i = 2")?;
        fs::File::options()
            .write(true)
            .open(&path)?
            .set_modified(mtime)?;
        assert!(attempt.stale(true)?);
        fs::write(&path, "let i = 1")?;
        assert!(attempt.stale(true)?);
        Ok(())
    }

    #[test]
    fn diff_includes_nested_deletions_and_ignores_unchanged_files() -> R<()> {
        let root = tempfile::tempdir()?;
        let file = root.path().join("domain/leaf.ts");
        fs::create_dir(file.parent().unwrap())?;
        fs::write(&file, "previous")?;
        fs::write(root.path().join("unchanged.ts"), "same")?;
        let before = Files::read(root.path())?;
        fs::write(&file, "temporary")?;
        fs::remove_file(file)?;
        assert_eq!(
            Files::read(root.path())?.changes(&before),
            ["domain/leaf.ts"]
        );
        Ok(())
    }

    #[test]
    fn nested_edit_wakes_before_periodic_rescan() -> R<()> {
        let project = tempfile::tempdir()?;
        let src = project.path().join("src");
        fs::create_dir(&src)?;
        let mut watch = Watch::new(project.path())?;
        let started = Instant::now();
        fs::write(src.join("main.ts"), "export const n = 1;")?;
        assert!(watch.next(|| started.elapsed() >= Duration::from_secs(2))?);
        Ok(())
    }

    #[test]
    fn continuous_writes_cannot_postpone_a_rescan_forever() -> R<()> {
        let project = tempfile::tempdir()?;
        let mut watch = Watch::new(project.path())?;
        let file = project.path().join("busy");
        let started = Instant::now();
        std::thread::scope(|scope| {
            let waiting = scope.spawn(move || {
                watch
                    .next(|| started.elapsed() >= Duration::from_secs(2))
                    .unwrap()
            });
            while !waiting.is_finished() {
                fs::write(&file, "change").unwrap();
                std::thread::sleep(Duration::from_millis(10));
            }
            assert!(waiting.join().unwrap());
        });
        Ok(())
    }

    #[test]
    fn interruption_wins_over_pending_changes() -> R<()> {
        let project = tempfile::tempdir()?;
        let mut watch = Watch::new(project.path())?;
        fs::write(project.path().join("changed"), "")?;
        assert!(!watch.next(|| true)?);
        Ok(())
    }
}
