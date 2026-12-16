//! Accept results from this invocation only. A passing subset cannot certify the suite.
use crate::R;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, PartialEq, Clone)]
pub struct Profile {
    pub pin: String,
    pub minimum: u64,
}

impl Profile {
    pub fn read(work: &Path) -> R<Option<Self>> {
        let pkg = crate::detect::manifest(work)?;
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
    start: u64,
}

fn fingerprint(lines: &[String]) -> String {
    let mut sorted: Vec<_> = lines.iter().map(String::as_str).collect();
    sorted.sort_unstable();
    format!("{:x}", Sha256::digest(sorted.join("\n")))
}

impl Report {
    pub fn begin(work: &Path, file: &str) -> R<Self> {
        let dir = work.join(".nativebuild");
        if !dir.try_exists()? {
            fs::create_dir(&dir)?;
        }
        let path = dir.join(file);
        if !dir.symlink_metadata()?.is_dir() || path.symlink_metadata().is_ok() {
            return Err("Expected a fresh report path".into());
        }
        Ok(Self {
            path,
            start: now()?,
        })
    }

    fn read(&self) -> R<Value> {
        let meta = self
            .path
            .symlink_metadata()
            .map_err(|_| "Task did not write its report")?;
        if !meta.is_file()
            || meta.len() > 32 * 1024 * 1024
            || !self.path.parent().unwrap().symlink_metadata()?.is_dir()
        {
            return Err("Expected a regular report up to 32 MiB".into());
        }
        let r: Value = serde_json::from_slice(&fs::read(&self.path)?)?;
        let start = r["startTime"].as_u64().ok_or("Missing report start time")?;
        if start < self.start || start > now()? {
            return Err("Stale task report".into());
        }
        Ok(r)
    }

    /// Application suites can intentionally skip tests. Keep the fixture gate
    /// separate: it requires every single assertion to have passed.
    pub fn counts(&self) -> R<Option<Value>> {
        let r = self.read()?;
        let files = r["testResults"]
            .as_array()
            .ok_or("Missing Vitest file results")?;
        let count = |key: &str| r[key].as_u64().ok_or("Missing Vitest count");
        let suites = count("numTotalTestSuites")?;
        let passing_files = files.iter().filter(|f| f["status"] == "passed").count();
        // Vitest includes nested describe blocks in its suite count.
        if r["success"] != true
            || count("numFailedTests")? != 0
            || count("numFailedTestSuites")? != 0
            || suites < files.len() as u64
            || files.is_empty() && suites != 0
            || count("numPassedTestSuites")? < passing_files as u64
            || r["snapshot"]["failure"] == true
            || count("numPassedTestSuites")?.checked_add(count("numPendingTestSuites")?)
                != Some(suites)
        {
            return Err("Vitest failed or reported inconsistent suite counts".into());
        }
        let root = self
            .path
            .parent()
            .and_then(Path::parent)
            .ok_or("Missing application root")?
            .canonicalize()?;
        let uuid_v4 = regex::Regex::new(
            r"(?i-u)\b[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b",
        )?;
        let mut identities = Vec::new();
        let mut masked = Vec::new();
        let (mut passed, mut skipped, mut todo) = (0u64, 0u64, 0u64);
        for file in files {
            if file["status"] != "passed" && file["status"] != "skipped" {
                return Err("Unsuccessful Vitest file".into());
            }
            let file_name = Path::new(file["name"].as_str().ok_or("Missing Vitest file name")?)
                .strip_prefix(&root)?
                .to_str()
                .ok_or("Invalid Vitest file name")?;
            for test in file["assertionResults"]
                .as_array()
                .ok_or("Missing Vitest assertions")?
            {
                let title = test["fullName"]
                    .as_str()
                    .ok_or("Missing Vitest test name")?;
                if uuid_v4.is_match(title) {
                    let parts: Vec<_> = uuid_v4.split(title).collect();
                    let row = serde_json::to_string(&(file_name, parts, &test["status"]))?;
                    masked.push((identities.len(), row));
                }
                identities.push(serde_json::to_string(&(file_name, title, &test["status"]))?);
                match test["status"].as_str() {
                    Some("passed") if file["status"] == "passed" => passed += 1,
                    Some("skipped") => skipped += 1,
                    Some("todo") => todo += 1,
                    _ => return Err("Failed or unfinished Vitest assertion".into()),
                }
            }
        }
        let total = passed + skipped + todo;
        if count("numPassedTests")? != passed
            || count("numPendingTests")? != skipped
            || count("numTodoTests")? != todo
            || count("numTotalTests")? != total
        {
            return Err("Inconsistent Vitest assertion counts".into());
        }
        if passed == 0 {
            return Ok(None);
        }
        // Compare coverage without storing source paths, titles or test logs.
        let mut result = serde_json::json!({
            "identity_sha256":fingerprint(&identities),
            "pending_suites":count("numPendingTestSuites")?,
            "skipped_files":files.len()-passing_files,
            "passed":passed, "skipped":skipped, "todo":todo,
            "failed":0, "total":total, "files":files.len()
        });
        if !masked.is_empty() {
            result["uuid_v4_titles"] = masked.len().into();
            for (index, row) in masked {
                identities[index] = row;
            }
            result["identity_without_uuid_v4_sha256"] = fingerprint(&identities).into();
        }
        Ok(Some(result))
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
            assert_eq!(Profile::read(project.path()).is_ok(), valid);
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
            Ok(report.counts()?.unwrap())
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
        let counts = report.counts()?.unwrap();
        assert!(counts.get("uuid_v4_titles").is_none());
        assert!(counts.get("identity_without_uuid_v4_sha256").is_none());
        assert_eq!(counts["total"], 3);
        assert_eq!(counts["todo"], 1);
        assert_eq!(counts["skipped"], 1);
        let mut reordered = valid.clone();
        reordered["testResults"].as_array_mut().unwrap().reverse();
        fs::write(&report.path, reordered.to_string())?;
        assert_eq!(report.counts()?.unwrap(), counts);
        reordered["testResults"][1]["assertionResults"][0]["fullName"] = json!("different");
        fs::write(&report.path, reordered.to_string())?;
        assert_ne!(report.counts()?.unwrap(), counts);
        assert!(report.tests(1).is_err());
        let mut skipped_file = valid.clone();
        skipped_file["testResults"][1]["status"] = json!("skipped");
        fs::write(&report.path, skipped_file.to_string())?;
        assert_eq!(report.counts()?.unwrap()["skipped_files"], 1);
        skipped_file["testResults"][1]["assertionResults"] = json!([]);
        skipped_file["numPendingTests"] = json!(0);
        skipped_file["numTodoTests"] = json!(0);
        skipped_file["numTotalTests"] = json!(1);
        fs::write(&report.path, skipped_file.to_string())?;
        let counts = report.counts()?.unwrap();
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
            assert!(report.counts().is_err(), "{pointer}");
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
        assert!(report.counts()?.is_none());
        Ok(())
    }
}
