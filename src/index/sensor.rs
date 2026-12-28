//! Event paths invalidate cached reads. Only traversal discovers inputs.
use std::{
    collections::BTreeSet,
    path::{Path, PathBuf},
    time::Duration,
};
#[cfg(target_os = "macos")]
use std::{
    sync::{Arc, Mutex},
    time::Instant,
};

type Changes = Option<BTreeSet<PathBuf>>;

#[cfg(target_os = "macos")]
const RECONCILE: Duration = Duration::from_secs(30);
#[cfg(target_os = "macos")]
const LIMIT: usize = 256;

#[cfg(target_os = "macos")]
pub(super) struct Sensor {
    _watcher: notify::RecommendedWatcher,
    pending: std::sync::mpsc::Receiver<()>,
    changes: Arc<Mutex<Changes>>,
    next_scan: Instant,
    reconcile: Instant,
}

// None forces a full read and stays set until the consumer takes this batch.
#[cfg(target_os = "macos")]
fn record(root: &Path, result: notify::Result<notify::Event>, changes: Changes) -> Changes {
    let mut paths = changes?;
    let event = result.ok()?;
    if event.need_rescan() || event.paths.is_empty() {
        return None;
    }
    for path in event.paths {
        let relative = path.strip_prefix(root).ok()?;
        let name = relative.to_str()?.split('/').next()?;
        if name.is_empty()
            || relative
                .components()
                .any(|c| !matches!(c, std::path::Component::Normal(_)))
        {
            return None;
        }
        // Generated names such as "build" can be real nested routes.
        if crate::workspace::excluded_source(&name.to_ascii_lowercase()) {
            continue;
        }
        paths.insert(relative.to_owned());
        if paths.len() > LIMIT {
            return None;
        }
    }
    Some(paths)
}

#[cfg(target_os = "macos")]
impl Sensor {
    pub(super) fn start(root: &Path) -> crate::R<Self> {
        use notify::{RecursiveMode, Watcher};

        root.to_str().ok_or("Expected a UTF-8 watch directory")?;
        let project = root.to_owned();
        let (wake, pending) = std::sync::mpsc::sync_channel(1);
        let changes = Arc::new(Mutex::new(Some(BTreeSet::new())));
        let batch = Arc::clone(&changes);
        let mut watcher = notify::recommended_watcher(move |result| {
            if let Ok(mut paths) = batch.lock() {
                *paths = record(&project, result, paths.take());
                if !paths.as_ref().is_some_and(BTreeSet::is_empty) {
                    let _ = wake.try_send(());
                }
            }
        })?;
        watcher.watch(root, RecursiveMode::Recursive)?;
        let now = Instant::now();
        Ok(Self {
            _watcher: watcher,
            pending,
            changes,
            next_scan: now,
            reconcile: now + RECONCILE,
        })
    }

    pub(super) fn wait(&mut self) -> crate::R<Changes> {
        use std::sync::mpsc::RecvTimeoutError;

        let timeout = self.reconcile.saturating_duration_since(Instant::now());
        match self.pending.recv_timeout(timeout) {
            Ok(()) => {
                if let Some(delay) = self.next_scan.checked_duration_since(Instant::now()) {
                    std::thread::sleep(delay);
                }
            }
            Err(RecvTimeoutError::Timeout) => (),
            Err(RecvTimeoutError::Disconnected) => return Err("File watcher stopped".into()),
        }
        // Drain the pending wake and take its paths under the same lock.
        // The next save must start a new batch, even during a long scan.
        let mut paths = self.changes.lock().map_err(|_| "File watcher stopped")?;
        let _ = self.pending.try_recv();
        let now = Instant::now();
        self.next_scan = now + Duration::from_millis(10);
        let batch = paths.replace(BTreeSet::new());
        if now >= self.reconcile || batch.is_none() {
            self.reconcile = now + RECONCILE;
            return Ok(None);
        }
        Ok(batch)
    }
}

#[cfg(not(target_os = "macos"))]
pub(super) struct Sensor;

#[cfg(not(target_os = "macos"))]
impl Sensor {
    pub(super) fn start(_root: &Path) -> crate::R<Self> {
        Ok(Self)
    }

    pub(super) fn wait(&mut self) -> crate::R<Changes> {
        std::thread::sleep(Duration::from_secs(2));
        Ok(None)
    }
}

#[cfg(all(test, target_os = "macos"))]
mod tests {
    use super::*;
    use notify::{event::Flag, Event, EventKind};

    const ROOT: &str = "/project";

    fn edit(path: &str) -> Event {
        Event::new(EventKind::Any).add_path(Path::new(ROOT).join(path))
    }

    #[test]
    fn keeps_both_rename_paths_and_deduplicates_bursts_without_generated_roots() {
        let root = Path::new(ROOT);
        let mut batch = Some(BTreeSet::new());
        for path in [
            ".next/cache/page.js",
            "node_modules/vitest/package.json",
            ".git/index",
            "target/debug/check",
            ".env.local",
        ] {
            batch = record(root, Ok(edit(path)), batch);
        }
        assert_eq!(batch, Some(BTreeSet::new()));
        batch = record(
            root,
            Ok(edit(".git/index").add_path(root.join("src/a.ts"))),
            batch,
        );
        batch = record(
            root,
            Ok(edit("src/a.ts").add_path(root.join("app/build/page.ts"))),
            batch,
        );
        assert_eq!(
            batch,
            Some(BTreeSet::from([
                "src/a.ts".into(),
                "app/build/page.ts".into()
            ]))
        );
    }

    #[test]
    fn uncertain_batches_require_full_reads_even_after_more_edits() {
        let root = Path::new(ROOT);
        for event in [
            Ok(edit(".git/index").set_flag(Flag::Rescan)),
            Ok(Event::new(EventKind::Any)),
            Ok(edit("")),
            Ok(edit("src/../other")),
            Ok(edit("/outside")),
            Err(notify::Error::generic("dropped event")),
        ] {
            let mut batch = Some(BTreeSet::new());
            batch = record(root, event, batch);
            batch = record(root, Ok(edit("src/a.ts")), batch);
            assert!(batch.is_none());
        }
        let mut batch = Some(BTreeSet::new());
        for i in 0..LIMIT {
            batch = record(root, Ok(edit(&format!("{i}.ts"))), batch);
        }
        batch = record(root, Ok(edit("0.ts")), batch);
        assert_eq!(batch.as_ref().unwrap().len(), LIMIT);
        batch = record(root, Ok(edit("extra.ts")), batch);
        assert!(batch.is_none());
    }
}
