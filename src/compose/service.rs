use super::{identifier, input, merge::Service, plan::Review, relative, Files, Model};
use regex::Regex;
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::sync::LazyLock;

fn command(value: &Value) -> Option<&'static str> {
    match value {
        Value::Null => Some("inherit"),
        Value::String(s) => Some(if s.is_empty() { "clear" } else { "string" }),
        Value::Array(args) if args.iter().all(Value::is_string) => {
            Some(if args.is_empty() { "clear" } else { "argv" })
        }
        _ => None,
    }
}

fn duration(v: &Value) -> bool {
    let Some(text) = v.as_str() else {
        return false;
    };
    ["us", "ms", "s", "m", "h"].iter().any(|unit| {
        text.strip_suffix(unit)
            .and_then(|n| n.parse::<u32>().ok())
            .is_some_and(|n| n > 0)
    })
}

impl Service {
    fn reject(&self, r: &mut Review, field: &str, code: &'static str) {
        r.issues.insert(self.problem(field, code));
    }

    fn image(&self, model: &Model, files: &Files, r: &mut Review, out: &mut Value) {
        static REFERENCE: LazyLock<Regex> = LazyLock::new(|| {
            Regex::new(
            r"^(?:[a-z0-9.-]+:[0-9]{1,5}/)?[a-z0-9]+(?:[._-]+[a-z0-9]+)*(?:/[a-z0-9]+(?:[._-]+[a-z0-9]+)*)*(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?(?:@sha256:[a-f0-9]{64})?$"
        ).unwrap()
        });
        if let Some(image) = self.data.get("image") {
            if let Some(reference) = image
                .as_str()
                .filter(|s| s.len() <= 384 && REFERENCE.is_match(s))
            {
                out["image"] = json!({"pinned":reference.contains('@'),"tagged":reference.rsplit('/').next().unwrap().split('@').next().unwrap().contains(':')});
                r.approvals.insert("image_digest");
                r.missing.insert("verified_image_resolution");
            } else {
                self.reject(r, "image", "invalid_image");
            }
        } else if !self.data.contains_key("build") {
            self.reject(r, "image", "missing_image_or_build");
        }
        if let Some(build) = self.data.get("build").and_then(Value::as_object) {
            let context = build
                .get("context")
                .map_or(Some("."), Value::as_str)
                .and_then(|s| relative(&model.base, s))
                .filter(|path| files.check(path, true));
            if let Some(root) = context {
                if build
                    .get("dockerfile")
                    .map_or(Some("Dockerfile"), Value::as_str)
                    .and_then(|s| relative(&root, s))
                    .is_none_or(|path| !files.check(&path, false))
                {
                    self.reject(r, "build.dockerfile", "unsafe_or_missing_dockerfile");
                }
            } else {
                self.reject(r, "build.context", "unsafe_or_missing_context");
            }
            if build
                .get("target")
                .is_some_and(|v| !v.as_str().is_some_and(identifier))
            {
                self.reject(r, "build.target", "invalid_stage");
            }
            r.approvals.insert("image_build");
            out["build"] = json!({"context":"local","custom_dockerfile":build.contains_key("dockerfile"),"target":build.contains_key("target")});
        }
        if let Some(v) = self.data.get("platform") {
            if v != "linux/arm64" {
                self.reject(r, "platform", "unsupported_platform");
            } else {
                out["platform"] = v.clone();
            }
        }
        if let Some(v) = self.data.get("pull_policy") {
            match v.as_str() {
                Some("always" | "missing" | "never") if self.data.contains_key("image") => {
                    out["pull_policy"] = v.clone()
                }
                Some("build") if self.data.contains_key("build") => out["pull_policy"] = v.clone(),
                _ => self.reject(r, "pull_policy", "unsupported_pull_policy"),
            }
        }
        if self.data.contains_key("image")
            && !matches!(out["pull_policy"].as_str(), Some("never" | "build"))
        {
            r.missing.insert("registry_pull");
            r.approvals.insert("registry_access");
        }
    }

