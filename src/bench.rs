use crate::{
    core::scheduler,
    task::{self, Prepared},
    R,
};
use serde_json::{json, Value};
use std::{path::Path, time::Instant};

fn summary(mut times: Vec<f64>) -> Value {
    times.sort_by(f64::total_cmp);
    let len = times.len();
    let median = (times[(len - 1) / 2] + times[len / 2]) / 2.;
    json!({"median_ms":median,"min_ms":times[0],"max_ms":times[len-1],
           "p95_ms":(len>=20).then(||times[(len*95).div_ceil(100)-1])})
}

pub fn measure(
    root: &Path,
    name: &str,
    token: &str,
    runs: u32,
    options: &scheduler::Options,
) -> R<Option<Value>> {
    let interrupted = task::interrupts()?;
    let mut totals = Vec::new();
    let mut checks = Vec::new();
    let mut batch: Option<scheduler::Admission> = None;
    for _ in 0..runs {
        let start = Instant::now();
        // A no-wait batch must never return busy after a previous repetition.
        // Each repetition still prepares and verifies a fresh snapshot.
        let mut admission = if let Some(admission) = batch.take() {
            admission.revalidate()?;
            admission
        } else {
            let Some(admission) = task::admit(
                root,
                name,
                task::Mode::Benchmark,
                false,
                options,
                &interrupted,
            )?
            else {
                return Ok(None);
            };
            admission
        };
        let mut prepared = Prepared::new(root, name, token, task::Mode::Benchmark, &admission)?;
        let launched = Instant::now();
        let Some(status) = prepared.execute(&interrupted, || Ok(false), &mut admission)? else {
            return Ok(None);
        };
        if options.no_wait {
            batch = Some(admission);
        }
        if !status.success() {
            return Err(format!("Check failed ({status}). Use run to inspect its output.").into());
        }
        checks.push(launched.elapsed().as_secs_f64() * 1000.);
        drop(prepared);
        totals.push(start.elapsed().as_secs_f64() * 1000.);
    }
    Ok(Some(
        json!({"runs":runs,"total":summary(totals),"check":summary(checks)}),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn distribution() {
        assert_eq!(summary(vec![2., 1.])["median_ms"], 1.5);
        assert!(summary(vec![1.])["p95_ms"].is_null());
        assert_eq!(summary((1..=20).map(f64::from).collect())["p95_ms"], 19.);
    }
}
