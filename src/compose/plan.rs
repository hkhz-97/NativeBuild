use super::{identifier, issue, Files, Issue, Model, Options};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Default)]
pub(super) struct Review {
    pub issues: BTreeSet<Issue>,
    pub approvals: BTreeSet<&'static str>,
    pub missing: BTreeSet<&'static str>,
    pub ports: BTreeMap<u64, Issue>,
    pub aliases: BTreeMap<(String, String), Issue>,
}

impl Model {
    fn select(&self, options: &Options, issues: &mut BTreeSet<Issue>) -> BTreeSet<String> {
        let mut profiles = BTreeSet::new();
        for profile in &options.profiles {
            if profile != "*" && !identifier(profile) {
                issues.insert(issue("<selection>", None, "profiles", "invalid_profile"));
            }
            profiles.insert(profile.as_str());
        }
        let mut pending = BTreeSet::new();
        for name in &options.services {
            if let Some(service) = self.services.get(name) {
                profiles.extend(service.list("profiles").iter().filter_map(Value::as_str));
                pending.insert(name.clone());
            } else {
                issues.insert(issue(
                    "<selection>",
                    Some(name),
                    "services",
                    "unknown_service",
                ));
            }
        }
        let enabled = |name: &str| {
            let list = self.services[name].list("profiles");
            list.is_empty()
                || profiles.contains("*")
                || list.iter().any(|v| {
                    v.as_str()
                        .is_none_or(|s| !identifier(s) || profiles.contains(s))
                })
        };
        if options.services.is_empty() {
            pending.extend(self.services.keys().filter(|name| enabled(name)).cloned());
        }
        let mut selected = BTreeSet::new();
        while let Some(name) = pending.pop_first() {
            if !selected.insert(name.clone()) {
                continue;
            }
            let service = &self.services[&name];
            for (dep, setting) in service.entries("depends_on") {
                let field = format!("depends_on.{dep}");
                if !self.services.contains_key(dep) {
                    issues.insert(service.problem(&field, "undefined_service"));
                } else if !enabled(dep) {
                    issues.insert(service.problem(&field, "inactive_dependency"));
                } else {
                    pending.insert(dep.clone());
                    let other = &self.services[dep].data;
                    if setting["condition"] == "service_healthy"
                        && other
                            .get("healthcheck")
                            .is_some_and(|h| h["disable"] == true || h["test"] == json!(["NONE"]))
                    {
                        issues.insert(service.problem(&field, "healthcheck_disabled"));
                    }
                    if setting["condition"] == "service_completed_successfully"
                        && other.get("restart").is_some_and(|r| r != "no")
                    {
                        issues.insert(service.problem(&field, "conflicting_restart"));
                    }
                }
            }
        }
        selected
    }

    fn order<'a>(
        &'a self,
        selected: &'a BTreeSet<String>,
        issues: &mut BTreeSet<Issue>,
    ) -> Vec<&'a str> {
        let mut waiting = BTreeMap::new();
        let mut dependents: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
        let mut ready = BTreeSet::new();
        for name in selected {
            let mut count = 0usize;
            for (dep, _) in self.services[name].entries("depends_on") {
                if selected.contains(dep) {
                    dependents.entry(dep).or_default().push(name);
                    count += 1;
                }
            }
            if count == 0 {
                ready.insert(name.as_str());
            }
            waiting.insert(name.as_str(), count);
        }
        let mut order = Vec::new();
        while let Some(name) = ready.pop_first() {
            order.push(name);
            for child in dependents.remove(name).unwrap_or_default() {
                let count = waiting.get_mut(child).unwrap();
                *count -= 1;
                if *count == 0 {
                    ready.insert(child);
                }
            }
        }
        if order.len() != selected.len() {
            self.report_cycles(&dependents, issues);
            order.clear();
        }
        order
    }

    // Kahn's residual also includes consumers waiting on a cycle. Two iterative
    // DFS passes identify the edges inside each strongly connected component.
    fn report_cycles<'a>(
        &'a self,
        dependents: &BTreeMap<&'a str, Vec<&'a str>>,
        issues: &mut BTreeSet<Issue>,
    ) {
        let mut visited = BTreeSet::new();
        let mut finished = Vec::new();
        for &root in dependents.keys() {
            let mut stack = vec![(root, false)];
            while let Some((name, returning)) = stack.pop() {
                if returning {
                    finished.push(name);
                } else if visited.insert(name) {
                    stack.push((name, true));
                    if let Some(children) = dependents.get(name) {
                        stack.extend(children.iter().map(|&child| (child, false)));
                    }
                }
            }
        }
        for root in finished.into_iter().rev() {
            let mut component = BTreeSet::new();
            let mut stack = vec![root];
            while let Some(name) = stack.pop() {
                if visited.remove(name) {
                    component.insert(name);
                    stack.extend(
                        self.services[name]
                            .entries("depends_on")
                            .map(|(dep, _)| dep.as_str()),
                    );
                }
            }
            for name in &component {
                let service = &self.services[*name];
                for (dep, _) in service.entries("depends_on") {
                    if component.contains(dep.as_str()) {
                        issues.insert(
                            service.problem(&format!("depends_on.{dep}"), "dependency_cycle"),
                        );
                    }
                }
            }
        }
    }

    pub(super) fn preview(&mut self, options: &Options, files: &mut Files, report: &mut Value) {
        let mut review = Review::default();
        review.missing.insert("stack_reconciliation");
        let selected = self.select(options, &mut review.issues);
        if selected.is_empty() && review.issues.is_empty() {
            review.issues.insert(issue(
                &self.files[0],
                None,
                "services",
                "no_active_services",
            ));
        }
        report["order"] = json!(self.order(&selected, &mut review.issues));
        let mut inactive = Vec::new();
        let mut skipped = BTreeSet::new();
        for (name, service) in &self.services {
            if !selected.contains(name) {
                inactive.push(name);
                skipped.extend(service.issues.iter());
                continue;
            }
            report["services"][name] = service.describe(self, files, &mut review);
        }
        report["inactive_services"] = json!(inactive);
        report["inactive_blockers"] = json!(skipped);
        report["required_approvals"] = json!(review.approvals);
        report["missing_capabilities"] = json!(review.missing);
        self.issues.extend(review.issues);
    }
}
