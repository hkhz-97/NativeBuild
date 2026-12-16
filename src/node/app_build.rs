//! Assemble standalone builds and private compiler caches in separate staging trees.
use crate::R;
use sha2::{Digest, Sha256};
use std::fs::{self, DirBuilder, File};
use std::io::ErrorKind;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};

pub struct Build {
    work: PathBuf,
    state: PathBuf,
    key: String,
    restored: bool,
}

fn dir(path: &Path) -> R<()> {
    if !path.symlink_metadata()?.is_dir() {
        return Err(format!("Expected a directory without links: {}", path.display()).into());
    }
    Ok(())
}

fn private(path: &Path) -> R<()> {
    DirBuilder::new().recursive(true).mode(0o700).create(path)?;
    dir(path)?;
    if path.symlink_metadata()?.mode() & 0o022 != 0 {
        return Err("Expected a trusted NativeBuild state directory".into());
    }
    Ok(())
}

fn present(path: &Path) -> R<bool> {
    match path.symlink_metadata() {
        Ok(_) => Ok(true),
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(false),
        Err(e) => Err(e.into()),
    }
}

fn regular(path: &Path) -> R<u64> {
    let m = path.symlink_metadata()?;
    if !m.is_file() || m.nlink() != 1 {
        return Err(format!("Expected a regular file without links: {}", path.display()).into());
    }
    Ok(m.len())
}

// Next aliases external packages by hash. Never dereference a link while exporting.
fn package_link(root: &Path, path: &Path) -> R<PathBuf> {
    let target = fs::read_link(path)?;
    let package = target
        .to_str()
        .and_then(|s| s.strip_prefix("../../node_modules/"))
        .ok_or("Unexpected Next package link target")?;
    let alias = path
        .file_name()
        .and_then(|s| s.to_str())
        .and_then(|s| s.rsplit_once('-'));
    if !matches!(alias, Some((name, hash)) if !name.is_empty() && hash.len() == 16 && hash.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        return Err("Unexpected Next package alias".into());
    }
    let valid = |s: &str| {
        !s.is_empty()
            && !s.starts_with('.')
            && s.bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_.~".contains(&b))
    };
    let modules = root.join("node_modules");
    dir(&modules)?;
    match package.split_once('/') {
        Some((scope, name)) if scope.strip_prefix('@').is_some_and(valid) && valid(name) => {
            dir(&modules.join(scope))?
        }
        None if valid(package) => (),
        _ => return Err("Invalid Next package path".into()),
    }
    dir(&modules.join(package))?;
    Ok(target)
}

// A rename would leave the published output writable through old file descriptors.
// Validate before cloning (to catch hard links) and check the new private copy.
fn transfer(from: &Path, to: &Path, standalone: bool) -> R<usize> {
    #[cfg(target_os = "macos")]
    if crate::dependencies::clone_tree(from, to)? {
        return walk(to, None, standalone);
    }
    fs::create_dir(to)?;
    walk(from, Some(to), standalone)
}

// Validate and optionally copy. The destination is always in private staging.
fn walk(from: &Path, to: Option<&Path>, standalone: bool) -> R<usize> {
    let aliases = from.join(".next/node_modules");
    let mut dirs = vec![(from.to_owned(), to.map(Path::to_owned))];
    let mut files = 0;
    while let Some((src, dst)) = dirs.pop() {
        dir(&src)?;
        for entry in fs::read_dir(&src)? {
            let item = entry?;
            let out = dst.as_ref().map(|d| d.join(item.file_name()));
            if item.file_type()?.is_dir() {
                if let Some(path) = &out {
                    fs::create_dir(path)?;
                }
                dirs.push((item.path(), out));
            } else if standalone && src == aliases && item.file_type()?.is_symlink() {
                let target = package_link(from, &item.path())?;
                if let Some(path) = out {
                    std::os::unix::fs::symlink(target, path)?;
                }
            } else {
                regular(&item.path())?;
                if let Some(path) = out {
                    fs::copy(item.path(), path)?;
                }
                files += 1;
            }
        }
    }
    Ok(files)
}

