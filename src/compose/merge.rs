//! Expand short forms before merging. Track file ownership at the granularity
//! of the effective field, including list items moved by an override.
use super::{identifier, input, issue, resources, Issue, Model};
use serde_json::{json, Map, Value};
use std::collections::{BTreeMap, BTreeSet};

pub(super) type Problems = BTreeSet<Issue>;

pub(super) struct Service {
    pub name: String,
    pub data: Map<String, Value>,
    pub issues: Problems,
    origins: BTreeMap<String, String>,
}

impl Service {
    fn new(name: &str, file: &str) -> Self {
        Self {
            name: name.into(),
            data: Map::new(),
            issues: Problems::new(),
            origins: BTreeMap::from([(String::new(), file.into())]),
        }
    }

    pub fn problem(&self, field: &str, code: &'static str) -> Issue {
        let mut path = field;
        while !self.origins.contains_key(path) {
            path = path.rsplit_once('.').map_or("", |x| x.0);
        }
        issue(&self.origins[path], Some(&self.name), field, code)
    }

    pub fn list(&self, field: &str) -> &[Value] {
        self.data
            .get(field)
            .and_then(Value::as_array)
            .map_or(&[], Vec::as_slice)
    }

    pub fn entries(&self, field: &str) -> impl Iterator<Item = (&String, &Value)> {
        self.data
            .get(field)
            .and_then(Value::as_object)
            .into_iter()
            .flatten()
    }

    fn overlay(&mut self, file: &str, fields: &Map<String, Value>) {
        for (field, raw) in fields {
            let mut reject = |path: &str, code: &'static str| {
                self.issues
                    .insert(issue(file, Some(&self.name), path, code));
            };
            let value = match field.as_str() {
                "image" | "platform" | "pull_policy" | "working_dir" | "user" | "restart" => {
                    if raw.is_object() || raw.is_array() {
                        reject(field, "invalid_shape");
                        continue;
                    }
                    raw.clone()
                }
                "command" | "entrypoint" => raw.clone(),
                "env_file" if raw.is_string() => json!([raw]),
                "env_file" | "profiles" if raw.is_array() => raw.clone(),
                "build" if raw.is_string() => json!({"context":raw}),
                "build" | "healthcheck" if raw.is_object() => {
                    let mut settings = Map::new();
                    for (key, value) in raw.as_object().unwrap() {
                        let known = match field.as_str() {
                            "build" => matches!(key.as_str(), "context" | "dockerfile" | "target"),
                            _ => matches!(
                                key.as_str(),
                                "test"
                                    | "disable"
                                    | "interval"
                                    | "timeout"
                                    | "start_period"
                                    | "retries"
                            ),
                        };
                        if !known {
                            reject(&format!("{field}.{key}"), "unsupported_field");
                        } else if value.is_object() || (value.is_array() && key != "test") {
                            reject(&format!("{field}.{key}"), "invalid_shape");
                        } else {
                            settings.insert(key.clone(), value.clone());
                        }
                    }
                    Value::Object(settings)
                }
                "environment" => environment(raw, &mut reject),
                "depends_on" => dependencies(raw, &mut reject),
                "networks" | "ports" | "volumes" | "tmpfs" => {
                    resources::normalize(field, raw, &mut reject)
                }
                "env_file" | "profiles" | "healthcheck" | "build" => {
                    reject(field, "invalid_shape");
                    continue;
                }
                _ => {
                    reject(field, "unsupported_field");
                    continue;
                }
            };
            let current = self.data.entry(field).or_insert(Value::Null);
            overlay(current, value, field, file, &mut self.origins);
        }
    }
}

