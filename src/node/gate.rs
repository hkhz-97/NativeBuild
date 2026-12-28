//! Accept results from this invocation only. A passing subset cannot certify the suite.
use crate::R;
use nix::fcntl::{openat, OFlag};
use nix::sys::stat::Mode;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::HashSet;
use std::fs;
use std::io::Read;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::LazyLock;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, PartialEq, Clone)]
pub struct Profile {
    pub pin: String,
    pub minimum: u64,
}

impl Profile {
    pub fn from_manifest(pkg: &Value) -> R<Option<Self>> {
        let Some(config) = pkg["nativebuild"].get("vitest") else {
            return Ok(None);
        };
        let minimum = config["minimumTests"]
            .as_u64()
            .filter(|n| *n > 0)
            .ok_or("nativebuild.vitest.minimumTests must be a positive integer")?;
        let pin = pkg["devDependencies"]["vitest"]
            .as_str()
            .ok_or("Pin Vitest in devDependencies")?;
        if pin.split('.').count() != 3
            || !pin
                .split('.')
                .all(|n| n.parse::<u32>().is_ok_and(|v| v.to_string() == n))
        {
            return Err("Expected an exact Vitest version".into());
        }
        Ok(Some(Self {
            pin: pin.to_owned(),
            minimum,
        }))
    }

    pub fn check_install(&self, work: &Path) -> R<()> {
        let installed: Value =
            serde_json::from_slice(&fs::read(work.join("node_modules/vitest/package.json"))?)?;
        if installed["name"] != "vitest" || installed["version"] != self.pin {
            return Err("Installed Vitest does not match the project pin".into());
        }
        Ok(())
    }
}

fn now() -> R<u64> {
    Ok(SystemTime::now()
        .duration_since(UNIX_EPOCH)?
        .as_millis()
        .try_into()?)
}

pub struct Report {
    path: PathBuf,
    directory: fs::File,
    test_root: PathBuf,
    expected_files: Option<Vec<String>>,
    start: u64,
}

fn fingerprint(lines: &[String]) -> String {
    let mut sorted: Vec<_> = lines.iter().map(String::as_str).collect();
    sorted.sort_unstable();
    format!("{:x}", Sha256::digest(sorted.join("\n")))
}

impl Report {
    pub fn begin(work: &Path, file: &str) -> R<Self> {
        if Path::new(file).file_name() != Some(file.as_ref()) {
            return Err("Expected a single report filename".into());
        }
        if !work.symlink_metadata()?.is_dir() {
            return Err("Expected a private report workspace".into());
        }
        let dir = work.canonicalize()?.join(".nativebuild");
        if !dir.try_exists()? {
            fs::create_dir(&dir)?;
        }
        let path = dir.join(file);
        let directory = Self::open_directory(&dir)?;
        if !matches!(path.symlink_metadata(), Err(e) if e.kind() == std::io::ErrorKind::NotFound) {
            return Err("Expected a fresh report path".into());
        }
        Ok(Self {
            path,
            directory,
            test_root: work.to_owned(),
            expected_files: None,
            start: now()?,
        })
    }

    // Live verification writes its report in the private snapshot but runs tests in the checkout.
    pub(super) fn set_test_root(&mut self, root: &Path) {
        self.test_root = root.to_owned();
    }

    pub(super) fn expect_files(&mut self, files: Vec<String>) {
        self.expected_files = Some(files);
    }

    fn open_directory(dir: &Path) -> R<fs::File> {
        #[cfg(target_os = "macos")]
        let flags = nix::libc::O_NOFOLLOW_ANY;
        #[cfg(not(target_os = "macos"))]
        let flags = {
            if dir.canonicalize()? != dir {
                return Err("Task replaced its report directory".into());
            }
            nix::libc::O_NOFOLLOW
        };
        Ok(fs::File::options()
            .read(true)
            .custom_flags(flags | nix::libc::O_DIRECTORY | nix::libc::O_NONBLOCK)
            .open(dir)?)
    }

