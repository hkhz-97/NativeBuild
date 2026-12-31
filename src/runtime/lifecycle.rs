//! Persistent Apple services. A durable intent precedes each external mutation.
//! The private checkout registry identifies candidates. Only live inspection
//! can establish ownership, isolation and readiness.
mod attachment;
mod names;
pub(crate) mod stack;
use super::{
    admitted,
    apple::{self, Session},
    network::Network,
    store::{validate_name, Store},
    volume::{legacy_volume_key, volume_key, Mounts},
    Action, Execution, Options, Request, Target, PLATFORM,
};
use crate::{
    core::{
        queue::service::Claim,
        scheduler::{self, resource_key},
    },
    image,
    task::{self, Interrupts},
    workspace, R,
};
use attachment::Attachment;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::io::Write;
use std::net::Ipv4Addr;
use std::path::Path;
use std::time::{Duration, Instant};

/// A first PostgreSQL start creates its database before it can answer. A program
/// that exits ends the wait at once.
const READY_WAIT: Duration = Duration::from_secs(30);

#[derive(Serialize, Deserialize, Copy, Clone, Debug, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum State {
    Starting,
    Healthy,
    Unhealthy,
    Stopping,
    Stopped,
    Unknown,
}

#[derive(Serialize, Deserialize, Copy, Clone, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Phase {
    Import,
    Create,
    Ready,
    Removing,
}

struct Inspection {
    running: bool,
    started: Option<String>,
    address: Option<Ipv4Addr>,
}

// Only checkout-relative source names are retained. Absolute paths are derived on demand.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Service {
    name: String,
    project: String,
    layout_id: String,
    manifest: String,
    index: String,
    owner: String,
    tag: String,
    instance: String,
    approval: String,
    port: Option<u16>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    resources: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    attachment: Option<Attachment>,
    #[serde(default, skip_serializing_if = "Mounts::empty")]
    mounts: Mounts,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    stack: Option<stack::Member>,
    generation: u64,
    phase: Phase,
    state: State,
}

fn hash(value: &Value) -> R<String> {
    Ok(format!("{:x}", Sha256::digest(serde_json::to_vec(value)?)))
}

// Every actual publication takes the same scheduler key as a native listener.
pub(super) fn resources(
    project: &Path,
    specs: &[String],
    network: Option<&Network>,
    mounts: &Mounts,
) -> R<Vec<String>> {
    if specs.len() + network.map_or(0, |n| n.ports.len()) + usize::from(mounts.name().is_some())
        > 64
    {
        return Err("At most 64 service reservations are supported".into());
    }
    let mut keys = Vec::new();
    keys.extend(mounts.key());
    if let Some(network) = network {
        keys.extend(
            network
                .ports
                .iter()
                .map(|p| resource_key("port", p.host.to_be_bytes())),
        );
    }
    for spec in specs {
        let key = match spec.split_once(':') {
            None if spec == "database" => resource_key("database", workspace::project_id(project)?),
            Some(("port", value)) => {
                let port = value
                    .parse::<u16>()
                    .ok()
                    .filter(|n| *n != 0)
                    .ok_or("Expected a port from 1 to 65535")?;
                resource_key("port", port.to_be_bytes())
            }
            Some((kind @ ("named" | "volume"), name))
                if !name.is_empty()
                    && name.len() <= 128
                    && name
                        .bytes()
                        .all(|c| c.is_ascii_alphanumeric() || b"-_.".contains(&c)) =>
            {
                if kind == "volume" {
                    volume_key(&workspace::project_id(project)?, name)
                } else {
                    resource_key(kind, name)
                }
            }
            _ => {
                return Err("Expected --reserve port:N, database, volume:NAME or named:NAME".into())
            }
        };
        keys.push(key);
    }
    keys.sort_unstable();
    if keys.windows(2).any(|w| w[0] == w[1]) {
        return Err("Duplicate service reservation".into());
    }
    Ok(keys)
}

struct Settings<'a> {
    port: Option<u16>,
    resources: &'a [String],
    network: Option<&'a Network>,
    mounts: &'a Mounts,
}

