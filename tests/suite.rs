use serde_json::Value;
use std::os::unix::fs::symlink;
use std::process::Command;

#[test]
fn unavailable_database_is_incomplete_before_install_and_persists_in_history() {
    let state = tempfile::tempdir().unwrap();
    let tools = tempfile::tempdir().unwrap();
    for tool in ["node", "npm"] {
        let bin = std::env::split_paths(&std::env::var_os("PATH").unwrap())
            .map(|dir| dir.join(tool))
            .find(|bin| bin.is_file())
            .unwrap();
        symlink(bin, tools.path().join(tool)).unwrap();
    }
    let cli = |action: &str| {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
        cmd.env_clear()
            .env("PATH", tools.path())
            .env("NATIVEBUILD_HOME", state.path())
            .arg(action)
            .arg("fixtures/postgres-suite");
        cmd
    };
    let inspect = cli("inspect").output().unwrap();
    let plan: Value = serde_json::from_slice(&inspect.stdout).unwrap();
    assert_eq!(plan["postgres_tools_found"], false);
    assert_eq!(plan["tasks"]["fast"]["cache_only"], true);
    assert_eq!(plan["tasks"]["fast"]["watchable"], true);
    assert_eq!(plan["tasks"]["integration"]["watchable"], false);
    let digest = plan["tasks"]["integration"]["approval"].as_str().unwrap();
    let run = cli("run")
        .args(["integration", "--approve", digest])
        .output()
        .unwrap();
    assert!(!run.status.success());
    assert!(!state.path().join("dependencies").exists());
    let history: Value = serde_json::from_slice(&cli("history").output().unwrap().stdout).unwrap();
    assert_eq!(history[0]["status"], "incomplete");
    assert_eq!(history[0]["checks"]["database"], "skipped");
    assert!(history[0]["skip_reason"]
        .as_str()
        .unwrap()
        .contains("PostgreSQL 18"));
}
