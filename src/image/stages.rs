//! Offline hints only. BuildKit still receives the complete filtered context.
use crate::R;
use std::collections::{BTreeSet, HashMap};

#[derive(Default)]
struct Stage {
    name: String,
    base: String,
    sources: Vec<String>,
    triggers: Vec<String>,
    uncertain: bool,
}

pub(super) struct Graph {
    pub target: String,
    pub reachable: Vec<String>,
    pub unknown: BTreeSet<&'static str>,
}

fn references(instruction: &str, args: &str, refs: &mut Vec<String>) {
    for flag in args.split_whitespace().take_while(|s| s.starts_with("--")) {
        match instruction {
            "COPY" | "ADD" => {
                if let Some(from) = flag.strip_prefix("--from=") {
                    refs.push(from.to_owned());
                }
            }
            "RUN" => {
                if let Some(mount) = flag.strip_prefix("--mount=") {
                    for opt in mount.split(',') {
                        if let Some(from) = opt.strip_prefix("from=") {
                            refs.push(from.to_owned());
                        }
                    }
                }
            }
            _ => {}
        }
    }
}

fn instruction(line: &str) -> (String, &str) {
    let (op, args) = line.split_once(char::is_whitespace).unwrap_or((line, ""));
    (op.to_ascii_uppercase(), args.trim())
}

pub(super) fn analyze(input: &str, target: Option<&str>) -> R<Graph> {
    let mut stages: Vec<Stage> = Vec::new();
    let mut aliases = HashMap::new();
    let mut continuation = String::new();
    for (i, line) in input.trim_start_matches('\u{feff}').lines().enumerate() {
        let line = line.trim();
        if let Some(comment) = line.strip_prefix('#') {
            if let Some((key, _)) = comment.split_once('=') {
                if matches!(
                    key.trim().to_ascii_lowercase().as_str(),
                    "syntax" | "escape"
                ) {
                    return Err(format!(
                        "Line {}: custom frontend or escape directive unsupported",
                        i + 1
                    )
                    .into());
                }
            }
            continue;
        }
        if line.is_empty() {
            continue;
        }
        if let Some(start) = line.strip_suffix('\\') {
            continuation.push_str(start);
            continue;
        }
        continuation.push_str(line);
        let logical = std::mem::take(&mut continuation);
        let (op, args) = instruction(&logical);
        if args.contains("<<") {
            return Err(format!("Line {}: heredoc analysis unsupported", i + 1).into());
        }
        if op == "FROM" {
            let parts: Vec<_> = args
                .split_whitespace()
                .skip_while(|s| s.starts_with("--"))
                .collect();
            let id = stages.len();
            let (base, name) = match parts.as_slice() {
                [base] => (*base, id.to_string()),
                [base, as_word, name] if as_word.eq_ignore_ascii_case("as") => {
                    let alias = name.to_ascii_lowercase();
                    if alias.parse::<usize>().is_ok() || aliases.insert(alias.clone(), id).is_some()
                    {
                        return Err(format!("Line {}: ambiguous stage alias", i + 1).into());
                    }
                    (*base, alias)
                }
                _ => return Err(format!("Line {}: invalid FROM", i + 1).into()),
            };
            stages.push(Stage {
                name,
                base: base.to_owned(),
                uncertain: args.contains('$'),
                ..Default::default()
            });
        } else if let Some(stage) = stages.last_mut() {
            if op == "ONBUILD" {
                let (trigger, params) = instruction(args);
                references(&trigger, params, &mut stage.triggers);
            } else {
                references(&op, args, &mut stage.sources);
            }
            stage.uncertain |= args.contains("--mount=\"") || args.contains("--from=\"");
        } else if op != "ARG" {
            return Err(format!("Line {}: expected FROM", i + 1).into());
        }
    }
    if !continuation.is_empty() || stages.is_empty() {
        return Err("Incomplete Dockerfile".into());
    }
    let selected = match target {
        Some(name) => *aliases
            .get(&name.to_ascii_lowercase())
            .ok_or("Unknown target stage")?,
        None => stages.len() - 1,
    };
    let mut pending = vec![selected];
    let mut seen = BTreeSet::new();
    let mut unknown = BTreeSet::new();
    while let Some(id) = pending.pop() {
        if !seen.insert(id) {
            continue;
        }
        let stage = &stages[id];
        let mut sources = stage.sources.iter().collect::<Vec<_>>();
        let base = stage.base.to_ascii_lowercase();
        if let Some(&parent) = aliases.get(&base).filter(|&&p| p < id) {
            pending.push(parent);
            sources.extend(&stages[parent].triggers);
        } else if base != "scratch" {
            unknown.insert("External base metadata and inherited ONBUILD instructions");
        }
        if stage.uncertain {
            unknown.insert("Dynamic or quoted stage references");
        }
        for reference in sources {
            let alias = reference.to_ascii_lowercase();
            match aliases.get(&alias).copied().or_else(|| alias.parse().ok()) {
                Some(index) if index < stages.len() => pending.push(index),
                _ => {
                    unknown.insert("External image, named context or unresolved stage source");
                }
            }
        }
    }
    Ok(Graph {
        target: stages[selected].name.clone(),
        reachable: seen.into_iter().map(|i| stages[i].name.clone()).collect(),
        unknown,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_inherited_triggers_and_reachable_mounts() -> R<()> {
        let src = "FROM scratch AS source\nFROM scratch AS unused\nFROM scratch AS parent\nONBUILD COPY --from=source /file /file\nFROM scratch AS dep\nFROM parent AS child\nRUN --mount=type=bind,from=dep,target=/tmp true\nFROM scratch AS runtime\nCOPY --from=4 /file /file";
        assert_eq!(analyze(src, Some("parent"))?.reachable, ["parent"]);
        assert_eq!(
            analyze(src, None)?.reachable,
            ["source", "parent", "dep", "child", "runtime"]
        );
        assert!(analyze(src, Some("invalid")).is_err());
        Ok(())
    }
    #[test]
    fn external_inputs_are_unknown() -> R<()> {
        let g = analyze(
            "ARG BASE\nFROM $BASE\nCOPY --from=external /file /file",
            None,
        )?;
        assert_eq!(g.unknown.len(), 3);
        assert!(analyze("\u{feff}# syntax = untrusted\nFROM scratch", None).is_err());
        Ok(())
    }
}
