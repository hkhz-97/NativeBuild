//! Only compiler state crosses snapshots. tsc still validates every source edit.
use crate::core::trace::{self, Phase};
use crate::R;
use sha2::{Digest, Sha256};
use std::env::consts::{ARCH, OS};
use std::fs::{self, DirBuilder, File};
use std::io::{self, ErrorKind};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use tempfile::NamedTempFile;

pub(crate) const INFO: &str = ".nativebuild.tsbuildinfo";
pub(crate) const VERIFY_INFO: &str = ".next/cache/.tsbuildinfo";

pub struct Cache {
    local: PathBuf,
    saved: PathBuf,
}

fn regular(path: &Path) -> R<Option<File>> {
    match path.symlink_metadata() {
        Err(err) if err.kind() == ErrorKind::NotFound => Ok(None),
        Err(err) => Err(err.into()),
        Ok(meta) if meta.is_file() => Ok(Some(
            File::options()
                .read(true)
                .custom_flags(nix::libc::O_NOFOLLOW)
                .open(path)?,
        )),
        _ => Err(format!("Expected a regular file: {}", path.display()).into()),
    }
}

fn build_info(path: &Path) -> R<Option<File>> {
    let file = regular(path)?;
    if let Some(input) = &file {
        if input.metadata()?.nlink() != 1 {
            return Err("Unexpected hard link to compiler state".into());
        }
    }
    Ok(file)
}

fn directory(path: &Path) -> R<()> {
    DirBuilder::new().recursive(true).mode(0o700).create(path)?;
    let meta = path.symlink_metadata()?;
    if !meta.is_dir() || meta.mode() & 0o022 != 0 {
        return Err("Expected a trusted cache directory".into());
    }
    Ok(())
}

struct ToolStamp {
    path_hash: [u8; 32],
    meta: fs::Metadata,
}

impl ToolStamp {
    fn read(path: &Path) -> R<Self> {
        let path = path.canonicalize()?;
        Ok(Self {
            path_hash: Sha256::digest(path.as_os_str().as_encoded_bytes()).into(),
            meta: path.metadata()?,
        })
    }

    fn update(&self, hash: &mut Sha256) {
        let meta = &self.meta;
        hash.update(self.path_hash);
        hash.update(meta.dev().to_le_bytes());
        hash.update(meta.ino().to_le_bytes());
        hash.update(meta.len().to_le_bytes());
        hash.update(meta.mtime().to_le_bytes());
        hash.update(meta.mtime_nsec().to_le_bytes());
        hash.update(meta.ctime().to_le_bytes());
        hash.update(meta.ctime_nsec().to_le_bytes());
    }
}

pub(crate) fn tool_identity(tools: &[&Path]) -> R<String> {
    let mut hash = Sha256::new();
    for tool in tools {
        ToolStamp::read(tool)?.update(&mut hash);
    }
    Ok(format!("{:x}", hash.finalize()))
}

// Share filesystem reads only while constructing one set of application plans.
// Approval still hashes the entire ordered list, including repeated tools.
#[derive(Default)]
pub(crate) struct PlanTools(std::collections::BTreeMap<PathBuf, ToolStamp>);

impl PlanTools {
    pub fn identity(&mut self, tools: &[PathBuf]) -> R<String> {
        let mut hash = Sha256::new();
        for path in tools {
            if let Some(stamp) = self.0.get(path) {
                stamp.update(&mut hash);
            } else {
                let stamp = ToolStamp::read(path)?;
                stamp.update(&mut hash);
                self.0.insert(path.clone(), stamp);
            }
        }
        Ok(format!("{:x}", hash.finalize()))
    }
}

