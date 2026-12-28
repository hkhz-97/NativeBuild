use super::{cancel, diagnostics, existing, list, reprioritize, set_paused, snapshot};
use crate::{state_dir, task, R};
use clap::{Args, Subcommand};
use serde_json::Value;
use std::io::{self, Write};
use std::path::Path;
use std::time::Duration;

#[derive(Args)]
pub struct Queue {
    /// Emit one JSON object per snapshot or response
    #[arg(long, global = true)]
    json: bool,
    /// Follow changes until interrupted
    #[arg(long)]
    watch: bool,
    #[command(subcommand)]
    action: Option<Control>,
}

#[derive(Subcommand)]
enum Control {
    /// Cancel a waiting request
    Cancel {
        #[arg(value_parser = clap::value_parser!(i64).range(1..))]
        request_id: i64,
    },
    /// Show why a request is waiting
    Explain {
        #[arg(value_parser = clap::value_parser!(i64).range(1..))]
        request_id: i64,
    },
    /// Suspend new admissions without stopping active work
    Pause,
    /// Allow new admissions again
    Resume,
    /// Set a queued request's base priority under the fair policy
    Priority {
        #[arg(value_parser = clap::value_parser!(i64).range(1..))]
        request_id: i64,
        #[arg(value_parser = ["background", "low", "normal", "high"])]
        priority: String,
    },
}

pub fn report(value: Value, json: bool) -> R<u8> {
    if json {
        println!("{value}");
    } else {
        println!(
            "{}",
            value["summary"].as_str().ok_or("Missing report summary")?
        );
    }
    Ok(u8::from(value["ok"] == false))
}

impl Queue {
    pub fn run(self) -> R<u8> {
        if self.watch && self.action.is_some() {
            return Err("--watch only applies to queue listings".into());
        }
        let home = state_dir()?;
        let output = match self.action {
            None => return observe(&home, self.watch, self.json),
            Some(Control::Cancel { request_id }) => {
                return report(cancel(&home, request_id)?, true);
            }
            Some(Control::Explain { request_id }) => diagnostics::explain(&home, request_id)?,
            Some(Control::Pause) => set_paused(&home, true)?,
            Some(Control::Resume) => set_paused(&home, false)?,
            Some(Control::Priority {
                request_id,
                priority,
            }) => reprioritize(&home, request_id, &priority)?,
        };
        report(output, self.json)
    }
}

fn display(out: &mut impl Write, queue: &Value, json: bool) -> io::Result<()> {
    if json {
        writeln!(out, "{queue}")?;
    } else {
        if queue["paused"] == true {
            writeln!(out, "New admissions paused")?;
        }
        writeln!(out, "REQUEST\tRUN\tTASK\tSTATUS\tREASON\tPRIORITY")?;
        for row in queue["requests"].as_array().unwrap() {
            writeln!(
                out,
                "{}\t{}\t{}\t{}\t{}\t{}",
                row["request_id"],
                row["run_id"]
                    .as_i64()
                    .map_or_else(|| "-".into(), |id| id.to_string()),
                row["task"].as_str().unwrap(),
                row["status"].as_str().unwrap(),
                row["reason"].as_str().unwrap_or("-"),
                row["priority"].as_str().unwrap_or("-")
            )?;
        }
        if let Some(services) = queue["services"].as_array().filter(|rows| !rows.is_empty()) {
            writeln!(out, "SERVICE\tCHECKOUT\tPHASE\tMILLICORES\tMEMORY MiB")?;
            for row in services {
                writeln!(
                    out,
                    "{:.12}\t{:.12}\t{}\t{}\t{}",
                    row["service"].as_str().unwrap_or("-"),
                    row["checkout"].as_str().unwrap_or("-"),
                    row["phase"].as_str().unwrap_or("-"),
                    row["millicores"],
                    row["memory_mib"]
                )?;
            }
        }
    }
    out.flush()
}

fn observe(home: &Path, watch: bool, json: bool) -> R<u8> {
    let interrupts = watch.then(task::interrupts).transpose()?;
    let mut previous = Value::Null;
    let mut out = io::stdout().lock();
    let mut db = None;
    loop {
        if watch && db.is_none() {
            db = existing(home)?;
        }
        let version = || -> R<Option<i64>> {
            db.as_ref()
                .map(|db| {
                    Ok(db
                        .0
                        .prepare_cached("PRAGMA data_version")?
                        .query_row([], |r| r.get(0))?)
                })
                .transpose()
        };
        let before = version()?;
        let mut snapshot = match &db {
            Some(db) => snapshot(db, home)?,
            None => list(home)?,
        };
        if watch && snapshot.get("paused").is_none() {
            snapshot["paused"] = false.into();
        }
        // A ticking clock alone does not count as a state change.
        let changed = if watch {
            let mut state = snapshot.clone();
            for row in state["requests"].as_array_mut().unwrap() {
                row["elapsed_ms"] = Value::Null;
                row["queued_ms"] = Value::Null;
            }
            let changed = state != previous;
            previous = state;
            changed
        } else {
            true
        };
        if changed {
            if let Err(e) = display(&mut out, &snapshot, json) {
                if e.kind() == io::ErrorKind::BrokenPipe {
                    return Ok(0);
                }
                return Err(e.into());
            }
        }
        let Some(interrupts) = &interrupts else {
            return Ok(0);
        };
        // Avoid opening the database or probing every lease on each tick.
        // Recheck ownership periodically even after a crash with no DB write.
        for _ in 0..6 {
            std::thread::sleep(Duration::from_millis(150));
            if interrupts.cancelled() {
                return Ok(130);
            }
            if before.is_none() || version()? != before {
                break;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn service_rows_are_separate_from_request_slots() -> io::Result<()> {
        let mut queue = json!({"requests":[]});
        let header = "REQUEST\tRUN\tTASK\tSTATUS\tREASON\tPRIORITY\n";
        let mut out = Vec::new();
        display(&mut out, &queue, false)?;
        assert_eq!(out, header.as_bytes());
        queue["services"] = json!([{
            "service":"1234567890abcdef","checkout":"abcdef1234567890",
            "phase":"retained","millicores":2000,"memory_mib":2048
        }]);
        out.clear();
        display(&mut out, &queue, false)?;
        assert_eq!(
            String::from_utf8(out).unwrap(),
            format!("{header}SERVICE\tCHECKOUT\tPHASE\tMILLICORES\tMEMORY MiB\n1234567890ab\tabcdef123456\tretained\t2000\t2048\n")
        );
        Ok(())
    }
}
