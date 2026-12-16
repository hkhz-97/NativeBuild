//! Local build contexts. Apply private-data exclusions before project ignore rules.
//! See moby/patternmatcher, MatchesOrParentMatches and ignorefile.ReadAll.
use crate::R;
use regex::{RegexSet, RegexSetBuilder};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashSet};
use std::fs::{self, File, Metadata, Permissions};
use std::io::{ErrorKind, Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt, PermissionsExt};
use std::path::Path;

const MAX_BYTES: u64 = 512 * 1024 * 1024;
const MAX_ENTRIES: usize = 100_000;
const MAX_IGNORE: u64 = 64 * 1024;

#[derive(Debug, PartialEq, Eq)]
pub struct Context {
    pub files: Vec<String>,
    pub bytes: u64,
    pub digest: String,
}

struct Rules {
    patterns: RegexSet,
    include: Vec<bool>,
}

impl Rules {
    fn parse(text: &str) -> R<Self> {
        let mut patterns = Vec::new();
        let mut include = Vec::new();
        for (i, line) in text.trim_start_matches('\u{feff}').lines().enumerate() {
            if line.starts_with('#') || line.trim().is_empty() {
                continue;
            }
            let line = line.trim();
            let reinclude = line.starts_with('!');
            let rule = line.strip_prefix('!').unwrap_or(line).trim();
            if rule.is_empty() || rule.len() > 4096 || rule.contains(char::is_control) {
                return Err(format!("Invalid ignore rule on line {}", i + 1).into());
            }
            let mut pieces = vec![];
            for part in rule.split('/') {
                match part {
                    "" | "." => (),
                    ".." if pieces.pop().is_none() => {
                        return Err("Ignore rule escapes context".into())
                    }
                    ".." => (),
                    _ => pieces.push(part),
                }
            }
            if pieces.is_empty() {
                continue;
            }
            if patterns.len() >= 512 {
                return Err("Too many Docker ignore rules".into());
            }
            patterns.push(glob(&pieces.join("/"))?);
            include.push(reinclude);
        }
        let patterns = RegexSetBuilder::new(patterns)
            .size_limit(8 * 1024 * 1024)
            .build()?;
        Ok(Self { patterns, include })
    }

    fn keep(&self, name: &str) -> bool {
        self.patterns
            .matches(name)
            .iter()
            .next_back()
            .is_none_or(|i| self.include[i])
    }
}

// Anchor at the context root. Matching any ancestor applies a rule to the entire subtree.
fn glob(pattern: &str) -> R<String> {
    let mut out = String::from("^");
    let mut chars = pattern.chars().peekable();
    while let Some(c) = chars.next() {
        match c {
            '*' if chars.next_if_eq(&'*').is_some() => {
                let slash = chars.next_if_eq(&'/').is_some();
                let suffix = !slash && out == "^" && !pattern[2..].contains(['*', '?', '[', '\\']);
                out.push_str(if chars.peek().is_none() || suffix {
                    ".*"
                } else {
                    "(?:.*/)?"
                });
            }
            '*' => out.push_str("[^/]*"),
            '?' => out.push_str("[^/]"),
            '[' => {
                let mut class = String::new();
                loop {
                    match chars.next() {
                        Some(']') => break,
                        Some(c) => class.push(c),
                        None => return Err("Unclosed Docker ignore character class".into()),
                    }
                }
                if class.is_empty()
                    || class.contains(['[', '\\', '/', '&', '~'])
                    || class.contains("--")
                    || class.starts_with('-')
                    || class.ends_with('-')
                {
                    return Err("Invalid or unsupported Docker ignore character class".into());
                }
                out.push('[');
                out.push_str(&class);
                out.push(']');
            }
            '\\' => {
                let escaped = chars
                    .next()
                    .ok_or("Incomplete escape in Docker ignore rule")?;
                if !matches!(escaped, '!' | '#' | '*' | '?' | '[' | ']' | '\\' | '.') {
                    return Err("Unsupported Docker ignore escape".into());
                }
                out.push_str(&regex::escape(&escaped.to_string()));
            }
            literal => out.push_str(&regex::escape(&literal.to_string())),
        }
    }
    out.push_str("(?:/.*)?$");
    Ok(out)
}

fn private(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    crate::workspace::excluded(name)
        || matches!(
            lower.as_str(),
            "testdata"
                | "test-data"
                | "test_data"
                | "__snapshots__"
                | "screenshots"
                | "snapshots"
                | "artifacts"
                | "generated"
                | ".history"
                | "pgdata"
                | ".pgpass"
                | ".envrc"
                | ".gitconfig"
                | ".idea"
                | ".vscode"
                | ".password"
                | "token"
                | "tokens"
                | ".token"
                | "service-account.json"
        )
        || [
            "secret.",
            "token.",
            "tokens.",
            "testdata.",
            "test-data.",
            "test_data.",
            "id_rsa.",
            "id_ed25519.",
        ]
        .iter()
        .any(|prefix| lower.starts_with(prefix))
        || [
            ".credentials",
            ".dump",
            ".bak",
            ".kdbx",
            ".keystore",
            ".snap",
            ".log.gz",
        ]
        .iter()
        .any(|suffix| lower.ends_with(suffix))
}