pub(crate) fn key(project: &str, work: &Path, node: &Path, compiler: &Path) -> R<String> {
    let mut hash = Sha256::new();
    hash.update(format!("typecheck-v1/{OS}/{ARCH}/{project}\0"));
    hash.update(tool_identity(&[node, compiler])?);
    // A package update may leave the small bin/tsc launcher unchanged.
    if let Some(dir) = compiler.canonicalize()?.parent().and_then(Path::parent) {
        if let Some(mut manifest) = regular(&dir.join("package.json"))? {
            hash.update(manifest.metadata()?.len().to_le_bytes());
            io::copy(&mut manifest, &mut hash)?;
        }
    }

    // A tsconfig can extend a JSON file with any name in a subdirectory.
    // Include all such files in the snapshot instead of parsing a subset of JSONC.
    let mut names = vec![];
    let mut dirs = vec![work.to_owned()];
    while let Some(dir) = dirs.pop() {
        for entry in fs::read_dir(dir)? {
            let entry = entry?;
            if entry.file_type()?.is_dir() {
                dirs.push(entry.path());
                continue;
            }
            let name = entry.file_name().to_string_lossy().to_ascii_lowercase();
            if name.ends_with(".json")
                || name.ends_with(".jsonc")
                || name.starts_with("next.config.")
                || matches!(
                    name.as_str(),
                    "pnpm-lock.yaml"
                        | "yarn.lock"
                        | "bun.lock"
                        | "bun.lockb"
                        | ".node-version"
                        | ".nvmrc"
                )
            {
                names.push(entry.path().strip_prefix(work)?.to_owned());
            }
        }
    }
    names.sort_unstable();
    for name in names {
        let mut file = regular(&work.join(&name))?.ok_or("Missing typecheck input")?;
        hash.update(Sha256::digest(name.as_os_str().as_encoded_bytes()));
        hash.update(file.metadata()?.len().to_le_bytes());
        io::copy(&mut file, &mut hash)?;
    }
    Ok(format!("{:x}", hash.finalize()))
}

impl Cache {
    pub fn prepare(
        state: &Path,
        project_id: &str,
        work: &Path,
        node: &Path,
        compiler: &Path,
    ) -> R<Self> {
        let local = work.canonicalize()?.join(INFO);
        if !work.symlink_metadata()?.is_dir() || regular(&local)?.is_some() {
            return Err("Expected a fresh typecheck workspace".into());
        }
        let id = key(project_id, work, node, compiler)?;
        Self::restore(state, &id, local)
    }

    // TypeScript resolves paths relative to its build info file. Keep verify
    // at Next's depth, with a separate namespace from the old root-level cache.
    pub fn restore_for_verify(state: &Path, id: &str, work: &Path) -> R<Self> {
        if !work.symlink_metadata()?.is_dir() {
            return Err("Expected a private Next workspace".into());
        }
        directory(&work.join(".next"))?;
        let local = work.canonicalize()?.join(VERIFY_INFO);
        directory(local.parent().unwrap())?;
        if build_info(&local)?.is_some() {
            fs::remove_file(&local)?;
        }
        Self::restore(state, &format!("{id}.next-v1"), local)
    }

    fn restore(state: &Path, id: &str, local: PathBuf) -> R<Self> {
        directory(state)?;
        let dir = state.join("incremental");
        directory(&dir)?;
        let saved = dir.join(format!("{id}.tsbuildinfo"));
        if let Some(mut previous) = build_info(&saved)? {
            io::copy(&mut previous, &mut File::create_new(&local)?)?;
        }
        Ok(Self { local, saved })
    }

    pub fn restored(&self) -> bool {
        self.local.exists()
    }

    pub(crate) fn compiler_bytecode(&self) -> R<PathBuf> {
        let owner = unsafe { nix::libc::geteuid() };
        let trusted = |meta: &fs::Metadata| meta.uid() == owner && meta.mode() & 0o022 == 0;
        let parent = self.saved.parent().unwrap();
        for path in [parent.parent().unwrap(), parent] {
            let meta = path.symlink_metadata()?;
            if !meta.is_dir() || !trusted(&meta) {
                return Err("Expected a trusted compiler state directory".into());
            }
        }

        let root = self.saved.with_extension("node");
        directory(&root)?;
        let meta = root.symlink_metadata()?;
        if meta.uid() != owner || meta.mode() & 0o077 != 0 {
            return Err("Expected a private compiler bytecode directory".into());
        }
        let mut dirs = vec![root.clone()];
        while let Some(dir) = dirs.pop() {
            for entry in fs::read_dir(dir)? {
                let entry = entry?;
                let meta = entry.metadata()?;
                if !trusted(&meta) || !(meta.is_dir() || meta.is_file() && meta.nlink() == 1) {
                    return Err("Untrusted entry in compiler bytecode cache".into());
                }
                if meta.is_dir() {
                    dirs.push(entry.path());
                }
            }
        }
        Ok(root)
    }

    pub fn publish(&self) -> R<()> {
        self.publish_checked(|| Ok(true)).map(drop)
    }

