//! Compose inputs are parsed before overlay merging. Diagnostics never copy
//! parser messages, variable values, or user-supplied interpolation errors.
use saphyr_parser::{Event, Parser, ScalarStyle, StrInput};
use serde_json::{Map, Value};
use std::collections::BTreeMap;

const MAX_INPUT: usize = 2 * 1024 * 1024;
const MAX_OUTPUT: usize = 4 * 1024 * 1024;
const LIMIT: &str = "limit_exceeded";
const YAML: &str = "invalid_yaml";
const INTERPOLATION: &str = "invalid_interpolation";
const ENV_FILE: &str = "invalid_env_file";

// Charge expansions as they happen, including failed parses and repeated reads.
// Small dotenv files can each refer to a large value from an earlier file.
pub(super) struct Budget {
    file: usize,
    total: usize,
    events: usize,
}

impl Default for Budget {
    fn default() -> Self {
        Self {
            file: MAX_OUTPUT,
            total: 16 * 1024 * 1024,
            events: 200_000,
        }
    }
}

#[derive(Debug)]
pub(super) struct Problem {
    pub(super) service: Option<String>,
    pub(super) field: String,
    pub(super) code: &'static str,
}

fn problem(field: &str, code: &'static str) -> Problem {
    // Keep service names containing dots intact until diagnostics are rendered.
    let (service, field) = field
        .strip_prefix("services/")
        .and_then(|path| path.split_once('/'))
        .map_or((None, field), |(name, path)| (Some(name.to_owned()), path));
    Problem {
        service,
        field: field.replace('/', "."),
        code,
    }
}

pub(super) fn valid_var(name: &str) -> bool {
    name.starts_with(|c: char| c == '_' || c.is_ascii_alphabetic())
        && name.bytes().all(|b| b == b'_' || b.is_ascii_alphanumeric())
}

fn append(out: &mut String, text: &str, remaining: &mut Budget) -> Result<(), &'static str> {
    remaining.file = remaining.file.checked_sub(text.len()).ok_or(LIMIT)?;
    remaining.total = remaining.total.checked_sub(text.len()).ok_or(LIMIT)?;
    out.push_str(text);
    Ok(())
}

fn expand<'a>(
    mut text: &str,
    lookup: &impl Fn(&str) -> Option<&'a str>,
    remaining: &mut Budget,
    out: &mut String,
    depth: usize,
) -> Result<(), &'static str> {
    if depth > 16 {
        return Err(LIMIT);
    }
    while let Some((before, after)) = text.split_once('$') {
        append(out, before, remaining)?;
        text = after;
        if let Some(tail) = text.strip_prefix('$') {
            append(out, "$", remaining)?;
            text = tail;
            continue;
        }
        let expression = if let Some(body) = text.strip_prefix('{') {
            // Locate the end without expanding an unselected fallback branch.
            let mut nested = 0;
            let end = body
                .char_indices()
                .find_map(|(i, c)| {
                    match c {
                        '{' if body[..i].ends_with('$') => nested += 1,
                        '}' if nested == 0 => return Some(i),
                        '}' => nested -= 1,
                        _ => {}
                    }
                    None
                })
                .ok_or(INTERPOLATION)?;
            text = &body[end + 1..];
            &body[..end]
        } else {
            if !text.starts_with(|c: char| c == '_' || c.is_ascii_alphabetic()) {
                append(out, "$", remaining)?;
                continue;
            }
            let n = text
                .bytes()
                .take_while(|c| *c == b'_' || c.is_ascii_alphanumeric())
                .count();
            let name = &text[..n];
            text = &text[n..];
            name
        };
        let n = expression
            .bytes()
            .take_while(|c| *c == b'_' || c.is_ascii_alphanumeric())
            .count();
        let (name, op) = expression.split_at(n);
        if !valid_var(name) {
            return Err(INTERPOLATION);
        }
        let value = lookup(name);
        if op.is_empty() {
            append(out, value.ok_or("missing_variable")?, remaining)?;
            continue;
        }
        let set = value.is_some_and(|s| !op.starts_with(':') || !s.is_empty());
        let op = op.strip_prefix(':').unwrap_or(op);
        match op.as_bytes().first() {
            Some(b'-') if !set => expand(&op[1..], lookup, remaining, out, depth + 1)?,
            Some(b'+') if set => expand(&op[1..], lookup, remaining, out, depth + 1)?,
            Some(b'+') => (),
            Some(b'?') if !set => return Err("missing_variable"),
            Some(b'-' | b'?') => append(out, value.unwrap_or_default(), remaining)?,
            _ => return Err(INTERPOLATION),
        }
    }
    append(out, text, remaining)
}

