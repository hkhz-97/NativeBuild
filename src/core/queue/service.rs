//! Service startup and the verified guest overlap until readiness. A queued
//! request holds nothing. An admitted request carries a provisional VM key,
//! replaced by a durable claim before boot. No controller PID owns that claim.
use super::{immediate, lease, Demand, Plan};
use crate::{
    core::{
        config,
        scheduler::{resource_key, WORKFLOW_CHILD},
    },
    timeline::Timeline,
    R,
};
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::{json, Value};
use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

pub(crate) const CPUS: u64 = 2;
pub(crate) const MEMORY_MIB: u64 = 2048;
const GUEST: Demand = Demand {
    millicores: CPUS * 1000,
    memory_mib: MEMORY_MIB,
};
pub(super) const PREFIX: &str = "apple-vm:";

// Check the selected stack against an otherwise empty machine. Actual admission
// still accounts for other workloads, retained guests and pressure at each boot.
pub(crate) fn stack_budget(
    project: &Path,
    services: usize,
    jobs: usize,
    claims: bool,
    workers: usize,
) -> Result<Value, &'static str> {
    if std::env::var_os(WORKFLOW_CHILD).is_some() {
        return Err("nested_scheduler_entry");
    }
    let policy = config::execution(
        &crate::state_dir().map_err(|_| "invalid_scheduler_config")?,
        project,
        "image",
    )
    .map_err(|_| "invalid_scheduler_config")?;
    stack_policy(policy.as_ref(), services, jobs, claims, workers)
}

fn stack_policy(
    policy: Option<&Value>,
    services: usize,
    jobs: usize,
    claims: bool,
    workers: usize,
) -> Result<Value, &'static str> {
    if policy.is_none() && claims {
        return Err("scheduler_required");
    }
    let plan = policy
        .map(|p| Plan::for_task(p, true, false))
        .transpose()
        .map_err(|_| "invalid_scheduler_config")?
        .flatten();
    // Every overlapping start needs its own heavy admission. Operator
    // exclusives and one-shot jobs retain the serial execution contract.
    let slots = match policy {
        Some(policy)
            if jobs == 0
                && !policy["task"]["exclusive"]
                    .as_array()
                    .is_some_and(|v| !v.is_empty()) =>
        {
            [
                policy["scheduler"]["max_heavy"].as_u64(),
                policy["project"]["max_heavy"].as_u64(),
                policy["scheduler"]["max_workers"].as_u64(),
            ]
            .into_iter()
            .flatten()
            .fold(workers.min(services), |slots, n| slots.min(n as usize))
            .max(1)
        }
        _ => 1,
    };
    let mut report = stack_demand(plan, services, jobs, slots)?;
    report["strategy"] =
        policy.map_or_else(|| json!("legacy"), |p| p["scheduler"]["strategy"].clone());
    if let Some(policy) = policy {
        for key in ["machine_revision", "project_revision"] {
            report[key] = policy[key].clone();
        }
        report["max_heavy"] = policy["scheduler"]["max_heavy"].clone();
        report["project_max_heavy"] = policy["project"]["max_heavy"].clone();
    }
    Ok(report)
}

fn stack_demand(
    plan: Option<Plan>,
    services: usize,
    jobs: usize,
    mut slots: usize,
) -> Result<Value, &'static str> {
    // Job graphs run serially, with at most one transient VM.
    let guests = (services as u64).saturating_add(u64::from(jobs != 0));
    let mut demand = Demand {
        millicores: GUEST.millicores.saturating_mul(guests),
        memory_mib: GUEST.memory_mib.saturating_mul(guests),
    };
    if let Some(plan) = plan {
        if let Some(reason) = plan.exceeded(demand) {
            return Err(reason);
        }
        demand.add(plan.demand);
        // A stack that fits serially can still run when multiple simultaneous
        // image tasks would exceed the adaptive CPU or memory limit.
        for used in 1..slots {
            if plan.exceeded(demand).is_some() {
                slots = used;
                break;
            }
            demand.add(plan.demand);
        }
    }
    Ok(json!({
        "guest_vms": guests, "image_startup_slots": slots,
        "budgets": {
            "cpu_millicores": {"required": demand.millicores, "limit": plan.map(|p| p.settings.cpu_limit)},
            "memory_mib": {"required": demand.memory_mib, "limit": plan.map(|p| p.memory_limit)}
        }
    }))
}