    pub fn publish_checked(&self, ready: impl FnOnce() -> R<bool>) -> R<bool> {
        let _publish = trace::enter(Phase::Publish);
        if self.local.canonicalize()? != self.local {
            return Err("Workspace changed during typecheck".into());
        }
        let mut input = build_info(&self.local)?.ok_or("TypeScript did not write build info")?;
        let dir = self.saved.parent().unwrap();
        directory(dir.parent().unwrap())?;
        directory(dir)?;
        build_info(&self.saved)?;
        let mut temp = NamedTempFile::new_in(dir)?;
        io::copy(&mut input, &mut temp)?;
        if !ready()? {
            return Ok(false);
        }
        temp.persist(&self.saved)?;
        Ok(true)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use tempfile::tempdir;

    #[test]
    fn application_plans_keep_tool_order_and_recheck_replacements() -> R<()> {
        let root = tempdir()?;
        let node = root.path().join("node");
        let next = root.path().join("next");
        fs::write(&node, "node")?;
        fs::write(&next, "one")?;
        let mut plans = PlanTools::default();
        let build = [node.clone(), next.clone()];
        let verify = [node.clone(), next.clone(), next.clone()];
        assert_eq!(plans.identity(&build)?, tool_identity(&[&node, &next])?);
        let approved = plans.identity(&verify)?;
        assert_eq!(approved, tool_identity(&[&node, &next, &next])?);
        assert_ne!(approved, plans.identity(&build)?);
        assert_ne!(
            approved,
            plans.identity(&[next.clone(), node.clone(), next.clone()])?
        );

        let replacement = root.path().join("replacement");
        fs::write(&replacement, "two")?;
        fs::rename(replacement, &next)?;
        let current = tool_identity(&[&node, &next, &next])?;
        assert_ne!(current, approved);
        assert_eq!(PlanTools::default().identity(&verify)?, current);
        Ok(())
    }

    #[test]
    fn copies_are_private_and_publication_replaces_atomically() -> R<()> {
        let state = tempdir()?;
        let tool = std::env::current_exe()?;
        let prepare =
            |work: &Path, project| Cache::prepare(state.path(), project, work, &tool, &tool);
        let a = tempdir()?;
        let first = prepare(a.path(), "a")?;
        assert!(!first.local.exists());
        fs::write(&first.local, "initial")?;
        first.publish()?;
        let b = tempdir()?;
        fs::write(b.path().join("changed.ts"), "new source")?;
        let second = prepare(b.path(), "a")?;
        assert_eq!(fs::read_to_string(&second.local)?, "initial");
        fs::write(&second.local, "later")?;
        assert_eq!(fs::read_to_string(&first.saved)?, "initial");
        assert!(!second.publish_checked(|| Ok(false))?);
        assert!(second
            .publish_checked(|| Err("Stale snapshot".into()))
            .is_err());
        assert_eq!(fs::read_to_string(&first.saved)?, "initial");
        let old = File::open(&first.saved)?;
        second.publish()?;
        assert_eq!(io::read_to_string(old)?, "initial");
        assert_eq!(fs::read_to_string(&first.saved)?, "later");
        assert_eq!(fs::read_to_string(&first.local)?, "initial");
        let other = tempdir()?;
        assert!(!prepare(other.path(), "b")?.local.exists());
        Ok(())
    }

    #[test]
    fn compiler_bytecode_is_private_and_keyed_like_build_info() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let tool = std::env::current_exe()?;
        let prepare = |project| Cache::prepare(state.path(), project, work.path(), &tool, &tool);
        let first = prepare("a")?;
        let root = first.compiler_bytecode()?;
        assert_eq!(root.symlink_metadata()?.mode() & 0o077, 0);
        let version = root.join("version");
        fs::create_dir(&version)?;
        fs::write(version.join("abcd"), "bytecode")?;
        fs::write(work.path().join("changed.ts"), "new source")?;
        assert_eq!(prepare("a")?.compiler_bytecode()?, root);
        assert_ne!(prepare("b")?.compiler_bytecode()?, root);
        fs::write(work.path().join("tsconfig.json"), "{}")?;
        assert_ne!(prepare("a")?.compiler_bytecode()?, root);
        assert!(!first.saved.exists());
        Ok(())
    }