fn request(
    project: &Path,
    name: &str,
    layout_id: &str,
    manifest: &str,
    settings: Settings<'_>,
) -> R<Request> {
    let Settings {
        port,
        resources,
        network,
        mounts,
    } = settings;
    validate_name(name)?;
    if !project.is_dir() {
        return Err("Expected a project directory".into());
    }
    let project = project.canonicalize()?;
    let identity = image::apple_identity(&project)?;
    let mut isolation = apple::profile();
    mounts.validate(&workspace::project_id(&project)?, resources)?;
    mounts.profile(&mut isolation);
    isolation.as_object_mut().unwrap().remove("timeout_seconds");
    if let Some(net) = network {
        net.validate(&workspace::project_id(&project)?, name)?;
        isolation["network"] = json!({"mode":"project","name":net.name,"plugin":"container-network-vmnet",
            "host_only":true,"host_reachable":true,"requires_macos":26});
        isolation["dns"] = json!({"domain":net.domain(),"aliases":net.aliases.iter().map(|a|net.fqdn(a)).collect::<Vec<_>>(),
            "nameserver":"network gateway","options":["ndots:1"]});
        isolation["ports"] = json!(net
            .ports
            .iter()
            .map(|p| json!({"host":"127.0.0.1","host_port":p.host,
            "guest_port":p.guest,"protocol":"tcp"}))
            .collect::<Vec<_>>());
    }
    let health = match port {
        None => json!({"kind":"process"}),
        Some(port) => {
            json!({"kind":"node_http","address":"127.0.0.1","port":port,"path":"/health","status":200})
        }
    };
    let mut report = json!({
        "runtime":"apple","runtime_identity":identity,"required_cli_version":apple::VERSION,
        "project":workspace::project_id(&project)?,"service":name,"layout_id":layout_id,
        "manifest_digest":manifest,"platform":PLATFORM,"isolation":isolation,
        "command":"image defaults","health":health,"persistent":true,
        "may_download_runtime_components":true,"approval":Value::Null,
    });
    if !resources.is_empty() {
        report["reserved_resource_keys"] = json!(resources);
    }
    report["approval"] = json!(hash(&report)?);
    Ok(Request {
        layout: project,
        manifest: manifest.into(),
        identity,
        report,
    })
}

pub(super) fn plan(
    project: &Path,
    name: &str,
    source: &Request,
    port: Option<u16>,
    resources: &[String],
    network: Option<&Network>,
    mounts: &Mounts,
) -> R<Request> {
    let service = request(
        project,
        name,
        &workspace::project_id(&source.layout)?,
        &source.manifest,
        Settings {
            port,
            resources,
            network,
            mounts,
        },
    )?;
    if service.identity != source.identity {
        return Err("Runtime must resolve outside both the checkout and the image".into());
    }
    Ok(service)
}

fn hex(value: &str, prefix: &str, len: usize) -> bool {
    value.strip_prefix(prefix).is_some_and(|s| {
        s.len() == len
            && s.bytes()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
    })
}

impl Service {
    fn load(store: &Store, project: &Path, name: &str) -> R<Option<Self>> {
        let Some(value) = store.load(name)? else {
            return Ok(None);
        };
        Ok(Some(Self::decode(
            &workspace::project_id(project)?,
            name,
            value,
        )?))
    }

    fn all(store: &Store, project: &Path) -> R<Vec<Self>> {
        let checkout = workspace::project_id(project)?;
        store
            .records()?
            .into_iter()
            .map(|(name, value)| Self::decode(&checkout, &name, value))
            .collect()
    }

    fn decode(checkout: &str, name: &str, value: Value) -> R<Self> {
        let s: Self = serde_json::from_value(value).map_err(|_| "Invalid service record")?;
        if s.name != name
            || s.project != checkout
            || !hex(&s.layout_id, "", 64)
            || !hex(&s.approval, "", 64)
            || !hex(&s.instance, "nb-", 32)
            || !hex(&s.tag, "localhost/nativebuild:", 32)
            || !hex(&s.owner, "", 32)
            || !hex(&s.index, "sha256:", 64)
            || !hex(&s.manifest, "sha256:", 64)
            || s.port == Some(0)
            || s.resources.len() > 64
            || s.resources.iter().any(|k| !hex(k, "", 64))
            || s.resources.windows(2).any(|w| w[0] >= w[1])
        {
            return Err("Invalid service identity".into());
        }
        s.mounts.validate(checkout, &s.resources)?;
        if let Some(member) = &s.stack {
            member.validate()?;
        }
        if let Some(att) = &s.attachment {
            att.validate(checkout, name, &s.resources)?;
        }
        Ok(s)
    }

    fn network(&self) -> Option<&Network> {
        self.attachment.as_ref().map(|a| &a.network)
    }

    fn request(&self, project: &Path) -> R<Request> {
        let req = request(
            project,
            &self.name,
            &self.layout_id,
            &self.manifest,
            Settings {
                port: self.port,
                resources: &self.resources,
                network: self.network(),
                mounts: &self.mounts,
            },
        )?;
        if req.report["approval"] != self.approval {
            return Err("Service runtime or checkout changed after approval".into());
        }
        Ok(req)
    }

