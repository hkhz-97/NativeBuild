use serde_json::{json, Value};
use std::fs;
use std::path::PathBuf;
use std::process::{Command, Output};
use tempfile::{tempdir, TempDir};

// Exercise the real CLI and Node with tiny, deterministic local package entry points.
const NEXT: &str = r#"
assert.equal(process.env.NODE_DISABLE_COMPILE_CACHE, undefined);
if (args[0] === 'typegen') {
    trace('typegen');
    fs.mkdirSync('.next/types', {recursive:true});
    fs.writeFileSync('.next/types/routes.d.ts', input);
    fs.writeFileSync('next-env.d.ts', input);
} else {
    assert.deepEqual(args, ['build','--turbopack']);
    const cache = '.next/cache/compiler';
    trace('build ' + (fs.existsSync(cache) ? fs.readFileSync(cache, 'utf8') : 'cold'));
    if (input.startsWith('live-')) {
        assert.equal(fs.realpathSync('.'), checkout);
        assert.equal(process.env.NODE_COMPILE_CACHE, checkout+'/.next/cache/nativebuild-node');
        for (const key of ['HOME','TMPDIR']) {
            const dir = fs.realpathSync(process.env[key]);
            assert.notEqual(dir, checkout);
            assert.notEqual(dir, fs.realpathSync('..'));
            assert.equal(fs.statSync(dir).mode & 0o077, 0);
        }
    } else {
        assert.notEqual(fs.realpathSync('.'), checkout);
        assert(!fs.existsSync('.next/BUILD_ID'));
    }
    assert(!fs.lstatSync('node_modules').isSymbolicLink());
    if (input === 'writable-compiler') {
        fs.writeFileSync('node_modules/@next/swc-darwin-arm64/ordinary-write', 'private');
    }
    for (const dir of ['cache','standalone','static']) fs.mkdirSync('.next/'+dir,{recursive:true});
    const info = '.next/cache/.tsbuildinfo';
    if (fs.existsSync('next-env.d.ts')) assert.equal(fs.readFileSync(info,'utf8'),input);
    fs.writeFileSync(info,'build-only');
    fs.writeFileSync(cache, input);
    if (input !== 'live-no-id') fs.writeFileSync('.next/BUILD_ID', input);
    fs.writeFileSync('.next/static/chunk.js', input);
    if (!['incomplete','live-no-server','live-verify-stale'].includes(input)) fs.writeFileSync('.next/standalone/server.js', input);
    if (input === 'live-edit') fs.writeFileSync('src/file.ts','changed during compile');
    if (input === 'live-home') {
        fs.mkdirSync(process.env.HOME+'/public', {recursive:true});
        fs.writeFileSync(process.env.HOME+'/public/.env.local','unreviewed');
    }
    if (input === 'live-link') fs.symlinkSync(checkout,'.next/standalone/untrusted');
    if (input.startsWith('live-')) trace('finished ' + input);
    if (input === 'broken') process.exit(1);
}
"#;

const VITEST: &str = r#"
if (input.startsWith('files-') || input.startsWith('live-files-')) {
    const live = input.startsWith('live-files-');
    const mode = input.replace(/^live-/, '');
    trace(args[0]);
    const root = fs.realpathSync('.');
    assert.equal(root === checkout, live);
    if (live) {
        assert.equal(process.env.NODE_COMPILE_CACHE, checkout+'/.next/cache/nativebuild-node');
        assert.equal(process.env.HOME, process.env.TMPDIR);
        assert.notEqual(fs.realpathSync(process.env.HOME), checkout);
        assert(!fs.existsSync(process.env.HOME+'/src/model.test.ts'));
        assert.equal(fs.readFileSync('public/icon.svg','utf8'), '<svg/>');
        assert(!fs.existsSync(process.env.HOME+'/public'));
        if (input === 'live-files-plan') {
            for (const path of ['next.config.mjs','scripts/helper.mjs','migrations/change.sql']) {
                assert(fs.existsSync(path));
                assert(!fs.existsSync(process.env.HOME+'/'+path));
            }
        }
    }
    assert(!fs.lstatSync('node_modules').isSymbolicLink());
    const unit = mode !== 'files-all';
    const names = [root+'/src/model.test.ts'];
    if (unit) names.push(root+'/src/view.spec.mjs');
    const report = (live ? fs.realpathSync(process.env.HOME) : root)+'/.nativebuild/app-files.json';
    assert.equal(args[0], 'run');
    assert.deepEqual(args.slice(1,1+names.length).sort(), names);
    assert.deepEqual(args.slice(1+names.length), [
        ...(unit ? ['--project','unit'] : []), '--maxWorkers='+(unit ? 3 : 2),
        '--reporter=default','--reporter=json','--outputFile.json='+report,
        ...(live ? ['--pool=threads', '--isolate'] : [])
    ]);
    for (const name of names) assert(fs.lstatSync(name).isFile());
    const other = root+'/src/unselected.test.ts';
    if (mode === 'files-empty') names.length = 0;
    if (mode === 'files-missing') names.pop();
    if (mode === 'files-extra') names.push(other);
    if (mode === 'files-wrong') names[1] = other;
    const failed = Number(mode === 'files-fail');
    const skipped = mode === 'files-skips' ? names.length : 0;
    const passed = names.length - failed - skipped;
    const testResults = names.reverse().map((name,i) => {
        const status = i < failed ? 'failed' : 'passed';
        return {name,status,assertionResults:[{status:skipped ? 'skipped' : status,fullName:'private file case'}]};
    });
    fs.writeFileSync(report,JSON.stringify({
        startTime:Date.now(),success:!failed,testResults,
        numTotalTests:names.length,numPassedTests:passed,numFailedTests:failed,numPendingTests:skipped,numTodoTests:0,
        numTotalTestSuites:names.length,numPassedTestSuites:names.length-failed,numFailedTestSuites:failed,numPendingTestSuites:0
    }));
    if (mode === 'files-edit') fs.writeFileSync(names[0], 'changed');
    trace(input);
    process.exit(failed ? 7 : 0);
}
const nativeImports = input === 'live-test-cache-threads-native';
const preview = nativeImports || input === 'live-test-cache-threads-preview';
assert.deepEqual(args.filter(a => a.startsWith('--experimental.viteModuleRunner')),
    nativeImports ? ['--experimental.viteModuleRunner=false'] : []);
if (preview || input === 'live-test-all' || input === 'live-test-cache-all') assert(!args.some(a => a.startsWith('--project')));
else assert(args.includes('--project=unit') || args[args.indexOf('--project')+1] === 'unit');
const previews = args.filter(a => a.startsWith('--reporter=') && !['--reporter=default','--reporter=json'].includes(a));
if (preview) {
    assert(args.includes('--reporter=default') && args.includes('--reporter=json'));
    const reporter = fs.realpathSync(process.env.HOME)+'/.nativebuild/first_failure.mjs';
    assert.deepEqual(previews, ['--reporter='+reporter]);
    assert(fs.lstatSync(reporter).isFile());
    assert(args.includes('--maxWorkers=2') || args.includes('--maxWorkers=4'));
} else {
    assert.deepEqual(previews, []);
    assert(args.includes('--maxWorkers=2') || args[args.indexOf('--maxWorkers')+1] === '2');
}
if(input==='require-threads' || input==='report-threads') {
    assert(args.includes('--pool=threads') && args.includes('--isolate'));
    assert.equal(process.env.NODE_COMPILE_CACHE,process.cwd()+'/.nativebuild/node-compile');
} else {
    if (input.startsWith('live-test-cache-threads-')) {
        assert(args.includes('--pool=threads') && args.includes('--isolate'));
        assert(!fs.existsSync(process.env.HOME+'/.nativebuild/node-compile'));
    } else assert(!args.includes('--pool=threads'));
    if (input.startsWith('live-test-cache-')) {
        assert.equal(process.env.NODE_COMPILE_CACHE, checkout+'/.next/cache/nativebuild-node');
        assert(!process.env.NODE_DISABLE_COMPILE_CACHE);
    } else if (!input.startsWith('live-verify')) assert(!process.env.NODE_COMPILE_CACHE);
}
const related = args[0] === 'related';
if (related) assert(args.includes('src/file.ts'));
else assert.equal(args[0], 'run');
trace(related ? 'related' : 'test');
if (input === 'after-failure') fs.writeFileSync('.next/cache/.tsbuildinfo','changed by test');
if (input === 'clean-next') fs.rmSync('.next',{recursive:true,force:true});
if (input.startsWith('live-test-')) assert(!fs.existsSync(process.env.HOME+'/src/file.ts'));
if (input.startsWith('live-verify') || input.startsWith('live-test')) {
    const report = fs.realpathSync(process.env.HOME)+'/.nativebuild/app-all.json';
    assert(args.includes('--outputFile.json='+report));
    assert(!report.startsWith(checkout+'/'));
}
if (input === 'fail-tests' || input === 'live-verify-abort') process.exit(1);
if (input === 'live-verify-stale') {
    fs.mkdirSync('.next/standalone',{recursive:true});
    fs.writeFileSync('.next/standalone/server.js', 'test output');
}
if (['live-verify-test-edit', 'live-test-edit', 'live-test-cache-edit'].includes(input)) fs.writeFileSync('src/file.ts','edited by test');
const flag = args.findIndex(a => a.startsWith('--outputFile'));
const path = args[flag].split('=')[1] || args[flag+1];
const reportInput = input.replace(/^live-test-cache-(?:threads-)?/, '');
if (reportInput.startsWith('report-') || input === 'live-verify-failure') {
    if (input === 'live-verify-failure') fs.writeFileSync('src/file.ts','edited by failed test');
    const failed = reportInput !== 'report-skips';
    const assertions = [
        {fullName:'skipped case',status:'skipped'},
        {fullName:'future case',status:'todo'}
    ];
    if (failed) assertions.push(...['passed','failed','failed'].map(status => ({status,fullName:'private case'})));
    fs.writeFileSync(path,JSON.stringify({
      startTime:input==='report-stale' ? 0 : Date.now(),success:!failed,
      numFailedTests:failed ? 2 : 0,numPassedTests:failed ? 1 : 0,numPendingTests:1,numTodoTests:1,
      numTotalTests:input==='report-inconsistent' ? 4 : assertions.length,
      numTotalTestSuites:2,numPassedTestSuites:failed ? 0 : 2,numFailedTestSuites:failed ? 2 : 0,numPendingTestSuites:0,
      testResults:[{name:process.cwd()+'/sample.test.ts',status:failed ? 'failed' : 'passed',assertionResults:assertions}]
    }));
    process.exit(failed && input!=='report-wrong-exit' ? 7 : 0);
}
const n = related ? 1 : 3;
fs.writeFileSync(path,JSON.stringify({
  startTime:input === 'stale-report' ? 0 : Date.now(),success:true,numFailedTests:0,numFailedTestSuites:0,
  numTotalTests:n,numPassedTests:n,numPendingTests:0,numTodoTests:0,
  numTotalTestSuites:1,numPassedTestSuites:1,numPendingTestSuites:0,
  testResults:[{name:process.cwd()+'/sample.test.ts',status:'passed',assertionResults:Array(n).fill({status:'passed',fullName:'example'})}]
}));
"#;

struct App(TempDir);

const COMPILER_BUILD: &str = "build-reuse-compiler";
const CACHED_TEST: &str = "test-in-place-compile-cache";
const LIVE_FILES: &str = "test-files-in-place-compile-cache-threads";
const CACHED_THREADS: &str = "test-in-place-compile-cache-threads";
const NATIVE_IMPORTS: &str = "test-in-place-compile-cache-threads-native-imports";
const LIVE_TESTS: [(&str, &str); 3] = [
    ("test-in-place", "live-test-unit"),
    (CACHED_TEST, "live-test-cache-unit"),
    (CACHED_THREADS, "live-test-cache-threads-unit"),
];
const FILE_ARGS: [&str; 6] = [
    "--file",
    "src/view.spec.mjs",
    "--file",
    "src/model.test.ts",
    "--workers",
    "3",
];

impl App {
    fn new() -> Self {
        Self::fixture(false)
    }

    fn file_fixture(mode: &str) -> Self {
        let app = if mode == "files-all" {
            Self::database()
        } else {
            Self::new()
        };
        fs::write(app.root().join("src/file.ts"), mode).unwrap();
        for file in ["model.test.ts", "view.spec.mjs", "unselected.test.ts"] {
            fs::write(app.root().join("src").join(file), "").unwrap();
        }
        app
    }