pub(crate) struct Claim {
    key: String,
    resources: Vec<String>,
}

impl Claim {
    pub(crate) fn new(checkout: &str, name: &str, resources: Vec<String>) -> Self {
        let service = resource_key("service", name);
        Self {
            key: format!("{PREFIX}{checkout}:{service}"),
            resources,
        }
    }

    pub(crate) fn resources(&self) -> &[String] {
        &self.resources
    }

    pub(crate) fn extend(&self, keys: &mut Vec<String>) {
        keys.push(self.key.clone());
        keys.extend_from_slice(&self.resources);
    }

    // The caller holds the checkout lock and verifies the owner label and
    // image. Queue recovery must never interpret a dead CLI as a stopped VM.
    pub(crate) fn reconcile(&self, instance: &str, owner: &str, retain: bool) -> R<()> {
        let home = crate::state_dir()?;
        let db = Timeline::with_queue(&home)?;
        let changed = self.update(&db, instance, owner, retain)?;
        if changed {
            lease::notify(&home);
        }
        Ok(())
    }

    fn update(&self, db: &Timeline, instance: &str, owner: &str, retain: bool) -> R<bool> {
        let tx = immediate(db)?;
        if !exists(&tx)? {
            if !retain {
                return Ok(false);
            }
            tx.execute_batch(
                "CREATE TABLE scheduler_services (
                service TEXT PRIMARY KEY NOT NULL, owner TEXT NOT NULL,
                vm TEXT NOT NULL, resources TEXT NOT NULL
            )",
            )?;
        }
        let vm = resource_key("apple-vm", instance);
        let identity = resource_key("service-owner", owner);
        let resources = serde_json::to_string(&self.resources)?;
        let matches: Option<bool> = tx
            .query_row(
                "SELECT owner=? AND vm=? AND resources=? FROM scheduler_services WHERE service=?",
                params![identity, vm, resources, self.key],
                |row| row.get(0),
            )
            .optional()?;
        if matches == Some(false) {
            return Err("Scheduler service identity changed. Check the original instance.".into());
        }
        if matches.is_some() == retain {
            return Ok(false);
        }
        if retain {
            tx.execute(
                "INSERT INTO scheduler_services(service,owner,vm,resources) VALUES(?,?,?,?)",
                params![self.key, identity, vm, resources],
            )?;
        } else {
            tx.execute(
                "DELETE FROM scheduler_services WHERE service=?",
                [&self.key],
            )?;
        }
        tx.commit()?;
        Ok(true)
    }
}

fn exists(db: &Connection) -> R<bool> {
    Ok(db
        .prepare_cached(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='scheduler_services'",
        )?
        .exists([])?)
}

struct Entry {
    vm: Option<String>,
    resources: Vec<String>,
}

#[derive(Default)]
pub(super) struct Reservations {
    entries: BTreeMap<String, Entry>,
    vms: BTreeSet<String>,
    total: Demand,
}

fn marker(keys: &[String]) -> Option<&str> {
    keys.iter()
        .find(|k| k.starts_with(PREFIX))
        .map(String::as_str)
}

impl Reservations {
    pub(super) fn demand(&self) -> Demand {
        self.total
    }

    pub(super) fn report(&self) -> Vec<Value> {
        self.entries
            .iter()
            .map(|(key, entry)| Self::describe(key, entry))
            .collect()
    }

    fn describe(key: &str, entry: &Entry) -> Value {
        // Both admission and the durable reader validate the marker.
        let (checkout, service) = key[PREFIX.len()..].split_once(':').unwrap();
        json!({"checkout":checkout,"service":service,"runtime":"apple",
            "phase":if entry.vm.is_some() {"retained"} else {"startup"},
            "millicores":GUEST.millicores,"memory_mib":GUEST.memory_mib,
            "exclusive_count":entry.resources.len(),"measurement":"configured_limits"})
    }

    fn insert(&mut self, key: String, entry: Entry) {
        if entry
            .vm
            .as_ref()
            .is_none_or(|vm| self.vms.insert(vm.clone()))
        {
            self.total.add(GUEST);
        }
        self.entries.insert(key, entry);
    }

