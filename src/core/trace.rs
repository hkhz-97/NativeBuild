//! Opt-in, exclusive wall times for the CLI's main thread.
use serde_json::{json, Value};
use std::cell::RefCell;
use std::io::{self, Write};
use std::time::Instant;

#[derive(Clone, Copy)]
pub enum Phase {
    Prepare,
    Admission,
    Wait,
    Execute,
    Publish,
    Cleanup,
    Other,
}

struct Trace {
    phase: Phase,
    start: Instant,
    last: Instant,
    test_window: Option<(Instant, Instant)>,
    nanos: [u128; 7],
    children: u64,
}

impl Trace {
    fn new(now: Instant) -> Self {
        Self {
            phase: Phase::Other,
            start: now,
            last: now,
            test_window: None,
            nanos: [0; 7],
            children: 0,
        }
    }

    fn switch(&mut self, phase: Phase, now: Instant) -> Phase {
        self.nanos[self.phase as usize] += now.duration_since(self.last).as_nanos();
        self.last = now;
        std::mem::replace(&mut self.phase, phase)
    }

    fn report(mut self, now: Instant) -> (Value, Option<Value>) {
        self.switch(Phase::Other, now);
        let ns = |phase: Phase| self.nanos[phase as usize];
        let total = self.nanos.iter().sum::<u128>();
        let report = json!({
            "total_ns": total,
            "prepare_ns": ns(Phase::Prepare),
            "admission_ns": ns(Phase::Admission),
            "wait_ns": ns(Phase::Wait),
            "execute_ns": ns(Phase::Execute),
            "publish_ns": ns(Phase::Publish),
            "cleanup_ns": ns(Phase::Cleanup),
            "other_ns": ns(Phase::Other),
            "children": self.children,
        });
        let window = self.test_window.and_then(|(start, end)| {
            let before = start.duration_since(self.start).as_nanos();
            let vitest = end.duration_since(start).as_nanos();
            // Derive the remainder from the exclusive clocks to avoid rounding drift.
            let after = total.checked_sub(before + vitest)?;
            Some(json!({"before_ns": before, "vitest_ns": vitest, "after_ns": after}))
        });
        (report, window)
    }
}

thread_local! {
    static TRACE: RefCell<Option<Trace>> = const { RefCell::new(None) };
}

pub fn start() {
    if std::env::var_os("NATIVEBUILD_MEASURE_SCHEDULER").as_deref() == Some("1".as_ref()) {
        TRACE.set(Some(Trace::new(Instant::now())));
    }
}

pub fn enabled() -> bool {
    TRACE.with_borrow(Option::is_some)
}

pub fn finish() {
    if let Some(trace) = TRACE.take() {
        let (report, window) = trace.report(Instant::now());
        let mut stderr = io::stderr().lock();
        let _ = writeln!(stderr, "\nnativebuild.scheduler.v1 {report}");
        if let Some(window) = window {
            let _ = writeln!(stderr, "nativebuild-test-window {window}");
        }
    }
}

pub fn test_window(start: Instant, end: Instant) {
    TRACE.with_borrow_mut(|current| {
        if let Some(trace) = current {
            trace.test_window = Some((start, end));
        }
    });
}

pub fn child_started() {
    TRACE.with_borrow_mut(|current| {
        if let Some(trace) = current {
            trace.children += 1;
        }
    });
}

fn switch(phase: Phase) -> Option<Phase> {
    TRACE.with_borrow_mut(|current| {
        current
            .as_mut()
            .map(|trace| trace.switch(phase, Instant::now()))
    })
}

pub struct Scope(Phase);

#[must_use]
pub fn enter(phase: Phase) -> Option<Scope> {
    switch(phase).map(Scope)
}

impl Drop for Scope {
    fn drop(&mut self) {
        switch(self.0);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn nested_and_repeated_phases_charge_only_the_innermost_clock() {
        let start = Instant::now();
        let at = |ns| start + Duration::from_nanos(ns);
        let mut trace = Trace::new(start);
        let other = trace.switch(Phase::Execute, at(2));
        let execute = trace.switch(Phase::Admission, at(3));
        for ns in [4, 8] {
            let admission = trace.switch(Phase::Wait, at(ns));
            trace.switch(admission, at(ns + 3));
        }
        trace.switch(execute, at(12));
        trace.switch(other, at(15));
        let (report, window) = trace.report(at(17));
        assert!(window.is_none());
        assert_eq!(report["total_ns"], 17);
        assert_eq!(report["other_ns"], 4);
        assert_eq!(report["execute_ns"], 4);
        assert_eq!(report["admission_ns"], 3);
        assert_eq!(report["wait_ns"], 6);
    }

    #[test]
    fn zero_duration_and_unvisited_phases_remain_visible() {
        let now = Instant::now();
        let mut trace = Trace::new(now);
        trace.switch(Phase::Prepare, now);
        assert_eq!(
            trace.report(now).0,
            json!({"total_ns":0,"prepare_ns":0,"admission_ns":0,"wait_ns":0,
                "execute_ns":0,"publish_ns":0,"cleanup_ns":0,"other_ns":0,"children":0})
        );
    }

    #[test]
    fn early_return_restores_the_parent_and_counts_started_children() {
        fn fail() -> Result<(), ()> {
            let _scope = enter(Phase::Execute);
            child_started();
            Err(())
        }
        assert!(enter(Phase::Prepare).is_none());
        TRACE.set(Some(Trace::new(Instant::now())));
        let scope = enter(Phase::Prepare);
        assert!(fail().is_err());
        TRACE.with_borrow(|trace| assert!(matches!(trace.as_ref().unwrap().phase, Phase::Prepare)));
        drop(scope);
        let trace = TRACE.take().unwrap();
        assert!(matches!(trace.phase, Phase::Other));
        assert_eq!(trace.children, 1);
    }
}
