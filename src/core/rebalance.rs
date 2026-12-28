//! An opt-in file assignment for a project-owned live runner. No project or queue access.
use crate::R;
use serde::de::{value::MapAccessDeserializer, Deserializer, MapAccess, Visitor};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::io::Read;

const LIMIT: u64 = 1024 * 1024;

// Derived Deserialize also accepts positional arrays for structs. Require
// named fields, including on nested records, without parsing the input twice.
struct Object<T>(T);

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Object<T> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct Fields<T>(std::marker::PhantomData<T>);
        impl<'de, T: Deserialize<'de>> Visitor<'de> for Fields<T> {
            type Value = Object<T>;
            fn expecting(&self, out: &mut std::fmt::Formatter) -> std::fmt::Result {
                out.write_str("a JSON object")
            }
            fn visit_map<M: MapAccess<'de>>(self, map: M) -> Result<Self::Value, M::Error> {
                T::deserialize(MapAccessDeserializer::new(map)).map(Object)
            }
        }
        deserializer.deserialize_map(Fields(std::marker::PhantomData))
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    version: u8,
    plan: Object<Plan>,
    history: Option<Object<History>>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Plan {
    scenario: String,
    lanes: Vec<Vec<String>>,
    serial: Vec<String>,
    #[serde(default)]
    together: Vec<Vec<String>>,
}

// Accept the earlier observation from a live timing replay. The project can
// also provide just the parallel timings when the other clocks are unavailable.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct History {
    success: bool,
    scenario: String,
    scenario_ms: u32,
    lanes: Vec<Object<Lane>>,
    serial: Vec<String>,
    passed: Option<u32>,
    started_ms: Option<u64>,
    ready_ms: Option<u32>,
    serial_ms: Option<u32>,
    total_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Lane {
    overhead_ms: u32,
    files: Vec<(String, u32)>,
}

fn valid_id(id: &str) -> bool {
    id.trim() == id
        && !id.contains([':', '\\'])
        && !id.contains(char::is_control)
        && id
            .split('/')
            .all(|part| !matches!(part, "" | "." | "..") && !part.starts_with('-'))
}

impl Plan {
    fn validate(&self) -> R<HashSet<&str>> {
        if !(1..=64).contains(&self.lanes.len()) || self.lanes.iter().all(Vec::is_empty) {
            return Err("Expected 1 to 64 ordinary lanes with at least one test".into());
        }
        let mut positions = HashMap::new();
        for (i, lane) in self.lanes.iter().enumerate() {
            for (j, file) in lane.iter().enumerate() {
                if !valid_id(file) || positions.insert(file.as_str(), (i, j)).is_some() {
                    return Err("Invalid or repeated live test ID".into());
                }
            }
        }
        let mut separate = HashSet::new();
        for file in self.serial.iter().chain([&self.scenario]) {
            if !valid_id(file) || positions.contains_key(file.as_str()) || !separate.insert(file) {
                return Err("Expected distinct scenario, ordinary and serial IDs".into());
            }
        }
        let mut grouped = HashSet::new();
        for group in &self.together {
            if group.len() < 2 {
                return Err("Expected at least two files per dependency group".into());
            }
            let mut last = None;
            for file in group {
                let &(lane, index) = positions.get(file.as_str()).ok_or("Unknown grouped file")?;
                if !grouped.insert(file.as_str())
                    || last.is_some_and(|(i, j)| i != lane || j >= index)
                {
                    return Err("Repeated, split or out-of-order dependency group".into());
                }
                last = Some((lane, index));
            }
        }
        Ok(grouped)
    }

    fn report(&self, reason: &str, before_ms: Option<u64>, after_ms: Option<u64>) -> Value {
        json!({"version":1,"plan":self,"reason":reason,"before_ms":before_ms,"after_ms":after_ms})
    }
}

impl History {
    fn matches(&self, plan: &Plan) -> bool {
        self.scenario == plan.scenario
            && self.serial == plan.serial
            && self.lanes.len() == plan.lanes.len()
            && self
                .lanes
                .iter()
                .zip(&plan.lanes)
                .all(|(Object(lane), files)| lane.files.iter().map(|(id, _)| id).eq(files))
    }
}

pub fn plan(reader: impl Read) -> R<Value> {
    let mut input = Vec::new();
    reader.take(LIMIT + 1).read_to_end(&mut input)?;
    if input.len() as u64 > LIMIT {
        return Err("Live test plan exceeds 1 MiB".into());
    }
    let Object(Request {
        version,
        plan: Object(mut plan),
        history,
    }) = serde_json::from_slice(&input)
        .map_err(|_| "Expected a versioned live test plan and optional history as JSON")?;
    if version != 1 {
        return Err("Expected live test plan version 1".into());
    }
    let grouped = plan.validate()?;
    let Some(Object(history)) = history else {
        return Ok(plan.report("no_history", None, None));
    };
    if !history.success || history.passed == Some(0) {
        return Ok(plan.report("failed_history", None, None));
    }
    if !history.matches(&plan) {
        return Ok(plan.report("history_mismatch", None, None));
    }

    // The byte limit bounds the number of u32 millisecond costs well below
    // the point where a u64 sum could overflow.
    let scenario = u64::from(history.scenario_ms);
    let mut loads = Vec::new();
    let mut costs = HashMap::new();
    let mut before = scenario;
    for Object(lane) in &history.lanes {
        let overhead = u64::from(lane.overhead_ms);
        loads.push(overhead);
        let mut elapsed = overhead;
        for (id, ms) in &lane.files {
            costs.insert(id.as_str(), u64::from(*ms));
            elapsed += u64::from(*ms);
        }
        // A lane with no work is skipped. Its launch cost still applies if we assign it files.
        if !lane.files.is_empty() {
            before = before.max(elapsed);
        }
    }
    let outside =
        u64::from(history.ready_ms.unwrap_or(0)) + u64::from(history.serial_ms.unwrap_or(0));
    if scenario == 0
        || history.started_ms == Some(0)
        || history.ready_ms == Some(0)
        || (!plan.serial.is_empty() && history.serial_ms == Some(0))
        || history
            .total_ms
            .is_some_and(|total| total < before + outside)
    {
        return Err("Inconsistent live test timings".into());
    }

    // Stable ties match the offline planner. Declared groups precede single
    // files in lane order, and equally loaded workers keep their input order.
    let singles = plan
        .lanes
        .iter()
        .flatten()
        .filter(|file| !grouped.contains(file.as_str()))
        .map(std::slice::from_ref);
    let mut work: Vec<_> = plan
        .together
        .iter()
        .map(Vec::as_slice)
        .chain(singles)
        .map(|group| {
            (
                group.iter().map(|id| costs[id.as_str()]).sum::<u64>(),
                group,
            )
        })
        .collect();
    work.sort_by_key(|(ms, _)| std::cmp::Reverse(*ms));
    let mut lanes = vec![Vec::new(); loads.len()];
    let mut after = scenario;
    for (ms, group) in work {
        let (worker, load) = loads
            .iter_mut()
            .enumerate()
            .min_by_key(|(_, load)| **load)
            .unwrap();
        lanes[worker].extend_from_slice(group);
        *load += ms;
        after = after.max(*load);
    }
    if after >= before {
        return Ok(plan.report("no_gain", Some(before), Some(before)));
    }
    plan.lanes = lanes;
    Ok(plan.report("faster", Some(before), Some(after)))
}