impl Build {
    pub fn prepare(work: &Path, state: &Path, key: &str) -> R<Self> {
        if key.is_empty() {
            return Err("Missing Next build cache key".into());
        }
        dir(work)?;
        let next = work.join(".next");
        fs::create_dir(&next)?;
        let mut build = Self {
            work: work.to_owned(),
            state: state.to_owned(),
            key: format!("{:x}", Sha256::digest(key.as_bytes())),
            restored: false,
        };
        let (saved, _guard) = build.lock_cache()?;
        if present(&saved)? {
            let cache = next.join("cache");
            walk(&saved, None, false)?;
            build.restored = transfer(&saved, &cache, false)? > 0;
        }
        Ok(build)
    }

    pub fn restored(&self) -> bool {
        self.restored
    }

    fn lock_cache(&self) -> R<(PathBuf, File)> {
        private(&self.state)?;
        let root = self.state.join("next-cache");
        private(&root)?;
        let dir = root.join(&self.key);
        private(&dir)?;
        let guard = File::open(&dir)?;
        guard.lock()?;
        Ok((dir.join("cache"), guard))
    }

    fn validate(&self) -> R<()> {
        dir(&self.work)?;
        let next = self.work.join(".next");
        dir(&next)?;
        let standalone = next.join("standalone");
        dir(&standalone)?;
        let id = next.join("BUILD_ID");
        if !(1..=1024).contains(&regular(&id)?)
            || fs::read_to_string(&id)?.trim().is_empty()
            || regular(&standalone.join("server.js"))? == 0
        {
            return Err("Missing Next build ID or standalone server".into());
        }
        walk(&standalone, None, true)?;
        let marker = standalone.join(".next/BUILD_ID");
        if present(&marker)? && (regular(&marker)? > 1024 || fs::read(&marker)? != fs::read(&id)?) {
            return Err("Standalone build ID differs from Next output".into());
        }
        if walk(&next.join("static"), None, false)? == 0 {
            return Err("Empty .next/static directory".into());
        }
        for source in [self.work.join("public"), next.join("cache")] {
            if present(&source)? {
                walk(&source, None, false)?;
            }
        }
        Ok(())
    }

    fn stage(&self, out: &Path) -> R<()> {
        self.validate()?;
        let next = self.work.join(".next");
        transfer(&next.join("standalone"), out, true)?;
        fs::set_permissions(out, fs::Permissions::from_mode(0o700))?;
        let bundle = out.join(".next");
        fs::create_dir_all(&bundle)?;
        let target = bundle.join("BUILD_ID");
        if !present(&target)? {
            fs::copy(next.join("BUILD_ID"), target)?;
        }
        // Never ship a traced compiler cache or stale public/static files.
        for name in [".next/cache", ".next/static", "public"] {
            let path = out.join(name);
            if present(&path)? {
                fs::remove_dir_all(path)?;
            }
        }
        transfer(&next.join("static"), &bundle.join("static"), false)?;
        let public = self.work.join("public");
        if present(&public)? {
            transfer(&public, &out.join("public"), false)?;
        }
        Ok(())
    }

    // Keep the previous cache until the output has its final name. No other
    // build may restore the pending cache while publication can still fail.
    fn commit(&self, publish: impl FnOnce() -> R<()>) -> R<()> {
        let cache = self.work.join(".next/cache");
        if !present(&cache)? {
            return publish();
        }
        let (saved, _guard) = self.lock_cache()?;
        let stage = tempfile::tempdir_in(saved.parent().unwrap())?;
        let pending = stage.path().join("cache");
        transfer(&cache, &pending, false)?;
        fs::set_permissions(&pending, fs::Permissions::from_mode(0o700))?;
        let old = stage.path().join("previous");
        let had_cache = present(&saved)?;
        if had_cache {
            dir(&saved)?;
            fs::rename(&saved, &old)?;
        }
        let result = fs::rename(&pending, &saved)
            .map_err(Into::into)
            .and_then(|_| publish());
        if result.is_err() {
            let rollback = || -> R<()> {
                if !present(&pending)? {
                    fs::rename(&saved, &pending)?;
                }
                if had_cache {
                    fs::rename(&old, &saved)?;
                }
                Ok(())
            };
            if let Err(e) = rollback() {
                let backup = stage.keep();
                return Err(
                    format!("Cache rollback failed ({e}). Backup: {}", backup.display()).into(),
                );
            }
        }
        result
    }