    fn process(&self, r: &mut Review, out: &mut Value) {
        for field in ["entrypoint", "command"] {
            if let Some(v) = self.data.get(field) {
                if let Some(form) = command(v) {
                    out[field] = json!(form);
                } else {
                    self.reject(r, field, "invalid_command");
                }
                r.approvals.insert("process_override");
                r.missing.insert("process_override");
            }
        }
        if let Some(v) = self.data.get("working_dir") {
            if v.as_str().is_some_and(|p| {
                p.starts_with('/')
                    && !p.split('/').any(|s| s == "..")
                    && !p.chars().any(char::is_control)
            }) {
                out["working_dir"] = json!("absolute");
                r.missing.insert("process_override");
                r.approvals.insert("process_override");
            } else {
                self.reject(r, "working_dir", "invalid_guest_path");
            }
        }
        if let Some(v) = self.data.get("user") {
            let numeric = v.as_u64() == Some(1000) || v == "1000" || v == "1000:1000";
            if !numeric {
                self.reject(r, "user", "unsupported_user");
            } else {
                out["user"] = v.clone();
            }
        }
        if let Some(v) = self.data.get("restart") {
            let bounded = v
                .as_str()
                .and_then(|s| s.strip_prefix("on-failure:"))
                .and_then(|n| n.parse::<u8>().ok())
                .is_some_and(|n| (1..=10).contains(&n));
            if bounded {
                r.missing.insert("bounded_restart");
            }
            if bounded || v == "no" {
                out["restart"] = v.clone();
            } else {
                self.reject(r, "restart", "unbounded_or_unknown_restart");
            }
        }
        for (i, p) in self.list("profiles").iter().enumerate() {
            if p.as_str().is_some_and(identifier) {
                out["profiles"].as_array_mut().unwrap().push(p.clone());
            } else {
                self.reject(r, &format!("profiles.{i}"), "invalid_profile");
            }
        }
        if let Some(h) = self.data.get("healthcheck").and_then(Value::as_object) {
            let mut health = Map::new();
            for (key, value) in h {
                let setting = match key.as_str() {
                    "disable" if value.is_boolean() => Some(value.clone()),
                    "test" if value.as_str().is_some_and(|s| !s.is_empty()) => {
                        Some(json!("CMD-SHELL"))
                    }
                    "test" if value == &json!(["NONE"]) => Some(json!("NONE")),
                    "test"
                        if value.as_array().is_some_and(|v| {
                            v.len() >= 2
                                && v.iter().all(Value::is_string)
                                && matches!(v[0].as_str(), Some("CMD" | "CMD-SHELL"))
                        }) =>
                    {
                        Some(value[0].clone())
                    }
                    "interval" | "timeout" | "start_period" if duration(value) => {
                        Some(value.clone())
                    }
                    "retries" if value.as_u64().is_some_and(|n| (1..=100).contains(&n)) => {
                        Some(value.clone())
                    }
                    _ => None,
                };
                if let Some(s) = setting {
                    health.insert(key.clone(), s);
                } else {
                    self.reject(r, &format!("healthcheck.{key}"), "unsupported_healthcheck");
                }
            }
            if h.get("disable") == Some(&Value::Bool(true)) && h.contains_key("test") {
                self.reject(r, "healthcheck", "conflicting_healthcheck");
            }
            r.approvals.insert("health_probe");
            r.missing.insert("compose_healthcheck");
            out["healthcheck"] = Value::Object(health);
        }
        for (name, dep) in self.entries("depends_on") {
            let condition = match dep["condition"].as_str() {
                Some("service_started") => "service_started",
                Some("service_completed_successfully") => {
                    r.missing.insert("one_shot_dependency");
                    "service_completed_successfully"
                }
                Some("service_healthy") => {
                    r.missing.insert("health_dependency");
                    "service_healthy"
                }
                _ => {
                    self.reject(
                        r,
                        &format!("depends_on.{name}.condition"),
                        "invalid_condition",
                    );
                    continue;
                }
            };
            out["depends_on"][name] = json!({"condition":condition});
        }
    }

    fn environment(&self, model: &Model, files: &mut Files, r: &mut Review, out: &mut Value) {
        let mut prior = BTreeMap::new();
        for (i, name) in self.list("env_file").iter().enumerate() {
            let field = format!("env_file.{i}");
            let Some(path) = name.as_str().and_then(|s| relative(&model.base, s)) else {
                self.reject(r, &field, "unsafe_env_file");
                continue;
            };
            let text = match files.read(&path) {
                Ok(s) => s,
                Err(code) => {
                    self.reject(r, &field, code);
                    continue;
                }
            };
            match input::dotenv(&text, &model.vars, &prior, &mut files.budget) {
                Ok(vars) => {
                    for (key, value) in vars {
                        if let Some(value) = value {
                            prior.insert(key, value);
                        } else {
                            prior.remove(&key);
                        }
                    }
                }
                Err(e) => self.reject(r, &format!("{field}.{}", e.field), e.code),
            }
        }
        let mut sources: BTreeMap<_, _> = prior.into_keys().map(|key| (key, "env_file")).collect();
        for (key, value) in self.entries("environment") {
            let origin = if !value.is_null() {
                "environment"
            } else if model.shell.contains(key) {
                "shell"
            } else if model.vars.contains_key(key) {
                "project_env"
            } else {
                self.reject(r, &format!("environment.{key}"), "missing_variable");
                continue;
            };
            sources.insert(key.clone(), origin);
        }
        if !sources.is_empty() {
            r.approvals.insert("environment");
            r.missing.insert("environment_injection");
        }
        out["environment"] = json!(sources);
    }

