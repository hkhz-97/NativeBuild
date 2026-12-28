//! The retained image is the rollback resource. The registry changes its
//! active instance and the replacement stage in the same durable write.
use super::*;
use std::path::PathBuf;

pub(crate) struct Replacement {
    project: PathBuf,
    name: String,
    claim: Claim,
    pub review: Value,
}

type Records = BTreeMap<String, Value>;

#[derive(Copy, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Stage {
    Preparing, // Only the image may have been imported. Old guest owns the name.
    Releasing, // Delete the stopped guest to release its network aliases.
    Testing,   // New guest may be starting. Retain the old image.
    Restoring, // Candidate is stopped or absent. Old guest owns the name again.
    Retiring,  // New guest passed readiness. Only old resources can be retired.
}

struct Pair {
    old: Service,
    next: Service,
    stage: Stage,
    recreate_prior: bool,
}

impl Replacement {
    pub fn preview(
        project: &Path,
        files: &[String],
        plans: &BTreeMap<String, Plan>,
        name: &str,
    ) -> Result<Self, &'static str> {
        let unavailable = |_| "replacement_state_unavailable";
        let target = plans.get(name).ok_or("unselected_replacement")?;
        let (records, journal) = Store::preview_replacement(project).map_err(unavailable)?;
        if journal.is_some() {
            return Err("replacement_pending_use_recover");
        }
        let checkout = workspace::project_id(project).map_err(unavailable)?;
        let scope = hash(&json!({"project":checkout,"files":files})).map_err(unavailable)?;
        let mut current = None;
        for (service, raw) in &records {
            let saved = Service::decode(&checkout, service, raw.clone()).map_err(unavailable)?;
            // Inspect the entire registry, including disabled profiles.
            if saved
                .stack
                .as_ref()
                .is_some_and(|s| s.dependencies.contains_key(name))
            {
                return Err("service_has_dependents");
            }
            let Some(desired) = plans.get(service) else {
                continue;
            };
            let member = saved.stack.as_ref().ok_or("not_stack_owned")?;
            if member.scope != scope
                || member.dependencies != desired.spec.dependencies
                || member.job != desired.spec.job
                || saved.phase != Phase::Ready
            {
                return Err("incompatible_membership");
            }
            saved.request(project).map_err(unavailable)?;
            if member.job {
                if !member.completed || saved.state != State::Stopped || service == name {
                    return Err("job_replacement_blocked");
                }
            } else if saved.state != State::Healthy {
                return Err("service_not_healthy");
            }
            if service == name {
                current = Some(saved);
            } else if desired.review["approval"] != saved.approval {
                return Err("multiple_service_changes");
            }
        }
        if plans.keys().any(|key| !records.contains_key(key)) {
            return Err("missing_stack_service");
        }
        let old = current.ok_or("missing_stack_service")?;
        if target.review["approval"] == old.approval {
            return Err("unchanged_service");
        }
        if old.network() != Some(&target.network)
            || json!(old.mounts) != json!(target.spec.storage(project).map_err(unavailable)?)
        {
            return Err("binding_change_requires_teardown");
        }
        if old.mounts.name().is_some() {
            return Err("writable_volume_replacement_blocked");
        }
        let review = json!({"service":name,"prior":old.summary(),"prior_layout_id":old.layout_id,
            "state_digest":hash(&json!([records,journal])).map_err(unavailable)?,
            "stop_before_start":true, "removes_stopped_guest_before_create":true,
            "rollback":"recreate_from_retained_image"});
        Ok(Self {
            project: project.into(),
            name: name.into(),
            claim: Claim::new(&checkout, name, old.resources),
            review,
        })
    }

    pub fn recovery(project: &Path, name: &str) -> R<Self> {
        let (records, journal) = Store::preview_replacement(project)?;
        let state_digest = hash(&json!([records, journal]))?;
        let pair = Pair::read(
            project,
            name,
            &records,
            journal.ok_or("No pending replacement")?,
        )?;
        let retire = pair.stage == Stage::Retiring;
        let review = json!({"version":1,"operation":"recover","service":name,"state_digest":state_digest,
            "project":pair.old.project,"stage":pair.stage,"executable":true,
            "prior":pair.old.summary(),"candidate":pair.next.summary(),
            "may_recreate_prior":!retire && pair.recreate_prior,
            "recovery":if retire {"retire"} else {"restore"}});
        Ok(Self {
            project: project.into(),
            name: name.into(),
            claim: Claim::new(&pair.old.project, name, pair.old.resources),
            review,
        })
    }

    pub fn apply(&self, plans: Option<&BTreeMap<String, Plan>>) -> Value {
        let mut outcome = None;
        let Ok(signals) = task::interrupts() else {
            return json!({"status":"failed","error":"signal_setup_failed"});
        };
        let run = || -> R<u8> {
            let store = Store::for_replacement(&self.project)?;
            let _lease = store.stack_lease()?;
            if self.review["state_digest"]
                != hash(&json!([store.records()?, store.replacement()?]))?
            {
                return Err("Stack changed while waiting for admission".into());
            }
            let root = tempfile::tempdir()?;
            let context = Context {
                store: &store,
                project: &self.project,
                root: root.path(),
                signals: &signals,
            };
            let mut failed = false;
            if let Some(plans) = plans {
                failed = context.replace(&self.name, plans).is_err();
            }
            // Read back the committed phase even if a write reported an error.
            // A rename may have succeeded before the directory sync failed.
            let Some(journal) = store.replacement()? else {
                return Err("Replacement did not start".into());
            };
            let mut pair = Pair::read(&self.project, &self.name, &store.records()?, journal)?;
            let retire = pair.stage == Stage::Retiring;
            outcome = Some(match context.finish(&mut pair) {
                Ok(State::Healthy) if retire => json!({"status":"ok","replaced":[self.name]}),
                Ok(State::Healthy) => {
                    json!({"status":if signals.cancelled() {"cancelled"} else if failed {"failed"} else {"ok"},
                    "restored":[self.name]})
                }
                Ok(state) => json!({"status":"failed","error":"replacement_service_not_healthy",
                    "service":self.name, "active": if retire {"candidate"} else {"prior"}, "state":state}),
                Err(_) => {
                    json!({"status":"failed","error":"replacement_recovery_required","service":self.name})
                }
            });
            Ok(0)
        };
        // Retiring a verified stopped guest needs no startup capacity.
        let result = if self.review["recovery"] == "retire" {
            let mut run = run;
            run()
        } else {
            admitted(
                &self.project,
                &scheduler::Options::default(),
                &signals,
                Some(&self.claim),
                run,
            )
        };
        match (result, outcome) {
            (Ok(0), Some(output)) => output,
            _ if signals.cancelled() => json!({"status":"cancelled"}),
            _ => json!({"status":"failed","error":"replacement_not_applied"}),
        }
    }
}

