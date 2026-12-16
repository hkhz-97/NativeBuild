use serde_json::{json, Value};
use std::fs;
use std::path::Path;
use std::process::Command;

fn config(home: &Path, project: &Path) -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
    cmd.env("NATIVEBUILD_HOME", home)
        .args(["scheduler", "config"])
        .arg(project);
    cmd
}

fn read(cmd: &mut Command) -> Value {
    let output = cmd.output().unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    serde_json::from_slice(&output.stdout).unwrap()
}

#[test]
fn preview_is_read_only_without_a_state_directory() {
    let root = tempfile::tempdir().unwrap();
    let home = root.path().join("no-state");
    let project = root.path().join("app");
    fs::create_dir(&project).unwrap();
    fs::write(
        project.join("package.json"),
        "invalid package, no scripts needed",
    )
    .unwrap();
    let preview = read(&mut config(&home, &project));
    assert_eq!(preview["schema_version"], 1);
    assert_eq!(preview["mode"], "preview");
    assert_eq!(preview["task_support"], "unchecked");
    assert_eq!(preview["scheduler"]["strategy"], "static");
    assert_eq!(preview["scheduler"]["max_heavy"], 1);
    assert_eq!(preview["task"]["name"], "build");
    assert!(!home.exists());
    assert_eq!(fs::read_dir(project).unwrap().count(), 1);
}

#[test]
fn projects_reduce_limits_and_cli_preferences_stay_bounded() {
    let home = tempfile::tempdir().unwrap();
    let a = tempfile::tempdir().unwrap();
    let b = tempfile::tempdir().unwrap();
    let machine = home.path().join("config.json");
    let settings = json!({"scheduler":{"max_concurrent":5,"max_heavy":3,"max_per_project":3,
        "max_priority":"high","max_workers":3}});
    fs::write(&machine, settings.to_string()).unwrap();
    let policy = a.path().join("nativebuild.json");
    fs::write(
        &policy,
        json!({"scheduler":{"max_heavy":1},"tasks":{"test":{
        "priority":"low","max_workers":2}}})
        .to_string(),
    )
    .unwrap();
    let test = |project: &Path| {
        let mut cmd = config(home.path(), project);
        cmd.args(["--task", "test-threads"]);
        cmd
    };
    let first = read(&mut test(a.path()));
    let other = read(&mut test(b.path()));
    assert_eq!(first["task"]["base"], "test");
    assert_eq!(first["task"]["max_workers"], 2);
    assert_eq!(first["task"]["priority"], "low");
    assert_eq!(first["project"]["max_heavy"], 1);
    assert_eq!(first["sources"]["project.max_heavy"], "project");
    assert_eq!(other["project"]["max_heavy"], 3);
    assert_eq!(first["machine_revision"], other["machine_revision"]);
    assert_ne!(first["project_revision"], other["project_revision"]);
    let selected = read(test(a.path()).args(["--workers", "2", "--priority", "high"]));
    assert_eq!(selected["task"]["workers"], 2);
    assert_eq!(selected["task"]["priority"], "high");
    assert_eq!(selected["sources"]["task.priority"], "cli");
    assert!(!test(a.path())
        .args(["--workers", "3"])
        .output()
        .unwrap()
        .status
        .success());
    fs::write(&policy, r#"{"scheduler":{"max_heavy":4}}"#).unwrap();
    let rejected = test(a.path()).output().unwrap();
    assert!(!rejected.status.success());
    assert!(String::from_utf8_lossy(&rejected.stderr).contains("max_heavy"));
    fs::write(&policy, "{}").unwrap();
    let changed = read(&mut test(a.path()));
    assert_ne!(changed["project_revision"], first["project_revision"]);
    fs::write(machine, "{}").unwrap();
    let restricted = read(&mut test(a.path()));
    assert_ne!(restricted["machine_revision"], first["machine_revision"]);
    assert_eq!(restricted["project"]["max_heavy"], 1);
    assert!(!test(a.path())
        .args(["--priority", "high"])
        .output()
        .unwrap()
        .status
        .success());
    assert_eq!(fs::read_dir(home.path()).unwrap().count(), 1);
}
