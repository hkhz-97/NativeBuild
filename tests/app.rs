use serde_json::{json, Value};
use std::fs;
use std::path::PathBuf;
use std::process::{Command, Output};
use tempfile::{tempdir, TempDir};

// Exercise the real CLI and Node with tiny, deterministic local package entry points.
const NEXT: &str = r#"
if (args[0] === 'typegen') {
    trace('typegen');
    fs.mkdirSync('.next/types', {recursive:true});
    fs.writeFileSync('.next/types/routes.d.ts', input);
    fs.writeFileSync('next-env.d.ts', input);
} else {
    assert.deepEqual(args, ['build','--turbopack']);
    assert(!fs.existsSync('.next/BUILD_ID'));
    assert(!fs.lstatSync('node_modules').isSymbolicLink());
    const cache = '.next/cache/compiler';
    trace('build ' + (fs.existsSync(cache) ? fs.readFileSync(cache, 'utf8') : 'cold'));
    for (const dir of ['cache','standalone','static']) fs.mkdirSync('.next/'+dir,{recursive:true});
    const info = '.next/cache/.tsbuildinfo';
    if (fs.existsSync('next-env.d.ts')) assert.equal(fs.readFileSync(info,'utf8'),input);
    fs.writeFileSync(info,'build-only');
    fs.writeFileSync(cache, input);
    fs.writeFileSync('.next/BUILD_ID', input);
    fs.writeFileSync('.next/static/chunk.js', input);
    if (input !== 'incomplete') fs.writeFileSync('.next/standalone/server.js', input);
    if (input === 'broken') process.exit(1);
}
"#;

const VITEST: &str = r#"
assert(args.includes('--project=unit') || args[args.indexOf('--project')+1] === 'unit');
assert(args.includes('--maxWorkers=2') || args[args.indexOf('--maxWorkers')+1] === '2');
if(input==='require-threads') {
    assert(args.includes('--pool=threads') && args.includes('--isolate'));
    assert.equal(process.env.NODE_COMPILE_CACHE,process.cwd()+'/.nativebuild/node-compile');
} else {
    assert(!args.includes('--pool=threads'));
    assert(!process.env.NODE_COMPILE_CACHE);
}
const related = args[0] === 'related';
if (related) assert(args.includes('src/file.ts'));
else assert.equal(args[0], 'run');
trace(related ? 'related' : 'test');
if (input === 'after-failure') fs.writeFileSync('.next/cache/.tsbuildinfo','changed by test');
if (input === 'clean-next') fs.rmSync('.next',{recursive:true,force:true});
if (input === 'fail-tests') process.exit(1);
const flag = args.findIndex(a => a.startsWith('--outputFile'));
const path = args[flag].split('=')[1] || args[flag+1];
const n = related ? 1 : 3;
fs.writeFileSync(path,JSON.stringify({
  startTime:input === 'stale-report' ? 0 : Date.now(),success:true,numFailedTests:0,numFailedTestSuites:0,
  numTotalTests:n,numPassedTests:n,numPendingTests:0,numTodoTests:0,
  numTotalTestSuites:1,numPassedTestSuites:1,numPendingTestSuites:0,
  testResults:[{name:process.cwd()+'/sample.test.ts',status:'passed',assertionResults:Array(n).fill({status:'passed',fullName:'example'})}]
}));
"#;

struct App(TempDir);