    fn read(&self) -> R<Value> {
        let current = Self::open_directory(self.path.parent().unwrap())?.metadata()?;
        let original = self.directory.metadata()?;
        if (current.dev(), current.ino()) != (original.dev(), original.ino()) {
            return Err("Task replaced its report directory".into());
        }
        // A concurrent rename cannot redirect the read away from the original directory.
        let descriptor = openat(
            &self.directory,
            self.path.file_name().unwrap(),
            OFlag::O_RDONLY | OFlag::O_CLOEXEC | OFlag::O_NOFOLLOW | OFlag::O_NONBLOCK,
            Mode::empty(),
        )
        .map_err(|_| "Task did not write its report")?;
        let mut file = fs::File::from(descriptor);
        let meta = file.metadata()?;
        if !meta.is_file() || meta.nlink() != 1 || meta.len() > 32 * 1024 * 1024 {
            return Err("Expected a private regular report up to 32 MiB".into());
        }
        let mut bytes = vec![0; meta.len() as usize];
        file.read_exact(&mut bytes)?;
        let after = file.metadata()?;
        if after.len() != meta.len()
            || after.nlink() != 1
            || after.modified()? != meta.modified()?
            || (after.ctime(), after.ctime_nsec()) != (meta.ctime(), meta.ctime_nsec())
        {
            return Err("Task report changed during validation".into());
        }
        let r: Value = serde_json::from_slice(&bytes)?;
        let start = r["startTime"].as_u64().ok_or("Missing report start time")?;
        if start < self.start || start > now()? {
            return Err("Stale task report".into());
        }
        Ok(r)
    }

    /// Application suites can intentionally skip tests. Keep the fixture gate
    /// separate: it requires every single assertion to have passed.
    pub fn counts(&self, success: bool) -> R<Value> {
        let r = self.read()?;
        let files = r["testResults"]
            .as_array()
            .ok_or("Missing Vitest file results")?;
        // Vitest filters can match more files than requested. Compare the raw
        // absolute names before path parsing can normalize aliases or separators.
        if let Some(expected) = &self.expected_files {
            let mut remaining: HashSet<_> = expected.iter().map(String::as_str).collect();
            if files.is_empty()
                || files.len() != expected.len()
                || !files.iter().all(|file| {
                    file["name"]
                        .as_str()
                        .is_some_and(|name| remaining.remove(name))
                })
            {
                return Err(
                    "Vitest must report each selected file exactly once and no others".into(),
                );
            }
        }
        let count = |key: &str| r[key].as_u64().ok_or("Missing Vitest count");
        let suites = count("numTotalTestSuites")?;
        let failed_suites = count("numFailedTestSuites")?;
        let passed_suites = count("numPassedTestSuites")?;
        let pending_suites = count("numPendingTestSuites")?;
        let passing_files = files.iter().filter(|f| f["status"] == "passed").count();
        let failed_files = files.iter().filter(|f| f["status"] == "failed").count();
        // A run with no matching files can fail without a failed suite.
        // Vitest includes nested describe blocks in its suite count.
        if r["success"] != success
            || (!files.is_empty()
                && (success != (failed_suites == 0) || success != (failed_files == 0)))
            || failed_suites < failed_files as u64
            || suites < files.len() as u64
            || files.is_empty() && suites != 0
            || passed_suites < passing_files as u64
            || success && r["snapshot"]["failure"] == true
            || passed_suites
                .checked_add(pending_suites)
                .and_then(|n| n.checked_add(failed_suites))
                != Some(suites)
        {
            return Err("Vitest failed or reported inconsistent suite counts".into());
        }
        let root = self.test_root.canonicalize()?;
        static UUID_V4: LazyLock<regex::Regex> = LazyLock::new(|| {
            regex::Regex::new(
                r"(?i-u)\b[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b",
            )
            .unwrap()
        });
        let mut identities = Vec::new();
        let mut empty = Vec::new();
        let mut nonpassing = Vec::new();
        let mut masked = Vec::new();
        let (mut passed, mut failed, mut skipped, mut todo) = (0u64, 0u64, 0u64, 0u64);
        for file in files {
            if !matches!(
                file["status"].as_str(),
                Some("passed" | "failed" | "skipped")
            ) {
                return Err("Invalid Vitest file status".into());
            }
            let relative = Path::new(file["name"].as_str().ok_or("Missing Vitest file name")?)
                .strip_prefix(&root)?;
            if relative.as_os_str().is_empty()
                || !relative
                    .components()
                    .all(|c| matches!(c, std::path::Component::Normal(_)))
            {
                return Err("Expected a Vitest file inside the application".into());
            }
            let file_name = relative.to_str().ok_or("Invalid Vitest file name")?;
            let assertions = file["assertionResults"]
                .as_array()
                .ok_or("Missing Vitest assertions")?;
            // A teardown can fail after every assertion in the file passed.
            if file["status"] != "passed" {
                nonpassing.push(serde_json::to_string(&(file_name, &file["status"]))?);
            }
            // Failed collection or a skipped file can leave no test names to compare.
            if assertions.is_empty() {
                empty.push(serde_json::to_string(&(file_name, &file["status"]))?);
            }
            for test in assertions {
                let title = test["fullName"]
                    .as_str()
                    .ok_or("Missing Vitest test name")?;
                // Only compile the diagnostic pattern if a title could contain a v4 UUID.
                if title.len() >= 36 && title.contains("-4") && UUID_V4.is_match(title) {
                    let parts: Vec<_> = UUID_V4.split(title).collect();
                    let row = serde_json::to_string(&(file_name, parts, &test["status"]))?;
                    masked.push((identities.len(), row));
                }
                identities.push(serde_json::to_string(&(file_name, title, &test["status"]))?);
                match test["status"].as_str() {
                    Some("passed") if file["status"] != "skipped" => passed += 1,
                    Some("failed") if file["status"] == "failed" => failed += 1,
                    Some("skipped") => skipped += 1,
                    Some("todo") => todo += 1,
                    _ => return Err("Invalid or unfinished Vitest assertion".into()),
                }
            }
        }
        let total = passed + failed + skipped + todo;
        if count("numPassedTests")? != passed
            || count("numFailedTests")? != failed
            || count("numPendingTests")? != skipped
            || count("numTodoTests")? != todo
            || count("numTotalTests")? != total
        {
            return Err("Inconsistent Vitest assertion counts".into());
        }
        // Compare coverage without storing source paths, titles or test logs.
        let mut result = serde_json::json!({
            "identity_sha256":fingerprint(&identities),
            "pending_suites":pending_suites,
            "skipped_files":files.len()-passing_files-failed_files,
            "passed":passed, "skipped":skipped, "todo":todo,
            "failed":failed, "total":total, "files":files.len()
        });
        if !nonpassing.is_empty() {
            result["nonpassing_files_sha256"] = fingerprint(&nonpassing).into();
        }
        if !empty.is_empty() {
            result["empty_files_sha256"] = fingerprint(&empty).into();
        }
        if !masked.is_empty() {
            result["uuid_v4_titles"] = masked.len().into();
            for (index, row) in masked {
                identities[index] = row;
            }
            result["identity_without_uuid_v4_sha256"] = fingerprint(&identities).into();
        }
        Ok(result)
    }

