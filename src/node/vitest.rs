//! Plan Vitest inputs. Let the project's Vitest resolve the actual import graph.
use crate::R;
use std::collections::BTreeSet;
use std::fs;
use std::path::Path;

#[derive(Debug)]
pub struct Selection {
    pub direct: Vec<String>,
    pub related: Vec<String>,
    pub reason: String,
    pub broad: bool,
}

pub(crate) fn safe(path: &str) -> bool {
    path.split('/').all(|part| {
        !matches!(part, "" | "." | "..")
            && !part.starts_with('-')
            && !part.contains(['\\', ':'])
            && !part.contains(char::is_control)
    })
}

pub(crate) fn source_stem(path: &str) -> Option<&str> {
    let (stem, ext) = path.rsplit_once('.')?;
    matches!(
        ext,
        "ts" | "tsx" | "mts" | "cts" | "js" | "jsx" | "mjs" | "cjs"
    )
    .then_some(stem)
}

pub(crate) fn shared(path: &str) -> bool {
    path.to_ascii_lowercase()
        .split(['/', '.', '-', '_'])
        .any(|s| {
            matches!(
                s,
                "shared"
                    | "common"
                    | "infrastructure"
                    | "migration"
                    | "migrations"
                    | "setup"
                    | "setuptests"
                    | "testsetup"
                    | "globalsetup"
                    | "config"
                    | "tsconfig"
            )
        })
        || path.ends_with(".d.ts")
}

// Treat only a single literal argument as a known dynamic import. Strings
// concatenated with runtime values still bypass Vite's static dependency graph.
pub(crate) fn computed(code: &str) -> bool {
    ["import", "require"].iter().any(|token| {
        code.match_indices(token).any(|(i, _)| {
            let rest = code[i + token.len()..].trim_start();
            if rest.starts_with(".meta.glob") || rest.starts_with("/*") || rest.starts_with("//") {
                return true;
            }
            let Some(args) = rest.strip_prefix('(') else {
                return false;
            };
            let args = args.trim_start();
            let Some(quote @ ('\'' | '"')) = args.chars().next() else {
                return true;
            };
            !args[1..]
                .split_once(quote)
                .is_some_and(|(_, tail)| tail.trim_start().starts_with(')'))
        })
    })
}

// A directory is not an isolation boundary by itself. Without an explicit
// project declaration a computed import could read any file in the project.
fn domains(root: &Path) -> R<Vec<String>> {
    let file = root.join("package.json");
    if !file.try_exists()? {
        return Ok(vec![]);
    }
    let package: serde_json::Value = serde_json::from_slice(&fs::read(file)?)?;
    let Some(list) = package["nativebuild"]["vitest"].get("isolatedDomains") else {
        return Ok(vec![]);
    };
    let domains: Vec<String> = serde_json::from_value(list.clone())?;
    if !domains.iter().all(|d| safe(d)) {
        return Err("Expected relative Vitest domain directories".into());
    }
    Ok(domains)
}

