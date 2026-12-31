//! `nativebuild approve`. A person decides here on each request from a coding
//! client. The MCP server finds this window through a private socket.
use crate::{state_dir, R};
use nix::libc;
use serde_json::{json, Value};
use std::fs::{self, DirBuilder, File};
use std::io::{self, BufRead, BufReader, ErrorKind, IsTerminal, Read, Write};
use std::os::fd::{AsRawFd, RawFd};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::PathBuf;
use std::time::Duration;

const MAX_REQUEST: u64 = 16 * 1024;

pub(super) fn path() -> R<PathBuf> {
    Ok(state_dir()?.join("approve/socket"))
}

/// Requested text cannot move the cursor, hide itself or change direction.
fn plain(text: &str) -> String {
    text.chars()
        .map(|c| match c {
            ' '..='~' => c.to_string(),
            _ => c.escape_unicode().to_string(),
        })
        .collect()
}

fn line(value: &Value) -> String {
    match value {
        Value::String(text) => plain(text),
        Value::Array(items) if items.iter().all(|item| !item.is_object()) => items
            .iter()
            .map(|item| match item {
                // Quote anything that could look like more than one item.
                Value::String(text) if !text.is_empty() && !text.contains([' ', ',', '"']) => {
                    plain(text)
                }
                other => plain(&other.to_string()),
            })
            .collect::<Vec<_>>()
            .join(" "),
        other => plain(&other.to_string()),
    }
}

/// Show every field that is set. A new field must not stay hidden.
fn describe(review: &Value, indent: usize, out: &mut String) {
    let Some(fields) = review.as_object() else {
        return;
    };
    let first = ["project", "task", "command", "arguments", "writes"];
    let known = first.iter().filter_map(|key| fields.get_key_value(*key));
    let rest = fields
        .iter()
        .filter(|(key, _)| !first.contains(&key.as_str()));
    for (key, value) in known.chain(rest) {
        if matches!(value, Value::Null | Value::Bool(false))
            || value.as_array().is_some_and(Vec::is_empty)
        {
            continue;
        }
        let name = plain(&key.replace('_', " "));
        let pad = " ".repeat(indent);
        if value.is_object() {
            out.push_str(&format!("{pad}{name}:\n"));
            describe(value, indent + 2, out);
        } else {
            out.push_str(&format!("{pad}{name}: {}\n", line(value)));
        }
    }
}

fn purpose(review: &Value) -> &'static str {
    let has = |key| review.get(key).is_some();
    if has("control") {
        "change shared work"
    } else if has("container") {
        "change a local container, service or volume"
    } else if has("stack") {
        "change a local stack"
    } else if has("image") {
        "build a local image"
    } else {
        "run code from this project, with your permissions"
    }
}

/// Wait until one of these can be read. A closed peer also counts.
fn ready(fds: [RawFd; 2]) -> io::Result<[bool; 2]> {
    let mut polled = fds.map(|fd| libc::pollfd {
        fd,
        events: libc::POLLIN,
        revents: 0,
    });
    loop {
        if unsafe { libc::poll(polled.as_mut_ptr(), 2, -1) } >= 0 {
            return Ok(polled.map(|item| item.revents != 0));
        }
        let error = io::Error::last_os_error();
        if error.kind() != ErrorKind::Interrupted {
            return Err(error);
        }
    }
}

fn decide(mut peer: UnixStream, keyboard: &mut File) -> R<()> {
    let limit = Some(Duration::from_secs(4));
    // macOS refuses these settings once the other side has left.
    if peer.set_read_timeout(limit).is_err() || peer.set_write_timeout(limit).is_err() {
        return Ok(());
    }
    let mut raw = Vec::new();
    BufReader::new(peer.try_clone()?.take(MAX_REQUEST)).read_until(b'\n', &mut raw)?;
    if raw.is_empty() {
        // The server only checked that this window is open.
        return Ok(());
    }
    let request: Value = serde_json::from_slice(&raw)?;
    let (review, binding) = (&request["review"], &request["binding"]);
    if !review.is_object() || !binding.is_string() {
        return Err("Unreadable request".into());
    }
    let mut text = format!("\nA coding client asks to {}.\n\n", purpose(review));
    describe(review, 2, &mut text);
    let mut screen = io::stdout().lock();
    // Keys pressed before the question must not answer it.
    unsafe { libc::tcflush(keyboard.as_raw_fd(), libc::TCIFLUSH) };
    write!(screen, "\x07{text}\nAllow this once? [y/N] ")?;
    screen.flush()?;
    let [answered, ended] = ready([keyboard.as_raw_fd(), peer.as_raw_fd()])?;
    if ended || !answered {
        writeln!(screen, "\nThe request ended without an answer.")?;
        return Ok(());
    }
    let mut answer = [0; 64];
    let count = keyboard.read(&mut answer)?;
    let answer = String::from_utf8_lossy(&answer[..count]);
    let allowed = matches!(answer.trim(), "y" | "Y" | "yes");
    let decision = if allowed {
        json!({ "allow": binding })
    } else {
        json!({"refuse":true})
    };
    let sent = writeln!(peer, "{decision}");
    writeln!(
        screen,
        "{}",
        match (sent, allowed) {
            (Err(_), _) => "The request had already ended.",
            (_, true) => "Allowed once.",
            (_, false) => "Refused.",
        }
    )?;
    Ok(())
}

pub(crate) fn run() -> R<u8> {
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
        return Err("Open this in your own terminal. It needs a person to answer".into());
    }
    let path = path()?;
    let dir = path.parent().ok_or("Invalid state directory")?;
    DirBuilder::new().recursive(true).mode(0o700).create(dir)?;
    let lock = File::options()
        .create(true)
        .truncate(false)
        .write(true)
        .mode(0o600)
        .open(dir.join("lock"))?;
    lock.try_lock()
        .map_err(|_| "Another approval window is open")?;
    match fs::remove_file(&path) {
        Err(error) if error.kind() != ErrorKind::NotFound => return Err(error.into()),
        _ => (),
    }
    let listener = UnixListener::bind(&path)?;
    let mut keyboard = File::open("/dev/fd/0")?;
    println!("Waiting for requests from your coding clients. Keep this window open.");
    println!("Press Ctrl+C to stop. Nothing can run while it is closed.");
    for peer in listener.incoming() {
        if let Err(error) = decide(peer?, &mut keyboard) {
            eprintln!("Ignored a request: {error}");
        }
    }
    Ok(0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn shows_every_set_field_as_plain_text() {
        let review = json!({"project":"/a","new_field":"x\u{1b}[2K\u{202e}","install":false,
            "arguments":["test","a b","c"],"stack":{"services":["web"],"recreate":true}});
        let mut text = String::new();
        describe(&review, 0, &mut text);
        assert_eq!(
            text,
            "project: /a\narguments: test \"a b\" c\nnew field: x\\u{1b}[2K\\u{202e}\n\
             stack:\n  recreate: true\n  services: web\n"
        );
        assert!(text.chars().all(|c| c == '\n' || (' '..='~').contains(&c)));
    }
}
