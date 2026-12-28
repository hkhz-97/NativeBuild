use serde_json::{json, Value};
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::process::{Command, Output};
use tempfile::{tempdir, TempDir};

const BASIC: &str = "next typegen && tsc --noEmit";
const HEAP: &str = "next typegen && NODE_OPTIONS=--max-old-space-size=4096 tsc --noEmit";

// Run deterministic stand-ins through the actual Node executable, without npm or network access.
const NEXT: &str = r#"
log("next");
assert.equal(process.env.NODE_DISABLE_COMPILE_CACHE, undefined);
assert.deepEqual(process.execArgv, []);
assert.deepEqual(process.argv.slice(2), ["typegen"]);
if (input === "typegen-error") process.exit(8);
fs.mkdirSync(".next/types", {recursive:true});
if (input !== "missing-routes") fs.writeFileSync(".next/types/routes.d.ts", input);
if (input !== "missing-env") fs.writeFileSync("next-env.d.ts", input);
"#;

const TSC: &str = r#"
const args = process.argv.slice(2);
assert.equal(process.env.NODE_DISABLE_COMPILE_CACHE, "1");
const mod = require("node:module");
if (mod.enableCompileCache)
    assert.equal(mod.enableCompileCache().status, mod.constants.compileCacheStatus.DISABLED);
assert.deepEqual(process.execArgv, largerPool ? ["--v8-pool-size=8"] : []);
assert.deepEqual(args, ["--noEmit", "--incremental", "--tsBuildInfoFile", ".nativebuild.tsbuildinfo"]);
const info = args[args.indexOf("--tsBuildInfoFile") + 1];
assert.equal(require("node:path").resolve(info), process.cwd() + "/.nativebuild.tsbuildinfo");
log("tsc " + (fs.existsSync(info) ? fs.readFileSync(info,"utf8") : "cold"));
for (const path of [".next/types/routes.d.ts","next-env.d.ts"])
    assert.equal(fs.readFileSync(path,"utf8"),input);
const limited = JSON.parse(fs.readFileSync("package.json")).scripts.typecheck.includes("4096");
assert.equal([process.env.NODE_OPTIONS,...process.execArgv].includes("--max-old-space-size=4096"),limited);
fs.writeFileSync(info, input);
if (input === "tsc-error") process.exit(2);
"#;

struct App(TempDir);

impl App {
    fn new(script: &str) -> Self {
        Self::with_scheduler(script, false)
    }

    fn with_scheduler(script: &str, scheduled: bool) -> Self {
        let app = Self(tempdir().unwrap());
        if scheduled {
            let state = app.0.path().join("state");
            fs::create_dir(&state).unwrap();
            fs::write(
                state.join("config.json"),
                r#"{"scheduler":{"enabled":true}}"#,
            )
            .unwrap();
        }
        let root = app.root();
        fs::create_dir(&root).unwrap();
        let pin = Command::new("node")
            .args(["-p", "process.versions.node"])
            .output()
            .unwrap();
        assert!(pin.status.success());
        fs::write(root.join(".node-version"), pin.stdout).unwrap();
        fs::write(
            root.join("tsconfig.json"),
            r#"{"compilerOptions":{"incremental":true}}"#,
        )
        .unwrap();
        fs::write(root.join("input.ts"), "good").unwrap();
        let manifest = json!({"name":"example","version":"1.0.0","private":true,
            "scripts":{"typecheck":script},"dependencies":{"next":"16.4.6"},
            "devDependencies":{"typescript":"5.9.3"}});
        app.write_manifest(&manifest);
        let mut packages = json!({"":manifest});
        let larger_pool = !scheduled
            && cfg!(all(target_os = "macos", target_arch = "aarch64"))
            && std::thread::available_parallelism().is_ok_and(|n| n.get() >= 10);
        for (name, version, entry, loader) in [
            ("next", "16.4.6", "dist/bin/next", NEXT),
            ("typescript", "5.9.3", "bin/tsc", TSC),
        ] {
            let folder = format!("node_modules/{name}");
            let bin = root.join(&folder).join(entry);
            fs::create_dir_all(bin.parent().unwrap()).unwrap();
            let package = json!({"name":name,"version":version});
            packages[&folder] = package.clone();
            fs::write(root.join(folder).join("package.json"), package.to_string()).unwrap();
            let marker = serde_json::to_string(&app.0.path().join("trace")).unwrap();
            let prefix = format!(
                r#"
const fs=require("node:fs"), assert=require("node:assert/strict");
const log = message => fs.appendFileSync({marker},message+"\n");
assert(!process.env.FAKE_SECRET);
const input=fs.readFileSync("input.ts","utf8");
const largerPool = {larger_pool};
"#
            );
            fs::write(&bin, prefix + loader).unwrap();
            fs::set_permissions(&bin, fs::Permissions::from_mode(0o755)).unwrap();
        }
        let lock =
            json!({"name":"example","version":"1.0.0","lockfileVersion":3,"packages":packages});
        fs::write(root.join("package-lock.json"), lock.to_string()).unwrap();
        app
    }