impl App {
    fn new() -> Self {
        let app = Self(tempdir().unwrap());
        let root = app.root();
        fs::create_dir_all(root.join("src")).unwrap();
        fs::create_dir(root.join("public")).unwrap();
        fs::write(root.join("public/icon.svg"), "<svg/>").unwrap();
        fs::write(root.join("src/file.ts"), "good").unwrap();
        fs::write(root.join("tsconfig.json"), "{}").unwrap();
        fs::write(
            root.join("next.config.mjs"),
            "export default {output:'standalone'}",
        )
        .unwrap();
        let pin = Command::new("node")
            .args(["-p", "process.versions.node"])
            .output()
            .unwrap();
        assert!(pin.status.success());
        fs::write(root.join(".node-version"), pin.stdout).unwrap();
        let mut manifest = json!({"name":"example","version":"1.0.0","private":true,
            "scripts":{"typecheck":"next typegen && tsc --noEmit","build":"next build --turbopack",
            "test":"vitest run --project unit","lint":"eslint --max-warnings=0"}});
        let mut packages = json!({});
        let trace = serde_json::to_string(&app.0.path().join("trace")).unwrap();
        let prefix = format!(
            r#"
const fs = process.getBuiltinModule('fs'), assert = process.getBuiltinModule('assert/strict');
const trace = line => fs.appendFileSync({trace},line+'\n');
const args = process.argv.slice(2), input = fs.readFileSync('src/file.ts','utf8');
assert(!process.env.FAKE_SECRET);
"#
        );
        for (name, version, entry, code) in [
            ("next", "16.4.6", "dist/bin/next", NEXT),
            (
                "typescript",
                "5.9.3",
                "bin/tsc",
                r#"
                assert(args.includes('--noEmit'));
                assert.equal(fs.readFileSync('.next/types/routes.d.ts','utf8'),input);
                trace('tsc');
                const info = args[args.indexOf('--tsBuildInfoFile')+1];
                assert.equal(info, '.next/cache/.tsbuildinfo');
                if (fs.existsSync(info)) assert.notEqual(fs.readFileSync(info,'utf8'),'build-only');
                if (input === 'after-failure') assert.equal(fs.readFileSync(info,'utf8'),'fail-tests');
                fs.writeFileSync(info,input);
                if (input === 'fail-types') process.exit(1);
            "#,
            ),
            ("vitest", "4.1.12", "vitest.mjs", VITEST),
            (
                "eslint",
                "9.39.1",
                "bin/eslint.js",
                r#"
                assert(args.includes('--max-warnings=0'));
                trace('lint');
                if (input === 'fail-lint') process.exit(1);
                if (input === 'old-cache') fs.mkdirSync('.nativebuild/node-compile',{recursive:true});
            "#,
            ),
        ] {
            let section = if name == "next" {
                "dependencies"
            } else {
                "devDependencies"
            };
            manifest[section][name] = json!(version);
            let folder = format!("node_modules/{name}");
            let bin = root.join(&folder).join(entry);
            fs::create_dir_all(bin.parent().unwrap()).unwrap();
            fs::write(bin, prefix.clone() + code).unwrap();
            packages[&folder] = json!({"name":name,"version":version});
            fs::write(
                root.join(&folder).join("package.json"),
                packages[&folder].to_string(),
            )
            .unwrap();
        }
        fs::write(root.join("package.json"), manifest.to_string()).unwrap();
        packages[""] = manifest;
        let lock =
            json!({"name":"example","version":"1.0.0","lockfileVersion":3,"packages":packages});
        fs::write(root.join("package-lock.json"), lock.to_string()).unwrap();
        app
    }

    fn database() -> Self {
        let app = Self::new();
        let path = app.root().join("package.json");
        let mut pkg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
        pkg["scripts"]["test"] = json!("vitest run");
        pkg["scripts"]["db:migrate"] = json!("node scripts/migrate.mjs");
        fs::write(&path, pkg.to_string()).unwrap();
        fs::create_dir(app.root().join("scripts")).unwrap();
        fs::create_dir(app.root().join("migrations")).unwrap();
        fs::write(app.root().join("scripts/migrate.mjs"), "").unwrap();
        app
    }

    fn root(&self) -> PathBuf {
        self.0.path().join("project")
    }
    fn trace(&self) -> String {
        fs::read_to_string(self.0.path().join("trace")).unwrap_or_default()
    }
    fn cli(&self, action: &str) -> Command {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
        cmd.arg(action)
            .arg(self.root())
            .env("NATIVEBUILD_HOME", self.0.path().join("state"))
            .env("FAKE_SECRET", "sensitive");
        cmd
    }

    fn inspect(&self) -> Value {
        let out = self.cli("inspect").output().unwrap();
        assert!(out.status.success(), "{out:?}");
        serde_json::from_slice(&out.stdout).unwrap()
    }

