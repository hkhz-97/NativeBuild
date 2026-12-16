use super::adaptive::{Settings, State, FIRST_INTERVAL_MS};
use crate::core::{config, system};
use crate::R;
use rusqlite::{params, Connection, OptionalExtension, Transaction};
use serde_json::{json, Value};

#[derive(Clone, Copy, Default, Debug)]
pub(super) struct Demand {
    pub millicores: u64,
    pub memory_mib: u64,
}

impl Demand {
    pub fn add(&mut self, other: Self) {
        self.millicores += other.millicores;
        self.memory_mib += other.memory_mib;
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Plan {
    pub(super) settings: Settings,
    pub(super) memory_limit: u64,
    pub(super) demand: Demand,
}

impl Plan {
    pub fn for_task(policy: &Value, heavy: bool, full: bool) -> R<Option<Self>> {
        let machine = &policy["scheduler"];
        if machine["strategy"] != "adaptive" {
            return Ok(None);
        }
        let (cores, physical) = config::hardware()?;
        let cpu = &machine["cpu"];
        let memory = &machine["memory"];
        let task = &policy["task"];
        let cpu_limit = ((cores - cpu["reserve_cores"].as_u64().unwrap()) * 1_000)
            .min(cores * 10 * cpu["target_utilization_percent"].as_u64().unwrap());
        let reserve_mib = memory["reserve_mib"].as_u64().unwrap();
        let memory_limit = (physical - reserve_mib)
            .min(physical * memory["max_usage_percent"].as_u64().unwrap() / 100);
        // A narrow fast test can promote without changing its worker contract.
        let heavy = heavy || task["base"] == "fast";
        let default_mib = if full {
            2048
        } else if heavy {
            1024
        } else {
            256
        };
        let workers = task["max_workers"]
            .as_u64()
            .unwrap_or(if heavy { 2 } else { 1 });
        // The worker cap governs the test stage. Builds and lint still
        // need the ordinary heavy-task estimate under the parent grant.
        let workers = if task["workflow_stages"].is_array() {
            workers.max(2)
        } else {
            workers
        };
        Ok(Some(Self {
            settings: Settings {
                cores,
                cpu_limit,
                reserve_mib,
                pause_on_pressure: memory["pause_on_pressure"].as_bool().unwrap(),
            },
            memory_limit,
            demand: Demand {
                millicores: (workers * 1000).min(cpu_limit),
                memory_mib: task["estimated_memory_mib"]
                    .as_u64()
                    .unwrap_or(default_mib.min(memory_limit))
                    .max(
                        task["stage_memory_mib"]
                            .as_u64()
                            .unwrap_or(0)
                            .min(memory_limit),
                    ),
            },
        }))
    }

    pub(super) fn key(self) -> Value {
        let s = self.settings;
        json!([
            "adaptive",
            s.cores,
            s.cpu_limit,
            s.reserve_mib,
            s.pause_on_pressure,
            self.memory_limit
        ])
    }

    pub(super) fn exceeded(self, used: Demand) -> Option<&'static str> {
        if self.demand.memory_mib > self.memory_limit.saturating_sub(used.memory_mib) {
            Some("memory_budget")
        } else if self.demand.millicores > self.settings.cpu_limit.saturating_sub(used.millicores) {
            Some("cpu_budget")
        } else {
            None
        }
    }
}

pub(super) struct Snapshot {
    pub state: State,
    pub now: u64,
}

pub(super) struct Observation {
    at: u64,
    reading: Option<system::Reading>,
}

impl Observation {
    pub fn fresh(&self, now: u64) -> bool {
        now.checked_sub(self.at)
            .is_some_and(|age| age < FIRST_INTERVAL_MS)
    }
}

impl Snapshot {
    pub fn read(db: &Connection, plan: Plan) -> R<Self> {
        let encoded: Option<String> = db
            .prepare_cached("SELECT state FROM scheduler_pressure WHERE id=1 AND policy=?")?
            .query_row([plan.key().to_string()], |r| r.get(0))
            .optional()?;
        let state = encoded
            .as_deref()
            .and_then(|s| serde_json::from_str(s).ok())
            .map(|value| State::decode(&value))
            .unwrap_or_default();
        Ok(Self {
            state,
            now: super::tick_ms()?,
        })
    }

    pub fn capture(db: &Connection, plan: Option<Plan>) -> R<Option<Observation>> {
        let Some(plan) = plan else { return Ok(None) };
        let cached = Self::read(db, plan)?;
        Ok(cached.state.due(cached.now).then(|| Observation {
            at: cached.now,
            reading: system::reading(),
        }))
    }

    pub fn refresh(
        tx: &Transaction<'_>,
        plan: Plan,
        idle: bool,
        observation: Option<Observation>,
    ) -> R<Option<Self>> {
        let mut sample = Self::read(tx, plan)?;
        let due = sample.state.due(sample.now);
        if due {
            // The previous reading can change while this client waits for SQLite.
            let Some(fresh) = observation.filter(|o| o.fresh(sample.now) && sample.state.due(o.at))
            else {
                return Ok(None);
            };
            sample.state.observe(fresh.at, fresh.reading, plan.settings);
        }
        let reset = idle && sample.state.begin_group();
        if due || reset {
            tx.execute(
                "INSERT OR REPLACE INTO scheduler_pressure(id,policy,state) VALUES(1,?,?)",
                params![plan.key().to_string(), sample.state.encode().to_string()],
            )?;
        }
        Ok(Some(sample))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn workflow_test_cap_cannot_shrink_heavy_stage_capacity() -> R<()> {
        let home = tempfile::tempdir()?;
        let project = tempfile::tempdir()?;
        std::fs::write(
            home.path().join("config.json"),
            r#"{"scheduler":{"strategy":"adaptive"}}"#,
        )?;
        std::fs::write(
            project.path().join("nativebuild.json"),
            r#"{"tasks":{
          "verify":{"estimated_memory_mib":16},"test":{"max_workers":1}}}"#,
        )?;
        let policy = |task| config::resolve(home.path(), project.path(), task, None, None);
        let verify = policy("verify")?;
        assert_eq!(verify["task"]["max_workers"], 1);
        let parent = Plan::for_task(&verify, true, true)?.unwrap().demand;
        let build = Plan::for_task(&policy("build")?, true, false)?
            .unwrap()
            .demand;
        assert!(parent.millicores >= build.millicores);
        assert!(parent.memory_mib >= build.memory_mib);
        Ok(())
    }

    #[test]
    fn stale_observation_does_not_replace_shared_pressure_data() -> R<()> {
        let home = tempfile::tempdir()?;
        let mut db = crate::timeline::Timeline::with_queue(home.path())?;
        let plan = Plan {
            settings: Settings {
                cores: 4,
                cpu_limit: 3000,
                reserve_mib: 0,
                pause_on_pressure: true,
            },
            memory_limit: 2048,
            demand: Demand {
                millicores: 1000,
                memory_mib: 512,
            },
        };
        let old = Observation {
            at: super::super::tick_ms()?.saturating_sub(1000),
            reading: None,
        };
        let tx = db.0.transaction()?;
        assert!(Snapshot::refresh(&tx, plan, true, Some(old))?.is_none());
        assert!(Snapshot::refresh(&tx, plan, true, None)?.is_none());
        let stored: u64 = tx.query_row("SELECT count(*) FROM scheduler_pressure", [], |row| {
            row.get(0)
        })?;
        assert_eq!(stored, 0);
        Ok(())
    }
}