pub fn select(snapshot: &Path, changed: &[String]) -> R<Selection> {
    if !changed.iter().all(|path| safe(path)) {
        return Err("Expected relative changed paths without flags or traversal".into());
    }
    let paths: BTreeSet<_> = changed.iter().map(String::as_str).collect();
    let mut missing = paths.clone();
    let stems: BTreeSet<_> = paths.iter().filter_map(|s| source_stem(s)).collect();
    let mut direct = BTreeSet::new();
    let mut broad = if paths.is_empty() {
        Some("no changed paths")
    } else if paths.iter().any(|s| shared(s) || source_stem(s).is_none()) {
        Some("shared, setup, migration, configuration or non-code change")
    } else {
        None
    };
    let isolated = domains(snapshot)?;
    let mut uncertain = false;
    let mut dirs = vec![snapshot.to_owned()];
    while let Some(dir) = dirs.pop() {
        for entry in fs::read_dir(dir)? {
            let entry = entry?;
            if matches!(
                entry.file_name().to_str(),
                Some("node_modules" | ".git" | ".nativebuild")
            ) {
                continue;
            }
            let file = entry.path();
            let kind = entry.file_type()?;
            if kind.is_dir() {
                dirs.push(file);
                continue;
            }
            if !kind.is_file() {
                return Err("Expected regular files in Vitest snapshot".into());
            }
            let relative = file.strip_prefix(snapshot)?;
            let name = relative.to_str().ok_or("Expected UTF-8 Vitest paths")?;
            missing.remove(name);
            let Some(stem) = source_stem(name) else {
                continue;
            };
            if let Some(subject) = stem
                .strip_suffix(".test")
                .or_else(|| stem.strip_suffix(".spec"))
            {
                if paths.contains(name) || stems.contains(subject) {
                    direct.insert(name.to_owned());
                }
            }
            if broad.is_some()
                || uncertain
                || isolated.iter().any(|domain| {
                    relative.starts_with(domain)
                        && !paths.iter().any(|s| Path::new(s).starts_with(domain))
                })
            {
                continue;
            }
            if computed(&fs::read_to_string(file)?) {
                uncertain = true;
            }
        }
    }
    if !missing.is_empty() {
        broad = Some("deleted or missing file");
    }
    let related = if broad.is_some() {
        vec![]
    } else {
        paths.into_iter().map(String::from).collect()
    };
    if uncertain && broad.is_none() {
        broad = Some("computed import may escape Vitest's dependency graph");
    }
    Ok(Selection {
        direct: direct.into_iter().collect(),
        related,
        reason: broad
            .unwrap_or("changed files and their Vitest import graph")
            .to_owned(),
        broad: broad.is_some(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::tempdir;

    #[test]
    fn immediate_test_first_then_project_graph() -> R<()> {
        let project = tempdir()?;
        let root = project.path();
        for (file, code) in [
            ("price.ts", "export const price = 1"),
            ("price.test.ts", "import './price'"),
            ("invoice.ts", "import './price'"),
            ("invoice.test.ts", "import './invoice'"),
            ("catalog.ts", "export * from './price'"),
            ("catalog.test.ts", "import './catalog'"),
            ("other.spec.ts", "await import('./other')"),
        ] {
            fs::write(root.join(file), code)?;
        }
        let plan = select(root, &["price.ts".into(), "price.ts".into()])?;
        assert_eq!(plan.direct, ["price.test.ts"]);
        assert_eq!(plan.related, ["price.ts"]);
        assert!(!plan.broad);
        let tests = select(root, &["other.spec.ts".into(), "price.test.ts".into()])?;
        assert_eq!(tests.direct, ["other.spec.ts", "price.test.ts"]);
        Ok(())
    }

    #[test]
    fn computed_lookup_widens_even_after_a_direct_match() -> R<()> {
        let project = tempdir()?;
        let root = project.path();
        fs::create_dir(root.join("pricing"))?;
        for name in ["pricing/price.mjs", "pricing/price.test.mjs", "leaf.mjs"] {
            fs::write(root.join(name), "")?;
        }
        fs::write(
            root.join("pricing/lookup.mjs"),
            "await import(pathFromConfig)",
        )?;
        assert!(select(root, &["leaf.mjs".into()])?.broad);
        fs::write(
            root.join("package.json"),
            r#"{"nativebuild":{"vitest":{"isolatedDomains":["pricing"]}}}"#,
        )?;
        assert!(!select(root, &["leaf.mjs".into()])?.broad);
        let plan = select(root, &["pricing/price.mjs".into()])?;
        assert_eq!(plan.direct, ["pricing/price.test.mjs"]);
        assert_eq!(plan.related, ["pricing/price.mjs"]);
        assert!(plan.broad && plan.reason.contains("computed"));
        assert!(computed("import ( './' + filename )"));
        assert!(computed("require(target)"));
        assert!(!computed("await import('./important.js')"));
        Ok(())
    }

    #[test]
    fn shared_deleted_and_uncertain_inputs_require_the_suite() -> R<()> {
        let project = tempdir()?;
        let root = project.path();
        assert!(select(root, &[])?.broad);
        for name in [
            "shared.ts",
            "infrastructure/db.ts",
            "vitest.config.ts",
            "test/setup.ts",
            "package-lock.json",
            "migrations/1.ts",
            "removed.ts",
        ] {
            let path = root.join(name);
            if name != "removed.ts" {
                fs::create_dir_all(path.parent().unwrap())?;
                fs::write(path, "")?;
            }
            let plan = select(root, &[name.into()])?;
            assert!(plan.broad && plan.related.is_empty(), "{name}: {plan:?}");
        }
        Ok(())
    }

    #[test]
    fn rejects_options_and_non_relative_paths() {
        let project = tempdir().unwrap();
        for bad in [
            "",
            "/tmp/file.ts",
            "src/../file.ts",
            "--help",
            "foo/-x",
            "C:\\file.ts",
            "a//b",
        ] {
            assert!(select(project.path(), &[bad.into()]).is_err());
        }
    }
}