    fn session<'a>(
        &self,
        req: &'a Request,
        root: &'a Path,
        signals: &'a Interrupts,
    ) -> Session<'a> {
        Session {
            request: req,
            root,
            signals,
            name: self.instance.clone(),
            tag: self.tag.clone(),
            index: self.index.clone(),
            owner: self.owner.clone(),
            control_lease: None,
        }
    }

    fn summary(&self) -> Value {
        json!({"name":self.name,"state":self.state,"instance_id":self.instance,
            "generation":self.generation,"manifest_digest":self.manifest,
            "health_port":self.port,"runtime":"apple"})
    }

    fn save(&self, store: &Store) -> R<()> {
        store.save(&self.name, &serde_json::to_value(self)?)?;
        crate::timeline()?.service_event(&self.project, &self.manifest, &self.summary())
    }

    fn reserve(&self, retain: bool) -> R<()> {
        Claim::new(&self.project, &self.name, self.resources.clone()).reconcile(
            &self.instance,
            &self.owner,
            retain,
        )
    }

    fn transition(&mut self, store: &Store, state: State) -> R<()> {
        // Reconcile even when the previous controller exited between writes.
        // Unknown does not prove shutdown. Keep the last confirmed claim.
        match state {
            State::Healthy | State::Unhealthy | State::Stopping => self.reserve(true)?,
            State::Stopped => self.reserve(false)?,
            State::Starting | State::Unknown => (),
        }
        if state != self.state {
            self.state = state;
            self.save(store)?;
        }
        Ok(())
    }

    fn owned_instance(&self, session: &Session) -> R<Value> {
        let item = session.owned()?;
        let config = &item["configuration"];
        if config["image"]["reference"] != self.tag
            || config["image"]["descriptor"]["digest"] != self.index
        {
            return Err("Service image identity changed".into());
        }
        Ok(item)
    }

    fn checked(&self, session: &Session) -> R<Inspection> {
        let item = self.owned_instance(session)?;
        apple::verify_profile(
            &item["configuration"],
            self.network(),
            &self.instance,
            &self.mounts,
            &session.request.layout,
        )?;
        let status = &item["status"];
        let running = match status["state"].as_str() {
            Some("running") => true,
            Some("stopped") => false,
            _ => return Err("Unrecognized runtime state".into()),
        };
        let address = if let Some(att) = &self.attachment {
            let network = att.inspect(session)?;
            running
                .then(|| attachment::address(&network, &item))
                .transpose()?
        } else {
            None
        };
        Ok(Inspection {
            running,
            started: status["startedDate"].as_str().map(str::to_owned),
            address,
        })
    }

    fn require_stopped(&self, session: &Session) -> R<()> {
        // A runtime default such as inherited DNS may have blocked the first
        // start. Permit rollback only for the exact, never-started guest.
        if self.generation == 0
            && matches!(self.phase, Phase::Create | Phase::Removing)
            && (self.attachment.is_some() || !self.mounts.empty())
        {
            let item = self.owned_instance(session)?;
            let links = &item["configuration"]["networks"];
            if item["status"]["state"] != "stopped"
                || !item["status"]["startedDate"].is_null()
                || links.as_array().map(Vec::len) != Some(usize::from(self.attachment.is_some()))
                || self
                    .network()
                    .is_some_and(|network| links[0]["network"] != network.name)
            {
                return Err("Cannot verify the unstarted service for cleanup".into());
            }
            if let Some(att) = &self.attachment {
                att.inspect(session)?;
            }
            return Ok(());
        }
        if self.checked(session)?.running {
            return Err("Stop the service before removal".into());
        }
        Ok(())
    }

    fn observe(&self, session: &Session) -> R<(State, Option<Ipv4Addr>)> {
        self.mounts.recheck(&session.request.layout)?;
        let inspection = self.checked(session)?;
        if !inspection.running {
            return Ok((State::Stopped, None));
        }
        let Some(port) = self.port else {
            return Ok((State::Healthy, inspection.address));
        };
        let script=format!("fetch('http://127.0.0.1:{port}/health',{{redirect:'error',signal:AbortSignal.timeout(1500)}}).then(r=>process.exit(r.status===200?0:1),()=>process.exit(1))");
        let probe = session.control(
            "health probe",
            &[
                "exec",
                "--uid",
                "1000",
                "--gid",
                "1000",
                &self.instance,
                "node",
                "-e",
                &script,
            ],
            4,
        );
        if probe.is_ok() {
            return Ok((State::Healthy, inspection.address));
        }
        Ok(if self.checked(session)?.running {
            (State::Unhealthy, None)
        } else {
            (State::Stopped, None)
        })
    }

    fn start(&mut self, store: &Store, session: &Session) -> R<()> {
        if self.phase != Phase::Ready {
            return Err(
                "Incomplete service setup. Retry with the approved image or remove the service."
                    .into(),
            );
        }
        session.image()?;
        if !self.checked(session)?.running {
            store.require_idle(&self.instance)?;
            if let Some(att) = &self.attachment {
                att.check_ports()?;
            }
            if session.signals.cancelled() {
                return Err("Service start cancelled".into());
            }
            self.generation = self
                .generation
                .checked_add(1)
                .ok_or("Invalid service generation")?;
            self.state = State::Starting;
            self.save(store)?;
            self.mounts.recheck(&session.request.layout)?;
            self.reserve(true)?;
            // A sibling may fail during the durable writes above. Rollback
            // verifies shutdown before releasing this provisional claim.
            if self.stack.is_some() && session.signals.cancelled() {
                return Err("Stack start cancelled".into());
            }
            let known = names::Known::collect(store, self, session)?;
            session.control("service start", &["start", &self.instance], 60)?;
            known.send(session)?;
            names::publish(store, self, session)?;
        }
        let deadline = Instant::now() + READY_WAIT;
        loop {
            let (state, _) = self.observe(session)?;
            if state != State::Unhealthy
                || Instant::now() >= deadline
                || session.signals.cancelled()
            {
                self.transition(store, state)?;
                return if state == State::Healthy {
                    Ok(())
                } else {
                    Err(
                        "Service did not reach healthy state. Inspect container ps and logs."
                            .into(),
                    )
                };
            }
            std::thread::sleep(Duration::from_millis(150));
        }
    }

    fn stop(
        &mut self,
        store: &Store,
        session: &Session,
        received: Instant,
    ) -> R<Option<(f64, f64)>> {
        if !self.checked(session)?.running {
            self.transition(store, State::Stopped)?;
            return Ok(None);
        }
        self.transition(store, State::Stopping)?;
        let shutdown = Instant::now();
        let acknowledged_ms = shutdown.duration_since(received).as_secs_f64() * 1000.0;
        session.control(
            "service stop",
            &["stop", "--signal", "SIGTERM", "--time", "3", &self.instance],
            10,
        )?;
        if self.checked(session)?.running {
            return Err("Runtime still reports a running service".into());
        }
        let shutdown_ms = shutdown.elapsed().as_secs_f64() * 1000.0;
        self.transition(store, State::Stopped)?;
        Ok(Some((acknowledged_ms, shutdown_ms)))
    }

    fn remove(&mut self, store: &Store, session: &Session) -> R<()> {
        // A missing instance after an interrupted delete is safe only when a
        // complete inventory confirms absence. An inspection error proves nothing.
        let instance = present(session, false)?;
        let image = present(session, true)?;
        if instance {
            self.require_stopped(session)?;
        }
        store.require_idle(&self.instance)?;
        if image {
            session.image()?;
        }
        let remove_network = if let Some(att) = &self.attachment {
            att.last_member(store, session)?
        } else {
            false
        };
        // The instance is verified stopped or absent. Check the scheduler
        // identity before deleting anything, while still holding the lock.
        self.reserve(false)?;
        self.phase = Phase::Removing;
        self.state = State::Stopping;
        self.save(store)?;
        self.delete_resources(session, instance, image)?;
        if let Some(att) = self.attachment.as_ref().filter(|_| remove_network) {
            att.delete(session)?;
        }
        store.remove(&self.name)?;
        self.removed_event()
    }

    // Replacement retires one instance without releasing the surviving
    // service's claim, removing the shared network or deleting its record.
    fn delete_resources(&self, session: &Session, instance: bool, image: bool) -> R<()> {
        if instance {
            self.require_stopped(session)?;
            session.control("service deletion", &["delete", &self.instance], 15)?;
        }
        if image {
            session.image()?;
            session.control("image deletion", &["image", "delete", &self.tag], 10)?;
        }
        if present(session, false)? || present(session, true)? {
            return Err("Runtime resources remain after removal".into());
        }
        Ok(())
    }

    fn removed_event(&self) -> R<()> {
        let mut event = self.summary();
        event["state"] = json!("removed");
        crate::timeline()?.service_event(&self.project, &self.manifest, &event)
    }
}

