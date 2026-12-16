use super::*;
use std::fs;
use std::os::unix::fs::symlink;
use tempfile::tempdir;

fn task<'a>(report: &'a Value, kind: &str, name: &str) -> &'a Value {
    report["tasks"]
        .as_array()
        .unwrap()
        .iter()
        .find(|t| t["kind"] == kind && t["name"] == name)
        .unwrap()
}

#[test]
fn detects_scripts_and_sdk_without_leaking_arguments() -> R<()> {
    let dir = tempdir()?;
    let root = dir.path();
    fs::write(
        root.join("package.json"),
        r#"{"scripts":{"check":"node --check file.js","stack":"docker compose up --secret HIDDEN1","db":"node db.mjs","custom":"$HIDDEN2 test"}}"#,
    )?;
    fs::write(root.join("file.js"), "const ok=true;")?;
    fs::write(root.join("db.mjs"),"import Docker from 'dockerode'; const c = new Docker({socketPath:'/var/run/docker.sock'});")?;
    let r = inspect(root)?;
    assert_eq!(r["docker_free"], false);
    assert_eq!(task(&r, "script", "check")["route"], "native");
    assert_eq!(task(&r, "script", "stack")["route"], "linux_container");
    assert!(task(&r, "script", "db")["blockers"]
        .to_string()
        .contains("docker_sdk"));
    assert!(r["blockers"].to_string().contains("docker_socket"));
    assert!(!r.to_string().contains("HIDDEN"));
    Ok(())
}

#[test]
fn offline_fixture_inventory() -> R<()> {
    for profile in ["sqlite-web", "postgres-suite"] {
        let r = inspect(&Path::new("fixtures").join(profile))?;
        let image = task(&r, "dockerfile", "Dockerfile");
        assert_eq!(image["targets"], json!(["build", "runtime"]));
        assert_eq!(image["route"], "linux_builder");
        assert!(r["docker_free"].is_null());
        assert_eq!(r["offline"], true);
        assert!(r["scanned_files"].as_u64().unwrap() > 8);
    }
    Ok(())
}

#[test]
fn detects_compose_ci_and_redacts_values() -> R<()> {
    let dir = tempdir()?;
    let root = dir.path();
    fs::write(
        root.join("compose.yaml"),
        r#"services:
  db:
    image: registry.example.invalid/db:12
    platform: linux/arm64
    ports:
      - "15432:5432"
    volumes:
      - data:/var/lib/postgres
    environment:
      - PASSWORD=${HIDDEN:-HIDDEN1}
  web:
    image: https://secret:HIDDEN2@example.invalid/app
    ports: ["${HIDDEN3}:80"]
volumes:
  data:
"#,
    )?;
    fs::create_dir_all(root.join(".github/workflows"))?;
    fs::write(
        root.join(".github/workflows/ci.yml"),
        "jobs:\n  test:\n    steps:\n      - run: docker buildx build --secret HIDDEN4 .\n",
    )?;
    let r = inspect(root)?;
    let db = task(&r, "compose", "db");
    assert_eq!(db["platforms"], json!(["linux/arm64"]));
    assert_eq!(db["ports"], json!(["15432:5432"]));
    assert_eq!(db["mounts"], json!(["volume"]));
    assert!(!db["persistent_data"].as_array().unwrap().is_empty());
    assert!(db["blockers"].to_string().contains("private_registry"));
    assert!(r["tasks"]
        .as_array()
        .unwrap()
        .iter()
        .any(|t| t["kind"] == "ci" && t["blockers"].to_string().contains("docker_cli")));
    assert!(!r.to_string().contains("HIDDEN"));
    assert_eq!(r["docker_free"], false);
    Ok(())
}

#[test]
fn rejects_links_and_context_escape_and_hashes_configuration() -> R<()> {
    let dir = tempdir()?;
    let root = dir.path();
    fs::write(root.join("nativebuild.json"), "{}")?;
    let old = inspect(root)?["fingerprint"].clone();
    assert_eq!(old, inspect(root)?["fingerprint"]);
    fs::write(root.join("nativebuild.json"), "{ }")?;
    assert_ne!(old, inspect(root)?["fingerprint"]);
    fs::write(
        root.join("compose.yaml"),
        "services:\n  app:\n    build: ../elsewhere\n",
    )?;
    assert!(inspect(root).is_err());
    fs::remove_file(root.join("compose.yaml"))?;
    symlink("../outside", root.join("Dockerfile"))?;
    assert!(inspect(root).is_err());
    Ok(())
}

