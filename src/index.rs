//! Read-only application index. Suggestions never grant permission to run a task.
mod graph;
mod sensor;

use crate::{
    node::{app_vitest, vitest},
    workspace, R,
};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::time::Instant;

type Fingerprints = BTreeMap<String, (u32, [u8; 32])>;

#[derive(Default)]
struct Index {
    inputs: workspace::AppIndex,
    baseline: Option<Fingerprints>,
    previous: Fingerprints,
    modules: graph::Modules,
    last_hash: Option<String>,
    generation: u64,
}

impl Index {
    fn refresh(
        &mut self,
        root: &Path,
        requested: &[String],
        dirty: Option<&BTreeSet<PathBuf>>,
    ) -> R<Option<Value>> {
        let start = Instant::now();
        let mut current = Fingerprints::new();
        let mut unsupported_test = false;
        // Hold new edges separately until the whole capture passes validation.
        let mut updates = Vec::new();
        let hash = self
            .inputs
            .visit(root, dirty, &mut |path, mode, digest, bytes| {
                let name = path.to_str().ok_or("Index requires UTF-8 filenames")?;
                // Vitest can discover additional suffixes that --file cannot select.
                unsupported_test |= app_vitest::test_file(&name.to_ascii_lowercase(), true)
                    && !app_vitest::selectable(name);
                if vitest::source_stem(name).is_some()
                    && !self
                        .previous
                        .get(name)
                        .is_some_and(|(_, old)| *old == digest)
                {
                    let imports = bytes
                        .and_then(|b| std::str::from_utf8(b).ok())
                        .map_or_else(graph::unknown, graph::parse);
                    updates.push((name.to_owned(), imports));
                }
                current.insert(name.to_owned(), (mode, digest));
                Ok(())
            })?;
        if self.last_hash.as_ref() == Some(&hash) {
            return Ok(None);
        }
        let parsed = updates.len();
        self.modules
            .update(updates, |name| current.contains_key(name));
        let baseline = self.baseline.get_or_insert_with(|| current.clone());
        // Accumulate edits until they are reverted, even across coalesced saves.
        let changed: Vec<_> = requested
            .iter()
            .chain(
                current
                    .keys()
                    .filter(|p| current.get(*p) != baseline.get(*p)),
            )
            .chain(baseline.keys().filter(|p| !current.contains_key(*p)))
            .cloned()
            .collect::<BTreeSet<_>>()
            .into_iter()
            .collect();
        let (selection, tests) = if changed.is_empty() {
            ("none", vec![])
        } else if unsupported_test {
            ("full", vec![])
        } else if let Some(tests) = self.modules.tests(&changed) {
            ("files", tests)
        } else {
            ("full", vec![])
        };
        self.previous = current;
        self.last_hash = Some(hash);
        self.generation += 1;
        Ok(Some(json!({
            "status":"ready", "advisory":true, "generation":self.generation,
            "source_hash":self.last_hash, "files":self.previous.len(),
            "modules":self.modules.len(), "parsed":parsed, "changed":changed,
            "files_read":self.inputs.files_read, "bytes_read":self.inputs.bytes_read,
            "selection":selection, "tests":tests, "scan_us":start.elapsed().as_micros()
        })))
    }
}

