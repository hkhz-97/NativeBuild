use crate::{state_dir, R};
use std::fs;
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
use std::path::{Path, PathBuf};

// Stage beside the destination so publication is atomic across snapshot locations.
pub fn publish(work: &Path, id: i64, cancelled: impl Fn() -> R<bool>) -> R<PathBuf> {
    let root = state_dir()?.join("builds");
    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(&root)?;
    let meta = root.symlink_metadata()?;
    if !meta.is_dir() || meta.permissions().mode() & 0o022 != 0 {
        return Err("Expected a trusted builds directory".into());
    }
    let dest = root.join(id.to_string());
    if dest.try_exists()? {
        return Err("Build output already exists".into());
    }
    let stage = tempfile::tempdir_in(&root)?;
    let mut dirs = vec![(work.join("dist"), stage.path().to_path_buf())];
    let mut files = 0;
    while let Some((src, dst)) = dirs.pop() {
        if !src.symlink_metadata().is_ok_and(|m| m.is_dir()) {
            return Err("Expected a dist directory after build".into());
        }
        for item in fs::read_dir(src)? {
            let item = item?;
            let to = dst.join(item.file_name());
            let kind = item.file_type()?;
            if kind.is_dir() {
                fs::create_dir(&to)?;
                dirs.push((item.path(), to));
            } else if kind.is_file() {
                fs::copy(item.path(), to)?;
                files += 1;
            } else {
                return Err("Build outputs must be regular files or directories".into());
            }
        }
        if cancelled()? {
            return Err("Build export cancelled".into());
        }
    }
    if files == 0 {
        return Err("Empty build output".into());
    }
    fs::rename(stage.path(), &dest)?;
    Ok(dest)
}