#[test]
fn command_options_and_nested_data() -> R<()> {
    let dir = tempdir()?;
    let root = dir.path();
    fs::write(
        root.join("package.json"),
        r#"{"scripts":{"stack":"docker run --platform linux/arm64 -p 8020:80 -v data:/data postgres:18"}}"#,
    )?;
    fs::write(
        root.join("Dockerfile"),
        "FROM scratch\nCOPY [\"../outside\",\"/app\"]\n",
    )?;
    assert!(inspect(root).is_err());
    fs::remove_file(root.join("Dockerfile"))?;
    fs::write(root.join("compose.yml"),"services:\n  db:\n    volumes:\n      - type: bind\n        source: ./db\n        target: /data\n    ports:\n      - target: 5432\n        published: '15432'\n")?;
    let r = inspect(root)?;
    let stack = task(&r, "script", "stack");
    assert_eq!(stack["mounts"], json!(["volume"]));
    assert_eq!(stack["platforms"], json!(["linux/arm64"]));
    assert_eq!(stack["ports"], json!(["8020:80"]));
    assert_eq!(stack["images"], json!(["postgres:18"]));
    let db = task(&r, "compose", "db");
    assert_eq!(db["mounts"], json!(["bind"]));
    assert_eq!(db["ports"], json!(["15432", "5432"]));
    Ok(())
}

#[test]
fn rejects_literal_escapes_in_supported_commands() -> R<()> {
    let dir = tempdir()?;
    let root = dir.path();
    for cmd in [
        "node --check ../outside.js",
        "docker build ../outside",
        "docker build -t project:test -f ../app.dockerfile .",
        "docker buildx build --file=../outside .",
        "docker compose -f ../outside.yaml up",
        "docker-compose --file ../elsewhere.yml up",
        "docker run --mount type=bind,source=../outside,target=/data busybox",
        "docker run --mount=type=bind,src=/outside,dst=/data busybox",
        "docker run -v ../docker.sock.backup:/data busybox",
        "docker run -v ./foo/../../docker.sock:/data busybox",
    ] {
        fs::write(
            root.join("package.json"),
            json!({"scripts":{"test":cmd}}).to_string(),
        )?;
        assert!(inspect(root).is_err(), "accepted {cmd}");
    }
    fs::remove_file(root.join("package.json"))?;
    for mount in [
        "- ../docker.sock.backup:/app",
        "- type: bind\n        source: ../docker.sock\n        target: /app",
    ] {
        fs::write(
            root.join("compose.yml"),
            format!("services:\n  app:\n    volumes:\n      {mount}\n"),
        )?;
        assert!(inspect(root).is_err(), "accepted {mount}");
    }
    fs::write(
        root.join("compose.yml"),
        "services:\n  app:\n    volumes:\n      - /var/run/docker.sock:/var/run/docker.sock\n",
    )?;
    let r = inspect(root)?;
    assert_eq!(r["docker_free"], false);
    assert!(r["blockers"].to_string().contains("docker_socket"));
    Ok(())
}

#[test]
fn direct_build_recipes_are_bound_but_generated_trees_and_credentials_are_not() -> R<()> {
    let dir = tempdir()?;
    let root = dir.path();
    fs::write(
        root.join("compose.yaml"),
        "services:\n  web:\n    build: ./build\n",
    )?;
    for folder in ["build", "out", "target", ".docker"] {
        fs::create_dir(root.join(folder))?;
        let path = root.join(folder).join("Dockerfile");
        fs::write(&path, "FROM scratch\n")?;
        let old = inspect(root)?;
        let name = format!("{folder}/Dockerfile");
        assert!(old["tasks"]
            .as_array()
            .unwrap()
            .iter()
            .any(|t| t["path"] == name));
        fs::write(&path, "FROM busybox\n")?;
        assert_ne!(old["fingerprint"], inspect(root)?["fingerprint"]);
    }
    fs::create_dir(root.join("target/debug"))?;
    fs::write(root.join("target/debug/main.sh"), "docker run HIDDEN")?;
    fs::write(root.join(".docker/config.json"), "HIDDEN")?;
    let old = inspect(root)?;
    fs::write(root.join(".docker/config.json"), "CHANGED")?;
    assert_eq!(old["fingerprint"], inspect(root)?["fingerprint"]);
    assert!(!old.to_string().contains("HIDDEN"));
    assert!(old["blockers"].to_string().contains("unreviewed_files"));
    Ok(())
}

#[test]
fn redacts_entire_dynamic_fields_and_distinguishes_prose_from_commands() -> R<()> {
    let dir = tempdir()?;
    let root = dir.path();
    fs::write(root.join("README.md"), "Run docker compose up")?;
    fs::write(
        root.join("package-lock.json"),
        r#"{"dockerode":{"test":"docker run"}}"#,
    )?;
    fs::write(
        root.join("package.json"),
        r#"{"scripts":{"check":"node --check $HIDDEN","missing":"node --check missing.js"}}"#,
    )?;
    fs::write(
        root.join(".gitlab-ci.yml"),
        "build:\n  platforms: ${PLATFORMS:-linux/arm64,private/value,linux/amd64}\n",
    )?;
    let r = inspect(root)?;
    assert!(r["docker_free"].is_null());
    assert!(!r.to_string().contains("private/value"));
    assert!(!r.to_string().contains("HIDDEN"));
    for label in ["missing", "check"] {
        let t = task(&r, "script", label);
        assert_eq!(t["route"], "unknown");
        assert!(!t["blockers"].as_array().unwrap().is_empty());
    }
    Ok(())
}
