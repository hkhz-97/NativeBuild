//! Optional whole-command measurements. The owner joins its sampler before exit.
use super::system::Sampler;
use serde_json::{json, Value};
use std::collections::VecDeque;
use std::io::{self, Write};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::thread;
use std::time::{Duration, Instant};

const INTERVAL: Duration = Duration::from_millis(100);
const KEEP: usize = 1800;
const FIELDS: [&str; 6] = [
    "cpu_pct",
    "rss_bytes",
    "processes",
    "children",
    "host_cpu_pct",
    "swap_bytes",
];

#[derive(Default)]
struct Range {
    count: u64,
    low: Option<f64>,
    peak: Option<f64>,
}

impl Range {
    fn add(&mut self, n: f64) {
        self.count += 1;
        self.low = Some(self.low.unwrap_or(n).min(n));
        self.peak = Some(self.peak.unwrap_or(n).max(n));
    }
}

#[derive(Default)]
struct Window {
    overall: [Range; FIELDS.len()],
    readings: VecDeque<Value>,
    dropped: usize,
    missed: u64,
}

impl Window {
    fn push(&mut self, value: Value) {
        for (field, range) in FIELDS.iter().zip(&mut self.overall) {
            if let Some(n) = value[field].as_f64() {
                range.add(n);
            }
        }
        if self.readings.len() == KEEP {
            self.readings.pop_front();
            self.dropped += 1;
        }
        self.readings.push_back(value);
    }

    fn stats(&self, field: &str) -> Value {
        let mut values: Vec<_> = self
            .readings
            .iter()
            .filter_map(|row| row[field].as_f64())
            .collect();
        values.sort_unstable_by(f64::total_cmp);
        let count = values.len();
        let median = (count > 0).then(|| (values[(count - 1) / 2] + values[count / 2]) / 2.);
        json!({"low":values.first(),"median":median,"peak":values.last(),"count":count})
    }

    fn report(self) -> Value {
        let mut summary = json!({});
        let mut overall = json!({});
        for (key, range) in FIELDS.iter().zip(&self.overall) {
            summary[key] = self.stats(key);
            overall[key] = json!({"count":range.count,"low":range.low,"peak":range.peak});
        }
        json!({
            "interval_ms": INTERVAL.as_millis(), "dropped": self.dropped, "missed": self.missed,
            "overall": overall, "summary": summary, "summary_window": {
                "first_ms": self.readings.front().map(|s| &s["elapsed_ms"]),
                "last_ms": self.readings.back().map(|s| &s["elapsed_ms"]),
                "count": self.readings.len(),
            },
            "samples": self.readings,
        })
    }
}

fn collect(mut sampler: Sampler, start: Instant, stop: Receiver<()>) -> Window {
    let mut window = Window::default();
    let mut next = start + INTERVAL;
    while let Err(RecvTimeoutError::Timeout) =
        stop.recv_timeout(next.saturating_duration_since(Instant::now()))
    {
        let mut sample = sampler.sample(2 * INTERVAL);
        let at = Instant::now();
        sample["elapsed_ms"] = json!(at.duration_since(start).as_secs_f64() * 1000.);
        window.push(sample);
        // Keep the original cadence after delays. Never replay missed samples.
        let skipped = at.duration_since(next).as_nanos() / INTERVAL.as_nanos();
        window.missed += skipped as u64;
        next = at + INTERVAL
            - Duration::from_nanos(
                (at.duration_since(next).as_nanos() % INTERVAL.as_nanos()) as u64,
            );
    }
    window
}

pub fn measure<T>(command: impl FnOnce() -> T) -> T {
    if std::env::var_os("NATIVEBUILD_MEASURE_RESOURCES").as_deref() != Some("1".as_ref()) {
        return command();
    }

    if !cfg!(target_os = "macos") {
        let result = command();
        let report = json!({"supported":false,"error":"Native counters require macOS"});
        let _ = writeln!(io::stderr().lock(), "\nnativebuild.resources.v1 {report}");
        return result;
    }

    let start = Instant::now();
    let (tx, rx) = mpsc::channel();
    let sampler = Sampler::new(std::process::id());
    let worker = thread::Builder::new()
        .name("resources".into())
        .spawn(move || collect(sampler, start, rx));
    let result = command();
    drop(tx);
    let mut report = match worker {
        Ok(handle) => match handle.join() {
            Ok(window) => window.report(),
            Err(_) => json!({"error":"Resource sampler stopped unexpectedly"}),
        },
        Err(_) => json!({"error":"Resource sampler could not start"}),
    };
    report["supported"] = json!(cfg!(target_os = "macos"));
    let _ = writeln!(io::stderr().lock(), "\nnativebuild.resources.v1 {report}");
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn short_command_has_no_invented_extrema() {
        let v = Window::default().report();
        assert_eq!(
            v["summary"]["cpu_pct"],
            json!({"low":null,"median":null,"peak":null,"count":0})
        );
    }

    #[test]
    fn summary_counts_real_zeroes_and_excludes_missing_readings() {
        let mut window = Window::default();
        for n in [Some(0), None, Some(12), Some(2), Some(8)] {
            window.push(json!({"rss_bytes":n}));
        }
        assert_eq!(
            window.stats("rss_bytes"),
            json!({"low":0.0,"median":5.0,"peak":12.0,"count":4})
        );
        for _ in 0..KEEP {
            window.push(json!({"rss_bytes":4}));
        }
        assert_eq!(window.dropped, 5);
        assert_eq!(window.readings.len(), KEEP);
        assert_eq!(window.stats("rss_bytes")["median"], 4.0);
        let report = window.report();
        assert_eq!(report["overall"]["rss_bytes"]["peak"], 12.0);
        assert_eq!(report["overall"]["rss_bytes"]["low"], 0.0);
        assert_eq!(report["overall"]["rss_bytes"]["count"], KEEP + 4);
        assert_eq!(report["summary_window"]["count"], KEEP);
    }
}