    #[cfg(test)]
    fn publish(&self, id: i64) -> R<PathBuf> {
        self.publish_checked(id, |_| Ok(()))
    }

    pub fn publish_checked(
        &self,
        id: i64,
        before_commit: impl FnOnce(&Path) -> R<()>,
    ) -> R<PathBuf> {
        private(&self.state)?;
        let builds = self.state.join("builds");
        private(&builds)?;
        let path = builds.join(id.to_string());
        if present(&path)? {
            return Err("Build output already exists".into());
        }
        let stage = tempfile::tempdir_in(&builds)?;
        let out = stage.path().join("output");
        self.stage(&out)?;
        self.commit(|| {
            let guard = File::open(&builds)?;
            guard.lock()?;
            if present(&path)? {
                return Err("Build output already exists".into());
            }
            // A stop request can arrive while waiting for the publication lock.
            before_commit(&out)?;
            Ok(fs::rename(&out, &path)?)
        })?;
        Ok(path)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use tempfile::tempdir;

    fn output(work: &Path) -> R<()> {
        let next = work.join(".next");
        fs::create_dir_all(next.join("standalone/.next/static"))?;
        fs::create_dir_all(next.join("static/chunks"))?;
        fs::write(next.join("BUILD_ID"), "release-1")?;
        fs::write(next.join("standalone/server.js"), "start()")?;
        fs::write(next.join("standalone/.next/static/obsolete"), "stale")?;
        fs::write(next.join("static/chunks/app.js"), "ok")?;
        Ok(())
    }

    #[test]
    fn publishes_assets_and_restores_only_a_private_cache() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let root = work.path();
        let build = Build::prepare(root, state.path(), "key")?;
        assert!(!build.restored());
        output(root)?;
        fs::create_dir(root.join("public"))?;
        fs::write(root.join("public/icon.svg"), "<svg/>")?;
        fs::create_dir_all(root.join(".next/cache"))?;
        fs::write(root.join(".next/cache/entry"), "v1")?;
        build.validate()?;
        let out = build.publish(1)?;
        assert_eq!(out, state.path().join("builds/1"));
        for file in [
            "server.js",
            ".next/static/chunks/app.js",
            "public/icon.svg",
            ".next/BUILD_ID",
        ] {
            assert!(out.join(file).is_file(), "{file}");
        }
        assert!(!out.join(".next/static/obsolete").exists());
        assert!(!out.join(".next/cache").exists());
        assert!(build.publish(1).is_err());
        let again = tempdir()?;
        let second = Build::prepare(again.path(), state.path(), "key")?;
        assert!(second.restored());
        assert!(!again.path().join(".next/BUILD_ID").exists());
        fs::write(again.path().join(".next/cache/entry"), "v2")?;
        let other = tempdir()?;
        assert!(Build::prepare(other.path(), state.path(), "key")?.restored());
        assert_eq!(
            fs::read_to_string(other.path().join(".next/cache/entry"))?,
            "v1"
        );
        output(again.path())?;
        second.publish(2)?;
        let last = tempdir()?;
        assert!(Build::prepare(last.path(), state.path(), "key")?.restored());
        assert_eq!(
            fs::read_to_string(last.path().join(".next/cache/entry"))?,
            "v2"
        );
        assert!(!Build::prepare(tempdir()?.path(), state.path(), "other")?.restored());
        Ok(())
    }

    #[test]
    fn surviving_writers_cannot_mutate_an_export_or_saved_cache() -> R<()> {
        use std::io::Write;
        let state = tempdir()?;
        let work = tempdir()?;
        let build = Build::prepare(work.path(), state.path(), "key")?;
        output(work.path())?;
        let next = work.path().join(".next");
        fs::create_dir_all(next.join("cache"))?;
        fs::write(next.join("cache/code"), "original")?;
        let writable = |p| File::options().write(true).open(next.join(p));
        let mut server = writable("standalone/server.js")?;
        let mut cache = writable("cache/code")?;
        let out = build.publish(1)?;
        server.write_all(b"changed")?;
        cache.write_all(b"changed")?;
        assert_eq!(fs::read_to_string(out.join("server.js"))?, "start()");
        let saved = build.lock_cache()?.0;
        assert_eq!(fs::read_to_string(saved.join("code"))?, "original");
        Ok(())
    }