fn present(session: &Session, image: bool) -> R<bool> {
    let (args, field, expected) = if image {
        (
            ["image", "list", "--format", "json"],
            "/configuration/name",
            &session.tag,
        )
    } else {
        (["ls", "-a", "--format", "json"], "/id", &session.name)
    };
    let items: Vec<Value> = serde_json::from_slice(&session.control("inventory", &args, 10)?)?;
    let mut found = false;
    for item in items {
        let id = item
            .pointer(field)
            .and_then(Value::as_str)
            .ok_or("Incomplete Apple inventory")?;
        if id == expected {
            if found {
                return Err("Ambiguous runtime identity".into());
            }
            found = true;
        }
    }
    Ok(found)
}

pub(crate) struct Saved {
    pub(crate) approval: String,
    pub(crate) stack: bool,
    pub(crate) reserved: bool,
}

/// Read how a saved service was started. Creates no state.
pub(crate) fn saved(project: &Path, name: &str) -> R<Option<Saved>> {
    validate_name(name)?;
    let Some(records) = Store::snapshot(project)? else {
        return Ok(None);
    };
    let checkout = workspace::project_id(project)?;
    records
        .get(name)
        .map(|value| {
            let service = Service::decode(&checkout, name, value.clone())?;
            Ok(Saved {
                approval: service.approval,
                stack: service.stack.is_some(),
                reserved: !service.resources.is_empty(),
            })
        })
        .transpose()
}

struct Launch<'a> {
    image: Option<&'a str>,
    port: Option<u16>,
    approval: &'a str,
    restart: bool,
    network: Option<Network>,
    mounts: Mounts,
    stack: Option<stack::Member>,
}

