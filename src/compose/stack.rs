//! Only a deliberately narrow, fully translated subset of a Compose preview
//! can become a service request. Planning has no runtime or registry effects.
use super::{
    identifier, issue,
    merge::Service,
    reconcile::{self, Backend, Change, Node},
    relative, Model, Options,
};
use crate::{
    runtime::stack::{Controller, Plan, Replacement, Spec, Started},
    R,
};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet};

#[derive(clap::Args)]
pub(crate) struct Stack {
    #[command(flatten)]
    selection: Options,
    /// Map each selected, digest-pinned image to a local OCI layout. Repeat per service
    #[arg(long = "layout", value_name = "SERVICE=PATH")]
    layouts: Vec<String>,
    /// Require the Node HTTP /health probe for this service
    #[arg(long = "health-port", value_name = "SERVICE=PORT")]
    health: Vec<String>,
    /// Run this service's image command once and require exit zero
    #[arg(long = "job", value_name = "SERVICE")]
    jobs: Vec<String>,
    /// Replace one changed service with no dependents, keeping its bindings
    #[arg(long, value_name = "SERVICE")]
    replace: Option<String>,
    /// Expected format of a pre-existing, checkout-owned /data volume
    #[arg(long = "volume-format", value_name = "NAME=FORMAT")]
    formats: Vec<String>,
    /// Limit concurrent image checks and independent service starts
    #[arg(long,default_value_t=2,value_parser=clap::value_parser!(u8).range(1..=8))]
    workers: u8,
    /// Apply this exact operation. Omit for read-only review
    #[arg(long, value_name = "SHA256")]
    approve: Option<String>,
}

#[derive(Clone, Copy, PartialEq)]
pub(crate) enum Operation {
    Up,
    Down,
}

type Bindings = BTreeMap<String, String>;
fn bindings(entries: &[String]) -> Option<Bindings> {
    let mut result = BTreeMap::new();
    for entry in entries {
        let (key, value) = entry.split_once('=')?;
        if !identifier(key) || value.is_empty() || result.insert(key.into(), value.into()).is_some()
        {
            return None;
        }
    }
    Some(result)
}

struct Inputs {
    layouts: Bindings,
    health: BTreeMap<String, u16>,
    jobs: BTreeSet<String>,
    formats: Bindings,
}

impl Inputs {
    fn parse(options: &Stack, names: &[String]) -> Option<Self> {
        let layouts = bindings(&options.layouts)?;
        let health = bindings(&options.health)?
            .into_iter()
            .map(|(key, value)| Some((key, value.parse::<u16>().ok().filter(|v| *v > 0)?)))
            .collect::<Option<BTreeMap<_, _>>>()?;
        let jobs: BTreeSet<_> = options.jobs.iter().cloned().collect();
        let formats = bindings(&options.formats)?;
        let selected: BTreeSet<_> = names.iter().collect();
        if jobs.len() != options.jobs.len()
            || layouts
                .keys()
                .chain(health.keys())
                .chain(jobs.iter())
                .any(|k| !selected.contains(k))
        {
            return None;
        }
        Some(Self {
            layouts,
            health,
            jobs,
            formats,
        })
    }
}

