//! Read macOS directory attributes. Callers must discard partial batches on failure.
use nix::libc;
use std::fs::File;
use std::os::fd::AsRawFd;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

pub(crate) const ATTR_CMN_ERROR: u32 = 0x2000_0000; // sys/attr.h

pub(crate) const VREG: u32 = 1; // sys/vnode.h
pub(crate) const VDIR: u32 = 2;
pub(crate) const COMMON: u32 =
    libc::ATTR_CMN_RETURNED_ATTRS | libc::ATTR_CMN_NAME | libc::ATTR_CMN_OBJTYPE;

pub(crate) fn read_records(
    path: &Path,
    common: u32,
    file: u32,
    nofollow: i32,
    mut visit: impl FnMut(&[u8]) -> Option<&[u8]>,
) -> Option<()> {
    let dir = File::options()
        .read(true)
        .custom_flags(nofollow | libc::O_DIRECTORY | libc::O_NONBLOCK)
        .open(path)
        .ok()?;
    let mut attrs = libc::attrlist {
        bitmapcount: libc::ATTR_BIT_MAP_COUNT,
        reserved: 0,
        commonattr: common | ATTR_CMN_ERROR,
        volattr: 0,
        dirattr: 0,
        fileattr: file,
        forkattr: 0,
    };
    #[repr(align(8))]
    struct Buffer([u8; 32 * 1024]);
    loop {
        let mut buf = Buffer([0; 32 * 1024]);
        // SAFETY: dir stays open. The initialized attribute list and aligned
        // buffer are exclusively borrowed for the synchronous call.
        let count = unsafe {
            libc::getattrlistbulk(
                dir.as_raw_fd(),
                std::ptr::from_mut(&mut attrs).cast(),
                buf.0.as_mut_ptr().cast(),
                buf.0.len(),
                0,
            )
        };
        let count = usize::try_from(count).ok()?;
        if count == 0 {
            return Some(());
        }
        let mut bytes = &buf.0[..];
        for _ in 0..count {
            bytes = visit(bytes)?;
        }
    }
}

pub(crate) fn record_name(entry: &[u8], offset: u32, size: u32, minimum: u32) -> Option<&[u8]> {
    if !entry.len().is_multiple_of(8) || offset < minimum || !offset.is_multiple_of(4) || size < 2 {
        return None;
    }
    let name = entry
        .get(24..)?
        .get(offset as usize..)?
        .get(..size as usize)?;
    let name = std::ffi::CStr::from_bytes_with_nul(name).ok()?.to_bytes();
    if matches!(name, b"." | b"..") || name.contains(&b'/') {
        return None;
    }
    Some(name)
}

// Accept only directories and single-link regular files. Callers must discard
// any accumulated entries if an alias or unsupported record ends the scan.
pub(crate) fn read_entries(
    path: &Path,
    mut visit: impl FnMut(&[u8], bool) -> Option<()>,
) -> Option<usize> {
    let mut seen = 0;
    read_records(
        path,
        COMMON,
        libc::ATTR_FILE_LINKCOUNT,
        libc::O_NOFOLLOW,
        |bytes| {
            let (rest, name, is_dir) = entry(bytes)?;
            visit(name, is_dir)?;
            seen += usize::from(!is_dir);
            Some(rest)
        },
    )?;
    Some(seen)
}

fn entry(bytes: &[u8]) -> Option<(&[u8], &[u8], bool)> {
    // getattrlistbulk(2): length, five masks, name reference, type, link count.
    // Success on APFS omits ATTR_CMN_ERROR. Any error field changes the layout.
    let words = bytes
        .as_chunks::<4>()
        .0
        .first_chunk::<10>()?
        .map(u32::from_ne_bytes);
    let [len, COMMON, 0, 0, file_attrs, 0, offset, size, kind, links] = words else {
        return None;
    };
    let (entry, rest) = bytes.split_at_checked(len as usize)?;
    // Offsets start at byte 24. A directory omits the file link-count field.
    let minimum = match (kind, file_attrs, links) {
        (VREG, libc::ATTR_FILE_LINKCOUNT, 1) => 16,
        (VDIR, 0, _) => 12,
        _ => return None,
    };
    Some((
        rest,
        record_name(entry, offset, size, minimum)?,
        kind == VDIR,
    ))
}

#[test]
fn directory_and_regular_file_records_require_exact_masks() {
    // APFS can leave a word of padding before the name when no error was returned.
    let name = u32::from_ne_bytes(*b"a\0\0\0");
    let padded = [48, 0x8000_0009, 0, 0, 1, 0, 20, 2, 1, 1, 0, name];
    let packed = [48, 0x8000_0009, 0, 0, 1, 0, 16, 2, 1, 1, name, 0];
    let records = [padded.map(u32::to_ne_bytes), packed.map(u32::to_ne_bytes)].concat();
    let bytes = records.as_flattened();
    let next = &bytes[48..];
    assert_eq!(entry(bytes), Some((next, b"a".as_slice(), false)));
    let dir = [40_u32, COMMON, 0, 0, 0, 0, 12, 2, VDIR, name].map(u32::to_ne_bytes);
    assert_eq!(
        entry(dir.as_flattened()),
        Some((&[][..], b"a".as_slice(), true))
    );
    assert_eq!(entry(next), Some((&[][..], b"a".as_slice(), false)));
    for end in 0..48 {
        assert!(entry(&bytes[..end]).is_none());
    }
    for (field, value) in [
        (0, 40),
        (0, 47),
        (0, 56),
        (1, 0x8000_0001),
        (1, 0xa000_0009),
        (4, 0),
        (6, 12),
        (6, 19),
        (6, u32::MAX),
        (7, 1),
        (7, 5),
        (8, 2),
        (9, 2),
        (11, u32::from_ne_bytes(*b"ab\0\0")),
        (11, u32::from_ne_bytes(*b"/\0\0\0")),
    ] {
        let mut bad = padded;
        bad[field] = value;
        assert!(
            entry(bad.map(u32::to_ne_bytes).as_flattened()).is_none(),
            "word {field} = {value}"
        );
    }
}

#[test]
fn entry_preserves_filename_bytes() {
    // The volume hosting the tests may reject non-UTF-8 filenames.
    let name = u32::from_ne_bytes(*b"\xff\0\0\0");
    let dir = [40_u32, COMMON, 0, 0, 0, 0, 12, 2, VDIR, name].map(u32::to_ne_bytes);
    let (_, bytes, is_dir) = entry(dir.as_flattened()).unwrap();
    assert!(is_dir);
    assert_eq!(bytes, b"\xff");
}