    fn run(&self, task: &str, plan: &Value) -> Output {
        let mut cmd = self.cli("run");
        let token = plan["tasks"][task]["approval"]
            .as_str()
            .unwrap_or_else(|| panic!("missing {task}: {plan}"));
        cmd.args([task, "--approve", token]);
        if !matches!(task, "build" | "build-reuse") {
            cmd.args(["--workers", "2"]);
        }
        if task == "test-affected" {
            cmd.args(["--changed", "src/file.ts"]);
        }
        cmd.output().unwrap()
    }

    fn check(&self, task: &str, status: &str) -> Value {
        let out = self.run(task, &self.inspect());
        assert_eq!(out.status.success(), status == "passed", "{out:?}");
        let events: Vec<Value> = serde_json::Deserializer::from_slice(&out.stdout)
            .into_iter()
            .collect::<Result<_, _>>()
            .unwrap();
        assert_eq!(events.len(), 2, "{out:?}");
        assert_eq!(events[0]["status"], "running");
        assert_eq!(events[0]["checks"]["database"], "pending");
        assert_eq!(events[0]["checks"]["full"], "pending");
        assert_eq!(events[1]["status"], status, "{out:?}");
        for name in [".next", ".nativebuild", "next-env.d.ts"] {
            assert!(
                !self.root().join(name).exists(),
                "{name} leaked to checkout"
            );
        }
        events[1].clone()
    }
}

#[test]
fn build_publishes_only_complete_outputs_and_reuses_last_good_cache() {
    let app = App::new();
    for (input, status, restored) in [
        ("good", "passed", false),
        ("broken", "failed", true),
        ("incomplete", "failed", true),
        ("edited", "passed", true),
    ] {
        fs::write(app.root().join("src/file.ts"), input).unwrap();
        let event = app.check("build", status);
        let name = format!("builds/{}", event["run_id"]);
        let artifact = app.0.path().join("state").join(&name);
        assert_eq!(
            event["details"]["completed"]["build"] == true,
            status == "passed"
        );
        if status == "passed" {
            assert_eq!(event["artifact"], name);
            assert_eq!(event["details"]["cache_restored"], restored);
            assert!(artifact.join("public/icon.svg").is_file());
            for file in ["server.js", ".next/static/chunk.js", ".next/BUILD_ID"] {
                assert_eq!(fs::read_to_string(artifact.join(file)).unwrap(), input);
            }
        } else {
            assert!(event["artifact"].is_null());
            assert!(!artifact.exists());
        }
    }
    assert_eq!(
        app.trace(),
        "build cold\nbuild good\nbuild good\nbuild good\n"
    );
}

#[test]
fn build_reuse_is_explicit_and_checks_the_entire_install_and_artifact() {
    let app = App::new();
    let plan = app.inspect();
    let cli = |task: &str| {
        app.cli("build")
            .args([
                "--reuse",
                "--approve",
                plan["tasks"][task]["approval"].as_str().unwrap(),
            ])
            .output()
            .unwrap()
    };
    assert!(!cli("build").status.success());
    let first = app.check("build-reuse", "passed");
    let id = first["run_id"].as_i64().unwrap();
    assert_eq!(first["checks"]["build"], "passed");
    let out = cli("build-reuse");
    assert!(out.status.success(), "{out:?}");
    let hit: Value = serde_json::from_slice(
        out.stdout
            .trim_ascii()
            .rsplit(|b| *b == b'\n')
            .next()
            .unwrap(),
    )
    .unwrap();
    assert_eq!(hit["checks"]["build"], "cached");
    assert_eq!(hit["details"]["reused_from_run_id"], id);
    assert_eq!(hit["artifact"], first["artifact"]);
    assert_eq!(hit["checks"]["full"], "pending");
    assert_eq!(app.trace(), "build cold\n");
    let artifact = app
        .0
        .path()
        .join("state")
        .join(first["artifact"].as_str().unwrap());
    fs::write(artifact.join("server.js"), "bad!").unwrap();
    let repaired = app.check("build-reuse", "passed");
    assert_eq!(repaired["checks"]["build"], "passed");
    assert_ne!(repaired["artifact"], first["artifact"]);
    let dependency = app.root().join("node_modules/next/other.js");
    for data in ["one", "two"] {
        fs::write(&dependency, data).unwrap();
        assert_eq!(
            app.check("build-reuse", "passed")["checks"]["build"],
            "passed"
        );
    }
    fs::write(app.root().join("public/icon.svg"), "<svg>edited</svg>").unwrap();
    assert!(!cli("build-reuse").status.success());
    assert_eq!(
        app.check("build-reuse", "passed")["checks"]["build"],
        "passed"
    );
    app.check("build", "passed");
    assert_eq!(app.trace().lines().count(), 6);
    fs::write(app.root().join("src/file.ts"), "broken").unwrap();
    for _ in 0..2 {
        let failed = app.check("build-reuse", "failed");
        assert!(failed["artifact"].is_null());
    }
}