fn open(path: &Path) -> R<File> {
    #[cfg(target_os = "macos")]
    let flags = nix::libc::O_NOFOLLOW_ANY;
    #[cfg(not(target_os = "macos"))]
    let flags = nix::libc::O_NOFOLLOW;
    let file = File::options()
        .read(true)
        .custom_flags(flags | nix::libc::O_NONBLOCK)
        .open(path)?;
    let meta = file.metadata()?;
    if !meta.is_file() || meta.nlink() != 1 {
        return Err("Expected a regular file without links".into());
    }
    Ok(file)
}

fn ignore(root: &Path) -> R<(&'static str, String)> {
    for name in ["Dockerfile.dockerignore", ".dockerignore"] {
        let path = root.join(name);
        match path.symlink_metadata() {
            Err(e) if e.kind() == ErrorKind::NotFound => continue,
            Ok(meta) if meta.is_file() && meta.len() <= MAX_IGNORE => (),
            _ => return Err(format!("Expected regular {name} up to 64 KiB").into()),
        }
        let mut text = String::new();
        open(&path)?
            .take(MAX_IGNORE + 1)
            .read_to_string(&mut text)?;
        if text.len() as u64 > MAX_IGNORE {
            return Err("Docker ignore file grew during scan".into());
        }
        return Ok((name, text));
    }
    Ok(("", String::new()))
}

struct Inventory {
    rules: Rules,
    active: &'static str,
    entries: BTreeMap<String, Metadata>,
    seen: HashSet<String>,
}

impl Inventory {
    fn walk(&mut self, root: &Path, relative: &str, depth: usize) -> R<()> {
        if depth > 64 {
            return Err("Context exceeds 64 directory levels".into());
        }
        for item in fs::read_dir(root.join(relative))? {
            let item = item?;
            let part = item
                .file_name()
                .into_string()
                .map_err(|_| "Expected UTF-8 context names")?;
            if private(&part) {
                continue;
            }
            let name = if relative.is_empty() {
                part
            } else {
                format!("{relative}/{part}")
            };
            if name.contains(char::is_control) || name.contains('\\') || name.len() > 4096 {
                return Err("Unsupported build context path".into());
            }
            if !self.seen.insert(name.to_lowercase()) {
                return Err(format!("Case collision in context: {name}").into());
            }
            if self.seen.len() > MAX_ENTRIES {
                return Err("Build context exceeds 100,000 entries".into());
            }
            let meta = item.metadata()?;
            let required = name == "Dockerfile" || name == self.active;
            if !meta.is_file() && (!meta.is_dir() || required)
                || meta.is_file() && meta.nlink() != 1
            {
                return Err(
                    format!("Unsupported link or special file in build context: {name}").into(),
                );
            }
            let before = self.entries.len();
            if meta.is_dir() {
                // A later !rule can bring back children of an ignored directory.
                self.walk(root, &name, depth + 1)?;
            }
            if required || self.rules.keep(&name) || self.entries.len() > before {
                self.entries.insert(name, meta);
            }
        }
        Ok(())
    }
}

pub fn scan(root: &Path) -> R<Context> {
    capture(root, None)
}