    pub(super) fn startup(&mut self, keys: &[String]) -> R<()> {
        if let Some(key) = marker(keys).filter(|k| !self.entries.contains_key(*k)) {
            validate(key)?;
            self.insert(
                key.to_owned(),
                Entry {
                    vm: None,
                    resources: Vec::new(),
                },
            );
        }
        Ok(())
    }

    pub(super) fn additional(&self, keys: &[String]) -> Demand {
        if marker(keys).is_some_and(|key| !self.entries.contains_key(key)) {
            GUEST
        } else {
            Demand::default()
        }
    }

    fn blockers<'a>(&'a self, keys: &'a [String]) -> impl Iterator<Item = (&'a String, &'a Entry)> {
        let own = marker(keys);
        self.entries.iter().filter(move |(key, entry)| {
            Some(key.as_str()) != own && entry.resources.iter().any(|k| keys.contains(k))
        })
    }

    pub(super) fn conflicts(&self, keys: &[String]) -> bool {
        self.blockers(keys).next().is_some()
    }

    pub(super) fn blocking_services(&self, keys: &[String]) -> Vec<Value> {
        self.blockers(keys)
            .map(|(key, entry)| Self::describe(key, entry))
            .collect()
    }
}

pub(super) fn validate(key: &str) -> R<()> {
    let digest = |v: &str| v.len() == 64 && v.bytes().all(|c| c.is_ascii_hexdigit());
    if !key
        .strip_prefix(PREFIX)
        .and_then(|v| v.split_once(':'))
        .is_some_and(|(a, b)| digest(a) && digest(b))
    {
        return Err("Invalid scheduler service identity".into());
    }
    Ok(())
}

pub(crate) fn retained(checkout: &str, resource: &str) -> R<bool> {
    if !crate::state_dir()?.join("timeline.sqlite3").try_exists()? {
        return Ok(false);
    }
    let prefix = format!("{PREFIX}{checkout}:");
    let reservations = durable(&crate::timeline()?.0)?;
    Ok(reservations.entries.iter().any(|(key, entry)| {
        key.starts_with(&prefix) && entry.resources.iter().any(|r| r == resource)
    }))
}

pub(super) fn durable(db: &Connection) -> R<Reservations> {
    let mut result = Reservations::default();
    if exists(db)? {
        let mut stmt = db.prepare_cached("SELECT service,vm,resources FROM scheduler_services")?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            let key: String = row.get(0)?;
            validate(&key)?;
            result.insert(
                key,
                Entry {
                    vm: Some(row.get(1)?),
                    resources: serde_json::from_str(&row.get::<_, String>(2)?)?,
                },
            );
        }
    }
    Ok(result)
}