    #[test]
    fn compiler_bytecode_rechecks_ancestors_and_refuses_unsafe_entries() -> R<()> {
        use std::os::unix::fs::PermissionsExt;

        let state = tempdir()?;
        let outside = tempdir()?;
        let work = tempdir()?;
        let tool = std::env::current_exe()?;
        let cache = Cache::prepare(state.path(), "a", work.path(), &tool, &tool)?;
        let root = cache.compiler_bytecode()?;
        let version = root.join("version");
        fs::create_dir(&version)?;
        let file = version.join("abcd");
        let external = outside.path().join("file");
        fs::write(&external, "external")?;
        fs::hard_link(&external, &file)?;
        assert!(cache.compiler_bytecode().is_err());
        fs::remove_file(&file)?;
        fs::write(&file, "bytecode")?;
        fs::set_permissions(&file, fs::Permissions::from_mode(0o666))?;
        assert!(cache.compiler_bytecode().is_err());
        fs::remove_file(&file)?;
        for path in [&version, &root, root.parent().unwrap()] {
            fs::remove_dir(path)?;
            symlink(outside.path(), path)?;
            assert!(cache.compiler_bytecode().is_err());
            fs::remove_file(path)?;
        }
        assert_eq!(fs::read_dir(outside.path())?.count(), 1);
        Ok(())
    }

    #[test]
    fn config_lock_manifest_and_tool_changes_invalidate_cache() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let node = state.path().join("node");
        fs::write(&node, "v1")?;
        let current = || key("a", work.path(), &node, &node);
        let mut previous = current()?;
        fs::create_dir(work.path().join("config"))?;
        for name in [
            "tsconfig.json",
            "config/base.json",
            "package.json",
            "package-lock.json",
        ] {
            for contents in ["first", "other"] {
                fs::write(work.path().join(name), contents)?;
                let updated = current()?;
                assert_ne!(previous, updated);
                previous = updated;
            }
        }
        fs::write(&node, "version two")?;
        assert_ne!(previous, current()?);
        Ok(())
    }

    #[test]
    fn verification_discards_prior_build_info_and_ignores_legacy_cache() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let tool = std::env::current_exe()?;
        let id = key("verify", work.path(), &tool, &tool)?;
        let old = Cache::prepare(state.path(), "verify", work.path(), &tool, &tool)?;
        fs::write(&old.local, "root state")?;
        old.publish()?;
        fs::create_dir_all(work.path().join(".next/cache"))?;
        fs::write(work.path().join(VERIFY_INFO), "from build")?;
        let restore = || Cache::restore_for_verify(state.path(), &id, work.path());
        let verify = restore()?;
        assert!(!verify.restored());
        fs::write(&verify.local, "tsc")?;
        verify.publish()?;
        fs::write(&verify.local, "from tests")?;
        assert_eq!(fs::read(restore()?.local)?, b"tsc");
        assert_eq!(fs::read(&old.saved)?, b"root state");
        Ok(())
    }

    #[test]
    fn verification_rejects_replaced_directories_and_linked_compiler_state() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let outside = tempdir()?;
        let next = work.path().join(".next");
        fs::create_dir(&next)?;
        let restore = || Cache::restore_for_verify(state.path(), "key", work.path());
        let cache = restore()?;
        let external = outside.path().join("file");
        fs::write(&external, "external")?;
        for hard in [true, false] {
            if hard {
                fs::hard_link(&external, &cache.local)?;
            } else {
                symlink(&external, &cache.local)?;
            }
            assert!(restore().is_err());
            assert!(cache.publish().is_err());
            fs::remove_file(&cache.local)?;
        }
        fs::remove_dir(next.join("cache"))?;
        fs::write(outside.path().join(".tsbuildinfo"), "external")?;
        symlink(outside.path(), next.join("cache"))?;
        assert!(restore().is_err());
        assert!(cache.publish().is_err());
        fs::remove_file(next.join("cache"))?;
        fs::remove_dir(&next)?;
        symlink(outside.path(), &next)?;
        assert!(restore().is_err());
        assert!(!outside.path().join("cache").exists());
        assert_eq!(fs::read(external)?, b"external");
        assert!(!cache.saved.exists());
        Ok(())
    }

    #[test]
    fn refuses_links_to_external_files() -> R<()> {
        let state = tempdir()?;
        let work = tempdir()?;
        let tool = std::env::current_exe()?;
        let prepare = || Cache::prepare(state.path(), "a", work.path(), &tool, &tool);
        let cache = prepare()?;
        symlink(&tool, &cache.saved)?;
        assert!(prepare().is_err());
        symlink(&tool, &cache.local)?;
        assert!(cache.publish().is_err());
        Ok(())
    }
}