    fn root(&self) -> PathBuf {
        self.0.path().join("project")
    }

    fn write_manifest(&self, manifest: &Value) {
        fs::write(self.root().join("package.json"), manifest.to_string()).unwrap();
    }

    fn cli(&self, action: &str) -> Command {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_nativebuild"));
        cmd.arg(action)
            .arg(self.root())
            .env("FAKE_SECRET", "sensitive")
            .env("NATIVEBUILD_HOME", self.0.path().join("state"));
        cmd
    }

    fn token(&self) -> Option<String> {
        let out = self.cli("inspect").output().unwrap();
        if !out.status.success() {
            return None;
        }
        let info: Value = serde_json::from_slice(&out.stdout).unwrap();
        info["tasks"]["typecheck"]["approval"]
            .as_str()
            .map(str::to_owned)
    }

    fn run(&self, token: &str) -> Output {
        self.cli("run")
            .args(["typecheck", "--approve", token, "--incremental"])
            .output()
            .unwrap()
    }

    fn check(&self, expected: &str) {
        let output = self.run(&self.token().expect("missing Next.js typecheck"));
        assert_eq!(output.status.success(), expected == "passed", "{output:?}");
        let events: Vec<Value> = serde_json::Deserializer::from_slice(&output.stdout)
            .into_iter()
            .collect::<Result<_, _>>()
            .unwrap();
        assert_eq!(
            events.last().map(|event| &event["status"]),
            Some(&json!(expected)),
            "{output:?}"
        );
        for file in [".next", "next-env.d.ts", ".nativebuild.tsbuildinfo"] {
            assert!(
                !self.root().join(file).exists(),
                "{file} leaked into checkout"
            );
        }
    }

    fn trace(&self) -> String {
        fs::read_to_string(self.0.path().join("trace")).unwrap_or_default()
    }

    fn rejected(&self) {
        if let Some(token) = self.token() {
            assert!(!self.run(&token).status.success());
        }
        assert!(self.trace().is_empty());
    }
}

#[test]
fn generates_types_before_each_check_and_preserves_good_cache_after_failure() {
    for script in [BASIC, HEAP] {
        let app = App::new(script);
        app.check("passed");
        app.check("passed");
        fs::write(app.root().join("input.ts"), "tsc-error").unwrap();
        app.check("failed");
        fs::write(app.root().join("input.ts"), "good").unwrap();
        app.check("passed");
        assert_eq!(
            app.trace(),
            "next\ntsc cold\nnext\ntsc good\nnext\ntsc good\nnext\ntsc good\n"
        );
    }
}

#[test]
fn scheduled_check_keeps_node_defaults_and_stops_after_failed_typegen() {
    let app = App::with_scheduler(HEAP, true);
    app.check("passed");
    fs::write(app.root().join("input.ts"), "typegen-error").unwrap();
    app.check("failed");
    assert_eq!(app.trace(), "next\ntsc cold\nnext\n");
}

#[test]
fn failed_or_incomplete_typegen_prevents_compilation() {
    let app = App::new(BASIC);
    for failure in ["typegen-error", "missing-routes", "missing-env"] {
        fs::write(app.root().join("input.ts"), failure).unwrap();
        app.check("failed");
    }
    assert_eq!(app.trace(), "next\nnext\nnext\n");
}

#[test]
fn changed_source_or_mismatched_installed_packages_cannot_use_approval() {
    let app = App::new(BASIC);
    let token = app.token().unwrap();
    fs::write(app.root().join("input.ts"), "edited").unwrap();
    assert!(!app.run(&token).status.success());
    assert!(app.trace().is_empty());
    for name in ["next", "typescript"] {
        let app = App::new(BASIC);
        let token = app.token().unwrap();
        fs::write(
            app.root().join(format!("node_modules/{name}/package.json")),
            json!({"name":name,"version":"0.0.1"}).to_string(),
        )
        .unwrap();
        assert!(!app.run(&token).status.success());
        app.rejected();
    }
}

#[test]
fn lock_changes_affect_approval_even_for_unrelated_packages() {
    let app = App::new(BASIC);
    let path = app.root().join("package-lock.json");
    let mut lock: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    let initial = app.token().unwrap();
    lock["packages"]["node_modules/unrelated"] = json!({"version":"1"});
    fs::write(&path, lock.to_string()).unwrap();
    let current = app.token().unwrap();
    assert_ne!(initial, current);
    assert!(!app.run(&initial).status.success());

    for pointer in [
        "/packages//dependencies/next",
        "/packages//devDependencies/typescript",
        "/packages/node_modules~1next/version",
        "/packages/node_modules~1typescript/version",
    ] {
        let mut conflict = lock.clone();
        *conflict.pointer_mut(pointer).unwrap() = json!("0.0.0");
        fs::write(&path, conflict.to_string()).unwrap();
        assert!(app.token().is_none(), "{pointer}");
        assert!(!app.run(&current).status.success());
    }
    assert!(app.trace().is_empty());
}

