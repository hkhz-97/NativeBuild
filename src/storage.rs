//! Report state on disk and remove one reviewed compiler cache. Runs, exports,
//! dependencies, volumes and backups are listed only. Nothing else is removable.
use crate::R;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs::{self, File, TryLockError};
use std::io::ErrorKind;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

const CACHE: &str = "next-cache";
const KEPT: [&str; 4] = ["builds", "dependencies", "incremental", "next-swc-v1"];

/// Allocated bytes. Cloned files can share blocks, so removal can free less.
fn size(root: &Path) -> R<u64> {
    let mut pending = vec![root.to_owned()];
    let mut total = 0;
    while let Some(path) = pending.pop() {
        let meta = match path.symlink_metadata() {
            // Another NativeBuild process can finish and clean up during the scan.
            Err(e) if e.kind() == ErrorKind::NotFound => continue,
            meta => meta?,
        };
        total += meta.blocks() * 512;
        if meta.is_dir() {
            match fs::read_dir(&path) {
                Err(e) if e.kind() == ErrorKind::NotFound => continue,
                entries => {
                    for entry in entries? {
                        pending.push(entry?.path());
                    }
                }
            }
        }
    }
    Ok(total)
}

fn present(path: &Path) -> R<bool> {
    match path.symlink_metadata() {
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(false),
        Ok(meta) if meta.is_dir() && meta.uid() == unsafe { nix::libc::geteuid() } => Ok(true),
        Ok(_) => Err("Expected a private state directory".into()),
        Err(e) => Err(e.into()),
    }
}

fn entry(home: &Path, id: &str) -> R<Option<(PathBuf, Value)>> {
    if id.len() != 64 || !id.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
        return Ok(None);
    }
    let dir = home.join(CACHE).join(id);
    let cache = dir.join("cache");
    if !present(&home.join(CACHE))? || !present(&dir)? || !present(&cache)? {
        return Ok(None);
    }
    let meta = cache.symlink_metadata()?;
    let mut row = json!({"id":id,"kind":"next_compiler_cache","bytes":size(&cache)?,
        "modified_at_ms":meta.mtime() * 1000 + meta.mtime_nsec() / 1_000_000});
    // A build replaces the whole directory, so its identity changes with the content.
    let identity = json!([row, meta.dev(), meta.ino(), meta.ctime(), meta.ctime_nsec()]);
    row["approval"] = json!(format!(
        "{:x}",
        Sha256::digest(serde_json::to_vec(&identity)?)
    ));
    Ok(Some((cache, row)))
}

pub fn list(home: &Path) -> R<Value> {
    let mut caches = vec![];
    let mut kept = json!({});
    if present(home)? {
        let root = home.join(CACHE);
        if present(&root)? {
            for item in fs::read_dir(root)? {
                if let Some((_, row)) = item?
                    .file_name()
                    .to_str()
                    .map_or(Ok(None), |id| entry(home, id))?
                {
                    caches.push(row);
                }
            }
        }
        for name in KEPT {
            let path = home.join(name);
            if present(&path)? {
                kept[name] = json!(size(&path)?);
            }
        }
    }
    caches.sort_by_key(|row| std::cmp::Reverse(row["bytes"].as_u64()));
    Ok(json!({"schema_version":1,"caches":caches,"kept_bytes":kept}))
}

pub fn clean(home: &Path, id: &str, approval: &str) -> R<Value> {
    const MISSING: &str = "No such cache. List storage again";
    let dir = entry(home, id)?
        .and_then(|(cache, _)| cache.parent().map(Path::to_owned))
        .ok_or(MISSING)?;
    // Builds hold this lock while they restore or publish the cache.
    let guard = File::open(&dir)?;
    match guard.try_lock() {
        Ok(()) => (),
        Err(TryLockError::WouldBlock) => return Err("A build is using this cache".into()),
        Err(TryLockError::Error(e)) => return Err(e.into()),
    }
    let (cache, row) = entry(home, id)?.ok_or(MISSING)?;
    if row["approval"] != approval {
        return Err("Missing or stale storage approval. List storage again".into());
    }
    // Move it away first. An interrupted removal never leaves a partial cache in place.
    let trash = tempfile::tempdir_in(&dir)?;
    fs::rename(&cache, trash.path().join("cache"))?;
    trash.close()?;
    Ok(json!({"status":"ok","removed":id,"bytes":row["bytes"]}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    #[test]
    fn removes_only_the_reviewed_idle_cache() -> R<()> {
        let temp = tempfile::tempdir()?;
        let home = temp.path();
        assert_eq!(list(&home.join("absent"))?["caches"], json!([]));
        let (one, two) = ("a".repeat(64), "b".repeat(64));
        for path in [
            format!("{CACHE}/{one}/cache"),
            format!("{CACHE}/{two}/cache"),
            "builds/1".into(),
            "volumes/data".into(),
        ] {
            fs::create_dir_all(home.join(&path))?;
            fs::write(home.join(path).join("file"), [1; 5000])?;
        }
        let report = list(home)?;
        assert_eq!(report["caches"].as_array().map(Vec::len), Some(2));
        assert!(report["kept_bytes"]["builds"].as_u64() >= Some(5000));
        assert!(report["kept_bytes"].get("volumes").is_none());
        let approval = entry(home, &one)?.unwrap().1["approval"].clone();
        let approval = approval.as_str().unwrap();

        let refused = |id: &str, digest: &str, text: &str| {
            let error = clean(home, id, digest).unwrap_err().to_string();
            assert!(error.contains(text), "{error}");
        };
        refused(&two, approval, "stale");
        refused("../builds/1", approval, "No such cache");
        let busy = File::open(home.join(CACHE).join(&one))?;
        busy.lock()?;
        refused(&one, approval, "A build is using");
        drop(busy);
        let cache = home.join(CACHE).join(&one).join("cache");
        fs::rename(&cache, home.join("old"))?;
        fs::create_dir(&cache)?;
        fs::write(cache.join("file"), [1; 5000])?;
        refused(&one, approval, "stale");

        let fresh = entry(home, &one)?.unwrap().1["approval"].clone();
        assert_eq!(clean(home, &one, fresh.as_str().unwrap())?["removed"], one);
        assert_eq!(fs::read_dir(home.join(CACHE).join(&one))?.count(), 0);
        assert!(home.join(CACHE).join(&two).join("cache/file").is_file());
        assert!(home.join("builds/1/file").is_file() && home.join("volumes/data/file").is_file());
        symlink(home.join("builds"), &cache)?;
        assert!(clean(home, &one, "").is_err());
        assert!(home.join("builds/1/file").is_file());
        Ok(())
    }
}