fn capture(root: &Path, dest: Option<&Path>) -> R<Context> {
    if !root.symlink_metadata()?.is_dir() {
        return Err("Expected a build context directory".into());
    }
    let root = root.canonicalize()?;
    let (active, text) = ignore(&root)?;
    let mut inventory = Inventory {
        rules: Rules::parse(&text)?,
        active,
        entries: BTreeMap::new(),
        seen: HashSet::new(),
    };
    inventory.walk(&root, "", 0)?;
    if !inventory.entries.contains_key("Dockerfile")
        || !active.is_empty() && !inventory.entries.contains_key(active)
    {
        return Err("Expected Dockerfile and active ignore file at the context root".into());
    }
    let mut hash = Sha256::new();
    let mut bytes = 0;
    let mut files = vec![];
    let mut directories = vec![];
    let mut buf = vec![0; 65536];
    for (name, meta) in inventory.entries {
        let mode = meta.mode() & 0o777;
        hash.update((name.len() as u64).to_le_bytes());
        hash.update(name.as_bytes());
        hash.update(mode.to_le_bytes());
        hash.update([u8::from(meta.is_dir())]);
        let target = dest.map(|d| d.join(&name));
        if meta.is_dir() {
            if let Some(dir) = target {
                fs::create_dir(&dir)?;
                directories.push((dir, mode, meta.modified()?));
            }
            continue;
        }
        if meta.len() > MAX_BYTES - bytes {
            return Err("Build context exceeds 512 MiB".into());
        }
        let mut source = open(&root.join(&name))?;
        let opened = source.metadata()?;
        if (opened.dev(), opened.ino()) != (meta.dev(), meta.ino()) {
            return Err("Input changed during context scan".into());
        }
        if name == active && meta.len() != text.len() as u64 {
            return Err("Ignore file changed during context scan".into());
        }
        let mut output = target.map(File::create_new).transpose()?;
        let mut left = meta.len() as usize;
        hash.update(meta.len().to_le_bytes());
        while left > 0 {
            let n = left.min(buf.len());
            source.read_exact(&mut buf[..n])?;
            if name == active && text.as_bytes() != &buf[..n] {
                return Err("Ignore rules changed during scan".into());
            }
            hash.update(&buf[..n]);
            if let Some(out) = &mut output {
                out.write_all(&buf[..n])?;
            }
            left -= n;
        }
        if source.read(&mut buf[..1])? != 0 {
            return Err("Input grew during context scan".into());
        }
        if let Some(out) = output {
            // Preserve source timestamps so the worker can skip unchanged files on warm builds.
            out.set_modified(meta.modified()?)?;
            out.set_permissions(Permissions::from_mode(mode))?;
        }
        bytes += meta.len();
        files.push(name);
    }
    for (dir, mode, modified) in directories.into_iter().rev() {
        File::open(&dir)?.set_modified(modified)?;
        fs::set_permissions(dir, Permissions::from_mode(mode))?;
    }
    Ok(Context {
        files,
        bytes,
        digest: format!("{:x}", hash.finalize()),
    })
}

