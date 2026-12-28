//! Close runs whose controller died without the queue. The queue proves
//! ownership with its own leases, so its runs never carry an owner record.
use crate::{
    timeline::{now_ms, Timeline},
    R,
};
use rusqlite::params;
use serde_json::{json, Value};

/// The start time in microseconds tells a process apart from a later one with the same PID.
#[cfg(target_os = "macos")]
fn started(pid: i32) -> Result<Option<i64>, ()> {
    use nix::libc;
    let mut info = std::mem::MaybeUninit::<libc::proc_bsdinfo>::uninit();
    let size = size_of::<libc::proc_bsdinfo>() as i32;
    // SAFETY: the kernel writes at most `size` bytes. The value is read only after a full write.
    let bytes = unsafe {
        libc::proc_pidinfo(
            pid,
            libc::PROC_PIDTBSDINFO,
            0,
            info.as_mut_ptr().cast(),
            size,
        )
    };
    if bytes == size {
        let info = unsafe { info.assume_init() };
        return Ok(Some(
            info.pbi_start_tvsec as i64 * 1_000_000 + info.pbi_start_tvusec as i64,
        ));
    }
    match std::io::Error::last_os_error().raw_os_error() {
        Some(libc::ESRCH) => Ok(None),
        _ => Err(()),
    }
}

#[cfg(not(target_os = "macos"))]
fn started(_: i32) -> Result<Option<i64>, ()> {
    Err(())
}

pub fn owner() -> Option<Value> {
    let pid = std::process::id() as i32;
    let time = started(pid).ok()??;
    Some(json!({"pid":pid, "started_us":time}))
}

/// An unknown answer leaves the run alone. Never signal the recorded PID.
pub fn reconcile(db: &Timeline) -> R<()> {
    let mut query = db.0.prepare(
        "SELECT run_id, json_extract(details,'$.owner.pid'), json_extract(details,'$.owner.started_us')
         FROM runs WHERE status='running' AND json_type(details,'$.owner.pid')='integer'",
    )?;
    let rows = query
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)))?
        .collect::<rusqlite::Result<Vec<(i64, i32, i64)>>>()?;
    for (id, pid, recorded) in rows {
        if !matches!(started(pid), Ok(now) if now != Some(recorded)) {
            continue;
        }
        db.0.execute(
            "UPDATE runs SET status='failed',finished_at_ms=?1,elapsed_ms=max(0,?1-started_at_ms),
               details=json_set(details,'$.interrupted',json('true'))
             WHERE run_id=?2 AND status='running' AND json_extract(details,'$.owner.started_us')=?3",
            params![now_ms()?, id, recorded],
        )?;
    }
    Ok(())
}

#[cfg(all(test, target_os = "macos"))]
mod tests {
    use super::*;

    #[test]
    fn only_a_dead_or_reused_controller_ends_a_run() -> R<()> {
        let home = tempfile::tempdir()?;
        let db = Timeline::open(home.path())?;
        let mine = owner().ok_or("Missing process identity")?;
        let mut child = std::process::Command::new("/usr/bin/true").spawn()?;
        let gone = child.id();
        child.wait()?;
        let start = |details: Value| db.start("app", "hash", "test", &details);
        let live = start(json!({"owner":mine}))?;
        let reused = start(json!({"owner":{"pid":mine["pid"],"started_us":1}}))?;
        let dead = start(json!({"owner":{"pid":gone,"started_us":1},"stage":"test"}))?;
        let unknown = start(json!({}))?;
        reconcile(&db)?;
        for (id, status) in [
            (live, "running"),
            (reused, "failed"),
            (dead, "failed"),
            (unknown, "running"),
        ] {
            let event = db.event(id)?;
            assert_eq!(event["status"], status);
            assert_eq!(event["details"]["interrupted"] == true, status == "failed");
            assert!(event["details"].get("owner").is_none());
        }
        let first = db.event(dead)?;
        reconcile(&db)?;
        assert_eq!(db.event(dead)?, first);
        assert_eq!(first["details"]["stage"], "test");
        assert!(first["exit_code"].is_null());
        Ok(())
    }
}