// Reporting reads the same transaction as the short-lived task counters.
pub(super) fn active(db: &Connection) -> R<Reservations> {
    let mut result = durable(db)?;
    let mut stmt = db.prepare_cached(
        "SELECT resources FROM scheduler_tasks
        WHERE status IN ('admitted','running','quarantined') AND instr(resources,?)>0",
    )?;
    let mut rows = stmt.query([PREFIX])?;
    while let Some(row) = rows.next()? {
        result.startup(&serde_json::from_str::<Vec<String>>(
            &row.get::<_, String>(0)?,
        )?)?;
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::queue::{
        adaptive::{Settings, State},
        policy,
        tests::request,
        Occupancy, Snapshot,
    };

    fn plan(memory_limit: u64) -> Plan {
        Plan {
            settings: Settings {
                cores: 4,
                cpu_limit: 4000,
                reserve_mib: 0,
                pause_on_pressure: true,
            },
            memory_limit,
            demand: Demand {
                memory_mib: 1024,
                millicores: 2000,
            },
        }
    }

    #[test]
    fn stack_charges_all_services_and_one_serial_job_during_startup() -> R<()> {
        let mut adaptive = plan(7168);
        adaptive.settings.cpu_limit = 8000;
        let budget = stack_demand(Some(adaptive), 2, 1, 1)?;
        assert_eq!(budget, stack_demand(Some(adaptive), 2, 5, 1)?);
        assert_eq!(budget, stack_demand(Some(adaptive), 3, 0, 1)?);
        assert_eq!(budget["guest_vms"], 3);
        assert_eq!(budget["budgets"]["memory_mib"]["required"], 7168);
        assert_eq!(budget["budgets"]["cpu_millicores"]["required"], 8000);
        adaptive.memory_limit -= 1;
        assert_eq!(
            stack_demand(Some(adaptive), 2, 1, 1)
                .unwrap_err()
                .to_string(),
            "memory_budget"
        );
        adaptive.memory_limit += 1;
        adaptive.settings.cpu_limit -= 1;
        assert_eq!(
            stack_demand(Some(adaptive), 2, 1, 1)
                .unwrap_err()
                .to_string(),
            "cpu_budget"
        );
        assert!(stack_demand(Some(adaptive), 2, 0, 1).is_ok());
        Ok(())
    }

    #[test]
    fn concurrent_starts_charge_each_image_task_and_shrink_to_fit() -> R<()> {
        let mut adaptive = plan(8192);
        adaptive.settings.cpu_limit = 10_000;
        let two = stack_demand(Some(adaptive), 3, 0, 3)?;
        assert_eq!(two["image_startup_slots"], 2);
        assert_eq!(two["budgets"]["memory_mib"]["required"], 8192);
        assert_eq!(two["budgets"]["cpu_millicores"]["required"], 10_000);
        adaptive.memory_limit -= 1;
        assert_eq!(
            stack_demand(Some(adaptive), 3, 0, 3)?["image_startup_slots"],
            1
        );
        adaptive.memory_limit += 1;
        adaptive.settings.cpu_limit -= 1;
        assert_eq!(
            stack_demand(Some(adaptive), 3, 0, 3)?["image_startup_slots"],
            1
        );
        Ok(())
    }

    #[test]
    fn concurrent_starts_obey_operator_and_project_limits() -> R<()> {
        let mut policy = json!({"scheduler":{"strategy":"static","max_heavy":4,"max_workers":3},
            "project":{"max_heavy":2},"task":{"exclusive":[]}});
        let slots = |p: &Value, jobs| {
            stack_policy(Some(p), 6, jobs, false, 5).unwrap()["image_startup_slots"].clone()
        };
        assert_eq!(slots(&policy, 0), 2);
        policy["project"]["max_heavy"] = json!(4);
        assert_eq!(slots(&policy, 0), 3);
        assert_eq!(slots(&policy, 1), 1);
        policy["task"]["exclusive"] = json!(["database"]);
        assert_eq!(slots(&policy, 0), 1);
        assert_eq!(
            stack_policy(None, 6, 0, false, 5)?["image_startup_slots"],
            1
        );
        Ok(())
    }

    #[test]
    fn stack_claims_require_scheduling_and_only_public_policy_fields_are_reported() -> R<()> {
        assert!(stack_policy(None, 1, 0, true, 2).is_err());
        assert_eq!(stack_policy(None, 1, 0, false, 2)?["strategy"], "legacy");
        let policy = json!({
            "scheduler":{"strategy":"static", "max_heavy":2}, "project":{"max_heavy":1},
            "machine_revision":"machine", "project_revision":"project", "state_dir":"private"
        });
        let report = stack_policy(Some(&policy), 5, 0, true, 2)?;
        assert_eq!(report["strategy"], "static");
        assert_eq!(report["machine_revision"], "machine");
        assert_eq!(report["project_revision"], "project");
        assert_eq!(report["project_max_heavy"], 1);
        assert!(report["budgets"]["memory_mib"]["limit"].is_null());
        assert!(!report.to_string().contains("private"));
        Ok(())
    }

    #[test]
    fn retained_vm_survives_client_exit_without_consuming_a_slot() -> R<()> {
        let home = tempfile::tempdir()?;
        let db = Timeline::with_queue(home.path())?;
        let claim = Claim::new(&"a".repeat(64), "web", vec!["port".into()]);
        let mut startup = request("first", true, false, &[]);
        claim.extend(&mut startup.keys);
        startup.plan = Some(plan(3072));
        let mut used = Occupancy::default();
        assert_eq!(used.reason(&startup), None);
        startup.plan = Some(plan(3071));
        assert_eq!(used.reason(&startup), Some("memory_budget"));
        startup.plan = Some(plan(3072));
        used.services.startup(&startup.keys)?;
        assert_eq!(used.services.report()[0]["phase"], "startup");
        assert!(claim.update(&db, "vm", "owner", true)?);
        assert!(!claim.update(&db, "vm", "owner", true)?);
        assert!(claim.update(&db, "vm", "changed", false).is_err());
        assert!(claim.update(&db, "other", "owner", false).is_err());
        used = Occupancy::active(&db.0)?;
        used.services.startup(&startup.keys)?;
        assert_eq!(used.services.demand().memory_mib, 2048);
        assert_eq!(used.global.total, 0);
        assert_eq!(used.reason(&startup), None);
        let mut other = request("second", true, false, &["port"]);
        assert_eq!(used.reason(&other), Some("resource_conflict"));
        other.keys.clear();
        other.plan = Some(plan(3071));
        assert_eq!(used.reason(&other), Some("memory_budget"));
        other.plan = Some(plan(8192));
        other.plan.as_mut().unwrap().settings.cpu_limit = 3999;
        assert_eq!(used.reason(&other), Some("cpu_budget"));
        other.plan = Some(plan(8192));
        used.host = Some(Snapshot {
            state: State::default(),
            now: 1,
        });
        assert_eq!(used.reason(&other), Some("telemetry_unavailable"));
        other.heavy = false;
        assert_eq!(used.reason(&other), None);
        assert!(claim.update(&db, "vm", "owner", false)?);
        assert!(!claim.update(&db, "vm", "owner", false)?);
        assert!(active(&db.0)?.report().is_empty());
        Ok(())
    }

    #[test]
    fn shared_vm_retains_each_exclusion_until_its_last_owner_leaves() -> R<()> {
        let home = tempfile::tempdir()?;
        let db = Timeline::with_queue(home.path())?;
        let first = Claim::new(&"a".repeat(64), "db", vec!["database".into()]);
        let second = Claim::new(&"b".repeat(64), "web", vec!["volume".into()]);
        first.update(&db, "shared", "owner-a", true)?;
        second.update(&db, "shared", "owner-b", true)?;
        let claims = active(&db.0)?;
        assert_eq!(claims.report().len(), 2);
        assert_eq!(claims.demand().millicores, 2000);
        assert_eq!(claims.demand().memory_mib, 2048);
        assert!(claims.conflicts(first.resources()));
        assert!(claims.conflicts(second.resources()));
        first.update(&db, "shared", "owner-a", false)?;
        let remaining = active(&db.0)?;
        assert!(!remaining.conflicts(first.resources()));
        assert!(remaining.conflicts(second.resources()));
        assert_eq!(remaining.demand().memory_mib, 2048);
        second.update(&db, "shared", "owner-b", false)?;
        assert_eq!(active(&db.0)?.demand().memory_mib, 0);
        Ok(())
    }

    #[test]
    fn aged_parent_keeps_vm_budget_when_a_startup_slot_is_released() -> R<()> {
        let mut active = Occupancy::default();
        let mut startup = request("service", true, false, &[]);
        Claim::new(&"a".repeat(64), "web", vec![]).extend(&mut startup.keys);
        active.services.startup(&startup.keys)?;
        let mut head = request("parent", true, true, &["lock"]);
        head.plan = Some(plan(3500));
        head.plan.as_mut().unwrap().demand.millicores = 1000;
        active.add(super::super::Holder {
            demand: Demand::default(),
            project: "blocker".into(),
            heavy: false,
            full: false,
            keys: vec!["lock".into()],
        });
        let mut next = head.clone();
        next.project = "another".into();
        next.keys.clear();
        next.full = false;
        let candidates = [
            policy::Candidate {
                id: 1,
                tick: 0,
                turn: 0,
                req: head,
            },
            policy::Candidate {
                id: 2,
                tick: 100000,
                turn: 0,
                req: next,
            },
        ];
        assert_eq!(policy::select(&active, &candidates, 100001, false), None);
        active.services = Reservations::default();
        assert_eq!(policy::select(&active, &candidates, 100001, false), Some(2));
        Ok(())
    }
}