#[test]
fn verify_seeds_build_after_tsc_and_keeps_only_the_last_passing_typecheck() {
    let app = App::new();
    app.check("build", "passed");
    let input = app.root().join("src/file.ts");
    fs::write(&input, "fail-tests").unwrap();
    let failed = app.check("verify", "failed");
    assert_eq!(failed["checks"]["test"], "failed");
    assert_eq!(failed["details"]["typecheck_cache_restored"], false);
    fs::write(&input, "fail-types").unwrap();
    app.check("verify", "failed");
    fs::write(&input, "after-failure").unwrap();
    let passed = app.check("verify", "passed");
    assert_eq!(passed["details"]["typecheck_cache_restored"], true);
    assert!(app
        .trace()
        .ends_with("lint\ntypegen\ntsc\ntest\nbuild good\n"));
}

#[test]
fn verify_restores_compiler_state_after_tests_clean_next() {
    let app = App::new();
    fs::write(app.root().join("src/file.ts"), "clean-next").unwrap();
    let event = app.check("verify", "passed");
    assert_eq!(event["checks"]["build"], "passed");
}

#[test]
fn inspection_distinguishes_database_verification_from_local_checks() {
    for (app, db) in [(App::new(), false), (App::database(), true)] {
        let plan = app.inspect();
        for task in ["verify", "verify-threads"] {
            assert_eq!(plan["tasks"][task]["application"], true);
            assert_eq!(plan["tasks"][task]["database"], db);
        }
        assert_eq!(plan["tasks"]["test-threads"]["database"], false);
    }
}

#[test]
fn verify_reuses_compiler_state_and_stops_on_a_bad_edit() {
    let app = App::new();
    let first = app.check("verify", "passed");
    assert_eq!(first["details"]["typecheck_cache_restored"], false);
    fs::write(app.root().join("src/file.ts"), "fail-types").unwrap();
    let failed = app.check("verify", "failed");
    assert_eq!(failed["details"]["typecheck_cache_restored"], true);
    assert_eq!(failed["checks"]["typecheck"], "failed");
    assert_eq!(failed["checks"]["test"], "pending");
    assert!(failed["artifact"].is_null());
    assert!(app.trace().ends_with("lint\ntypegen\ntsc\n"));
    fs::write(app.root().join("src/file.ts"), "edited").unwrap();
    let edited = app.check("verify", "passed");
    assert_eq!(edited["details"]["typecheck_cache_restored"], true);
    assert_eq!(edited["details"]["cache_restored"], true);
    fs::write(
        app.root().join("tsconfig.json"),
        r#"{"compilerOptions":{"strict":true}}"#,
    )
    .unwrap();
    let changed = app.check("verify", "passed");
    assert_eq!(changed["details"]["typecheck_cache_restored"], false);
    assert_eq!(changed["details"]["cache_restored"], false);
}

