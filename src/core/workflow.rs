use crate::{detect, R};
use serde_json::{json, Value};
use std::collections::BTreeSet;
use std::path::Path;

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Verification {
    Sqlite,
    Application,
    Preflight,
    Database,
    Workflow,
}

pub(super) fn preflight_overlap(tasks: &Value, scheduler: &Value, project: &Value) -> bool {
    let shared = tasks["typecheck"]["exclusive"]
        .as_array()
        .is_some_and(|keys| {
            ["lint", "test"].iter().any(|&name| {
                tasks[name]["exclusive"]
                    .as_array()
                    .is_some_and(|other| keys.iter().any(|key| other.contains(key)))
            })
        });
    scheduler["enabled"] == true
        && scheduler["strategy"] == "static"
        && scheduler["max_concurrent"].as_u64().unwrap() >= 2
        && project["max_concurrent"].as_u64().unwrap() >= 2
        && !shared
}

impl Verification {
    // Read only the shape before admission. Recheck against the actual job
    // prepared from the approved snapshot before executing a child.
    pub fn preview(root: &Path, task: &str) -> R<Self> {
        if task == crate::node::app::PREFLIGHT_TASK {
            return Ok(Self::Preflight);
        }
        let manifest = detect::manifest(root)?;
        let scripts = &manifest["scripts"];
        Ok(
            if task == "verify" && manifest["nativebuild"].get("workflow").is_some() {
                Self::Workflow
            } else if task == "verify" && detect::sqlite_enabled(root, &manifest)? {
                Self::Sqlite
            } else if scripts["test"].as_str().map(str::trim) == Some("vitest run")
                && scripts.get("db:migrate").is_some()
            {
                Self::Database
            } else {
                Self::Application
            },
        )
    }

    pub fn stages(self) -> &'static [&'static str] {
        match self {
            Self::Sqlite => &["journey", "routes"],
            Self::Workflow => &[
                "migrate", "ready", "restart", "test", "worker", "output", "cleanup",
            ],
            Self::Application => &["lint", "typecheck", "test", "build"],
            Self::Preflight => &["lint", "typecheck", "test"],
            Self::Database => &["lint", "typecheck", "integration", "build"],
        }
    }

    pub fn reserve(self, tasks: &Value, parent: &mut Value, sources: &mut Value) {
        let mut keys = BTreeSet::new();
        let mut memory = 0;
        let mut parallel_memory = 0;
        let mut workers = parent["max_workers"].as_u64().unwrap();
        // An integration stage runs the test suite against a migrated DB.
        let policies = self
            .stages()
            .iter()
            .copied()
            .chain((self == Self::Database).then_some("test"))
            .chain((self == Self::Workflow).then_some("integration"));
        for name in policies {
            let child = &tasks[name];
            if let Some(list) = child["exclusive"].as_array() {
                keys.extend(list.iter().filter_map(Value::as_str));
            }
            if let Some(cap) = child["max_workers"].as_u64() {
                workers = workers.min(cap);
            }
            let default = if name == "typecheck" { 256 } else { 1024 };
            let estimate = child["estimated_memory_mib"].as_u64().unwrap_or(default);
            if name == "typecheck" && parent["preflight_overlap"] == true {
                parallel_memory = estimate;
            } else {
                memory = memory.max(estimate);
            }
        }
        parent["workflow_stages"] = json!(self.stages());
        if !keys.is_empty() {
            keys.extend(
                tasks["verify"]["exclusive"]
                    .as_array()
                    .into_iter()
                    .flatten()
                    .filter_map(Value::as_str),
            );
            parent["exclusive"] = json!(keys);
            sources["task.exclusive"] = json!("workflow");
        }
        if parent["max_workers"] != workers {
            parent["max_workers"] = json!(workers);
            sources["task.max_workers"] = json!("workflow");
        }
        // Keep the full-check default when the parent has no explicit estimate.
        // The adaptive planner takes the maximum of that and this floor.
        parent["stage_memory_mib"] = json!(memory + parallel_memory);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn database_inherits_both_test_policies_and_uses_peak_memory() {
        let tasks = json!({
            "verify":{"exclusive":["assets"]},
            "lint":{"exclusive":["assets","lint"]},
            "integration":{"exclusive":["db"],"max_workers":3,"estimated_memory_mib":1024},
            "test":{"exclusive":["shared"],"max_workers":2,"estimated_memory_mib":2048},
            "build":{"estimated_memory_mib":800}
        });
        let mut request = json!({"max_workers":4,"priority":"low"});
        Verification::Database.reserve(&tasks, &mut request, &mut json!({}));
        assert_eq!(
            request["exclusive"],
            json!(["assets", "db", "lint", "shared"])
        );
        assert_eq!(request["max_workers"], 2);
        assert_eq!(request["stage_memory_mib"], 2048);
        assert_eq!(request["priority"], "low");
    }

    #[test]
    fn workflow_preview_matches_the_actual_sqlite_variant() -> R<()> {
        let project = tempfile::tempdir()?;
        let root = project.path();
        std::fs::write(
            root.join("package.json"),
            r#"{"nativebuild":{"sqlite":"web.mjs"}}"#,
        )?;
        assert_eq!(
            Verification::preview(root, "verify")?,
            Verification::Application
        );
        std::fs::write(root.join("web.mjs"), "")?;
        std::fs::write(root.join(".node-version"), "26.12.1")?;
        assert_eq!(Verification::preview(root, "verify")?, Verification::Sqlite);
        assert_eq!(
            Verification::preview(root, "verify-threads")?,
            Verification::Application
        );
        Ok(())
    }

    #[test]
    fn sqlite_ignores_application_resources() {
        let mut request = json!({"max_workers":4});
        Verification::Sqlite.reserve(
            &json!({"journey":{"exclusive":["local"]},
            "build":{"exclusive":["remote"]},"test":{"max_workers":1}}),
            &mut request,
            &mut json!({}),
        );
        assert_eq!(request["max_workers"], 4);
        assert_eq!(request["exclusive"], json!(["local"]));
    }
}
