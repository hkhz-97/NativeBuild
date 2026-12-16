use nix::{
    errno::Errno,
    sys::signal::{kill, Signal},
    unistd::Pid,
};
use serde_json::Value;
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};
use tempfile::{tempdir, TempDir};

fn cli(state: &Path) -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
    cmd.env_clear()
        .env("PATH", std::env::var_os("PATH").unwrap())
        .env("NATIVEBUILD_HOME", state)
        .env("HOME", state);
    cmd
}

fn read(cmd: &mut Command) -> Value {
    let out = cmd.output().unwrap();
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    serde_json::from_slice(&out.stdout).unwrap()
}

fn queue(state: &Path) -> Value {
    read(cli(state).args(["queue", "--json"]))["requests"].take()
}

fn state() -> TempDir {
    let state = tempdir().unwrap();
    fs::write(
        state.path().join("config.json"),
        r#"{"scheduler":{"enabled":true}}"#,
    )
    .unwrap();
    state
}

fn wait_for(goal: &str, mut ready: impl FnMut() -> bool) {
    let end = Instant::now() + Duration::from_secs(8);
    while !ready() {
        assert!(Instant::now() < end, "Timed out waiting for {goal}");
        std::thread::sleep(Duration::from_millis(5));
    }
}

struct Build {
    child: Child,
    root: TempDir,
    tmp: TempDir,
}

impl Build {
    fn launch(state: &Path, slow_copy: bool, held: bool) -> Self {
        let root = tempdir().unwrap();
        let tmp = tempdir().unwrap();
        let project = root.path();
        fs::write(
            project.join("package.json"),
            r#"{"scripts":{"build":"node build.mjs"}}"#,
        )
        .unwrap();
        if slow_copy {
            for i in 0..1500 {
                fs::write(project.join(format!("source-{i}.txt")), "approved").unwrap();
            }
        }
        let script = format!(
            r#"import fs from 'node:fs';
const path = {};
fs.writeFileSync(path + '/pid',String(process.pid));
const end=Date.now()+15000;
while (!fs.existsSync(path + '/release')) {{
    if (Date.now() >= end || !fs.existsSync(path)) process.exit(1);
    await new Promise(resolve => setTimeout(resolve,10));
}}
fs.mkdirSync('dist');
fs.writeFileSync('dist/index.html','ok');
"#,
            serde_json::to_string(tmp.path()).unwrap()
        );
        if !held {
            fs::write(tmp.path().join("release"), "").unwrap();
        }
        fs::write(project.join("build.mjs"), script).unwrap();
        let plan = read(cli(state).arg("inspect").arg(project));
        let token = plan["tasks"]["build"]["approval"].as_str().unwrap();
        let child = cli(state)
            .arg("build")
            .arg(project)
            .args(["--approve", token])
            .env("TMPDIR", tmp.path())
            .stdout(Stdio::null())
            .spawn()
            .unwrap();
        Self { child, root, tmp }
    }
    fn marker(&self) -> PathBuf {
        self.tmp.path().join("pid")
    }
    fn release(&self) {
        fs::write(self.tmp.path().join("release"), "").unwrap();
    }
    fn kill_owner(&mut self) {
        self.child.kill().unwrap();
        assert!(!self.child.wait().unwrap().success());
    }
    fn finish(&mut self) {
        wait_for(
            "the existing waiter to finish without a new CLI client",
            || self.child.try_wait().unwrap().is_some(),
        );
        assert!(self.child.wait().unwrap().success());
        assert!(self.marker().exists());
    }
    fn worker_gone(&self) -> bool {
        let pid = fs::read_to_string(self.marker()).unwrap().parse().unwrap();
        kill(Pid::from_raw(pid), None) == Err(Errno::ESRCH)
    }
}

impl Drop for Build {
    fn drop(&mut self) {
        let _ = fs::write(self.tmp.path().join("release"), "");
        if self.child.try_wait().ok() == Some(None) {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
    }
}

fn queued_waiter(state: &Path) -> Build {
    let waiter = Build::launch(state, false, false);
    wait_for("a queued build", || {
        queue(state)
            .as_array()
            .unwrap()
            .iter()
            .any(|r| r["status"] == "queued")
    });
    assert!(!waiter.marker().exists());
    waiter
}

#[test]
fn existing_waiter_recovers_after_owner_dies_during_preparation() {
    let home = state();
    let state = home.path();
    let mut owner = Build::launch(state, true, true);
    // Pause on creation of the private snapshot, after admission but before spawn.
    wait_for("the snapshot", || {
        fs::read_dir(owner.tmp.path()).unwrap().any(|item| {
            item.unwrap()
                .file_name()
                .to_string_lossy()
                .starts_with(".nativebuild-snapshot-")
        })
    });
    kill(Pid::from_raw(owner.child.id() as i32), Signal::SIGSTOP).unwrap();
    let mut waiter = queued_waiter(state);
    assert!(!owner.marker().exists());
    owner.kill_owner();
    waiter.finish();
    assert_eq!(queue(state), serde_json::json!([]));
}

#[test]
fn surviving_worker_quarantines_claim_until_exit_then_wakes_existing_waiter() {
    let home = state();
    let state = home.path();
    let mut owner = Build::launch(state, false, true);
    wait_for("the live worker", || owner.marker().exists());
    let mut waiter = queued_waiter(state);
    owner.kill_owner();
    wait_for("the orphan quarantine", || {
        queue(state)
            .as_array()
            .unwrap()
            .iter()
            .any(|r| r["status"] == "quarantined")
    });
    assert!(!waiter.marker().exists());
    assert!(!owner.worker_gone());
    owner.release();
    waiter.finish();
    wait_for("the orphan to exit", || owner.worker_gone());
    assert_eq!(queue(state), serde_json::json!([]));
}

#[test]
fn history_reconciles_interrupted_owner_without_a_queue_command() {
    let home = state();
    let state = home.path();
    let mut owner = Build::launch(state, false, true);
    wait_for("the live worker", || owner.marker().exists());
    owner.kill_owner();
    let history = read(cli(state).arg("history").arg(owner.root.path()));
    owner.release();
    wait_for("the orphan to exit", || owner.worker_gone());
    assert_eq!(history[0]["status"], "failed", "{history}");
    assert_eq!(history[0]["details"]["interrupted"], true);
    assert_eq!(queue(state), serde_json::json!([]));
}