#[test]
fn threads_preserve_unit_scope_and_require_a_separate_approval() {
    let app = App::new();
    fs::write(app.root().join("src/file.ts"), "require-threads").unwrap();
    let plan = app.inspect();
    let run = |task: &str, key: &str| {
        app.cli(task)
            .args([
                "--threads",
                "--approve",
                plan["tasks"][key]["approval"].as_str().unwrap(),
            ])
            .output()
            .unwrap()
    };
    assert!(!run("test", "test").status.success());
    assert!(!run("verify", "verify").status.success());
    assert!(!run("verify", "test-threads").status.success());
    assert_eq!(app.trace(), "");
    for (task, key) in [("test", "test-threads"), ("verify", "verify-threads")] {
        let out = run(task, key);
        assert!(out.status.success(), "{out:?}");
        let event: Value = serde_json::from_slice(
            out.stdout
                .trim_ascii()
                .rsplit(|b| *b == b'\n')
                .next()
                .unwrap(),
        )
        .unwrap();
        assert_eq!(event["task"], key);
        assert_eq!(event["details"]["selection"], "unit");
        assert_eq!(event["details"]["pool"], "threads");
        assert_eq!(event["details"]["tests"]["passed"], 3);
        assert_eq!(event["checks"]["test"], "passed");
        assert_eq!(event["checks"]["full"], "pending");
        assert_eq!(event["checks"]["database"], "pending");
        if task == "verify" {
            for stage in ["lint", "typecheck", "build"] {
                assert_eq!(event["checks"][stage], "passed");
            }
            assert_eq!(event["artifact"], format!("builds/{}", event["run_id"]));
        }
    }
    assert_eq!(app.trace(), "test\nlint\ntypegen\ntsc\ntest\nbuild cold\n");
    fs::write(app.root().join("src/file.ts"), "fail-types").unwrap();
    let failed = app.check("verify-threads", "failed");
    assert_eq!(failed["checks"]["typecheck"], "failed");
    assert_eq!(failed["checks"]["test"], "pending");
    assert!(failed["artifact"].is_null());
    fs::write(app.root().join("src/file.ts"), "old-cache").unwrap();
    let failed = app.check("verify-threads", "failed");
    assert_eq!(failed["checks"]["test"], "failed");
    assert!(app.trace().ends_with("lint\ntypegen\ntsc\n"));
    fs::write(app.root().join("src/file.ts"), "fail-tests").unwrap();
    app.check("test-threads", "failed");
}

#[test]
fn unit_and_affected_tests_report_counts_without_certifying_full_or_database() {
    let app = App::new();
    for task in ["test", "test-affected", "verify"] {
        let event = app.check(task, "passed");
        let n = if task == "test-affected" { 1 } else { 3 };
        assert_eq!(event["details"]["tests"]["passed"], n, "{event}");
        assert_eq!(event["details"]["tests"]["total"], n, "{event}");
        assert_eq!(event["checks"]["full"], "pending");
        assert_eq!(event["checks"]["database"], "pending");
    }
    assert_eq!(
        app.trace(),
        "test\nrelated\nlint\ntypegen\ntsc\ntest\nbuild cold\n"
    );
    for failure in ["fail-tests", "stale-report"] {
        fs::write(app.root().join("src/file.ts"), failure).unwrap();
        app.check("test", "failed");
    }
    fs::write(app.root().join("src/file.ts"), "fail-lint").unwrap();
    app.check("verify", "failed");
    assert!(app.trace().ends_with("test\ntest\nlint\n"));
}

#[test]
fn queued_run_rejects_changed_tool_after_approval() {
    use std::io::{BufRead, BufReader};
    use std::process::Stdio;

    let app = App::new();
    let plan = app.inspect();
    let state = app.0.path().join("state");
    fs::create_dir_all(&state).unwrap();
    let slot = fs::File::create(state.join("heavy.lock")).unwrap();
    slot.lock().unwrap();
    let mut child = app
        .cli("test")
        .args([
            "--approve",
            plan["tasks"]["test"]["approval"].as_str().unwrap(),
            "--workers",
            "2",
        ])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut output = BufReader::new(child.stdout.take().unwrap());
    let mut line = String::new();
    output.read_line(&mut line).unwrap();
    assert_eq!(
        serde_json::from_str::<Value>(&line).unwrap()["status"],
        "running"
    );
    fs::write(
        app.root().join("node_modules/vitest/vitest.mjs"),
        "process.exit(0)",
    )
    .unwrap();
    drop(slot);
    let status = child.wait_with_output().unwrap();
    assert!(!status.status.success());
    assert!(
        String::from_utf8_lossy(&status.stderr).contains("changed after approval"),
        "{status:?}"
    );
    assert!(app.trace().is_empty());
}