struct Document<'a> {
    parser: Parser<'a, StrInput<'a>>,
    vars: &'a BTreeMap<String, String>,
    events: usize,
    remaining: &'a mut Budget,
}

impl<'a> Document<'a> {
    fn next(&mut self, field: &str) -> Result<Event<'a>, Problem> {
        self.events += 1;
        if self.events > 100_000 || self.remaining.events == 0 {
            return Err(problem(field, LIMIT));
        }
        self.remaining.events -= 1;
        let (event, _) = self
            .parser
            .next()
            .and_then(Result::ok)
            .ok_or_else(|| problem(field, YAML))?;
        match event {
            Event::Scalar(_, _, 0, None)
            | Event::SequenceStart(0, None)
            | Event::MappingStart(0, None) => Ok(event),
            Event::Alias(_)
            | Event::Scalar(..)
            | Event::SequenceStart(..)
            | Event::MappingStart(..) => Err(problem(field, "unsupported_yaml")),
            _ => Ok(event),
        }
    }

    fn value(
        &mut self,
        event: Event<'a>,
        field: &str,
        depth: usize,
        assignment: bool,
    ) -> Result<Value, Problem> {
        if depth > 48 {
            return Err(problem(field, LIMIT));
        }
        match event {
            Event::MappingStart(..) => {
                let mut map = Map::new();
                loop {
                    let key = match self.next(field)? {
                        Event::MappingEnd => break,
                        Event::Scalar(key, ..) if key == "<<" => {
                            return Err(problem(field, "unsupported_yaml"))
                        }
                        Event::Scalar(key, ..) if !key.is_empty() && !key.contains('\0') => {
                            key.into_owned()
                        }
                        _ => return Err(problem(field, YAML)),
                    };
                    let label = if key.len() <= 128
                        && key
                            .bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
                    {
                        &key
                    } else {
                        "?"
                    };
                    let path = if field.is_empty() {
                        label.to_owned()
                    } else {
                        format!("{field}/{label}")
                    };
                    if map.contains_key(&key) {
                        return Err(problem(&path, "duplicate_key"));
                    }
                    let next = self.next(&path)?;
                    map.insert(key, self.value(next, &path, depth + 1, false)?);
                }
                Ok(Value::Object(map))
            }
            Event::SequenceStart(..) => {
                let mut values = Vec::new();
                loop {
                    let next = self.next(field)?;
                    if next == Event::SequenceEnd {
                        break;
                    }
                    values.push(self.value(
                        next,
                        &format!("{field}/{}", values.len()),
                        depth + 1,
                        depth == 3 && field.ends_with("/environment"),
                    )?);
                }
                Ok(Value::Array(values))
            }
            Event::Scalar(s, style, ..) => {
                // Public names, mount paths and environment keys must be literal.
                // Expanding these would allow a secret into a report or diagnostic.
                if s.contains('$') && field.starts_with("services/") {
                    let public = matches!(
                        field.split('/').nth(2),
                        Some("depends_on" | "networks" | "volumes" | "tmpfs" | "profiles")
                    );
                    if public
                        || (assignment && !s.split_once('=').is_some_and(|(key, _)| valid_var(key)))
                    {
                        return Err(problem(field, "dynamic_identifier"));
                    }
                }
                if style == ScalarStyle::Plain {
                    match s.as_ref() {
                        "" | "null" | "Null" | "NULL" | "~" => return Ok(Value::Null),
                        "true" | "True" | "TRUE" => return Ok(Value::Bool(true)),
                        "false" | "False" | "FALSE" => return Ok(Value::Bool(false)),
                        _ => {
                            if let Ok(n) = s.parse::<i64>() {
                                return Ok(n.into());
                            }
                        }
                    }
                }
                let mut out = String::new();
                expand(
                    &s,
                    &|k| self.vars.get(k).map(String::as_str),
                    self.remaining,
                    &mut out,
                    0,
                )
                .map_err(|code| problem(field, code))?;
                if out.contains('\0') {
                    return Err(problem(field, YAML));
                }
                Ok(Value::String(out))
            }
            _ => Err(problem(field, YAML)),
        }
    }
}

