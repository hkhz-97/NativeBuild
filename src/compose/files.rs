//! Every reference resolves below the supplied project, including overrides
//! and dotenv files. Pin each directory while opening the next component.
use nix::libc;
use std::cell::Cell;
use std::ffi::CString;
use std::fs::File;
use std::io::{self, Read};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;

pub(super) struct Files {
    pub budget: super::input::Budget,
    root: File,
    remaining: usize,
    opens: Cell<usize>,
}

pub(super) fn relative(base: &str, path: &str) -> Option<String> {
    if path.is_empty()
        || path.len() > 1024
        || path.starts_with(['/', '~'])
        || path.contains([':', '\\'])
        || path.chars().any(char::is_control)
    {
        return None;
    }
    let mut result = base.to_string();
    for part in path.split('/') {
        match part {
            "." | "" => continue,
            ".." => return None,
            _ => {
                if !result.is_empty() {
                    result.push('/');
                }
                result.push_str(part);
            }
        }
    }
    Some(result)
}

impl Files {
    pub(super) fn new(project: &Path) -> io::Result<Self> {
        let root = File::options()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_DIRECTORY)
            .open(project)?;
        Ok(Self {
            budget: super::input::Budget::default(),
            root,
            remaining: 8 * 1024 * 1024,
            opens: Cell::new(4096),
        })
    }

    fn open(&self, path: &str, directory: bool) -> io::Result<File> {
        self.opens.set(
            self.opens
                .get()
                .checked_sub(1)
                .ok_or(io::ErrorKind::InvalidInput)?,
        );
        let mut parent = self.root.try_clone()?;
        if path.is_empty() && directory {
            return Ok(parent);
        }
        let mut parts = path.split('/').peekable();
        while let Some(part) = parts.next() {
            if matches!(part, "" | "." | "..") {
                return Err(io::ErrorKind::InvalidInput.into());
            }
            let name = CString::new(part)?;
            let dir = directory || parts.peek().is_some();
            let flags = libc::O_RDONLY
                | libc::O_CLOEXEC
                | libc::O_NONBLOCK
                | libc::O_NOFOLLOW
                | if dir { libc::O_DIRECTORY } else { 0 };
            // Each successful openat returns an owned descriptor. No component
            // can be swapped for a link between a path check and a later read.
            let fd = unsafe { libc::openat(parent.as_raw_fd(), name.as_ptr(), flags) };
            if fd < 0 {
                return Err(io::Error::last_os_error());
            }
            parent = unsafe { File::from_raw_fd(fd) };
        }
        let meta = parent.metadata()?;
        if !(directory || (meta.is_file() && meta.nlink() == 1)) {
            return Err(io::ErrorKind::InvalidData.into());
        }
        Ok(parent)
    }

    pub(super) fn check(&self, path: &str, dir: bool) -> bool {
        self.open(path, dir).is_ok()
    }

    pub(super) fn read(&mut self, path: &str) -> Result<String, &'static str> {
        if self.remaining == 0 || self.opens.get() == 0 {
            return Err("limit_exceeded");
        }
        let file = self.open(path, false).map_err(|e| {
            if e.kind() == io::ErrorKind::NotFound {
                "missing_file"
            } else {
                "unsafe_file"
            }
        })?;
        let limit = self.remaining.min(2 * 1024 * 1024);
        let mut bytes = Vec::new();
        let status = file.take(limit as u64 + 1).read_to_end(&mut bytes);
        self.remaining = self.remaining.saturating_sub(bytes.len());
        status.map_err(|_| "unreadable_file")?;
        if bytes.len() > limit {
            return Err("limit_exceeded");
        }
        let text = String::from_utf8(bytes).map_err(|_| "unreadable_file")?;
        if text.contains('\0') {
            return Err("invalid_file");
        }
        Ok(text)
    }

    pub(super) fn defaults(&self) -> Result<Vec<String>, &'static str> {
        let mut files = Vec::new();
        for suffix in ["", ".override"] {
            'search: for stem in ["compose", "docker-compose"] {
                for ext in ["yaml", "yml"] {
                    let name = format!("{stem}{suffix}.{ext}");
                    match self.open(&name, false) {
                        Ok(_) => {
                            files.push(name);
                            break 'search;
                        }
                        Err(e) if e.kind() == io::ErrorKind::NotFound => (),
                        Err(_) => return Err("unsafe_file"),
                    }
                }
            }
            if files.is_empty() {
                return Err("missing_file");
            }
        }
        Ok(files)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn failed_reads_and_missing_paths_spend_the_budget() {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("bad"), [0xff; 5]).unwrap();
        let mut files = Files::new(dir.path()).unwrap();
        files.remaining = 8;
        assert_eq!(files.read("bad"), Err("unreadable_file"));
        assert_eq!(files.remaining, 3);
        assert_eq!(files.read("bad"), Err("limit_exceeded"));
        assert_eq!(files.remaining, 0);
        let mut files = Files::new(dir.path()).unwrap();
        files.opens.set(1);
        assert_eq!(files.read("missing"), Err("missing_file"));
        assert_eq!(files.read("bad"), Err("limit_exceeded"));
    }
}