    fn connections(&self, model: &Model, r: &mut Review, out: &mut Value) {
        let mut targets = BTreeSet::new();
        for (i, port) in self.list("ports").iter().enumerate() {
            let field = format!("ports.{i}");
            let problem = self.problem(&field, "port_conflict");
            if let Some(other) = r
                .ports
                .insert(port["published"].as_u64().unwrap(), problem.clone())
            {
                r.issues.insert(other);
                r.issues.insert(problem);
            }
            if !targets.insert(port["target"].as_u64()) {
                self.reject(r, &field, "port_conflict");
            }
            r.approvals.insert("loopback_publication");
        }
        out["ports"] = json!(self.list("ports"));
        let mut networks: BTreeMap<_, _> = self
            .entries("networks")
            .map(|(name, v)| (name.clone(), v.clone()))
            .collect();
        if networks.is_empty() {
            networks.insert("default".into(), json!({"aliases":[]}));
        }
        if networks.len() > 1 {
            r.missing.insert("multiple_networks");
        }
        r.approvals.insert("project_network");
        for (net, options) in &mut networks {
            let field = format!("networks.{net}");
            if net != "default" && !model.networks.contains(net) {
                self.reject(r, &field, "undefined_network");
            }
            options["internal"] = json!(model.internal.get(net) == Some(&true));
            if options["internal"] == false {
                r.missing.insert("outbound_network");
            }
            let aliases = options["aliases"].as_array().unwrap();
            if aliases.len() > 31 {
                self.reject(r, &field, "too_many_aliases");
            }
            for alias in
                std::iter::once(self.name.as_str()).chain(aliases.iter().filter_map(Value::as_str))
            {
                if !crate::runtime::valid_label(alias) {
                    self.reject(r, &field, "invalid_network_name");
                }
                let collision = self.problem(&field, "alias_conflict");
                if let Some(other) = r
                    .aliases
                    .insert((net.clone(), alias.to_owned()), collision.clone())
                {
                    r.issues.insert(other);
                    r.issues.insert(collision);
                }
            }
        }
        out["networks"] = json!(networks);
    }

    fn storage(&self, model: &Model, files: &Files, r: &mut Review, out: &mut Value) {
        let mut targets = BTreeSet::new();
        let mut mounts = Vec::new();
        for kind in ["volumes", "tmpfs"] {
            for (i, entry) in self.list(kind).iter().enumerate() {
                let field = format!("{kind}.{i}");
                let mut mount = entry.clone();
                let target = entry["target"].as_str().unwrap();
                if !targets.insert(target) {
                    self.reject(r, &field, "duplicate_mount_target");
                }
                match entry["type"].as_str() {
                    Some("volume") => {
                        r.approvals.insert("volume_identity");
                        if let Some(name) = entry["source"].as_str() {
                            if !model.volumes.contains(name) {
                                self.reject(r, &field, "undefined_volume");
                            }
                        } else {
                            r.missing.insert("anonymous_volume");
                        }
                        if target != "/data" || entry["read_only"] == true {
                            r.missing.insert("custom_volume_mount");
                        }
                    }
                    Some("bind") => {
                        if !entry["source"]
                            .as_str()
                            .and_then(|s| relative(&model.base, s))
                            .is_some_and(|path| files.check(&path, true))
                        {
                            self.reject(r, &field, "unsafe_or_missing_bind");
                        }
                        mount["source"] = json!("checkout_directory");
                        r.approvals.insert("read_only_bind");
                        if target != "/source" {
                            r.missing.insert("custom_bind_target");
                        }
                    }
                    _ => {
                        if !matches!(target, "/tmp" | "/data") {
                            r.missing.insert("custom_tmpfs");
                        }
                    }
                }
                mounts.push(mount);
            }
        }
        out["volumes"] = json!(mounts);
    }

    pub(super) fn describe(&self, model: &Model, files: &mut Files, r: &mut Review) -> Value {
        r.issues.extend(self.issues.iter().cloned());
        r.approvals.insert("service_start");
        let mut out = json!({"depends_on":{},"profiles":[]});
        self.image(model, files, r, &mut out);
        self.process(r, &mut out);
        self.environment(model, files, r, &mut out);
        self.connections(model, r, &mut out);
        self.storage(model, files, r, &mut out);
        out
    }
}