pub(super) fn document(
    text: &str,
    vars: &BTreeMap<String, String>,
    remaining: &mut Budget,
) -> Result<Value, Problem> {
    if text.len() > MAX_INPUT {
        return Err(problem("", LIMIT));
    }
    remaining.file = MAX_OUTPUT;
    let mut doc = Document {
        parser: Parser::new_from_str(text),
        vars,
        events: 0,
        remaining,
    };
    if doc.next("")? != Event::StreamStart || !matches!(doc.next("")?, Event::DocumentStart(_)) {
        return Err(problem("", YAML));
    }
    let first = doc.next("")?;
    let value = doc.value(first, "", 0, false)?;
    if doc.next("")? != Event::DocumentEnd {
        return Err(problem("", YAML));
    }
    if doc.next("")? != Event::StreamEnd {
        return Err(problem("", "multiple_documents"));
    }
    Ok(value)
}

fn env_value(text: &str) -> Result<(String, bool), &'static str> {
    let raw = text.trim_start();
    if raw.len() != text.len() && raw.starts_with('#') {
        return Ok((String::new(), false));
    }
    let text = raw;
    let Some(quote @ ('\'' | '"')) = text.chars().next() else {
        let end = text
            .match_indices('#')
            .find(|(i, _)| text[..*i].ends_with(char::is_whitespace))
            .map_or(text.len(), |(i, _)| i);
        return Ok((text[..end].trim().to_owned(), true));
    };
    let mut chars = text[1..].chars();
    let mut value = String::new();
    while let Some(c) = chars.next() {
        if c == quote {
            let tail = chars.as_str().trim_start();
            if !tail.is_empty() && !tail.starts_with('#') {
                return Err(ENV_FILE);
            }
            return Ok((value, quote == '"'));
        }
        if c != '\\' {
            value.push(c);
            continue;
        }
        let escaped = chars.next().ok_or(ENV_FILE)?;
        if escaped == quote {
            value.push(quote);
        } else if quote == '\'' {
            value.push('\\');
            value.push(escaped);
        } else {
            match escaped {
                'n' => value.push('\n'),
                'r' => value.push('\r'),
                't' => value.push('\t'),
                '\\' => value.push('\\'),
                '$' => value.push_str("$$"),
                _ => return Err(ENV_FILE),
            }
        }
    }
    Err(ENV_FILE)
}

