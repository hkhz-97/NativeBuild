//! Bridge a reviewed stack to the existing Apple service lifecycle. The
//! durable member and a per-attempt nonce distinguish recovery from adoption.
mod parallel;
mod replace;
use super::*;
use crate::runtime::volume::StorageArgs;
pub(crate) use replace::Replacement;
use std::collections::BTreeMap;
use std::fs::File;
use std::process::Stdio;

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Member {
    scope: String,
    attempt: String,
    dependencies: BTreeMap<String, String>,
    pub(super) job: bool,
    completed: bool,
}

impl Member {
    fn receipt(&self, approval: &str) -> R<String> {
        hash(&json!([self.scope, approval, self.dependencies]))
    }

    pub(super) fn validate(&self) -> R<()> {
        if !hex(&self.scope, "", 64)
            || !hex(&self.attempt, "", 32)
            || (self.completed && !self.job)
            || self
                .dependencies
                .keys()
                .any(|name| validate_name(name).is_err())
        {
            return Err("Invalid stack membership".into());
        }
        Ok(())
    }

    fn matches(&self, other: &Self) -> bool {
        self.scope == other.scope
            && self.dependencies == other.dependencies
            && self.job == other.job
    }
}

pub(super) fn require_leaf(store: &Store, project: &Path, name: &str) -> R<()> {
    if Service::all(store, project)?.iter().any(|peer| {
        peer.stack
            .as_ref()
            .is_some_and(|m| m.dependencies.contains_key(name))
    }) {
        return Err("A dependent service still exists. Review the stack with down first.".into());
    }
    Ok(())
}

pub(super) fn check_start(service: &Service, desired: Option<&Member>) -> R<()> {
    match (&service.stack, desired) {
        (None, None) => Ok(()),
        (Some(existing), Some(requested))
            if existing.matches(requested) && service.phase == Phase::Ready =>
        {
            Ok(())
        }
        _ => Err("Service belongs to another plan or requires recovery".into()),
    }
}

pub(crate) struct Spec {
    pub name: String,
    pub image: String,
    pub port: Option<u16>,
    pub aliases: Vec<String>,
    pub publish: Vec<String>,
    pub volume: Option<(String, String)>,
    pub source: Option<String>,
    pub job: bool,
    pub dependencies: BTreeMap<String, String>,
}

pub(crate) struct Plan {
    spec: Spec,
    network: Network,
    layout: std::path::PathBuf,
    manifest: String,
    pub review: Value,
}

// Verify each distinct layout/digest pair once in this review, even when
// multiple services use the same image. Staging still verifies private copies.
// A service saved under the same approval already imported its image. If that
// import was interrupted, staging verifies the layout before the next attempt.
pub(crate) fn invalid_images<'a>(
    project: &Path,
    plans: &'a BTreeMap<String, Plan>,
    workers: usize,
) -> Vec<&'a str> {
    let mut groups = BTreeMap::new();
    for (name, plan) in plans {
        if saved(project, name)
            .ok()
            .flatten()
            .is_some_and(|service| plan.review["approval"] == service.approval)
        {
            continue;
        }
        groups
            .entry((&plan.layout, &plan.manifest))
            .or_insert_with(Vec::new)
            .push(name.as_str());
    }
    let groups: Vec<_> = groups.into_iter().collect();
    let mut failed = Vec::new();
    for chunk in groups.chunks(workers) {
        std::thread::scope(|scope| {
            let mut active = Vec::new();
            for ((path, digest), names) in chunk {
                let check = || image::runtime::review(path, digest).is_ok();
                if let Ok(handle) = std::thread::Builder::new().spawn_scoped(scope, check) {
                    active.push((names, handle));
                } else if !check() {
                    failed.extend_from_slice(names);
                }
            }
            for (names, handle) in active {
                if !handle.join().unwrap_or(false) {
                    failed.extend_from_slice(names);
                }
            }
        });
    }
    failed
}

impl Spec {
    fn storage(&self, project: &Path) -> R<Mounts> {
        StorageArgs::stack(self.volume.clone(), self.source.clone()).plan(project)
    }

