//! Advisory only. A relative import is a hint, never a proof of test coverage.
use crate::node::{app_vitest::selectable, vitest};
use regex::Regex;
use std::cell::OnceCell;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::rc::Rc;
use std::sync::LazyLock;

#[derive(Debug, Default, PartialEq, Eq)]
pub(super) struct Imports {
    relative: Vec<String>,
    opaque: bool,
}

pub(super) fn unknown() -> Imports {
    Imports {
        opaque: true,
        ..Imports::default()
    }
}

pub(super) fn parse(text: &str) -> Imports {
    // Includes side effects, re-exports, literal import() and require().
    static SPECIFIER: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r#"\b(?:from|import|require)\s*(?:\(\s*)?["']([^"'\r\n]*)["']"#).unwrap()
    });
    static COMMENT: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\bfrom\s*/[*/]").unwrap());
    if vitest::computed(text) || COMMENT.is_match(text) {
        return unknown();
    }
    let mut imports = Imports::default();
    for (i, captured) in SPECIFIER.captures_iter(text).enumerate() {
        let path = &captured[1];
        if i >= 256
            || path.len() > 1024
            || path.contains(['\\', '?', '#'])
            || path.starts_with(['/', '~', '$'])
            || path.starts_with("@/")
            || path.starts_with("src/")
        {
            return unknown();
        }
        if path.starts_with('.') {
            imports.relative.push(path.to_owned());
        }
    }
    imports
}

// Never consult the checkout. Resolve names against this generation only.
fn target(owner: &str, path: &str) -> Option<String> {
    let mut parts: Vec<_> = owner.split('/').collect();
    parts.pop();
    for part in path.split('/') {
        match part {
            "." | "" => (),
            ".." => {
                parts.pop()?;
            }
            _ => parts.push(part),
        }
    }
    Some(parts.join("/"))
}

// Edges share the module names. A key with no parents is a test root.
type Parents = HashMap<Rc<str>, Vec<Rc<str>>>;

#[derive(Default)]
pub(super) struct Modules {
    files: BTreeMap<Rc<str>, Imports>,
    parents: OnceCell<Option<Parents>>,
}

impl Modules {
    pub(super) fn len(&self) -> usize {
        self.files.len()
    }

    pub(super) fn update(&mut self, updates: Vec<(String, Imports)>, keep: impl Fn(&str) -> bool) {
        let before = self.files.len();
        self.files.retain(|file, _| keep(file));
        let mut invalidate = self.files.len() != before;
        for (file, imports) in updates {
            if self.files.get(file.as_str()) != Some(&imports) {
                self.files.insert(file.into(), imports);
                invalidate = true;
            }
        }
        // Even a new unrelated module can make an extensionless import ambiguous.
        if invalidate {
            self.parents.take();
        }
    }

    pub(super) fn tests(&self, changed: &[String]) -> Option<Vec<String>> {
        if changed.is_empty()
            || changed.iter().any(|path| {
                !vitest::safe(path)
                    || vitest::shared(path)
                    || path.contains(".d.")
                    || !self.files.contains_key(path.as_str())
            })
        {
            return None;
        }
        let parents = self.parents.get_or_init(|| resolve(&self.files)).as_ref()?;
        let mut pending: Vec<_> = changed.iter().map(String::as_str).collect();
        let mut visited = HashSet::new();
        let mut result = Vec::new();
        while let Some(file) = pending.pop() {
            if !visited.insert(file) {
                continue;
            }
            // A missing entry means no test was found for this change.
            let importers = parents.get(file)?;
            let stem = vitest::source_stem(file)?;
            if stem.ends_with(".test") || stem.ends_with(".spec") {
                if !selectable(file) {
                    return None;
                }
                result.push(file.to_owned());
            }
            pending.extend(importers.iter().map(Rc::as_ref));
        }
        result.sort_unstable();
        Some(result)
    }
}

fn resolve(files: &BTreeMap<Rc<str>, Imports>) -> Option<Parents> {
    // An ambiguous name, such as both a.ts and a/index.ts, cannot pick a winner.
    let mut names = HashMap::new();
    let mut pending = Vec::new();
    let mut parents = Parents::new();
    for file in files.keys() {
        let stem = vitest::source_stem(file)?;
        if stem.ends_with(".test") || stem.ends_with(".spec") {
            parents.insert(Rc::clone(file), Vec::new());
            pending.push(file);
        }
        let mut add = |key| {
            names
                .entry(key)
                .and_modify(|value| *value = None)
                .or_insert(Some(file));
        };
        add(file.to_string());
        add(stem.to_owned());
        if let Some(parent) = stem.strip_suffix("/index") {
            add(parent.to_owned());
        } else if stem == "index" {
            add(String::new());
        }
        // TypeScript sources can use the spelling of the emitted JS module.
        match &file[stem.len()..] {
            ".ts" | ".tsx" => add(format!("{stem}.js")),
            ".cts" => add(format!("{stem}.cjs")),
            ".mts" => add(format!("{stem}.mjs")),
            _ => (),
        }
    }

    // Walk from tests so an unrelated module with a dynamic import cannot
    // force the full suite. Each visited module leads back to at least one test.
    while let Some(owner) = pending.pop() {
        let imports = &files[owner];
        if imports.opaque {
            return None;
        }
        for path in &imports.relative {
            let child = names.get(&target(owner, path)?)?.as_ref()?;
            parents
                .entry(Rc::clone(child))
                .or_insert_with(|| {
                    pending.push(*child);
                    Vec::new()
                })
                .push(Rc::clone(owner));
        }
    }
    Some(parents)
}