fn launch(
    target: &Target,
    options: Launch<'_>,
    specs: &[String],
    scheduler: &scheduler::Options,
    signals: &Interrupts,
) -> R<u8> {
    validate_name(&target.name)?;
    let target = Target {
        project: target.project.canonicalize()?,
        name: target.name.clone(),
    };
    let project = &target.project;
    let checkout = workspace::project_id(project)?;
    let keys = if options.image.is_some() {
        resources(project, specs, options.network.as_ref(), &options.mounts)?
    } else {
        // Never hold the checkout lock while waiting for capacity. Revalidate
        // the approval and reservation after admission under the lock.
        let store = Store::for_start(project, scheduler.no_wait)?;
        let saved = Service::load(&store, project, &target.name)?
            .ok_or("Use --image with a reviewed service plan on first start")?;
        if saved.approval != options.approval {
            return Err("Stale service approval".into());
        }
        saved.resources
    };
    let claim = Claim::new(&checkout, &target.name, keys);
    admitted(project, scheduler, signals, Some(&claim), || {
        if workspace::project_id(project)? != checkout {
            return Err("Service checkout changed during admission".into());
        }
        let store = Store::for_start(project, scheduler.no_wait)?;
        boot(&target, options, claim.resources(), signals, &store)
    })
}

fn boot(
    target: &Target,
    options: Launch<'_>,
    resources: &[String],
    signals: &Interrupts,
    store: &Store,
) -> R<u8> {
    let Launch {
        image,
        port,
        approval,
        restart,
        network,
        mounts,
        stack,
    } = options;
    let project = &target.project;
    let saved = Service::load(store, project, &target.name)?;
    if let Some(service) = &saved {
        stack::check_start(service, stack.as_ref())?;
    } else if store.jobs()?.contains_key(&target.name) {
        return Err("Review the prior job outcome before starting this name again".into());
    }
    let source = image
        .map(|s| {
            Options {
                image: s.into(),
                runtime: "apple".into(),
                platform: PLATFORM.into(),
            }
            .request()
        })
        .transpose()?;
    let existing = saved.as_ref().map(|s| s.request(project)).transpose()?;
    let req = match (&source, existing) {
        (Some(input), _) => plan(
            project,
            &target.name,
            input,
            port,
            resources,
            network.as_ref(),
            &mounts,
        )?,
        (_, Some(req)) => req,
        _ => return Err("Use --image with a reviewed service plan on first start".into()),
    };
    if req.report["project"] != store.project_id()
        || req.report["approval"] != approval
        || saved
            .as_ref()
            .is_some_and(|s| s.approval != approval || s.resources != resources)
    {
        return Err(
            "Missing or stale service approval. Review container plan for this checkout.".into(),
        );
    }
    let root = tempfile::tempdir()?;
    let mut staged = false;
    let stack_start = stack.is_some();
    let mut preparation = None;
    let mut service = if let Some(existing) = saved {
        existing
    } else {
        if let Some(volume) = mounts.name() {
            let legacy = legacy_volume_key(volume);
            if let Some(other) = Service::all(store, project)?
                .iter()
                .find(|s| s.resources.contains(&legacy))
            {
                return Err(format!(
                    "Service {} still reserves this volume the way an earlier release did. \
                     Remove that service and start it from a new plan first",
                    other.name
                )
                .into());
            }
        }
        let tag = format!("localhost/nativebuild:{}", apple::nonce()?);
        let input = source.as_ref().ok_or("Missing service layout")?;
        let index = image::runtime::stage(&input.layout, root.path(), &req.manifest, &tag)?;
        // Keep private staging parallel. Choose the shared network owner
        // only after the previous worker has finished guest creation.
        preparation = Some(store.prepare_guest()?);
        if signals.cancelled() {
            return Ok(130);
        }
        let attachment = Attachment::allocate(store, project, &target.name, network)?;
        staged = true;
        Service {
            name: target.name.clone(),
            project: store.project_id().into(),
            layout_id: req.report["layout_id"]
                .as_str()
                .ok_or("Missing layout identity")?
                .into(),
            manifest: req.manifest.clone(),
            index,
            tag,
            owner: apple::nonce()?,
            instance: format!("nb-{}", apple::nonce()?),
            port,
            resources: resources.to_vec(),
            attachment,
            mounts,
            stack,
            approval: approval.into(),
            state: State::Starting,
            generation: 0,
            phase: Phase::Import,
        }
    };
    service.mounts.recheck(project)?;
    let mut session = service.session(&req, root.path(), signals);
    session.control_lease = Some(store.control_lease()?);
    session.version()?;
    if signals.cancelled() {
        return Ok(130);
    }
    if service.phase == Phase::Removing {
        return Err("Finish removing the prior service first".into());
    }
    if service.phase == Phase::Import {
        let create_network = match &service.attachment {
            Some(att) if att.prepare(store, &session)? => Some(att),
            _ => None,
        };
        if staged {
            service.save(store)?;
        }
        if let Some(att) = create_network {
            if signals.cancelled() {
                return Ok(130);
            }
            att.create(&session)?;
        }
        if signals.cancelled() {
            return Ok(130);
        }
        if !present(&session, true)? {
            if !staged {
                let input = source
                    .as_ref()
                    .ok_or("Supply --image again to resume the interrupted import")?;
                let index =
                    image::runtime::stage(&input.layout, root.path(), &req.manifest, &service.tag)?;
                if index != service.index {
                    return Err("Service index changed during recovery".into());
                }
            }
            if signals.cancelled() {
                return Ok(130);
            }
            // The saved record and the network already exist, so a sibling can
            // import its own image now. Guest creation takes the turn again.
            let shared = preparation.take().is_some();
            session.control("image load", &["image", "load", "--input", "image.tar"], 90)?;
            if shared {
                preparation = Some(store.prepare_guest()?);
            }
        }
        session.image()?;
        service.phase = Phase::Create;
        store.save(&service.name, &serde_json::to_value(&service)?)?;
    }
    if signals.cancelled() {
        return Ok(130);
    }
    if service.phase == Phase::Create {
        session.image()?;
        if !present(&session, false)? {
            if let Some(att) = &service.attachment {
                att.inspect(&session)?;
            }
            if signals.cancelled() {
                return Ok(130);
            }
            session.create_instance(service.network(), &service.mounts)?;
        }
        service.checked(&session)?;
        service.phase = Phase::Ready;
        store.save(&service.name, &serde_json::to_value(&service)?)?;
    }
    drop(preparation);
    if signals.cancelled() {
        return Ok(130);
    }
    if restart {
        store.require_idle(&service.instance)?;
        session.image()?;
        if signals.cancelled() {
            return Ok(130);
        }
        service.stop(store, &session, Instant::now())?;
    }
    if stack_start {
        if service.stack.as_ref().is_some_and(|s| s.job) {
            return stack::complete_job(&mut service, store, &session);
        }
        if !staged {
            session.image()?;
            if service.observe(&session)?.0 != State::Healthy {
                return Err("Existing stack service is not healthy".into());
            }
            service.transition(store, State::Healthy)?;
            return Ok(0);
        }
    }
    service.start(store, &session)?;
    if !stack_start {
        println!("{}", service.summary());
    }
    Ok(0)
}