impl Context {
    pub fn stage(&self, root: &Path, dest: &Path) -> R<()> {
        let parent = dest.parent().ok_or("Expected a staging path")?;
        let parent = if parent.as_os_str().is_empty() {
            Path::new(".")
        } else {
            parent
        };
        let parent = parent.canonicalize()?;
        if parent.starts_with(root.canonicalize()?) {
            return Err("Stage the build outside its source tree".into());
        }
        match dest.symlink_metadata() {
            Err(e) if e.kind() == ErrorKind::NotFound => (),
            Ok(meta) if meta.is_dir() && fs::read_dir(dest)?.next().is_none() => (),
            _ => return Err("Expected an empty staging directory".into()),
        }
        let temp = tempfile::tempdir_in(parent)?;
        if capture(root, Some(temp.path()))? != *self {
            return Err("Context changed since planning. Inspect again.".into());
        }
        fs::rename(temp.path(), dest)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use tempfile::{tempdir, TempDir};

    fn fixture() -> R<TempDir> {
        let root = tempdir()?;
        fs::write(root.path().join("Dockerfile"), "FROM scratch\nCOPY . /\n")?;
        Ok(root)
    }

    #[test]
    fn parent_rules_and_reinclusion_are_ordered() -> R<()> {
        let rules = Rules::parse("\u{feff}# heading\n . \n ** \n! /web/./assets/ \nweb/**/bad?.txt\n!web/**/bad[0-2].txt\n")?;
        for path in ["web/assets/logo.svg", "web/assets/sub/bad1.txt"] {
            assert!(rules.keep(path), "{path}");
        }
        for path in [
            "index.html",
            "web/assets/bad3.txt",
            "web/assets/sub/bad9.txt",
        ] {
            assert!(!rules.keep(path), "{path}");
        }
        let root_only = Rules::parse("*.md\n**/temp\n**.js\n")?;
        assert!(root_only.keep("nested/readme.md"));
        for name in [
            "README.md",
            "temp/nested",
            "sub/temp",
            "a.js",
            "foo/main.js",
        ] {
            assert!(!root_only.keep(name), "{name}");
        }
        Ok(())
    }

    #[test]
    fn frontend_controls_survive_filters_and_specific_rules_win() -> R<()> {
        let root = fixture()?;
        let path = root.path();
        fs::create_dir(path.join("assets"))?;
        fs::write(path.join("assets/logo.svg"), "logo")?;
        fs::write(path.join("assets/other.svg"), "other")?;
        fs::write(path.join(".dockerignore"), "assets/*\n!assets/logo.svg\n")?;
        let initial = scan(path)?;
        assert_eq!(
            initial.files,
            [".dockerignore", "Dockerfile", "assets/logo.svg"]
        );
        fs::write(
            path.join("Dockerfile.dockerignore"),
            "**\n!assets/other.svg\n",
        )?;
        let plan = scan(path)?;
        assert_eq!(
            plan.files,
            ["Dockerfile", "Dockerfile.dockerignore", "assets/other.svg"]
        );
        let dest = tempdir()?;
        plan.stage(path, dest.path())?;
        assert_eq!(scan(dest.path())?, plan);
        for name in &plan.files {
            assert_eq!(
                path.join(name).metadata()?.modified()?,
                dest.path().join(name).metadata()?.modified()?
            );
        }
        assert!(dest.path().join("Dockerfile.dockerignore").is_file());
        assert!(!dest.path().join("assets/logo.svg").exists());
        Ok(())
    }

    #[test]
    fn private_and_generated_inputs_cannot_be_reincluded() -> R<()> {
        let root = fixture()?;
        let path = root.path();
        fs::write(path.join(".dockerignore"), "*\n!**\n")?;
        for name in [
            "package-lock.json",
            "src/fixture.ts",
            "migrations/001.sql",
            "smoke.mjs",
        ] {
            let f = path.join(name);
            fs::create_dir_all(f.parent().unwrap())?;
            fs::write(f, "keep")?;
        }
        let initial = scan(path)?;
        assert_eq!(initial.files.len(), 6);
        for name in [
            "sub/.ENV.local",
            "credentials.json",
            "user.key",
            ".ssh/key",
            ".npmrc",
            "testdata/items.sql",
            "db.sqlite-wal",
            ".next/cache/file",
            "node_modules/library/index.js",
            "screenshots/one.png",
            "out/report.html",
            "a.tsbuildinfo",
        ] {
            let f = path.join(name);
            fs::create_dir_all(f.parent().unwrap())?;
            fs::write(f, "excluded")?;
        }
        let after = scan(path)?;
        assert_eq!(initial.files, after.files);
        assert_eq!(initial.bytes, after.bytes);
        Ok(())
    }

    #[test]
    fn invalid_patterns_links_and_large_inputs_are_rejected() -> R<()> {
        for rule in ["!", "a[b", "a[]", "a[z-a]", "foo\\", "../outside"] {
            assert!(Rules::parse(rule).is_err(), "{rule}");
        }
        let root = fixture()?;
        let path = root.path();
        let other = path.join("link");
        symlink("Dockerfile", &other)?;
        assert!(scan(path).is_err());
        fs::remove_file(&other)?;
        fs::hard_link(path.join("Dockerfile"), &other)?;
        assert!(scan(path).is_err());
        fs::remove_file(&other)?;
        let socket = std::os::unix::net::UnixListener::bind(&other)?;
        assert!(scan(path).is_err());
        drop(socket);
        fs::remove_file(&other)?;
        File::create(&other)?.set_len(MAX_BYTES + 1)?;
        assert!(scan(path).is_err());
        Ok(())
    }

    #[test]
    fn staging_rechecks_content_and_modes_without_publishing_a_partial_copy() -> R<()> {
        let root = fixture()?;
        let path = root.path();
        let asset = path.join("program");
        fs::write(&asset, vec![1u8; 100_000])?;
        fs::set_permissions(&asset, Permissions::from_mode(0o755))?;
        let plan = scan(path)?;
        let temp = tempdir()?;
        let out = temp.path().join("stage");
        fs::set_permissions(&asset, Permissions::from_mode(0o644))?;
        assert!(plan.stage(path, &out).is_err());
        fs::set_permissions(&asset, Permissions::from_mode(0o755))?;
        fs::write(&asset, vec![2u8; 100_000])?;
        assert!(plan.stage(path, &out).is_err());
        assert!(!out.exists());
        fs::write(&asset, vec![1u8; 100_000])?;
        assert!(plan.stage(path, &path.join("nested")).is_err());
        plan.stage(path, &out)?;
        assert_eq!(scan(&out)?, plan);
        assert_eq!(out.join("program").metadata()?.mode() & 0o777, 0o755);
        assert!(plan.stage(path, &out).is_err());
        Ok(())
    }

    #[test]
    #[ignore = "explicit local benchmark with 10,000 files"]
    fn ten_thousand_files() -> R<()> {
        let root = fixture()?;
        fs::write(root.path().join(".dockerignore"), "**/*.tmp\n!files/**\n")?;
        let dir = root.path().join("files");
        fs::create_dir(&dir)?;
        for i in 0..10_000 {
            fs::write(dir.join(i.to_string()), [0u8; 128])?;
        }
        let mut times = Vec::new();
        for _ in 0..5 {
            let start = std::time::Instant::now();
            let plan = scan(root.path())?;
            times.push(start.elapsed().as_millis());
            assert_eq!(plan.files.len(), 10_002);
        }
        times.sort_unstable();
        eprintln!("10,000 files, scan ms {times:?} median {}", times[2]);
        assert!(times[2] < 2000);
        Ok(())
    }
}
