//! Read a complete application directory or fall back before recording any input.
use super::{included, sibling_order, Directory, Inputs, Kind, Metadata, DIRECTORY_BATCH};
use crate::core::directory::{read_records, record_name};
use nix::libc;
use std::ffi::OsStr;
use std::os::unix::ffi::OsStrExt;
use std::path::Path;

const COMMON: u32 = libc::ATTR_CMN_RETURNED_ATTRS
    | libc::ATTR_CMN_NAME
    | libc::ATTR_CMN_DEVID
    | libc::ATTR_CMN_OBJTYPE
    | libc::ATTR_CMN_MODTIME
    | libc::ATTR_CMN_CHGTIME
    | libc::ATTR_CMN_ACCESSMASK
    | libc::ATTR_CMN_FILEID;
const FILE: u32 = libc::ATTR_FILE_LINKCOUNT | libc::ATTR_FILE_DATALENGTH;

pub(super) fn read(dir: &Path, parent: &Path, limit: usize, inputs: Inputs) -> Option<Directory> {
    let limit = limit.min(DIRECTORY_BATCH);
    let mut paths = Vec::new();
    read_records(dir, COMMON, FILE, libc::O_NOFOLLOW_ANY, |bytes| {
        let (rest, name, mut meta) = entry(bytes)?;
        let selected = if inputs == Inputs::Retained {
            if meta.mode & 0o7000 != 0 {
                return None;
            }
            Some(true)
        } else {
            included(name, meta.kind, parent, inputs)
        };
        meta.mode &= 0o777;
        if let Some(shared) = selected {
            if paths.len() == limit {
                return None;
            }
            paths.push(((dir.join(name), shared), meta));
        }
        Some(rest)
    })?;
    paths.sort_unstable_by(|(a, _), (b, _)| sibling_order(a, b));
    if paths.windows(2).any(|pair| {
        let (first, _) = &pair[0].0;
        let (second, _) = &pair[1].0;
        first.as_os_str() == second.as_os_str()
    }) {
        return None;
    }
    let (paths, metadata) = paths
        .into_iter()
        .map(|(path, meta)| (path, Some(Ok(meta))))
        .unzip();
    Some(Directory {
        paths,
        metadata,
        nofollow: true,
    })
}

