![NativeBuild](docs/assets/nativebuild.jpg)

# A Docker alternative for coding agents on Apple silicon.

Coding agents run the same checks all day, often several at once on one Mac. NativeBuild runs those checks straight on macOS, without starting a container for each one. When you do need Linux, it builds and runs ARM64 images through Apple Container, so Docker Desktop can stay closed.

Agents connect over MCP. They can inspect, build, test and manage services, but you approve every run and every change. NativeBuild is an experimental Rust CLI for macOS on Apple silicon.

[Install](#install) · [Compare with Docker](#benchmarks) · [Try it](#try-it) · [Connect your agent](#install-for-a-coding-client) · [Run a Linux image](#run-a-verified-image-on-apple-silicon) · [Start a Compose stack](#start-and-stop-a-local-stack)

## Install

Open a terminal in your project and run:

```sh
curl -fsSL https://raw.githubusercontent.com/hkhz-97/NativeBuild/main/install.sh | bash
```

The [script](install.sh) downloads the latest release, checks it and puts the command in `~/.local/bin`. Install it once for all your projects. The script then looks for Claude Code, Codex, Cursor and OpenCode, and gives each one it finds the skills and the MCP server. Claude Code and Cursor get both as a plugin. Restart those clients afterward.

You need an Apple silicon Mac. The script does not use `sudo`. The release has an ad hoc signature and is not notarized by Apple.

- **Projects.** NativeBuild works in the Git project in which you open the client. For Cursor, or to reach a second project from the same session, end the command with `bash -s -- --project DIR`.
- **Update.** Run the same command again.
- **Command only.** End the command with `bash -s -- --no-agents`.
- **Build it yourself.** End the command with `bash -s -- --build`. This needs Apple's command line tools and [Rust](https://rustup.rs).

### Approve what your agent runs

Clients can inspect a project right away. Before they can run anything, open a second terminal and keep this running:

```sh
nativebuild approve
```

Ask your agent to run the tests. The second terminal shows the project, the command and what it writes. Type `y` and Enter to allow that one request. Any other answer refuses it.

To answer less often, choose a mode once in your own terminal. It applies to all your projects and running clients:

```sh
nativebuild mode checks
```

| Mode | What runs without asking |
|-|-|
| `ask` (default) | Nothing |
| `checks` | Tests, type checks and builds in a copy of the project |
| `bypass` | Everything, including stopping containers and deleting volumes |

In `checks`, anything else still needs the approval window. `nativebuild mode` shows the current mode and `nativebuild mode ask` goes back. Checks run your project's code with your permissions, so use `checks` and `bypass` only with projects you trust.

### Run an existing Compose file

For a local database or other development services, run this in the folder with your `compose.yaml` or `docker-compose.yml`. It needs [Apple Container](https://github.com/apple/container/releases/latest) instead of Docker:

```sh
nativebuild compose start
```

It shows the services and asks once. Then it pulls missing images, starts one small VM per service in dependency order and waits for the health checks. Your app connects to the same port as before, for example `localhost:5432`.

```sh
nativebuild compose status
nativebuild compose stop
nativebuild compose stop --delete-volumes
```

`stop` keeps your data. `--delete-volumes` asks before it deletes anything. The volumes are separate from Docker's, so a database starts empty the first time. Stop the Docker version first, because both use the same port.

- **Supported.** Images, environment values and env files, ports, named volumes, read-only folders, health checks, dependencies and one-time jobs such as migrations.
- **Different from Docker.** Ports open on `127.0.0.1` only. `restart` and `container_name` are ignored, so run `compose start` again after a reboot. New volumes start empty and belong to root.
- **Refused, with a reason.** `build`, writable folders from your Mac, `privileged`, internal networks, `extends` and YAML anchors.

This is for development. It pulls images by tag and gives services internet access. For verified, offline images use [`nativebuild up`](#start-and-stop-a-local-stack). Agents can use it from the shell, but not yet through MCP.

### Uninstall

```sh
curl -fsSL https://raw.githubusercontent.com/hkhz-97/NativeBuild/main/install.sh | bash -s -- --uninstall
```

This removes the command, skills, plugins and MCP entries. Your projects and the history in `~/.nativebuild` stay.

## Benchmarks

NativeBuild finished first in every paired run in this table. All of them ran on one Apple M5 with 16 GiB of memory, Docker Engine 29.9.2 and other work in progress.

| Same work on both sides | Docker | NativeBuild | Less time | NativeBuild first |
| --- | ---: | ---: | ---: | ---: |
| [One Node check after an edit](docs/benchmarks.md#node-checks-on-macos-and-in-docker) | 239.8 ms | **109.5 ms** | 54% | 24 of 24 |
| [Four agents checking at once](docs/benchmarks.md#node-checks-on-macos-and-in-docker) | 628.5 ms | **173.3 ms** | 72% | 24 of 24 |
| [Disposable PostgreSQL 18 workflow](docs/benchmarks.md#postgresql-on-macos-and-in-docker) | 6.82 s | **3.28 s** | 52% | 4 of 4 |

Times are medians. Docker starts a new container for each check and removes it afterward. NativeBuild's time includes the review and a private copy of the project. The database workflow creates a cluster, migrates it, restarts it, tests four copies and cleans up.

**Where Docker wins.** `docker exec` in a container that is already running took 55.5 ms for one check and 112.5 ms for four, which beats NativeBuild. Once the database connections were open, Docker also ran the SQL tests faster in three of four runs. NativeBuild saves the time spent creating, starting and removing containers. It doesn't make your code run faster.

Docker Compose is also much faster at running a stack. [Starting PostgreSQL and a web server](docs/benchmarks.md#a-small-stack-on-apple-container-and-docker-compose) took 1.0 s with Docker Compose and 6.6 s with NativeBuild, which boots a virtual machine for each service.

<details>
<summary>Compared with npm, direct Node and other schedules</summary>

[How does NativeBuild compare with npm and direct Node?](docs/benchmarks.md#nativebuild-versus-npm-and-direct-node) On the bundled Next.js app, NativeBuild finished full verification ahead of npm on five of six edits and ahead of direct Node on two. A retained test session beat fresh launches on all six edits. When Vitest also stayed warm, each runner won three.

| Local workload | Baseline | NativeBuild | Median time saved |
| --- | ---: | ---: | ---: |
| [Two builds and a SQLite check](docs/measurement-template.md#concurrent-and-isolated-results) | Single lock · 653.98 ms | Three slots · 268.42 ms | **58.96%** |
| [Four checks on Homebrew Node](docs/measurement-template.md#direct-node-and-repeated-workflows) | Four launches · 464.7 ms | One launch · 273.6 ms | **41.1%** |
| [Four builds across two worktrees](docs/measurement-template.md#measured-queue-order) | FIFO · 790.0 ms | Fair queue · 556.9 ms | **29.5%** |

These macOS fixtures measure different things. Three slots used 105.6 MiB more peak memory. Repeating checks used 20.4 MiB more. The fair queue used the same two slots and finished first in all 20 pairs with a blocked writer.

The [local CI example](docs/measurement-template.md#reference-workflow-comparison) took a median 122.8 ms with NativeBuild’s static scheduler and 114.3 ms with direct Node on warm runs. See [Vitest](docs/measurement-template.md#full-suite), [PostgreSQL](docs/measurement-template.md#disposable-database) and [CPU and memory under load](docs/measurement-template.md#measured-adaptive-admission).

On a small Next.js app, [`build --in-place`](#build-and-test-a-nextjs-app) beat stock `npm run build` on **17 of 24 edits**. It saved a paired median of **63 ms (5.0%)**, including inspection and publication. Both commands recompiled each edit. This option requires a trusted, writable checkout. The default isolated build took longer than npm in its own trial. See the [cache comparison, CPU and memory measurements](docs/benchmarks.md#in-place-nextjs-builds).

For lint, type generation, TypeScript and Vitest, [an approved preflight session](#keep-typescript-warm-during-preflight) beat fresh direct Node on **21 of 24 edits** and npm on **23 of 24**. On the [273-module fixture](docs/benchmarks.md#preflight-session-with-273-modules), the paired median savings were 19.0% and 32.6% respectively. The compiler stays loaded between requests. Median idle RSS was 209.5 MiB. Production builds and database checks remain separate.

[Full verification on a small trusted checkout](docs/benchmarks.md#repeated-verification-of-a-trusted-checkout) ran lint, type generation, TypeScript, all 16 tests and a fresh production build. With matching worker and compile-cache settings, NativeBuild beat npm on **24 of 24 edits** and saved a paired median of **738 ms (15.7%)**. It beat direct Node on 8 edits. The paired median against Node was 70 ms slower, with a 95% interval that included zero.

For a [failed TypeScript check followed by a repaired production build](docs/benchmarks.md#failed-type-checks-and-repaired-production-builds), one-shot NativeBuild finished ahead of npm in six of six cycles on reused checkouts and four of six on fresh copies. It beat direct Node in three of six cycles in each comparison. These local runs included lint, type generation, type checking, six Vitest tests and a standalone Next.js build after repair. [Repeat the comparison](docs/measurement-template.md#compare-a-failed-type-check-and-repaired-production-build) on the bundled app.

The experimental [verification session](#keep-typescript-warm-during-verification) reported the type error first on five of six edits against direct Node and all six against npm. It also had the lowest median time through the repaired build. Direct Node used less total active time across the run. The [full results](docs/benchmarks.md#keeping-typescript-warm-through-production-builds) show substantial variation on a busy machine. A [later comparison between NativeBuild releases](docs/benchmarks.md#compiler-memory-during-production-verification) reduced the compiler’s peak memory on all six repairs. The peak for the whole process tree varied in both directions.

On the [bundled six-test app](docs/benchmarks.md#export-freshness-and-vitest-timings), NativeBuild beat npm on **24 of 24 edits** in each of two independently shuffled comparisons. The paired median savings were **830 ms (18.6%)** and **822 ms (18.0%)**. On the latest run the build stage beat direct Node on 22 edits. Complete verification beat direct Node on 13 edits in each run. Both 95% intervals for the complete comparison with direct Node included zero. The [complete project workflows](docs/roadmap.md#nb-21--verify-coverage-and-speed-before-desktop-work) still need qualification.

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

In a [two-CPU trial with 12 TypeScript edits](docs/benchmarks.md#production-builds-on-the-same-edits), NativeBuild cut median build time from 2.57 to 2.49 s. npm finished in 1.19 s. Parallel dependency checks and cleanup saved time at the cost of higher peak CPU.

</details>

</details>

## What it replaces

| With Docker | With NativeBuild |
| --- | --- |
| `docker run` for a test | [An approved task](#try-it) in a private copy on macOS |
| `docker build` | [A verified ARM64 image](#build-a-linux-image) built by Apple Container, BuildKit or Docker |
| `docker run` for a Linux image | [One Apple Container VM per container](#run-a-verified-image-on-apple-silicon) |
| `docker compose up` | [`nativebuild compose start`](#run-an-existing-compose-file) for development, or [a reviewed local stack](#start-and-stop-a-local-stack) with health checks, a private network and [one-service replacement](#replace-one-stack-service). Services [find each other by name](#start-and-stop-a-local-stack) |
| Named volumes | [Volumes with verified backup and restore](#keep-service-data-across-restarts) |
| `docker push` and `docker pull` | [Approved registry transfers](#transfer-an-image) |

It adds what several agents on one Mac need. They share a [queue](#try-the-static-scheduler) that caps heavy jobs and lets independent work start while another project waits. Repeated checks can keep [Vitest](#keep-vitest-warm-between-edits) and [TypeScript](#keep-typescript-warm-during-preflight) loaded between edits.

It also catches a case that Docker misses. If a file changes but keeps its size and modification time, plain `docker buildx build` [put the old file in the image](docs/benchmarks.md#verified-image-builds-with-docker-and-buildkit) in our tests. NativeBuild built the new one.

**What it doesn't replace yet.** NativeBuild runs on Apple silicon only and starts ARM64 images only. The Compose support covers a [subset of the format](#preview-a-compose-stack-offline). It has not been tested on a clean Mac with Docker removed. See [the remaining work](docs/containerization.md).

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

## Discover installed commands

Use the release CLI to check what an installation supports before preparing a project.

```sh
target/release/nativebuild capabilities --json
target/release/nativebuild inspect fixtures/sqlite-web
```

The first command reads the installed parser without opening a project, probing tools or creating scheduler state. It writes one JSON document with `schema_version`, `binary_version`, `fingerprint` and `commands`. Require schema `1`. Cache the catalog by fingerprint, since builds with the same package version can expose different commands.

Each command has a tokenized `path` (empty for the root), an `id`, aliases, arguments, possible effects, task families and usage rules. Argument positions start at one. Flags include their dashes. A null `arity.max` means unbounded. Defaults, allowed values and inclusive numeric range bounds are strings. Parse range bounds as integers to preserve 64-bit IDs. Repeatability describes what the parser can collect. Runtime rules can be stricter, as with the single extra project allowed by `watch --also`. The CLI enforces the final combination of arguments.

Use argument IDs to resolve `conflicts`, `requires` and `required_unless` within the same command. An argument marked `last` follows a literal `--`. For sessions, `session_modes` lists the argument IDs that select each mode. An empty list selects the default. For example, `test-session --isolated --file test/cart.test.mjs` selects `isolated-files`.

The second command checks eligibility for this checkout. Only a current project plan supplies approvals. Index suggestions and catalog entries grant no permission to execute a task.

The [route check](docs/measurement-template.md#check-agent-route-coverage) compares this catalog with disposable project inspections and the planned agent integration. A pending route is a roadmap assignment. Only a covered route has a verified skill reference, tool schema and behavior test.

### Pilot local discovery

Point the [entry skill](skills/nativebuild/SKILL.md) at a trusted release. Run the helper from this repository to plan a check on an authorized checkout. It never approves or runs the proposed command.

```sh
export NATIVEBUILD_BIN="$PWD/target/release/nativebuild"
python3 -I -B skills/nativebuild/scripts/plan.py "$PWD/fixtures/sqlite-web" --full
```

For MCP, configure a local stdio client to launch that executable with `mcp --root /canonical/checkout`. Supply each authorized checkout with a separate `--root`. Omit all roots for catalog access only. With several roots, each project call must include its exact configured path. Restart after updating the executable or moving a checkout.

This pilot implements the [2025-11-25 MCP lifecycle](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle). It offers five read-only tools. `nativebuild_discover` reports the catalog identity. Pass it a tool name to read every option of that tool, because the initial list shows only common fields. `nativebuild_inspect` lists eligible tasks and any task-specific source hashes. `nativebuild_affected_tests` suggests files for an edit. `nativebuild_events` with `watch` follows later edits and returns the newest suggestion. Omit `watch` to stop. `nativebuild_history` returns the last five runs as snapshots. Discovery never runs project code, probes executable versions or repairs queue state.

The [local execution pilot](docs/agent-integration.md#nb-53--run-a-reviewed-project-task) adds `nativebuild_diagnose`, `nativebuild_run_task`, `nativebuild_test`, `nativebuild_verify` and `nativebuild_build`. These return a review only until [an approval window](#approve-what-your-agent-runs) is open. A digest alone cannot authorize a run. A host with its own reviewer can set `NATIVEBUILD_MCP_REVIEW_SOCKET` to a private socket instead, as [the example host](tools/review_mcp.py) does. Review the inputs, writes and commands before allowing a request. Even a disposable copy runs project code with your permissions.

Use a distinct `request_key` for each intended run. Retry the same request with the same key on the same connection. Use `nativebuild_request` to poll or cancel its handle. After a disconnect, check history before retrying. Keys and handles expire with the connection.

[`nativebuild_session`](docs/agent-integration.md#nb-54--reuse-warm-sessions) keeps a test, preflight or verification session open between edits. Submit each edit with the same options and a new `request_key`. Every request needs its own host decision. A session closes on expiry, disconnect or cancellation of a finished handle. The default idle limit over MCP is 120 seconds so that a session outlasts the host decision.

[`nativebuild_watch`](docs/agent-integration.md#nb-55--follow-edits-without-duplicate-jobs) reruns one watchable check after later edits under a single approval. Pass a project path and task in `also` to include a second project, which needs its own decision. A reply marks the latest result as `current` only while it matches the newest source seen. Changing the task definition ends the watch.

`nativebuild_queue` lists shared work. Set `watch` to wait for a change. Reading the queue also releases requests whose owner has exited, as the CLI does. Paths outside the configured roots appear as `other`. [`nativebuild_queue_control`](docs/agent-integration.md#nb-56--coordinate-concurrent-agents) explains why a request waits. Its `cancel`, `priority`, `pause` and `resume` actions, and `nativebuild_stop` for an active run, each need a separate host decision. A pause affects every project in that state directory and lasts until someone resumes it. Cancel your own work through its handle instead. `nativebuild_scheduler` reads slots, diagnostics and policy previews. Its `rebalance` action [proposes a live-test split](#rebalance-live-test-files) and starts no tests.

`nativebuild_bench` repeats one syntax or type check after a host decision that shows the repetition count. A batch that stops early returns `incomplete` and no timings. `nativebuild_compose` [previews a stack offline](#preview-a-compose-stack-offline). It returns the start order, blockers and required approvals. Name `services` to include their settings. A preview starts nothing and grants no permission.

`nativebuild_image` covers local images. Its `inventory`, `explain` and `verify` actions only read. `build` needs a host decision that shows the files, worker, socket and new output directory. Nothing is pushed. To verify a finished image, start the server with its parent directory as an extra `--root`. Apple Container, Docker Engine and standalone BuildKit all passed live trials over MCP.

`nativebuild_container` manages one-shot guests, checkout services and named volumes. `nativebuild_stack` starts, replaces and tears down a [local stack](#start-and-stop-a-local-stack). The `recover` action of `nativebuild_compose` finishes an interrupted replacement. Reads need no decision. Every change needs its own host decision and is refused if the plan has changed since the review. Services keep running after the client disconnects. Guest output is redacted, shortened and marked as untrusted. Deleting a volume always needs a separate request. Interactive guest commands stay in the CLI. These tools passed simulated tests and one [live check with Apple Container](docs/benchmarks.md#live-containers-volumes-and-stacks-over-mcp) over MCP.

### Install for a coding client

The [install script](#install) does this for every client it finds. To do it yourself, `nativebuild agent install` adds the skills and a local MCP entry to Claude Code, Codex, Cursor or OpenCode. First move the release binary outside every checkout you plan to authorize. The first command is a dry run that prints each file and an approval digest. The second applies exactly that change.

```sh
nativebuild agent install codex --current-project
nativebuild agent install codex --current-project --approve DIGEST
nativebuild agent status
```

Use `claude-code`, `codex`, `cursor` or `opencode`. `upgrade` replaces the installed version with the running binary's version and keeps its checkouts. `uninstall` removes only what was added. Both print a dry run first. Each command refuses to overwrite manual edits or a `nativebuild` server that you added yourself. A failed change restores the earlier installation. After an interruption, repeat the command.

| Client | Skills and server | Shared configuration | Tried live |
| --- | --- | --- | --- |
| Claude Code 2.1.358 | One plugin in `~/.claude/skills/nativebuild` | None | Install, discovery, connection, removal |
| Codex 0.180.0 | `~/.codex/skills/nativebuild` | One block in `config.toml` | Install, skill and server listing, removal |
| Cursor | One plugin in `~/.cursor/plugins/local/nativebuild` | None | No |
| OpenCode 1.19.6 | `~/.config/opencode/skills/nativebuild` | One member in `opencode.json` | Install, skill and server listing, removal |

`CLAUDE_CONFIG_DIR` and `CODEX_HOME` are honored. Restart the client after a change. Remove remembered tool approvals for this server before uninstalling from Codex.

**An installation cannot run checks by itself.** Every run and change stays `review_only` until you allow it in [`nativebuild approve`](#approve-what-your-agent-runs) or choose another mode. Any program that runs as you could imitate that window or change the mode. They stop an agent that only has these tools, not one with full access to your shell.

For short CLI calls on **macOS 15 or newer**, you can build a separate release that defers initialization of the background index frameworks until the code needs them. Use Apple's linker with `-delay_framework` support. Pass the version to the final linker only so build-time plugins keep their host settings. The normal Cargo build keeps its original deployment target.

```sh
cargo rustc --release --locked --bin nativebuild --target-dir target/macos15 -- \
  -C link-arg=-mmacosx-version-min=15.0 \
  -C link-arg=-Wl,-no_fixup_chains,-delay_framework,CoreServices,-delay_framework,CoreFoundation
target/macos15/release/nativebuild capabilities --json
```

See the [final build checks](docs/benchmarks.md#final-macos-15-build-and-mac-mini-workflow) for startup time, host load and workflow results on two Mac minis.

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

### Review and run in one command

The bundled workflow can start two export workers while its services start. Use the same shell as above to request two workers and review the plan in one CLI process.

```sh
"$nb" verify "$project" --workers 2 --approve -
```

Check the source hash, command, Node identity, worker count and expected tests in the first JSON line. To run the command, paste the exact `tasks.verify.approval` digest and press Enter. To decline, press Ctrl+C. NativeBuild waits for approval before joining the queue and checks the snapshot again before launch.

The workers receive their database paths only after both tests pass. Other [v1 workflows](docs/workflow-pilot.md#review-a-worker-budget) must implement the worker budget themselves. See the [single-run results](docs/benchmarks.md#single-workflow-history) for comparisons against ordinary Node and Node with the same worker budget.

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

## Suggest tests in the background

Run the read-only index in a second terminal and keep editing. It streams JSON lines and stops with Ctrl+C. Try the bundled fixture first. No dependencies need to be installed in the fixture.

```sh
target/release/nativebuild index fixtures/quick-app --watch
```

For a single lookup, name one or more files relative to the project root.

```sh
target/release/nativebuild index fixtures/quick-app --changed src/cart.mjs
```

The example suggests `test/cart.test.mjs` and `test/shipping.test.mjs`. With `--watch`, edits accumulate from startup. Reverting a file removes it from the change list. Paths supplied with `--changed` stay in the list. Restart to reset the baseline.

| Index output | What to do |
| --- | --- |
| `ready` with `selection: files` | Review the suggested `tests`. Pass each path to [a selected test run](docs/measurement-template.md#check-one-existing-test-file) with `--file`. |
| `ready` with `selection: full` | Run the declared suite. The index could not narrow the change. |
| `ready` with `selection: none` | There are no changed files to suggest tests for. |
| `unavailable` or a stopped watcher | Discard the previous suggestion. A running watcher retries after another change or its next scan. |

On macOS the listener reuses unchanged file hashes and imports in memory. Look at `files_read` and `bytes_read` to see how much content it reread. It still checks file metadata on every scan. Startup and large directory changes can use two readers. The scheduled full reread runs every 30 seconds with one reader. See [edit timings](docs/benchmarks.md#incremental-background-index) and [startup and idle costs](docs/benchmarks.md#background-index-startup-and-full-scans).

The index never runs project code, installs dependencies or approves a task. Suggestions can miss runtime dependencies. Compare `source_hash` with the inspected application task and obtain its normal approval. Keep the full suite for release decisions. See [how it works](docs/design.md#background-test-index) and [resource measurements](docs/benchmarks.md#background-index-and-successful-vitest-edits).

## Reuse a private test workspace

For repeated checks of a trusted Next.js app, start an experimental foreground session. Each approved request launches Vitest in a private copy. The session can keep verified source and dependencies between runs.

```sh
target/release/nativebuild test-session . --isolated --file test/cart.test.mjs --workers 4
```

Replace the example path with an existing test. Repeat `--file` for more files, or omit it to run the declared suite. The selection stays fixed until you quit. A file selection only counts toward `checks.fast`.

1. Type `inspect` and review the command, file list, source hash and worker count.
2. Type `run DIGEST` using the `approval` value from that review. Wait for the terminal JSON event.
3. Use a fresh `inspect` and approval for each repeat. Enter `quit` to remove the private copies. Idle sessions exit after 30 seconds by default.

Check `details.source_reused` and `details.modules_reused` separately. Every request gets fresh reports and a private temporary home. Project code still runs with your user permissions. For a single check use `nativebuild test`. See [how reuse works](docs/design.md#isolated-vitest-sessions) and the [application measurements](docs/benchmarks.md#reusing-isolated-test-workspaces).

## Keep Vitest warm between edits

For repeated full-suite tests in a trusted, writable Next.js checkout, start a foreground session. Replace `.` with the project path if you are running the binary from the NativeBuild repository.

```sh
target/release/nativebuild test-session . --workers 2 --idle-seconds 30
```

1. Type `inspect` and press Enter. Read the JSON review, including the project, source hash, worker count and command.
2. If you approve, type `run DIGEST` using the review’s `approval` value in place of `DIGEST`. Read the terminal JSON event for the result.
3. Edit the source and repeat from `inspect`. Each review replaces the last one. Its approval works once, even when the files stay the same.
4. Type `quit` to release the host. End of input or 30 seconds waiting for a command also closes the session. Choose 1–300 seconds and 1–4 workers.

After a passing run, edit just one test file and approve the next run. When the [session can compare both snapshots](docs/design.md#approved-vitest-sessions), it puts that file first in Vitest’s queue. Every test still runs. After a failure, Vitest keeps its usual order so a previously failing test stays near the front. [See how this affects first failure and completion times](docs/benchmarks.md#first-failure-after-editing-one-test-file).

A failed assertion leaves the session available for a repair. Check the final event for **each** run. A normal session exit only confirms shutdown. Ctrl+C or `nativebuild stop RUN_ID` cancels active work and ends the session. An invalid approval, changed checkout during execution or changed configuration requires a fresh session.

This opt-in path runs all tests in place with isolated threads and a local Node compile cache. It requires the regular in-place checks, npm, a plain `"test": "vitest run"` script without hooks, Vitest pinned and installed at 4.1.12, and a top-level Vite installation. Workspaces and custom Vite or Vitest configurations are unsupported. Keep installed dependencies fixed and quit before reinstalling. The host retains memory between edits and never starts a run on its own.

See [session lifetime and limitations](docs/design.md#approved-vitest-sessions) and [warm rerun measurements](docs/benchmarks.md#warm-vitest-reruns). With [282 extra imports](docs/benchmarks.md#rechecking-approved-session-inputs), the two checkout checks together took about 2 ms at the median. Sending the checkout path once [saved about 40 ms per edit](docs/benchmarks.md#compact-vitest-session-requests) on a 1,845-file fixture that previously exceeded the message limit. A [larger allowance for open files](docs/benchmarks.md#rechecking-large-vitest-worktrees) then saved another 20–23 ms per passing edit on that fixture. The CLI closes these files at the end of each request. On a [2,101-file checkout](docs/benchmarks.md#vitest-transform-reuse-above-2048-inputs), using the 256 KiB message limit in place of a fixed file count saved about 40 ms per warm edit.

On a nested checkout of the same size, [four concurrent readers on macOS](docs/benchmarks.md#reader-concurrency-in-approved-vitest-sessions) reduced peak sampled CPU by 30% compared with six readers. The median paired edit finished 5.61 ms sooner. The flat checkout showed no clear speed gain. Vitest’s manual rerun still returned results sooner.

## Check a Next.js project

Use `typecheck` to run the project’s own TypeScript compiler. Use `typecheck-fast` for local feedback with Microsoft’s [native TypeScript compiler](https://github.com/microsoft/typescript-go). The two tasks have separate approvals and caches. Keep your project’s original checks as the release gate. Different compiler versions can produce different diagnostics and exit codes.

On Apple silicon with at least ten logical CPUs available, NativeBuild uses [eight V8 background workers](docs/benchmarks.md#node-startup-and-compiler-workers) for the project's TypeScript compiler when the scheduler is off. This can raise peak CPU use. Scheduled jobs keep Node's default pool. The Vitest worker count is independent.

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

Application builds and test suites are the [current priority](docs/roadmap.md#d2--application-builds-and-test-suites) before the desktop UI. Start with a trusted npm project that meets the [Next.js type check requirements](#check-a-nextjs-project). Install the project's locked dependencies first. The application commands never install packages. By default they work from a private copy of those dependencies.

```sh
nb=./target/release/nativebuild
project=/absolute/path/to/your/app
"$nb" inspect "$project"
```

Choose a task under `tasks`, review the command and substitute its own `approval` value below. These are independent examples. Run `inspect` again after editing an input.

```sh
"$nb" build "$project" --approve BUILD_DIGEST
"$nb" build "$project" --reuse --approve REUSE_DIGEST
"$nb" build "$project" --reuse-compiler --approve COMPILER_DIGEST
"$nb" run "$project" lint --approve LINT_DIGEST
"$nb" run "$project" knip --approve KNIP_DIGEST
"$nb" test "$project" --approve TEST_DIGEST --workers 4
"$nb" test "$project" --threads --workers 4 --approve THREADS_DIGEST
"$nb" test "$project" --file test/cart.test.mjs --approve FILES_DIGEST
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
| `build-reuse-compiler` | `build --reuse-compiler` runs Next.js on each request. It can reuse a validated private SWC package on eligible Apple silicon systems. |
| `build-in-place` | `build --in-place` recompiles in a writable checkout using its installed packages and local caches. It exports a separate standalone artifact. |
| `lint` | `eslint` or `eslint --max-warnings=0` as declared. |
| `knip` | Run an installed, locked Knip on an isolated copy when the declared script is exactly `knip`. It checks for unused code and dependencies. |
| `test` | `vitest run` or `vitest run --project unit`. The latter runs only the unit project. The event lists passed, failed, skipped and todo counts when a fresh report agrees with the process exit. |
| `test-in-place` | `test --in-place` runs the declared Vitest selection in a trusted, writable checkout with its own approval. No build or database runs. |
| `test-in-place-compile-cache` | `test --in-place --compile-cache` reruns the same suite with a persistent Node compile cache. It needs a separate approval. |
| `test-in-place-compile-cache-threads` | `test --in-place --compile-cache --threads` runs the declared suite with isolated Vitest threads and the checkout’s Node compile cache. The plan lists the failure preview when it applies. |
| `test-in-place-compile-cache-threads-native-imports` | Add `--native-imports` to the trusted thread command to request Node’s native ESM imports for compatible suites. This experimental mode has its own approval. |
| `test-threads` | `test --threads` runs the same selection with isolated Vitest worker threads and a private Node compile cache for this invocation. |
| `test-files` | Use `--file PATH` once per Vitest file. The CLI requires a matching report from the requested files and keeps the declared unit project when present. A missing file, an ambiguous filter or an empty result stops the check. It never falls back to the full suite. |
| `test-files-in-place-compile-cache-threads` | Select one or more files with isolated threads and a persistent Node compile cache in a trusted, writable checkout. Only `checks.fast` can pass. |
| `test-affected` | [Vitest related](https://vitest.dev/guide/cli.html#vitest-related) for likely local TypeScript changes. Repeat `--affected` for several paths. Shared inputs, missing paths or an empty selection can widen it to the declared test script. Use it for feedback only. |
| `integration` | A fresh PostgreSQL 18 cluster, migrations, an independent check of the migration records and the full `vitest run` command. Skipped tests or pending suites leave this check incomplete. |
| `integration-threads` | The same database setup, migration checks and test selection with isolated Vitest threads. |
| `verify` | Lint, project type generation and TypeScript, tests and a standalone build, in order on one snapshot. Uses integration when supported. Stops at the first failure or incomplete database check. |
| `verify-threads` | Runs the same verification stages. Only the Vitest stage uses the threaded configuration. |
| `verify-in-place` | Runs lint, type generation, TypeScript, Vitest and a fresh standalone build in a trusted checkout. Available only for generated non-database verification. |

If a project requires Knip, run it as a separate approved step alongside `verify`. A successful verification event covers only the stages in its inspection. Compare Knip with `npm run knip` on the same files before relying on it. Configurations that read Git metadata or other files outside the snapshot can behave differently.

During `verify`, the project compiler saves incremental state for the Next.js build in the same run. Both TypeScript checks still execute. The first run after upgrading creates fresh verification state. The separate `typecheck-fast` compiler keeps its own cache.

Vitest defaults to two workers and accepts one through four. Extra shell steps or lifecycle hooks can make a task ineligible. A project-defined `verify` takes precedence over a generated workflow. Only commands shown by inspection are available.

For repeat edits in a **trusted, writable checkout**, stop the dev server and any other writers first. Review `tasks.build-in-place` in the inspection result. Use its separate approval only if you accept changes to the checkout.

```sh
"$nb" build "$project" --in-place --approve IN_PLACE_DIGEST
```

This mode runs Next.js on every request. It can change `.next`, `next-env.d.ts`, installed packages and other files, even on failure. It refuses standard production dotenv files at the project root. Node stores compiled code in `.next/cache/nativebuild-node`. Keep that cache private to trusted builds. [See the measured costs and limits](docs/benchmarks.md#in-place-nextjs-builds). Omit the flag for an isolated build. The flag cannot be combined with `--reuse` or image builds.

For tests alone, review `tasks.test-in-place`. **Tests may change source files, installed packages and caches, even on failure.** Stop other writers first. Use the separate approval only for a trusted checkout. The default `test` command still runs in isolation.

```sh
"$nb" test "$project" --in-place --workers 2 --approve TEST_IN_PLACE_DIGEST
```

This [test mode](docs/benchmarks.md#vitest-without-a-production-build) runs the declared `vitest run` or `vitest run --project unit` suite. It refuses standard root dotenv files. Read project files from the checkout. `HOME` and `TMPDIR` point to a private directory that holds the test report and a subset of the project files. The CLI rechecks approved inputs after success. It leaves changes on disk. A successful test leaves full verification and database checks pending. Projects declaring migrations, a NativeBuild workflow or SQLite are ineligible. Omit `--integration`, `--affected` and `--file`. In-place threads require `--compile-cache` and a separate approval.

For repeated edits in a trusted checkout, review `tasks.test-in-place-compile-cache` and use its own approval. Node can reuse bytecode under `.next/cache/nativebuild-node`. Keep that directory private to trusted runs. Vitest still runs every time. The first run can take longer. Omit `--compile-cache` and use the ordinary `test-in-place` approval to avoid writing this cache.

```sh
"$nb" test "$project" --in-place --compile-cache --workers 2 --approve TEST_IN_PLACE_COMPILE_CACHE_DIGEST
```

You can also review the full plan and run the test in one process. This [saves a CLI launch](docs/benchmarks.md#inline-vitest-review-and-startup) on each edit.

```sh
"$nb" test "$project" --in-place --compile-cache --workers 2 --approve -
```

Check the command and source hash in the first JSON line. To approve, enter the displayed `tasks.test-in-place-compile-cache.approval` digest followed by Enter. Without `--compile-cache`, use `tasks.test-in-place.approval`. Press Ctrl+C to decline. The CLI waits for your reply before joining the queue. It rejects a stale digest during preparation.

If the suite supports worker threads, try this [measured option](docs/benchmarks.md#isolated-vitest-threads-in-a-trusted-checkout). It starts a new Vitest process each time. The workers use separate JavaScript environments and share the process. Tests can still change files in the checkout.

```sh
"$nb" test "$project" --in-place --compile-cache --threads --workers 2 --approve -
```

Review `tasks.test-in-place-compile-cache-threads` and enter its own approval digest. To return to the project’s worker pool, omit `--threads` and review the new plan. Use separate processes for tests that call `process.chdir()` or rely on native modules that cannot run in worker threads.

To rerun one file in a trusted checkout, review `tasks.test-files-in-place-compile-cache-threads`. Its approval permits file selection on the inspected source. Enter its digest when prompted. Repeat `--file` for additional files.

```sh
"$nb" test "$project" --file test/cart.test.mjs --in-place --compile-cache --threads --approve -
```

This [selected run](docs/measurement-template.md#check-one-existing-test-file) never retries the entire suite. Tests can change your working files. For an isolated copy, omit all three mode flags and use the `test-files` approval from `inspect`.

For a suite that Node can import directly, try the [native import comparison](docs/measurement-template.md#compare-native-vitest-imports). The experimental option requires an eligible trusted checkout with the exact script `vitest run` and locked Vitest 4.1.12.

```sh
"$nb" test "$project" --in-place --compile-cache --threads --native-imports --workers 4 --approve -
```

Review `tasks.test-in-place-compile-cache-threads-native-imports`. Vitest receives `--experimental.viteModuleRunner=false`. This changes how tests load code. Check the same test identities, failures and skips with the ordinary command first. Keep ordinary threads when the suite relies on Vite transforms, plugins or aliases. Omit `--native-imports` and review the regular thread plan to switch back.

This experimental mode now prints one `NB_FAIL` line to stderr as soon as Vitest reports a failed test case. It contains a JSON array with the relative file, test title and first error message. Treat it as a preview. The full suite continues, and the final report and exit code still determine the result. Inspect the new command before approving it. Previous native-import approvals expire. The private reporter added one Node bytecode cache entry per invocation in the [fixture measurements](docs/benchmarks.md#time-to-the-first-failed-assertion). The ordinary test modes are unchanged.

For the same checkout access across verification, review `tasks.verify-in-place` and use its own approval. All five commands share the checkout lock and Node compile cache. NativeBuild keeps the test report in a private snapshot, refuses standard development, test and production dotenv files, and rechecks the approved inputs after each successful command. A changed input blocks publication. The runner leaves checkout edits in place, including edits made by failing scripts.

```sh
"$nb" verify "$project" --in-place --workers 2 --approve VERIFY_IN_PLACE_DIGEST
```

This option runs the declared local test selection. When the project selects unit tests, the database and full-suite checks stay pending. It cannot run with `--threads` or `--repeat`. Use the default isolated verification for supported database workflows. See the [verification comparison protocol](docs/measurement-template.md#application-builds-and-tests).

Use **`--reuse`** for deterministic local builds. The first run builds and fingerprints the output. A hit reports `checks.build = "cached"` and points to the original run's directory. Keep that directory intact. If your build depends on the clock, remote data or files outside the snapshot, use the regular build. Both `build` without flags and `verify` always run Next.js.

Use **`--reuse-compiler`** for frequent edits that must produce a new isolated build. Check that `inspect` offers `tasks.build-reuse-compiler` and use its own approval. Each request copies the installation, runs Next.js and publishes a new artifact. It skips the lookup and fingerprinting of previous build outputs. The compiler package can be read-only for that command. If the private slot is busy, the build uses its fresh copy. This mode cannot be combined with `--reuse`, `--in-place` or an image build.

On Apple silicon, the `build-reuse` approval may also describe a private read-only SWC package. A cache miss still runs Next.js. The event reports `details.swc_restored` when the protected compiler path was available. This is separate from reusing a finished build. Each installation can retain one compiler package in the [private state directory](docs/design.md#application-builds-and-tests).

Try **`--threads`** against the regular test command before adopting it. Use the approval for the matching `-threads` task from `inspect`. Isolated snapshots use a fresh Node compile cache. The in-place thread option retains the checkout cache. Both paths run the selected tests and check a new report. Some native modules and tests that call `process.chdir()` require separate processes. Use the standard runner for precise V8 coverage. The default commands retain the project's worker pool. You can [compare both verification modes with npm](docs/measurement-template.md#application-builds-and-tests).

For integration, put PostgreSQL 18 `initdb` and `postgres` on a trusted absolute `PATH`. Unset `PG*`, `DATABASE_URL`, `MIGRATION_DATABASE_URL` and `NATIVEBUILD_PGDATA`. This profile expects `pg`, `migrations/*.sql`, a `public.schema_migrations(name)` table and a `db:migrate` script of `node scripts/migrate.mjs` or `node --env-file-if-exists=.env.local scripts/migrate.mjs`. Environment files stay out of the copy. The tests receive a disposable encryption key. The server uses a private Unix socket and stops after the run.

If database tests need a fixed application URL, set `NATIVEBUILD_TEST_ORIGIN` before inspection and keep it set for the approved run. For example, `export NATIVEBUILD_TEST_ORIGIN=http://localhost:3000`. Use HTTP with an explicit port and one of `localhost`, `127.0.0.1`, `[::1]` or `lvh.me`. The latter uses external DNS. The chosen value appears as `APP_URL` in the command and reaches only the database tests. Changing it invalidates their approval. This setting does not start a web server.

**Which checks use Docker?** NativeBuild starts the supported Next.js and Vitest commands on the host. Its database adapter runs local PostgreSQL 18. Project scripts can start their own services. A full workflow that recreates a container, builds an image or starts another Docker service still needs Docker for those steps. The [comparison protocol](docs/measurement-template.md#application-builds-and-tests) records them separately.

On the [disposable PostgreSQL fixture](docs/benchmarks.md#postgresql-on-macos-and-in-docker), the native workflow finished sooner in all four paired runs. Docker ran the SQL phase faster in three. The Docker comparison used a fresh container and a separate `docker exec` for each connection to keep networking disabled. Persistent databases and published ports have different costs.

**Check the scope before relying on a pass.** Look at `checks` and `details` in the final JSON event. Unit-only verification leaves full and database checks pending. Custom service restarts, live environments, CI jobs and deployments remain separate. Keep the project's release workflow. See [application limits](docs/design.md#application-builds-and-tests) and [how to compare results with npm](docs/measurement-template.md#application-builds-and-tests).

### Check a trusted app before building

The experimental `preflight-in-place` task runs ESLint, Next.js type generation, the project TypeScript compiler and the declared Vitest suite with one approval. It leaves the production build, database, Linux, CI and full verification pending.

```sh
"$nb" inspect "$project"
"$nb" scheduler config "$project" --task preflight-in-place
"$nb" run "$project" preflight-in-place --workers 2 --approve PREFLIGHT_DIGEST
```

Review `tasks.preflight-in-place` and substitute its own approval digest. This task requires supported, hook-free lint, typecheck and test scripts, installed dependencies and a trusted checkout. It respects `vitest run --project unit`. A custom workflow, a conflicting script or a database migration prevents discovery.

To inspect and run in one process, use the following command.

```sh
"$nb" run "$project" preflight-in-place --workers 2 --approve -
```

The CLI prints the inspection as one JSON line. Review the command and inputs, then enter the exact `tasks.preflight-in-place.approval` value followed by Enter. NativeBuild waits without holding a scheduler slot or locking the checkout. After approval it checks the current source, tools and digest again. A changed input can invalidate the approval. Scripts that already supply a digest can keep using the separate commands.

**Only approve independent checks.** ESLint and Vitest run in the live checkout in that order. Their code can change files and installed dependencies. Next.js and TypeScript use a private source copy linked to those same dependencies. Type generation writes to the copy, so tests must work without freshly generated types in the checkout. Use isolated tasks when tools can change each other’s inputs or you cannot account for their writes.

Inspect again after upgrading. The approval now covers a private Node bytecode cache for the TypeScript compiler. NativeBuild keeps this cache under its state directory, separate from the checkout and keyed by the project, tools and configuration. Failed checks can leave bytecode there. Only a successful preflight can replace the last good TypeScript build information. Every run still launches all four tools unless an earlier step fails or the run stops.

With the static scheduler, `task.preflight_overlap` tells you whether the type check can run alongside lint and tests. Other configurations run serially. [Capacity and resource claims](docs/intelligent-task-scheduler.md#6-workflow-behavior) still apply. The result includes `details.overlap`, individual durations and Vitest counts. A failed prerequisite stops the workflow. Review skips and pending checks before proceeding.

Preflight checks `next-env.d.ts` and `.next/types/routes.d.ts` after type generation and again before saving compiler state. Each must be a nonempty regular file with one link, at most 32 MiB. A replaced or changed declaration fails the type check and leaves the prior compiler state intact. This check covers those two files only. The checkout and installed dependencies still require trust.

Preflight and isolated ESLint runs disable ESLint's automatic Node bytecode cache because the temporary directory is deleted after every run. In-place verification retains its checkout cache. See the [preflight comparison with npm and direct Node](docs/benchmarks.md#inline-preflight-and-disposable-lint-bytecode) and the [isolated database comparison](docs/benchmarks.md#lint-and-database-verification-after-a-type-error).

For an exact `vitest run` script on Vitest 4.1.12, preflight adds `--no-cache` when the root has no Vite or Vitest configuration, `pnpm-workspace.yaml` or manifest workspaces. Inspect again to approve the changed command. This leaves [test results in installed dependencies](docs/benchmarks.md#preflight-without-vitest-result-writes) untouched. Vitest runs the full suite without using prior failures or durations to order files, so the first reported failure can change. When Vitest starts, `details.vitest_no_cache` records whether NativeBuild supplied the flag. Configured projects and `--project unit` keep their own behavior. The flag cannot prevent writes by project code.

NativeBuild opens the JSON report relative to its original private directory. It rejects replaced directories, symlinks, multiply linked files, reports larger than 32 MiB and changes to report size or timestamps detected during reading.

On macOS, preflight can keep some source files open for the duration of a run. Every validation still walks the checkout and hashes the file contents. When a file changes or the process has too few file descriptors available, preflight opens files again as needed. For larger projects, NativeBuild can split cleanup of its private copy across two threads. Both finish before the final event. See the [273-module comparison](docs/benchmarks.md#preflight-on-273-typescript-modules). To investigate compiler delays, [trace TypeScript on a disposable project](docs/measurement-template.md#separate-typescript-startup-from-program-creation).

For development, [compare TypeScript dependency paths](docs/measurement-template.md#compare-typescript-dependency-paths) or [measure a retained compiler](docs/measurement-template.md#compare-a-retained-typescript-compiler) on the disposable fixture. The [session results](docs/benchmarks.md#typescript-sessions-and-dependency-paths) cover compilation alone. The one-shot command starts a new compiler for each preflight.

## Keep TypeScript warm during preflight

For a series of edits in a trusted checkout, the experimental `preflight-session` command keeps TypeScript loaded between approvals. Each request still runs the [preflight checks](#check-a-trusted-app-before-building) on the current source. This requires an eligible `preflight-in-place` task, a local installation of `typescript@5.9.3` and stable dependencies. Stop the session before installing packages or changing configuration.

```sh
target/release/nativebuild preflight-session . --workers 4 --idle-seconds 30
```

1. Enter `inspect` on its own line. Review the project, command, source hash, worker count and in-place access in the JSON reply.
2. Enter `run DIGEST` using the `approval` value from that reply. A new review replaces the previous approval, even with identical source. One-shot approvals cannot authorize a session request.
3. Wait for the running and terminal JSON events. Check the terminal `status` for each request. A failed type check can leave the session open for a repair. Session exit alone does not tell you whether the checks passed. After each edit, start again with `inspect`.
4. Enter `quit` or close stdin when done. The default idle timeout is 30 seconds. Set `--idle-seconds` from 1 to 300. During a run, Ctrl+C or `nativebuild stop RUN_ID` cancels the request and ends the session.

The compiler can hold hundreds of MiB while idle. The scheduler slot and checkout lock are free between runs. If a tool or configuration changes, start a new session. For an unsupported compiler or a single check, review and approve `target/release/nativebuild run . preflight-in-place --workers 4 --approve -` separately. NativeBuild never automatically retries a failed command.

See [session lifetime and restrictions](docs/design.md#approved-preflight-sessions), [timing and memory](docs/benchmarks.md#approved-preflight-sessions) and [how to reproduce the comparison](docs/measurement-template.md#compare-approved-preflight-sessions).

If TypeScript fails while tests are running, NativeBuild stops the other work before returning the final event. On macOS it can now finish early when the process group contains only its exited leader. This shortens the [wait after a diagnostic](docs/benchmarks.md#returning-after-a-preflight-type-error) in that case. The session can still accept a new review after the repair.

## Keep TypeScript warm during verification

For repeated edits to a trusted Next.js app, try the experimental `verify-session` command. It requires an eligible `verify-in-place` task and local `typescript@5.9.3`. The command writes to the checkout, including `.next`. Use a disposable copy if these writes could interfere with your work.

```sh
target/release/nativebuild verify-session . --workers 2 --idle-seconds 30
```

Enter `inspect` and review the command, source hash, workers and checkout access. Check that the task is `verify-in-place` and `verify_session` is true. Enter `run DIGEST` with the approval from that review. Wait for the terminal JSON event and check its `status`. Every edit needs a new review, including a repair after a failed type check.

Each request runs lint, generates types and checks TypeScript. On success it runs the project's selected Vitest suite, builds with Next.js and publishes a new artifact. An error in the project check stops the request before tests and build. A later error in Next.js also blocks publication. The last successful export remains available.

To reuse the project compiler for the second type check inside a compatible Next.js build, opt in when starting the session.

```sh
target/release/nativebuild verify-session . --workers 2 --share-typescript --idle-seconds 30
```

Look for `share_typescript: true` in the review. This experimental mode uses a temporary Node preload for the pinned Next.js 16.5.1 Turbopack launcher. It keeps both type checks and leaves installed packages untouched.

When the optional scheduler is disabled, the first approved request loads the installed TypeScript module while `next typegen` runs. Lint must pass first. The project check waits for successful generation and validation. If generation fails, NativeBuild stops the new compiler and a retry needs fresh approval. Look for `details.compiler_preloaded: true` after a successful overlap. Later requests reuse the compiler. See the [startup comparisons](docs/benchmarks.md#loading-typescript-during-type-generation).

On supported builds, Next.js asks the retained compiler to resolve `tsc --showConfig` again after tests. Check `details.next_show_config` for `shared`. On successful builds, `details.next_typescript` reports `shared` for the retained compiler or `stock` for the standard path. Omit the flag if the resolved configuration exceeds 16 MiB or if you need the standard launcher throughout.

See [repeated cold starts](docs/benchmarks.md#repeated-cold-verification-and-nextjs-configuration) and the [complete verification comparison](docs/benchmarks.md#sharing-the-compiler-during-verification) for timings, CPU and memory.

To try isolated Vitest threads, add `--threads` with or without compiler sharing. This experimental option requires Vitest 4.1.12 and a plain `vitest run` test script. Use it only with tests that support worker threads. Check for `pool: "threads"` in the review and `details.pool` when tests run. The whole suite runs on each successful type check. Omitting the flag keeps the project's usual Vitest pool.

```sh
target/release/nativebuild verify-session . --workers 2 --share-typescript --threads
```

If your tests and their dependencies run directly in Node, you can also try native imports. This experimental option requires `--threads`. It bypasses Vite’s module runner, so keep the usual loader for suites that rely on Vite transforms, aliases or plugins.

```sh
target/release/nativebuild verify-session . --workers 4 --share-typescript --threads --native-imports
```

Check for `native_imports: true` in the review and `details.native_imports` when tests run. Changing the loader requires a new session and approval. The [246-test comparison](docs/benchmarks.md#expanded-vitest-verification) measures worker count, pool and loader separately.

For a trusted installation, add `--prime-vitest` to [prepare Vitest bytecode](docs/benchmarks.md#preparing-vitest-bytecode-during-type-generation) during the first approved type generation. This experimental option requires all three flags below.

```sh
target/release/nativebuild verify-session . --workers 4 --share-typescript --threads --native-imports --prime-vitest
```

Look for `prime_vitest: true` in the review. **Approval lets a separate Node process run the installed Vitest Node API module and its dependencies before type checking finishes**, even if the check later fails. It uses the checkout's Node compile cache. The test suite still waits for passing type checks and runs in fresh isolated workers. A preparation failure ends the session. Check `details.vitest_primed` for successful preparation. The optional scheduler disables this extra process. Omit the flag to keep the usual startup order.

Only the CLI and the TypeScript host stay open between requests. Enter `quit` when done. The [preflight session controls](#keep-typescript-warm-during-preflight) also apply here. Stop before changing dependencies or configuration. For one check, review and approve `target/release/nativebuild run . verify-in-place --workers 2 --approve -`. The [larger verification comparison](docs/benchmarks.md#verification-with-a-larger-typescript-graph) covers both pools, full cycles, CPU and memory.

The verification compiler uses an 8 MiB V8 semi-space limit. This setting applies only to the retained TypeScript process. In [six paired repairs](docs/benchmarks.md#compiler-memory-during-production-verification), its median sampled peak fell from 257 to 211 MiB. The other processes accounted for most of the memory at the build peak. The compiler-only repeat was slower on four of six edits.

For a [quick check on the disposable app](docs/measurement-template.md#profile-one-verification-session), run `python3 -B tests/measure_verify_recovery.py --session-only`. It checks cold and warm builds, a type error and its repair. The report shows how much memory the Next.js parent and its descendants used at the sampled build peak. Add [`--next-timings`](docs/measurement-template.md#time-the-nextjs-build-phases) to see time spent in Turbopack, Next.js type checking, page data collection, static generation and standalone packaging.

To [time the two TypeScript calls inside Next.js](docs/measurement-template.md#separate-the-two-typescript-calls-inside-nextjs), add `--next-typescript` to `--session-only`. This diagnostic instruments only the disposable copy and includes the phase report. To compare fresh and retained compiler processes without a production build, [replay the Next.js compiler command](docs/measurement-template.md#replay-the-nextjs-compiler-command).

See [how the compiler and checkout interact](docs/design.md#approved-verification-sessions), [timing and idle memory](docs/benchmarks.md#keeping-typescript-warm-through-production-builds) and [how to reproduce the comparison](docs/measurement-template.md#compare-approved-verification-sessions).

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

For a Next.js build with real migrations, run the [quick database verification](docs/measurement-template.md#time-isolated-verification-with-postgresql) with the tools below. It checks a cold build and an edit, with a new private cluster for each. The separate `full` and `integration` commands below exercise the PostgreSQL suite fixture.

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

### Compare independent jobs on three Macs

The [distributed workflow experiment](docs/measurement-template.md#compare-independent-jobs-on-three-macs) compares serial execution, local parallel execution and the same number of slots across three Apple Silicon Macs. Any participating Mac with a prepared checkout and trusted SSH access to the other two can coordinate a run. Every Mac runs the same worker. Normal CLI commands stay local.

The experiment uses a bundled fixture and temporary SSH sessions. Add `--runtime-cache` to reuse verified copies of Node and NativeBuild on each participating Mac. The [measurements](docs/benchmarks.md#shared-runtime-policy-on-three-macs) include the cost of setup and cleanup.

Use [`--adaptive-only`](docs/measurement-template.md#choose-where-to-run-independent-jobs) for a standalone fixture run. It estimates whether opening SSH connections could pay off, then assigns work using current CPU, load, memory and communication costs. Use `--adaptive` to run the [matched comparison](docs/benchmarks.md#adaptive-job-placement-on-three-macs) against local parallel execution and an equal split.

Add [`--background`](docs/measurement-template.md#monitor-capacity-during-a-session) to either mode to sample capacity during the session. Each Mac keeps a recent reading in memory and stops sampling when the session ends. See the [placement times and idle cost](docs/benchmarks.md#background-capacity-monitoring).

Use [`--workload mixed`](docs/measurement-template.md#mix-typescript-builds-and-node-tests) to combine strict TypeScript builds, Node test suites and SQLite checks. In the [three-Mac comparison](docs/benchmarks.md#mixed-typescript-builds-and-tests-across-macs), the MacBook alone finished 12 batches sooner after startup costs. The three Macs finished 24 batches 2.29 seconds sooner with background placement. Connection costs varied between sessions.

With `--adaptive-only --workload mixed` the experiment can [start locally and add peers](docs/measurement-template.md#check-when-to-contact-other-macs) if two slow batches suggest the remaining work could cover setup. Completed jobs stay complete. Use `--admission local` to keep the entire run on this Mac. See the [standalone comparisons](docs/benchmarks.md#choosing-when-to-contact-other-macs) for the effect of changing load.

The [Next.js application check](docs/measurement-template.md#verify-nextjs-builds-across-macs) compares three independent copies of the bundled app. Each job runs lint, type checking, Vitest, a production build, an edit and a rebuild. The worker serves and checks both exports.

Add [`--dependency-cache`](docs/measurement-template.md#reuse-verified-nextjs-dependencies) to this check to keep one verified `node_modules` archive per Mac (398.4 MiB). Each session still receives fresh source files. [Cache reuse](docs/benchmarks.md#verified-nextjs-dependency-reuse-across-macs) avoids repeated transfers. The worker now uses APFS clones when available and verifies the private copy and extracted files.

In [two sessions with the updated worker](docs/benchmarks.md#faster-dependency-restoration-across-macs), distributing six independent jobs saved 7.44 and 1.40 seconds including setup and cleanup. Controller load varied considerably. These measurements cover the bundled app with populated caches. Ordinary builds stay local.

Use [`--admission auto`](docs/measurement-template.md#choose-where-to-run-nextjs-jobs) on the application check to run one placement. It estimates the benefit before opening SSH, then checks the peers' capacity and caches. Standalone runs require a prepared local installation and never upload dependencies. Use `--admission local` or `--admission fleet` for controls. In the [final comparison](docs/benchmarks.md#automatic-placement-of-nextjs-jobs), automatic placement saved 8.61 seconds over local execution for six jobs. It missed a faster split for three jobs.

The [Vitest pilot](docs/measurement-template.md#split-selected-vitest-files) runs approved project files locally in one or three groups. Only the bundled public suite can use the two peers. [In the first trial](docs/benchmarks.md#selected-tests-on-one-and-three-macs), one four-worker task beat three local two-worker groups on a real application. Direct Node and npm were both faster. The public suite also finished sooner locally once setup and cleanup were included.

Add [`--stage-timings`](docs/measurement-template.md#split-selected-vitest-files) to a local project trial to separate preparation, queue wait, execution and synchronous cleanup. In [six paired comparisons](docs/benchmarks.md#isolated-application-workspaces) with 2,594 tests, the updated workspace code saved a median of 212 ms outside the test stage. Four complete commands improved. Direct Node and npm still had lower median times.

## Preview scheduler settings

```sh
./target/release/nativebuild scheduler config .
./target/release/nativebuild scheduler config . --task test-threads --workers 2 --priority low
```

The [policy preview](docs/intelligent-task-scheduler.md#3-configuration) combines optional machine settings in `~/.nativebuild/config.json`, project restrictions in `nativebuild.json` and CLI preferences. It reports the source of each value. It leaves project code and the timeline untouched. Use `inspect` to check which tasks the project supports.

## Rebalance live test files

If your runner already isolates a state-changing scenario and has at least two other workers, it can ask NativeBuild for a faster split. `scheduler rebalance` reads one JSON document from stdin and returns a plan. The runner decides whether to use it. The command starts no tests, reads no project files and takes no scheduler slots. Existing checks keep their current behavior.

```sh
./target/release/nativebuild scheduler rebalance <<'JSON'
{
  "version": 1,
  "plan": {
    "scenario": "scenario",
    "lanes": [["orders", "invoices", "returns"], ["credits"]],
    "serial": ["cleanup"],
    "together": [["orders", "invoices"]]
  },
  "history": {
    "success": true, "scenario": "scenario", "scenario_ms": 10, "serial": ["cleanup"],
    "lanes": [
      {"overhead_ms": 1, "files": [["orders", 30], ["invoices", 30], ["returns", 30]]},
      {"overhead_ms": 1, "files": [["credits", 10]]}
    ]
  }
}
JSON
```

Here `returns` moves to the worker running `credits`. The estimated parallel phase falls from 91 to 61 ms. The scenario keeps its own worker, `orders` stays before `invoices`, and `cleanup` still runs alone at the end.

Pass the current file list in `plan` every time. Use timings from a successful run of that split or omit `history`. Apply the returned `plan.lanes` only within the runner's existing worker budget. Preserve approvals, dependencies, health checks and exact coverage. A skipped lane has no files. The [input and fallback rules](docs/intelligent-task-scheduler.md#opt-in-live-test-rebalancing) describe when NativeBuild keeps the original plan. With only one ordinary worker, skip the call to avoid [unnecessary planning time](docs/benchmarks.md#opt-in-cli-rebalancing).

For Vitest, [check the proposed file selections](docs/measurement-template.md#check-vitest-worker-selections) on a trusted disposable copy before running the suite. Vitest can match more files than a runner intended. The checker verifies each worker separately. It loads the project configuration but runs no tests.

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
| `nativebuild queue explain REQUEST_ID` | Identify the binding limit, blocking requests and services holding a required resource. |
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

Choose either a timeout or `--no-wait`. A timeout exits 1. When the scheduler knows what blocked admission, stderr includes the reason, for example `Scheduler queue timeout (memory_reserve)`. SQLite waits at most five seconds for a lock. If that limit interrupts a longer admission attempt, stderr reports `Scheduler lock wait failed (scheduler_lock)` and the SQLite error.

A `fast --changed` run with `--no-wait` reserves a heavy slot even when a narrow selection might suffice. That guarantees an empty selection can fall back to the full suite without waiting again. A benchmark with `--no-wait` keeps one reservation for all repetitions. A single watcher applies the option to each edit. Two simultaneous watchers (`--also`) cannot reserve together and reject it up front.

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
| `inspect [PROJECT] [--repeat N] [--workers N]` | Read manifests, scripts, lockfiles, CI hints and the source hash without starting any process. For v1 workflows, review either a repeat count or a worker budget. |
| `run PROJECT TASK --approve DIGEST` | Print start and finish events as JSON lines. Forward task output to stderr. Return the task's exit code on normal completion. |
| `preflight-session PROJECT` | [Review each preflight](#keep-typescript-warm-during-preflight) and reuse TypeScript between requests. |
| `verify-session PROJECT` | [Review each verification](#keep-typescript-warm-during-verification) and keep TypeScript loaded through production builds. |
| `run PROJECT preflight-in-place --approve -` | [Review the preflight](#check-a-trusted-app-before-building) on stdout and approve it on stdin before the two run events. |
| `build PROJECT --approve DIGEST` | Run an approved production build. [Image builds](#build-a-linux-image) take a platform and output path too. |
| `build PROJECT --in-place --approve DIGEST` | Run a Next.js production build directly in a [trusted checkout](#build-and-test-a-nextjs-app) with the separate `build-in-place` approval. |
| `test PROJECT [--integration] [--threads] --approve DIGEST` | Run the selected test task with its own approval. For a subset in an isolated copy, use `--file PATH` or `--affected PATH` without either flag. |
| `test PROJECT --file PATH --in-place --compile-cache --threads --approve DIGEST` | Run an advisory selection with the `test-files-in-place-compile-cache-threads` approval. Repeat `--file` for more paths. Use `--approve -` for inline review. |
| `test PROJECT --in-place [--workers N] --approve DIGEST` | Run the declared Vitest suite in a [trusted checkout](#build-and-test-a-nextjs-app) with the separate `test-in-place` approval. Use `--approve -` for inline review. |
| `test PROJECT --in-place --compile-cache [--workers N] --approve DIGEST` | Run the suite with Node bytecode caching and the `test-in-place-compile-cache` approval. Use `--approve -` for inline review. |
| `test PROJECT --in-place --compile-cache --threads --native-imports [--workers N] --approve DIGEST` | Request native ESM imports with the dedicated approval. Use `--approve -` for inline review. |
| `test PROJECT --in-place --compile-cache --threads [--workers N] --approve DIGEST` | Use isolated Vitest threads with the `test-in-place-compile-cache-threads` approval. Use `--approve -` for inline review. |
| `verify PROJECT [--threads] [--repeat N] [--workers N] --approve DIGEST` | Execute the approved verification. For v1 workflows, choose 1 to 4 workers or 2 to 16 repetitions. Each choice requires its own approval. Use `--approve -` for [inline review](#review-and-run-in-one-command). |
| `verify PROJECT --in-place [--workers N] --approve DIGEST` | Execute generated non-database verification in a [trusted checkout](#build-and-test-a-nextjs-app) with the separate `verify-in-place` approval. |
| `index PROJECT [--changed PATH] [--watch]` | [Suggest Vitest files](#suggest-tests-in-the-background) for specified paths or live edits. Repeat `--changed` to include multiple paths. |
| `watch PROJECT TASK --approve DIGEST [--incremental] [--also PROJECT TASK DIGEST]` | Repeat eligible checks for one or two projects after source changes. See `watchable` in the inspection report. |
| `history [PROJECT]` | Show up to 50 runs, newest first. A successful fast task leaves full, database, Linux and CI checks pending. |
| `stop RUN_ID` | Request cancellation from another terminal using the ID in the start event. The owner stops its process group and returns 130. Ctrl+C also cancels. |
| `bench PROJECT TASK --approve DIGEST [--runs N]` | Repeat syntax or type checks in fresh copies. Report aggregate task and total wall times. Include p95 at 20 or more samples. A failed check aborts the comparison. |

Use trusted absolute `PATH` entries for Node, npm and the optional TypeScript compiler. The CLI skips project-local executables during `PATH` lookup. The [Next.js profile](#check-a-nextjs-project) resolves its package entry points explicitly. For ordinary `check`, `test` and `typecheck` tasks the accepted commands are `node --check file.js`, `node file.js` and `tsc --noEmit`. For `build` use `node file.js`. Node paths may use simple relative subdirectories and `.js`, `.mjs` or `.cjs` files. Benchmarks reject executable scripts and tasks that require installation.

Snapshots exclude `node_modules`, generated output and common secret and database filenames. They reject symlinks in included paths and limit inputs to 100,000 entries and 512 MiB. Installation is opt-in per task. Embedded secrets and concurrent file changes remain risks. The CLI sets a minimal environment and a temporary home. It saves run metadata without task output in `~/.nativebuild/timeline.sqlite3`. Set `NATIVEBUILD_HOME` to an absolute private directory outside the project to override it.

For a `tsc --noEmit` task, add `--incremental` to `run` to reuse compiler state. Each invocation gets its own writable copy. A successful compiler exit updates the local cache in `~/.nativebuild/incremental/`. A failed type check leaves the last successful copy intact. The compiler still checks source edits. Benchmarks use fresh workspaces without this cache.

## Fast development checks

For everyday edits, run the bundled workflow on your Mac. It exercises two SQLite databases, service restarts, two workers, a rejected approval, a failing assertion and a successful recovery. It uses private temporary directories and needs no Docker, npm install or client checkout.

```sh
python3 -B tools/quick_check.py
python3 -B tools/quick_check.py --compare
```

The first command incrementally builds the local debug CLI with Cargo offline. On a new checkout, run `cargo fetch --locked` once first. The comparison adds direct Node and offline npm on the same inputs and reports elapsed time, CPU and RSS.

On an Apple M5, a [ready debug check](docs/benchmarks.md#fast-development-checks) took **1.36 s**, or **3.07 s** with comparison. A Rust edit that needed recompilation took **5.99 s**. These are individual developer checks with local dependencies.

For a [focused Vitest check](docs/measurement-template.md#focused-vitest-check), run `python3 -B tools/quick_check.py --app --tests --in-place`. It checks failure, skipped tests, todo and recovery on a disposable copy without building Next.js. The [measured check](docs/benchmarks.md#vitest-without-a-production-build) took **2.62 s** including setup and cleanup, or **7.02 s** with `--compare` for npm and direct Node. Omit `--in-place` to exercise the default isolated mode.

Add [`--repeat-failure`](docs/measurement-template.md#time-the-first-failed-assertion) to the in-place check to see when the first assertion becomes visible on a second failing edit. The table shows the test title, assertion message, Vitest summary and command exit separately. Use [`--repeat-failure 6 --compare`](docs/measurement-template.md#compare-repeated-failing-edits) to run six more edits in one setup. Each runner takes every position twice. The summary shows median times, paired differences and sampled CPU and memory.

To [measure the time around Vitest](docs/measurement-template.md#separate-vitest-startup-and-exit-costs), set `NATIVEBUILD_MEASURE_SCHEDULER=1` for an in-place test check. The report separates CLI preparation, Vitest execution and final processing, including on expected test failures.

To check repeated launches with [Node bytecode caching](docs/benchmarks.md#vitest-with-a-node-compile-cache), use the command below. It took **7.23 s** including setup and cleanup. Each runner starts with an empty cache on a separate copy and keeps it across the three scenarios.

```sh
python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --compare
```

Add `--inline` to the Vitest command above to exercise [review and approval in one process](docs/measurement-template.md#measure-inline-test-review). The disposable check took **2.59 s** for NativeBuild alone and **6.77 s** with `--compare`. It approves only the bundled fixture.

To compare [isolated Vitest threads](docs/measurement-template.md#compare-isolated-vitest-threads), run the command below. It gives NativeBuild, direct Node and npm identical worker settings and separate caches.

```sh
python3 -B tools/quick_check.py --app --tests --in-place --compile-cache --threads --inline --compare
```

Add [`--expanded --workers 4`](docs/measurement-template.md#compare-vitest-worker-limits) to run 246 tests across 12 files. The extra files exist only in the temporary copies. The default stays at six tests and two workers.

For a [suite with shared imports](docs/measurement-template.md#measure-vitest-with-shared-imports), use `--module-graph --workers 4`. It keeps all 246 tests and adds 42 source modules to the temporary copies. Set `NATIVEBUILD_MEASURE_SCHEDULER=1` to see how long NativeBuild spends checking the checkout, running Vitest and reading the report.

For TypeScript changes, run `python3 -B tools/quick_check.py --app --types`. It checks generated types, catches a deliberate type error and verifies recovery with the last successful compiler state. The [focused check](docs/measurement-template.md#focused-typescript-check) took **7.08 s** including setup and cleanup. Add `--compare` to check the same error and exit code against direct Node and npm (**19.72 s** on this fixture).

For Next.js work, add `--app` to verify a small production build and serve the edited output. It took **15.88 s** with dependencies ready and **22.23 s** with the first offline installation. Use `--app --compare` for paired builds against npm. Add `--reuse-compiler` to require a verified SWC restore on the edit.

For a three-way check of lint, types, tests and production output, run `python3 -B tools/quick_check.py --app --compare --in-place`. Each runner gets a separate temporary checkout. The six builds and six live HTTP checks took **44.70 s** in total.

For source approval or export changes, [time checkout rechecks](docs/measurement-template.md#time-checkout-rechecks-without-nextjs) or [test publication](docs/measurement-template.md#time-trusted-export-checks-without-nextjs) without installing Node or building a Next.js app.

For a known regression in an existing project, [select individual Vitest files](docs/measurement-template.md#check-one-existing-test-file) with `nativebuild test --file`. On a large project, [nine assertions](docs/benchmarks.md#selected-vitest-files) took **4.75 s** including inspection and cleanup. Direct Node and npm were faster on that narrow selection.

To [compare a single file](docs/measurement-template.md#compare-one-vitest-file) on disposable copies, run `python3 -B tools/quick_check.py --app --tests --single-file --in-place --compile-cache --threads --inline --compare --repeat-failure 6`. On this small fixture, [repeated edits](docs/benchmarks.md#selected-vitest-files-in-a-trusted-checkout) took **353 ms** at the median with inline approval and **1,875 ms** in an isolated copy. With matching caches and threads, direct Node remained faster.

To [compare one file, two files and the full suite](docs/measurement-template.md#compare-selection-on-the-same-suite), keep all 12 test files on disk and change the selection. The full cached thread task with a plain `vitest run` script on Vitest 4.1.12 now prints a [first failure preview](docs/benchmarks.md#vitest-file-selection-and-first-failure-feedback) to stderr. The preview may include application data. Review the new command and approve it again. Wait for the final exit status and report.

After the [one-time macOS setup](docs/measurement-template.md#compare-approved-vitest-sessions), [measure first failure and full rerun time](docs/measurement-template.md#compare-larger-vitest-suites) with `python3 -B tests/measure_test_session.py --rerun --suite-files 48 --timings --edits 6 --idle 6`. The [suite size comparison](docs/benchmarks.md#vitest-session-heap-settings-on-larger-suites) covers 246, 534 and 1,110 tests on disposable copies.

To test [directory depth](docs/measurement-template.md#compare-directory-depth-at-fixed-path-length), use `--input-depth 1` and `--input-depth 8` with nested Vitest session inputs. Both layouts add 16 bytes to each generated path. The [benchmark history](docs/benchmarks.md#directory-depth-and-vitest-fixture-checks) separates the time spent checking the disposable checkout from the time each test request takes.

See [setup and timing boundaries](docs/measurement-template.md#fast-development-checks) and [measured feedback times](docs/benchmarks.md#fast-development-checks). Keep full project checks for release decisions.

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

### Preview a Compose stack offline

Run `compose plan` to see which services a selection needs and what would block it. The [example stack](fixtures/compose/compose.yaml) needs a healthy database, a successful migration and then the web service. Its images and Dockerfile are placeholders for planning only.

```sh
nb=./target/release/nativebuild
"$nb" compose plan fixtures/compose
"$nb" compose plan fixtures/compose --profile tools
"$nb" compose plan fixtures/compose --service migrate
```

The first command reports `["db","migrate","web"]` in `order`. The second includes `diagnostics`. The third selects just `db` and `migrate`. Repeat `--service` or `--profile` to combine selections. Use `--profile '*'` to enable every profile.

To see an unsafe override, run the following command. Expect exit code 1 and a list of `blockers` that includes `web`'s `privileged` field in `blocked.yaml`.

```sh
"$nb" compose plan fixtures/compose -f compose.yaml -f blocked.yaml
```

- With no `-f`, NativeBuild looks for `compose.yaml`, `compose.yml`, `docker-compose.yaml` or `docker-compose.yml` in the project, in that order. It loads the first matching base and the first `.override` file. Explicit files replace discovery and merge in argument order.
- Resolve `-f` and `--env-file` from the project directory. Repeated `--env-file` options replace the default `.env`. Later files win and shell values take precedence. Each service resolves its own `env_file`, build and bind paths from the first Compose file's directory. Its `environment` overrides its `env_file` values.
- Exit code 0 means the selected graph fits the [version 1 preview](docs/containerization.md#nb-41--preview-the-effective-stack). Check `required_approvals` and `missing_capabilities`. The report always sets `executable` to `false`. Previewing grants no approvals and starts no runtime.

The JSON shows environment keys and sources, command forms and image tag or digest presence. It omits environment values, command arguments, health probe text and image references. Treat file and resource names, environment keys, ports, guest mount targets and policy settings as public. Use synthetic values when sharing reports. See the [offline checks](docs/measurement-template.md#verify-the-offline-compose-preview) and [100-service timings](docs/benchmarks.md#offline-compose-preview).

### Start and stop a local stack

**Experimental.** `up` and `down` use a narrower subset than `compose plan`. Start with two trusted Linux ARM64 OCI layouts that satisfy the [Apple runtime requirements](#run-a-verified-image-on-apple-silicon). Both images must run a service with their default command. The [example](fixtures/compose/local.yaml) expects Node in the API guest and HTTP 200 on its loopback `/health` endpoint. It uses the host-only checkout network. Neither service publishes a host port.

The [live Apple rehearsal](docs/benchmarks.md#disposable-apple-stack) passed with service names and with verified guest addresses. **Services find each other by name.** Apple's host-only network [answers no DNS queries](docs/benchmarks.md#guest-dns-on-a-host-only-network), so NativeBuild copies an `/etc/hosts` file with the verified addresses into every running guest after each start.

Apple only copies into a running guest. The names of services that already run arrive [tens of milliseconds after the program starts](docs/benchmarks.md#service-names-in-guests). A program that looks up a name faster than that, once, can fail. Retry the first connection. Programs that query a DNS server directly and ignore `/etc/hosts` do not see the names. The [test driver](docs/measurement-template.md#rehearse-a-disposable-apple-stack) keeps those checks separate. An [offline experiment](docs/measurement-template.md#test-application-dns-offline) also exercises explicit DNS queries from Node. Ordinary stacks use the hosts file.

Set `api_layout` and `web_layout` to the layout directories. Export `NB_API_DIGEST` and `NB_WEB_DIGEST` with their verified manifest digests including `sha256:`. The following shell commands only review the requested operation.

```sh
nb=./target/release/nativebuild
set -- fixtures/compose -f local.yaml --layout "api=$api_layout" \
  --layout "web=$web_layout" --health-port api=8080
"$nb" up "$@"
```

Review `execution_order`, `runtime_plans`, `scheduler` and `blockers`. Use the top-level `approval` only if you accept the selected images, mounts, ports and probes. Applying `up` may start VMs and download runtime components. Repeat the same approved operation to reuse unchanged healthy services.

```sh
"$nb" up "$@" --approve 'replace-with-reviewed-up-digest'
"$nb" container ps fixtures/compose
"$nb" down "$@"
```

The last command reviews teardown. Check the reverse order before using the **separate** removal approval. Keep the original Compose inputs, layouts and flags available until cleanup finishes.

```sh
"$nb" down "$@" --approve 'replace-with-reviewed-down-digest'
```

- Repeat `--layout SERVICE=PATH` for every selected service, including dependencies. Each needs a digest-pinned image and `pull_policy: never`. Registry transfers, builds, injected environment variables, process overrides, automatic restarts and custom Compose health commands block execution.
- `--profile` and `--service` select the same graph as the preview. Teardown includes dependencies. An unselected dependent blocks removal. Ordinary `up` refuses changed settings. NativeBuild leaves standalone services alone.
- For `service_healthy`, supply `--health-port SERVICE=PORT`. For `service_completed_successfully`, explicitly mark the prerequisite with `--job SERVICE` on both operations. NativeBuild waits for exit zero and verified shutdown. Job output stays out of JSON.
- A failed start rolls back resources created by that attempt. **Database changes can survive rollback.** A dispatched job leaves a private record even if its guest is removed. If `job_outcome_requires_review` appears, verify the migration outcome before approving `down`. Teardown clears the selected job records and allows a later `up` to run the jobs again.
- For an existing managed volume at `/data`, use `--volume-format NAME=FORMAT`. Teardown keeps the data. Use the scheduler for named volumes and loopback publications.

#### Start independent services together

`up --workers 2` allows two independent guests to boot and reach readiness together when the scheduler has capacity. Two is the default. Use `--workers 1` to serialize startup and local image checks. The review shows the upper bound in `runtime_slots`. Check this value before approving. Changing the worker limit requires a new approval.

Each concurrent start needs its own heavy slot. Machine and project limits, operator reservations, dependency order and adaptive CPU and memory budgets can reduce parallelism. A dependency must be ready before its consumer starts. Stacks with one-shot jobs, scheduler-disabled starts, service replacement and teardown stay serial. A failed start cancels pending siblings and waits for active operations before rollback.

The [scheduler guide](docs/intelligent-task-scheduler.md#service-reservations) explains which resources can overlap. The [offline comparison](docs/measurement-template.md#compare-independent-service-starts) uses simulated guests.

See the [execution limits](docs/containerization.md#nb-42--reconcile-a-stack) and [offline stack checks](docs/measurement-template.md#verify-stack-reconciliation).

### Replace one stack service

**Experimental.** Use `up --replace NAME` to change one healthy service's image or health probe. The service must have no registered dependents, including services outside the selection. Jobs and services with a writable managed volume are ineligible. Keep the same Compose files, dependencies, aliases, host ports and mounts. Leave the other selected services unchanged.

For the [local stack](#start-and-stop-a-local-stack), start with the stack running. Keep the original inputs for rollback. Set `web_layout` and export `NB_WEB_DIGEST` for the new image, then review the change.

```sh
set -- fixtures/compose -f local.yaml --layout "api=$api_layout" \
  --layout "web=$web_layout" --health-port api=8080
"$nb" up "$@" --replace web
```

Check `replacement.prior`, the proposed `runtime_plans.web` and the expected interruption. The approval binds the current service instances as well as the new plan. Apply only after review.

```sh
"$nb" up "$@" --replace web --approve 'replace-with-reviewed-replacement-digest'
```

**Expect downtime and loss of temporary guest data.** [Apple reserves aliases on stopped guests](https://github.com/apple/container/blob/1.7.1/docs/networking.md#rules-for-aliases). NativeBuild imports the candidate image, stops and removes the verified old guest, then creates the candidate with the same aliases and ports. Check `removes_stopped_guest_before_create` and `rollback` in the review. If startup or readiness fails, NativeBuild tries to recreate the old service from its retained image. This cannot restore memory, temporary files or external side effects. Use the inputs for the surviving guest when reviewing `down`.

If the controller exits mid-change, the checkout blocks ordinary service commands until recovery finishes. Review the saved identities without the Compose files or image layouts.

```sh
"$nb" compose recover fixtures/compose web
```

`restore` returns to the previous service. Check `may_recreate_prior` to see whether recovery can recreate its guest. `retire` keeps the committed candidate and removes remaining old resources. Check the stage and identities, then use the **recovery** approval.

```sh
"$nb" compose recover fixtures/compose web --approve 'replace-with-reviewed-recovery-digest'
```

`replacement_service_not_healthy` reports the remaining guest and its state after cleanup. Inspect it with `container ps` and `container logs`. If identity checks or cleanup fail, `replacement_recovery_required` keeps the recovery record. Resolve the cause and review recovery again.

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

Use the same worker and socket for the approved build. Standalone BuildKit needs support for source policies. NativeBuild gives each reviewed snapshot its own local input names so an edit that preserves size and timestamp still reaches the worker.

To use Apple Container's built-in builder, review and approve the Apple route separately. Both bundled ARM64 fixtures [exported successfully](docs/benchmarks.md#docker-free-image-exports) with Apple Container 1.7.1 and with a separate rootless BuildKit 0.35.2 worker.

```sh
project=fixtures/sqlite-web
"$nb" explain "$project" linux/arm64 --mode auto --target runtime --worker apple
# Review the plan before allowing downloads, VM startup and changes to the local image store.
approval='replace-with-reviewed-digest'
out=$(mktemp -d)
"$nb" build "$project" linux/arm64 "$out/image" --mode auto --target runtime \
  --worker apple --approve "$approval"
"$nb" verify-image "$out/image" linux/arm64
```

The Apple route builds under a random temporary tag, saves the image to a private OCI archive and removes that tag before publication. A cleanup failure blocks publication. If the CLI reports a leftover tag, inspect that exact reference before removing it. Base images and build caches can remain.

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

### List volumes and networks

`container inventory` reads the saved services, volumes, backups and networks of one checkout. It starts nothing and creates no state.

```sh
"$nb" container inventory "$project"
```

`valid: false` marks a damaged volume or backup. `guest_limits` adds up the configured limits of active guests, not their measured use. Use `container ps` for a live check.

`container usage` measures the guests that are running now. It reports the memory in use, including file cache, and the CPU time since each guest started. A guest that cannot be verified is listed with `measured: false` and is left out of the totals.

```sh
"$nb" container usage "$project"
```

### Free disk space

`storage` lists the space that NativeBuild uses for all projects. It can remove one Next.js compiler cache. The next build recreates it.

```sh
"$nb" storage
"$nb" storage --clean 'cache-id' --approve 'approval-from-the-list'
```

The approval covers the cache as listed. A build that is using the cache or has replaced it stops the removal. Exported builds, npm installations, run history, volumes and backups stay. Copied files can share disk blocks, so the freed space can be less than the listed size.

### Transfer an image

`push` publishes one verified OCI layout to one tag. `pull` downloads one platform into a new layout. Run each command without `--approve` first. The review contacts the registry and changes nothing.

```sh
"$nb" push "$out/image" linux/arm64 registry.example.com/team/app:v1 --credentials keychain
"$nb" push "$out/image" linux/arm64 registry.example.com/team/app:v1 --credentials keychain \
  --approve 'replace-with-reviewed-digest'
"$nb" pull registry.example.com/team/app:v1 linux/arm64 "$out/copy" --credentials keychain
```

- **Review.** The digest covers the destination, the image and the image that the tag names now. A push stops if that tag moves before publication. The registry protocol has no conditional tag write, so a small window remains between the last check and the write.
- **Retry.** A repeated push uploads only blobs that the registry does not have. A failed push never writes the tag. A pull keeps nothing after a failure.
- **Credentials.** The default is `none`. `keychain` reads the internet password for that host from the macOS keychain. `env` reads `NATIVEBUILD_REGISTRY_HOST`, `NATIVEBUILD_REGISTRY_USERNAME` and `NATIVEBUILD_REGISTRY_PASSWORD`, and refuses any other host. The login service must share the registry's domain. Credentials never appear in arguments, output or build contexts.
- **Limits.** Only OCI manifests with raw or gzip layers are supported. Older Docker manifests are refused. Every host except `localhost` and `127.0.0.1` needs HTTPS. No MCP tool can start a transfer.

### Run a verified image on Apple silicon

The experimental one-shot runner accepts a local OCI layout directory and its exact manifest digest. It requires Apple Container 1.7.1 and a trusted Linux ARM64 image that declares user `1000:1000` and no volumes. Use a layout from the previous build example. Planning verifies the image and reads local CLI metadata without contacting the service.

```sh
manifest='sha256:replace-with-the-digest-printed-by-build'
image="$out/image@$manifest"
"$nb" container plan "$image" --runtime apple
```

Review the runtime identity and isolation settings. Running requires separate approval and a working Apple Container service. The host can download runtime components and start a VM. The guest has only loopback networking, a read-only root, writable temporary filesystems at `/tmp` and `/data`, two CPUs and 2 GiB of memory. It runs the image's default command with Linux capabilities dropped and no published ports or host mounts.

```sh
approval='replace-with-the-container-plan-approval'
"$nb" container run "$image" --runtime apple --approve "$approval"
```

NativeBuild verifies a private copy and checks the imported manifest, created instance and isolation settings before boot. Guest output streams to your terminal. The command returns the guest exit code on successful cleanup. The attached run has a five-minute limit. NativeBuild removes its instance and temporary image tag after exit or cancellation. If it cannot verify ownership, it reports the resource for inspection. Keep your CLI, home directory and layout stable until cleanup finishes.

The one-shot runner uses the existing heavy image reservation. See the [fixture checks and launch timings](docs/benchmarks.md#verified-container-runs) for current limits.

### Manage an Apple container service

Use a trusted Linux ARM64 layout whose default command stays running. The bundled smoke commands exit after their checks. The [service rehearsal](docs/measurement-template.md#verify-apple-service-recovery) replaces one of them in a disposable copy. The same Apple runtime and guest isolation requirements apply. The VM keeps running after the CLI exits. The scheduler records a reservation until NativeBuild confirms shutdown.

For a Node service that returns HTTP 200 on `127.0.0.1:8080/health` inside the guest, review the plan for this checkout, name, image and probe. NativeBuild waits up to 30 seconds for that answer and stops waiting when the program exits. Omit `--health-port` from both commands to check only that the process is running. No host port is exposed.

```sh
"$nb" container plan "$image" --runtime apple --project "$project" --service web --health-port 8080
service_approval='replace-with-the-reviewed-service-approval'
"$nb" container start "$project" web --image "$image" --health-port 8080 --approve "$service_approval"
"$nb" container ps "$project"
"$nb" container logs "$project" web --tail 20
```

Each CLI reconnects using a private checkout registry. `ps` inspects the runtime and updates the timeline when state changes. If a start was interrupted, check `ps` and retry the same approved start. An unverified instance appears as `unknown`. Keep the checkout, NativeBuild state, Apple CLI and Apple home available through removal.

Review each guest command separately. Changing its arguments, enabling `--interactive` or restarting the service invalidates the execution approval. Add `--interactive` before `--` in both commands to forward stdin without a TTY. Execution streams output and returns the guest exit code.

```sh
"$nb" container exec-plan "$project" web -- node --version
exec_approval='replace-with-the-reviewed-exec-approval'
"$nb" container exec "$project" web --approve "$exec_approval" -- node --version
"$nb" container restart "$project" web --approve "$service_approval"
"$nb" container stop "$project" web
"$nb" container rm "$project" web --approve "$service_approval"
```

Stop is repeatable and stays available while a guest command is active. Restart, resuming a stopped guest and removal refuse to proceed until its execution clients exit. Before removal, use `container start "$project" web --approve "$service_approval"` to resume a stopped instance. Temporary files can disappear at shutdown. Removal requires a stopped service and deletes its private image tag. The separate `nativebuild stop RUN_ID` command still targets native jobs.

NativeBuild keeps service metadata in its timeline and registry. It fetches 1–200 log lines on demand (50 by default), masks common credential patterns and limits output to 64 KiB. Apple manages the underlying logs. Treat logs and raw execution output as sensitive and keep secrets out of arguments.

#### Schedule work alongside a service

With the [scheduler enabled](#try-the-static-scheduler), service startup uses a heavy slot through readiness. Once ready, the service keeps its resource reservations and releases the slot. `queue --json` and `scheduler status "$project" --json` list services separately from jobs. The [adaptive policy](#try-adaptive-scheduling) counts each guest's configured two CPUs and 2 GiB against the machine budget. Static scheduling enforces slots and exclusive resources only.

Add the same `--reserve` flags to the service plan and first start when another job must wait for the service to stop. Use the resulting approval on subsequent starts and restarts. These flags only coordinate NativeBuild clients. They do not publish ports, create volumes or connect to a database.

| Reservation | Blocks |
| --- | --- |
| `--reserve database` | NativeBuild jobs that need this checkout's database |
| `--reserve port:8080` | Other reservations for that host port |
| `--reserve volume:assets` | Other services in the same checkout reserving that volume name |
| `--reserve named:catalog` | Services or tasks with the matching `exclusive` name |

Use `--no-wait`, `--queue-timeout` or `--priority` on start and restart. Stop remains available when the queue is paused. If a VM exits outside NativeBuild, run `container ps "$project"` to reconcile its reservation. An unknown state keeps the last confirmed claim. See [service scheduling](docs/intelligent-task-scheduler.md#service-reservations) for compatibility limits and [the offline measurements](docs/benchmarks.md#service-scheduling-overhead) for current evidence.

#### Connect services in one checkout

**Experimental.** Services start without a network by default. On macOS 26 or later, `--network project` requests a shared host-only network for this checkout. Guests can reach the Mac and other guests on that network. Treat this as a change in access. Use trusted images only. [One live stack](docs/benchmarks.md#disposable-apple-stack) verified loopback forwarding and address lookup. Running services [look up each other's names and aliases](docs/benchmarks.md#service-names-in-guests). Two checkouts that both ran `db` stayed separate.

Enable the [scheduler](#try-the-static-scheduler) before publishing a port. Use a fresh service name and a guest that accepts TCP connections on its network interface. A guest that listens only on its own loopback address cannot receive forwarded connections.

```sh
"$nb" container plan "$image" --runtime apple --project "$project" --service backend \
  --network project --alias api --publish 18080:8080
network_approval='replace-with-the-reviewed-service-approval'
"$nb" container start "$project" backend --image "$image" --approve "$network_approval" \
  --network project --alias api --publish 18080:8080
"$nb" container resolve "$project" api
"$nb" container endpoint "$project" backend 8080
"$nb" container stop "$project" backend
"$nb" container rm "$project" backend --approve "$network_approval"
```

Review the network, qualified aliases and host bindings in the plan. Repeat the same settings on first start. Later starts use the saved settings and approval. To change the settings, stop and remove the old service and review a new plan.

- Use `resolve` with the service name or an alias for the current guest IPv4 address, network and qualified hostname. NativeBuild reads the live attachment. It does not query DNS. Apple registers aliases across networks, so NativeBuild adds a checkout-specific suffix. Treat names as visible to the runtime. [Guest DNS has additional requirements](docs/upstream.md#apple-container-networking).
- Use `endpoint` with the guest port for a native client. The example returns host `127.0.0.1`, port `18080` and protocol `tcp`. Both commands require a healthy service. The default health check confirms the process is running. Test the returned endpoint separately for connectivity.
- Use lowercase DNS labels for networked service names and up to 31 additional aliases. Stopped services keep their names until removal. Removing the last member removes the owned network.
- Each `--publish HOST:GUEST` reserves its host port until confirmed shutdown. Omit a separate `--reserve` for that port. Use unique host and guest ports from 2 through 65535. NativeBuild rejects wider bindings. macOS may ask for Local Network permission.

#### Keep service data across restarts

**Experimental.** By default, `/tmp` and `/data` are disposable. A named volume keeps `/data` in a private NativeBuild directory for this checkout. Service stop, service removal and cache cleanup leave the directory intact. The [offline checks](docs/measurement-template.md#verify-service-storage) use real SQLite files. Apple guest permissions and live database recovery still need verification. Use disposable data.

Enable the [scheduler](#try-the-static-scheduler). Create the volume once and include its name and expected format in both the plan and the first start. Review the mount identity and access mode before granting approval.

```sh
"$nb" container volume create "$project" records --data-format sqlite3
"$nb" container plan "$image" --runtime apple --project "$project" --service catalog \
  --volume records --data-format sqlite3
volume_approval='replace-with-the-reviewed-service-approval'
"$nb" container start "$project" catalog --image "$image" --approve "$volume_approval" \
  --volume records --data-format sqlite3
"$nb" container restart "$project" catalog --approve "$volume_approval"
"$nb" container stop "$project" catalog
"$nb" container rm "$project" catalog --approve "$volume_approval"
"$nb" container volume inspect "$project" records
```

Use lowercase names. Choose `files`, `sqlite3` or `postgresql-16` with the appropriate two-digit major version. The format is a compatibility declaration. NativeBuild checks `PG_VERSION` in a PostgreSQL volume that contains data, at the top level or in the `pgdata` folder. On Apple Container, keep the cluster in `/data/pgdata`. The guest sees `/data` itself as owned by root, and PostgreSQL refuses a data directory that another user owns. It cannot infer database compatibility from an image. The service reserves the same machine-wide key as `--reserve volume:records`. Omit that separate reservation.

For read-only access to a live checkout subdirectory, add `--source assets` to the plan and first start. The guest sees it at `/source`. Keep secrets out of the selected directory. NativeBuild rejects links along the source path, parent or hidden components, and overlap with its state directory. Approval covers the directory identity. Edits inside the directory remain visible. Use only a trusted checkout and keep it stable during setup and startup.

#### Back up and restore a detached volume

Shut down the database cleanly and remove all services using the volume. Close any host writers. Use the returned `backup` digest to restore into a **fresh name**. Verify your rows and migration history on the copy before changing the original.

```sh
"$nb" container volume backup "$project" records
backup='replace-with-the-backup-digest'
"$nb" container volume restore "$project" "$backup" recovered --data-format sqlite3
"$nb" container volume inspect "$project" recovered
```

Backups stay in the same local NativeBuild state directory and are scoped to this checkout. Keep an independent backup for disk failure. The [copy checks and limits](docs/measurement-template.md#verify-service-storage) apply to the entire volume.

To delete data permanently, review `"$nb" container volume rm-plan "$project" records`. Only `"$nb" container volume rm "$project" records --approve "$removal_approval"` accepts the resulting approval. Changes to the data or volume identity invalidate it. Removing a volume preserves its backups.

### Test the Linux fixtures

The [runtime checks](docs/measurement-template.md#verify-one-shot-apple-containers) cover both healthy and intentionally damaged images on Apple Container.

The [worker comparison guide](docs/measurement-template.md#apple-container-and-standalone-buildkit) covers simulated exports, live comparisons and cancellation. Review delegated plans again after upgrading. Apple approvals include the canonical home directory and export method. BuildKit approvals include the local input policy.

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
- [Containerization and Docker retirement](docs/containerization.md) covers the runtime, offline Compose preview, planned registry transfers and migration checks before desktop work.
- [Design notes](docs/design.md) explain the CLI, local checks and Linux workers.
- [Upstream research](docs/upstream.md) links to the source files, compatibility cases and tools behind the plan.

## License

NativeBuild is available under the [Apache License 2.0](LICENSE). Copyright 2026 hkhz-97.