    pub fn plan(self, project: &Path) -> R<Plan> {
        let input = Options {
            image: self.image.clone(),
            runtime: "apple".into(),
            platform: PLATFORM.into(),
        }
        .request()?;
        let network = Network::plan(
            &workspace::project_id(project)?,
            &self.name,
            &self.aliases,
            &self.publish,
        )?;
        let mounts = self.storage(project)?;
        let keys = resources(project, &[], Some(&network), &mounts)?;
        let req = plan(
            project,
            &self.name,
            &input,
            self.port,
            &keys,
            Some(&network),
            &mounts,
        )?;
        let mut review = req.report;
        // The per-service approval still binds the CLI and home identities.
        review.as_object_mut().unwrap().remove("runtime_identity");
        review["job"] = json!(self.job);
        review["dependencies"] = json!(self.dependencies);
        if self.job {
            review["health"] = json!({"kind":"exit_zero","timeout_seconds":300});
        }
        Ok(Plan {
            spec: self,
            network,
            layout: input.layout,
            manifest: input.manifest,
            review,
        })
    }
}

pub(crate) enum Started {
    New,
    Healthy,
    Completed,
}

pub(crate) struct Controller<'a> {
    project: &'a Path,
    plans: &'a BTreeMap<String, Plan>,
    scope: String,
    attempt: String,
    signals: Interrupts,
    parallel: Option<parallel::Group<'a>>,
    _lease: File,
}

impl<'a> Controller<'a> {
    pub fn open(
        project: &'a Path,
        plans: &'a BTreeMap<String, Plan>,
        files: &[String],
        down: bool,
        parallel_budget: Option<&'a Value>,
    ) -> Result<Self, &'static str> {
        let unavailable = |_| "stack_state_unavailable";
        let store = Store::open(project).map_err(unavailable)?;
        let controller = Self {
            project,
            plans,
            scope: hash(&json!({"project":store.project_id(),"files":files}))
                .map_err(unavailable)?,
            attempt: apple::nonce().map_err(unavailable)?,
            signals: task::interrupts().map_err(unavailable)?,
            parallel: parallel_budget
                .map(parallel::Group::new)
                .transpose()
                .map_err(unavailable)?,
            _lease: store.stack_lease().map_err(|_| "stack_busy")?,
        };
        // Check the whole selection before mutating any service. Repeat the
        // identity checks under the registry lock at the point of mutation.
        let existing = Service::all(&store, project).map_err(unavailable)?;
        for (name, receipt) in store.jobs().map_err(unavailable)? {
            let Some(plan) = plans.get(&name) else {
                continue;
            };
            if !plan.spec.job
                || controller.receipt(plan).map_err(unavailable)? != receipt
                || (!down
                    && !existing.iter().any(|service| {
                        service.name == name
                            && service
                                .stack
                                .as_ref()
                                .is_some_and(|member| member.completed)
                    }))
            {
                return Err("job_outcome_requires_review");
            }
        }
        for saved in existing {
            if let Some(plan) = plans.get(&saved.name) {
                controller
                    .verify(&saved, plan)
                    .map_err(|_| "stack_conflict")?;
                if !down {
                    check_start(&saved, Some(&controller.member(plan)))
                        .map_err(|_| "incomplete_service")?;
                }
            } else if down
                && saved
                    .stack
                    .as_ref()
                    .is_some_and(|s| s.dependencies.keys().any(|name| plans.contains_key(name)))
            {
                return Err("unselected_dependent");
            }
        }
        Ok(controller)
    }

    pub fn cancelled(&self) -> bool {
        self.signals.cancelled()
    }

    fn member(&self, plan: &Plan) -> Member {
        Member {
            scope: self.scope.clone(),
            attempt: self.attempt.clone(),
            job: plan.spec.job,
            dependencies: plan.spec.dependencies.clone(),
            completed: false,
        }
    }

    fn receipt(&self, plan: &Plan) -> R<String> {
        self.member(plan).receipt(
            plan.review["approval"]
                .as_str()
                .ok_or("Missing service approval")?,
        )
    }

    fn verify(&self, service: &Service, plan: &Plan) -> R<()> {
        if !service
            .stack
            .as_ref()
            .is_some_and(|s| s.matches(&self.member(plan)))
            || plan.review["approval"] != service.approval
            || plan.review["project"] != service.project
        {
            return Err("Service ownership or settings differ from the stack plan".into());
        }
        Ok(())
    }

    pub fn start(&self, name: &str) -> R<Started> {
        if let Some(group) = &self.parallel {
            return group.guarded(|| self.start_service(name));
        }
        self.start_service(name)
    }

    fn start_service(&self, name: &str) -> R<Started> {
        let plan = &self.plans[name];
        let target = Target {
            project: self.project.into(),
            name: name.into(),
        };
        let launch_options = Launch {
            image: Some(&plan.spec.image),
            port: plan.spec.port,
            approval: plan.review["approval"]
                .as_str()
                .ok_or("Missing service approval")?,
            restart: false,
            network: Some(plan.network.clone()),
            mounts: plan.spec.storage(self.project)?,
            stack: Some(self.member(plan)),
        };
        if let Some(group) = &self.parallel {
            return group.start(self, &target, launch_options);
        }
        if launch(
            &target,
            launch_options,
            &[],
            &scheduler::Options::default(),
            &self.signals,
        )? != 0
        {
            return Err("Stack start interrupted".into());
        }
        let store = Store::open(self.project)?;
        self.outcome(&store, name)
    }

    fn outcome(&self, store: &Store, name: &str) -> R<Started> {
        let service = Service::load(store, self.project, name)?.ok_or("Service disappeared")?;
        self.verify(&service, &self.plans[name])?;
        let member = service.stack.as_ref().unwrap();
        if member.attempt == self.attempt {
            Ok(Started::New)
        } else if member.completed {
            Ok(Started::Completed)
        } else {
            Ok(Started::Healthy)
        }
    }

    pub fn remove(&self, name: &str, rollback: bool) -> R<bool> {
        let store = Store::open(self.project)?;
        let plan = &self.plans[name];
        let clear_receipt = || -> R<()> {
            if !rollback && plan.spec.job {
                store.forget_job(name, &self.receipt(plan)?)?;
            }
            Ok(())
        };
        let Some(mut service) = Service::load(&store, self.project, name)? else {
            clear_receipt()?;
            return Ok(false);
        };
        self.verify(&service, plan)?;
        if rollback && service.stack.as_ref().unwrap().attempt != self.attempt {
            return Ok(false);
        }
        require_leaf(&store, self.project, name)?;
        let req = service.request(self.project)?;
        let root = tempfile::tempdir()?;
        let mut session = service.session(&req, root.path(), &self.signals);
        session.control_lease = Some(store.control_lease()?);
        session.version()?;
        if service.phase == Phase::Ready && present(&session, false)? {
            service.stop(&store, &session, Instant::now())?;
        }
        service.remove(&store, &session)?;
        clear_receipt()?;
        Ok(true)
    }
}

