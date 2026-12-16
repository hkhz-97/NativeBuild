//! Hash the scanned tree in a deterministic order, independently of mtimes.
//! No path mentioned in a script, Dockerfile or Compose file is opened.
use crate::{workspace, R};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashSet};
use std::fs::{self, File};
use std::io::Read;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;

#[derive(Default)]
pub(super) struct Files {
    pub text: BTreeMap<String, String>,
    pub count: usize,
    pub skipped: bool,
    hash: Sha256,
    seen: HashSet<String>,
    bytes: u64,
    text_bytes: usize,
}

impl Files {
    pub fn scan(root: &Path) -> R<Self> {
        if !root.symlink_metadata()?.is_dir() {
            return Err("Expected a project directory without a symlink".into());
        }
        let root = root.canonicalize()?;
        let mut files = Self::default();
        files.hash.update(b"nativebuild-container-inventory-v1\0");
        files.hash.update(workspace::project_id(&root)?);
        files.walk(&root, "", 0, false)?;
        Ok(files)
    }
    pub fn fingerprint(self) -> String {
        format!("{:x}", self.hash.finalize())
    }

    fn walk(&mut self, root: &Path, dir: &str, depth: u8, recipes_only: bool) -> R<()> {
        if depth > 64 {
            return Err("Container inventory exceeds 64 directory levels".into());
        }
        let mut names = Vec::new();
        for entry in fs::read_dir(root.join(dir))? {
            let name = entry?
                .file_name()
                .into_string()
                .map_err(|_| "Expected UTF-8 filenames")?;
            let lower = name.to_ascii_lowercase();
            // Generated roots often hold a real Dockerfile or Compose file.
            // Inspect those direct recipes without following caches or client settings.
            if (recipes_only && !super::recipe(&lower) && !lower.ends_with(".dockerignore"))
                || (workspace::excluded(&name) && !recipe_directory(&lower))
                || matches!(
                    lower.as_str(),
                    "pgdata"
                        | ".pgpass"
                        | ".envrc"
                        | ".password"
                        | "token"
                        | "tokens"
                        | ".token"
                        | "service-account.json"
                        | ".idea"
                        | ".vscode"
                        | ".history"
                )
            {
                self.skipped = true;
                continue;
            }
            let rel = if dir.is_empty() {
                name
            } else {
                format!("{dir}/{name}")
            };
            if rel.len() > 4096
                || rel.contains(char::is_control)
                || rel.contains(['\\', '$', '{', '}'])
                || !self.seen.insert(rel.to_lowercase())
            {
                return Err("Invalid or ambiguous container inventory path".into());
            }
            if self.seen.len() > 100_000 {
                return Err("Container inventory exceeds 100,000 entries".into());
            }
            names.push(rel);
        }
        names.sort_unstable();
        for rel in names {
            let path = root.join(&rel);
            let meta = path.symlink_metadata()?;
            let restricted = recipe_directory(
                &path
                    .file_name()
                    .unwrap()
                    .to_string_lossy()
                    .to_ascii_lowercase(),
            );
            if restricted && !meta.is_dir() {
                if meta.is_symlink() {
                    return Err("Container inventory rejects linked directories".into());
                }
                self.skipped = true;
                continue;
            }
            self.hash.update((rel.len() as u64).to_le_bytes());
            self.hash.update(&rel);
            self.hash.update(meta.mode().to_le_bytes());
            if meta.is_dir() {
                if recipes_only {
                    self.skipped = true;
                    continue;
                }
                self.walk(root, &rel, depth + 1, restricted)?;
                continue;
            }
            if !meta.is_file() || meta.nlink() != 1 {
                return Err("Container inventory rejects links and special files".into());
            }
            if meta.len() > 512 * 1024 * 1024 - self.bytes {
                return Err("Container inventory exceeds 512 MiB".into());
            }
            #[cfg(target_os = "macos")]
            let flags = nix::libc::O_NOFOLLOW_ANY;
            #[cfg(not(target_os = "macos"))]
            let flags = nix::libc::O_NOFOLLOW;
            let file = File::options()
                .read(true)
                .custom_flags(flags | nix::libc::O_NONBLOCK)
                .open(path)?;
            let opened = file.metadata()?;
            if (opened.dev(), opened.ino(), opened.nlink()) != (meta.dev(), meta.ino(), 1) {
                return Err("Input changed during container inspection".into());
            }
            self.hash.update(meta.len().to_le_bytes());
            self.bytes += meta.len();
            self.count += 1;
            let mut reader = file.take(meta.len() + 1);
            if meta.len() > 4 * 1024 * 1024 {
                self.skipped = true;
                if std::io::copy(&mut reader, &mut self.hash)? != meta.len() {
                    return Err("Input size changed during inspection".into());
                }
                continue;
            }
            let mut bytes = Vec::with_capacity(meta.len() as usize);
            if reader.read_to_end(&mut bytes)? as u64 != meta.len() {
                return Err("Input size changed during inspection".into());
            }
            self.hash.update(&bytes);
            if let Ok(text) = String::from_utf8(bytes) {
                self.text_bytes += text.len();
                if self.text_bytes > 128 * 1024 * 1024 {
                    return Err("Container inventory exceeds 128 MiB of text".into());
                }
                self.text.insert(rel, text);
            } else {
                self.skipped = true;
            }
        }
        Ok(())
    }
}

fn recipe_directory(name: &str) -> bool {
    matches!(name, "build" | "target" | "out" | "dist" | ".docker")
}
