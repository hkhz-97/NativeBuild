//! Vitest 5 on a trusted application snapshot. Affected runs are advisory.
use super::gate::Report;
use crate::R;
use std::path::Path;
use std::process::Command;

pub fn related(work: &Path, changed: &[String]) -> R<bool> {
    let mut narrow = !changed.is_empty();
    for path in changed {
        if path.split('/').any(|p| {
            matches!(p, "" | "." | "..")
                || p.starts_with('-')
                || p.contains(['\\', ':'])
                || p.contains(char::is_control)
        }) {
            return Err("Expected relative changed paths without flags or traversal".into());
        }
        let lower = path.to_ascii_lowercase();
        if !matches!(
            path.rsplit_once('.'),
            Some((_, "ts" | "tsx" | "mts" | "cts"))
        ) || lower.contains(".d.")
            || lower
                .split('/')
                .any(|s| s.starts_with('.') || s == "node_modules")
            || lower.split(['/', '.', '-', '_']).any(|p| {
                matches!(
                    p,
                    "shared"
                        | "common"
                        | "config"
                        | "tsconfig"
                        | "setup"
                        | "globalsetup"
                        | "setuptests"
                        | "testsetup"
                        | "migrations"
                        | "vitest"
                        | "vite"
                        | "migration"
                        | "infrastructure"
                )
            })
            || path.contains(['*', '?', '#', '[', ']'])
        {
            narrow = false;
            continue;
        }
        let mut candidate = work.to_path_buf();
        let mut parts = path.split('/').peekable();
        while let Some(part) = parts.next() {
            candidate.push(part);
            if !candidate.symlink_metadata().is_ok_and(|m| {
                if parts.peek().is_some() {
                    m.is_dir()
                } else {
                    m.is_file()
                }
            }) {
                narrow = false;
                break;
            }
        }
    }
    Ok(narrow)
}

pub fn configure_threads(cmd: &mut Command) -> R<()> {
    let work = cmd
        .get_current_dir()
        .ok_or("Missing Vitest working directory")?;
    let dir = work.join(".nativebuild");
    if !work.symlink_metadata()?.is_dir() || !dir.symlink_metadata()?.is_dir() {
        return Err("Expected a private Vitest workspace".into());
    }
    let cache = work.canonicalize()?.join(".nativebuild/node-compile");
    std::fs::create_dir(&cache)?;
    cmd.args(["--pool=threads", "--isolate"])
        .env("NODE_COMPILE_CACHE", cache);
    Ok(())
}

pub fn configure(
    cmd: &mut Command,
    vitest: &Path,
    unit: bool,
    workers: Option<u8>,
    changed: &[String],
) -> R<Report> {
    let work = cmd
        .get_current_dir()
        .ok_or("Missing Vitest working directory")?;
    if workers == Some(0) {
        return Err("Vitest workers must be positive".into());
    }
    let subset = related(work, changed)?;
    let file = if subset {
        "app-related.json"
    } else {
        "app-all.json"
    };
    let report = Report::begin(work, file)?;
    let mut output = std::ffi::OsString::from("--outputFile.json=");
    output.push(work.canonicalize()?.join(".nativebuild").join(file));
    cmd.arg(vitest);
    if subset {
        cmd.args(["related", "--run", "--passWithNoTests"])
            .args(changed);
    } else {
        cmd.arg("run");
    }
    if unit {
        cmd.args(["--project", "unit"]);
    }
    if let Some(n) = workers {
        cmd.arg(format!("--maxWorkers={n}"));
    }
    cmd.args(["--reporter=default", "--reporter=json"])
        .arg(output);
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, os::unix::fs::symlink};

    #[test]
    fn threads_require_a_fresh_cache_inside_the_workspace() -> R<()> {
        let project = tempfile::tempdir()?;
        let work = project.path().join("work");
        let outside = project.path().join("outside");
        fs::create_dir(&outside)?;
        fs::create_dir(outside.join(".nativebuild"))?;
        let mut cmd = Command::new("node");
        cmd.current_dir(&work);
        symlink(&outside, &work)?;
        assert!(configure_threads(&mut cmd).is_err());
        assert!(!outside.join(".nativebuild/node-compile").exists());
        fs::remove_file(&work)?;
        fs::create_dir(&work)?;
        let dir = work.join(".nativebuild");
        symlink(&outside, &dir)?;
        assert!(configure_threads(&mut cmd).is_err());
        assert!(!outside.join("node-compile").exists());
        fs::remove_file(&dir)?;
        fs::create_dir(&dir)?;
        configure_threads(&mut cmd)?;
        assert!(dir.join("node-compile").is_dir());
        assert!(configure_threads(&mut cmd).is_err());
        Ok(())
    }

    #[test]
    fn only_existing_unambiguous_sources_use_related() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        fs::create_dir(root.join("src"))?;
        fs::write(root.join("src/app.ts"), "")?;
        fs::write(root.join("vitest.config.ts"), "")?;
        symlink("src", root.join("alias"))?;
        let changed = ["src/app.ts".to_owned()];
        let mut cmd = Command::new("node");
        cmd.current_dir(root);
        let runner = Path::new("node_modules/vitest/vitest.mjs");
        configure(&mut cmd, runner, true, Some(3), &changed)?;
        let args: Vec<_> = cmd.get_args().map(|a| a.to_str().unwrap()).collect();
        assert_eq!(
            &args[1..8],
            [
                "related",
                "--run",
                "--passWithNoTests",
                "src/app.ts",
                "--project",
                "unit",
                "--maxWorkers=3"
            ]
        );
        let mut all = Command::new("node");
        all.current_dir(root);
        configure(&mut all, runner, false, None, &["deleted.ts".into()])?;
        assert_eq!(all.get_args().nth(1).unwrap(), "run");
        for name in [
            "vitest.config.ts",
            "src/missing.ts",
            "alias/app.ts",
            "package.json",
        ] {
            assert!(!related(root, &[changed[0].clone(), name.into()])?);
        }
        for name in [
            "--watch",
            "/tmp/file.ts",
            "src/../file.ts",
            "src/--key",
            "C:\\file.ts",
        ] {
            assert!(related(root, &["deleted.ts".into(), name.into()]).is_err());
        }
        Ok(())
    }
}
