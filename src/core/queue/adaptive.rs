//! One monotonic host history shared across clients. Only fresh observations
//! advance recovery. Reading a cached decision cannot clear a pause.
use crate::core::system::Reading;
use serde_json::{json, Value};

const MAX_AGE_MS: u64 = 1_000;
const RECOVERY_MS: u64 = 300;
pub(super) const FIRST_INTERVAL_MS: u64 = 20;

#[derive(Clone, Copy, Debug)]
pub(super) struct Settings {
    pub cores: u64,
    pub cpu_limit: u64,
    pub reserve_mib: u64,
    pub pause_on_pressure: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
enum Gate {
    #[default]
    Open,
    Rising,
    Paused,
    Recovering(u64),
}

impl Gate {
    fn update(&mut self, now: u64, high: bool, settled: bool) {
        *self = match *self {
            Self::Open if high => Self::Rising,
            Self::Rising if high => Self::Paused,
            Self::Open | Self::Rising => Self::Open,
            _ if !settled => Self::Paused,
            Self::Paused => Self::Recovering(now),
            Self::Recovering(start) if now - start >= RECOVERY_MS => Self::Open,
            Self::Recovering(_) => *self,
        };
    }

    fn reason(self, cause: &'static str) -> Option<&'static str> {
        match self {
            Self::Open | Self::Rising => None,
            Self::Paused => Some(cause),
            Self::Recovering(_) => Some("recovery"),
        }
    }

    fn encode(self) -> Value {
        match self {
            Self::Open => json!("open"),
            Self::Rising => json!("rising"),
            Self::Paused => json!("paused"),
            Self::Recovering(start) => json!(start),
        }
    }

    fn decode(value: &Value, at: u64) -> Option<Self> {
        match value.as_str() {
            Some("open") => Some(Self::Open),
            Some("rising") => Some(Self::Rising),
            Some("paused") => Some(Self::Paused),
            _ => value.as_u64().filter(|&t| t <= at).map(Self::Recovering),
        }
    }
}

#[derive(Clone, Debug, Default)]
pub(super) struct State {
    at: Option<u64>,
    counters: Option<[u64; 3]>,
    headroom_mib: u64,
    capacity_mib: u64,
    cpu: Option<Gate>,
    memory: Gate,
    swap: Gate,
}

impl State {
    pub(super) fn begin_group(&mut self) -> bool {
        let changed = self.capacity_mib != self.headroom_mib;
        self.capacity_mib = self.headroom_mib;
        changed
    }

    pub(super) fn capacity(&self, now: u64) -> Option<u64> {
        self.age(now)?;
        self.counters?;
        Some(self.capacity_mib)
    }

    pub(super) fn fits(&self, now: u64, reserved: u64, requested: u64) -> bool {
        self.capacity(now).is_none_or(|capacity| {
            requested <= self.headroom_mib && requested <= capacity.saturating_sub(reserved)
        })
    }

    pub(super) fn encode(&self) -> Value {
        json!({
            "at": self.at, "counters": self.counters, "headroom_mib": self.headroom_mib,
            "capacity_mib": self.capacity_mib,
            "cpu": self.cpu.map(Gate::encode), "memory": self.memory.encode(),
            "swap": self.swap.encode()
        })
    }

    pub(super) fn decode(value: &Value) -> Self {
        let parse = || {
            let at = value.get("at")?.as_u64()?;
            let counters = serde_json::from_value(value.get("counters")?.clone()).ok()?;
            let cpu = match value.get("cpu")? {
                Value::Null => None,
                v => Some(Gate::decode(v, at)?),
            };
            Some(Self {
                at: Some(at),
                counters,
                headroom_mib: value.get("headroom_mib")?.as_u64()?,
                capacity_mib: value.get("capacity_mib")?.as_u64()?,
                cpu,
                memory: Gate::decode(value.get("memory")?, at)?,
                swap: Gate::decode(value.get("swap")?, at)?,
            })
        };
        parse().unwrap_or_default()
    }

    fn age(&self, now: u64) -> Option<u64> {
        now.checked_sub(self.at?).filter(|&age| age <= MAX_AGE_MS)
    }

    pub(super) fn due(&self, now: u64) -> bool {
        self.next_sample_ms(now) == 0
    }

