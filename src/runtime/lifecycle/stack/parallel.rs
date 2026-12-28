//! One permit and worker lease per service. The stack controller keeps the
//! operation lease across the graph, never a checkout lock across a queue wait.
use super::*;
use crate::core::scheduler::{Claims, Class};
use std::sync::{Arc, Mutex, Weak};

pub(super) struct Group<'a> {
    budget: &'a Value,
    store: Mutex<Weak<Store>>,
    // Independent from the controller's user interrupt. A failed sibling
    // stops further work without changing a failed report to cancelled.
    stop: Interrupts,
}

impl<'a> Group<'a> {
    pub(super) fn new(budget: &'a Value) -> R<Self> {
        Ok(Self {
            budget,
            store: Mutex::default(),
            stop: task::interrupts()?,
        })
    }

    // Also cover unwinding. The inner guard runs before the worker releases
    // its permit, so queued siblings cannot acquire newly freed capacity and boot.
    pub(super) fn guarded<T>(&self, work: impl FnOnce() -> R<T>) -> R<T> {
        struct Abort<'a>(Option<&'a Interrupts>);
        impl Drop for Abort<'_> {
            fn drop(&mut self) {
                if let Some(stop) = self.0 {
                    stop.cancel();
                }
            }
        }
        let mut abort = Abort(Some(&self.stop));
        let value = work()?;
        abort.0 = None;
        Ok(value)
    }

    fn checkout(&self, project: &Path) -> R<Arc<Store>> {
        let mut holder = self
            .store
            .lock()
            .map_err(|_| "Checkout acquisition interrupted")?;
        if let Some(store) = holder.upgrade() {
            store.check_lock()?;
            return Ok(store);
        }
        let store = Arc::new(Store::open(project)?);
        *holder = Arc::downgrade(&store);
        Ok(store)
    }

    pub(super) fn start(
        &self,
        controller: &Controller,
        target: &Target,
        options: Launch<'_>,
    ) -> R<Started> {
        let name = &target.name;
        validate_name(name)?;
        let target = Target {
            project: target.project.canonicalize()?,
            name: name.clone(),
        };
        let project = &target.project;
        let checkout = workspace::project_id(project)?;
        let keys = resources(project, &[], options.network.as_ref(), &options.mounts)?;
        let claim = Claim::new(&checkout, name, keys);
        let signals = self.stop.worker()?;
        let admission = scheduler::enter(
            project,
            "image",
            &scheduler::Options::default(),
            || {
                let mut claims = Claims::new(Class::Heavy);
                claims.exclusive("worker", "apple");
                claims.service(&claim);
                claims.stack_start(&checkout, &controller.attempt);
                Ok(claims)
            },
            || Ok(signals.cancelled()),
        )?
        .ok_or("Parallel stack start interrupted")?;
        admission.scope(|| {
            self.guarded(|| {
                admission.validate(Class::Heavy, None)?;
                if !admission.matches_stack_policy(self.budget) {
                    return Err("Scheduler changed after stack review".into());
                }
                let store = self.checkout(project)?;
                if store.project_id() != checkout
                    || workspace::project_id(project)? != checkout
                    || signals.cancelled()
                {
                    return Err("Stack start invalidated during admission".into());
                }
                if boot(&target, options, claim.resources(), &signals, &store)? != 0 {
                    return Err("Stack start interrupted".into());
                }
                controller.outcome(&store, name)
            })
        })
    }
}