pub(super) fn require_detached(store: &Store, project: &Path, name: &str) -> R<()> {
    let keys = [
        volume_key(store.project_id(), name),
        legacy_volume_key(name),
    ];
    let mut used = Service::all(store, project)?
        .iter()
        .any(|s| s.mounts.name() == Some(name) || keys.iter().any(|k| s.resources.contains(k)));
    for key in &keys {
        used = used || crate::core::queue::service::retained(store.project_id(), key)?;
    }
    if used {
        return Err(
            "Remove all services using this volume before changing or backing up its data".into(),
        );
    }
    Ok(())
}

/// Saved state only. A guest can have stopped since the last live check.
pub(super) fn inventory(project: &Path) -> R<Value> {
    let checkout = workspace::project_id(project)?;
    let services = Store::snapshot(project)?
        .unwrap_or_default()
        .into_iter()
        .map(|(name, value)| Service::decode(&checkout, &name, value))
        .collect::<R<Vec<_>>>()?;
    let active = services
        .iter()
        .filter(|service| service.state != State::Stopped)
        .count() as u64;
    let rows: Vec<Value> = services
        .iter()
        .map(|service| {
            let mut row = service.summary();
            row["volume"] = json!(service.mounts.name());
            row["stack"] = json!(service.stack.is_some());
            row["network"] = json!(service.attachment.as_ref().map(|a| &a.network));
            row
        })
        .collect();
    let (volumes, backups) = super::volume::saved(&checkout)?;
    Ok(
        json!({"schema_version":1,"live":false,"services":rows,"volumes":volumes,"backups":backups,
        "guest_limits":{"active":active,"cpus":active * crate::core::queue::service::CPUS,
            "memory_mib":active * crate::core::queue::service::MEMORY_MIB}}),
    )
}

/// One sample for each guest. It creates no state and changes no service. A
/// guest without a verified sample is listed with `measured: false`.
fn usage(project: &Path, signals: &Interrupts) -> R<u8> {
    let checkout = workspace::project_id(project)?;
    let root = tempfile::tempdir()?;
    let mut rows = Vec::new();
    let mut total = [0u64; 2];
    for (name, value) in Store::snapshot(project)?.unwrap_or_default() {
        if signals.cancelled() {
            return Ok(130);
        }
        let service = Service::decode(&checkout, &name, value)?;
        if service.state == State::Stopped {
            continue;
        }
        let sample = (|| -> R<Option<[u64; 2]>> {
            let req = service.request(project)?;
            let session = service.session(&req, root.path(), signals);
            session.version()?;
            if !service.checked(&session)?.running {
                return Ok(None);
            }
            session.usage().map(Some)
        })();
        match sample {
            Ok(None) => (),
            Ok(Some(now)) => {
                rows.push(
                    json!({"name":name,"measured":true,"memory_bytes":now[0],"cpu_us":now[1]}),
                );
                for (sum, value) in total.iter_mut().zip(now) {
                    *sum = sum.saturating_add(value);
                }
            }
            Err(_) => rows.push(json!({"name":name,"measured":false})),
        }
    }
    println!(
        "{}",
        json!({"schema_version":1,"services":rows,"memory_bytes":total[0],"cpu_us":total[1]})
    );
    Ok(0)
}