#[test]
fn database_origin_is_explicit_reviewed_and_specific_to_the_database_scope() {
    let app = App::database();
    let original = app
        .cli("inspect")
        .env_remove("NATIVEBUILD_TEST_ORIGIN")
        .output()
        .unwrap();
    let initial: Value = serde_json::from_slice(&original.stdout).unwrap();
    let inspect = |origin: &str| {
        app.cli("inspect")
            .env("NATIVEBUILD_TEST_ORIGIN", origin)
            .output()
            .unwrap()
    };
    let plan: Value = serde_json::from_slice(&inspect("http://localhost:7000").stdout).unwrap();
    for task in [
        "verify",
        "integration",
        "verify-threads",
        "integration-threads",
    ] {
        assert!(plan["tasks"][task]["command"]
            .as_str()
            .unwrap()
            .contains("APP_URL=http://localhost:7000"));
        assert_ne!(
            initial["tasks"][task]["approval"],
            plan["tasks"][task]["approval"]
        );
    }
    assert_eq!(initial["tasks"]["test"], plan["tasks"]["test"]);
    for bad in [
        "https://prod.invalid:3000",
        "http://localhost:0",
        "http://user@localhost:80",
        "http://localhost:3000/path",
        "http://127.0.0.1:42?x",
    ] {
        assert!(!inspect(bad).status.success());
    }
}

#[test]
fn threaded_database_tasks_require_matching_approval_and_never_fall_back_to_unit_tests() {
    let app = App::database();
    let plan = app.inspect();
    let node = std::env::split_paths(&std::env::var_os("PATH").unwrap())
        .map(|dir| dir.join("node"))
        .find(|path| path.is_file())
        .unwrap();
    std::os::unix::fs::symlink(node, app.0.path().join("node")).unwrap();
    for (task, args) in [("integration", vec!["--integration"]), ("verify", vec![])] {
        let key = format!("{task}-threads");
        let run = |approval: &str| {
            app.cli(if task == "integration" { "test" } else { task })
                .env("PATH", app.0.path())
                .args(&args)
                .args([
                    "--threads",
                    "--approve",
                    plan["tasks"][approval]["approval"].as_str().unwrap(),
                ])
                .output()
                .unwrap()
        };
        assert!(run(task).stdout.is_empty());
        let out = run(&key);
        assert!(!out.status.success());
        let event: Value = serde_json::from_slice(
            out.stdout
                .trim_ascii()
                .rsplit(|b| *b == b'\n')
                .next()
                .unwrap(),
        )
        .unwrap();
        assert_eq!(event["task"], key);
        assert_eq!(event["status"], "incomplete");
        assert_eq!(event["checks"]["database"], "skipped");
        assert_eq!(event["checks"]["full"], "pending");
        assert!(event["artifact"].is_null());
    }
    assert!(app.trace().is_empty());
}

#[test]
fn changed_source_and_lifecycle_hooks_prevent_execution() {
    let app = App::new();
    let plan = app.inspect();
    fs::write(app.root().join("src/file.ts"), "edited").unwrap();
    for task in ["build", "test", "test-affected", "verify"] {
        assert!(!app.run(task, &plan).status.success());
    }
    assert!(app.trace().is_empty());
    for (hook, task) in [
        ("prebuild", "build"),
        ("posttest", "test"),
        ("prelint", "verify"),
        ("verify", "verify"),
        ("preverify", "verify-threads"),
        ("verify", "verify-threads"),
        ("postverify-threads", "verify-threads"),
        ("integration", "integration-threads"),
        ("preintegration", "verify-threads"),
        ("integration-threads", "integration-threads"),
        ("pretest-affected", "test-affected"),
        ("pretest", "test-threads"),
        ("build-reuse", "build-reuse"),
    ] {
        let app = App::database();
        let file = app.root().join("package.json");
        let mut pkg: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
        pkg["scripts"][hook] = json!("node hook.js");
        fs::write(file, pkg.to_string()).unwrap();
        assert!(app.inspect()["tasks"][task].is_null(), "{hook}");
        assert!(app.trace().is_empty());
    }
}