    pub fn tests(&self, minimum: u64) -> R<u64> {
        let r = self.read()?;
        let total = r["numTotalTests"].as_u64().ok_or("Missing test count")?;
        if r["success"] != true
            || r["numFailedTests"] != 0
            || r["numFailedTestSuites"] != 0
            || r["numPassedTests"] != total
            || total < minimum
        {
            return Err(format!(
                "Vitest did not pass all tests (total {total}, required {minimum})"
            )
            .into());
        }
        let mut passed = 0;
        for suite in r["testResults"]
            .as_array()
            .ok_or("Missing Vitest suite results")?
        {
            let assertions = suite["assertionResults"]
                .as_array()
                .ok_or("Missing test results")?;
            if suite["status"] != "passed" || assertions.iter().any(|a| a["status"] != "passed") {
                return Err("Vitest contains unsuccessful results".into());
            }
            passed += assertions.len() as u64;
        }
        if passed != total {
            return Err("Inconsistent Vitest test count".into());
        }
        Ok(total)
    }

    pub fn integration(&self) -> R<u64> {
        let r = self.read()?;
        if r["passed"] != true || r["migrations"].as_u64().unwrap_or_default() == 0 {
            return Err("Migration or integration check did not pass".into());
        }
        Ok(r["tests"]
            .as_u64()
            .filter(|n| *n > 0)
            .ok_or("Missing integration tests")?)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::os::unix::fs::symlink;

    #[test]
    fn report_requires_a_private_file_in_the_original_directory() -> R<()> {
        let project = tempfile::tempdir()?;
        let work = project.path().join("work");
        fs::create_dir(&work)?;
        assert!(Report::begin(&work, "../other.json").is_err());
        let report = Report::begin(&work, "vitest.json")?;
        fs::File::create(&report.path)?.set_len(32 * 1024 * 1024 + 1)?;
        assert!(report.read().unwrap_err().to_string().contains("32 MiB"));
        fs::remove_file(&report.path)?;
        let valid = json!({"startTime":report.start,"success":true,"numFailedTests":0,
            "numFailedTestSuites":0,"numTotalTests":1,"numPassedTests":1,
            "testResults":[{"status":"passed","assertionResults":[{"status":"passed"}]}]});
        let source = project.path().join("source.json");
        fs::write(&source, valid.to_string())?;
        fs::hard_link(&source, &report.path)?;
        assert!(report.tests(1).is_err());
        fs::remove_file(&report.path)?;
        symlink(&source, &report.path)?;
        assert!(report.tests(1).is_err());
        fs::remove_file(&report.path)?;
        fs::rename(&source, &report.path)?;
        assert_eq!(report.tests(1)?, 1);

        let dir = work.join(".nativebuild");
        let moved = project.path().join("moved");
        fs::rename(&dir, &moved)?;
        symlink(&moved, &dir)?;
        assert!(report.tests(1).is_err());
        fs::remove_file(&dir)?;
        fs::create_dir(&dir)?;
        fs::write(&report.path, valid.to_string())?;
        assert!(report.tests(1).is_err());
        fs::remove_dir_all(&dir)?;
        fs::rename(&moved, &dir)?;
        assert_eq!(report.tests(1)?, 1);

        fs::rename(&work, &moved)?;
        symlink(&moved, &work)?;
        assert!(report.tests(1).is_err());
        Ok(())
    }

    #[test]
    fn file_filters_require_an_exact_set_on_success_and_failure_without_changing_counts() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path().canonicalize()?;
        let selected = ["a.test.ts".to_owned(), "b.spec.mjs".to_owned()];
        for path in &selected {
            fs::write(root.join(path), "")?;
        }
        let ordinary = Report::begin(&root, "app-all.json")?;
        let mut cmd = std::process::Command::new("node");
        cmd.current_dir(&root);
        let report = crate::node::app_vitest::select_files(&root, None, &selected)?.configure(
            &mut cmd,
            Path::new("vitest.mjs"),
            false,
            None,
        )?;
        let a = root.join(&selected[0]);
        let b = root.join(&selected[1]);
        let c = root.join("extra.test.js");
        let alias = root.join("./b.spec.mjs");
        for success in [true, false] {
            let check = |paths: &[&Path]| -> R<Value> {
                let status = if success { "passed" } else { "failed" };
                let passed = if success { paths.len() } else { 0 };
                let failed = paths.len() - passed;
                let files: Vec<_> = paths
                    .iter()
                    .map(|name| {
                        json!({
                            "name": name, "status": status,
                            "assertionResults": [{"fullName":"selected", "status":status}]
                        })
                    })
                    .collect();
                let data = json!({
                    "startTime":report.start, "success":success, "testResults":files,
                    "numTotalTestSuites":paths.len(), "numPassedTestSuites":passed,
                    "numFailedTestSuites":failed, "numPendingTestSuites":0,
                    "numTotalTests":paths.len(), "numPassedTests":passed, "numFailedTests":failed,
                    "numPendingTests":0, "numTodoTests":0
                })
                .to_string();
                fs::write(&ordinary.path, &data)?;
                fs::write(&report.path, data)?;
                let unchanged = ordinary
                    .counts(success)
                    .expect("valid unrestricted Vitest report");
                let counts = report.counts(success)?;
                assert_eq!(counts, unchanged);
                Ok(counts)
            };
            assert_eq!(check(&[&a, &b])?, check(&[&b, &a])?);
            assert!(check(&[]).is_err());
            assert!(check(&[&a]).is_err());
            assert!(check(&[&a, &a]).is_err());
            assert!(check(&[&a, &c]).is_err());
            assert!(check(&[&a, &b, &c]).is_err());
            assert!(check(&[&a, &alias]).is_err());
        }
        Ok(())
    }

