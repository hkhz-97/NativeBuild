//! Foreground process-tree counters and independent host pressure signals.
use serde_json::{json, Value};
use std::time::{Duration, Instant};

#[cfg(target_os = "macos")]
mod macos;

#[derive(Clone, Copy, Default)]
struct Tree {
    started: u64,
    cpu: u64,
    rss: u64,
    processes: usize,
    children: usize,
}

#[derive(Clone, Copy)]
struct Host {
    busy: u64,
    idle: u64,
}

/// Host-wide admission inputs. Busy and idle are cumulative CPU ticks across
/// all cores. Available memory includes potentially reclaimable inactive pages.
#[derive(Debug, Clone, Copy)]
pub(crate) struct Reading {
    pub busy: u64,
    pub idle: u64,
    pub swap_bytes: u64,
    pub available_mib: u64,
    pub pressure: &'static str,
}

#[cfg(target_os = "macos")]
pub(crate) use macos::reading;

#[cfg(not(target_os = "macos"))]
pub(crate) fn reading() -> Option<Reading> {
    None
}

struct Counters {
    at: Instant,
    ticks: u64,
    tree: Option<Tree>,
    host: Option<Host>,
    pressure: Option<&'static str>,
    swap: Option<u64>,
}

#[cfg(target_os = "macos")]
use macos::read;

#[cfg(not(target_os = "macos"))]
fn read(_: u32) -> Counters {
    Counters {
        at: Instant::now(),
        ticks: 0,
        tree: None,
        host: None,
        pressure: None,
        swap: None,
    }
}

pub struct Sampler {
    root: u32,
    identity: Option<u64>,
    previous: Counters,
}

impl Sampler {
    pub fn new(root: u32) -> Self {
        let previous = read(root);
        Self {
            root,
            identity: previous.tree.map(|tree| tree.started),
            previous,
        }
    }

    pub fn sample(&mut self, max_gap: Duration) -> Value {
        self.update(read(self.root), max_gap)
    }

    fn update(&mut self, mut now: Counters, max_gap: Duration) -> Value {
        if let Some(tree) = now.tree {
            if *self.identity.get_or_insert(tree.started) != tree.started {
                now.tree = None;
            }
        }
        let old = &self.previous;
        let elapsed = now.at.saturating_duration_since(old.at);
        let stale = elapsed.is_zero() || elapsed > max_gap;
        let mut cpu = None;
        let mut host_cpu = None;
        let mut swap_delta = None;
        if !stale {
            let ticks = now.ticks.checked_sub(old.ticks);
            if let Some((before, after)) = old.tree.zip(now.tree) {
                cpu = percent(after.cpu.checked_sub(before.cpu), ticks);
            }
            if let Some((before, after)) = old.host.zip(now.host) {
                let busy = after.busy.checked_sub(before.busy);
                let idle = after.idle.checked_sub(before.idle);
                let total = busy.zip(idle).and_then(|(a, b)| a.checked_add(b));
                host_cpu = percent(busy, total);
            }
            swap_delta = now
                .swap
                .zip(old.swap)
                .map(|(a, b)| i128::from(a) - i128::from(b));
        }
        let report = json!({
            "mach_ticks": cfg!(target_os = "macos").then_some(now.ticks),
            "cpu_pct": cpu,
            "rss_bytes": now.tree.map(|t| t.rss),
            "processes": now.tree.map(|t| t.processes),
            "children": now.tree.map(|t| t.children),
            "host_cpu_pct": host_cpu,
            "pressure": now.pressure,
            "swap_bytes": now.swap,
            "swap_delta_bytes": swap_delta,
            "stale": stale,
        });
        self.previous = now;
        report
    }
}

fn percent(part: Option<u64>, whole: Option<u64>) -> Option<f64> {
    Some(100.0 * part? as f64 / whole.filter(|&n| n != 0)? as f64)
}

#[cfg(test)]
mod tests {
    use super::*;
    const GAP: Duration = Duration::from_secs(1);

    fn counters(at: Instant, n: u64) -> Counters {
        Counters {
            at: at + Duration::from_millis(n),
            ticks: n,
            tree: Some(Tree {
                started: 12,
                cpu: n * 2,
                rss: 500,
                processes: 2,
                children: 1,
            }),
            host: Some(Host {
                busy: n * 3,
                idle: n,
            }),
            pressure: Some("normal"),
            swap: Some(1_000_000 - n),
        }
    }

    fn sampler(at: Instant) -> Sampler {
        Sampler {
            root: 1,
            identity: Some(12),
            previous: counters(at, 10),
        }
    }

    #[test]
    fn tree_counts_cores_host_counts_capacity_and_swap_can_shrink() {
        let at = Instant::now();
        let report = sampler(at).update(counters(at, 20), GAP);
        assert_eq!(
            report["mach_ticks"].as_u64(),
            cfg!(target_os = "macos").then_some(20)
        );
        assert_eq!(report["cpu_pct"], 200.);
        assert_eq!(report["host_cpu_pct"], 75.);
        assert_eq!(report["swap_delta_bytes"], -10);
        assert_eq!(report["children"], 1);
    }

    #[test]
    fn unavailable_counters_do_not_bridge_intervals() {
        let at = Instant::now();
        let mut sampler = sampler(at);
        let missing = Counters {
            tree: None,
            pressure: None,
            swap: None,
            ..counters(at, 20)
        };
        let report = sampler.update(missing, GAP);
        for key in [
            "cpu_pct",
            "children",
            "rss_bytes",
            "pressure",
            "swap_bytes",
            "swap_delta_bytes",
        ] {
            assert_eq!(report[key], Value::Null);
        }
        assert_eq!(report["host_cpu_pct"], 75.);
        let recovered = sampler.update(counters(at, 30), GAP);
        assert!(recovered["cpu_pct"].is_null() && recovered["swap_delta_bytes"].is_null());
        assert_eq!(recovered["rss_bytes"], 500);
        assert_eq!(sampler.update(counters(at, 40), GAP)["cpu_pct"], 200.);
    }

    #[test]
    fn reset_ticks_and_stale_intervals_suppress_invalid_rates() {
        let at = Instant::now();
        let mut sampler = sampler(at);
        let mut reset = counters(at, 20);
        reset.tree.as_mut().unwrap().cpu = 1;
        reset.host.as_mut().unwrap().idle = 1;
        let report = sampler.update(reset, GAP);
        assert!(report["cpu_pct"].is_null() && report["host_cpu_pct"].is_null());
        let stale = sampler.update(counters(at, 2000), GAP);
        assert_eq!(stale["stale"], true);
        assert!(stale["host_cpu_pct"].is_null() && stale["cpu_pct"].is_null());
        assert!(stale["swap_delta_bytes"].is_null());
        assert_eq!(sampler.update(counters(at, 2010), GAP)["cpu_pct"], 200.);
    }

    #[test]
    fn replacement_pid_never_becomes_the_monitored_process() {
        let at = Instant::now();
        let mut sampler = sampler(at);
        for n in [20, 30] {
            let mut next = counters(at, n);
            next.tree.as_mut().unwrap().started = 777;
            let report = sampler.update(next, GAP);
            assert!(report["cpu_pct"].is_null() && report["rss_bytes"].is_null());
        }
    }
}