pub fn run(root: &Path, changed: Vec<String>, watch: bool) -> R<u8> {
    if !root.symlink_metadata()?.is_dir() {
        return Err("Expected a project directory".into());
    }
    if !changed.iter().all(|path| vitest::safe(path)) {
        return Err("Expected relative changed paths without flags or traversal".into());
    }
    let root = root.canonicalize()?;
    // Subscribe before reading so saves during the first capture wake us too.
    let mut sensor = watch.then(|| sensor::Sensor::start(&root)).transpose()?;
    let mut index = Index::default();
    let mut dirty = None;
    let mut out = io::BufWriter::new(io::stdout().lock());
    loop {
        let update = match index.refresh(&root, &changed, dirty.as_ref()) {
            Ok(value) => value,
            Err(error) if watch && index.generation > 0 => {
                // Invalidate any previous suggestion. Recovery must emit even
                // when the next valid contents match the last valid capture.
                index.last_hash.take().map(|_| {
                    eprintln!("Index unavailable: {error}");
                    json!({"status":"unavailable","advisory":true,"selection":"none","tests":[]})
                })
            }
            Err(error) => return Err(error),
        };
        if let Some(event) = update {
            serde_json::to_writer(&mut out, &event)?;
            writeln!(out)?;
            out.flush()?;
        }
        let Some(sensor) = &mut sensor else {
            return Ok(0);
        };
        dirty = sensor.wait()?;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, os::unix::fs::symlink};

    #[test]
    fn updates_only_changed_imports_and_tracks_the_whole_session() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        fs::write(root.join("a.ts"), "export const n = 1")?;
        fs::write(root.join("b.ts"), "export const n = 2")?;
        let test = root.join("a.test.ts");
        fs::write(&test, "import './a'")?;
        let mut index = Index::default();
        let no_events = BTreeSet::new();
        let hints = Some(&no_events);
        let initial = index.refresh(root, &[], None)?.unwrap();
        assert_eq!(initial["parsed"], 3);
        assert_eq!(initial["selection"], "none");
        assert_eq!(initial["source_hash"], workspace::app_hash(root)?);
        fs::write(root.join(".env"), "ignored")?;
        assert!(index.refresh(root, &[], hints)?.is_none());

        let mtime = test.metadata()?.modified()?;
        fs::write(&test, "import './b'")?;
        fs::File::open(&test)?.set_modified(mtime)?;
        let edit = index.refresh(root, &[], hints)?.unwrap();
        assert_eq!(edit["tests"], json!(["a.test.ts"]));
        assert_eq!(edit["parsed"], 1);
        assert_eq!(edit["source_hash"], workspace::app_hash(root)?);
        assert_ne!(edit["source_hash"], initial["source_hash"]);
        fs::write(root.join("b.ts"), "export const n = 3")?;
        let both = index.refresh(root, &[], hints)?.unwrap();
        assert_eq!(both["changed"], json!(["a.test.ts", "b.ts"]));
        assert_eq!(both["tests"], json!(["a.test.ts"]));
        fs::remove_file(root.join("b.ts"))?;
        let removed = index.refresh(root, &[], hints)?.unwrap();
        assert_eq!(removed["selection"], "full");
        assert_eq!(removed["parsed"], 0);
        fs::write(root.join("b.ts"), "export const n = 2")?;
        fs::write(test, "import './a'")?;
        let reverted = index.refresh(root, &[], hints)?.unwrap();
        assert_eq!(reverted["source_hash"], initial["source_hash"]);
        assert_eq!(reverted["selection"], "none");
        assert_eq!(reverted["changed"], json!([]));
        Ok(())
    }

    #[test]
    fn refuses_links_and_never_uses_truncated_imports() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let source = root.join("big.ts");
        let mut payload = vec![b' '; 1024 * 1024 + 1];
        fs::write(&source, &payload)?;
        fs::write(root.join("big.spec.ts"), "import './big';")?;
        let mut index = Index::default();
        let requested = ["big.ts".to_owned()];
        let large = index.refresh(root, &requested, None)?.unwrap();
        assert_eq!(large["selection"], "full");
        assert_eq!(large["source_hash"], workspace::app_hash(root)?);
        let link = root.join("link.ts");
        symlink(&source, &link)?;
        assert!(index.refresh(root, &requested, None).is_err());
        fs::remove_file(&link)?;
        fs::hard_link(&source, &link)?;
        assert!(index.refresh(root, &requested, None).is_err());
        fs::remove_file(link)?;
        payload.pop();
        fs::write(&source, payload)?;
        let smaller = index.refresh(root, &requested, None)?.unwrap();
        assert_eq!(smaller["generation"], 2);
        assert_eq!(smaller["tests"], json!(["big.spec.ts"]));
        assert_eq!(smaller["source_hash"], workspace::app_hash(root)?);
        fs::write(root.join("extra.test.mtsx"), "import './big';")?;
        let mut fresh = Index::default();
        let unusual = fresh.refresh(root, &requested, None)?.unwrap();
        assert_eq!(unusual["selection"], "full");
        assert_ne!(unusual["source_hash"], smaller["source_hash"]);
        assert_eq!(unusual["source_hash"], workspace::app_hash(root)?);
        Ok(())
    }
}