    #[test]
    fn profile_uses_the_current_threshold_and_an_exact_pin() -> R<()> {
        let project = tempfile::tempdir()?;
        for (version, minimum, valid) in [
            ("4.1.12", 7, true),
            ("4.1.12", 0, false),
            ("04.1.12", 7, false),
            ("+4.1.12", 7, false),
            ("^4.1.12", 7, false),
        ] {
            let pkg = json!({"devDependencies":{"vitest":version},"nativebuild":{"vitest":{"minimumTests":minimum}}});
            fs::write(project.path().join("package.json"), pkg.to_string())?;
            let manifest = crate::detect::manifest(project.path())?;
            assert_eq!(Profile::from_manifest(&manifest).is_ok(), valid);
        }
        Ok(())
    }

    #[test]
    fn copied_integration_result_cannot_pass_a_new_run() -> R<()> {
        let work = tempfile::tempdir()?;
        let report = Report::begin(work.path(), "integration.json")?;
        let mut r = json!({"startTime":0,"passed":true,"tests":2,"migrations":1});
        fs::write(&report.path, r.to_string())?;
        assert!(report.integration().is_err());
        r["startTime"] = json!(report.start);
        fs::write(&report.path, r.to_string())?;
        assert_eq!(report.integration()?, 2);
        Ok(())
    }