impl Pair {
    fn active(&self) -> &Service {
        match self.stage {
            Stage::Preparing | Stage::Releasing | Stage::Restoring => &self.old,
            Stage::Testing | Stage::Retiring => &self.next,
        }
    }

    fn persist(&mut self, store: &Store, stage: Stage) -> R<()> {
        self.stage = stage;
        let journal = json!({"name":self.old.name,"stage":stage,"old":self.old,"next":self.next,
            "recreate_prior":self.recreate_prior});
        store.replace(&self.old.name, &json!(self.active()), Some(&journal))
    }

    fn read(project: &Path, name: &str, records: &Records, journal: Value) -> R<Self> {
        if journal["name"] != name {
            return Err("Wrong replacement target".into());
        }
        let checkout = workspace::project_id(project)?;
        let decode = |raw: Value| Service::decode(&checkout, name, raw);
        let mut pair = Self {
            old: decode(journal["old"].clone())?,
            next: decode(journal["next"].clone())?,
            stage: serde_json::from_value(journal["stage"].clone())?,
            // Older journals never authorized deletion of the incumbent
            // before readiness and cannot recreate a missing guest.
            recreate_prior: journal
                .get("recreate_prior")
                .map(|v| v.as_bool().ok_or("Invalid replacement strategy"))
                .transpose()?
                .unwrap_or(false),
        };
        let active = decode(records.get(name).ok_or("Missing service")?.clone())?;
        // Service::start/stop persist progress independently within a phase.
        // Only lifecycle fields may differ from the last switch record.
        let mut expected = json!(pair.active());
        expected["generation"] = json!(active.generation);
        expected["state"] = json!(active.state);
        expected["phase"] = json!(active.phase);
        if expected != json!(active) {
            return Err("Replacement identity changed".into());
        }
        match pair.stage {
            Stage::Preparing | Stage::Releasing | Stage::Restoring => pair.old = active,
            Stage::Testing | Stage::Retiring => pair.next = active,
        }
        let (a, b) = (&pair.old, &pair.next);
        let member = a.stack.as_ref().ok_or("Missing stack membership")?;
        if member.job
            || (pair.stage == Stage::Preparing && pair.recreate_prior)
            || (pair.stage == Stage::Releasing
                && (!pair.recreate_prior || a.state != State::Stopped))
            || !b.stack.as_ref().is_some_and(|m| member.matches(m))
            || a.instance == b.instance
            || a.owner == b.owner
            || a.tag == b.tag
            || a.approval == b.approval
            || a.phase != Phase::Ready
            || a.attachment.is_none()
            || json!(a.attachment) != json!(b.attachment)
            || a.resources != b.resources
            || a.mounts.name().is_some()
            || json!(a.mounts) != json!(b.mounts)
        {
            return Err("Invalid replacement record".into());
        }
        a.request(project)?;
        b.request(project)?;
        Ok(pair)
    }
}