fn list(project: &Path, signals: &Interrupts) -> R<u8> {
    let store = Store::open(project)?;
    let root = tempfile::tempdir()?;
    let mut rows = Vec::new();
    for mut service in Service::all(&store, project)? {
        if signals.cancelled() {
            return Ok(130);
        }
        let observed = (|| -> R<State> {
            let req = service.request(project)?;
            let session = service.session(&req, root.path(), signals);
            session.version()?;
            Ok(service.observe(&session)?.0)
        })()
        .unwrap_or(State::Unknown);
        service.transition(&store, observed)?;
        rows.push(service.summary());
    }
    println!("{}", serde_json::to_string(&rows)?);
    Ok(0)
}

fn discover(target: &Target, port: Option<u16>, signals: &Interrupts) -> R<u8> {
    let project = target.project.canonicalize()?;
    let store = Store::open(&project)?;
    let mut candidates = Service::all(&store, &project)?
        .into_iter()
        .filter(|service| {
            service
                .network()
                .is_some_and(|net| net.aliases.contains(&target.name))
        });
    let mut service = candidates
        .next()
        .ok_or("No such service or alias in this checkout")?;
    if candidates.next().is_some() || service.phase != Phase::Ready {
        return Err("Ambiguous or incomplete service attachment".into());
    }
    let req = service.request(&project)?;
    let root = tempfile::tempdir()?;
    let session = service.session(&req, root.path(), signals);
    session.version()?;
    let (state, address) = service.observe(&session).unwrap_or((State::Unknown, None));
    service.transition(&store, state)?;
    if state != State::Healthy {
        return Err("Service is not healthy".into());
    }
    let net = service.network().ok_or("Missing service network")?;
    let result = if let Some(guest) = port {
        let publish = net
            .ports
            .iter()
            .find(|p| p.guest == guest)
            .ok_or("Guest port is not published")?;
        json!({"service":service.name,"host":"127.0.0.1","port":publish.host,"guest_port":guest,"protocol":"tcp"})
    } else {
        let ip = address.ok_or("Missing verified guest address")?;
        json!({"service":service.name,"address":ip,"network":net.name,"hostname":net.fqdn(&target.name)})
    };
    println!("{result}");
    Ok(0)
}

pub(crate) fn log_tail(data: &[u8], limit: usize) -> R<String> {
    // Redact before truncating so that a size boundary cannot detach a
    // sensitive value from the key that identified it.
    let sensitive = regex::Regex::new(
        r"(?i)token|password|passwd|secret|api[-_ ]?key|private[-_ ]?key|authorization|bearer\s+|cookie|credentials?|://[^/\s]+@",
    )?;
    let text = String::from_utf8_lossy(data);
    let mut lines = Vec::new();
    let mut size = 0;
    for line in text.lines().rev().take(limit) {
        let clean = if line.len() > 4096
            || line.chars().any(|c| c.is_control() && c != '\t')
            || sensitive.is_match(line)
        {
            "[REDACTED]"
        } else {
            line
        };
        if size + clean.len() + 1 > 64 * 1024 {
            break;
        }
        size += clean.len() + 1;
        lines.push(clean);
    }
    lines.reverse();
    let mut result = lines.join("\n");
    if !lines.is_empty() {
        result.push('\n')
    }
    Ok(result)
}

fn guest(
    service: &Service,
    session: &Session,
    execution: &Execution,
    approval: Option<&str>,
    store: Store,
) -> R<u8> {
    if service.phase != Phase::Ready {
        return Err("Service is not available for execution".into());
    }
    service.mounts.recheck(&session.request.layout)?;
    let item = service.checked(session)?;
    if !item.running {
        return Err("Start the service before executing a command".into());
    }
    let started = item
        .started
        .as_deref()
        .filter(|value| !value.is_empty())
        .ok_or("Cannot identify the running service generation")?;
    if execution
        .command
        .first()
        .is_none_or(|s| s.is_empty() || s.starts_with('-'))
    {
        return Err("Expected an explicit guest executable".into());
    }
    let mut review = json!({
        "action":"exec","project":service.project,"service":service.name,
        "instance_id":service.instance,"generation":service.generation,
        "started":started,"manifest_digest":service.manifest,
        "service_approval":service.approval,"interactive":execution.interactive,
        "argument_count":execution.command.len(),"command_digest":hash(&json!(execution.command))?,
    });
    let digest = hash(&review)?;
    let Some(approval) = approval else {
        review["approval"] = json!(digest);
        println!("{review}");
        return Ok(0);
    };
    if approval != digest {
        return Err("Stale exec approval. Review the exact command and service generation.".into());
    }
    let mut args = vec!["exec", "--uid", "1000", "--gid", "1000"];
    if execution.interactive {
        args.push("--interactive");
    }
    args.push(&service.instance);
    args.extend(execution.command.iter().map(String::as_str));
    let mut command = session.command(&args)?;
    store.bind_exec(&service.instance, &mut command)?;
    if execution.interactive {
        // Keep terminal reads in the foreground parent, outside the
        // supervised CLI's separate process group.
        use std::os::fd::OwnedFd;
        let (reader, mut writer) = std::os::unix::net::UnixStream::pair()?;
        command.stdin(OwnedFd::from(reader));
        std::thread::spawn(move || {
            let _ = std::io::copy(&mut std::io::stdin().lock(), &mut writer);
        });
    }
    // Keep approval and spawn serialized, then allow a concurrent stop even
    // if the console stays open.
    let mut guard = Some(store);
    let code = task::supervise_with(
        &mut command,
        || Ok(session.signals.cancelled()),
        || {
            drop(guard.take());
            session.signals.wait()
        },
    )?;
    Ok(code.map_or(130, |s| {
        s.code().and_then(|c| u8::try_from(c).ok()).unwrap_or(1)
    }))
}