    #[test]
    fn rejects_preexisting_stale_missing_zero_and_inconsistent_results() -> R<()> {
        let work = tempfile::tempdir()?;
        let report = Report::begin(work.path(), "vitest.json")?;
        assert!(report.tests(1).is_err());
        let valid = json!({"startTime":report.start,"success":true,"numFailedTests":0,
            "numFailedTestSuites":0,"numTotalTests":1,"numPassedTests":1,
            "testResults":[{"status":"passed","assertionResults":[{"status":"passed"}]}]});
        fs::write(&report.path, valid.to_string())?;
        assert_eq!(report.tests(1)?, 1);
        assert!(Report::begin(work.path(), "vitest.json").is_err());
        assert!(report.tests(2).is_err());
        for (key, value) in [
            ("startTime", json!(0)),
            ("success", json!(false)),
            ("numPassedTests", json!(0)),
            ("testResults", json!([])),
            ("numFailedTests", json!(1)),
        ] {
            let mut r = valid.clone();
            r[key] = value;
            fs::write(&report.path, r.to_string())?;
            assert!(report.tests(1).is_err());
        }
        let mut empty = valid;
        empty["numTotalTests"] = json!(0);
        empty["numPassedTests"] = json!(0);
        empty["testResults"] = json!([]);
        fs::write(&report.path, empty.to_string())?;
        assert!(report.tests(1).is_err());
        assert_eq!(report.tests(0)?, 0);
        Ok(())
    }

    #[test]
    fn uuid_diagnostic_preserves_files_duplicates_status_and_literal_title_text() -> R<()> {
        let work = tempfile::tempdir()?;
        let report = Report::begin(work.path(), "app.json")?;
        let id = "aabbccdd-0123-4abc-8123-aabbccddeeff";
        let other = "19876543-4321-4FDC-BDDD-DEADBEEFCAFE";
        let literal = format!(
            "x{id} {} {} {id}1",
            id.replace("-4abc", "-5abc"),
            id.replace("-8123", "-0123")
        );
        let title = format!("team {id} → {other}");
        let mut data = json!({"startTime":report.start,"success":true,"numFailedTests":0,
            "numTotalTestSuites":1,"numPassedTestSuites":1,"numPendingTestSuites":0,
            "numFailedTestSuites":0,"numTotalTests":3,"numPassedTests":2,
            "numPendingTests":1,"numTodoTests":0,
            "testResults":[{"name":work.path().canonicalize()?.join(format!("{id}.test.ts")),
                "status":"passed","assertionResults":[
                    {"status":"passed","fullName":title},
                    {"status":"passed","fullName":title},
                    {"status":"skipped","fullName":literal}]}]});
        let counts = |data: &Value| -> R<Value> {
            fs::write(&report.path, data.to_string())?;
            report.counts(true)
        };
        let original = counts(&data)?;
        assert_eq!(original["uuid_v4_titles"], 2);
        assert_eq!(
            original["identity_sha256"],
            "52cf17deb7195b917b1565dd12826adb86de301406341d261fbe4655b17b9d91"
        );
        let masked = "identity_without_uuid_v4_sha256";
        assert_eq!(
            original[masked],
            "a65c378a60b3953e6e46d2a9f8bd5f06dcbd3e916bf7bd58581a1ee0e3cbf4d1"
        );
        data["testResults"][0]["assertionResults"][0]["fullName"] =
            json!(format!("team {other} → {id}"));
        let changed = counts(&data)?;
        assert_ne!(original["identity_sha256"], changed["identity_sha256"]);
        assert_eq!(original[masked], changed[masked]);
        data["testResults"][0]["assertionResults"][0]["fullName"] =
            json!(format!("teams {other} → {id}"));
        assert_ne!(original[masked], counts(&data)?[masked]);
        Ok(())
    }