struct Context<'a> {
    project: &'a Path,
    root: &'a Path,
    store: &'a Store,
    signals: &'a Interrupts,
}

impl Context<'_> {
    fn session<'a>(&'a self, service: &Service, req: &'a Request) -> R<Session<'a>> {
        let mut session = service.session(req, self.root, self.signals);
        session.control_lease = Some(self.store.control_lease()?);
        Ok(session)
    }

    fn check(&self, service: &Service) -> R<()> {
        let req = service.request(self.project)?;
        let session = self.session(service, &req)?;
        session.version()?;
        session.image()?;
        if service.stack.as_ref().is_some_and(|m| m.completed) {
            return service.require_stopped(&session);
        }
        if service.observe(&session)?.0 != State::Healthy {
            return Err("Service not healthy".into());
        }
        Ok(())
    }

    fn replace(&self, name: &str, plans: &BTreeMap<String, Plan>) -> R<()> {
        let plan = &plans[name];
        let old = Service::load(self.store, self.project, name)?.ok_or("Missing incumbent")?;
        self.store.require_idle(&old.instance)?;
        let tag = format!("localhost/nativebuild:{}", apple::nonce()?);
        let index = image::runtime::stage(&plan.layout, self.root, &plan.manifest, &tag)?;
        for service in Service::all(self.store, self.project)? {
            if plans.contains_key(&service.name) {
                self.check(&service)?;
            }
        }
        let mut member = old.stack.clone().ok_or("Missing membership")?;
        member.attempt = apple::nonce()?;
        let next = Service {
            name: name.into(),
            project: old.project.clone(),
            layout_id: plan.review["layout_id"]
                .as_str()
                .ok_or("Missing layout")?
                .into(),
            manifest: plan.manifest.clone(),
            index,
            owner: apple::nonce()?,
            tag,
            instance: format!("nb-{}", apple::nonce()?),
            port: plan.spec.port,
            resources: old.resources.clone(),
            attachment: old.attachment.clone(),
            mounts: plan.spec.storage(self.project)?,
            stack: Some(member),
            approval: plan.review["approval"]
                .as_str()
                .ok_or("Missing approval")?
                .into(),
            generation: 0,
            phase: Phase::Import,
            state: State::Starting,
        };
        let mut pair = Pair {
            old,
            next,
            stage: Stage::Preparing,
            recreate_prior: false,
        };
        let old_req = pair.old.request(self.project)?;
        let old_session = self.session(&pair.old, &old_req)?;
        let req = pair.next.request(self.project)?;
        let session = self.session(&pair.next, &req)?;
        if self.signals.cancelled() || present(&session, true)? || present(&session, false)? {
            return Err("Cannot allocate candidate".into());
        }
        pair.persist(self.store, Stage::Preparing)?;
        session.control("image load", &["image", "load", "--input", "image.tar"], 90)?;
        session.image()?;
        if self.signals.cancelled() {
            return Err("Cancelled".into());
        }
        pair.old.stop(self.store, &old_session, Instant::now())?;
        if self.signals.cancelled() {
            return Err("Cancelled".into());
        }
        // Apple reserves aliases on stopped instances too. Journal permission
        // to reconstruct this guest before the first irreversible change.
        pair.recreate_prior = true;
        pair.persist(self.store, Stage::Releasing)?;
        self.release_guest(&pair.old, &old_session)?;
        pair.next.phase = Phase::Create;
        pair.persist(self.store, Stage::Testing)?;
        if self.signals.cancelled() {
            return Err("Cancelled".into());
        }
        session.create_instance(pair.next.network(), &pair.next.mounts)?;
        pair.next.require_stopped(&session)?;
        pair.next.checked(&session)?;
        pair.next.phase = Phase::Ready;
        pair.next.start(self.store, &session)?;
        // A failed final readiness check must still permit rollback.
        self.check(&pair.next)?;
        if self.signals.cancelled() {
            return Err("Cancelled".into());
        }
        pair.persist(self.store, Stage::Retiring)
    }

    fn finish(&self, pair: &mut Pair) -> R<State> {
        let old_req = pair.old.request(self.project)?;
        let prior = self.session(&pair.old, &old_req)?;
        let next_req = pair.next.request(self.project)?;
        let candidate = self.session(&pair.next, &next_req)?;
        prior.version()?;
        if pair.stage == Stage::Retiring {
            // Retirement may already have deleted the old guest. Verify the
            // new identity even if it has stopped since the commit.
            candidate.image()?;
            let (state, _) = pair.next.observe(&candidate)?;
            pair.next.transition(self.store, state)?;
            self.discard(&pair.old, &prior)?;
        } else {
            prior.image()?;
            if pair.stage == Stage::Testing {
                let exists = present(&candidate, false)?;
                if exists && pair.next.generation > 0 {
                    pair.next.stop(self.store, &candidate, Instant::now())?;
                } else {
                    if exists {
                        pair.next.require_stopped(&candidate)?;
                    }
                    pair.next.reserve(false)?;
                }
                if exists && pair.recreate_prior {
                    self.release_guest(&pair.next, &candidate)?;
                }
            }
            // Only transfer the name back once candidate shutdown is confirmed.
            if pair.stage != Stage::Restoring {
                pair.persist(self.store, Stage::Restoring)?;
            }
            // A first interrupt can arrive while stopping the candidate.
            // Give rollback its own cancellation flag before restarting.
            let rollback_signals = task::interrupts()?;
            let rollback = Context {
                signals: &rollback_signals,
                ..*self
            };
            let restore = rollback.session(&pair.old, &old_req)?;
            if pair.recreate_prior && !present(&restore, false)? {
                self.store.require_idle(&pair.old.instance)?;
                let attachment = pair.old.attachment.as_ref().ok_or("Missing network")?;
                attachment.inspect(&restore)?;
                attachment.check_ports()?;
                restore.image()?;
                restore.create_instance(pair.old.network(), &pair.old.mounts)?;
                pair.old.require_stopped(&restore)?;
            }
            if pair.old.start(self.store, &restore).is_err() {
                if rollback_signals.cancelled() {
                    return Err("Restoration interrupted".into());
                }
                restore.image()?;
                let (state, _) = pair.old.observe(&restore)?;
                pair.old.transition(self.store, state)?;
            }
            self.discard(&pair.next, &candidate)?;
        }
        self.store
            .replace(&pair.old.name, &json!(pair.active()), None)?;
        Ok(pair.active().state)
    }

    fn release_guest(&self, guest: &Service, session: &Session) -> R<()> {
        self.store.require_idle(&guest.instance)?;
        session.image()?;
        guest.require_stopped(session)?;
        session.control("release service aliases", &["delete", &guest.instance], 15)?;
        if present(session, false)? {
            return Err("Guest still holds its network aliases".into());
        }
        Ok(())
    }

    fn discard(&self, guest: &Service, session: &Session) -> R<()> {
        self.store.require_idle(&guest.instance)?;
        let exists = present(session, false)?;
        let image = present(session, true)?;
        if exists {
            guest.require_stopped(session)?;
        }
        if image {
            session.image()?;
        }
        guest.delete_resources(session, exists, image)?;
        guest.removed_event()
    }
}