    fn fixture(knip: bool) -> Self {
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
        let checkout = serde_json::to_string(&root.canonicalize().unwrap()).unwrap();
        let prefix = format!(
            r#"
const fs = process.getBuiltinModule('fs'), assert = process.getBuiltinModule('assert/strict');
const checkout = {checkout};
const trace = line => fs.appendFileSync({trace},line+'\n');
const args = process.argv.slice(2), input = fs.readFileSync('src/file.ts','utf8');
assert(!process.env.FAKE_SECRET);
if (input.startsWith('live-verify') || input.startsWith('live-test')) {{
    assert.equal(fs.realpathSync('.'), checkout);
    if (input.startsWith('live-verify'))
        assert.equal(process.env.NODE_COMPILE_CACHE, checkout+'/.next/cache/nativebuild-node');
    assert.equal(process.env.HOME, process.env.TMPDIR);
    assert.notEqual(fs.realpathSync(process.env.HOME), checkout);
    assert.equal(fs.statSync(process.env.HOME).mode & 0o077, 0);
}}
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
                assert.equal(process.env.NODE_DISABLE_COMPILE_CACHE, undefined);
                if (['live-verify-one', 'live-verify-two'].includes(input))
                    assert.deepEqual(process.execArgv, []);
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
                "knip",
                "5.0.0",
                "bin/knip.js",
                r#"
                assert.deepEqual(args, []);
                assert.notEqual(fs.realpathSync('.'), checkout);
                assert.equal(fs.realpathSync('node_modules/knip/bin/knip.js'), fs.realpathSync(process.argv[1]));
                assert.equal(fs.realpathSync(process.env.HOME), fs.realpathSync('.'));
                assert.equal(fs.readFileSync('knip.json', 'utf8'), '{}');
                assert(!fs.existsSync('.env.local'));
                trace('knip');
                fs.writeFileSync('node_modules/knip/private-output', 'local');
                fs.writeFileSync('src/file.ts', 'private');
                if (input === 'fail-knip') process.exit(19);
            "#,
            ),
            (
                "eslint",
                "9.39.1",
                "bin/eslint.js",
                r#"
                assert(args.includes('--max-warnings=0'));
                if (fs.realpathSync('.') !== checkout) {
                    assert.equal(process.env.NODE_DISABLE_COMPILE_CACHE, '1');
                    assert.equal(process.getBuiltinModule('module').getCompileCacheDir?.(), undefined);
                } else if (input.startsWith('live-verify')) {
                    assert.equal(process.env.NODE_DISABLE_COMPILE_CACHE, undefined);
                }
                trace('lint');
                if (input === 'fail-lint') process.exit(1);
                if (input === 'live-verify-edit') fs.writeFileSync('src/file.ts','edited by lint');
                if (input === 'live-verify-lock') {
                    const deadline = Date.now()+10000;
                    while (!fs.existsSync(checkout+'/../release')) {
                        if (Date.now() > deadline) process.exit(1);
                        Atomics.wait(new Int32Array(new SharedArrayBuffer(4)),0,0,10);
                    }
                }
                if (input === 'old-cache') fs.mkdirSync('.nativebuild/node-compile',{recursive:true});
            "#,
            ),
        ] {
            if name == "knip" {
                if !knip {
                    continue;
                }
                manifest["scripts"]["knip"] = json!("knip");
                fs::write(root.join("knip.json"), "{}").unwrap();
            }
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

    fn install_swc(&self) -> PathBuf {
        let package = self.root().join("node_modules/@next/swc-darwin-arm64");
        fs::create_dir_all(&package).unwrap();
        fs::write(package.join("package.json"), "{}").unwrap();
        fs::write(package.join("next-swc.darwin-arm64.node"), "fixture").unwrap();
        package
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
        self.run_command(task, plan).output().unwrap()
    }

    fn run_command(&self, task: &str, plan: &Value) -> Command {
        let mut cmd = self.cli("run");
        let token = plan["tasks"][task]["approval"]
            .as_str()
            .unwrap_or_else(|| panic!("missing {task}: {plan}"));
        cmd.args([task, "--approve", token]);
        if !matches!(
            task,
            "build" | "build-reuse" | COMPILER_BUILD | "build-in-place" | "knip"
        ) {
            cmd.args(["--workers", "2"]);
        }
        if task == "test-affected" {
            cmd.args(["--changed", "src/file.ts"]);
        }
        cmd
    }

    fn traced(&self, task: &str, status: &str) -> Value {
        let out = self
            .run_command(task, &self.inspect())
            .env("NATIVEBUILD_MEASURE_SCHEDULER", "1")
            .output()
            .unwrap();
        let stderr = String::from_utf8_lossy(&out.stderr);
        let lines = |prefix: &str| {
            stderr
                .lines()
                .filter_map(|line| line.strip_prefix(prefix))
                .map(|line| serde_json::from_str::<Value>(line).unwrap())
                .collect::<Vec<_>>()
        };
        let windows = lines("nativebuild-test-window ");
        let scheduler = lines("nativebuild.scheduler.v1 ");
        let event = Self::event(out, status);
        if matches!(
            task,
            "test-in-place" | CACHED_TEST | CACHED_THREADS | NATIVE_IMPORTS
        ) {
            assert_eq!(windows.len(), 1);
            let window = &windows[0];
            assert_eq!(window.as_object().unwrap().len(), 3);
            let total = ["before_ns", "vitest_ns", "after_ns"]
                .iter()
                .map(|key| window[*key].as_u64().unwrap())
                .sum::<u64>();
            assert_eq!(scheduler.len(), 1);
            assert_eq!(scheduler[0]["total_ns"], total);
            assert!(window["vitest_ns"].as_u64().unwrap() > 0);
            if status == "passed" {
                assert_eq!(
                    window["vitest_ns"],
                    event["details"]["test_timings_ns"]["vitest"]
                );
            } else {
                assert!(event["details"].get("test_timings_ns").is_none());
            }
        } else {
            assert!(windows.is_empty());
        }
        event
    }

    fn event(out: Output, status: &str) -> Value {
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
        events[1].clone()
    }

    fn check(&self, task: &str, status: &str) -> Value {
        let event = Self::event(self.run(task, &self.inspect()), status);
        for name in [".next", ".nativebuild", "next-env.d.ts"] {
            assert!(
                !self.root().join(name).exists(),
                "{name} leaked to checkout"
            );
        }
        event
    }
}

#[test]
fn knip_is_isolated_preserves_exit_status_and_stays_out_of_verify() {
    let app = App::fixture(true);
    let source = app.root().join("src/file.ts");
    fs::write(app.root().join(".env.local"), "ignored").unwrap();
    for (input, status, code) in [("good", "passed", 0), ("fail-knip", "failed", 19)] {
        fs::write(&source, input).unwrap();
        let plan = app.inspect();
        let task = &plan["tasks"]["knip"];
        assert_eq!(task["command"], "knip@5.0.0");
        assert_eq!(task["application"], true);
        for key in ["install", "database", "benchmarkable", "watchable"] {
            assert_eq!(task[key], false);
        }
        let out = app.run("knip", &plan);
        assert_eq!(out.status.code(), Some(code), "{out:?}");
        let event = App::event(out, status);
        assert_eq!(event["exit_code"], code);
        assert_eq!(event["checks"]["knip"], status);
        assert_eq!(event["checks"]["fast"], "pending");
        assert_eq!(event["details"]["stage"], "knip");
        assert_eq!(event["details"]["completed"]["knip"] == true, code == 0);
        assert!(event["artifact"].is_null());
        assert_eq!(fs::read_to_string(&source).unwrap(), input);
        assert!(!app.root().join("node_modules/knip/private-output").exists());
    }
    fs::write(&source, "good").unwrap();
    app.check("verify", "passed");
    assert_eq!(
        app.trace(),
        "knip\nknip\nlint\ntypegen\ntsc\ntest\nbuild cold\n"
    );
}

#[test]
fn knip_requires_its_own_current_approval_and_rejects_flags() {
    let app = App::fixture(true);
    let plan = app.inspect();
    let token = |name: &str| plan["tasks"][name]["approval"].as_str().unwrap();
    for flags in [
        &["--approve", token("lint")][..],
        &["--approve", token("knip"), "--workers", "2"],
        &["--approve", token("knip"), "--changed", "src/file.ts"],
        &["--approve", token("knip"), "--incremental"],
        &["--approve", token("knip"), "--port", "3000"],
        &["--approve", token("knip"), "--in-place"],
        &[],
    ] {
        let out = app.cli("run").arg("knip").args(flags).output().unwrap();
        assert!(!out.status.success(), "{flags:?} {out:?}");
    }
    fs::write(
        app.root().join("node_modules/knip/bin/knip.js"),
        "process.exit(0)",
    )
    .unwrap();
    let changed = app.inspect();
    assert_eq!(changed["tasks"]["lint"]["approval"], token("lint"));
    assert_ne!(changed["tasks"]["knip"]["approval"], token("knip"));
    assert!(!app.run("knip", &plan).status.success());
    fs::write(app.root().join("knip.json"), "{ }").unwrap();
    assert!(!app.run("knip", &changed).status.success());
    assert!(app.trace().is_empty());
}

#[test]
fn knip_requires_a_hook_free_exact_script_and_locked_local_entry() {
    use std::os::unix::fs::symlink;

    let app = App::fixture(true);
    let manifest = app.root().join("package.json");
    let original: Value = serde_json::from_slice(&fs::read(&manifest).unwrap()).unwrap();
    let unavailable = || {
        let plan = app.inspect();
        assert!(plan["tasks"]["knip"].is_null());
        assert!(plan["tasks"]["lint"]["approval"].is_string());
    };
    for (name, script) in [
        ("knip", "knip "),
        ("knip", "knip --fix"),
        ("knip", "knip && node other.js"),
        ("knip", "node scripts/knip.js"),
        ("preknip", "node before.js"),
        ("postknip", "node after.js"),
    ] {
        let mut pkg = original.clone();
        pkg["scripts"][name] = json!(script);
        fs::write(&manifest, pkg.to_string()).unwrap();
        unavailable();
    }
    let mut pkg = original.clone();
    pkg["nativebuild"]["install"] = json!(["knip"]);
    fs::write(&manifest, pkg.to_string()).unwrap();
    unavailable();
    let mut pkg = original.clone();
    pkg["devDependencies"]["knip"] = json!("6.0.0");
    fs::write(&manifest, pkg.to_string()).unwrap();
    unavailable();
    fs::write(&manifest, original.to_string()).unwrap();
    let package = app.root().join("node_modules/knip/package.json");
    let installed = fs::read(&package).unwrap();
    fs::write(&package, r#"{"name":"knip","version":"6.0.0"}"#).unwrap();
    unavailable();
    fs::write(package, installed).unwrap();
    let entry = app.root().join("node_modules/knip/bin/knip.js");
    fs::rename(&entry, entry.with_file_name("other.js")).unwrap();
    symlink("other.js", entry).unwrap();
    unavailable();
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
fn in_place_build_requires_a_distinct_approval_and_exclusive_flags() {
    let app = App::new();
    let plan = app.inspect();
    let tasks = &plan["tasks"];
    let live = tasks["build-in-place"]["approval"].as_str().unwrap();
    for task in ["build", "build-reuse"] {
        let token = tasks[task]["approval"].as_str().unwrap();
        assert_ne!(token, live);
        let out = app
            .cli("build")
            .args(["--in-place", "--approve", token])
            .output()
            .unwrap();
        assert!(!out.status.success(), "{out:?}");
        let out = app
            .cli("run")
            .args([task, "--approve", live])
            .output()
            .unwrap();
        assert!(!out.status.success(), "{out:?}");
    }
    for flags in [&["--reuse"][..], &["linux/arm64", "layout"][..]] {
        let out = app
            .cli("build")
            .current_dir(app.0.path())
            .args(flags)
            .args(["--in-place", "--approve", live])
            .output()
            .unwrap();
        assert_eq!(out.status.code(), Some(2), "{out:?}");
    }
    assert!(app.trace().is_empty());
    assert!(!app.root().join(".next").exists());
}

#[test]
fn in_place_build_is_unavailable_for_plain_node_exports() {
    let app = App(tempdir().unwrap());
    let root = app.root();
    fs::create_dir(&root).unwrap();
    fs::write(
        root.join("package.json"),
        r#"{"scripts":{"build":"node build.mjs"}}"#,
    )
    .unwrap();
    fs::write(
        root.join("build.mjs"),
        "import fs from 'node:fs'; fs.mkdirSync('dist'); fs.writeFileSync('dist/index.html','v1');",
    )
    .unwrap();
    let plan = app.inspect();
    assert!(plan["tasks"]["build-in-place"].is_null());
    let token = plan["tasks"]["build"]["approval"].as_str().unwrap();
    let out = app
        .cli("build")
        .args(["--in-place", "--approve", token])
        .output()
        .unwrap();
    assert!(!out.status.success(), "{out:?}");
    assert!(!root.join("dist").exists());
}

#[test]
fn in_place_build_uses_checkout_cache_and_publishes_an_independent_copy() {
    let app = App::new();
    let root = app.root();
    let input = root.join("src/file.ts");
    for (value, warm) in [("live-first", false), ("live-edited", true)] {
        fs::write(&input, value).unwrap();
        let plan = app.inspect();
        let out = if warm {
            app.run("build-in-place", &plan)
        } else {
            app.cli("build")
                .env("HOME", app.0.path())
                .env("TMPDIR", app.0.path())
                .args([
                    "--in-place",
                    "--approve",
                    plan["tasks"]["build-in-place"]["approval"]
                        .as_str()
                        .unwrap(),
                ])
                .output()
                .unwrap()
        };
        let event = App::event(out, "passed");
        assert_eq!(event["checks"]["build"], "passed");
        assert_eq!(event["details"]["in_place"], true);
        assert_eq!(event["details"]["workspace_cache_present"], warm);
        let name = format!("builds/{}", event["run_id"]);
        assert_eq!(event["artifact"], name);
        let artifact = app.0.path().join("state").join(name);
        assert_eq!(
            fs::read_to_string(root.join(".next/cache/compiler")).unwrap(),
            value
        );
        let server = root.join(".next/standalone/server.js");
        assert_eq!(fs::read_to_string(&server).unwrap(), value);
        fs::write(server, "edited after publication").unwrap();
        for path in ["server.js", ".next/BUILD_ID", ".next/static/chunk.js"] {
            assert_eq!(fs::read_to_string(artifact.join(path)).unwrap(), value);
        }
        assert!(artifact.join("public/icon.svg").is_file());
        assert!(!artifact.join(".next/cache").exists());
    }
    fs::write(&input, "isolated").unwrap();
    App::event(app.run("build", &app.inspect()), "passed");
    assert_eq!(
        fs::read_to_string(root.join(".next/cache/compiler")).unwrap(),
        "live-edited"
    );
    assert_eq!(
        app.trace(),
        "build cold\nfinished live-first\nbuild live-first\nfinished live-edited\nbuild cold\n"
    );
}

#[cfg(all(target_os = "macos", target_arch = "aarch64"))]
#[test]
fn private_swc_requires_reuse_approval_and_a_published_success() {
    let app = App::new();
    let old = app.inspect();
    let package = app.install_swc();
    let new = app.inspect();
    for task in [
        "build",
        "build-in-place",
        "test",
        "typecheck",
        "lint",
        "verify",
    ] {
        assert_eq!(
            old["tasks"][task]["approval"],
            new["tasks"][task]["approval"]
        );
    }
    assert_ne!(
        old["tasks"]["build-reuse"]["approval"],
        new["tasks"]["build-reuse"]["approval"]
    );
    assert!(new["tasks"]["build-reuse"]["command"]
        .as_str()
        .unwrap()
        .contains("read-only SWC"));
    assert!(!app.run("build-reuse", &old).status.success());

    let input = app.root().join("src/file.ts");
    fs::write(&input, "writable-compiler").unwrap();
    let ordinary = app.check("build", "passed");
    assert!(ordinary["details"]["swc_restored"].is_null());
    assert!(!package.join("ordinary-write").exists());
    for (value, status, warm) in [
        ("incomplete", "failed", false),
        ("fresh", "passed", false),
        ("edit", "passed", true),
        ("broken", "failed", true),
        ("after failure", "passed", false),
    ] {
        fs::write(&input, value).unwrap();
        let event = app.check("build-reuse", status);
        assert_eq!(event["details"]["swc_restored"], warm, "{event}");
        if status == "passed" {
            let hit = app.check("build-reuse", "passed");
            assert_eq!(hit["checks"]["build"], "cached");
            assert!(hit["details"]["swc_restored"].is_null());
        } else {
            assert!(event["artifact"].is_null());
            if value == "broken" {
                assert_eq!(event["exit_code"], 1);
            }
        }
    }
}

#[test]
fn compiler_reuse_needs_an_eligible_install_and_excludes_other_build_modes() {
    let app = App::new();
    let plan = app.inspect();
    assert!(plan["tasks"][COMPILER_BUILD].is_null());
    let ordinary = plan["tasks"]["build"]["approval"].as_str().unwrap();
    for flags in [
        &["--reuse"][..],
        &["--in-place"],
        &["linux/arm64", "layout"],
    ] {
        let out = app
            .cli("build")
            .current_dir(app.0.path())
            .args(flags)
            .args(["--reuse-compiler", "--approve", ordinary])
            .output()
            .unwrap();
        assert_eq!(out.status.code(), Some(2), "{out:?}");
    }
    let package = app.install_swc();
    #[cfg(not(all(target_os = "macos", target_arch = "aarch64")))]
    assert!(app.inspect()["tasks"][COMPILER_BUILD].is_null());
    fs::remove_file(package.join("package.json")).unwrap();
    assert!(app.inspect()["tasks"][COMPILER_BUILD].is_null());
    assert!(!app
        .cli("build")
        .args(["--reuse-compiler", "--approve", ordinary])
        .output()
        .unwrap()
        .status
        .success());
    assert!(app.trace().is_empty());
}

#[cfg(all(target_os = "macos", target_arch = "aarch64"))]
#[test]
fn compiler_reuse_requires_separate_approval_and_rechecks_tool_and_source() {
    let app = App::new();
    let package = app.install_swc();
    let plan = app.inspect();
    let token = plan["tasks"][COMPILER_BUILD]["approval"].as_str().unwrap();
    assert!(plan["tasks"][COMPILER_BUILD]["command"]
        .as_str()
        .unwrap()
        .contains("read-only SWC"));
    for other in ["build", "build-reuse", "build-in-place"] {
        let wrong = plan["tasks"][other]["approval"].as_str().unwrap();
        assert_ne!(token, wrong);
        for (task, approval) in [(other, token), (COMPILER_BUILD, wrong)] {
            let out = app
                .cli("run")
                .args([task, "--approve", approval])
                .output()
                .unwrap();
            assert!(!out.status.success(), "{out:?}");
        }
    }
    fs::write(package.join("next-swc.darwin-arm64.node"), "new compiler").unwrap();
    let updated = app.inspect();
    assert_ne!(updated["tasks"][COMPILER_BUILD]["approval"], token);
    assert!(!app.run(COMPILER_BUILD, &plan).status.success());
    fs::write(app.root().join("src/file.ts"), "edited").unwrap();
    assert!(!app.run(COMPILER_BUILD, &updated).status.success());
    assert!(app.trace().is_empty());
}

#[cfg(all(target_os = "macos", target_arch = "aarch64"))]
#[test]
fn compiler_reuse_always_executes_and_publishes_separately() {
    let app = App::new();
    app.install_swc();
    let plan = app.inspect();
    let token = plan["tasks"][COMPILER_BUILD]["approval"].as_str().unwrap();
    let compile = |warm| {
        let out = app
            .cli("build")
            .args(["--reuse-compiler", "--approve", token])
            .output()
            .unwrap();
        let event = App::event(out, "passed");
        assert_eq!(event["task"], COMPILER_BUILD);
        assert_eq!(event["checks"]["build"], "passed");
        assert_eq!(event["details"]["swc_restored"], warm);
        assert_eq!(event["details"]["completed"]["build"], true);
        for key in [
            "lookup_ms",
            "reuse_key",
            "reused_from_run_id",
            "modules_digest",
            "artifact_digest",
        ] {
            assert!(event["details"].get(key).is_none(), "{event}");
        }
        let name = format!("builds/{}", event["run_id"]);
        assert_eq!(event["artifact"], name);
        let artifact = app.0.path().join("state").join(&name);
        for file in ["server.js", ".next/BUILD_ID", ".next/static/chunk.js"] {
            assert_eq!(fs::read_to_string(artifact.join(file)).unwrap(), "good");
        }
        assert!(artifact.join("public/icon.svg").is_file());
        assert!(!app.root().join(".next").exists());
        name
    };
    let first = compile(false);
    let second = compile(true);
    assert_ne!(first, second);
    let reusable = app.check("build-reuse", "passed");
    assert_eq!(reusable["checks"]["build"], "passed");
    let fresh = compile(true);
    assert_ne!(reusable["artifact"], fresh);
    let hit = app.check("build-reuse", "passed");
    assert_eq!(hit["checks"]["build"], "cached");
    assert_eq!(hit["artifact"], reusable["artifact"]);
    assert_eq!(
        app.trace(),
        "build cold\nbuild good\nbuild good\nbuild good\n"
    );
}

#[cfg(all(target_os = "macos", target_arch = "aarch64"))]
#[test]
fn compiler_reuse_collision_preserves_the_occupied_workspace_and_lease() {
    let app = App::new();
    let package = app.install_swc();
    let tmp = app.0.path().join("snapshots");
    fs::create_dir(&tmp).unwrap();
    let plan = app.inspect();
    let id = plan["project"].as_str().unwrap();
    let occupied = tmp.join(format!(".nativebuild-snapshot-{id:.12}"));
    let build = |plan: &Value| {
        let token = plan["tasks"][COMPILER_BUILD]["approval"].as_str().unwrap();
        let out = app
            .cli("build")
            .env("TMPDIR", &tmp)
            .args(["--reuse-compiler", "--approve", token])
            .output()
            .unwrap();
        let event = App::event(out, "passed");
        assert_eq!(event["checks"]["build"], "passed");
        assert_eq!(event["artifact"], format!("builds/{}", event["run_id"]));
        event
    };
    assert_eq!(build(&plan)["details"]["swc_restored"], false);
    fs::create_dir(&occupied).unwrap();
    let sentinel = occupied.join("other-build");
    fs::write(&sentinel, "untouched").unwrap();
    let source = app.root().join("src/file.ts");
    fs::write(&source, "writable-compiler").unwrap();
    let fallback = build(&app.inspect());
    assert!(fallback["details"]["swc_restored"].is_null());
    let export = app
        .0
        .path()
        .join("state")
        .join(fallback["artifact"].as_str().unwrap());
    assert_eq!(
        fs::read_to_string(export.join("server.js")).unwrap(),
        "writable-compiler"
    );
    assert!(!package.join("ordinary-write").exists());
    assert_eq!(fs::read_to_string(&sentinel).unwrap(), "untouched");
    fs::remove_file(sentinel).unwrap();
    fs::remove_dir(occupied).unwrap();
    assert_eq!(fs::read_dir(&tmp).unwrap().count(), 0);

    fs::write(source, "good").unwrap();
    assert_eq!(build(&plan)["details"]["swc_restored"], true);
}

#[cfg(all(target_os = "macos", target_arch = "aarch64"))]
#[test]
fn compiler_reuse_discards_failed_or_unpublished_packages() {
    let app = App::new();
    let package = app.install_swc();
    for (input, status, warm) in [
        ("good", "passed", false),
        ("writable-compiler", "failed", true),
        ("incomplete", "failed", false),
        ("edited", "passed", false),
    ] {
        fs::write(app.root().join("src/file.ts"), input).unwrap();
        let event = app.check(COMPILER_BUILD, status);
        assert_eq!(event["checks"]["build"], status);
        assert_eq!(event["details"]["swc_restored"], warm, "{event}");
        assert_eq!(event["artifact"].is_string(), status == "passed");
        assert!(!package.join("ordinary-write").exists());
    }
}

#[test]
fn in_place_build_rejects_stale_or_invalid_output_and_mid_build_edits() {
    for input in [
        "live-no-id",
        "live-no-server",
        "live-link",
        "live-edit",
        "live-home",
    ] {
        let app = App::new();
        let next = app.root().join(".next");
        fs::create_dir_all(next.join("standalone")).unwrap();
        fs::write(next.join("standalone/server.js"), "old server").unwrap();
        fs::write(next.join("BUILD_ID"), "old id").unwrap();
        fs::write(app.root().join("src/file.ts"), input).unwrap();
        let event = App::event(app.run("build-in-place", &app.inspect()), "failed");
        assert!(
            app.trace().ends_with(&format!("finished {input}\n")),
            "{input}"
        );
        assert_ne!(event["checks"]["build"], "passed");
        assert!(event["artifact"].is_null());
        let target = app
            .0
            .path()
            .join(format!("state/builds/{}", event["run_id"]));
        assert!(!target.exists(), "{input}");
    }
}

#[test]
fn verification_rechecks_locked_app_tools_after_inspection() {
    let app = App::new();
    let plan = app.inspect();
    let path = app.root().join("package-lock.json");
    let mut lock: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    lock["packages"]["node_modules/vitest"]["version"] = json!("0.0.0");
    fs::write(path, lock.to_string()).unwrap();

    assert!(!app.run("verify-in-place", &plan).status.success());
    assert!(!app.run("test-in-place", &plan).status.success());
    assert!(!app.run(CACHED_TEST, &plan).status.success());
    assert!(!app.run(CACHED_THREADS, &plan).status.success());
    assert!(app.trace().is_empty());
    let changed = app.inspect();
    assert!(changed["tasks"][CACHED_TEST].is_null());
    assert!(changed["tasks"]["test-in-place"].is_null());
    assert!(changed["tasks"]["test"].is_null());
    assert!(changed["tasks"]["verify-in-place"].is_null());
    assert!(changed["tasks"]["build"]["approval"].is_string());
    assert!(changed["tasks"]["typecheck"]["approval"].is_string());
}

#[test]
fn in_place_tests_require_their_own_approval_and_unambiguous_scope() {
    let app = App::new();
    let plan = app.inspect();
    let tasks = &plan["tasks"];
    let live = tasks["test-in-place"]["approval"].as_str().unwrap();
    assert_eq!(tasks["test-in-place"]["in_place"], true);
    assert_eq!(tasks["test-in-place"]["database"], false);
    assert!(tasks["test-in-place"].get("node_compile_cache").is_none());
    for other in ["test", "test-threads", "verify-in-place"] {
        let wrong = tasks[other]["approval"].as_str().unwrap();
        assert_ne!(live, wrong);
        let out = app
            .cli("test")
            .args(["--in-place", "--approve", wrong])
            .output()
            .unwrap();
        assert!(!out.status.success());
        assert!(out.stdout.is_empty());
    }
    for flags in [
        &["--threads"][..],
        &["--integration"],
        &["--affected", "src/file.ts"],
        &["--file", "src/sample.test.ts"],
    ] {
        let out = app
            .cli("test")
            .args(["--in-place", "--approve", live])
            .args(flags)
            .output()
            .unwrap();
        assert!(!out.status.success(), "{flags:?}");
        assert!(out.stdout.is_empty());
    }
    let database = App::database().inspect();
    assert!(database["tasks"]["test-in-place"].is_null());
    assert!(database["tasks"][CACHED_TEST].is_null());
    let file = app.root().join("package.json");
    let original: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
    for hook in [
        "pretest",
        "posttest",
        "test-in-place",
        "pretest-in-place",
        "posttest-in-place",
        "db:migrate",
    ] {
        let mut pkg = original.clone();
        pkg["scripts"][hook] = json!("node hook.js");
        fs::write(&file, pkg.to_string()).unwrap();
        let blocked = app.inspect();
        for name in ["test-in-place", CACHED_TEST, CACHED_THREADS] {
            assert!(blocked["tasks"][name].is_null(), "{hook} {name}");
            assert!(!app.run(name, &plan).status.success());
        }
    }
    let mut pkg = original;
    pkg["nativebuild"] = json!({"sqlite":"web.mjs"});
    fs::write(app.root().join("web.mjs"), "").unwrap();
    fs::write(&file, pkg.to_string()).unwrap();
    let sqlite = app.inspect();
    assert!(sqlite["tasks"]["test-in-place"].is_null());
    assert!(sqlite["tasks"][CACHED_TEST].is_null());
    assert!(app.trace().is_empty());
}

#[test]
fn in_place_tests_run_only_the_declared_suite_and_keep_reports_private() {
    for scope in ["unit", "all"] {
        let app = App::new();
        let root = app.root();
        fs::write(root.join("src/file.ts"), format!("live-test-{scope}")).unwrap();
        if scope == "all" {
            let path = root.join("package.json");
            let mut pkg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
            pkg["scripts"]["test"] = json!("vitest run");
            fs::write(path, pkg.to_string()).unwrap();
        }
        let plan = app.inspect();
        let task = &plan["tasks"]["test-in-place"];
        let token = task["approval"].as_str().unwrap();
        let out = if scope == "unit" {
            app.run("test-in-place", &plan)
        } else {
            app.cli("test")
                .args(["--in-place", "--approve", token, "--workers", "2"])
                .output()
                .unwrap()
        };
        let event = App::event(out, "passed");
        assert_eq!(event["task"], "test-in-place");
        assert!(event["details"].get("node_compile_cache").is_none());
        assert_eq!(event["source_hash"], task["source_hash"]);
        assert_eq!(event["details"]["in_place"], true);
        assert_eq!(event["details"]["selection"], scope);
        assert_eq!(event["details"]["workers"], 2);
        assert_eq!(event["details"]["tests"]["passed"], 3);
        assert_eq!(event["checks"]["test"], "passed");
        assert_eq!(event["checks"]["full"], "pending");
        assert_eq!(event["checks"]["database"], "pending");
        assert!(event["artifact"].is_null());
        assert_eq!(app.trace(), "test\n");
        assert!(!app.0.path().join("state/builds").exists());
        for path in [".nativebuild", ".next", "next-env.d.ts"] {
            assert!(!root.join(path).exists(), "{path}");
        }
        assert_eq!(app.inspect()["tasks"]["test-in-place"]["approval"], token);
    }
}

#[test]
fn in_place_tests_reject_edits_and_retain_failing_and_skipped_assertions() {
    let app = App::new();
    let source = app.root().join("src/file.ts");
    fs::write(&source, "live-test-edit").unwrap();
    let edited = app.check("test-in-place", "failed");
    assert_eq!(fs::read_to_string(&source).unwrap(), "edited by test");
    assert_eq!(edited["checks"]["test"], "failed");
    assert!(edited["artifact"].is_null());

    fs::write(&source, "report-failed").unwrap();
    let out = app.run("test-in-place", &app.inspect());
    assert_eq!(out.status.code(), Some(7));
    let event = App::event(out, "failed");
    let tests = &event["details"]["tests"];
    assert_eq!(tests["failed"], 2);
    assert_eq!(tests["passed"], 1);
    assert_eq!(tests["skipped"], 1);
    assert_eq!(tests["todo"], 1);
    assert!(event["artifact"].is_null());
    assert!(!event.to_string().contains("private case"));

    fs::write(&source, "report-skips").unwrap();
    let skipped = app.check("test-in-place", "failed");
    assert_eq!(skipped["details"]["tests"]["passed"], 0);
    assert_eq!(skipped["details"]["tests"]["skipped"], 1);
    assert_eq!(skipped["details"]["tests"]["todo"], 1);
    assert_eq!(app.trace(), "test\ntest\ntest\n");
}

#[test]
fn live_test_preparation_rejects_an_edited_manifest_with_the_same_size_and_mtime() {
    let app = App::new();
    let file = app.root().join("package.json");
    let mut pkg: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
    pkg["description"] = json!("before");
    fs::write(&file, pkg.to_string()).unwrap();
    let approved = app.inspect();
    let modified = fs::metadata(&file).unwrap().modified().unwrap();

    pkg["description"] = json!("edited");
    fs::write(&file, pkg.to_string()).unwrap();
    fs::File::open(&file)
        .unwrap()
        .set_modified(modified)
        .unwrap();
    for task in ["test-in-place", CACHED_TEST, CACHED_THREADS] {
        let out = app.run(task, &approved);
        assert!(!out.status.success());
        assert!(out.stdout.is_empty());
        assert!(String::from_utf8_lossy(&out.stderr).contains("Approval does not match"));
    }
    assert!(app.trace().is_empty());
}

#[test]
fn test_compile_cache_is_separately_approved_and_cannot_override_project_hooks() {
    let app = App::new();
    let plan = app.inspect();
    let tasks = &plan["tasks"];
    let live = tasks["test-in-place"]["approval"].as_str().unwrap();
    let task = &tasks[CACHED_TEST];
    let cached = task["approval"].as_str().unwrap();
    let threaded = tasks[CACHED_THREADS]["approval"].as_str().unwrap();
    assert_ne!(threaded, cached);
    assert_ne!(threaded, tasks["test-threads"]["approval"]);
    assert_ne!(cached, live);
    assert_eq!(task["in_place"], true);
    assert_eq!(task["node_compile_cache"], true);
    assert_eq!(task["database"], false);
    assert!(task["command"]
        .as_str()
        .unwrap()
        .contains(".next/cache/nativebuild-node"));
    for flags in [
        &["--compile-cache", "--approve", cached][..],
        &["--in-place", "--approve", cached],
        &["--in-place", "--compile-cache", "--approve", live],
        &["--in-place", "--compile-cache", "--approve", threaded],
        &["--in-place", "--threads", "--approve", threaded],
        &["--compile-cache", "--threads", "--approve", threaded],
        &[
            "--in-place",
            "--compile-cache",
            "--threads",
            "--approve",
            cached,
        ],
    ] {
        let out = app.cli("test").args(flags).output().unwrap();
        assert!(!out.status.success(), "{flags:?}");
        assert!(out.stdout.is_empty());
    }
    assert!(!app.0.path().join("state/timeline.sqlite3").exists());
    let file = app.root().join("package.json");
    let mut pkg: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
    for prefix in ["", "pre", "post"] {
        let hook = format!("{prefix}{CACHED_TEST}");
        pkg["scripts"][&hook] = json!("node hook.js");
        fs::write(&file, pkg.to_string()).unwrap();
        let blocked = app.inspect();
        assert!(blocked["tasks"][CACHED_TEST].is_null(), "{hook}");
        assert!(blocked["tasks"][CACHED_THREADS].is_null(), "{hook}");
        assert!(blocked["tasks"]["test-in-place"]["approval"].is_string());
        assert!(!app.run(CACHED_TEST, &plan).status.success());
        pkg["scripts"].as_object_mut().unwrap().remove(&hook);

        let hook = format!("{prefix}{CACHED_THREADS}");
        pkg["scripts"][&hook] = json!("node hook.js");
        fs::write(&file, pkg.to_string()).unwrap();
        let blocked = app.inspect();
        assert!(blocked["tasks"][CACHED_THREADS].is_null(), "{hook}");
        assert!(blocked["tasks"][CACHED_TEST]["approval"].is_string());
        assert!(!app.run(CACHED_THREADS, &plan).status.success());
        pkg["scripts"].as_object_mut().unwrap().remove(&hook);
    }
    assert!(app.trace().is_empty());
}

#[test]
fn test_compile_cache_runs_every_time_and_preserves_reports_and_scope() {
    for scope in ["unit", "all"] {
        let app = App::new();
        let root = app.root();
        if scope == "all" {
            let file = root.join("package.json");
            let mut pkg: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
            pkg["scripts"]["test"] = json!("vitest run");
            fs::write(file, pkg.to_string()).unwrap();
        }
        fs::write(root.join("src/file.ts"), format!("live-test-cache-{scope}")).unwrap();
        let plan = app.inspect();
        let task = &plan["tasks"][CACHED_TEST];
        let token = task["approval"].as_str().unwrap();
        let first = app
            .cli("test")
            .args([
                "--in-place",
                "--compile-cache",
                "--workers",
                "2",
                "--approve",
                token,
            ])
            .output()
            .unwrap();
        let first = App::event(first, "passed");
        assert_eq!(app.inspect()["tasks"][CACHED_TEST]["approval"], token);
        let second = App::event(app.run(CACHED_TEST, &plan), "passed");
        assert_ne!(first["run_id"], second["run_id"]);
        assert_eq!(first["details"]["tests"], second["details"]["tests"]);
        for event in [first, second] {
            let details = &event["details"];
            assert_eq!(event["task"], CACHED_TEST);
            assert_eq!(event["source_hash"], task["source_hash"]);
            assert_eq!(details["in_place"], true);
            assert_eq!(details["node_compile_cache"], true);
            assert_eq!(details["selection"], scope);
            assert_eq!(details["workers"], 2);
            assert_eq!(details["tests"]["passed"], 3);
            assert!(details["reused_from_run_id"].is_null());
            assert_eq!(event["checks"]["test"], "passed");
            assert_eq!(event["checks"]["full"], "pending");
            assert_eq!(event["checks"]["database"], "pending");
            assert!(event["artifact"].is_null());
        }
        assert_eq!(app.trace(), "test\ntest\n");
        assert!(!app.0.path().join("state/builds").exists());
        assert!(!root.join(".nativebuild").exists());
    }
}

#[test]
fn test_compile_cache_never_masks_failed_tests_or_source_changes() {
    let app = App::new();
    let source = app.root().join("src/file.ts");
    for scenario in ["report-failed", "report-skips"] {
        fs::write(&source, scenario).unwrap();
        let reference = App::event(app.run("test-in-place", &app.inspect()), "failed");
        fs::write(&source, format!("live-test-cache-{scenario}")).unwrap();
        let event = app.traced(CACHED_TEST, "failed");
        assert!(event["details"].get("test_timings_ns").is_none());
        assert_eq!(event["exit_code"], reference["exit_code"]);
        assert_eq!(event["details"]["tests"], reference["details"]["tests"]);
        assert_eq!(event["checks"]["test"], "failed");
        assert!(event["artifact"].is_null());
    }
    fs::write(&source, "live-test-cache-edit").unwrap();
    let edited = App::event(app.run(CACHED_TEST, &app.inspect()), "failed");
    assert_eq!(fs::read_to_string(source).unwrap(), "edited by test");
    assert_eq!(edited["checks"]["test"], "failed");
    assert!(edited["artifact"].is_null());
    assert_eq!(app.trace(), "test\ntest\ntest\ntest\ntest\n");
}

#[test]
fn cached_threads_use_the_checkout_cache_and_record_test_failures() {
    let app = App::new();
    let source = app.root().join("src/file.ts");
    fs::write(&source, "live-test-cache-threads-report-failed").unwrap();
    let plan = app.inspect();
    let task = &plan["tasks"][CACHED_THREADS];
    assert!(task.get("native_imports").is_none());
    assert_eq!(task["in_place"], true);
    assert_eq!(task["node_compile_cache"], true);
    assert_eq!(task["pool"], "threads");
    let out = app
        .cli("test")
        .args([
            "--in-place",
            "--compile-cache",
            "--threads",
            "--workers",
            "2",
            "--approve",
            task["approval"].as_str().unwrap(),
        ])
        .output()
        .unwrap();
    assert_eq!(out.status.code(), Some(7));
    let event = App::event(out, "failed");
    assert_eq!(event["task"], CACHED_THREADS);
    assert!(event["details"].get("native_imports").is_none());
    assert_eq!(event["checks"]["test"], "failed");
    assert_eq!(event["checks"]["full"], "pending");
    assert_eq!(event["checks"]["database"], "pending");
    let details = &event["details"];
    assert_eq!(details["in_place"], true);
    assert_eq!(details["node_compile_cache"], true);
    assert_eq!(details["pool"], "threads");
    assert_eq!(details["tests"]["failed"], 2);
    assert_eq!(details["tests"]["skipped"], 1);
    assert_eq!(details["tests"]["todo"], 1);
    let history = app.cli("history").output().unwrap();
    assert!(history.status.success());
    assert_eq!(
        serde_json::from_slice::<Value>(&history.stdout).unwrap()[0],
        event
    );
    assert_eq!(app.trace(), "test\n");
}

fn inline_test_command(app: &App, task: &str) -> Command {
    let mut cmd = app.cli("test");
    if task == LIVE_FILES {
        cmd.args([
            "--in-place",
            "--compile-cache",
            "--threads",
            "--approve",
            "-",
        ])
        .args(FILE_ARGS);
        return cmd;
    }
    let workers = if task == NATIVE_IMPORTS { "4" } else { "2" };
    cmd.args(["--in-place", "--workers", workers, "--approve", "-"]);
    if matches!(task, CACHED_TEST | CACHED_THREADS | NATIVE_IMPORTS) {
        cmd.arg("--compile-cache");
    }
    if matches!(task, CACHED_THREADS | NATIVE_IMPORTS) {
        cmd.arg("--threads");
    }
    if task == NATIVE_IMPORTS {
        cmd.arg("--native-imports");
    }
    cmd
}

fn review_test(app: &App, task: &str, reply: impl FnOnce(&Value) -> String) -> Output {
    use std::{
        io::{BufRead, BufReader, Write},
        process::Stdio,
        sync::mpsc,
        time::Duration,
    };
    let expected = app.inspect();
    let mut child = inline_test_command(app, task)
        .env("NATIVEBUILD_MEASURE_SCHEDULER", "0")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    // Bound the wait in case the CLI starts waiting for stdin before flushing.
    let mut stdout = child.stdout.take().unwrap();
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let mut line = String::new();
        BufReader::new(&mut stdout).read_line(&mut line).unwrap();
        let _ = tx.send((stdout, line));
    });
    let Ok((stdout, line)) = rx.recv_timeout(Duration::from_secs(8)) else {
        let _ = child.kill();
        child.wait().unwrap();
        panic!("Timed out waiting for the test plan");
    };
    child.stdout = Some(stdout);
    assert_eq!(line, format!("{expected}\n"));
    assert!(child.try_wait().unwrap().is_none());
    assert!(app.trace().is_empty());
    assert!(!app.root().join(".next").exists());
    let input = reply(&expected);
    child
        .stdin
        .take()
        .unwrap()
        .write_all(input.as_bytes())
        .unwrap();
    child.wait_with_output().unwrap()
}

#[test]
fn traced_live_tests_measure_checkout_and_vitest_separately() {
    for (task, input) in LIVE_TESTS {
        let app = App::new();
        fs::write(app.root().join("src/file.ts"), input).unwrap();
        let event = app.traced(task, "passed");
        let details = &event["details"];
        assert!(details.get("vitest_timings_ns").is_none());
        let clocks = details["test_timings_ns"].as_object().unwrap();
        assert_eq!(clocks.len(), 7);
        for step in ["open", "inputs"] {
            assert!(clocks[step].is_u64(), "{task} {step}: {clocks:?}");
        }
        let mut measured = 0;
        for step in ["before", "vitest", "after", "recheck", "report"] {
            measured += clocks[step].as_u64().unwrap();
        }
        let total_ms = details["durations_ms"]["test"].as_u64().unwrap();
        assert!(clocks["vitest"].as_u64().unwrap() > 0);
        assert!(measured < (total_ms + 1) * 1_000_000);
    }
}

#[test]
fn inline_tests_wait_for_the_displayed_grant_before_admission() {
    for (task, input) in LIVE_TESTS {
        let app = App::new();
        fs::write(app.root().join("src/file.ts"), input).unwrap();
        let home = app.0.path().join("state");
        fs::create_dir(&home).unwrap();
        fs::write(
            home.join("config.json"),
            r#"{"scheduler":{"enabled":true}}"#,
        )
        .unwrap();
        let output = review_test(&app, task, |report| {
            assert_eq!(fs::read_dir(&home).unwrap().count(), 1);
            format!("{}\n", report["tasks"][task]["approval"].as_str().unwrap())
        });
        assert!(!String::from_utf8_lossy(&output.stderr).contains("nativebuild-test-window "));
        let event = App::event(output, "passed");
        assert_eq!(event["task"], task);
        assert!(event["details"].get("test_timings_ns").is_none());
        assert_eq!(event["details"]["effective_workers"], 2);
        assert_eq!(event["details"]["tests"]["passed"], 3);
        assert_eq!(event["checks"]["test"], "passed");
        assert_eq!(app.trace(), "test\n");
    }
}

#[test]
fn first_failure_preview_keeps_the_standard_module_runner_for_cached_threads() {
    let app = App::new();
    let path = app.root().join("package.json");
    let mut pkg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    pkg["scripts"]["test"] = json!("vitest run");
    fs::write(path, pkg.to_string()).unwrap();
    fs::write(
        app.root().join("src/file.ts"),
        "live-test-cache-threads-preview",
    )
    .unwrap();
    let plan = app.inspect();
    for (name, task) in plan["tasks"].as_object().unwrap() {
        assert_eq!(
            task["command"]
                .as_str()
                .unwrap()
                .contains("first-failure preview on stderr"),
            matches!(name.as_str(), CACHED_THREADS | NATIVE_IMPORTS),
            "{name}"
        );
    }
    let event = App::event(app.run(CACHED_THREADS, &plan), "passed");
    let details = &event["details"];
    assert_eq!(details["selection"], "all");
    assert_eq!(details["tests"]["passed"], 3);
    assert!(details.get("native_imports").is_none());
    assert_eq!(app.trace(), "test\n");
}

#[test]
fn native_imports_require_a_distinct_grant_and_run_the_full_threaded_suite() {
    let app = App::new();
    let path = app.root().join("package.json");
    let mut pkg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    pkg["scripts"]["test"] = json!("vitest run");
    fs::write(path, pkg.to_string()).unwrap();
    fs::write(
        app.root().join("src/file.ts"),
        "live-test-cache-threads-native",
    )
    .unwrap();
    let plan = app.inspect();
    let task = &plan["tasks"][NATIVE_IMPORTS];
    let threaded = &plan["tasks"][CACHED_THREADS];
    let token = task["approval"].as_str().unwrap();
    let old = threaded["approval"].as_str().unwrap();
    assert_ne!(token, old);
    assert_eq!(task["source_hash"], threaded["source_hash"]);
    assert!(threaded.get("native_imports").is_none());
    assert_eq!(task["native_imports"], true);
    assert_eq!(task["pool"], "threads");
    assert!(task["command"]
        .as_str()
        .unwrap()
        .contains("--experimental.viteModuleRunner=false"));
    assert!(task["command"]
        .as_str()
        .unwrap()
        .contains("first-failure preview on stderr"));
    assert!(threaded["command"]
        .as_str()
        .unwrap()
        .contains("first-failure preview on stderr"));
    let flags = [
        "--in-place",
        "--compile-cache",
        "--threads",
        "--native-imports",
    ];
    for omit in flags {
        let out = app
            .cli("test")
            .args(flags.into_iter().filter(|flag| *flag != omit))
            .args(["--approve", token])
            .output()
            .unwrap();
        assert!(!out.status.success() && out.stdout.is_empty(), "{out:?}");
    }
    let wrong = app
        .cli("test")
        .args(flags)
        .args(["--approve", old])
        .output()
        .unwrap();
    assert!(!wrong.status.success() && wrong.stdout.is_empty());
    assert!(app.trace().is_empty());
    assert!(!app.0.path().join("state/timeline.sqlite3").exists());
    let inline = review_test(&app, NATIVE_IMPORTS, |shown| {
        assert_eq!(shown["tasks"][NATIVE_IMPORTS]["approval"], token);
        format!("{token}\n")
    });
    let explicit = app
        .cli("test")
        .args(flags)
        .args(["--approve", token])
        .output()
        .unwrap();
    for (out, workers) in [
        (inline, 4),
        (explicit, 2),
        (app.run(NATIVE_IMPORTS, &plan), 2),
    ] {
        let event = App::event(out, "passed");
        assert_eq!(event["task"], NATIVE_IMPORTS);
        assert_eq!(event["source_hash"], task["source_hash"]);
        let details = &event["details"];
        assert_eq!(details["native_imports"], true);
        assert_eq!(details["pool"], "threads");
        assert_eq!(details["in_place"], true);
        assert_eq!(details["node_compile_cache"], true);
        assert_eq!(details["workers"], workers);
        assert_eq!(details["selection"], "all");
        assert_eq!(details["tests"]["passed"], 3);
        assert_eq!(event["checks"]["full"], "pending");
    }
    assert_eq!(app.trace(), "test\ntest\ntest\n");
}

#[test]
fn only_plain_preflight_disables_vitest_results() {
    let app = App::new();
    let path = app.root().join("package.json");
    let mut pkg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    for (script, skip) in [
        ("vitest run --project unit", false),
        ("vitest run ", false),
        ("vitest run", true),
    ] {
        pkg["scripts"]["test"] = json!(script);
        fs::write(&path, pkg.to_string()).unwrap();
        let inspection = app.inspect();
        let tasks = inspection["tasks"].as_object().unwrap();
        assert!(tasks.contains_key("preflight-in-place"));
        for (task, plan) in tasks {
            assert_eq!(
                plan["command"].as_str().unwrap().contains("--no-cache"),
                skip && task == "preflight-in-place",
                "{task} with {script:?}"
            );
        }
    }
}

#[test]
fn native_imports_require_an_unreserved_full_suite_and_the_checked_vitest_version() {
    let app = App::new();
    assert!(app.inspect()["tasks"][NATIVE_IMPORTS].is_null());
    let path = app.root().join("package.json");
    let mut pkg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    pkg["scripts"]["test"] = json!("vitest run ");
    fs::write(&path, pkg.to_string()).unwrap();
    assert!(app.inspect()["tasks"][NATIVE_IMPORTS].is_null());
    pkg["scripts"]["test"] = json!("vitest run");
    for script in [
        "pretest",
        "posttest",
        "db:migrate",
        "test-in-place",
        CACHED_TEST,
        CACHED_THREADS,
        NATIVE_IMPORTS,
    ] {
        pkg["scripts"][script] = json!("node hook.js");
        fs::write(&path, pkg.to_string()).unwrap();
        assert!(app.inspect()["tasks"][NATIVE_IMPORTS].is_null(), "{script}");
        pkg["scripts"].as_object_mut().unwrap().remove(script);
    }
    // Keep the installed version, declaration and lock consistent so ordinary threads still work.
    let lock_path = app.root().join("package-lock.json");
    let mut lock: Value = serde_json::from_slice(&fs::read(&lock_path).unwrap()).unwrap();
    pkg["devDependencies"]["vitest"] = json!("4.1.11");
    lock["packages"][""] = pkg.clone();
    lock["packages"]["node_modules/vitest"]["version"] = json!("4.1.11");
    fs::write(path, pkg.to_string()).unwrap();
    fs::write(lock_path, lock.to_string()).unwrap();
    fs::write(
        app.root().join("node_modules/vitest/package.json"),
        lock["packages"]["node_modules/vitest"].to_string(),
    )
    .unwrap();
    let plan = app.inspect();
    assert!(plan["tasks"][CACHED_THREADS]["approval"].is_string());
    assert!(!plan["tasks"]["preflight-in-place"]["command"]
        .as_str()
        .unwrap()
        .contains("--no-cache"));
    assert!(!plan["tasks"][CACHED_THREADS]["command"]
        .as_str()
        .unwrap()
        .contains("first-failure"));
    assert!(plan["tasks"][NATIVE_IMPORTS].is_null());
    let blocked = inline_test_command(&app, NATIVE_IMPORTS).output().unwrap();
    assert!(!blocked.status.success() && blocked.stdout.is_empty());
    assert!(app.trace().is_empty());
}

#[test]
fn inline_tests_reject_missing_inexact_wrong_and_stale_grants() {
    let app = App::new();
    let plan = app.inspect();
    let cached = plan["tasks"][CACHED_TEST]["approval"].as_str().unwrap();
    let plain = plan["tasks"]["test-in-place"]["approval"].as_str().unwrap();
    for (task, input) in [
        (CACHED_TEST, String::new()),
        (CACHED_TEST, cached.to_owned()),
        (CACHED_TEST, format!("{cached} \n")),
        (CACHED_TEST, format!("{plain}\n")),
        (CACHED_THREADS, format!("{cached}\n")),
        ("test-in-place", format!("{cached}\n")),
    ] {
        let out = review_test(&app, task, |_| input);
        assert!(!out.status.success() && out.stdout.is_empty(), "{out:?}");
        assert!(!app.0.path().join("state").exists());
    }
    let out = review_test(&app, CACHED_TEST, |_| {
        fs::write(app.root().join("src/file.ts"), "edit").unwrap();
        format!("{cached}\n")
    });
    assert!(!out.status.success() && out.stdout.is_empty(), "{out:?}");
    assert!(String::from_utf8_lossy(&out.stderr).contains("Approval does not match"));
    assert!(app.trace().is_empty());
}

#[test]
fn inline_tests_reject_a_same_size_lock_edit_after_inspection() {
    let app = App::new();
    let lock = app.root().join("package-lock.json");
    let out = review_test(&app, CACHED_TEST, |plan| {
        let original = fs::read_to_string(&lock).unwrap();
        let edited = original.replace(r#""lockfileVersion":3"#, r#""lockfileVersion":2"#);
        assert_ne!(original, edited);
        assert_eq!(original.len(), edited.len());
        fs::write(&lock, edited).unwrap();
        format!(
            "{}\n",
            plan["tasks"][CACHED_TEST]["approval"].as_str().unwrap()
        )
    });
    assert!(!out.status.success() && out.stdout.is_empty(), "{out:?}");
    assert!(String::from_utf8_lossy(&out.stderr).contains("Approval does not match"));
    assert!(app.trace().is_empty());
}

#[test]
fn inline_tests_reject_output_links_added_during_review_before_launch() {
    let app = App::new();
    let root = app.root();
    let manifest = root.join("package.json");
    let mut pkg: Value = serde_json::from_slice(&fs::read(&manifest).unwrap()).unwrap();
    pkg["scripts"]["test"] = json!("vitest run");
    fs::write(manifest, pkg.to_string()).unwrap();
    let sentinel = app.0.path().join("outside");
    fs::write(&sentinel, "keep").unwrap();
    let next = root.join(".next");
    for (task, input, branch) in [
        ("test-in-place", "live-test-all", "types"),
        (
            NATIVE_IMPORTS,
            "live-test-cache-threads-native",
            "cache/nativebuild-node/v1",
        ),
        (CACHED_TEST, "live-test-cache-all", "server/chunks"),
    ] {
        fs::write(root.join("src/file.ts"), input).unwrap();
        let entry = next.join(branch).join("entry");
        for hard in [false, true] {
            let out = review_test(&app, task, |report| {
                let digest = report["tasks"][task]["approval"].as_str().unwrap();
                fs::create_dir_all(entry.parent().unwrap()).unwrap();
                if hard {
                    fs::hard_link(&sentinel, &entry).unwrap();
                } else {
                    std::os::unix::fs::symlink(&sentinel, &entry).unwrap();
                }
                format!("{digest}\n")
            });
            assert!(
                String::from_utf8_lossy(&out.stderr).contains(branch),
                "{out:?}"
            );
            let event = App::event(out, "failed");
            assert_eq!(event["task"], task);
            assert!(event["exit_code"].is_null());
            assert!(event["details"]["durations_ms"]["test"].is_null());
            assert!(event["artifact"].is_null());
            assert!(app.trace().is_empty());
            assert!(!app.0.path().join("state/builds").exists());
            assert_eq!(fs::read_to_string(&sentinel).unwrap(), "keep");
            fs::remove_dir_all(&next).unwrap();
        }
    }
}

#[test]
fn inline_tests_do_not_offer_database_tasks_or_script_aliases() {
    let db = App::database();
    let app = App::new();
    let path = app.root().join("package.json");
    let mut manifest: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    manifest["scripts"]["test-in-place"] = json!("node hook.js");
    fs::write(path, manifest.to_string()).unwrap();
    for project in [&db, &app] {
        for task in ["test-in-place", CACHED_TEST, CACHED_THREADS, LIVE_FILES] {
            let out = inline_test_command(project, task).output().unwrap();
            assert!(!out.status.success() && out.stdout.is_empty(), "{out:?}");
        }
        assert!(!project.0.path().join("state").exists());
        assert!(project.trace().is_empty());
    }
}

#[test]
fn in_place_verification_requires_specific_approval_and_generated_local_scope() {
    let app = App::new();
    let plan = app.inspect();
    let tasks = &plan["tasks"];
    let live = tasks["verify-in-place"]["approval"].as_str().unwrap();
    assert_eq!(tasks["verify-in-place"]["in_place"], true);
    assert_eq!(tasks["verify-in-place"]["database"], false);
    for task in ["build-in-place", "verify", "verify-threads"] {
        let wrong = tasks[task]["approval"].as_str().unwrap();
        assert_ne!(wrong, live);
        let out = app
            .cli("verify")
            .args(["--in-place", "--approve", wrong])
            .output()
            .unwrap();
        assert!(!out.status.success());
        assert!(out.stdout.is_empty());
    }
    for flags in [vec!["--threads"], vec!["--repeat", "2"]] {
        assert!(!app
            .cli("verify")
            .args(["--in-place", "--approve", live])
            .args(flags)
            .output()
            .unwrap()
            .status
            .success());
    }
    assert!(App::database().inspect()["tasks"]["verify-in-place"].is_null());
    let file = app.root().join("package.json");
    let original: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
    for hook in [
        "verify",
        "verify-in-place",
        "preverify",
        "postverify-in-place",
        "prelint",
        "posttypecheck",
        "posttest",
        "prebuild",
    ] {
        let mut pkg = original.clone();
        pkg["scripts"][hook] = json!("node hook.js");
        fs::write(&file, pkg.to_string()).unwrap();
        assert!(
            app.inspect()["tasks"]["verify-in-place"].is_null(),
            "{hook}"
        );
        assert!(!app.run("verify-in-place", &plan).status.success());
    }
    assert!(app.trace().is_empty());
}

#[test]
fn in_place_verification_runs_all_stages_and_keeps_reports_private() {
    let app = App::new();
    let root = app.root();
    let state = app.0.path().join("state");
    fs::create_dir(&state).unwrap();
    fs::write(
        state.join("config.json"),
        r#"{"scheduler":{"enabled":true}}"#,
    )
    .unwrap();
    for (input, warm) in [("live-verify-one", false), ("live-verify-two", true)] {
        fs::write(root.join("src/file.ts"), input).unwrap();
        let plan = app.inspect();
        let approval = plan["tasks"]["verify-in-place"]["approval"]
            .as_str()
            .unwrap();
        let out = app
            .cli("verify")
            .env(
                "NATIVEBUILD_MEASURE_SCHEDULER",
                if warm { "1" } else { "0" },
            )
            .args(["--in-place", "--workers", "2", "--approve", approval])
            .output()
            .unwrap();
        let event = App::event(out, "passed");
        assert_eq!(event["task"], "verify-in-place");
        assert_eq!(event["details"]["workflow_id"], event["run_id"]);
        assert_eq!(
            event["details"]["workflow_stages"],
            json!(["lint", "typecheck", "test", "build"])
        );
        assert_eq!(event["details"]["workspace_cache_present"], warm);
        assert_eq!(event["details"]["typecheck_cache_restored"], warm);
        assert!(event["details"].get("test_timings_ns").is_none());
        let timings = event["details"].get("typecheck_timings_ns");
        let vitest = event["details"].get("vitest_timings_ns");
        if warm {
            let timings = timings.unwrap().as_object().unwrap();
            let steps = [
                "typegen", "validate", "restore", "tsc", "publish", "handoff",
            ];
            assert_eq!(timings.len(), steps.len());
            for step in steps {
                assert!(timings[step].is_u64(), "{step}: {timings:?}");
            }
            assert!(timings["typegen"].as_u64().unwrap() > 0);
            assert!(timings["tsc"].as_u64().unwrap() > 0);
            let clocks = vitest.unwrap().as_object().unwrap();
            assert_eq!(clocks.len(), 3);
            let mut measured = 0;
            for step in ["vitest", "recheck", "report"] {
                measured += clocks[step].as_u64().unwrap();
            }
            assert!(clocks["vitest"].as_u64().unwrap() > 0);
            let total_ms = event["details"]["durations_ms"]["test"].as_u64().unwrap();
            assert!(measured < (total_ms + 1) * 1_000_000);
        } else {
            assert!(timings.is_none());
            assert!(vitest.is_none());
        }
        assert_eq!(event["details"]["selection"], "unit");
        assert_eq!(event["details"]["tests"]["passed"], 3);
        for stage in ["lint", "typecheck", "test", "build"] {
            assert_eq!(event["checks"][stage], "passed");
            assert_eq!(event["details"]["completed"][stage], true);
        }
        assert_eq!(event["checks"]["full"], "pending");
        assert_eq!(event["checks"]["database"], "pending");
        assert_eq!(
            event["source_hash"],
            plan["tasks"]["verify-in-place"]["source_hash"]
        );
        assert_eq!(
            app.inspect()["tasks"]["verify-in-place"]["approval"],
            approval
        );
        assert!(!root.join(".nativebuild").exists());
        let published = app
            .0
            .path()
            .join("state")
            .join(event["artifact"].as_str().unwrap());
        assert_eq!(
            fs::read_to_string(published.join("server.js")).unwrap(),
            input
        );
        assert!(!published.join(".next/cache").exists());
        assert!(!published.join(".nativebuild").exists());
    }
    assert_eq!(app.trace(),"lint\ntypegen\ntsc\ntest\nbuild cold\nfinished live-verify-one\nlint\ntypegen\ntsc\ntest\nbuild live-verify-one\nfinished live-verify-two\n");
}

#[test]
fn traced_isolated_verification_omits_live_vitest_timings() {
    let event = App::new().traced("verify", "passed");
    assert!(event["details"]["typecheck_timings_ns"].is_object());
    assert!(event["details"].get("vitest_timings_ns").is_none());
}

#[test]
fn in_place_verification_rejects_source_changes_stale_builds_and_failed_tests() {
    let app = App::new();
    let root = app.root();
    let input = root.join("src/file.ts");
    fs::write(&input, "live-verify-valid").unwrap();
    let first = App::event(app.run("verify-in-place", &app.inspect()), "passed");
    let previous = app
        .0
        .path()
        .join("state")
        .join(first["artifact"].as_str().unwrap())
        .join("server.js");
    for (case, stopped) in [
        ("live-verify-edit", "lint"),
        ("live-verify-test-edit", "test"),
        ("live-verify-abort", "test"),
        ("live-verify-stale", "build"),
    ] {
        fs::write(&input, case).unwrap();
        let failed = app.traced("verify-in-place", "failed");
        assert!(failed["details"].get("vitest_timings_ns").is_none());
        assert_eq!(failed["checks"][stopped], "failed", "{case}");
        assert!(failed["artifact"].is_null());
        assert_eq!(fs::read_to_string(&previous).unwrap(), "live-verify-valid");
        if stopped != "build" {
            assert_eq!(failed["checks"]["build"], "pending");
            assert_eq!(
                fs::read_to_string(root.join(".next/standalone/server.js")).unwrap(),
                "live-verify-valid"
            );
        }
        if stopped == "lint" {
            assert_eq!(failed["checks"]["typecheck"], "pending");
            assert!(app.trace().ends_with("lint\n"));
        }
    }
}

#[test]
fn in_place_verification_rejects_unreviewed_env_and_links_before_lint() {
    let app = App::new();
    fs::write(app.root().join("src/file.ts"), "live-verify-valid").unwrap();
    let plan = app.inspect();
    for name in [
        ".env",
        ".env.test",
        ".env.test.local",
        ".env.development",
        ".env.development.local",
    ] {
        let path = app.root().join(name);
        fs::write(&path, "EXAMPLE=local").unwrap();
        for task in [
            "verify-in-place",
            "test-in-place",
            CACHED_TEST,
            CACHED_THREADS,
        ] {
            assert!(!app.run(task, &plan).status.success(), "{task} {name}");
        }
        fs::remove_file(path).unwrap();
    }
    let external = tempdir().unwrap();
    let cache = app.root().join(".next/cache");
    fs::create_dir_all(&cache).unwrap();
    std::os::unix::fs::symlink(external.path(), cache.join("nativebuild-node")).unwrap();
    assert!(!app.run("verify-in-place", &plan).status.success());
    assert!(!app.run("test-in-place", &plan).status.success());
    assert!(!app.run(CACHED_TEST, &plan).status.success());
    assert!(!app.run(CACHED_THREADS, &plan).status.success());
    assert!(app.trace().is_empty());
    assert!(fs::read_dir(external.path()).unwrap().next().is_none());
}

#[test]
fn standalone_tests_validate_deferred_trees_before_launch() {
    let app = App::new();
    fs::write(app.root().join("src/file.ts"), "live-test-cache-unit").unwrap();
    let plan = app.inspect();
    let outside = app.0.path().join("untouched");
    fs::write(&outside, "protected").unwrap();
    for tree in [".next/types", ".next/cache/nativebuild-node"] {
        let dir = app.root().join(tree).join("nested");
        fs::create_dir_all(&dir).unwrap();
        let entry = dir.join("entry");
        fs::hard_link(&outside, &entry).unwrap();
        assert!(!app.run(CACHED_TEST, &plan).status.success());
        fs::remove_file(&entry).unwrap();
        std::os::unix::fs::symlink(&outside, &entry).unwrap();
        assert!(!app.run(CACHED_TEST, &plan).status.success());
        fs::remove_file(entry).unwrap();
    }
    assert!(app.trace().is_empty());
    assert_eq!(fs::read_to_string(outside).unwrap(), "protected");
    App::event(app.run(CACHED_TEST, &plan), "passed");
}

#[test]
fn active_verification_excludes_other_checkout_writers_and_releases_the_lock() {
    use std::{
        process::Stdio,
        thread,
        time::{Duration, Instant},
    };
    let app = App::new();
    fs::write(app.root().join("src/file.ts"), "live-verify-lock").unwrap();
    let plan = app.inspect();
    let token = |task: &str| plan["tasks"][task]["approval"].as_str().unwrap();
    let owner = app
        .cli("verify")
        .args([
            "--in-place",
            "--workers",
            "2",
            "--approve",
            token("verify-in-place"),
        ])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(8);
    while app.trace().is_empty() {
        assert!(Instant::now() < deadline, "No active lint stage");
        thread::sleep(Duration::from_millis(10));
    }
    let guard = fs::File::open(app.root()).unwrap();
    assert!(guard.try_lock().is_err());
    let other = app
        .cli("build")
        .env("NATIVEBUILD_HOME", app.0.path().join("other"))
        .args(["--in-place", "--approve", token("build-in-place")])
        .output()
        .unwrap();
    let test = app
        .run_command("test-in-place", &plan)
        .env("NATIVEBUILD_HOME", app.0.path().join("other"))
        .output()
        .unwrap();
    fs::write(app.0.path().join("release"), "").unwrap();
    let result = App::event(owner.wait_with_output().unwrap(), "passed");
    assert!(!test.status.success());
    assert!(String::from_utf8_lossy(&test.stderr).contains("Cannot lock checkout"));
    assert_eq!(result["checks"]["build"], "passed");
    assert!(!other.status.success());
    assert!(String::from_utf8_lossy(&other.stderr).contains("Cannot lock checkout"));
    guard.try_lock().unwrap();
}

#[test]
fn in_place_rechecks_env_files_and_linked_output_after_approval() {
    let app = App::new();
    let plan = app.inspect();
    for name in [".env", ".env.production"] {
        let path = app.root().join(name);
        fs::write(&path, "EXAMPLE=local").unwrap();
        assert!(!app.run("build-in-place", &plan).status.success(), "{name}");
        fs::remove_file(path).unwrap();
    }
    let outside = tempdir().unwrap();
    let marker = outside.path().join("BUILD_ID");
    fs::write(&marker, "keep").unwrap();
    std::os::unix::fs::symlink(outside.path(), app.root().join(".next")).unwrap();
    assert!(!app.run("build-in-place", &plan).status.success());
    assert_eq!(
        fs::read_link(app.root().join(".next")).unwrap(),
        outside.path()
    );
    assert_eq!(fs::read_to_string(marker).unwrap(), "keep");
    assert!(app.trace().is_empty());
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
fn live_files_keep_private_reports_and_only_claim_the_selected_tests() {
    let app = App::file_fixture("live-files-unit");
    let plan = app.inspect();
    let task = &plan["tasks"][LIVE_FILES];
    assert_eq!(task["pool"], "threads");
    assert_eq!(task["node_compile_cache"], true);
    assert_eq!(task["in_place"], true);
    assert!(task["command"].as_str().unwrap().contains("no fallback"));
    let out = review_test(&app, LIVE_FILES, |report| {
        assert_eq!(report, &plan);
        format!("{}\n", task["approval"].as_str().unwrap())
    });
    let event = App::event(out, "passed");
    assert_eq!(event["task"], LIVE_FILES);
    assert_eq!(event["details"]["selection"], "files");
    assert_eq!(event["details"]["workers"], 3);
    assert_eq!(event["details"]["tests"]["passed"], 2);
    assert_eq!(event["checks"]["fast"], "passed");
    assert!(event["checks"]["test"].is_null());
    assert_eq!(event["checks"]["full"], "pending");
    assert!(event["artifact"].is_null());
    assert!(!app.root().join(".nativebuild").exists());
    assert_eq!(app.trace(), "run\nlive-files-unit\n");
}

#[test]
fn live_files_reject_stale_migrations_without_staging_their_contents() {
    let app = App::file_fixture("live-files-plan");
    let root = app.root();
    fs::create_dir(root.join("scripts")).unwrap();
    fs::write(root.join("scripts/helper.mjs"), "").unwrap();
    fs::create_dir(root.join("migrations")).unwrap();
    let migration = root.join("migrations/change.sql");
    fs::write(&migration, "SELECT 1").unwrap();
    let modified = migration.metadata().unwrap().modified().unwrap();
    let stale = review_test(&app, LIVE_FILES, |plan| {
        fs::write(&migration, "SELECT 2").unwrap();
        fs::File::open(&migration)
            .unwrap()
            .set_modified(modified)
            .unwrap();
        format!(
            "{}\n",
            plan["tasks"][LIVE_FILES]["approval"].as_str().unwrap()
        )
    });
    assert!(!stale.status.success());
    assert!(String::from_utf8_lossy(&stale.stderr).contains("Approval does not match"));
    assert!(app.trace().is_empty());
    let out = review_test(&app, LIVE_FILES, |plan| {
        format!(
            "{}\n",
            plan["tasks"][LIVE_FILES]["approval"].as_str().unwrap()
        )
    });
    App::event(out, "passed");
    assert_eq!(app.trace(), "run\nlive-files-plan\n");
}

#[test]
fn live_files_reject_wrong_grants_incomplete_flags_and_missing_paths() {
    let app = App::file_fixture("live-files-unit");
    let root = app.root();
    fs::create_dir(root.join("dist")).unwrap();
    fs::write(root.join("dist/ignored.test.ts"), "").unwrap();
    let plan = app.inspect();
    let token = |name: &str| plan["tasks"][name]["approval"].as_str().unwrap();
    let flags = ["--in-place", "--compile-cache", "--threads"];
    let reject = |key: &str, options: &[&str], paths: &[&str]| {
        let out = app
            .cli("test")
            .args(options)
            .args(paths)
            .args(["--approve", key])
            .output()
            .unwrap();
        assert!(!out.status.success(), "{out:?}");
    };
    let grant = token(LIVE_FILES);
    for other in ["test-files", CACHED_THREADS, "test-affected"] {
        assert_ne!(token(other), grant);
        reject(token(other), &flags, &FILE_ARGS);
    }
    for options in [
        &[][..],
        &flags[..1],
        &flags[..2],
        &flags[1..],
        &["--in-place", "--threads"],
        &[
            "--in-place",
            "--compile-cache",
            "--threads",
            "--native-imports",
        ],
    ] {
        reject(grant, options, &FILE_ARGS);
    }
    reject(grant, &flags, &[]);
    assert!(!app.run(LIVE_FILES, &plan).status.success());
    for name in [
        "src/missing.test.ts",
        "src/*.test.ts",
        "dist/ignored.test.ts",
    ] {
        reject(grant, &flags, &["--file", name]);
    }
    fs::write(root.join("src/model.test.tsx"), "").unwrap();
    let updated = app.inspect();
    reject(
        updated["tasks"][LIVE_FILES]["approval"].as_str().unwrap(),
        &flags,
        &FILE_ARGS,
    );
    assert_eq!(app.trace(), "");
}

#[test]
fn live_files_reject_matching_tests_in_unapproved_directories_before_launch() {
    let app = App::file_fixture("live-files-unit");
    let plan = app.inspect();
    let grant = plan["tasks"][LIVE_FILES]["approval"].as_str().unwrap();
    let run = |paths: &[&str]| {
        app.cli("run")
            .args([LIVE_FILES, "--approve", grant])
            .args(paths)
            .output()
            .unwrap()
    };
    for dir in [
        "dist",
        ".next",
        "service-account.json",
        ".next/cache/nativebuild-node",
        ".next/cache/nativebuild-node/unused-version",
    ] {
        let folder = app.root().join(dir);
        fs::create_dir_all(folder.join("src")).unwrap();
        let other = format!("{dir}/src/model.test.ts");
        fs::write(app.root().join(&other), "").unwrap();
        assert_eq!(app.inspect()["tasks"][LIVE_FILES]["approval"], grant);
        assert!(
            !run(&FILE_ARGS).status.success(),
            "filter also matches {other}"
        );
        assert!(!run(&["--file", &other]).status.success());
        assert_eq!(app.trace(), "");
        fs::remove_dir_all(folder).unwrap();
    }
    let link = app.root().join("dist");
    std::os::unix::fs::symlink(app.root().join("src"), &link).unwrap();
    assert!(!run(&FILE_ARGS).status.success());
    assert_eq!(app.trace(), "");
    fs::remove_file(link).unwrap();
    App::event(run(&FILE_ARGS), "passed");
    assert_eq!(app.trace(), "run\nlive-files-unit\n");
}

#[test]
fn live_files_recheck_selection_and_source_without_falling_back() {
    for mode in [
        "live-files-wrong",
        "live-files-missing",
        "live-files-fail",
        "live-files-skips",
        "live-files-edit",
    ] {
        let app = App::file_fixture(mode);
        let plan = app.inspect();
        let out = app
            .cli("run")
            .args([
                LIVE_FILES,
                "--approve",
                plan["tasks"][LIVE_FILES]["approval"].as_str().unwrap(),
            ])
            .args(FILE_ARGS)
            .output()
            .unwrap();
        let event = App::event(out, "failed");
        assert_eq!(event["checks"]["fast"], "failed");
        assert!(event["checks"]["test"].is_null());
        assert!(event["details"]["fallback"].is_null());
        if mode == "live-files-fail" {
            assert_eq!(event["exit_code"], 7);
            assert_eq!(event["details"]["tests"]["failed"], 1);
        }
        assert_eq!(app.trace(), format!("run\n{mode}\n"));
    }
}

#[test]
fn live_files_reject_edits_during_review_and_reserved_names() {
    let app = App::file_fixture("live-files-unit");
    let out = review_test(&app, LIVE_FILES, |plan| {
        fs::write(app.root().join("src/model.test.ts"), "edited").unwrap();
        format!(
            "{}\n",
            plan["tasks"][LIVE_FILES]["approval"].as_str().unwrap()
        )
    });
    assert!(!out.status.success());
    assert!(app.trace().is_empty());
    let path = app.root().join("package.json");
    let mut pkg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    for script in [
        "test-files",
        CACHED_TEST,
        CACHED_THREADS,
        LIVE_FILES,
        "pretest-files",
    ] {
        pkg["scripts"][script] = json!("node hook.js");
        fs::write(&path, pkg.to_string()).unwrap();
        assert_ne!(
            app.inspect()["tasks"][LIVE_FILES]["in_place"],
            true,
            "{script}"
        );
        pkg["scripts"].as_object_mut().unwrap().remove(script);
    }
}

#[test]
fn selected_files_preserve_project_scope_and_only_report_advisory_results() {
    for (mode, count, workers) in [("files-unit", 2, 3), ("files-all", 1, 2)] {
        let app = App::file_fixture(mode);
        let plan = app.inspect();
        let task = &plan["tasks"]["test-files"];
        assert_eq!(task["application"], true);
        assert_eq!(task["database"], false);
        let mut cmd = app.cli("test");
        cmd.args(["--approve", task["approval"].as_str().unwrap()]);
        if count == 2 {
            cmd.args(FILE_ARGS);
        } else {
            cmd.args(["--file", "src/model.test.ts"]);
        }
        let event = App::event(cmd.output().unwrap(), "passed");
        assert_eq!(event["task"], "test-files");
        assert_eq!(event["details"]["selection"], "files");
        assert_eq!(event["details"]["workers"], workers);
        for field in ["files", "total", "passed"] {
            assert_eq!(event["details"]["tests"][field], count);
        }
        assert_eq!(event["checks"]["fast"], "passed");
        assert!(event["checks"]["test"].is_null());
        assert_eq!(event["checks"]["database"], "pending");
        assert_eq!(event["checks"]["full"], "pending");
        assert!(event["artifact"].is_null());
        assert!(!event.to_string().contains("private file case"));
        assert!(!app.root().join(".nativebuild").exists());
        assert_eq!(app.trace(), format!("run\n{mode}\n"));
    }
}

#[test]
fn selected_files_never_widen_on_failure_or_inexact_coverage() {
    for mode in [
        "files-fail",
        "files-skips",
        "files-empty",
        "files-missing",
        "files-extra",
        "files-wrong",
    ] {
        let app = App::file_fixture(mode);
        let plan = app.inspect();
        let approval = plan["tasks"]["test-files"]["approval"].as_str().unwrap();
        let out = app
            .cli("test")
            .args(FILE_ARGS)
            .args(["--approve", approval])
            .output()
            .unwrap();
        if mode == "files-fail" {
            assert_eq!(out.status.code(), Some(7));
        }
        let event = App::event(out, "failed");
        assert_eq!(event["task"], "test-files");
        assert_eq!(event["checks"]["fast"], "failed");
        assert_eq!(event["details"]["selection"], "files");
        assert!(event["details"]["fallback"].is_null());
        if mode == "files-fail" {
            assert_eq!(event["exit_code"], 7);
            assert_eq!(event["details"]["tests"]["failed"], 1);
            assert_eq!(event["details"]["tests"]["passed"], 1);
        } else if mode == "files-skips" {
            assert_eq!(event["details"]["tests"]["skipped"], 2);
        }
        assert_eq!(app.trace(), format!("run\n{mode}\n"));
    }
}

#[test]
fn generic_run_requires_explicit_file_selection_on_the_matching_task() {
    let app = App::file_fixture("files-unit");
    let plan = app.inspect();
    let run = |task: &str, args: &[&str]| {
        let key = plan["tasks"][task]["approval"].as_str().unwrap();
        app.cli("run")
            .args([task, "--approve", key])
            .args(args)
            .output()
            .unwrap()
    };
    for task in ["test", "test-affected", "verify"] {
        let out = run(task, &FILE_ARGS);
        assert!(!out.status.success(), "{task} {out:?}");
        assert!(out.stdout.is_empty());
    }
    for extra in [
        &["--port", "1234"][..],
        &["--changed", "src/file.ts"],
        &["--incremental"],
    ] {
        let out = run("test-files", &[FILE_ARGS.as_slice(), extra].concat());
        assert_eq!(out.status.code(), Some(2), "{extra:?} {out:?}");
    }
    let out = run("test-files", &["--changed", "src/model.test.ts"]);
    assert!(!out.status.success());
    assert_eq!(app.trace(), "");
    let event = App::event(run("test-files", &FILE_ARGS), "passed");
    assert_eq!(event["task"], "test-files");
    assert_eq!(event["details"]["tests"]["passed"], 2);
    assert_eq!(app.trace(), "run\nfiles-unit\n");
}

#[test]
fn selected_files_require_distinct_approval_and_unambiguous_test_paths() {
    let app = App::file_fixture("files-unit");
    let root = app.root();
    fs::write(root.join("src/model[1].test.ts"), "").unwrap();
    fs::create_dir(root.join("src/folder.test.ts")).unwrap();
    let plan = app.inspect();
    let token = |task: &str| plan["tasks"][task]["approval"].as_str().unwrap();
    let approval = token("test-files");
    let reject = |key: &str, args: &[&str]| {
        let out = app
            .cli("test")
            .args(["--approve", key])
            .args(args)
            .output()
            .unwrap();
        assert!(!out.status.success(), "{args:?} {out:?}");
        assert_eq!(app.trace(), "", "{args:?} launched Vitest");
    };
    assert!(!app.run("test-files", &plan).status.success());
    reject(approval, &[]);
    for task in ["test", "test-affected", "test-threads"] {
        assert_ne!(approval, token(task));
        reject(token(task), &FILE_ARGS);
    }
    for flag in ["--threads", "--integration"] {
        reject(approval, &["--file", "src/model.test.ts", flag]);
    }
    reject(
        approval,
        &["--file", "src/model.test.ts", "--affected", "src/file.ts"],
    );
    for path in [
        "src/file.ts",
        "src/missing.test.ts",
        "src/folder.test.ts",
        "src/*.test.ts",
        "src/model[1].test.ts",
        "./src/model.test.ts",
        "src//model.test.ts",
        "src/./model.test.ts",
        "src/../src/model.test.ts",
        root.join("src/model.test.ts").to_str().unwrap(),
    ] {
        reject(approval, &["--file", path]);
    }
    reject(
        approval,
        &["--file", "src/model.test.ts", "--file", "src/model.test.ts"],
    );
    fs::write(root.join("src/model.test.ts"), "changed").unwrap();
    reject(approval, &FILE_ARGS);
    fs::remove_file(root.join("src/model.test.ts")).unwrap();
    std::os::unix::fs::symlink("unselected.test.ts", root.join("src/model.test.ts")).unwrap();
    reject(approval, &FILE_ARGS);
}

#[test]
fn failed_verification_retains_the_exit_and_exact_anonymous_test_evidence() {
    let app = App::new();
    for (task, input) in [
        ("verify", "report-failed"),
        ("verify-threads", "report-threads"),
        ("verify-in-place", "live-verify-failure"),
    ] {
        fs::write(app.root().join("src/file.ts"), input).unwrap();
        let out = app.run(task, &app.inspect());
        assert_eq!(out.status.code(), Some(7));
        let event = App::event(out, "failed");
        assert_eq!(event["exit_code"], 7);
        assert_eq!(event["checks"]["test"], "failed");
        assert_eq!(event["checks"]["build"], "pending");
        assert!(event["artifact"].is_null());
        // The npm reference includes two identical failures and a pass with the same title.
        assert_eq!(
            event["details"]["tests"],
            json!({
                "passed":1,"failed":2,"skipped":1,"todo":1,"total":5,
                "files":1,"pending_suites":0,"skipped_files":0,
                "nonpassing_files_sha256":"35f87e5adcfd60221fecffc82b170ba30d3a99bb0f319f73497e474dae48a244",
                "identity_sha256":"a11f08b6edd3d5027f72a1be0b284a0c5c5a099eea69275eed3d26294ec559c9"
            })
        );
        assert!(!event.to_string().contains("private case"));
    }
}

#[test]
fn all_skipped_tests_cannot_pass_verification_or_prevent_related_fallback() {
    let app = App::new();
    fs::write(app.root().join("src/file.ts"), "report-skips").unwrap();
    let event = app.check("verify", "failed");
    assert_eq!(event["checks"]["test"], "failed");
    assert_eq!(event["checks"]["build"], "pending");
    assert_eq!(event["details"]["tests"]["passed"], 0);
    assert_eq!(event["details"]["tests"]["skipped"], 1);
    assert_eq!(event["details"]["tests"]["todo"], 1);
    let event = app.check("test-affected", "failed");
    assert_eq!(event["details"]["selection"], "unit");
    assert_eq!(event["details"]["fallback"], "No related tests");
    assert!(app.trace().ends_with("related\ntest\n"));
}

#[test]
fn stale_inconsistent_or_contradictory_failure_reports_are_not_evidence() {
    let app = App::new();
    for input in ["report-stale", "report-inconsistent", "report-wrong-exit"] {
        fs::write(app.root().join("src/file.ts"), input).unwrap();
        let event = app.check("verify", "failed");
        assert!(event["details"].get("tests").is_none());
        assert!(event["artifact"].is_null());
        if input != "report-wrong-exit" {
            assert_eq!(event["exit_code"], 7);
        }
    }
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
    // A migration project cannot offer test-in-place. Even with the test grant,
    // preparation must detect the invalid origin before it rejects the task.
    assert!(initial["tasks"].get("test-in-place").is_none());
    for task in ["test", "test-in-place"] {
        let rejected = app
            .cli("run")
            .args([
                task,
                "--approve",
                initial["tasks"]["test"]["approval"].as_str().unwrap(),
            ])
            .env("NATIVEBUILD_TEST_ORIGIN", "http://localhost:0")
            .output()
            .unwrap();
        assert!(!rejected.status.success());
        assert!(String::from_utf8_lossy(&rejected.stderr).contains("supported test host"));
    }
    assert!(app.trace().is_empty());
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
    for task in [
        "build",
        "build-in-place",
        "test",
        "test-in-place",
        CACHED_TEST,
        "test-affected",
        "verify",
        "verify-in-place",
    ] {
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
        ("integration", "verify"),
        ("preintegration", "verify"),
        ("postintegration", "verify"),
        ("integration", "integration-threads"),
        ("preintegration", "verify-threads"),
        ("integration-threads", "integration-threads"),
        ("pretest-affected", "test-affected"),
        ("test-files", "test-files"),
        ("pretest-files", "test-files"),
        ("posttest-files", "test-files"),
        ("pretest", "test-files"),
        ("posttest", "test-files"),
        ("pretest", "test-threads"),
        ("build-reuse", "build-reuse"),
        (COMPILER_BUILD, COMPILER_BUILD),
        ("prebuild-reuse-compiler", COMPILER_BUILD),
        ("postbuild", COMPILER_BUILD),
        ("build-in-place", "build-in-place"),
        ("prebuild", "build-in-place"),
    ] {
        let app = App::database();
        if task == COMPILER_BUILD {
            app.install_swc();
        }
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
    for task in ["verify", "verify-in-place"] {
        let denied = app.run(task, &app.inspect());
        assert!(
            !denied.status.success() && denied.stdout.is_empty(),
            "{denied:?}"
        );
    }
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

#[test]
fn indexing_suggests_files_without_authorizing_or_launching_tests() {
    let app = App::new();
    let root = app.root();
    fs::write(root.join("src/a.test.ts"), "import './file';").unwrap();
    fs::write(root.join("src/other.spec.ts"), "import 'vitest';").unwrap();
    let query = || {
        let out = app
            .cli("index")
            .args(["--changed", "src/file.ts"])
            .output()
            .unwrap();
        assert!(out.status.success(), "{out:?}");
        serde_json::from_slice::<Value>(&out.stdout).unwrap()
    };
    let event = query();
    assert_eq!(event["status"], "ready");
    assert_eq!(event["advisory"], true);
    assert_eq!(event["tests"], json!(["src/a.test.ts"]));
    assert!(event.get("approval").is_none());
    assert!(!app.0.path().join("state").exists());
    let before = app.inspect();
    assert_eq!(event["source_hash"], before["tasks"]["test"]["source_hash"]);
    let bad = app
        .cli("index")
        .args(["--changed", "../escape.ts"])
        .output()
        .unwrap();
    assert!(!bad.status.success() && bad.stdout.is_empty());

    fs::write(root.join("other.test.mtsx"), "import './src/file';").unwrap();
    let changed = query();
    assert_eq!(changed["selection"], "full");
    assert_eq!(changed["tests"], json!([]));
    let after = app.inspect();
    assert_eq!(
        changed["source_hash"],
        after["tasks"]["test"]["source_hash"]
    );
    assert_ne!(
        before["tasks"]["test"]["approval"],
        after["tasks"]["test"]["approval"]
    );
    let refused = app.run("test", &before);
    assert!(!refused.status.success() && refused.stdout.is_empty());
    assert!(app.trace().is_empty());
}