impl Service {
    fn specification(
        &self,
        model: &Model,
        inputs: &Inputs,
        volumes: &mut BTreeSet<String>,
    ) -> Result<Spec, super::Issue> {
        let fail = |field: &str, code| self.problem(field, code);
        let name = &self.name;
        let job = inputs.jobs.contains(name);
        let port = inputs.health.get(name).copied();
        // Keep this allowlist independent from the wider preview. A new
        // preview field cannot silently acquire an execution interpretation.
        for (key, value) in &self.data {
            match key.as_str() {
                "image" | "platform" | "profiles" | "depends_on" | "networks" | "ports"
                | "volumes" | "tmpfs" | "pull_policy" => (),
                "restart" if value == "no" => (),
                "user" if value == "1000:1000" => (),
                _ => return Err(fail(key, "unsupported_stack_setting")),
            }
        }
        if self.data.get("pull_policy").and_then(Value::as_str) != Some("never") {
            return Err(fail("pull_policy", "registry_transfer_blocked"));
        }
        let digest = self
            .data
            .get("image")
            .and_then(Value::as_str)
            .and_then(|s| s.rsplit_once('@'))
            .map(|(_, digest)| digest)
            .ok_or_else(|| fail("image", "pinned_digest_required"))?;
        let layout = inputs
            .layouts
            .get(name)
            .ok_or_else(|| fail("image", "local_layout_required"))?;
        if job && (port.is_some() || !self.list("ports").is_empty()) {
            return Err(fail("ports", "job_cannot_serve"));
        }
        let mut dependencies = BTreeMap::new();
        for (dep, setting) in self.entries("depends_on") {
            let condition = setting["condition"].as_str().unwrap();
            let ready = match condition {
                "service_started" => !inputs.jobs.contains(dep),
                "service_healthy" => inputs.health.contains_key(dep) && !inputs.jobs.contains(dep),
                "service_completed_successfully" => inputs.jobs.contains(dep),
                _ => false,
            };
            if !ready {
                return Err(fail(
                    &format!("depends_on.{dep}"),
                    "missing_readiness_contract",
                ));
            }
            dependencies.insert(dep.clone(), condition.to_owned());
        }
        if model.internal.get("default") != Some(&true)
            || self.entries("networks").any(|(net, _)| net != "default")
        {
            return Err(fail("networks", "internal_default_network_required"));
        }
        let aliases = self
            .entries("networks")
            .flat_map(|(_, net)| net["aliases"].as_array().unwrap())
            .map(|alias| alias.as_str().unwrap().to_owned())
            .collect();
        let publish = self
            .list("ports")
            .iter()
            .map(|v| format!("{}:{}", v["published"], v["target"]))
            .collect();
        let mut volume = None;
        let mut source = None;
        for kind in ["volumes", "tmpfs"] {
            for (i, mount) in self.list(kind).iter().enumerate() {
                let field = format!("{kind}.{i}");
                let writable = mount["read_only"] == false;
                match (
                    mount["type"].as_str(),
                    mount["target"].as_str(),
                    mount["source"].as_str(),
                ) {
                    (Some("tmpfs"), Some("/tmp" | "/data"), None) if writable => (),
                    (Some("bind"), Some("/source"), Some(dir)) if !writable => {
                        source = Some(
                            relative(&model.base, dir)
                                .ok_or_else(|| fail(&field, "invalid_source"))?,
                        );
                    }
                    (Some("volume"), Some("/data"), Some(id)) if writable => {
                        let format = inputs
                            .formats
                            .get(id)
                            .ok_or_else(|| fail(&field, "volume_format_required"))?;
                        if !volumes.insert(id.to_owned()) {
                            return Err(fail(&field, "exclusive_volume_conflict"));
                        }
                        volume = Some((id.to_owned(), format.clone()));
                    }
                    _ => return Err(fail(&field, "unsupported_stack_mount")),
                }
            }
        }
        Ok(Spec {
            name: name.clone(),
            image: format!("{layout}@{digest}"),
            port,
            aliases,
            publish,
            volume,
            source,
            job,
            dependencies,
        })
    }
}

fn digest(value: &Value) -> R<String> {
    Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(value)?)))
}