pub(super) fn execute(action: Action) -> R<u8> {
    let received = Instant::now();
    let signals = task::interrupts()?;
    let target = match &action {
        Action::Ps { project } => return list(project, &signals),
        Action::Usage { project } => return usage(project, &signals),
        Action::Resolve(target) => return discover(target, None, &signals),
        Action::Endpoint { target, guest_port } => {
            return discover(target, Some(*guest_port), &signals)
        }
        Action::Start {
            target,
            image,
            health_port,
            approve,
            scheduler,
            reserve,
            network,
            storage,
        } => {
            if image.is_none() && storage.requested() {
                return Err(
                    "Supply --image with the storage settings from the approved plan".into(),
                );
            }
            if image.is_none() && network.network.is_some() {
                return Err(
                    "Supply --image with the network settings from the approved plan".into(),
                );
            }
            return launch(
                target,
                Launch {
                    image: image.as_deref(),
                    port: *health_port,
                    approval: approve,
                    restart: false,
                    stack: None,
                    mounts: storage.plan(&target.project)?,
                    network: network
                        .plan(&workspace::project_id(&target.project)?, &target.name)?,
                },
                reserve,
                scheduler,
                &signals,
            );
        }
        Action::Restart { options, scheduler } => {
            return launch(
                &options.target,
                Launch {
                    image: None,
                    port: None,
                    approval: &options.approve,
                    restart: true,
                    stack: None,
                    network: None,
                    mounts: Mounts::default(),
                },
                &[],
                scheduler,
                &signals,
            )
        }
        Action::Stop(target) | Action::Logs { target, .. } => target,
        Action::Rm(options) => &options.target,
        Action::ExecPlan(execution) | Action::Exec { execution, .. } => &execution.target,
        _ => unreachable!(),
    };
    let store = Store::open(&target.project)?;
    let mut service = Service::load(&store, &target.project, &target.name)?
        .ok_or("No such service for this checkout")?;
    if matches!(&action,Action::Rm(o) if o.approve!=service.approval) {
        return Err("Stale service removal approval".into());
    }
    let _stack_lease =
        if service.stack.is_some() && matches!(&action, Action::Stop(_) | Action::Rm(_)) {
            let lease = store.stack_lease()?;
            stack::require_leaf(&store, &target.project, &target.name)?;
            Some(lease)
        } else {
            None
        };
    let req = service.request(&target.project)?;
    let root = tempfile::tempdir()?;
    let mut session = service.session(&req, root.path(), &signals);
    if matches!(&action, Action::Stop(_) | Action::Rm(_)) {
        session.control_lease = Some(store.control_lease()?);
    }
    session.version()?;
    match &action {
        Action::Stop(_) => {
            let timing = service.stop(&store, &session, received)?;
            let mut result = service.summary();
            if let Some((ack, shutdown)) = timing {
                result["acknowledged_ms"] = json!(ack);
                result["shutdown_ms"] = json!(shutdown);
            }
            println!("{result}");
        }
        Action::Rm(_) => {
            service.remove(&store, &session)?;
            println!("{}", json!({"name":target.name,"state":"removed"}));
        }
        Action::Logs { tail, .. } => {
            service.checked(&session)?;
            let data = session.control(
                "logs",
                &["logs", "-n", &tail.to_string(), &service.instance],
                10,
            )?;
            let output = log_tail(&data, usize::from(*tail))?;
            std::io::stdout().write_all(output.as_bytes())?;
        }
        Action::ExecPlan(e) => return guest(&service, &session, e, None, store),
        Action::Exec { execution, approve } => {
            return guest(&service, &session, execution, Some(approve), store)
        }
        _ => unreachable!(),
    }
    Ok(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn logs_limit_bytes_and_lines_without_splitting_secrets() {
        let text="discard\nok\nTEST_TOKEN=should-not-appear\nAuthorization: Bearer hidden\nhttps://user:pass@example.org\n";
        assert_eq!(
            log_tail(text.as_bytes(), 4).unwrap(),
            "ok\n[REDACTED]\n[REDACTED]\n[REDACTED]\n"
        );
        assert!(
            log_tail(("x".repeat(4096) + "\n").repeat(200).as_bytes(), 200)
                .unwrap()
                .len()
                <= 65536
        );
        assert_eq!(
            log_tail("token=".repeat(5000).as_bytes(), 1).unwrap(),
            "[REDACTED]\n"
        );
    }
}