fn overlay(
    old: &mut Value,
    new: Value,
    path: &str,
    file: &str,
    origins: &mut BTreeMap<String, String>,
) {
    origins.insert(path.into(), file.into());
    if path == "command" || path == "entrypoint" || path == "healthcheck.test" {
        *old = new;
        return;
    }
    match new {
        Value::Object(map) => {
            if !old.is_object() {
                *old = json!({});
            }
            for (key, value) in map {
                overlay(
                    &mut old[&key],
                    value,
                    &format!("{path}.{key}"),
                    file,
                    origins,
                );
            }
        }
        Value::Array(values) => {
            if !old.is_array() {
                *old = json!([]);
            }
            let list = old.as_array_mut().unwrap();
            let mut keys = BTreeMap::new();
            let key = |v: &Value| match path {
                "volumes" | "tmpfs" => v["target"].to_string(),
                _ => v.to_string(),
            };
            if path != "env_file" {
                for (i, v) in list.iter().enumerate() {
                    keys.insert(key(v), i);
                }
            }
            for item in values {
                let idx = if path == "env_file" {
                    list.len()
                } else {
                    *keys.entry(key(&item)).or_insert(list.len())
                };
                origins.insert(format!("{path}.{idx}"), file.into());
                if idx == list.len() {
                    list.push(item);
                } else {
                    list[idx] = item;
                }
            }
        }
        value => *old = value,
    }
}

type Reject<'a> = dyn FnMut(&str, &'static str) + 'a;

fn environment(raw: &Value, reject: &mut Reject<'_>) -> Value {
    let mut result = Map::new();
    let mut add = |name: &str, value: Value| {
        if !input::valid_var(name) || value.is_object() || value.is_array() {
            reject("environment", "invalid_environment");
        } else if result.insert(name.into(), value).is_some() {
            reject("environment", "duplicate_key");
        }
    };
    match raw {
        Value::Object(vars) => {
            for (name, value) in vars {
                add(name, value.clone());
            }
        }
        Value::Array(vars) => {
            for var in vars {
                let entry = var.as_str().unwrap_or_default();
                let (name, value) = entry
                    .split_once('=')
                    .map_or((entry, Value::Null), |(k, v)| (k, json!(v)));
                add(name, value);
            }
        }
        _ => reject("environment", "invalid_environment"),
    }
    Value::Object(result)
}

fn dependencies(raw: &Value, reject: &mut Reject<'_>) -> Value {
    let mut result = Map::new();
    match raw {
        Value::Array(names) => {
            for name in names {
                let name = name.as_str().unwrap_or_default();
                if !identifier(name)
                    || result
                        .insert(name.into(), json!({"condition":"service_started"}))
                        .is_some()
                {
                    reject("depends_on", "invalid_dependency");
                }
            }
        }
        Value::Object(deps) => {
            for (name, dep) in deps {
                if !identifier(name) || !dep.is_object() {
                    reject("depends_on", "invalid_dependency");
                    continue;
                }
                let mut settings = Map::new();
                for (key, value) in dep.as_object().unwrap() {
                    let valid = match key.as_str() {
                        "condition" => matches!(
                            value.as_str(),
                            Some(
                                "service_started"
                                    | "service_healthy"
                                    | "service_completed_successfully"
                            )
                        ),
                        "required" => *value == true,
                        "restart" => *value == false,
                        _ => false,
                    };
                    if valid {
                        settings.insert(key.clone(), value.clone());
                    } else {
                        reject(
                            &format!("depends_on.{name}.{key}"),
                            "unsupported_dependency",
                        );
                    }
                }
                result.insert(name.clone(), Value::Object(settings));
            }
        }
        _ => reject("depends_on", "invalid_dependency"),
    }
    Value::Object(result)
}