#[test]
fn rejects_shell_extensions_and_npm_hooks() {
    for script in [
        "next typegen && tsc --noEmit && node extra.js",
        "next typegen && NODE_OPTIONS=--require=./extra.js tsc --noEmit",
    ] {
        App::new(script).rejected();
    }
    for hook in ["pretypecheck", "posttypecheck"] {
        let app = App::new(BASIC);
        let mut manifest: Value =
            serde_json::from_slice(&fs::read(app.root().join("package.json")).unwrap()).unwrap();
        manifest["scripts"][hook] = json!("node extra.js");
        app.write_manifest(&manifest);
        app.rejected();
    }
}

#[test]
fn rejects_stale_generated_types_new_entrypoints_and_manifest_drift() {
    let app = App::new(BASIC);
    fs::write(app.root().join("input.ts"), "missing-env").unwrap();
    fs::write(app.root().join("next-env.d.ts"), "stale").unwrap();
    let output = app.run(&app.token().unwrap());
    assert!(!output.status.success());
    assert_eq!(app.trace(), "next\n");
    assert_eq!(
        fs::read_to_string(app.root().join("next-env.d.ts")).unwrap(),
        "stale"
    );

    let app = App::new(BASIC);
    let token = app.token().unwrap();
    let executable = app.root().join("node_modules/next/dist/bin/next");
    fs::write(executable, "process.exit(0)").unwrap();
    assert_ne!(token, app.token().unwrap());
    assert!(!app.run(&token).status.success());
    let mut pkg: Value =
        serde_json::from_slice(&fs::read(app.root().join("package.json")).unwrap()).unwrap();
    pkg["dependencies"]["next"] = json!("17.0.0");
    app.write_manifest(&pkg);
    assert!(app.token().is_none());
}

#[test]
fn native_compiler_needs_distinct_approval_and_cache() {
    let app = App::new(HEAP);
    let tools = app.0.path().join("tools");
    let inspect = || {
        let out = app
            .cli("inspect")
            .env("NATIVEBUILD_TYPESCRIPT_ROOT", &tools)
            .output()
            .unwrap();
        assert!(out.status.success());
        serde_json::from_slice::<Value>(&out.stdout).unwrap()
    };
    assert!(inspect()["tasks"]["typecheck-fast"].is_null());
    let os = match std::env::consts::OS {
        "macos" => "darwin",
        os => os,
    };
    let arch = match std::env::consts::ARCH {
        "aarch64" => "arm64",
        "x86_64" => "x64",
        arch => arch,
    };
    let name = format!("@typescript/typescript-{os}-{arch}");
    let pkg = tools.join("node_modules").join(&name);
    fs::create_dir_all(pkg.join("lib")).unwrap();
    fs::write(
        pkg.join("package.json"),
        json!({"name":name,"version":"7.0.2"}).to_string(),
    )
    .unwrap();
    let exe = pkg.join("lib/tsc");
    fs::write(
        &exe,
        r#"#!/bin/sh
set -eu
test -s .next/types/routes.d.ts
test -z "${NODE_OPTIONS-}"
test -z "${NODE_DISABLE_COMPILE_CACHE-}"
test "$1" = "--noEmit"
test "$2" = "--incremental"
test "$3" = "--tsBuildInfoFile"
test "$4" = ".nativebuild.tsbuildinfo"
echo native > "$4"
"#,
    )
    .unwrap();
    fs::set_permissions(&exe, fs::Permissions::from_mode(0o755)).unwrap();
    let run = |token: &str| {
        app.cli("run")
            .env("NATIVEBUILD_TYPESCRIPT_ROOT", &tools)
            .args(["typecheck-fast", "--approve", token])
            .output()
            .unwrap()
    };
    let plan = inspect();
    assert!(
        !run(plan["tasks"]["typecheck"]["approval"].as_str().unwrap())
            .status
            .success()
    );
    let digest = plan["tasks"]["typecheck-fast"]["approval"]
        .as_str()
        .unwrap();
    app.check("passed");
    for restored in [false, true] {
        let result = run(digest);
        assert!(result.status.success(), "{result:?}");
        let event: Value = serde_json::from_str(
            String::from_utf8_lossy(&result.stdout)
                .lines()
                .last()
                .unwrap(),
        )
        .unwrap();
        assert_eq!(event["details"]["incremental_restored"], restored);
        assert_eq!(event["details"]["native"], true);
        assert_eq!(event["details"]["typescript"], "7.0.2");
    }
    app.check("passed");
    assert_eq!(app.trace(), "next\ntsc cold\nnext\nnext\nnext\ntsc good\n");
    fs::write(exe, "#!/bin/sh\nexit 0\n").unwrap();
    assert!(!run(digest).status.success());
}