    pub(super) fn next_sample_ms(&self, now: u64) -> u64 {
        let interval: u64 = match self.cpu {
            None if self.counters.is_some() => FIRST_INTERVAL_MS,
            Some(Gate::Open) | None if self.memory == Gate::Open && self.swap == Gate::Open => 250,
            _ => 100,
        };
        self.age(now).map_or(0, |age| interval.saturating_sub(age))
    }

    pub(super) fn observe(&mut self, now: u64, sample: Option<Reading>, config: Settings) {
        if self.age(now).is_none() {
            *self = Self {
                capacity_mib: self.capacity_mib,
                ..Self::default()
            };
        }
        self.at = Some(now);
        let Some(sample) =
            sample.filter(|s| matches!(s.pressure, "normal" | "warning" | "critical"))
        else {
            *self = Self {
                at: Some(now),
                capacity_mib: self.capacity_mib,
                ..Self::default()
            };
            return;
        };
        let previous = self
            .counters
            .replace([sample.busy, sample.idle, sample.swap_bytes]);
        self.headroom_mib = sample.available_mib.saturating_sub(config.reserve_mib);
        // A running task may still be below its peak. A fresh reading cannot
        // tell which pages it already owns. Check both bounds independently.
        self.capacity_mib = self.capacity_mib.max(self.headroom_mib);
        if config.pause_on_pressure {
            let warning = sample.pressure != "normal";
            let growing = previous.is_some_and(|p| sample.swap_bytes > p[2]);
            self.memory.update(now, warning, !warning);
            self.swap.update(now, growing, !growing);
            if sample.pressure == "critical" {
                self.memory = Gate::Paused;
            }
        } else {
            self.memory = Gate::Open;
            self.swap = Gate::Open;
        }

        self.cpu = previous.and_then(|[busy, idle, _]| {
            let busy = sample.busy.checked_sub(busy)?;
            let total = busy.checked_add(sample.idle.checked_sub(idle)?)?;
            let capacity = u128::from(config.cores.saturating_mul(1_000));
            let load = (u128::from(busy) * capacity).checked_div(u128::from(total))?;
            let limit = u128::from(config.cpu_limit);
            let mut gate = self.cpu.unwrap_or_default();
            gate.update(now, load > limit, load * 100 <= limit * 95);
            Some(gate)
        });
    }