#[test]
fn verify_reports_failed_build_when_publication_conflicts() {
    let app = App::new();
    let existing = app.0.path().join("state/builds/1");
    fs::create_dir_all(&existing).unwrap();
    fs::write(existing.join("server.js"), "previous").unwrap();
    let event = app.check("verify", "failed");
    assert_eq!(event["run_id"], 1);
    assert_eq!(event["checks"]["test"], "passed");
    assert_eq!(event["checks"]["build"], "failed");
    assert!(event["details"]["completed"]["build"].is_null());
    assert!(event["artifact"].is_null());
    assert_eq!(
        fs::read_to_string(existing.join("server.js")).unwrap(),
        "previous"
    );
}

#[test]
fn static_queue_rechecks_approved_tools_before_application_preparation() {
    use std::{
        process::Stdio,
        time::{Duration, Instant},
    };
    let app = App::new();
    let plan = app.inspect();
    let home = app.0.path().join("state");
    fs::create_dir_all(&home).unwrap();
    fs::write(
        home.join("config.json"),
        r#"{"scheduler":{"enabled":true}}"#,
    )
    .unwrap();
    let lock = fs::File::create(home.join("heavy.lock")).unwrap();
    lock.lock().unwrap();
    let child = app
        .cli("test")
        .args([
            "--approve",
            plan["tasks"]["test"]["approval"].as_str().unwrap(),
        ])
        .env("TMPDIR", &home)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(8);
    loop {
        let out = Command::new(env!("CARGO_BIN_EXE_nativebuild"))
            .env("NATIVEBUILD_HOME", &home)
            .args(["queue", "--json"])
            .output()
            .unwrap();
        assert!(out.status.success(), "{out:?}");
        let report: Value = serde_json::from_slice(&out.stdout).unwrap();
        if report["requests"][0]["status"] == "queued" {
            break;
        }
        assert!(Instant::now() < deadline);
        std::thread::sleep(Duration::from_millis(10));
    }
    assert!(fs::read_dir(&home).unwrap().all(|e| !e
        .unwrap()
        .file_name()
        .to_string_lossy()
        .starts_with(".nativebuild-snapshot-")));
    fs::write(
        app.root().join("node_modules/vitest/vitest.mjs"),
        "process.exit(0)",
    )
    .unwrap();
    drop(lock);
    let out = child.wait_with_output().unwrap();
    assert!(!out.status.success());
    assert!(out.stdout.is_empty());
    assert!(
        String::from_utf8_lossy(&out.stderr).contains("Approval does not match"),
        "{out:?}"
    );
    assert!(app.trace().is_empty());
}

