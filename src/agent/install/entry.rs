//! One MCP entry inside a configuration file that belongs to the user. Edits
//! insert or remove exact text, so comments and unrelated settings survive.
use crate::R;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fs;
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};

pub(super) const SERVER: &str = "nativebuild";

#[derive(Clone, Copy, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(super) enum Format {
    /// Codex. The entry is a block of tables at the end of the file.
    Toml,
    /// OpenCode. The entry is a member of `mcp`, or of `mcp.servers`.
    Json,
}

#[derive(Clone, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
pub(super) struct Entry {
    pub file: PathBuf,
    pub format: Format,
    pub text: String,
}

const TAKEN: &str =
    "The client already has a nativebuild server that was added or edited by hand. Remove it first";
const PARSE: &str =
    "Cannot edit this client configuration safely. Add a local stdio server for this binary by hand";

fn load(file: &Path) -> R<Option<String>> {
    match fs::read_to_string(file) {
        Ok(text) => Ok(Some(text)),
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(None),
        Err(error) => Err(error.into()),
    }
}

fn mentions(text: &str) -> R<bool> {
    // Any table, dotted key or member with this server's name.
    let key =
        regex::Regex::new(r#"(?m)^[^#\n]*(?:^|[\s.\[{,"'])nativebuild["']?\s*(?:\]|\.|=|:)"#)?;
    Ok(key.is_match(text))
}

/// The `"nativebuild": {...}` part of an inserted JSON entry.
fn bare(text: &str) -> &str {
    let value = text.trim().trim_end_matches(',');
    value
        .strip_prefix("\"mcp\": {")
        .and_then(|value| value.strip_suffix('}'))
        .unwrap_or(value)
}

/// Take out an unchanged entry. Other members can have moved around it.
fn without(text: &str, entry: &Entry) -> Option<String> {
    if text.matches(entry.text.as_str()).count() == 1 {
        let rest = text.replacen(&entry.text, "", 1);
        if entry.format == Format::Toml || serde_json::from_str::<Value>(&rest).is_ok() {
            return Some(rest);
        }
    }
    let value = bare(&entry.text);
    if entry.format == Format::Toml || text.matches(value).count() != 1 {
        return None;
    }
    let (before, after) = text.split_once(value)?;
    let rest = match (after.trim_start().strip_prefix(','), before.trim_end()) {
        (Some(after), _) => format!("{before}{}", after.trim_start()),
        (None, head) => format!("{}{after}", head.strip_suffix(',').unwrap_or(head)),
    };
    serde_json::from_str::<Value>(&rest).ok()?;
    Some(rest)
}

/// Find the recorded entry. Reject anything else under the same name.
pub(super) fn inspect(file: &Path, format: Format, known: &[&Entry]) -> R<Option<String>> {
    let Some(text) = load(file)? else {
        return Ok(None);
    };
    let found = known
        .iter()
        .find_map(|entry| Some((entry, without(&text, entry)?)));
    let (found, rest) = match found {
        Some((entry, rest)) => (Some(entry), rest),
        None => (None, text),
    };
    let taken = match format {
        Format::Toml => mentions(&rest)?,
        Format::Json => {
            let value: Value = serde_json::from_str(&rest).map_err(|_| PARSE)?;
            value["mcp"].get(SERVER).is_some() || value["mcp"]["servers"].get(SERVER).is_some()
        }
    };
    if taken {
        return Err(TAKEN.into());
    }
    Ok(found.map(|entry| entry.text.clone()))
}

/// Offset just after the opening brace of an object member's value.
fn member(text: &str, open: usize, key: &str) -> Option<usize> {
    let bytes = text.as_bytes();
    let (mut depth, mut at) = (0, open);
    while at < bytes.len() {
        match bytes[at] {
            b'"' => {
                let end = string(bytes, at)?;
                let after = skip(bytes, end);
                if depth == 0
                    && bytes.get(after) == Some(&b':')
                    && serde_json::from_str::<String>(&text[at..end]).ok()? == key
                {
                    let value = skip(bytes, after + 1);
                    return (bytes.get(value) == Some(&b'{')).then_some(value + 1);
                }
                at = end;
                continue;
            }
            b'{' | b'[' => depth += 1,
            b'}' | b']' if depth == 0 => return None,
            b'}' | b']' => depth -= 1,
            _ => (),
        }
        at += 1;
    }
    None
}

fn string(bytes: &[u8], start: usize) -> Option<usize> {
    let mut at = start + 1;
    loop {
        match bytes.get(at)? {
            b'\\' => at += 2,
            b'"' => return Some(at + 1),
            _ => at += 1,
        }
    }
}

fn skip(bytes: &[u8], mut at: usize) -> usize {
    while bytes.get(at).is_some_and(u8::is_ascii_whitespace) {
        at += 1;
    }
    at
}

/// Where the entry goes in this text, and its exact inserted form.
fn place(text: &str, format: Format, value: &str) -> R<(usize, String)> {
    if format == Format::Toml {
        let inline = regex::Regex::new(r#"(?m)^\s*["']?mcp_servers["']?\s*="#)?;
        if inline.is_match(text) {
            return Err(PARSE.into());
        }
        let gap = if text.is_empty() || text.ends_with('\n') {
            ""
        } else {
            "\n"
        };
        return Ok((text.len(), format!("{gap}{value}")));
    }
    let root: Value = serde_json::from_str(text).map_err(|_| PARSE)?;
    if !root.is_object() || root.get("mcp").is_some_and(|mcp| !mcp.is_object()) {
        return Err(PARSE.into());
    }
    let open = text.find('{').ok_or(PARSE)? + 1;
    let (at, body, empty) = match member(text, open, "mcp") {
        None => (
            open,
            format!("\"mcp\": {{{value}}}"),
            root.as_object().is_none_or(|root| root.is_empty()),
        ),
        Some(mcp) if root["mcp"]["servers"].is_object() => (
            member(text, mcp, "servers").ok_or(PARSE)?,
            value.to_owned(),
            root["mcp"]["servers"] == serde_json::json!({}),
        ),
        Some(mcp) => (mcp, value.to_owned(), root["mcp"] == serde_json::json!({})),
    };
    Ok((at, format!("\n  {body}{}", if empty { "\n" } else { "," })))
}

/// Compute the entry for a file, ignoring entries that it will replace.
pub(super) fn prepare(file: PathBuf, format: Format, value: &str, known: &[&Entry]) -> R<Entry> {
    let mut text = load(&file)?.unwrap_or_default();
    for entry in known {
        text = without(&text, entry).unwrap_or(text);
    }
    let text = if text.trim().is_empty() && format == Format::Json {
        "{}\n".to_owned()
    } else {
        text
    };
    let (_, text) = place(&text, format, value)?;
    Ok(Entry { file, format, text })
}

/// Remove every known entry and add the next one in a single atomic write.
pub(super) fn replace(known: &[&Entry], next: Option<&Entry>) -> R<()> {
    let Some(target) = next.or(known.first().copied()) else {
        return Ok(());
    };
    let before = load(&target.file)?;
    let mut text = before.clone().unwrap_or_default();
    for entry in known {
        text = without(&text, entry).unwrap_or(text);
    }
    if target.format == Format::Json && text.trim().is_empty() {
        text = "{}\n".into();
    }
    if let Some(entry) = next {
        let at = match entry.format {
            Format::Toml => text.len(),
            Format::Json => {
                let (at, planned) = place(&text, entry.format, bare(&entry.text))?;
                if planned != entry.text {
                    return Err("The client configuration changed during the review".into());
                }
                at
            }
        };
        text.insert_str(at, &entry.text);
    }
    if target.format == Format::Json {
        serde_json::from_str::<Value>(&text).map_err(|_| PARSE)?;
    }
    // A file that holds nothing else is only ours to remove.
    if next.is_none() && matches!(text.trim(), "" | "{}") {
        return match fs::remove_file(&target.file) {
            Err(error) if error.kind() != ErrorKind::NotFound => Err(error.into()),
            _ => Ok(()),
        };
    }
    if before.as_deref() == Some(text.as_str()) {
        return Ok(());
    }
    // Follow a dotfile symlink, and keep the owner's permissions.
    let file = target.file.canonicalize().unwrap_or(target.file.clone());
    let parent = file.parent().ok_or("Invalid configuration path")?;
    fs::create_dir_all(parent)?;
    let mut temp = tempfile::NamedTempFile::new_in(parent)?;
    temp.write_all(text.as_bytes())?;
    if let Ok(meta) = fs::metadata(&file) {
        temp.as_file().set_permissions(meta.permissions())?;
    }
    temp.as_file().sync_all()?;
    if load(&file)? != before {
        return Err("The client configuration changed during the installation".into());
    }
    temp.persist(&file).map_err(|error| error.error)?;
    Ok(())
}