    pub(super) fn reason(&self, now: u64, active_heavy: u64) -> Option<&'static str> {
        let additional = active_heavy > 0;
        if self.age(now).is_none() || self.counters.is_none() {
            return additional.then_some("telemetry_unavailable");
        }
        if let Some(reason) = self
            .memory
            .reason("memory_pressure")
            .or(self.swap.reason("swap_growth"))
        {
            return Some(reason);
        }
        if !additional {
            return None;
        }
        match self.cpu {
            Some(gate) => gate.reason("cpu_pressure"),
            None => Some("telemetry_unavailable"),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const SETTINGS: Settings = Settings {
        cores: 4,
        cpu_limit: 3200,
        reserve_mib: 256,
        pause_on_pressure: true,
    };
    const IDLE: Reading = Reading {
        busy: 0,
        idle: 0,
        available_mib: 2048,
        swap_bytes: 0,
        pressure: "normal",
    };

    #[test]
    fn cpu_pauses_only_additional_work_and_requires_sustained_recovery() {
        let mut state = State::default();
        let mut sample = IDLE;
        assert!(state.due(0));
        state.observe(0, Some(sample), SETTINGS);
        assert_eq!(state.next_sample_ms(13), 7);
        assert!(!state.due(19));
        assert!(state.due(20));
        for (now, utilization, reason) in [
            (50, 20, None),
            (300, 81, None),
            (400, 79, None),
            (650, 81, None),
            (750, 90, Some("cpu_pressure")),
            (850, 79, Some("cpu_pressure")),
            (950, 70, Some("recovery")),
            (1050, 77, Some("cpu_pressure")),
            (1150, 76, Some("recovery")),
            (1250, 60, Some("recovery")),
            (1350, 50, Some("recovery")),
            (1450, 40, None),
        ] {
            assert!(state.due(now));
            sample.busy += utilization;
            sample.idle += 100 - utilization;
            state.observe(now, Some(sample), SETTINGS);
            state = State::decode(&state.encode());
            assert_eq!(state.reason(now, 1), reason, "at {now}");
            assert_eq!(state.reason(now, 0), None);
        }
        assert!(!state.due(1699));
        assert!(state.due(1700));
    }

    #[test]
    fn critical_stops_immediately_and_a_warning_needs_two_readings() {
        let mut state = State::default();
        for (now, pressure, reason) in [
            (0, "warning", None),
            (50, "warning", Some("memory_pressure")),
            (150, "normal", Some("recovery")),
            (250, "critical", Some("memory_pressure")),
            (350, "normal", Some("recovery")),
            (450, "normal", Some("recovery")),
            (550, "normal", Some("recovery")),
            (650, "normal", None),
            (900, "critical", Some("memory_pressure")),
        ] {
            let sample = Reading {
                idle: now,
                pressure,
                ..IDLE
            };
            state.observe(now, Some(sample), SETTINGS);
            state = State::decode(&state.encode());
            assert_eq!(state.reason(now, 0), reason, "at {now}");
            if now == 350 {
                assert_eq!(state.reason(now + 300, 0), Some("recovery"));
            }
        }
    }

    #[test]
    fn swap_growth_must_persist_and_opt_out_keeps_the_memory_reserve() {
        let mut state = State::default();
        for (now, swap_bytes, reason) in [
            (0, 100, None),
            (50, 200, None),
            (150, 100, None),
            (400, 200, None),
            (500, 300, Some("swap_growth")),
            (600, 300, Some("recovery")),
        ] {
            state.observe(
                now,
                Some(Reading {
                    idle: now,
                    swap_bytes,
                    ..IDLE
                }),
                SETTINGS,
            );
            state = State::decode(&state.encode());
            assert_eq!(state.reason(now, 0), reason, "at {now}");
        }
        let config = Settings {
            pause_on_pressure: false,
            ..SETTINGS
        };
        for now in [700, 950] {
            state.observe(
                now,
                Some(Reading {
                    idle: now,
                    pressure: "critical",
                    swap_bytes: now,
                    ..IDLE
                }),
                config,
            );
            assert_eq!(state.reason(now, 1), None);
            assert!(state.fits(now, 0, 1792));
            assert!(!state.fits(now, 0, 1793));
        }
    }

    #[test]
    fn incomplete_or_stale_telemetry_allows_at_most_one_heavy_job() {
        let mut state = State::default();
        let unavailable = Some("telemetry_unavailable");
        for (now, sample, reason) in [
            (0, Some(IDLE), unavailable),
            (50, Some(Reading { idle: 50, ..IDLE }), None),
            (100, Some(IDLE), unavailable),
            (150, Some(IDLE), unavailable),
            (200, None, unavailable),
            (450, Some(IDLE), unavailable),
            (500, Some(Reading { idle: 500, ..IDLE }), None),
            (2000, Some(Reading { idle: 2000, ..IDLE }), unavailable),
            (2050, Some(Reading { idle: 2050, ..IDLE }), None),
        ] {
            state.observe(now, sample, SETTINGS);
            state = State::decode(&state.encode());
            assert_eq!(state.reason(now, 1), reason, "at {now}");
            assert_eq!(state.reason(now, 0), None);
        }
        assert_eq!(state.reason(10, 1), unavailable);
        assert_eq!(state.reason(3051, 1), unavailable);
        let mut bad = state.encode();
        bad["memory"] = json!(9999);
        for value in [Value::Null, json!({"at": 2050}), bad] {
            let state = State::decode(&value);
            assert!(state.due(2050));
            assert_eq!(state.reason(2050, 1), unavailable);
        }
    }

    #[test]
    fn refresh_retains_unrealized_claims_and_release_returns_capacity() {
        let mut state = State::default();
        state.observe(0, Some(IDLE), SETTINGS);
        state.begin_group();
        assert!(state.fits(0, 0, 1200));
        for now in [50, 300, 1500] {
            state.observe(now, Some(Reading { idle: now, ..IDLE }), SETTINGS);
            state = State::decode(&state.encode());
            assert!(!state.fits(now, 1200, 1200));
            assert!(state.fits(now, 0, 1200));
        }
        // Now the first job actually consumes 1200 MiB of the original 1792 MiB.
        state.observe(
            1750,
            Some(Reading {
                idle: 1750,
                available_mib: 848,
                ..IDLE
            }),
            SETTINGS,
        );
        assert!(state.fits(1750, 1200, 592));
        assert!(!state.fits(1750, 1200, 593));
        assert!(!state.fits(1750, 0, 593));
        assert!(state.begin_group());
        assert!(!state.fits(1750, 500, 100));
    }
}