impl Model {
    pub(super) fn overlay(&mut self, file: &str, doc: Value) {
        let Some(top) = doc.as_object() else {
            self.issues
                .insert(issue(file, None, "$", "expected_mapping"));
            return;
        };
        for (field, values) in top {
            match field.as_str() {
                "version" if values.is_string() || values.is_number() => continue,
                "services" | "networks" | "volumes" => (),
                _ => {
                    self.issues
                        .insert(issue(file, None, field, "unsupported_field"));
                    continue;
                }
            }
            let Some(entries) = values.as_object() else {
                self.issues
                    .insert(issue(file, None, field, "expected_mapping"));
                continue;
            };
            for (name, value) in entries {
                if !identifier(name) {
                    self.issues.insert(issue(file, None, field, "invalid_name"));
                    continue;
                }
                if field == "services" {
                    let Some(fields) = value.as_object() else {
                        self.issues
                            .insert(issue(file, Some(name), "$", "expected_mapping"));
                        continue;
                    };
                    self.services
                        .entry(name.clone())
                        .or_insert_with(|| Service::new(name, file))
                        .overlay(file, fields);
                    continue;
                }
                if field == "networks" {
                    self.networks.insert(name.clone());
                } else {
                    self.volumes.insert(name.clone());
                }
                if value.is_null() {
                    continue;
                }
                let Some(options) = value.as_object() else {
                    self.issues.insert(issue(
                        file,
                        None,
                        &format!("{field}.{name}"),
                        "expected_mapping",
                    ));
                    continue;
                };
                for (key, option) in options {
                    if key == "external" && *option == false {
                        continue;
                    }
                    if field == "networks" && key == "internal" && option.is_boolean() {
                        self.internal.insert(name.clone(), *option == true);
                        continue;
                    }
                    self.issues.insert(issue(
                        file,
                        None,
                        &format!("{field}.{name}.{key}"),
                        "unsupported_field",
                    ));
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn overlay_replaces_commands_merges_resources_and_preserves_origins() {
        let mut model = Model::default();
        model.overlay("base.yaml", json!({"services":{"api":{
            "command":["old"],"entrypoint":["old"],"healthcheck":{"test":["CMD","old"],"timeout":"1s"},
            "profiles":["one"],"environment":["A=a","B=b"],"env_file":"one.env",
            "volumes":["old:/data","keep:/other"],"ports":["127.0.0.1:8000:80"]
        }}}));
        model.overlay("more.yaml", json!({"services":{"api":{
            "command":["new"],"entrypoint":[],"healthcheck":{"test":["CMD","new"]},
            "profiles":["two"],"environment":{"A":"changed"},"env_file":["two.env"],
            "volumes":["new:/data"],"ports":[{"host_ip":"127.0.0.1","published":"8000","target":80}]
        }}}));
        let api = &model.services["api"];
        assert!(api.issues.is_empty());
        assert_eq!(api.data["command"], json!(["new"]));
        assert_eq!(api.data["entrypoint"], json!([]));
        assert_eq!(
            api.data["healthcheck"],
            json!({"test":["CMD","new"],"timeout":"1s"})
        );
        assert_eq!(api.data["profiles"], json!(["one", "two"]));
        assert_eq!(api.data["environment"], json!({"A":"changed","B":"b"}));
        assert_eq!(api.data["env_file"], json!(["one.env", "two.env"]));
        assert_eq!(api.list("ports").len(), 1);
        assert_eq!(api.list("volumes").len(), 2);
        assert_eq!(api.data["volumes"][0]["source"], "new");
        assert_eq!(api.origins["volumes.0"], "more.yaml");
        assert_eq!(api.origins["volumes.1"], "base.yaml");
    }

    #[test]
    fn unsupported_nested_values_never_expand_into_origin_paths() {
        let mut model = Model::default();
        let raw = json!({"unsupported":{"nested":{"leaf":1}}});
        model.overlay(
            "base.yaml",
            json!({"services":{"api":{
                "build":raw, "healthcheck":raw, "image":raw, "depends_on":{"db":raw}
            }}}),
        );
        let api = &model.services["api"];
        assert_eq!(api.issues.len(), 4);
        assert!(api.origins.keys().all(|key| !key.contains("unsupported")));
    }
}