    #[test]
    fn failed_teardown_preserves_the_file_even_when_every_assertion_passes() -> R<()> {
        let work = tempfile::tempdir()?;
        let report = Report::begin(work.path(), "app.json")?;
        let root = work.path().canonicalize()?;
        let mut data = json!({
            "startTime":report.start,"success":false,
            "numTotalTestSuites":2,"numPassedTestSuites":1,"numPendingTestSuites":0,"numFailedTestSuites":1,
            "numTotalTests":2,"numPassedTests":2,"numPendingTests":0,"numTodoTests":0,"numFailedTests":0,
            "testResults":[
                {"name":root.join("a.test.ts"),"status":"failed","assertionResults":[{"status":"passed","fullName":"works"}]},
                {"name":root.join("b.test.ts"),"status":"passed","assertionResults":[{"status":"passed","fullName":"works"}]}
            ]
        });
        fs::write(&report.path, data.to_string())?;
        let first = report.counts(false)?;
        data["testResults"][0]["status"] = json!("passed");
        data["testResults"][1]["status"] = json!("failed");
        fs::write(&report.path, data.to_string())?;
        let second = report.counts(false)?;
        assert_eq!(first["identity_sha256"], second["identity_sha256"]);
        assert_eq!(
            first["nonpassing_files_sha256"],
            format!("{:x}", Sha256::digest(br#"["a.test.ts","failed"]"#))
        );
        assert_ne!(
            first["nonpassing_files_sha256"],
            second["nonpassing_files_sha256"]
        );
        Ok(())
    }

    #[test]
    fn a_failed_collection_can_have_no_assertions_and_still_requires_a_failed_file() -> R<()> {
        let work = tempfile::tempdir()?;
        let report = Report::begin(work.path(), "app.json")?;
        let failure = json!({
            "startTime":report.start,"success":false,
            "numTotalTestSuites":1,"numPassedTestSuites":0,"numPendingTestSuites":0,"numFailedTestSuites":1,
            "numTotalTests":0,"numPassedTests":0,"numPendingTests":0,"numTodoTests":0,"numFailedTests":0,
            "testResults":[{"name":work.path().canonicalize()?.join("a.test.ts"),"status":"failed","assertionResults":[]}]
        });
        fs::write(&report.path, failure.to_string())?;
        let counts = report.counts(false)?;
        assert_eq!(counts["failed"], 0);
        assert_eq!(counts["skipped_files"], 0);
        assert_eq!(
            counts["empty_files_sha256"],
            format!("{:x}", Sha256::digest(br#"["a.test.ts","failed"]"#))
        );
        assert!(report.counts(true).is_err());
        assert!(report.tests(0).is_err());
        for (pointer, value) in [
            ("/numFailedTests", json!(1)),
            ("/numFailedTestSuites", json!(0)),
            ("/numPendingTestSuites", json!(u64::MAX)),
            ("/testResults/0/status", json!("passed")),
            (
                "/testResults/0/name",
                json!(work.path().canonicalize()?.join("../elsewhere.test.ts")),
            ),
        ] {
            let mut r = failure.clone();
            *r.pointer_mut(pointer).unwrap() = value;
            fs::write(&report.path, r.to_string())?;
            assert!(report.counts(false).is_err(), "{pointer}");
        }
        Ok(())
    }

    #[test]
    fn application_counts_reconcile_each_assertion_and_keep_the_fixture_strict() -> R<()> {
        let work = tempfile::tempdir()?;
        let report = Report::begin(work.path(), "app.json")?;
        let valid = json!({"startTime":report.start,"success":true,"numFailedTests":0,
            "numTotalTestSuites":3,"numPassedTestSuites":2,"numPendingTestSuites":1,
            "numFailedTestSuites":0,"numTotalTests":3,"numPassedTests":1,
            "numPendingTests":1,"numTodoTests":1,
            "testResults":[{"name":work.path().canonicalize()?.join("a.test.ts"),"status":"passed","assertionResults":[{"status":"passed","fullName":"one"}]},
                {"name":work.path().canonicalize()?.join("b.test.ts"),"status":"passed","assertionResults":[{"status":"skipped","fullName":"two"},{"status":"todo","fullName":"three"}]}]});
        fs::write(&report.path, valid.to_string())?;
        let counts = report.counts(true)?;
        assert!(counts.get("uuid_v4_titles").is_none());
        assert!(counts.get("identity_without_uuid_v4_sha256").is_none());
        assert_eq!(counts["total"], 3);
        assert_eq!(counts["todo"], 1);
        assert_eq!(counts["skipped"], 1);
        let mut reordered = valid.clone();
        reordered["testResults"].as_array_mut().unwrap().reverse();
        fs::write(&report.path, reordered.to_string())?;
        assert_eq!(report.counts(true)?, counts);
        reordered["testResults"][1]["assertionResults"][0]["fullName"] = json!("different");
        fs::write(&report.path, reordered.to_string())?;
        assert_ne!(report.counts(true)?, counts);
        assert!(report.tests(1).is_err());
        let mut skipped_file = valid.clone();
        skipped_file["testResults"][1]["status"] = json!("skipped");
        fs::write(&report.path, skipped_file.to_string())?;
        assert_eq!(report.counts(true)?["skipped_files"], 1);
        skipped_file["testResults"][1]["assertionResults"] = json!([]);
        skipped_file["numPendingTests"] = json!(0);
        skipped_file["numTodoTests"] = json!(0);
        skipped_file["numTotalTests"] = json!(1);
        fs::write(&report.path, skipped_file.to_string())?;
        let counts = report.counts(true)?;
        assert_eq!(counts["skipped"], 0);
        assert_eq!(counts["pending_suites"], 1);
        assert_eq!(counts["skipped_files"], 1);
        for (pointer, value) in [
            ("/startTime", json!(0)),
            ("/success", json!(false)),
            ("/numPendingTests", json!(0)),
            ("/numTotalTests", json!(0)),
            ("/numPassedTestSuites", json!(3)),
            ("/testResults/1/assertionResults/0/status", json!("pending")),
            ("/testResults/0/status", json!("failed")),
            ("/numTodoTests", json!(0)),
        ] {
            let mut r = valid.clone();
            *r.pointer_mut(pointer).unwrap() = value;
            fs::write(&report.path, r.to_string())?;
            assert!(report.counts(true).is_err(), "{pointer}");
        }
        let mut empty = valid;
        empty["testResults"] = json!([]);
        for k in [
            "numTotalTestSuites",
            "numPassedTestSuites",
            "numPendingTestSuites",
            "numTotalTests",
            "numPassedTests",
            "numPendingTests",
            "numTodoTests",
        ] {
            empty[k] = json!(0);
        }
        fs::write(&report.path, empty.to_string())?;
        assert_eq!(report.counts(true)?["total"], 0);
        // Without --passWithNoTests, the same selection exits nonzero.
        empty["success"] = json!(false);
        fs::write(&report.path, empty.to_string())?;
        assert!(report.counts(true).is_err());
        let counts = report.counts(false)?;
        assert_eq!(counts["files"], 0);
        assert_eq!(counts["total"], 0);
        assert!(counts.get("nonpassing_files_sha256").is_none());
        empty["numTotalTestSuites"] = json!(1);
        empty["numFailedTestSuites"] = json!(1);
        fs::write(&report.path, empty.to_string())?;
        assert!(report.counts(false).is_err());
        Ok(())
    }
}
