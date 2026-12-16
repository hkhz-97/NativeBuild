![NativeBuild](docs/assets/nativebuild.jpg)

# Build and test faster with agents.

Your coding agents share one Mac. NativeBuild is an experimental Rust CLI that coordinates their local builds and tests on Apple silicon. Give your agents a shared queue, cap heavy jobs and let independent work start while another project waits. Optional adaptive scheduling can delay new jobs when CPU or memory is scarce.

[Compare benchmarks](#benchmarks) · [Try it](#try-it) · [Set up the queue](#try-the-static-scheduler) · [Build a Linux image](#build-a-linux-image)

## Benchmarks

| Local workload | Baseline | NativeBuild | Median time saved |
| --- | ---: | ---: | ---: |
| [Two builds and a SQLite check](docs/measurement-template.md#concurrent-and-isolated-results) | Single lock · 653.98 ms | Three slots · 268.42 ms | **58.96%** |
| [Four checks on Homebrew Node](docs/measurement-template.md#direct-node-and-repeated-workflows) | Four launches · 464.7 ms | One launch · 273.6 ms | **41.1%** |
| [Four builds across two worktrees](docs/measurement-template.md#measured-queue-order) | FIFO · 790.0 ms | Fair queue · 556.9 ms | **29.5%** |

These macOS fixtures measure different things. Three slots used 105.6 MiB more peak memory. Repeating checks used 20.4 MiB more. The fair queue used the same two slots and finished first in all 20 pairs with a blocked writer.

[Local CI](docs/measurement-template.md#reference-workflow-comparison) took 122.8 ms with NativeBuild and 162.3 ms with Herdr CI. Direct Node without a queue took 114.3 ms. See [Vitest](docs/measurement-template.md#full-suite), [PostgreSQL](docs/measurement-template.md#disposable-database) and [CPU and memory under load](docs/measurement-template.md#measured-adaptive-admission).

<details>
<summary>Next.js builds · reuse versus recompilation</summary>

A small standalone Next.js 16.5.1 app on an Apple M5, macOS 27.2.1 and Node 26.12.1. Each row uses a separate trial. The [comparison driver](tests/measure_app.py) alternated the order and checked the route map, public assets and standalone output. Medians include NativeBuild inspection and cleanup. The first pair is separate.

| Operation | npm run build | NativeBuild | Peak RSS, npm / NativeBuild |
| --- | ---: | ---: | ---: |
| Restore unchanged output with `--reuse` versus recompiling | 1,301.6 ms | 486.5 ms | 556.6 / 17.1 MiB |
| Compile on both routes | 1,189.8 ms | 2,666.5 ms | 578.4 / 513.0 MiB |

Five warm pairs per trial. Reuse cut elapsed time by 62.6% on a cache hit. The first build with reuse enabled took 3,609.5 ms versus 1,859.8 ms for npm. npm won when both routes compiled. This small sample does not establish a general build speedup.

| Warm process tree | CPU % low / median / peak | RSS MiB low / median / peak |
| --- | ---: | ---: |
| npm, reuse trial | 99.5 / 137.5 / 331.9 | 52.6 / 291.7 / 556.6 |
| NativeBuild, reuse hits | 93.9 / 279.3 / 546.4 | 15.6 / 16.0 / 17.1 |
| npm, compile trial | 102.6 / 134.8 / 317.7 | 59.6 / 326.0 / 578.4 |
| NativeBuild, compile trial | 0.1 / 92.0 / 312.8 | 5.1 / 97.9 / 513.0 |

Samples every 100 ms include inspection where applicable. One logical core is 100%. Short peaks can be missed and shared pages can be counted twice. The fixture used one static page, one public file and one Next.js build CPU. NativeBuild binary SHA-256 prefix `aa53d0c92288`.

</details>

## From code to ready to ship

- **Build and test** supported Next.js apps, run selected or full Vitest suites and verify workflows in disposable copies. Stream JSON events back to your agents.
- **Watch edits** across two projects, check affected tests and inspect recent runs in a local SQLite timeline.
- **Build without Docker Desktop** on supported ARM64 paths. Package static files locally or run BuildKit inside an Apple Container Linux VM. Neither path requires CPU emulation. NativeBuild verifies the OCI image. Deployment stays with your existing pipeline.

**Use trusted projects only.** A temporary copy keeps ordinary build output out of your checkout. Executed scripts and tests still have your user permissions and network access. The CLI has no sandbox. Review the [build context and worker](#build-a-linux-image) before approving an image build.

## Try it

Use a Mac with Apple Silicon, Rust with Cargo and system SQLite development files. The examples also use Node.js, npm and Python 3. Cargo may download dependencies during compilation. Run from the project root.

```sh
cargo build --release --locked
nb=./target/release/nativebuild
project=fixtures/sqlite-web
"$nb" doctor "$project"
"$nb" inspect "$project"
```

Inspect the printed command and the files it uses. This fixture has a syntax check, a small role test and an optional TypeScript check. If `doctor` reports a missing `tsc`, the Node checks still work. For this bundled fixture, review [the source](fixtures/sqlite-web/app.js) before running the syntax check below.

```sh
approval=$("$nb" inspect "$project" | python3 -c 'import json,sys; print(json.load(sys.stdin)["tasks"]["check"]["approval"])')
"$nb" run "$project" check --approve "$approval"
"$nb" history "$project"
"$nb" bench "$project" check --approve "$approval" --runs 5
```

The approval digest ties the command to the project path, task name and included source files. It is reproducible and stays valid until those inputs change. Review changes before approving a new digest. Avoid automatically approving arbitrary repositories.

<details>
<summary>CLI guide · workflows, scheduling, tests and images</summary>

## Try a SQLite preview

The [book catalog](fixtures/sqlite-web/web.mjs) uses Node's built-in SQLite module. Use the exact version in [the fixture pin](fixtures/sqlite-web/.node-version). Review the fixture before using this helper, which reads approval digests for the bundled example only.

```sh
catalog() {
  local digest
  digest=$(./target/release/nativebuild inspect fixtures/sqlite-web |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["tasks"][sys.argv[1]]["approval"])' "$1") || return
  ./target/release/nativebuild run fixtures/sqlite-web "$1" --approve "$digest"
}
catalog journey
catalog verify
```

Run `catalog preview` to open a read-only server. Visit the printed loopback URL and select **Read a passage**. Stop it with Ctrl+C or `./target/release/nativebuild stop RUN_ID` in another terminal. Each run uses its own snapshot and database. A preview keeps showing its starting snapshot until restarted.

- `journey` checks that a reader cannot write, then creates and publishes a book as an editor. It verifies the final row in SQLite.
- `verify` runs the journey once, then checks six GET requests including a hashed script, a public image and both roles on the editor route. The CLI prints request timings to stderr. Linux and CI remain pending.
- `preview`, `journey` and `verify` choose a free loopback port by default. Pass `--port 8080` to `run` to request a specific port. An occupied port fails without contacting its owner.

See the [SQLite profile contract](docs/design.md#sqlite-web-app) to adapt another trusted application. Run `cargo test --locked` for the regression suite and `python3 tests/measure_sqlite.py` for the [direct comparison](docs/measurement-template.md#sqlite-web-profile).

## Verify a complete local workflow

The [workflow fixture](fixtures/workflow/workflow.mjs) migrates two private SQLite databases, starts and restarts two HTTP services, runs isolated tests and checks worker output. It requires Node 26 and uses built-in modules only. Review the fixture before running this example in a fresh shell. The temporary state directory keeps this trial separate from other queues.

```sh
export NATIVEBUILD_HOME="$(mktemp -d)"
nb="$PWD/target/release/nativebuild"
project=fixtures/workflow
printf '%s\n' '{"scheduler":{"enabled":true,"max_concurrent":1,"max_heavy":1}}' > "$NATIVEBUILD_HOME/config.json"
"$nb" inspect "$project"
approval=$("$nb" inspect "$project" | python3 -c 'import json,sys; print(json.load(sys.stdin)["tasks"]["verify"]["approval"])')
"$nb" run "$project" verify --approve "$approval"
"$nb" history "$project"
"$nb" queue --json
```

Look for `passed` on both `checks.full` and `checks.database`, two tests in `details.workflow_result` and an empty queue. A zero exit from the script with missing tests, extra skips or incorrect output produces `incomplete` and a failing CLI exit. Linux and CI remain pending.

The [v1 adapter](docs/workflow-pilot.md) runs one trusted Node entry point. It checks the report and output in a disposable copy. The code itself has your account's permissions. Keep other workflows on their existing route until their full requirements have been verified.

### Repeat the full workflow

To look for intermittent failures, run the reviewed example four times under one Node process. Use the same shell and project as above. The approval includes the number of runs.

```sh
plan=$("$nb" inspect "$project" --repeat 4)
printf '%s\n' "$plan"
approval=$(printf '%s' "$plan" | python3 -c 'import json,sys; print(json.load(sys.stdin)["tasks"]["verify"]["approval"])')
"$nb" verify "$project" --repeat 4 --approve "$approval"
```

Look for `details.workflow_repetitions` equal to 4. Each run gets a clean copy and a fresh JavaScript worker. NativeBuild checks the report and output bytes before starting the next run. Use individual commands if your program needs a new OS process or the Node main thread. See [worker requirements and the optional standalone Node runtime](docs/workflow-pilot.md#repeat-a-trusted-workflow).

## Watch a source file

Start with the syntax check from [Try it](#try-it). Save an edit to `fixtures/sqlite-web/app.js` and watch for a new run ID and source hash. Stop the watcher with Ctrl+C.

```sh
approval=$("$nb" inspect "$project" | python3 -c 'import json,sys; print(json.load(sys.stdin)["tasks"]["check"]["approval"])')
"$nb" watch "$project" check --approve "$approval"
```

For TypeScript, use a trusted installation of `tsc` on your `PATH` outside the project. This example installs the tested version in a temporary directory if you need it.

```sh
tools=$(mktemp -d)
npm install --prefix "$tools" --ignore-scripts --no-audit --no-fund typescript@5.9.3
export PATH="$tools/node_modules/.bin:$PATH"
approval=$("$nb" inspect "$project" | python3 -c 'import json,sys; print(json.load(sys.stdin)["tasks"]["typecheck"]["approval"])')
"$nb" watch "$project" typecheck --incremental --approve "$approval"
```

Watch approval covers the initial check and subsequent source edits during that session. The watcher can run syntax checks, type checks and the [opt-in Vitest profile](#try-the-vitest-suite). A change to a manifest, lockfile, included JSON file or detected tool identity requires fresh inspection. New edits can cancel an obsolete check. The watcher ignores generated output and never installs dependencies, starts a database or builds the application.

## Check a Next.js project

Use `typecheck` to run the project’s own TypeScript compiler. Use `typecheck-fast` for local feedback with Microsoft’s [native TypeScript compiler](https://github.com/microsoft/typescript-go). The two tasks have separate approvals and caches. Keep your project’s original checks as the release gate. Different compiler versions can produce different diagnostics and exit codes.

NativeBuild recognizes these two complete npm `typecheck` scripts.

```sh
next typegen && tsc --noEmit
next typegen && NODE_OPTIONS=--max-old-space-size=4096 tsc --noEmit
```

Use a trusted project with a standard npm installation, a root `tsconfig.json`, and a lockfile that records the installed Next.js and TypeScript versions. Both tasks run [Next.js type generation](https://nextjs.org/docs/app/api-reference/cli/next#next-typegen-options) in a fresh copy. The 4 GiB Node heap setting applies only to the project compiler. Extra shell steps and npm lifecycle hooks on `typecheck` make the script ineligible.

Install the optional compiler once from the NativeBuild root. This leaves your app’s dependencies unchanged.

```sh
npm ci --prefix tools/typescript --ignore-scripts --no-audit --no-fund
nb=./target/release/nativebuild
project=/absolute/path/to/your/app
"$nb" doctor "$project"
"$nb" inspect "$project"
```

Review the project, particularly its Next.js configuration, installed dependencies and the printed command. Copy the approval for the task you want. Run either command with its own digest.

```sh
"$nb" run "$project" typecheck-fast --approve FAST_DIGEST
"$nb" run "$project" typecheck --approve PROJECT_DIGEST
```

The fast task uses TypeScript 7.0.2. If the CLI lives outside the default Cargo output directory, set `NATIVEBUILD_TYPESCRIPT_ROOT` to the absolute path of `tools/typescript`. Reinspect after edits. Each run regenerates route types and invokes the compiler, even on a cache hit. The final JSON event identifies the compiler and reports preparation, type generation and compiler timings in milliseconds.

**Trust boundary.** The copy links to the project’s existing `node_modules`. Project configuration and dependencies can write there and use your account’s permissions. The [Next.js input rules](docs/design.md#nextjs-type-checks) omit environment files, media and other non-code assets. Check whether your configuration reads those inputs before relying on this profile. These tasks support one-shot runs. See [how to measure a Next.js check](docs/measurement-template.md#nextjs-type-checks) for CPU, RAM and elapsed time.

## Build and test a Next.js app

Application builds and test suites are the [current priority](docs/roadmap.md#d2--application-builds-and-test-suites) before the desktop UI. Start with a trusted npm project that meets the [Next.js type check requirements](#check-a-nextjs-project). Install the project's locked dependencies first. The application commands work from a private copy of those dependencies and never run an install.

```sh
nb=./target/release/nativebuild
project=/absolute/path/to/your/app
"$nb" inspect "$project"
```

Choose a task under `tasks`, review the command and substitute its own `approval` value below. These are independent examples. Run `inspect` again after editing an input.

```sh
"$nb" build "$project" --approve BUILD_DIGEST
"$nb" build "$project" --reuse --approve REUSE_DIGEST
"$nb" run "$project" lint --approve LINT_DIGEST
"$nb" test "$project" --approve TEST_DIGEST --workers 4
"$nb" test "$project" --threads --workers 4 --approve THREADS_DIGEST
"$nb" test "$project" --affected src/example.ts --approve AFFECTED_DIGEST
"$nb" test "$project" --integration --approve INTEGRATION_DIGEST
"$nb" test "$project" --integration --threads --approve INTEGRATION_THREADS_DIGEST --workers 4
"$nb" verify "$project" --approve VERIFY_DIGEST --workers 4
"$nb" verify "$project" --threads --approve VERIFY_THREADS_DIGEST --workers 4
```

| Inspection task | What it runs |
| --- | --- |
| `build` | `next build` or `next build --turbopack`. Requires [standalone output](https://nextjs.org/docs/app/api-reference/config/next-config-js/output) under the default `.next` directory. The finish event gives the path under `NATIVEBUILD_HOME` (default `~/.nativebuild`). |
| `build-reuse` | `build --reuse` can return a previous standalone output after checking the project snapshot, tools, installed dependencies and output. A miss runs the build and records new fingerprints. |
| `lint` | `eslint` or `eslint --max-warnings=0` as declared. |
| `test` | `vitest run` or `vitest run --project unit`. The latter runs only the unit project. The event lists passed, skipped and todo counts. |
| `test-threads` | `test --threads` runs the same selection with isolated Vitest worker threads and a private Node compile cache for this invocation. |
| `test-affected` | [Vitest related](https://vitest.dev/guide/cli.html#vitest-related) for likely local TypeScript changes. Repeat `--affected` for several paths. Shared inputs, missing paths or an empty selection can widen it to the declared test script. Use it for feedback only. |
| `integration` | A fresh PostgreSQL 18 cluster, migrations, an independent check of the migration records and the full `vitest run` command. Skipped tests or pending suites leave this check incomplete. |
| `integration-threads` | The same database setup, migration checks and test selection with isolated Vitest threads. |
| `verify` | Lint, project type generation and TypeScript, tests and a standalone build, in order on one snapshot. Uses integration when supported. Stops at the first failure or incomplete database check. |
| `verify-threads` | Runs the same verification stages. Only the Vitest stage uses the threaded configuration. |

During `verify`, the project compiler saves incremental state for the Next.js build in the same run. Both TypeScript checks still execute. The first run after upgrading creates fresh verification state. The separate `typecheck-fast` compiler keeps its own cache.

Vitest defaults to two workers and accepts one through four. Extra shell steps or lifecycle hooks can make a task ineligible. A project-defined `verify` takes precedence over a generated workflow. Only commands shown by inspection are available.

Use **`--reuse`** for deterministic local builds. The first run builds and fingerprints the output. A hit reports `checks.build = "cached"` and points to the original run's directory. Keep that directory intact. If your build depends on the clock, remote data or files outside the snapshot, use the regular build. Both `build` without flags and `verify` always run Next.js.

Try **`--threads`** against the regular test command before adopting it. Use the approval for the matching `-threads` task from `inspect`. Each run starts with a fresh Node compile cache, runs the selected tests and checks a new report. Some native modules and tests that call `process.chdir()` require separate processes. Use the standard runner for precise V8 coverage. The default commands retain the project's worker pool. You can [compare both verification modes with npm](docs/measurement-template.md#application-builds-and-tests).

For integration, put PostgreSQL 18 `initdb` and `postgres` on a trusted absolute `PATH`. Unset `PG*`, `DATABASE_URL`, `MIGRATION_DATABASE_URL` and `NATIVEBUILD_PGDATA`. This profile expects `pg`, `migrations/*.sql`, a `public.schema_migrations(name)` table and a `db:migrate` script of `node scripts/migrate.mjs` or `node --env-file-if-exists=.env.local scripts/migrate.mjs`. Environment files stay out of the copy. The tests receive a disposable encryption key. The server uses a private Unix socket and stops after the run.

If database tests need a fixed application URL, set `NATIVEBUILD_TEST_ORIGIN` before inspection and keep it set for the approved run. For example, `export NATIVEBUILD_TEST_ORIGIN=http://localhost:3000`. Use HTTP with an explicit port and one of `localhost`, `127.0.0.1`, `[::1]` or `lvh.me`. The latter uses external DNS. The chosen value appears as `APP_URL` in the command and reaches only the database tests. Changing it invalidates their approval. This setting does not start a web server.

**Check the scope before relying on a pass.** Look at `checks` and `details` in the final JSON event. Unit-only verification leaves full and database checks pending. Custom service restarts, live environments, CI jobs and deployments remain separate. Keep the project's release workflow. See [application limits](docs/design.md#application-builds-and-tests) and [how to compare results with npm](docs/measurement-template.md#application-builds-and-tests).

## Build the web fixture

Review the [build script](fixtures/sqlite-web/build.mjs) and [npm lockfile](fixtures/sqlite-web/package-lock.json). Use the `catalog` helper from [Try a SQLite preview](#try-a-sqlite-preview) to run two builds. The first needs access to the public npm registry. The second should report `npm dependencies: cache hit`.

```sh
catalog build
catalog build
"$nb" history "$project"
```

The fixture uses esbuild to bundle and minify the browser script. It fetches the HTML, hashed script and cover image over loopback before the CLI exports the files. Each successful run prints its output directory. The event's `artifact` path is relative to `NATIVEBUILD_HOME`, which defaults to `~/.nativebuild`. The output stays in `builds/RUN_ID/` until you remove it. The preview continues to serve its original source snapshot.

For another trusted project, define a `build` script such as `node build.mjs` that writes regular files to `dist/`. NativeBuild sets `NODE_ENV=production`. Add `"nativebuild": {"install": ["build"]}` to `package.json` to opt that task into a locked npm install. The CLI runs `npm ci` with development dependencies, lifecycle scripts disabled and no executable links. It accepts npm lockfile version 3 with public npm registry tarballs and SHA-2 integrity. Workspaces, private registries, local packages and Git dependencies are unsupported.

NativeBuild caches a successful install per project, manifest, lockfile, platform, tools and install flags. Each task gets its own writable copy of the packages. Editing only application source reuses the install and runs the build again. Run `python3 tests/measure_phase_b.py` with the compiler on your `PATH` for the [save and production build checks](docs/measurement-template.md#automatic-saves-and-production-builds). This test downloads packages into fresh temporary caches.

## Try the Vitest suite

The [second fixture](fixtures/postgres-suite/package.json) runs a small invoice application through Vitest, TypeScript and a separate PostgreSQL integration check. Review the [full command](fixtures/postgres-suite/full.mjs) and [tests](fixtures/postgres-suite) before using this helper. Use the same Node version as the SQLite example. The first full run downloads the locked packages.

```sh
nb=./target/release/nativebuild
suite=fixtures/postgres-suite
"$nb" inspect "$suite"
suite_approval() {
  "$nb" inspect "$suite" |
    python3 -c 'import json,sys; print(json.load(sys.stdin)["tasks"][sys.argv[1]]["approval"])' "$1"
}
"$nb" run "$suite" full --approve "$(suite_approval full)" --workers 2
"$nb" run "$suite" fast --changed leaf.mjs --approve "$(suite_approval fast)"
"$nb" run "$suite" fast --changed pricing/price.mjs --approve "$(suite_approval fast)"
```

- `full` runs the project's `node full.mjs` unchanged. The fixture regenerates route types, checks TypeScript, lints the source, checks installed versions against the lockfile and runs all seven tests. NativeBuild checks the exit status, report freshness and passing test count. The worker count defaults to one. Use `--workers 1` through `--workers 4` on `full` or `fast`.
- `fast` requires the existing install cache. It never invokes npm or receives database settings. Repeat `--changed` to supply multiple project-relative paths. The leaf example runs the matching test first and then asks Vitest for related tests. The pricing example finds three related tests and widens to seven because a computed import can hide a dependency. With no paths the CLI runs all Vitest tests. Even a broad `fast` result leaves full verification pending.

### Run a disposable PostgreSQL check

Use an installation of PostgreSQL 18 with `initdb` and `postgres` in the same directory on your absolute `PATH`. No running service or password is required. Start from a shell without `DATABASE_URL`, `PG*` or `NATIVEBUILD_PGDATA` settings. On Apple Silicon, the following optional setup downloads the tested binaries into a temporary directory.

```sh
pg_tools=$(mktemp -d)
npm install --prefix "$pg_tools" --ignore-scripts --no-audit --no-fund @embedded-postgres/darwin-arm64@18.7.0-beta.19
export PATH="$pg_tools/node_modules/@embedded-postgres/darwin-arm64/native/bin:$PATH"
postgres --version
```

```sh
"$nb" run "$suite" integration --approve "$(suite_approval integration)"
"$nb" history "$suite"
```

Each run creates an empty cluster on a private Unix socket with TCP disabled. The [integration script](fixtures/postgres-suite/integration.mjs) verifies the server identity, applies a migration and checks the invoice total and a database constraint. The CLI stops the server and removes its data after success, failure or cancellation. Missing tools leave the database check `skipped`, the result `incomplete` and the exit code nonzero. Run both `full` and `integration` on the same source hash for complete local evidence.

### Watch both projects

Run `full` once first. Review changes before starting this command. **Watching `fast` authorizes Vitest to execute edited project code for the session.** Use `stop RUN_ID` during an active check to end that project's watcher. Ctrl+C stops both.

```sh
web=fixtures/sqlite-web
web_approval=$("$nb" inspect "$web" | python3 -c 'import json,sys; print(json.load(sys.stdin)["tasks"]["check"]["approval"])')
"$nb" watch "$web" check --approve "$web_approval" --also "$suite" fast "$(suite_approval fast)"
```

The first Vitest run covers the whole suite. Later runs use changes since the last passing snapshot. Each project has independent run IDs and history. By default, clients sharing `NATIVEBUILD_HOME` serialize production builds, full checks, broad Vitest runs and database work. Short checks can still run during those tasks. See the [Phase C measurements](docs/measurement-template.md#vitest-and-postgresql) for the comparison scripts and their limits.

## Measure scheduling overhead

Set `NATIVEBUILD_MEASURE_SCHEDULER=1` for one approved run to get a timing record on stderr. The [measurement guide](docs/measurement-template.md#scheduler-baseline) explains how to distinguish lock overhead, queue wait and execution, and how to compare two release binaries on generated projects.

On macOS, set `NATIVEBUILD_MEASURE_RESOURCES=1` to sample tree CPU, resident memory, live processes, host CPU, memory pressure and swap every 100 ms. The CLI writes [resource measurements](docs/measurement-template.md#native-resource-measurements) to stderr when the command ends. Sampling is off by default.

## Preview scheduler settings

```sh
./target/release/nativebuild scheduler config .
./target/release/nativebuild scheduler config . --task test-threads --workers 2 --priority low
```

The [policy preview](docs/intelligent-task-scheduler.md#3-configuration) combines optional machine settings in `~/.nativebuild/config.json`, project restrictions in `nativebuild.json` and CLI preferences. It reports the source of each value. It leaves project code and the timeline untouched. Use `inspect` to check which tasks the project supports.

## Try the static scheduler

By default, clients in one state directory still serialize heavy jobs with `heavy.lock`. The optional static scheduler queues work before copying sources, installing dependencies or starting a database. It reserves all required resources together and holds the claims through publication and cleanup.

Use a separate state directory for a trial. The first scheduled command upgrades its SQLite timeline to schema 3. Releases that require schema 2 cannot open that timeline. Run these commands from the repository root in a fresh shell.

```sh
export NATIVEBUILD_HOME="$(mktemp -d)"
nb="$PWD/target/release/nativebuild"
cat > "$NATIVEBUILD_HOME/config.json" <<'JSON'
{
  "scheduler": {
    "enabled": true,
    "max_concurrent": 4,
    "max_heavy": 2,
    "max_full_checks": 1,
    "max_per_project": 2,
    "max_priority": "normal",
    "queue": { "policy": "fair", "aging_interval_seconds": 60 }
  }
}
JSON
"$nb" scheduler config . --task build
"$nb" queue --json
```

All participating shells must use the **same absolute** `NATIVEBUILD_HOME`. Use the usual `inspect`, `run`, `build`, `test`, `verify` and `watch` commands on trusted fixtures. A request can wait before any run exists. Check the queue from another shell.

| Command | When to use it |
| --- | --- |
| `nativebuild queue` | List active requests, base priorities and wait reasons. |
| `nativebuild queue --json --watch` | Stream a JSON snapshot on startup and on observed changes. Drop `--watch` for a single snapshot. |
| `nativebuild queue explain REQUEST_ID` | Identify the binding limit and any known blocking requests. |
| `nativebuild queue pause` / `nativebuild queue resume` | Suspend or resume new admissions in this state directory. Active work keeps its slots. |
| `nativebuild queue priority REQUEST_ID normal` | Change a pending request's priority without losing its age or project turn. |
| `nativebuild queue cancel REQUEST_ID` | Cancel a queued request. The waiting CLI exits with code 130. |
| `nativebuild stop RUN_ID` | Stop a task after its run starts. |
| `nativebuild scheduler status [PROJECT]` | Show occupied slots, unreserved capacity and adaptive CPU and memory budgets. |
| `nativebuild scheduler doctor [PROJECT]` | Check policy, ownership and locks. Exit 1 if checks fail. |

Use `--json` on the new controls and diagnostics for scripts. A pause persists across CLI restarts. Waiting deadlines still apply. Upgrade participating clients together before relying on pause. Older clients and unscheduled commands can ignore it.

### Follow a verification or watch session

Scheduled `verify` reserves one slot for all its stages, including cleanup. The scheduler checks the resources each stage needs before work starts. In the run events and history, `details.workflow_id` is the run ID and `details.workflow_stages` lists the stages in order. A failure blocks later stages. Every manual test request still runs separately. An explicit `build-reuse` request can use an already published, validated artifact. Cancelling a waiting request leaves the active build alone.

Scheduled watches keep their place in the queue when you save again. The watcher checks the latest snapshot against the approved scope before starting. Look in `details.watch` for the session, generation and any pending generation it replaced. Several saves can become one generation. An active check cancelled by a newer edit records `details.superseded`. See [workflow behavior](docs/intelligent-task-scheduler.md#6-workflow-behavior).

### Control individual jobs

With the scheduler enabled, `run`, `build`, `test`, `verify`, `watch` and `bench` accept the following options.

| Option | Effect |
| --- | --- |
| `--priority low` | Override the task priority for this invocation under the fair policy. |
| `--queue-timeout 30` | Allow up to 30 seconds for an admission attempt. Use a positive whole number. |
| `--no-wait` | Reserve all potential claims up front. When busy, exit 75 with a reason on stderr and start no work. |

Choose either a timeout or `--no-wait`. A timeout exits 1. A `fast --changed` run with `--no-wait` reserves a heavy slot even when a narrow selection might suffice. That guarantees an empty selection can fall back to the full suite without waiting again. A benchmark with `--no-wait` keeps one reservation for all repetitions. A single watcher applies the option to each edit. Two simultaneous watchers (`--also`) cannot reserve together and reject it up front.

See the [event fields and exit codes](docs/intelligent-task-scheduler.md#7-cli-and-future-desktop-client) and [queue control checks](docs/measurement-template.md#queue-controls).

The default static policy allows one heavy job and one full check. Each full check also uses a heavy slot. Separate heavy jobs can overlap only when they fit all limits and do not claim the same checkout or resource. A project can reduce caps and declare exclusive resources in `nativebuild.json`. Inspect the project again after changing that file.

Use `scheduler.queue.default_timeout_seconds` to bound waiting. Cancellation or timeout before preparation leaves no run in history. After a crash, an existing waiter or the next queue, history, stop or scheduled command checks ownership. Surviving workers keep their claims until they exit. Detached services outside the process group that close inherited descriptors need separate coordination.

Drain all clients before changing modes or switching state directories. To end the trial, confirm the queue is empty and close the trial shell. Keep existing clients on their original state directory. See the [scheduler plan](docs/intelligent-task-scheduler.md) and [benchmarks](docs/measurement-template.md#static-scheduler-benchmarks).

### Choose the queue order

The opt-in scheduler defaults to `fair`. A busy checkout can queue several builds while another checkout uses a free slot. At equal priority the scheduler rotates between projects. Within a project the earliest eligible request goes first. A blocked request keeps its place. Set `scheduler.queue.policy` to `fifo` for strict arrival order, which can leave a slot idle behind a blocked request.

For example, to let interactive type checks go ahead of new builds, put the following in a trusted project's `nativebuild.json` and inspect the project again.

```json
{
  "tasks": {
    "typecheck": { "priority": "normal" },
    "build": { "priority": "low" }
  }
}
```

Priority ranges from `background` through `low` and `normal` to `high`. The machine cap defaults to `normal`. In fair mode a low-priority build reaches normal after 60 seconds with these settings. After another 60 seconds it qualifies for protection against younger conflicting work. Running jobs keep their slots. See [ordering and fairness](docs/intelligent-task-scheduler.md#ordering-and-fairness) for the exact rules and [measurements](docs/measurement-template.md#fair-scheduling).

The `--priority` option on `scheduler config` only previews a value. The same option on an execution command overrides the project default for that invocation. Both live edits and overrides respect `scheduler.max_priority`. FIFO rejects priority changes. Drain the queue before changing its ordering policy or upgrading clients.

## Try adaptive scheduling

Adaptive mode can delay a job when CPU or RAM is scarce. It keeps existing worker counts and never interrupts a running build. Use a separate state directory to try it on macOS.

```sh
export NATIVEBUILD_HOME="$(mktemp -d)"
nb="$PWD/target/release/nativebuild"
cat > "$NATIVEBUILD_HOME/config.json" <<'JSON'
{
  "scheduler": {
    "enabled": true,
    "strategy": "adaptive",
    "max_heavy": 2,
    "cpu": { "reserve_cores": 1, "target_utilization_percent": 85 },
    "memory": { "reserve_mib": 512, "max_usage_percent": 80 },
    "queue": { "default_timeout_seconds": 60 }
  }
}
JSON
"$nb" scheduler config . --task build
"$nb" queue --json
```

Run approved tasks in shells that share this directory. Use `queue --json` to see why a request is waiting. After a run, `history PROJECT` shows the resource estimates and last wait reason under `details.adaptive`.

With missing host readings, the scheduler allows at most one heavy job. A large estimate can keep a job waiting until the timeout. Check the [resource limits and recovery rules](docs/intelligent-task-scheduler.md#cpu-and-memory) before increasing the reserve. To return to static scheduling, drain the queue and set `strategy` to `static`. See the [measured comparison](docs/measurement-template.md#adaptive-scheduling).

## Local checks

| Command | Behavior |
| --- | --- |
| `doctor [PROJECT]` | Report missing tools, numeric version mismatches and unsupported pins. Read the JSON `ok` field for the diagnostic result. |
| `inspect [PROJECT] [--repeat N]` | Read manifests, scripts, lockfiles, CI hints and the source hash without starting any process. Use `--repeat` only to review a repeated v1 workflow. |
| `run PROJECT TASK --approve DIGEST` | Print start and finish events as JSON lines. Forward task output to stderr. Return the task's exit code on normal completion. |
| `build PROJECT --approve DIGEST` | Run an approved production build. [Image builds](#build-a-linux-image) take a platform and output path too. |
| `test PROJECT [--integration] [--threads] --approve DIGEST` | Run the selected test task with its own approval. For a related subset, use `--affected PATH` without either flag. |
| `verify PROJECT [--threads] [--repeat N] --approve DIGEST` | Execute the approved verification workflow. Use either the threaded variant or 2 to 16 repetitions of a v1 workflow. Each option requires its own approval. |
| `watch PROJECT TASK --approve DIGEST [--incremental] [--also PROJECT TASK DIGEST]` | Repeat eligible checks for one or two projects after source changes. See `watchable` in the inspection report. |
| `history [PROJECT]` | Show up to 50 runs, newest first. A successful fast task leaves full, database, Linux and CI checks pending. |
| `stop RUN_ID` | Request cancellation from another terminal using the ID in the start event. The owner stops its process group and returns 130. Ctrl+C also cancels. |
| `bench PROJECT TASK --approve DIGEST [--runs N]` | Repeat syntax or type checks in fresh copies. Report aggregate task and total wall times. Include p95 at 20 or more samples. A failed check aborts the comparison. |

Use trusted absolute `PATH` entries for Node, npm and the optional TypeScript compiler. The CLI skips project-local executables during `PATH` lookup. The [Next.js profile](#check-a-nextjs-project) resolves its package entry points explicitly. For ordinary `check`, `test` and `typecheck` tasks the accepted commands are `node --check file.js`, `node file.js` and `tsc --noEmit`. For `build` use `node file.js`. Node paths may use simple relative subdirectories and `.js`, `.mjs` or `.cjs` files. Benchmarks reject executable scripts and tasks that require installation.

Snapshots exclude `node_modules`, generated output and common secret and database filenames. They reject symlinks in included paths and limit inputs to 100,000 entries and 512 MiB. Installation is opt-in per task. Embedded secrets and concurrent file changes remain risks. The CLI sets a minimal environment and a temporary home. It saves run metadata without task output in `~/.nativebuild/timeline.sqlite3`. Set `NATIVEBUILD_HOME` to an absolute private directory outside the project to override it.

For a `tsc --noEmit` task, add `--incremental` to `run` to reuse compiler state. Each invocation gets its own writable copy. A successful compiler exit updates the local cache in `~/.nativebuild/incremental/`. A failed type check leaves the last successful copy intact. The compiler still checks source edits. Benchmarks use fresh workspaces without this cache.

## Try static packaging

The example creates a data image containing `/index.html` without a web server. Packaging requires no Docker daemon or Linux VM.

```sh
out=$(mktemp -d)
./target/release/nativebuild build example linux/arm64 "$out/image"
cat "$out/image/index.json"
python3 check.py
```

The CLI prints a manifest digest. The new directory contains `oci-layout`, `index.json` and content-addressed blobs under `blobs/sha256/`. The check should report `OK: 4 verified builds, 10 rejections`, followed by local timings. It checks descriptors, the layer, configuration, repeatability and rejected input. It never starts a Linux process.

## Package your own files

```text
nativebuild build CONTEXT linux/arm64|linux/amd64 NEW_OUTPUT_DIR
```

Choose a new output directory outside the context. For static packaging the platform sets image metadata only. The CLI does not compile or inspect executables. If you include one, supply a compatible statically linked Linux binary.

| Instruction | Supported form |
| --- | --- |
| `FROM` | One `FROM scratch` at the start |
| `COPY` | At least one regular file, one source per instruction, absolute file destination, simple ASCII paths |
| `ENV`, `LABEL` | One simple `key=value` pair per line |
| `USER` | Numeric user ID |
| `ENTRYPOINT`, `CMD` | Nonempty JSON arrays of strings |

Use single-line instructions without expansion or parser directives. The writer emits a single uncompressed USTAR layer with zero timestamps, UID and GID. It preserves the low nine file permission bits.

The local writer rejects `RUN`, external base images, multiple stages, ignore files, directory copies, globs and conflicting destinations. It sets the same default `PATH` and working directory as BuildKit. The writer streams the layer to disk and caps total copied data at 512 MiB. Check the [compatibility cases](docs/upstream.md#moby-patternmatcher-and-buildkit) before extending this subset.

## Inspect container dependencies offline

Use the release CLI to find Docker dependencies before choosing how to build or run a project. This command reads files locally. It never launches a worker, VM or credential helper.

```sh
nb=./target/release/nativebuild
"$nb" inspect fixtures/sqlite-web --containers
"$nb" inspect fixtures/postgres-suite --containers --worker apple
```

Read each task's `route` and `blockers`. A `docker_free` value of `false` means the scan found a Docker dependency or you selected Docker. A value of `null` means compatibility is still unknown. Dynamic commands and unreviewed files need further investigation.

To recheck a review, repeat the same command with `--check-plan SHA256`, using its previous `plan_digest`. Changing the scanned inputs or selected worker identity invalidates the digest. The [inventory](docs/containerization.md#nb-34--explain-every-dependency) cannot authorize execution. Use the image planner below for build approval.

## Build a Linux image

Start offline. The planner reads a root `Dockerfile`, resolves local stage dependencies and lists the files eligible for transfer. Without a worker it explains why the build is blocked. External base metadata and inherited instructions may remain unknown until the build.

```sh
nb=./target/release/nativebuild
"$nb" explain fixtures/sqlite-web linux/arm64 --mode auto --target runtime
"$nb" explain fixtures/postgres-suite linux/arm64 --mode auto --target runtime
```

For an ARM64 worker without Docker Desktop, run a Linux ARM64 BuildKit daemon in Apple Container and expose its Unix socket to your account. Install `buildctl` on your Mac. Set `BUILDKIT_SOCKET` to the absolute path of that socket and review the plan.

```sh
buildctl --addr "unix://${BUILDKIT_SOCKET}" debug workers
"$nb" explain fixtures/sqlite-web linux/arm64 --mode auto --target runtime \
  --worker buildkit --socket "$BUILDKIT_SOCKET"
```

Use the same worker and socket for the approved build. A local smoke test built and verified a two-stage ARM64 image with BuildKit 0.35.2 in Apple Container 1.7.1. The direct `--worker apple` path did not produce the requested OCI archive in that setup.

The example below uses Docker Desktop with a running Linux ARM64 engine, Buildx and an OCI-capable default builder. Replace the socket path if yours differs. Review the printed file list, target, worker identity and flags. Copy the `approval` value only if you trust the entire build, including dependency downloads and Linux commands.

```sh
socket="$HOME/.docker/run/docker.sock"
project=fixtures/sqlite-web
"$nb" explain "$project" linux/arm64 --mode auto --target runtime \
  --worker docker --socket "$socket"
```

```sh
approval='replace-with-reviewed-digest'
out=$(mktemp -d)
"$nb" build "$project" linux/arm64 "$out/image" --mode auto --target runtime \
  --worker docker --socket "$socket" --approve "$approval"
"$nb" verify-image "$out/image" linux/arm64
```

- **Routing** defaults to `native-only`. In `auto` the local writer still handles supported static recipes. One approved worker handles the entire complex build. No fallback, push or deployment occurs. Use `--pull` and `--no-cache` on both commands when a reference build requires them.
- **Approval** covers the project path, included names, modes and contents, platform, target, worker identity and build options. Review again after changes. A digest is reproducible and is not a signature. Keep the checkout, CLI tools and endpoint under your control.
- **Inputs** follow ordered ignore rules. `Dockerfile.dockerignore` takes precedence over `.dockerignore`. Common credential, database, test-data and generated paths stay excluded even if a rule includes them. Filename filters cannot detect secrets in source or arbitrary files. The planner rejects links, special files, case collisions, custom syntax directives and unsupported patterns. Limits are 100,000 entries, 64 directory levels and 512 MiB of included files.
- **Workers** use `--worker docker` for Docker Buildx or experimental `--worker buildkit` for buildctl with an explicit Unix socket. Use a separate worker per trust domain. Server caches can be shared by every client of that worker. Both clients use a disposable Docker configuration without your usual registry login. Experimental `--worker apple` requires Linux ARM64, uses Apple Container’s own store and may start a VM. The Docker ARM64 route has also been tested with the Linux fixtures.
- **Verification** accepts a single-platform OCI directory or uncompressed OCI archive. It checks SHA-256 descriptors, platform, layer tar structure and uncompressed layer digests for raw or gzip layers. Unsupported media types, additional images, incomplete output and unexpected entries fail before publication. A successful export prints the manifest digest. Runtime checks are separate.

### Test the Linux fixtures

The [worker comparison guide](docs/measurement-template.md#apple-container-and-standalone-buildkit) covers simulated exports and live comparisons on approved workers. Apple approval now includes the canonical home directory used by its per-user service. Review delegated image plans again after upgrading.

The first command exercises planning with network access denied on macOS. The remaining commands opt in to the selected local Docker engine for the bundled synthetic fixtures only. They pull public dependencies, populate the worker cache and may leave untagged images in its store.

```sh
python3 tests/image_reference.py --offline-bench
python3 tests/image_reference.py --socket "$socket"
python3 tests/phase_d.py --socket "$socket" --fresh
python3 tests/measure_images.py --socket "$socket" --runs 6
```

The [smoke test](tests/phase_d.py) checks both `runtime` targets by manifest digest with networking disabled, a read-only root and writable temporary storage. SQLite checks the production assets, role permissions and a persisted write. PostgreSQL checks native rendering, fonts, a writable cache, a migration, database assertions and a versioned health endpoint. Both containers run as a non-root user and exit after the checks. The test also removes a required file from each image and rejects incorrect versions and architectures.

See the [Linux image measurements](docs/measurement-template.md#linux-images) for comparison methods and remaining limits.

</details>

## Documentation

- [Baseline measurements](docs/measurement-template.md) separate local timings from CI evidence.
- [Phased roadmap](docs/roadmap.md) covers milestones, dependencies and acceptance tests.
- [Containerization and Docker retirement](docs/containerization.md) describes the proposed runtime, Compose support, registry transfers, and migration checks before desktop work.
- [Design notes](docs/design.md) explain the CLI, local checks and Linux workers.
- [Upstream research](docs/upstream.md) links to the source files, compatibility cases and tools behind the plan.
