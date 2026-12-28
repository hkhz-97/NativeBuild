//! Run Vitest on a trusted application snapshot. File selections are advisory.
use super::gate::Report;
use crate::R;
use std::collections::HashSet;
use std::ffi::OsString;
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::process::Command;

pub(super) fn test_config(name: &str) -> bool {
    name == "pnpm-workspace.yaml"
        || (name.starts_with("vitest.") || name.starts_with("vite."))
            && name
                .split('.')
                .any(|part| matches!(part, "config" | "workspace" | "projects" | "project"))
}

pub(super) fn configured(root: &Path) -> R<bool> {
    for entry in std::fs::read_dir(root)? {
        if test_config(&entry?.file_name().to_string_lossy().to_ascii_lowercase()) {
            return Ok(true);
        }
    }
    Ok(false)
}

fn relative(path: &str) -> bool {
    !path.split('/').any(|p| {
        matches!(p, "" | "." | "..")
            || p.starts_with('-')
            || p.contains(['\\', ':'])
            || p.contains(char::is_control)
    })
}

pub fn related(work: &Path, changed: &[String]) -> R<bool> {
    let mut narrow = !changed.is_empty();
    for path in changed {
        if !relative(path) {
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

fn private_directory(cmd: &Command) -> R<std::path::PathBuf> {
    let work = cmd
        .get_current_dir()
        .ok_or("Missing Vitest working directory")?;
    let dir = work.join(".nativebuild");
    if !work.symlink_metadata()?.is_dir() || !dir.symlink_metadata()?.is_dir() {
        return Err("Expected a private Vitest workspace".into());
    }
    Ok(work.canonicalize()?.join(".nativebuild"))
}

pub(super) fn configure_first_failure(cmd: &mut Command) -> R<()> {
    use std::io::Write;

    let path = private_directory(cmd)?.join("first_failure.mjs");
    std::fs::File::create_new(&path)?.write_all(include_bytes!("first_failure.mjs"))?;
    let mut reporter = OsString::from("--reporter=");
    reporter.push(path);
    cmd.arg(reporter);
    Ok(())
}

pub fn configure_threads(cmd: &mut Command) -> R<()> {
    let cache = private_directory(cmd)?.join("node-compile");
    std::fs::create_dir(&cache)?;
    cmd.args(["--pool=threads", "--isolate"])
        .env("NODE_COMPILE_CACHE", cache);
    Ok(())
}

fn workspace(cmd: &Command, workers: Option<u8>) -> R<&Path> {
    let work = cmd
        .get_current_dir()
        .ok_or("Missing Vitest working directory")?;
    if workers == Some(0) {
        return Err("Vitest workers must be positive".into());
    }
    Ok(work)
}

fn begin(work: &Path, file: &str) -> R<(Report, OsString)> {
    let report = Report::begin(work, file)?;
    let mut output = OsString::from("--outputFile.json=");
    output.push(work.canonicalize()?.join(".nativebuild").join(file));
    Ok((report, output))
}

fn options(cmd: &mut Command, unit: bool, workers: Option<u8>, output: OsString) {
    if unit {
        cmd.args(["--project", "unit"]);
    }
    if let Some(n) = workers {
        cmd.arg(format!("--maxWorkers={n}"));
    }
    cmd.args(["--reporter=default", "--reporter=json"])
        .arg(output);
}

pub fn configure(
    cmd: &mut Command,
    vitest: &Path,
    unit: bool,
    workers: Option<u8>,
    changed: &[String],
) -> R<Report> {
    let work = workspace(cmd, workers)?;
    let subset = related(work, changed)?;
    let file = if subset {
        "app-related.json"
    } else {
        "app-all.json"
    };
    let (report, output) = begin(work, file)?;
    cmd.arg(vitest);
    if subset {
        cmd.args(["related", "--run", "--passWithNoTests"])
            .args(changed);
    } else {
        cmd.arg("run");
    }
    options(cmd, unit, workers, output);
    Ok(report)
}

pub(crate) fn test_file(path: &str, candidate: bool) -> bool {
    let Some((stem, ext)) = path.rsplit_once('.') else {
        return false;
    };
    let supported = matches!(
        ext,
        "ts" | "tsx" | "js" | "jsx" | "mts" | "mjs" | "cts" | "cjs"
    );
    // Vitest's default glob can also collect these extensions as extra matches.
    let extra = candidate && matches!(ext, "mtsx" | "mjsx" | "ctsx" | "cjsx");
    (supported || extra) && (stem.ends_with(".test") || stem.ends_with(".spec"))
}

pub(crate) fn selectable(path: &str) -> bool {
    relative(path)
        && test_file(path, false)
        && !path.contains(['*', '?', '#', '[', ']', '{', '}', '!'])
        && !path.contains("@(")
        && !path.contains("+(")
        && !path.split('/').any(|s| {
            s.starts_with('.') || crate::workspace::excluded_source(&s.to_ascii_lowercase())
        })
}

pub(super) struct Files {
    private: std::path::PathBuf,
    filters: Vec<String>,
    deferred: Option<std::path::PathBuf>,
}

// Check the execution tree, either the private snapshot before dependency
// copying or the locked checkout after rechecking the approved source hash.
pub(super) fn select_files(private: &Path, checkout: Option<&Path>, paths: &[String]) -> R<Files> {
    select(private, checkout, paths, false)
}

// Only the locked standalone command may finish the cache check at launch.
pub(super) fn stage_checkout(private: &Path, checkout: &Path, paths: &[String]) -> R<Files> {
    select(private, Some(checkout), paths, cfg!(target_os = "macos"))
}

fn select(private: &Path, checkout: Option<&Path>, paths: &[String], defer: bool) -> R<Files> {
    let work = checkout.unwrap_or(private);
    if paths.is_empty() || !work.symlink_metadata()?.is_dir() {
        return Err("Expected test files in the Vitest workspace".into());
    }
    let root = work.canonicalize()?;
    let mut wanted = HashSet::new();
    for path in paths {
        if !selectable(path) {
            return Err("Expected a literal relative .test or .spec source file".into());
        }
        if !wanted.insert(path.as_str()) {
            return Err("Duplicate Vitest test file".into());
        }
    }

    let deferred = scan_tests(&root, &root, paths, &mut wanted, checkout.is_some(), defer)?;
    if !wanted.is_empty() {
        return Err("Missing or noncanonical Vitest test file".into());
    }
    let filters = paths
        .iter()
        .map(|path| root.join(path).into_os_string().into_string())
        .collect::<Result<Vec<_>, _>>()
        .map_err(|_| "Expected UTF-8 Vitest paths")?;
    let private = if checkout.is_some() {
        private.canonicalize()?
    } else {
        root
    };
    Ok(Files {
        private,
        filters,
        deferred,
    })
}

fn scan_tests(
    root: &Path,
    start: &Path,
    paths: &[String],
    wanted: &mut HashSet<&str>,
    checkout: bool,
    defer: bool,
) -> R<Option<std::path::PathBuf>> {
    // Vitest treats even absolute CLI filters as prefixes and also searches
    // for case-insensitive substrings relative to the project directory.
    let filters: Vec<_> = paths.iter().map(|s| s.to_lowercase()).collect();
    let mut deferred = None;
    let mut pending = vec![start.to_owned()];
    while let Some(dir) = pending.pop() {
        if !dir.symlink_metadata()?.is_dir() {
            return Err("Vitest test directory changed during selection".into());
        }
        for entry in std::fs::read_dir(dir)? {
            let entry = entry?;
            let name = entry.file_name();
            let name = name.to_str().ok_or("Expected UTF-8 Vitest paths")?;
            let kind = entry.file_type()?;
            // Vitest can discover matching names in output directories that
            // are absent from the source snapshot. It also follows links.
            if checkout && matches!(name, ".git" | "node_modules") {
                continue;
            }
            if checkout && kind.is_symlink() {
                return Err(
                    "Cannot rule out additional Vitest files through a checkout link".into(),
                );
            }
            if kind.is_dir() {
                if checkout || !crate::workspace::excluded(name) {
                    let path = entry.path();
                    if defer
                        && path.strip_prefix(root)? == Path::new(".next/cache/nativebuild-node")
                    {
                        deferred = Some(path);
                    } else {
                        pending.push(path);
                    }
                }
            } else if test_file(&name.to_ascii_lowercase(), true) {
                let path = entry.path();
                let relative = path
                    .strip_prefix(root)?
                    .to_str()
                    .ok_or("Expected UTF-8 Vitest paths")?;
                if wanted.remove(relative) {
                    if !kind.is_file()
                        || entry.metadata()?.nlink() != 1
                        || path.canonicalize()?.as_os_str() != path.as_os_str()
                    {
                        return Err("Expected a regular Vitest file without links".into());
                    }
                } else {
                    let lower = relative.to_lowercase();
                    if filters.iter().any(|f| lower.contains(f.as_str())) {
                        return Err("Vitest filter also matches an unselected test file".into());
                    }
                }
            }
        }
    }
    Ok(deferred)
}

impl Files {
    pub(super) fn finish_checkout(
        &self,
        checkout: &Path,
        paths: &[String],
        checked: Option<&Path>,
    ) -> R<()> {
        if let Some(cache) = self
            .deferred
            .as_deref()
            .filter(|path| Some(*path) != checked)
        {
            // Unsupported formats and potential matches need only the deferred directory.
            let root = checkout.canonicalize()?;
            if cache != root.join(".next/cache/nativebuild-node") {
                return Err("Vitest checkout changed before launch".into());
            }
            scan_tests(&root, cache, paths, &mut HashSet::new(), true, false)?;
        }
        Ok(())
    }

    pub(super) fn configure(
        &self,
        cmd: &mut Command,
        vitest: &Path,
        unit: bool,
        workers: Option<u8>,
    ) -> R<Report> {
        let private = workspace(cmd, workers)?;
        if private.canonicalize()? != self.private {
            return Err("Vitest selection belongs to a different snapshot".into());
        }
        let (mut report, output) = begin(&self.private, "app-files.json")?;
        cmd.arg(vitest).arg("run").args(&self.filters);
        options(cmd, unit, workers, output);
        report.expect_files(self.filters.clone());
        Ok(report)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{fs, os::unix::fs::symlink};

    fn validate_files(work: &Path, paths: &[String]) -> R<Files> {
        select_files(work, None, paths)
    }

    #[test]
    fn explicit_files_use_absolute_filters_and_the_same_unit_and_worker_options() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        fs::create_dir(root.join("src"))?;
        let files = [
            "a.test.ts",
            "a.test.tsx",
            "b.spec.js",
            "c.test.jsx",
            "d.spec.mts",
            "e.test.mjs",
            "f.spec.cts",
            "two words.spec.cjs",
        ]
        .map(|name| format!("src/{name}"));
        for path in &files {
            fs::write(root.join(path), "")?;
        }
        let runner = Path::new("node_modules/vitest/vitest.mjs");
        let mut cmd = Command::new("node");
        let selected = validate_files(&root, &files)?;
        let other = tempfile::tempdir()?;
        cmd.current_dir(other.path());
        assert!(selected.configure(&mut cmd, runner, true, Some(3)).is_err());
        assert_eq!(cmd.get_args().count(), 0);
        cmd.current_dir(project.path());
        selected.configure(&mut cmd, runner, true, Some(3))?;
        let mut expected = vec![runner.as_os_str().to_owned(), "run".into()];
        expected.extend(files.iter().map(|name| root.join(name).into_os_string()));
        expected.extend(
            [
                "--project",
                "unit",
                "--maxWorkers=3",
                "--reporter=default",
                "--reporter=json",
            ]
            .map(OsString::from),
        );
        expected.push(
            format!(
                "--outputFile.json={}/.nativebuild/app-files.json",
                root.display()
            )
            .into(),
        );
        assert!(cmd.get_args().eq(expected.iter().map(OsString::as_os_str)));
        Ok(())
    }

    #[test]
    fn checkout_filters_keep_the_report_in_the_private_workspace() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        let snapshot = tempfile::tempdir()?;
        let private = snapshot.path().canonicalize()?;
        let name = "cart.test.ts";
        fs::write(root.join(name), "")?;
        let selected = select_files(&private, Some(&root), &[name.into()])?;
        let mut cmd = Command::new("node");
        cmd.current_dir(&root);
        let runner = Path::new("vitest.mjs");
        assert!(selected
            .configure(&mut cmd, runner, false, Some(2))
            .is_err());
        assert!(cmd.get_args().next().is_none());
        cmd.current_dir(&private);
        selected.configure(&mut cmd, runner, false, Some(2))?;
        assert_eq!(cmd.get_args().nth(2), Some(root.join(name).as_os_str()));
        let output = format!(
            "--outputFile.json={}/.nativebuild/app-files.json",
            private.display()
        );
        assert!(cmd
            .get_args()
            .any(|arg| arg == std::ffi::OsStr::new(&output)));
        assert!(private.join(".nativebuild").is_dir());
        assert!(!root.join(".nativebuild").exists());
        Ok(())
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn checkout_cache_must_rule_out_extra_tests_before_launch() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        let state = tempfile::tempdir()?;
        let snapshot = tempfile::tempdir()?;
        let paths = ["cart.test.ts".to_owned()];
        fs::write(root.join(&paths[0]), "")?;
        let cache = root.join(".next/cache/nativebuild-node");
        let version = cache.join("v26.12.1");
        fs::create_dir_all(&version)?;
        fs::write(version.join("a1b2c3d4"), "")?;
        let mut locked =
            crate::node::app_build::Build::test_checkout(&root, state.path(), snapshot.path())?;
        let files = stage_checkout(snapshot.path(), &root, &paths)?;
        assert_eq!(files.deferred.as_ref(), Some(&cache));
        let mut verify = || -> R<()> {
            let checked = locked.prepare_file_tests()?;
            files.finish_checkout(&root, &paths, checked.as_deref())
        };
        verify()?;
        let duplicate = version.join("CART.test.tsx");
        fs::write(&duplicate, "")?;
        assert!(verify()
            .unwrap_err()
            .to_string()
            .contains("unselected test file"));
        fs::rename(&duplicate, version.join("unrelated.test.tsx"))?;
        verify()?;
        let nested = version.join("nested");
        fs::create_dir(&nested)?;
        fs::write(nested.join(&paths[0]), "")?;
        assert!(verify()
            .unwrap_err()
            .to_string()
            .contains("unselected test file"));
        fs::remove_dir_all(&nested)?;
        symlink(root.join(&paths[0]), &duplicate)?;
        assert!(verify().is_err());
        fs::remove_dir_all(&cache)?;
        assert!(verify().is_err());
        Ok(())
    }

    #[test]
    fn explicit_files_reject_ambiguous_vitest_filters_before_launch() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        let first = "src/foo.test.ts".to_owned();
        fs::create_dir(root.join("src"))?;
        fs::write(root.join(&first), "")?;
        fs::write(root.join("src/foo.test.ts.snap"), "")?;
        for dir in ["node_modules", ".git"] {
            fs::create_dir_all(root.join(dir).join("src"))?;
            fs::write(root.join(dir).join("src/foo.test.tsx"), "")?;
        }
        validate_files(root, std::slice::from_ref(&first))?;
        for other in ["src/foo.test.tsx", "nested/src/FOO.test.ts"] {
            let extra = root.join(other);
            fs::create_dir_all(extra.parent().unwrap())?;
            fs::write(&extra, "")?;
            assert!(validate_files(root, std::slice::from_ref(&first)).is_err());
            validate_files(root, &[first.clone(), other.into()])?;
            fs::remove_file(extra)?;
        }
        fs::write(root.join("src/a.test.mts"), "")?;
        fs::write(root.join("src/a.test.mtsx"), "")?;
        assert!(validate_files(root, &["src/a.test.mts".into()]).is_err());
        assert!(validate_files(root, &["src/a.test.mtsx".into()]).is_err());
        Ok(())
    }

    #[test]
    fn explicit_files_never_accept_aliases_patterns_or_non_source_inputs() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().join("work");
        fs::create_dir_all(root.join("src"))?;
        let valid = "src/ok.test.ts".to_owned();
        fs::write(root.join(&valid), "")?;
        fs::create_dir(root.join("dir.spec.ts"))?;
        symlink("src", root.join("alias"))?;
        symlink(&valid, root.join("link.test.ts"))?;
        fs::write(project.path().join("outside.test.ts"), "")?;
        symlink("../outside.test.ts", root.join("escape.test.ts"))?;
        fs::write(root.join("hard.test.ts"), "")?;
        fs::hard_link(root.join("hard.test.ts"), project.path().join("other"))?;
        let mut cmd = Command::new("node");
        cmd.current_dir(&root);
        let runner = Path::new("vitest.mjs");
        assert!(validate_files(&root, &[]).is_err());
        let selected = validate_files(&root, std::slice::from_ref(&valid))?;
        assert!(selected
            .configure(&mut cmd, runner, false, Some(0))
            .is_err());
        for bad in [
            "--watch.test.ts",
            "src/-flag.spec.ts",
            "src/*.test.ts",
            "?.test.ts",
            "[ab].test.ts",
            "{a,b}.test.ts",
            "@(x).test.ts",
            "a:test.test.ts",
            ".hidden/case.test.ts",
            ".nativebuild/a.test.ts",
            "node_modules/a.test.ts",
            ".next/a.test.ts",
            "dist/a.test.ts",
            "service-account.json/a.test.ts",
            "src/plain.ts",
            "src/bad.spec.txt",
            "test.ts",
        ] {
            let path = root.join(bad);
            fs::create_dir_all(path.parent().unwrap())?;
            fs::write(path, "")?;
            assert!(validate_files(&root, &[bad.into()]).is_err(), "{bad}");
        }
        for bad in [
            "",
            &valid,
            "./src/ok.test.ts",
            "src/../src/ok.test.ts",
            "src//ok.test.ts",
            "src/ok.test.ts/",
            "src\\ok.test.ts",
            "../outside.test.ts",
            "missing.test.ts",
            "dir.spec.ts",
            "alias/ok.test.ts",
            "link.test.ts",
            "escape.test.ts",
            "hard.test.ts",
        ] {
            assert!(
                validate_files(&root, &[valid.clone(), bad.into()]).is_err(),
                "{bad}"
            );
        }
        assert!(
            validate_files(&root, &[root.join(&valid).to_string_lossy().into_owned()]).is_err()
        );
        symlink(&root, project.path().join("work-link"))?;
        assert!(validate_files(&project.path().join("work-link"), &[valid]).is_err());
        assert_eq!(cmd.get_args().count(), 0);
        Ok(())
    }

    #[test]
    fn first_failure_is_private_bounded_and_stderr_only() -> R<()> {
        let project = tempfile::tempdir()?;
        let work = project.path().join("work");
        fs::create_dir_all(work.join(".nativebuild"))?;
        let mut cmd = Command::new("node");
        cmd.current_dir(&work).args([
            "--input-type=module",
            "-e",
            r#"
                import { pathToFileURL } from "node:url";
                const path = process.argv[1].slice("--reporter=".length);
                const { default: Reporter } = await import(pathToFileURL(path));
                const reporter = new Reporter();
                reporter.onTestCaseResult({result: () => ({state: "passed"})});
                const test = {
                    module: {relativeModuleId: "cart.mjs"},
                    fullName: "bad\n\x1b\x9b\u202e",
                    result: () => ({state: "failed", errors: [{message: "x".repeat(1024)}]})
                };
                reporter.onTestCaseResult(test);
                reporter.onTestCaseResult(test);
            "#,
            "--",
        ]);
        configure_first_failure(&mut cmd)?;
        assert!(configure_first_failure(&mut cmd).is_err());
        let output = cmd.current_dir(project.path()).output()?;
        assert!(output.status.success(), "{output:?}");
        assert!(output.stdout.is_empty());
        assert_eq!(
            String::from_utf8(output.stderr)?,
            format!(
                "NB_FAIL [\"cart.mjs\",\"bad\\n\\u001b\u{fffd}\u{fffd}\",\"{}\"]\n",
                "x".repeat(512)
            )
        );
        Ok(())
    }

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
