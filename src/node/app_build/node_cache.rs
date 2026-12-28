//! Check prior output, Node caches and private staged exports using macOS directory attributes.
use super::{dir, stale_output, HashSet, Stamp, R};
use crate::core::directory::{read_entries, read_records, record_name, COMMON, VDIR, VREG};
use nix::libc;
use std::fs;
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

#[cfg(test)]
use crate::core::directory::ATTR_CMN_ERROR;

const STAMP_ATTRS: u32 =
    COMMON | libc::ATTR_CMN_DEVID | libc::ATTR_CMN_CHGTIME | libc::ATTR_CMN_FILEID;

enum InventoryEntry<'a> {
    Directory(&'a [u8]),
    File(&'a [u8], Stamp),
}

// Only return stamps and queued directories after validating the whole batch.
pub(super) fn inventory_dir(
    path: &Path,
    dirs: &mut Vec<(PathBuf, Option<PathBuf>)>,
) -> Option<Vec<Stamp>> {
    let mut stamps = Vec::new();
    visit_stamps(path, dirs, |_, stamp| {
        stamps.push(stamp);
        Some(())
    })?;
    Some(stamps)
}

// A stale file is conclusive even if another process replaces it before
// an ordinary traversal could reopen it. Only unsupported records retry.
pub(super) fn fresh_dir(
    path: &Path,
    dirs: &mut Vec<(PathBuf, Option<PathBuf>)>,
    previous: &HashSet<Stamp>,
) -> R<Option<usize>> {
    let mut stale = None;
    let count = visit_stamps(path, dirs, |name, stamp| {
        if previous.contains(&stamp) {
            stale = Some(path.join(std::ffi::OsStr::from_bytes(name)));
            return None;
        }
        Some(())
    });
    if let Some(file) = stale {
        return Err(stale_output(&file).into());
    }
    Ok(count)
}

fn visit_stamps(
    path: &Path,
    dirs: &mut Vec<(PathBuf, Option<PathBuf>)>,
    mut visit: impl FnMut(&[u8], Stamp) -> Option<()>,
) -> Option<usize> {
    let saved = dirs.len();
    let mut count = 0;
    let result = read_records(
        path,
        STAMP_ATTRS,
        libc::ATTR_FILE_LINKCOUNT,
        libc::O_NOFOLLOW,
        |bytes| {
            let (rest, item) = stamp_entry(bytes)?;
            match item {
                InventoryEntry::Directory(name) => {
                    dirs.push((path.join(std::ffi::OsStr::from_bytes(name)), None))
                }
                InventoryEntry::File(name, stamp) => {
                    visit(name, stamp)?;
                    count += 1;
                }
            }
            Some(rest)
        },
    );
    if result.is_none() {
        dirs.truncate(saved);
        return None;
    }
    Some(count)
}

// Node keeps one flat directory per runtime version. Every child must open as
// a directory without following a link, or we repeat the ordinary tree walk.
pub(super) fn versioned_cache(root: &Path) -> Option<usize> {
    checked_cache::<false>(root).map(|(files, _)| files)
}

// A flat cache of hexadecimal filenames cannot contain a Vitest test file.
// Even names that the caller would normally ignore must be valid UTF-8.
pub(super) fn checked_cache<const CHECK_NAMES: bool>(root: &Path) -> Option<(usize, bool)> {
    dir(root).ok()?;
    let mut files = 0;
    let mut plain = CHECK_NAMES;
    for version in fs::read_dir(root).ok()? {
        let version = version.ok()?;
        plain = plain && version.file_name().to_str().is_some();
        files += read_entries(&version.path(), |name, is_dir| {
            plain = plain && bytecode_name(name);
            (!is_dir).then_some(())
        })?;
    }
    Some((files, plain))
}

fn bytecode_name(name: &[u8]) -> bool {
    !name.is_empty() && name.iter().all(u8::is_ascii_hexdigit)
}

#[test]
fn only_hexadecimal_cache_names_rule_out_tests() {
    assert!(bytecode_name(b"abcdef09"));
    for name in [b"abc\xff".as_slice(), b"cart.test.ts", b""] {
        assert!(!bytecode_name(name));
    }
}

// A partial batch must not enqueue children twice. On any nonstandard
// record (including package aliases), repeat the ordinary walk for this directory.
pub(super) fn export_dir(path: &Path, dirs: &mut Vec<(PathBuf, Option<PathBuf>)>) -> Option<usize> {
    let saved = dirs.len();
    let files = read_entries(path, |name, is_dir| {
        if is_dir {
            dirs.push((path.join(std::ffi::OsStr::from_bytes(name)), None));
        } else if super::env_file(name) {
            return None;
        }
        Some(())
    });
    if files.is_none() {
        dirs.truncate(saved);
    }
    files
}

fn stamp_entry(bytes: &[u8]) -> Option<(&[u8], InventoryEntry<'_>)> {
    let words = bytes
        .as_chunks::<4>()
        .0
        .first_chunk::<10>()?
        .map(u32::from_ne_bytes);
    let [len, STAMP_ATTRS, 0, 0, file_attrs, 0, offset, size, dev, kind] = words else {
        return None;
    };
    let (entry, rest) = bytes.split_at_checked(len as usize)?;
    // Device, type, change time and file ID precede the variable-length
    // name. Only regular files have the extra link-count word.
    if kind == VDIR && file_attrs == 0 {
        return Some((
            rest,
            InventoryEntry::Directory(record_name(entry, offset, size, 40)?),
        ));
    }
    if kind != VREG || file_attrs != libc::ATTR_FILE_LINKCOUNT {
        return None;
    }
    let name = record_name(entry, offset, size, 44)?;
    let secs = i64::from_ne_bytes(entry.get(40..48)?.try_into().ok()?);
    let nanos = i64::from_ne_bytes(entry.get(48..56)?.try_into().ok()?);
    let ino = u64::from_ne_bytes(entry.get(56..64)?.try_into().ok()?);
    let links = u32::from_ne_bytes(entry.get(64..68)?.try_into().ok()?);
    if dev > i32::MAX as u32 || links != 1 || !(0..1_000_000_000).contains(&nanos) {
        return None;
    }
    Some((
        rest,
        InventoryEntry::File(name, Stamp(u64::from(dev), ino, secs, nanos)),
    ))
}

#[test]
fn exported_names_are_compared_as_bytes() {
    assert!(super::env_file(b".EnV.\xff"));
    assert!(!super::env_file(b".env\xff"));
}

#[test]
fn stamps_require_complete_native_fields_and_valid_nanoseconds() {
    let mut bytes = [0u8; 80];
    for (offset, value) in [
        (0, 80u32),
        (4, STAMP_ATTRS),
        (16, libc::ATTR_FILE_LINKCOUNT),
        (24, 48),
        (28, 2),
        (32, 99),
        (36, VREG),
        (64, 1),
    ] {
        bytes[offset..offset + 4].copy_from_slice(&value.to_ne_bytes());
    }
    bytes[40..48].copy_from_slice(&(-2i64).to_ne_bytes());
    bytes[48..56].copy_from_slice(&123i64.to_ne_bytes());
    bytes[56..64].copy_from_slice(&(u64::MAX - 1).to_ne_bytes());
    bytes[72] = b'a';
    let (rest, item) = stamp_entry(&bytes).unwrap();
    assert!(
        rest.is_empty()
            && matches!(item, InventoryEntry::File(b"a", stamp) if stamp == Stamp(99, u64::MAX - 1, -2, 123))
    );
    let mut directory = bytes;
    directory[16..20].copy_from_slice(&0u32.to_ne_bytes());
    directory[36..40].copy_from_slice(&VDIR.to_ne_bytes());
    assert!(matches!(
        stamp_entry(&directory),
        Some(([], InventoryEntry::Directory(b"a")))
    ));
    for end in 0..bytes.len() {
        assert!(stamp_entry(&bytes[..end]).is_none());
    }
    for (offset, value) in [
        (4, COMMON),
        (4, STAMP_ATTRS | ATTR_CMN_ERROR),
        (24, 40),
        (32, u32::MAX),
        (36, VDIR),
        (48, 1_000_000_000),
        (64, 2),
    ] {
        let mut bad = bytes;
        bad[offset..offset + 4].copy_from_slice(&value.to_ne_bytes());
        assert!(stamp_entry(&bad).is_none());
    }
}

#[test]
fn stale_batch_reports_the_file_instead_of_retrying() -> R<()> {
    let work = tempfile::tempdir()?;
    let root = work.path();
    let file = root.join("old.js");
    fs::create_dir(root.join("child"))?;
    fs::File::create(&file)?;
    let mut dirs = vec![(root.to_owned(), None)];
    let previous = HashSet::from([super::stamp(&file.symlink_metadata()?)]);
    if inventory_dir(root, &mut Vec::new()).is_some() {
        let err = fresh_dir(root, &mut dirs, &previous).unwrap_err();
        assert_eq!(err.to_string(), stale_output(&file));
        assert_eq!(dirs, [(root.to_owned(), None)]);
        assert_eq!(fresh_dir(root, &mut dirs, &HashSet::new())?, Some(1));
        assert_eq!(dirs[1].0, root.join("child"));
    }
    Ok(())
}