pub(super) fn dotenv(
    text: &str,
    vars: &BTreeMap<String, String>,
    prior: &BTreeMap<String, String>,
    remaining: &mut Budget,
) -> Result<BTreeMap<String, Option<String>>, Problem> {
    if text.len() > MAX_INPUT {
        return Err(problem("", LIMIT));
    }
    let mut entries: BTreeMap<String, Option<String>> = BTreeMap::new();
    remaining.file = MAX_OUTPUT;
    for (i, line) in text.trim_start_matches('\u{feff}').lines().enumerate() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let err = |code| problem(&format!("line_{}", i + 1), code);
        if i >= 100_000 || remaining.events == 0 {
            return Err(err(LIMIT));
        }
        remaining.events -= 1;
        let line = line.strip_prefix("export ").unwrap_or(line).trim_start();
        let (key, raw) = line
            .split_once('=')
            .map_or((line, None), |(key, val)| (key.trim_end(), Some(val)));
        if !valid_var(key) {
            return Err(err(ENV_FILE));
        }
        let value = if let Some(raw) = raw {
            let (literal, interpolate) = env_value(raw).map_err(err)?;
            let mut value = String::new();
            if interpolate {
                let lookup = |k: &str| {
                    vars.get(k)
                        .map(String::as_str)
                        .or_else(|| match entries.get(k) {
                            Some(value) => value.as_deref(),
                            None => prior.get(k).map(String::as_str),
                        })
                };
                expand(&literal, &lookup, remaining, &mut value, 0).map_err(err)?;
            } else {
                append(&mut value, &literal, remaining).map_err(err)?;
            }
            if value.contains('\0') {
                return Err(err(ENV_FILE));
            }
            Some(value)
        } else {
            None
        };
        entries.insert(key.to_owned(), value);
    }
    Ok(entries)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn document(text: &str, vars: &BTreeMap<String, String>) -> Result<Value, Problem> {
        super::document(text, vars, &mut Budget::default())
    }

    fn dotenv(
        text: &str,
        vars: &BTreeMap<String, String>,
    ) -> Result<BTreeMap<String, Option<String>>, Problem> {
        super::dotenv(text, vars, &BTreeMap::new(), &mut Budget::default())
    }

    #[test]
    fn expansion_budget_is_shared_across_files_including_failed_inputs() {
        let mut budget = Budget {
            total: 12,
            ..Budget::default()
        };
        let prior = BTreeMap::from([("A".into(), "12345".into())]);
        super::dotenv("B=$A", &vars(), &prior, &mut budget).unwrap();
        let error = super::dotenv("C=$A\nD=$UNSET", &vars(), &prior, &mut budget).unwrap_err();
        assert_eq!(error.code, "missing_variable");
        assert_eq!(budget.total, 2);
        assert_eq!(
            super::dotenv("E=$A", &vars(), &prior, &mut budget)
                .unwrap_err()
                .code,
            LIMIT
        );
        assert_eq!(
            super::document("a: $A", &prior, &mut budget)
                .unwrap_err()
                .code,
            LIMIT
        );
    }

    fn vars() -> BTreeMap<String, String> {
        BTreeMap::from([
            ("USER".into(), "shell".into()),
            ("EMPTY".into(), String::new()),
        ])
    }

    #[test]
    fn types_and_interpolation_apply_to_values_only() {
        let doc = document(
            r#"
services:
  app:
    image: 'image:${USER}'
    ports: [81, "81", "${PORT:-8080}"]
    command: ["$$USER", "$USER", "$$"]
    environment: {"$KEY": true, X: false, Y: null, Z: ''}
"#,
            &vars(),
        )
        .unwrap();
        assert_eq!(
            doc["services"]["app"],
            json!({
                "image":"image:shell", "ports":[81,"81","8080"],
                "command":["$USER","shell","$"],
                "environment":{"$KEY":true,"X":false,"Y":null,"Z":""}
            })
        );
    }

    #[test]
    fn interpolation_distinguishes_empty_missing_and_lazy_branches() {
        let parse =
            |s: &str| document(&format!("value: '{s}'"), &vars()).map(|doc| doc["value"].clone());
        for (expr, value) in [
            ("${EMPTY:-x}", "x"),
            ("${EMPTY-x}", ""),
            ("${NONE-x}", "x"),
            ("${EMPTY:+x}", ""),
            ("${EMPTY+x}", "x"),
            ("${NONE+x}", ""),
            ("${EMPTY?err}", ""),
            ("${USER:?err}", "shell"),
            ("${NONE:-${USER:+ok}}", "ok"),
            ("${USER:-${NONE:?bad}}", "shell"),
            ("a-$USER-$$-${USER}-🙂", "a-shell-$-shell-🙂"),
        ] {
            assert_eq!(parse(expr).unwrap(), json!(value), "{expr}");
        }
        for expr in ["${EMPTY:?secret}", "${NONE?secret}", "$MISSING", "${UNSET}"] {
            let problem = parse(expr).unwrap_err();
            assert_eq!(problem.code, "missing_variable");
            assert!(!format!("{problem:?}").contains("secret"));
        }
        for expr in ["${}", "${BAD", "${1}", "${X/old/new}"] {
            assert_eq!(parse(expr).unwrap_err().code, "invalid_interpolation");
        }
    }

    #[test]
    fn unsupported_yaml_and_duplicates_fail_without_value_leaks() {
        let problem = document(
            "services:\n  api:\n    image: secret\n    image: other",
            &vars(),
        )
        .unwrap_err();
        assert_eq!(problem.code, "duplicate_key");
        assert_eq!(problem.service.as_deref(), Some("api"));
        assert_eq!(problem.field, "image");
        for text in [
            "a: &foo secret\nb: *foo",
            "a: !override secret",
            "x: {<<: secret}",
            "a: [secret",
            "a: 1\n---\nx: secret",
            "x: {a: 1, a: secret}",
        ] {
            let problem = document(text, &vars()).unwrap_err();
            assert!(!format!("{problem:?}").contains("secret"));
        }
    }

    #[test]
    fn dotenv_precedence_quotes_comments_and_unset() {
        let entries = dotenv(
            r#"
# external values win when interpolating later entries
export USER=local
A=first # ignored
B="${USER}-$A\nend"
C='literal $A # inside'
D=val#part
E=
F
G="${NONE:-${A}}"
"#,
            &vars(),
        )
        .unwrap();
        for (key, value) in [
            ("USER", "local"),
            ("A", "first"),
            ("B", "shell-first\nend"),
            ("C", "literal $A # inside"),
            ("D", "val#part"),
            ("E", ""),
            ("G", "first"),
        ] {
            assert_eq!(entries[key].as_deref(), Some(value), "{key}");
        }
        assert_eq!(entries["F"], None);
        for bad in [
            "X='secret",
            "BAD KEY=secret",
            "X=\"secret\"extra",
            "X=${NO:?secret}",
        ] {
            let problem = dotenv(bad, &vars()).unwrap_err();
            assert_eq!(problem.field, "line_1");
            assert!(!format!("{problem:?}").contains("secret"));
        }
    }

    #[test]
    fn rejects_nul_and_distinguishes_hash_from_comment() {
        let doc = document(r#"command: "secret\0hidden""#, &vars()).unwrap_err();
        assert_eq!(doc.field, "command");
        assert_eq!(doc.code, "invalid_yaml");
        let entries = dotenv("A=#fragment\nB= # comment\nC= 'quoted # value'", &vars()).unwrap();
        assert_eq!(entries["A"].as_deref(), Some("#fragment"));
        assert_eq!(entries["B"].as_deref(), Some(""));
        assert_eq!(entries["C"].as_deref(), Some("quoted # value"));
    }

    #[test]
    fn bounds_growth_and_nesting() {
        let nested = format!("x: {}1{}", "[".repeat(55), "]".repeat(55));
        assert_eq!(
            document(&nested, &vars()).unwrap_err().code,
            "limit_exceeded"
        );
        let nested = format!("x: '{}ok{}'", "${M:-".repeat(20), "}".repeat(20));
        assert_eq!(
            document(&nested, &vars()).unwrap_err().code,
            "limit_exceeded"
        );
        let big = BTreeMap::from([("X".into(), "z".repeat(1 << 20))]);
        assert_eq!(
            document("a: $X$X$X$X$X", &big).unwrap_err().code,
            "limit_exceeded"
        );
        assert_eq!(
            dotenv("A=$X$X$X\nB=$A$A", &big).unwrap_err().code,
            "limit_exceeded"
        );
    }
}