#[cfg(test)]
mod checks {
    use super::*;

    fn select(files: &[(&str, &str)], changed: &[&str]) -> Option<Vec<String>> {
        let mut modules = Modules::default();
        let updates = files
            .iter()
            .map(|(path, text)| (path.to_string(), parse(text)))
            .collect();
        modules.update(updates, |_| true);
        modules.tests(
            &changed
                .iter()
                .map(|path| path.to_string())
                .collect::<Vec<_>>(),
        )
    }

    #[test]
    fn traverses_cycles_reexports_and_side_effects_once_in_path_order() {
        let files = [
            ("src/lib/index.ts", "export { amount } from '../math.js'"),
            ("src/math.ts", "import './lib';"),
            ("z.test.ts", "import { amount } from './src/lib';"),
            (
                "a.spec.ts",
                "import './src/math'; require('./src/lib/index.ts')",
            ),
            ("unrelated.ts", "import(name)"),
            ("other.test.ts", "import 'vitest'; import '@scope/package';"),
        ];
        assert_eq!(
            select(&files, &["src/math.ts", "src/math.ts"]).unwrap(),
            ["a.spec.ts", "z.test.ts"]
        );
        assert_eq!(select(&files, &["z.test.ts"]).unwrap(), ["z.test.ts"]);
        assert_eq!(
            select(&files, &["z.test.ts", "a.spec.ts"]).unwrap(),
            ["a.spec.ts", "z.test.ts"]
        );
        assert!(select(&files, &["src/math.ts", "unrelated.ts"]).is_none());
    }

    #[test]
    fn suggestions_follow_edits_to_different_modules_and_rewired_imports() {
        let mut graph = Modules::default();
        let a = ["a.ts".to_owned()];
        let b = ["b.ts".to_owned()];
        graph.update(
            vec![
                ("a.ts".into(), parse("")),
                ("b.ts".into(), parse("")),
                ("one.test.ts".into(), parse("import './a'")),
                ("two.test.ts".into(), parse("import './b'")),
            ],
            |_| true,
        );
        assert_eq!(graph.tests(&a).unwrap(), ["one.test.ts"]);
        graph.update(vec![("a.ts".into(), parse("export const n = 1"))], |_| true);
        assert_eq!(graph.tests(&b).unwrap(), ["two.test.ts"]);
        assert_eq!(graph.tests(&a).unwrap(), ["one.test.ts"]);

        graph.update(vec![("one.test.ts".into(), parse("import './b'"))], |_| {
            true
        });
        assert!(graph.tests(&a).is_none());
        assert_eq!(graph.tests(&b).unwrap(), ["one.test.ts", "two.test.ts"]);
        graph.update(vec![("b.ts".into(), unknown())], |_| true);
        assert!(graph.tests(&b).is_none());
        graph.update(vec![("b.ts".into(), parse(""))], |_| true);
        assert_eq!(graph.tests(&b).unwrap(), ["one.test.ts", "two.test.ts"]);
    }

    #[test]
    fn additions_and_deletions_revisit_extensionless_imports() {
        let mut graph = Modules::default();
        let test = ["one.test.ts".to_owned()];
        graph.update(
            vec![
                (test[0].clone(), parse("import './lib'")),
                ("lib.ts".into(), parse("")),
            ],
            |_| true,
        );
        assert_eq!(graph.tests(&test).unwrap(), test);
        graph.update(vec![("lib/index.ts".into(), parse(""))], |_| true);
        assert!(graph.tests(&test).is_none());
        graph.update(vec![], |file| file != "lib.ts");
        assert_eq!(graph.tests(&test).unwrap(), test);
        graph.update(vec![], |file| file != "lib/index.ts");
        assert!(graph.tests(&test).is_none());
    }

    #[test]
    fn uncertainty_requires_all_tests() {
        for code in [
            "import(variable)",
            "import { x } from /* comment */ './other'",
            "export { x } from // comment\n './other'",
            "import '@/src/alias'",
            "import '../escape'",
            "require('./missing')",
            "import.meta.glob('./**')",
        ] {
            let source = format!("import './known'; {code}");
            assert!(
                select(&[("a.test.ts", &source), ("known.ts", "")], &["known.ts"]).is_none(),
                "{code}"
            );
        }
        let ambiguous = [
            ("a.test.ts", "import './lib'"),
            ("lib.ts", ""),
            ("lib/index.ts", ""),
        ];
        assert!(select(&ambiguous, &["lib.ts"]).is_none());
        let files = [("a.test.ts", "import './setup'"), ("setup.ts", "")];
        for changed in [&[][..], &["setup.ts"], &["deleted.ts"], &["../a.test.ts"]] {
            assert!(select(&files, changed).is_none());
        }
        assert!(parse(&"import './dep';".repeat(257)).opaque);
    }
}