impl Stack {
    pub(crate) fn execute(self, operation: Operation) -> R<u8> {
        let (mut model, mut review) = Model::resolve(&self.selection)?;
        let order: Vec<String> = serde_json::from_value(review["order"].clone())?;
        let mut plans = BTreeMap::<String, Plan>::new();
        let mut nodes = Vec::new();
        let mut volumes = BTreeSet::new();
        let down = operation == Operation::Down;
        if down && self.replace.is_some() {
            model
                .issues
                .insert(issue("<selection>", None, "replace", "replace_requires_up"));
        }
        review["operation"] = json!(if down { "down" } else { "up" });
        review["workers"] = json!(self.workers);
        review["runtime_slots"] = json!(1);
        review["clears_job_receipts"] = json!(down && !self.jobs.is_empty());
        review["approval"] = Value::Null;
        review["runtime_plans"] = json!({});
        review["execution_order"] = if down {
            json!(order.iter().rev().collect::<Vec<_>>())
        } else {
            json!(order)
        };
        if model.issues.is_empty() {
            if let Some(inputs) = Inputs::parse(&self, &order) {
                for name in &order {
                    let service = &model.services[name];
                    let spec = match service.specification(&model, &inputs, &mut volumes) {
                        Ok(spec) => spec,
                        Err(error) => {
                            model.issues.insert(error);
                            continue;
                        }
                    };
                    let needs = spec.dependencies.keys().cloned().collect();
                    match spec.plan(&self.selection.project) {
                        Ok(plan) => {
                            let mut public = plan.review.clone();
                            let token = public.as_object_mut().unwrap().remove("approval").unwrap();
                            public["service_identity"] = json!(digest(&token)?);
                            review["runtime_plans"][name] = public;
                            plans.insert(name.clone(), plan);
                            nodes.push(Node {
                                name: name.clone(),
                                needs,
                                retries: 0,
                            });
                        }
                        Err(_) => {
                            model
                                .issues
                                .insert(service.problem("image", "invalid_local_runtime_plan"));
                        }
                    }
                }
                if inputs.formats.keys().any(|k| !volumes.contains(k)) {
                    model.issues.insert(issue(
                        "<selection>",
                        None,
                        "volume_format",
                        "unused_volume_format",
                    ));
                }
            } else {
                model.issues.insert(issue(
                    "<selection>",
                    None,
                    "bindings",
                    "invalid_or_unused_binding",
                ));
            }
        }
        if !down && model.issues.is_empty() {
            // Adjacent nodes connected by an edge form a serial chain. Each
            // chain can contribute at most one start at any given time.
            let chains = 1 + nodes
                .windows(2)
                .filter(|pair| !pair[1].needs.contains(&pair[0].name))
                .count();
            let requested = if self.replace.is_some() {
                1
            } else {
                chains.min(self.workers.into())
            };
            let claims = !volumes.is_empty()
                || order
                    .iter()
                    .any(|name| !model.services[name].list("ports").is_empty());
            match crate::core::queue::service::stack_budget(
                &self.selection.project,
                nodes.len() - self.jobs.len(),
                self.jobs.len(),
                claims,
                requested,
            ) {
                Ok(budget) => {
                    review["runtime_slots"] = budget["image_startup_slots"].clone();
                    review["scheduler"] = budget;
                }
                Err(code) => {
                    model
                        .issues
                        .insert(issue("<selection>", None, "scheduler", code));
                }
            }
        }
        // Removal never reads an image layout, so a damaged one cannot block it.
        if !down && model.issues.is_empty() {
            let project = &self.selection.project;
            for name in crate::runtime::stack::invalid_images(project, &plans, self.workers.into())
            {
                model
                    .issues
                    .insert(model.services[name].problem("image", "invalid_local_image"));
            }
        }
        let mut replacement = None;
        if let Some(name) = self.replace.as_ref().filter(|_| model.issues.is_empty()) {
            match Replacement::preview(&self.selection.project, &model.files, &plans, name) {
                Ok(change) => {
                    review["replacement"] = change.review.clone();
                    review["execution_order"] = json!([name]);
                    replacement = Some(change);
                }
                Err(code) => {
                    model
                        .issues
                        .insert(issue("<selection>", Some(name), "replace", code));
                }
            }
        }
        review["blockers"] = json!(model.issues);
        if model.issues.is_empty() {
            review["executable"] = json!(true);
            review["missing_capabilities"] = json!([]);
            review["required_approvals"] = json!([if down {
                "stack_removal"
            } else if replacement.is_some() {
                "service_replacement"
            } else {
                "stack_start"
            }]);
            // Bind private effective fields too, even where the preview omits
            // values such as an image reference. Never emit the private model.
            let effective: BTreeMap<_, _> = order
                .iter()
                .map(|name| (name, &model.services[name].data))
                .collect();
            review["approval"] = json!(digest(&json!([
                review,
                effective,
                self.selection.profiles,
                self.selection.services,
                self.selection.env_files
            ]))?);
        }
        let Some(approval) = &self.approve else {
            println!("{review}");
            return Ok(u8::from(!model.issues.is_empty()));
        };
        if !model.issues.is_empty() || review["approval"].as_str() != Some(approval) {
            println!(
                "{}",
                json!({"status":"failed","error":"missing_or_stale_approval"})
            );
            return Ok(1);
        }
        if let Some(change) = replacement {
            return output(change.apply(Some(&plans)));
        }
        let slots = review["runtime_slots"].as_u64().unwrap() as usize;
        let result = match Controller::open(
            &self.selection.project,
            &plans,
            &model.files,
            down,
            (slots > 1).then_some(&review["scheduler"]),
        ) {
            Ok(controller) if down => reconcile::down(&nodes, &controller),
            Ok(controller) => reconcile::up(&nodes, slots, &controller),
            Err(code) => json!({"status":"failed","error":code}),
        };
        output(result)
    }
}

fn output(result: Value) -> R<u8> {
    println!("{result}");
    Ok(match result["status"].as_str() {
        Some("ok") => 0,
        Some("cancelled") => 130,
        _ => 1,
    })
}

pub(super) fn recover(project: &std::path::Path, service: &str, approval: Option<String>) -> R<u8> {
    let change = match Replacement::recovery(project, service) {
        Ok(change) => change,
        Err(_) => {
            return output(
                json!({"status":"failed","executable":false,"approval":null,"error":"no_verified_replacement"}),
            )
        }
    };
    let mut review = change.review.clone();
    review["approval"] = json!(digest(&review)?);
    match approval {
        None => {
            println!("{review}");
            Ok(0)
        }
        Some(token) if review["approval"] == token => output(change.apply(None)),
        _ => output(json!({"status":"failed","error":"missing_or_stale_approval"})),
    }
}

impl Backend for Controller<'_> {
    fn cancelled(&self) -> bool {
        self.cancelled()
    }
    fn start(&self, name: &str) -> Result<Change, &'static str> {
        match self.start(name) {
            Ok(Started::New) => Ok(Change::Created),
            Ok(Started::Healthy) => Ok(Change::Reused),
            Ok(Started::Completed) => Ok(Change::Completed),
            Err(_) if self.cancelled() => Err("cancelled"),
            Err(_) => Err("start_failed"),
        }
    }
    fn remove(&self, name: &str, rollback: bool) -> Result<bool, &'static str> {
        self.remove(name, rollback).map_err(|_| "removal_failed")
    }
}