    #[test]
    fn rejected_staged_output_keeps_the_previous_cache() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let build = Build::prepare(work.path(), state.path(), "key")?;
        output(work.path())?;
        let cache = work.path().join(".next/cache");
        fs::create_dir_all(&cache)?;
        fs::write(cache.join("key"), "first")?;
        build.publish(1)?;
        fs::write(cache.join("key"), "second")?;
        let failed = build.publish_checked(2, |out| {
            assert!(out.join("server.js").is_file());
            assert!(!state.path().join("builds/2").exists());
            assert!(matches!(
                File::open(state.path().join("builds"))?.try_lock(),
                Err(std::fs::TryLockError::WouldBlock)
            ));
            Err("Interrupted hashing".into())
        });
        assert!(failed.is_err());
        assert!(!state.path().join("builds/2").exists());
        assert_eq!(
            fs::read_to_string(build.lock_cache()?.0.join("key"))?,
            "first"
        );
        Ok(())
    }

    #[test]
    fn late_conflict_preserves_output_and_last_successful_cache() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let first = Build::prepare(work.path(), state.path(), "key")?;
        output(work.path())?;
        let next = work.path().join(".next");
        fs::create_dir(next.join("cache"))?;
        fs::write(next.join("cache/data"), "good")?;
        fs::create_dir_all(next.join("standalone/public"))?;
        fs::write(next.join("standalone/public/obsolete"), "old")?;
        let out = first.publish(1)?;
        assert!(!out.join("public").exists());
        assert_eq!(out.metadata()?.mode() & 0o777, 0o700);

        let other = tempdir()?;
        let second = Build::prepare(other.path(), state.path(), "key")?;
        output(other.path())?;
        fs::write(other.path().join(".next/cache/data"), "bad")?;
        assert!(second.publish(1).is_err());
        let stage = tempdir()?;
        second.stage(&stage.path().join("bundle"))?;
        assert!(second.commit(|| Err("late conflict".into())).is_err());
        let third = tempdir()?;
        assert!(Build::prepare(third.path(), state.path(), "key")?.restored());
        assert_eq!(
            fs::read_to_string(third.path().join(".next/cache/data"))?,
            "good"
        );
        assert_eq!(fs::read_to_string(out.join("server.js"))?, "start()");
        Ok(())
    }

    #[test]
    fn rejects_external_hard_links_before_transfer_or_clone() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let build = Build::prepare(work.path(), state.path(), "key")?;
        output(work.path())?;
        let external = state.path().join("external");
        fs::write(&external, "private")?;
        fs::hard_link(&external, work.path().join(".next/static/linked"))?;
        assert!(build.publish(1).is_err());
        assert!(!state.path().join("builds/1").exists());

        let saved = build.lock_cache()?.0;
        fs::create_dir(&saved)?;
        fs::hard_link(&external, saved.join("linked"))?;
        let other = tempdir()?;
        assert!(Build::prepare(other.path(), state.path(), "key").is_err());
        assert!(!other.path().join(".next/cache/linked").exists());
        Ok(())
    }

    #[test]
    fn rejects_stale_incomplete_and_linked_outputs() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let root = work.path();
        let build = Build::prepare(root, state.path(), "key")?;
        assert!(build.validate().is_err());
        output(root)?;
        assert!(Build::prepare(root, state.path(), "key").is_err());
        let marker = root.join(".next/standalone/.next/BUILD_ID");
        fs::write(&marker, "stale")?;
        assert!(build.validate().is_err());
        assert!(build.publish(1).is_err());
        fs::write(&marker, "release-1")?;
        build.validate()?;
        for path in [
            ".next/standalone/server.js",
            ".next/BUILD_ID",
            ".next/static/chunks/app.js",
        ] {
            let item = root.join(path);
            let bytes = fs::read(&item)?;
            fs::remove_file(&item)?;
            assert!(build.publish(1).is_err(), "{path}");
            fs::write(item, bytes)?;
        }
        for path in [
            ".next/cache",
            "public",
            ".next/static/link",
            ".next/standalone/link",
        ] {
            let item = root.join(path);
            symlink(state.path(), &item)?;
            assert!(build.publish(1).is_err(), "{path}");
            assert!(!state.path().join("builds/1").exists());
            fs::remove_file(item)?;
        }
        build.publish(1)?;
        Ok(())
    }

    #[test]
    fn exports_only_relative_next_package_aliases() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let root = work.path();
        let build = Build::prepare(root, state.path(), "key")?;
        output(root)?;
        let bundle = root.join(".next/standalone");
        let aliases = bundle.join(".next/node_modules");
        fs::create_dir_all(&aliases)?;
        let packages = bundle.join("node_modules");
        for name in ["pg", "@scope/pkg"] {
            fs::create_dir_all(packages.join(name))?;
            fs::write(packages.join(name).join("index.js"), "ok")?;
        }
        let alias = "pg-587764f78a6c7a9c";
        let link = aliases.join(alias);
        let target = "../../node_modules/pg";
        for bad in [
            "../../../node_modules/pg",
            "../../node_modules/../node_modules/pg",
            "../../node_modules/@scope",
            "../../node_modules/pg/index.js",
            "../../node_modules/missing",
            packages.join("pg").to_str().unwrap(),
        ] {
            symlink(bad, &link)?;
            assert!(build.validate().is_err(), "{bad}");
            assert!(build.publish(1).is_err(), "{bad}");
            fs::remove_file(&link)?;
        }
        for sub in [
            ".next/cache",
            "public",
            ".next/static",
            ".next/standalone/public",
        ] {
            let path = root.join(sub);
            fs::create_dir_all(path.join(".next/node_modules"))?;
            fs::create_dir_all(path.join("node_modules/pg"))?;
            let wrong = path.join(".next/node_modules").join(alias);
            symlink(target, &wrong)?;
            assert!(build.publish(1).is_err(), "{sub}");
            fs::remove_file(wrong)?;
        }
        symlink(target, &link)?;
        let scoped = ".next/node_modules/pkg-1234567890abcdef";
        symlink("../../node_modules/@scope/pkg", bundle.join(scoped))?;
        for part in ["pg", "@scope", ""] {
            let original = if part.is_empty() {
                packages.clone()
            } else {
                packages.join(part)
            };
            let aside = bundle.join("aside");
            fs::rename(&original, &aside)?;
            symlink(&aside, &original)?;
            assert!(build.validate().is_err());
            fs::remove_file(&original)?;
            fs::rename(&aside, original)?;
        }
        build.validate()?;
        let out = build.publish(1)?;
        let copied = out.join(".next/node_modules").join(alias);
        assert_eq!(fs::read_link(&copied)?, Path::new(target));
        for path in [copied, out.join(scoped)] {
            assert_eq!(fs::read_to_string(path.join("index.js"))?, "ok");
        }
        Ok(())
    }

    #[test]
    #[ignore = "explicit synthetic timing sample"]
    fn measure_build_materialization() -> R<()> {
        use std::time::Instant;
        for _ in 0..5 {
            let state = tempdir()?;
            let work = tempdir()?;
            let build = Build::prepare(work.path(), state.path(), "key")?;
            output(work.path())?;
            for (base, folders) in [
                (".next/standalone/node_modules", 40),
                (".next/static", 8),
                ("public", 8),
                (".next/cache", 12),
            ] {
                for n in 0..folders {
                    let dir = work.path().join(base).join(format!("module{n}"));
                    fs::create_dir_all(&dir)?;
                    for i in 0..100 {
                        fs::write(dir.join(format!("file{i}")), [b' '; 4096])?;
                    }
                }
            }
            let start = Instant::now();
            let out = build.publish(1)?;
            let published = Instant::now();
            work.close()?;
            let dropped = Instant::now();
            let again = tempdir()?;
            assert!(Build::prepare(again.path(), state.path(), "key")?.restored());
            let done = Instant::now();
            assert!(out.join("node_modules/module39/file99").is_file());
            assert!(again.path().join(".next/cache/module11/file99").is_file());
            eprintln!(
                "6800 x 4096 bytes, ms: publish {}, drop {}, restore {}, total {}",
                (published - start).as_millis(),
                (dropped - published).as_millis(),
                (done - dropped).as_millis(),
                (done - start).as_millis()
            );
        }
        Ok(())
    }
}