fn entry(bytes: &[u8]) -> Option<(&[u8], &OsStr, Metadata)> {
    // getattrlistbulk packs fields on four-byte boundaries, even 64-bit values.
    let words = bytes
        .as_chunks::<4>()
        .0
        .first_chunk::<10>()?
        .map(u32::from_ne_bytes);
    let [length, COMMON, 0, 0, attrs, 0, offset, size, dev, kind] = words else {
        return None;
    };
    let (entry, rest) = bytes.split_at_checked(length as usize)?;
    let word = |at: usize| Some(u32::from_ne_bytes(entry.get(at..at + 4)?.try_into().ok()?));
    let long = |at: usize| Some(u64::from_ne_bytes(entry.get(at..at + 8)?.try_into().ok()?));
    // The timestamps, access mask and file ID end at byte 84. Only files
    // have link count and data length. Name offsets are relative to byte 24.
    let (kind, len, minimum) = match (kind, attrs) {
        (1, FILE) if word(84)? == 1 => (Kind::File, long(88)?, 72),
        (2, 0) => (Kind::Directory, 0, 60),
        _ => return None,
    };
    let name = OsStr::from_bytes(record_name(entry, offset, size, minimum)?);
    if dev > i32::MAX as u32 || len > i64::MAX as u64 {
        return None;
    }
    let time = |at: usize| {
        let nanos = long(at + 8)?;
        if nanos >= 1_000_000_000 {
            return None;
        }
        Some((long(at)? as i64, nanos as i64))
    };
    Some((
        rest,
        name,
        Metadata {
            kind,
            mode: word(72)? & 0o7777,
            links: 1,
            dev: u64::from(dev),
            ino: long(76)?,
            len,
            mtime: time(40)?,
            ctime: time(56)?,
        },
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::os::unix::fs::{symlink, PermissionsExt};

    // Probe the filesystem's returned masks independently of the parser.
    // On a volume that supplies the fields, a silent fallback must fail the test.
    fn supplies_attributes(dir: &Path) -> bool {
        read_records(dir, COMMON, FILE, libc::O_NOFOLLOW_ANY, |bytes| {
            let [len, COMMON, 0, 0, attrs, 0, _, _, dev, kind] = bytes
                .as_chunks::<4>()
                .0
                .first_chunk::<10>()?
                .map(u32::from_ne_bytes)
            else {
                return None;
            };
            if dev > i32::MAX as u32 || !matches!((kind, attrs), (1, FILE) | (2, 0)) {
                return None;
            }
            bytes.get(len as usize..).filter(|_| len >= 40)
        })
        .is_some()
    }

    #[test]
    fn bulk_matches_stat_across_batches() -> crate::R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        let dir = root.join("src");
        fs::create_dir(&dir)?;
        for i in 0..576 {
            fs::write(dir.join(format!("part-{i:03}.ts")), [0u8; 513])?;
        }
        let parent = Path::new("src");
        let path = dir.join("part-001.ts");
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755))?;
        fs::create_dir(dir.join("nested"))?;
        fs::write(dir.join(".env"), "")?;
        if supplies_attributes(&dir) {
            let rows =
                read(&dir, parent, 577, Inputs::App).expect("bulk file and directory attributes");
            assert_eq!(rows.paths.len(), 577);
            assert_eq!(rows.metadata.len(), 577);
            for ((path, shared), meta) in rows.paths.into_iter().zip(rows.metadata) {
                assert!(shared);
                let meta = meta.unwrap()?;
                let actual = Metadata::from(path.symlink_metadata()?);
                if meta.kind == Kind::Directory {
                    assert_eq!((meta.kind, meta.mode), (actual.kind, actual.mode));
                } else {
                    assert_eq!(meta, actual, "{}", path.display());
                }
            }
        }
        assert_eq!(
            crate::workspace::entries(&dir, &root, Inputs::App, 577)?
                .paths
                .len(),
            577
        );
        assert!(read(&dir, parent, 576, Inputs::App).is_none());
        let alias = dir.join("part-576.ts");
        fs::hard_link(&path, &alias)?;
        assert!(read(&dir, parent, 600, Inputs::App).is_none());
        assert!(crate::workspace::app_hash(&root).is_err());
        fs::remove_file(&alias)?;
        symlink(&path, &alias)?;
        assert!(read(&dir, parent, 600, Inputs::App).is_none());
        assert!(crate::workspace::app_hash(&root).is_err());
        Ok(())
    }

    #[test]
    fn excluded_link_retries_the_whole_directory() -> crate::R<()> {
        use crate::workspace::{app_hashes, Snapshot};
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        let dir = root.join("src");
        fs::create_dir(&dir)?;
        fs::write(dir.join("module.ts"), "export default 1")?;
        fs::write(dir.join("icon.svg"), "<svg/>")?;
        let before = app_hashes(&root)?;
        symlink("module.ts", dir.join(".env.local"))?;
        assert!(read(&dir, Path::new("src"), 10, Inputs::App).is_none());
        let after = app_hashes(&root)?;
        assert_eq!(before.app, after.app);
        assert_eq!(before.next, after.next);
        let copy = Snapshot::app(&root)?;
        assert_eq!(copy.hash(), before.app);
        for name in ["module.ts", "icon.svg"] {
            assert_eq!(
                fs::read(copy.path().join("src").join(name))?,
                fs::read(dir.join(name))?
            );
        }
        assert!(copy
            .path()
            .join("src/.env.local")
            .symlink_metadata()
            .is_err());
        Ok(())
    }

    #[test]
    fn bulk_rejects_malformed_and_unsupported_records() {
        let mut bytes = [0u8; 104];
        for (offset, word) in [
            (0, 104),
            (4, COMMON),
            (16, FILE),
            (24, 72),
            (28, 2),
            (36, 1),
            (84, 1),
        ] {
            bytes[offset..offset + 4].copy_from_slice(&word.to_ne_bytes());
        }
        bytes[96] = b'a';
        let (tail, name, _) = entry(&bytes).unwrap();
        assert_eq!(name, "a");
        assert!(tail.is_empty());
        // Filesystems that return non-UTF-8 names must preserve the bytes used for sorting.
        let mut raw = bytes;
        raw[96] = 0xfe;
        assert_eq!(entry(&raw).unwrap().1.as_bytes(), &[0xfe]);
        for len in 0..bytes.len() {
            assert!(entry(&bytes[..len]).is_none());
        }
        for (offset, word) in [
            (0, 0),
            (0, 103),
            (4, COMMON ^ libc::ATTR_CMN_FILEID),
            (16, 0),
            (24, 68),
            (24, u32::MAX),
            (28, 9),
            (36, 5),
            (48, 1_000_000_000),
            (64, 1_000_000_000),
            (84, 2),
            (92, u32::MAX),
            (96, b'/' as u32),
        ] {
            let mut bad = bytes;
            bad[offset..offset + 4].copy_from_slice(&word.to_ne_bytes());
            assert!(entry(&bad).is_none(), "{offset}");
        }
    }
}