#[test]
fn scheduled_verification_owns_one_reservation_and_blocks_dependents() {
    let app = App::new();
    let state = app.0.path().join("state");
    fs::create_dir(&state).unwrap();
    fs::write(
        state.join("config.json"),
        r#"{"scheduler":{"enabled":true,"max_concurrent":1}}"#,
    )
    .unwrap();
    let policy = app.root().join("nativebuild.json");
    fs::write(&policy, r#"{"tasks":{"test":{"max_workers":1}}}"#).unwrap();
    let denied = app.run("verify", &app.inspect());
    assert!(
        !denied.status.success() && denied.stdout.is_empty(),
        "{denied:?}"
    );
    assert!(app.trace().is_empty());
    fs::write(policy, "{}").unwrap();
    let passed = app.check("verify", "passed");
    assert_eq!(passed["details"]["workflow_id"], passed["run_id"]);
    assert_eq!(
        passed["details"]["workflow_stages"],
        json!(["lint", "typecheck", "test", "build"])
    );
    let db = rusqlite::Connection::open(state.join("timeline.sqlite3")).unwrap();
    let sequence = || {
        db.query_row(
            "SELECT seq FROM sqlite_sequence WHERE name='scheduler_tasks'",
            [],
            |row| row.get::<_, i64>(0),
        )
        .unwrap()
    };
    let before = sequence();
    fs::write(app.root().join("src/file.ts"), "fail-types").unwrap();
    let failed = app.check("verify-threads", "failed");
    assert_eq!(sequence(), before + 1);
    assert_eq!(failed["checks"]["typecheck"], "failed");
    assert_eq!(failed["checks"]["test"], "pending");
    assert_eq!(failed["checks"]["build"], "pending");
    assert!(failed["artifact"].is_null());
    assert_eq!(
        db.query_row("SELECT COUNT(*) FROM scheduler_tasks", [], |row| row
            .get::<_, i64>(0))
            .unwrap(),
        0
    );
}

#[test]
fn cancelling_a_reuse_waiter_preserves_the_owner_and_verified_output() {
    use std::{
        process::Stdio,
        thread,
        time::{Duration, Instant},
    };
    let app = App::new();
    let state = app.0.path().join("state");
    fs::create_dir(&state).unwrap();
    fs::write(state.join("config.json"),r#"{"scheduler":{"enabled":true,"max_concurrent":1,"queue":{"default_timeout_seconds":12}}}"#).unwrap();
    let release = app.0.path().join("release");
    let next = app.root().join("node_modules/next/dist/bin/next");
    let mut compiler = fs::read_to_string(&next).unwrap();
    compiler.push_str(&format!(
        r#"
        const deadline = Date.now()+10000;
        while (!fs.existsSync({})) {{
            if (Date.now() > deadline) process.exit(1);
            Atomics.wait(new Int32Array(new SharedArrayBuffer(4)),0,0,10);
        }}"#,
        serde_json::to_string(&release).unwrap()
    ));
    fs::write(&next, compiler).unwrap();
    let plan = app.inspect();
    let launch = || {
        app.cli("build")
            .args([
                "--reuse",
                "--approve",
                plan["tasks"]["build-reuse"]["approval"].as_str().unwrap(),
            ])
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap()
    };
    let control = |args: &[&str]| {
        let out = Command::new(env!("CARGO_BIN_EXE_nativebuild"))
            .env("NATIVEBUILD_HOME", &state)
            .args(args)
            .output()
            .unwrap();
        assert!(out.status.success(), "{out:?}");
        serde_json::from_slice::<Value>(&out.stdout).unwrap()
    };
    let pending = |count| {
        let end = Instant::now() + Duration::from_secs(5);
        loop {
            let queue = control(&["queue", "--json"]);
            let rows: Vec<_> = queue["requests"]
                .as_array()
                .unwrap()
                .iter()
                .filter(|r| r["status"] == "queued")
                .map(|r| r["request_id"].as_i64().unwrap())
                .collect();
            if rows.len() == count && app.trace() == "build cold\n" {
                break rows;
            }
            assert!(Instant::now() < end, "{queue}");
            thread::sleep(Duration::from_millis(10));
        }
    };
    let mut owner = launch();
    pending(0);
    let leaving = launch();
    let id = pending(1)[0].to_string();
    let remaining = launch();
    pending(2);
    control(&["queue", "--json", "cancel", &id]);
    let cancelled = leaving.wait_with_output().unwrap();
    assert_eq!(cancelled.status.code(), Some(130));
    assert!(cancelled.stdout.is_empty());
    assert!(owner.try_wait().unwrap().is_none());
    fs::write(release, "").unwrap();
    let finish = |child: std::process::Child| {
        let out = child.wait_with_output().unwrap();
        assert!(out.status.success(), "{out:?}");
        serde_json::from_slice::<Value>(
            out.stdout
                .trim_ascii()
                .rsplit(|b| *b == b'\n')
                .next()
                .unwrap(),
        )
        .unwrap()
    };
    let first = finish(owner);
    let second = finish(remaining);
    assert_eq!(first["checks"]["build"], "passed");
    assert_eq!(second["checks"]["build"], "cached");
    assert_ne!(first["run_id"], second["run_id"]);
    assert_eq!(second["details"]["reused_from_run_id"], first["run_id"]);
    assert_eq!(second["artifact"], first["artifact"]);
    assert_eq!(app.trace(), "build cold\n");
    assert_eq!(control(&["queue", "--json"])["requests"], json!([]));
}