// A completion receipt is valid only for the same verified, stopped instance.
// If the controller died after dispatch, the job's outcome is unknown. A
// second up must never silently run a potentially destructive migration again.
pub(super) fn complete_job(service: &mut Service, store: &Store, session: &Session) -> R<u8> {
    session.image()?;
    service.require_stopped(session)?;
    if service.stack.as_ref().unwrap().completed {
        return Ok(0);
    }
    if service.generation != 0 {
        return Err("Previous job outcome unknown".into());
    }
    if session.signals.cancelled() {
        return Ok(130);
    }
    store.require_idle(&service.instance)?;
    service.generation = 1;
    service.state = State::Starting;
    service.save(store)?;
    service.mounts.recheck(&session.request.layout)?;
    service.reserve(true)?;
    store.record_job(
        &service.name,
        service.stack.as_ref().unwrap().receipt(&service.approval)?,
    )?;
    let known = names::Known::collect(store, service, session)?;
    let mut command = session.command(&["start", "--attach", &service.instance])?;
    command
        .stdin(store.control_lease()?)
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let deadline = Instant::now() + Duration::from_secs(300);
    // A failed lookup must not stop a job that already runs. Try again until the
    // names arrive or the job exits.
    let named = std::cell::Cell::new(false);
    let status = task::supervise(&mut command, session.signals, || {
        if !named.get() && known.send(session).is_ok() {
            named.set(names::publish(store, service, session).unwrap_or(false));
        }
        Ok(session.signals.cancelled() || Instant::now() >= deadline)
    })?;
    if !status.is_some_and(|s| s.success()) {
        return Err("Job did not exit successfully".into());
    }
    // The attached CLI can complete just before the VM reports shutdown.
    let until = Instant::now() + Duration::from_secs(8);
    while service.checked(session)?.running {
        if session.signals.cancelled() || Instant::now() >= until {
            return Err("Cannot confirm job shutdown".into());
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    service.stack.as_mut().unwrap().completed = true;
    service.transition(store, State::Stopped)?;
    Ok(0)
}
