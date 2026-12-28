//! One directory with exactly the files this module wrote.
use super::sha;
use crate::R;
use std::collections::BTreeMap;
use std::fs;
use std::io::ErrorKind;
use std::path::{Path, PathBuf};

pub(super) type Files = BTreeMap<String, Vec<u8>>;
type Hashes = BTreeMap<String, String>;

#[derive(PartialEq)]
pub(super) enum State {
    Absent,
    /// Matches the known version with this index.
    Owned(usize),
}

impl State {
    pub fn label(&self) -> &'static str {
        match self {
            Self::Absent => "absent",
            Self::Owned(_) => "installed",
        }
    }
}

pub(super) fn hashes(files: &Files) -> Hashes {
    files
        .iter()
        .map(|(path, bytes)| (path.clone(), sha(bytes)))
        .collect()
}

fn read(root: &Path, dir: &Path, found: &mut Hashes) -> R<()> {
    for item in fs::read_dir(dir)? {
        let item = item?;
        let kind = item.file_type()?;
        let path = item.path();
        if kind.is_dir() {
            read(root, &path, found)?;
        } else if item.file_name() != ".DS_Store" {
            let hash = if kind.is_file() {
                sha(&fs::read(&path)?)
            } else {
                "special".into()
            };
            let name = path.strip_prefix(root)?.to_string_lossy().into_owned();
            found.insert(name, hash);
        }
    }
    Ok(())
}

/// Refuse a directory with any content that no recorded version explains.
pub(super) fn inspect<'a>(root: &Path, known: impl Iterator<Item = &'a Hashes>) -> R<State> {
    match fs::symlink_metadata(root) {
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(State::Absent),
        Err(error) => return Err(error.into()),
        Ok(meta) if !meta.is_dir() => {
            return Err(format!("{} is not a directory", root.display()).into())
        }
        Ok(_) => (),
    }
    let mut found = Hashes::new();
    read(root, root, &mut found)?;
    let known: Vec<_> = known.collect();
    if let Some(index) = known.iter().position(|files| **files == found) {
        return Ok(State::Owned(index));
    }
    let Some(files) = known.first() else {
        return Err(format!("{} exists and was not installed here", root.display()).into());
    };
    let edited: Vec<_> = found
        .iter()
        .filter(|(path, hash)| files.get(*path) != Some(hash))
        .map(|(path, _)| path.as_str())
        .chain(
            files
                .keys()
                .filter(|path| !found.contains_key(*path))
                .map(String::as_str),
        )
        .take(5)
        .collect();
    Err(format!(
        "{} has manual edits: {}. Move them away first",
        root.display(),
        edited.join(", ")
    )
    .into())
}

/// Replace the directory by renames, keeping the prior one until `finish`.
pub(super) struct Swap {
    root: PathBuf,
    prior: PathBuf,
}

impl Swap {
    pub fn start(root: &Path, files: Option<&Files>) -> R<Self> {
        let parent = root.parent().ok_or("Invalid installation directory")?;
        fs::create_dir_all(parent)?;
        let swap = Self {
            root: root.into(),
            prior: parent.join(".nativebuild-prior"),
        };
        clear(&swap.prior)?;
        let stage = parent.join(".nativebuild-stage");
        clear(&stage)?;
        if let Some(files) = files {
            for (path, bytes) in files {
                let path = stage.join(path);
                fs::create_dir_all(path.parent().ok_or("Invalid file path")?)?;
                fs::write(path, bytes)?;
            }
        }
        match fs::rename(root, &swap.prior) {
            Err(error) if error.kind() != ErrorKind::NotFound => return Err(error.into()),
            _ => (),
        }
        if files.is_some() {
            if let Err(error) = fs::rename(&stage, root) {
                swap.undo()?;
                return Err(error.into());
            }
        }
        Ok(swap)
    }

    pub fn undo(&self) -> R<()> {
        clear(&self.root)?;
        match fs::rename(&self.prior, &self.root) {
            Err(error) if error.kind() != ErrorKind::NotFound => Err(error.into()),
            _ => Ok(()),
        }
    }

    pub fn finish(self) -> R<()> {
        clear(&self.prior)
    }
}

fn clear(path: &Path) -> R<()> {
    match fs::remove_dir_all(path) {
        Err(error) if error.kind() != ErrorKind::NotFound => Err(error.into()),
        _ => Ok(()),
    }
}
