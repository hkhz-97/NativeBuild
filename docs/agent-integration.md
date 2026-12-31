# NativeBuild agent integration

**Phase H · H1, H2, H3 and part of H4 in local review.** A developer asks an agent to fix a bug. The agent finds the checks available in this checkout, runs the approved ones, and reports what still needs verification. The developer can use the same commands in a terminal.

Start with a local skill that works without MCP. Add a local MCP server for typed calls and long-running work. Package the same workflows for each client. Keep the [Rust CLI](design.md#one-execution-path) responsible for execution, scheduling, approvals, and cleanup.

**24 December 2026 revision.** Keep the six phases and existing change IDs. Add NB-63 through NB-69 inside H4 for live-test planning, container services, storage, and Compose. A developer can pilot local checks in H2 without giving an agent permission to manage persistent services.

## Delivery order

Each NB identifier names one proposed pull request. Follow the dependencies in the table, even where the IDs are out of numerical order. Preserve the existing H1 review candidates. Confirm the engine revision and land the reviewed catalog before the coverage check. Branch later changes from `main` after their prerequisites land. Use a separate worktree for each change. Keep the existing [release criteria](roadmap.md) in force.

| Phase | Change | Requires | Main files to change or add |
| --- | --- | --- | --- |
| H1 | NB-49 · Versioned command catalog | Working engine with isolated sessions on top of `adbf35c` | `src/main.rs`, `src/agent/catalog.rs`, `src/agent/metadata.rs`, `tests/catalog.rs` |
| H1 | NB-50 · Coverage check | NB-49 | `tests/agent/coverage.py`, `tests/agent/tool_contract.py`, `tests/agent/routes.json`, `tests/agent/check.sh`, `.github/workflows/agent-coverage.yml` |
| H2 | NB-51 · First usable skill | NB-50 | `skills/nativebuild/SKILL.md`, `tests/agent/prompts.json` |
| H2 | NB-52 · Local discovery over MCP | NB-50, NB-51 for merge | `src/main.rs`, `src/agent/mcp.rs`, `Cargo.toml`, `Cargo.lock`, `tests/agent/check.sh` |
| H3 | NB-53 · Approved project runs | NB-52 | `src/agent/runs.rs`, `src/agent/approval.rs` |
| H3 | NB-54 · Warm hosts and isolated test workspaces | NB-53 | `src/agent/sessions.rs`, `tests/agent/sessions.py` |
| H3 | NB-55 · Watch edits | NB-53 | `src/agent/watch.rs`, `tests/agent/watch.py` |
| H4 | NB-56 · Shared queue controls | NB-53 | `src/agent/queue.rs`, `tests/agent/test_queue.py` |
| H4 | NB-57 · Container inventory and images | NB-53 | `src/agent/image.rs`, `tests/agent/test_image.py` |
| H4 | NB-58 · Approved benchmarks | NB-53 | `src/agent/runs.rs`, `tests/agent/test_bench.py` |
| H4 | NB-63 · Live-test planning | NB-56 | `src/agent/queue.rs`, `tests/agent/test_queue.py` |
| H4 | NB-64 · Container runs and service lifecycle | NB-57 | `src/agent/runtime.rs`, `tests/agent/test_runtime.py` |
| H4 | NB-65 · Endpoints, logs, and guest commands | NB-64 | `src/agent/service.rs`, `tests/agent/test_service.py` |
| H4 | NB-66 · Persistent volumes | NB-64 | `src/agent/volumes.rs`, `tests/agent/test_volumes.py` |
| H4 | NB-67 · Offline Compose preview | NB-53 | `src/agent/compose.rs`, `tests/agent/test_compose.py` |
| H4 | NB-68 · Stack startup and teardown | NB-65, NB-66, NB-67 | `src/agent/stack.rs`, `tests/agent/test_stack.py` |
| H4 | NB-69 · Replacement and recovery | NB-68 | `src/agent/stack.rs`, `tests/agent/test_stack.py` |
| H5 | NB-59 · Workflow selection | NB-51, NB-54, NB-55, NB-58, NB-63, NB-69 | `skills/nativebuild*/`, `tests/agent/prompts.json` |
| H5 | NB-60 · Codex and Claude Code packages | NB-59 | `src/main.rs`, `src/agent/install.rs`, `tests/agent/test_install.py` |
| H5 | NB-61 · Cursor and OpenCode profiles | NB-60 | `src/agent/install/profile.rs`, `tests/agent/test_install.py` |
| H6 | NB-62 · Release qualification | NB-61 | `tests/agent/qualify.py`, `.github/workflows/agent-coverage.yml`, `README.md`, `AGENTS.md` |

NB-51 and NB-52 can start together. Land the entry skill before counting MCP discovery as covered. After NB-53, NB-54 through NB-58 and NB-67 can proceed independently. NB-65 and NB-66 can run in parallel after NB-64. The last H4 step on the stack path is NB-69. Dependencies refer to the implementation and the evidence required for the selected profile. Guest DNS and cross-checkout networking remain [deferred under NB-39](roadmap.md#delivery-plan). They do not block packaging or qualification of local builds and tests. Require those live checks before claiming support for networked stacks. Keep the affected operations unavailable on unqualified profiles.

Each owner adds route entries, skill guidance, behavior tests, and module registration. Coordinate shared edits to `src/main.rs`, the entry skill, and the coverage file. Add each measurement case to `tests/agent/measure.py` and record results in [benchmark history](benchmarks.md#record-a-comparison).

Require operator review for NB-49, NB-51 through NB-61, and NB-63 through NB-69 before merging changes to interactions or permissions. NB-50 checks coverage. NB-62 requires a separate release decision. Reserve the full coverage claim for H6.

## What full coverage means

Use the installed binary to answer **what exists**. Use `inspect PROJECT` and the current task plan to answer **what can run here**. Use the user's authorization to decide **what may run now**. Report the reason when a step fails.

The first plan counted 18 top-level commands, eight nested commands, and 97 command and option pairs. The working engine on 24 December has 22 top-level commands, 30 nested commands, and 169 pairs across 56 distinct long options. Count each long option once per command path. Exclude generated help and version flags. The H1 candidate adds `capabilities --json`.

Reproduce the inventory with `nativebuild --help`, then `nativebuild <command> --help` recursively. Compare [the parser](../src/main.rs), [queue actions](../src/core/queue/cli.rs), [runtime](../src/runtime/mod.rs), [Compose](../src/compose/mod.rs), [task discovery](../src/task.rs), and [application variants](../src/node/app.rs) with the installed catalog. Use the [H1 inventory](#h1--make-coverage-measurable) for the broader count that includes positionals, parser entries, session modes, and fixture tasks.

| CLI surface | Proposed MCP operations | Required distinctions |
| --- | --- | --- |
| `capabilities`, `inspect`, `doctor`, `history` | `discover`, `inspect`, `diagnose`, `history` | Installed catalog, missing dependencies, executable version probes, task-specific hashes, eligible tasks, past results |
| `index`, `watch` | `affected_tests`, `watch`, `events` | One lookup, advisory stream, approved reruns, two independently approved projects |
| `run` | `run_task` | Every inspected task, including check, typecheck, typecheck-fast, lint, knip, fast, full, integration, preview, journey, and preflight-in-place |
| `test`, `verify` | `test`, `verify` | Full, affected, selected files, database, threaded, isolated, in-place, and repeated workflows |
| `build` for a project | `build` | Fresh, output reuse, compiler reuse, and in-place builds |
| `test-session`, `preflight-session`, `verify-session` | `session` | Retained hosts, isolated copies, fixed file selection, single-use approvals, results, close, and expiry |
| `queue`, `stop` | `queue`, `queue_control`, `stop` | List, watch, explain, cancel waiting work, pause, resume, change priority, and stop active work |
| `scheduler` | `scheduler` | Status, doctor, config preview, and advisory rebalance from JSON input |
| `inspect --containers`, `explain`, image `build`, `verify-image` | `inventory`, `explain_image`, `build_image`, `verify_image` | Offline plan, worker review, static or delegated build, OCI layout or tar verification |
| `bench` | `bench` | Eligible task, repetitions, aggregate results, and failed samples |
| `container` | `container` | Plan, run, start, ps, resolve, endpoint, logs, exec-plan, exec, stop, restart, and rm |
| `container volume` | `container` | Create, inspect, backup, restore, rm-plan, and rm |
| `compose` | `compose` | Offline plan and interrupted replacement recovery |
| `up`, `down` | `stack` | Review, start, replace one service, or tear down in reverse dependency order |

Prefix MCP names with `nativebuild_`. Keep descriptions short. Return detailed options on demand. One tool can cover several variants if its schema and tests distinguish them. Keep help, version, MCP startup, and client installation visible in the catalog as local administration. Never let a tool recursively launch another server or grant itself access.

### Initial option inventory

Use this snapshot to check NB-50 against the working engine. Generate subsequent inventories from the binary. Expand each shared group for every command in its row. Represent `--json` as structured output and `--approve` through the review flow. Test valid combinations and at least one rejection per constraint.

| Commands | Options to exercise |
| --- | --- |
| `index` | `--changed`, `--watch` |
| `inspect` | `--repeat`, `--workers`, `--containers`, `--worker`, `--check-plan` |
| `run` | `--approve`, `--port`, `--incremental`, `--changed`, `--file`, `--workers` |
| `test` | `--approve`, `--workers`, `--threads`, `--affected`, `--file`, `--in-place`, `--compile-cache`, `--native-imports`, `--integration` |
| `verify` | `--approve`, `--workers`, `--threads`, `--in-place`, `--repeat` |
| `build` | `--approve`, `--reuse`, `--reuse-compiler`, `--in-place` |
| `explain`, `build` | `--target`, `--mode`, `--worker`, `--socket`, `--pull`, `--no-cache` |
| `preflight-session`, `test-session`, `verify-session` | `--workers`, `--idle-seconds` |
| `test-session` | `--isolated`, repeated `--file` for the whole session |
| `verify-session` | `--share-typescript`, `--threads`, `--native-imports`, `--prime-vitest` |
| `watch` | `--approve`, `--incremental`, `--also` |
| `bench` | `--approve`, `--runs` |
| `run`, `test`, `verify`, `build`, `watch`, `bench`, `preflight-session`, `test-session`, `verify-session` | `--priority`, `--queue-timeout`, `--no-wait` |
| `queue` | `--json`, `--watch` |
| `queue cancel`, `queue explain`, `queue pause`, `queue resume`, `queue priority` | `--json` |
| `scheduler status`, `scheduler doctor` | `--json` |
| `scheduler config` | `--task`, `--priority`, `--workers` |
| `scheduler rebalance` | A versioned JSON document on stdin |
| `container plan`, `container run` | `--platform`, `--runtime` |
| `container plan` | `--project`, `--service` |
| `container plan`, `container start` | `--health-port`, `--reserve`, `--network`, `--alias`, `--publish`, `--volume`, `--data-format`, `--source` |
| `container start` | `--image` |
| `container run`, `container start`, `container restart` | `--priority`, `--queue-timeout`, `--no-wait` |
| `container run`, `container start`, `container restart`, `container rm`, `container exec`, `container volume rm` | `--approve` |
| `container logs` | `--tail` |
| `container exec-plan`, `container exec` | `--interactive` and the exact guest argument vector after `--` |
| `container volume create`, `container volume restore` | `--data-format` |
| `container ps`, `container resolve`, `container endpoint`, `container stop`, `container volume inspect`, `container volume backup`, `container volume rm-plan` | Positional arguments only |
| `compose plan`, `up`, `down` | `--file` (also `-f`), `--env-file`, `--profile`, `--service` |
| `up`, `down` | `--layout`, `--health-port`, `--job`, `--volume-format`, `--workers`, `--approve`, `--replace` (reject on `down`) |
| `compose recover` | `--approve` |

Keep experimental options explicit. For example, `--prime-vitest` requires compiler sharing, threads, and native imports. Its approval must disclose that installed code can execute before type checking succeeds. Preserve the scheduler's decision to skip preparation. Never select this mode solely to improve timing.

### Project tasks to exercise

An option inventory alone misses tasks created during inspection. Use the following fixture matrix for NB-50 and NB-53. Test each task through `run_task` and every applicable shortcut. Compare results against that fixture's own CLI plan. Include a negative case for each fixture where the task becomes unavailable.

| Fixture or profile | Task IDs to cover across eligible checkouts |
| --- | --- |
| SQLite web app | `check`, `build`, `test`, `typecheck`, `preview`, `journey`, `verify` |
| PostgreSQL suite | `check`, `test`, `typecheck`, `fast`, `full`, `integration` |
| Declared workflow | `verify` with default settings, a worker budget, or a repeat count |
| Next.js project | `typecheck-fast`, `typecheck`, `lint`, `knip`, `preflight-in-place` |
| Application builds | `build`, `build-in-place`, `build-reuse`, `build-reuse-compiler` |
| Application tests | `test`, `test-threads`, `test-affected`, `test-files`, `test-in-place` |
| Cached in-place tests | `test-in-place-compile-cache`, `test-in-place-compile-cache-threads`, `test-files-in-place-compile-cache-threads`, `test-in-place-compile-cache-threads-native-imports` |
| Integration and verification | `integration`, `integration-threads`, `verify`, `verify-threads`, `verify-in-place` |

Use separate prepared app copies for non-database and database verification. Test typed session requests against the [session protocol](../src/task/session.rs) separately. A session must never reuse the approval from the corresponding one-shot task.

## Verification for every change

Run the unit, live, and performance checks below on the same candidate. Start local development with `python3 -B tools/quick_check.py`. Use the [measurement guide](measurement-template.md) and disposable fixtures. Keep existing project checks. A skipped prerequisite leaves that row open.

Measure the current `main` release build first. Use the same hardware, runtime, scheduler settings, dependencies, and inputs for the candidate. For a new operation, compare with the equivalent direct CLI workflow on the same engine. Separate cold launches, warm calls, and batches. Alternate order within at least 20 matched pairs per timing case. Exclude human approval time from adapter latency and report it separately.

The following are proposed pilot limits. Calibrate them in H1 before using them to decide promotion. Each performance box names the applicable probe. A result above any limit blocks that change until investigated.

| Probe in `tests/agent/measure.py` | Baseline and failure condition |
| --- | --- |
| `cli` | Fail if median direct `--help` or `inspect` time grows by more than the larger of 1 ms and 5% of its baseline. |
| `request` | Compare equal work through an open connection and directly. Fail above 10 ms p95 added latency per request, or above 100 ms p95 for cold startup through the first tool list. |
| `session` | Compare identical edit sequences against the direct session. Fail above 10 ms p95 added time to the final reply, not counting the task's own execution. After closing all work, fail above 0.5% of one core or 32 MiB extra RSS over 60 idle seconds with MCP connected. Require zero surviving helpers after disconnect. |
| `workflow` | Fail above 2% median extra elapsed time for complete builds, verification, or long runtime, stack, and storage operations. Match the VM state, input sizes, and readiness checks. For short calls use `request`. Keep the [scheduler limits](intelligent-task-scheduler.md#9-performance-qualification) separate. |
| `context` | Compare the same client and prompt with integration disabled and enabled. Fail above 2,000 extra tokens before tool use or 1,000 tokens for a routine result. Measure with the client's tokenizer and record the version. |

Report wall time, queue delay, execution, and cleanup separately. Record process-tree CPU and RSS low, median, and peak. Mark missing data explicitly. Keep raw logs, identifiers, private paths, and customer names outside the repository. Preserve regressions and inconclusive trials.

## H1 · Make coverage measurable

**24 December 2026 · Local review candidates.** The catalog and route check were tested in separate review worktrees on the working engine with isolated test sessions. The comparison release before the catalog was `34763f521cb7`. The catalog release was `0872fbbac1b7`. A clean local build reproduced that binary. The boxes below describe candidate evidence. The commands have not been merged or published.

The [coverage rehearsal](benchmarks.md#agent-route-coverage-in-a-clean-checkout) counted 60 command paths, 297 arguments, 11 session modes and 51 fixture/task combinations. Of those 419 H1 entries, 62 were local parser operations and 357 were pending. A pending mapping records a proposed tool field, a planned skill section and an inventory test. It does not imply a tool or skill exists. NB-51 supplies the first skill. NB-52 must supply the live tool list and exercise real mappings before any discovery route can be counted as covered.

The clean job detected a removed mapping and recovered when it was restored. The schema and skill checks passed against test doubles. The hosted job and real MCP schemas were outside the H1 rehearsal. The [startup comparison](benchmarks.md#command-catalog-on-the-isolated-session-engine) passed twice on the same engine. The comparison to committed main exceeded the limit twice. Keep promotion open pending that baseline decision, integration of the engine changes and operator review of NB-49.

**Acceptance order.** NB-50 checks the current CLI register and uses synthetic tool schemas to exercise the checker. That is the H1 boundary. NB-51 supplies the first real skill section. NB-52 runs the check against the live tool list, the installed skill and behavior tests. Only that H2 evidence can change the first 11 mappings to covered. Neither a passing schema test nor a catalog fingerprint authorizes a workload.

**[H1 follow-up](benchmarks.md#agent-schema-checks-and-read-only-timeline-discovery).** The review build `dc206eb4ceeb` emits the same catalog as `0872fbbac1b7`. The updated checker rejects the older binary without isolated sessions, and accepts all 11 discovery bindings together under synthetic schemas. Read-only timeline tests verify that discovery can leave an interrupted job in another checkout untouched. The terminal history command retains its recovery behavior. The [H2 pilot](#h2--deliver-a-useful-first-pilot) adds live MCP evidence. Hosted CI and operator acceptance remain open.

### Allocate the pending routes

The NB-50 candidate already includes the isolated session options, runtime, volume, and Compose commands. Use this candidate as the review baseline. An earlier NB-49 build lacks both isolated session options despite reporting the same binary version. Compare the catalog fingerprint and schema before reusing a cached mapping.

The table splits the remaining H2 candidate backlog by delivery change. Keep the existing NB-56 and NB-57 owners on unchanged pending rows. The coverage check compares each pending row with the trusted base. Update a row when its real behavior test, skill section, and tool field land together. Never reset the initial register digest to accept a new gap.

| Register owner | Delivery change | Pending entries | Scope |
| --- | --- | ---: | --- |
| NB-52 | NB-52 | 0 | All 11 discovery entries passed the local pilot |
| NB-53 | NB-53 | 98 | Doctor, inspected tasks, build, test, and verify |
| NB-54 | NB-54 | 38 | Session commands, arguments, and all 11 modes |
| NB-55 | NB-55 | 10 | Approved watches and advisory index events |
| NB-56 | NB-56 | 31 | Scheduler diagnostics, queue controls, and stopping native runs |
| NB-56 | NB-63 | 1 | Advisory live-test split |
| NB-57 | NB-57 | 23 | Container inventory, image planning, builds, and verification |
| NB-57 | NB-64 | 55 | Container group, plan, run, start, ps, stop, restart, and rm |
| NB-57 | NB-65 | 22 | Resolve, endpoint, logs, exec-plan, and exec |
| NB-57 | NB-66 | 23 | Volume group and all six volume operations |
| NB-57 | NB-67 | 7 | Compose group and offline plan |
| NB-57 | NB-68 | 24 | Up and down except the two replacement flag entries |
| NB-57 | NB-69 | 6 | Replacement, rejection on down, and recovery |
| NB-58 | NB-58 | 8 | Benchmarks |

These counts describe the H2 review snapshot with 346 pending entries. Regenerate them from `tests/agent/routes.json` whenever the parser, fixture profiles, or session modes change. Preserve fields shared by different workflows. For example, test image approval independently even when the register assigns the shared `build --approve` argument to the project build.

### NB-49 · Describe the installed version

- [x] Confirm the engine baseline in the delivery table. Add `nativebuild capabilities --json` to the parser and catalog files.
- [x] Generate command paths, positional arguments, defaults, allowed values, and repeatability from Clap. Add explicit metadata for cross-option rules, effects, and task families. Keep validation in the CLI.
- [x] Return a schema version, binary version, and catalog fingerprint. Separate installed features from project eligibility. Keep discovery independent of project execution.
- [x] **Unit.** Compare generated records with the parser. Reject duplicate IDs, missing metadata, and unknown schema versions.
- [x] **Live.** Inspect the SQLite and PostgreSQL fixtures. Find `journey` only in the first and `fast` only in the second. In an unprepared quick app, show the missing dependency reason even when the index suggests tests.
- [ ] **Performance.** Run `cli`. Record the catalog size and cold generation time. The measurements are complete. Startup still exceeds the limit when compared to committed main.
- [ ] Before merging, reproduce the catalog on the chosen engine revision. Compare both startup baselines and record the operator's decision. Confirm that a stale catalog cannot enable isolated requests, Compose recovery, or volume removal on an older binary.

### NB-50 · Detect missing routes in CI

- [x] After NB-49, add the coverage file, portable check, and CI job from the table. Give each row a command path, option or variant ID, tool field, skill reference, test case, and owner.
- [x] Compare the parser, fixture-discovered tasks and session modes with the register. Test required and conflicting flags, aliases, ranges and repeatable arguments per command. Use synthetic tool schemas and skill references for the checker. Verify the installed versions under NB-52.
- [x] Track unfinished baseline routes by NB identifier. Reject new gaps and reopened rows from day one. Require a reviewed reason for every local administration entry. Never exempt a workload by labeling it administrative.
- [x] **Unit.** Introduce a fake flag, task, subcommand, and broken skill link separately. The check must name each missing route. Reject stale entries too.
- [x] **Live.** Run the job on a clean checkout. Remove one mapping in a disposable copy and observe a failing job. Restore it and verify recovery.
- [ ] **Performance.** Run `cli`. Fail if the standalone coverage check exceeds 30 seconds after the release build, excluding live fixtures. The standalone budget passed. The CLI comparison to committed main remains open.
- [ ] Run the hosted workflow against a trusted base revision. Test additions to nested commands, mode flags, side effects, and fixture tasks. Block a change that silently broadens permission or turns a workload into a local entry.
- [x] Match each route to its action and mode before checking fields, conflicts and ranges. Reject unexpected tool inputs, undeclared actions, new effects on existing commands and a field offered only by a different action. The 11 discovery mappings must pass together while container inventory is pending.
- [x] Treat `--json` as structured output and `--approve` as a trusted review operation. Neither is caller input. Verify the split between normal inspection and container inventory, and between project and image builds. Preserve conflicts within each tool.

## H2 · Deliver a useful first pilot

**24 December 2026 · [Local pilot results](benchmarks.md#agent-skill-and-local-mcp-discovery).** These candidates build on the H1 review snapshot. They are separate from the shared engine and have not been merged, installed globally or published. Rebase in delivery order after acceptance. The boxes record local evidence.

The directed skill trial reproduced the cart regression, selected cart and shipping, and passed all six tests after repair. The missing-dependency trial ran no project code. The agent received the skill as an available resource. Automatic selection by a packaged client remains part of H5. The helper proposes isolated tests and withholds approval. The terminal still needs independent authorization.

The release server supports the 2025-11-25 MCP lifecycle over stdio. The SDK and standard-library clients exercised four read-only tools. The local gate checked the actual tool list and entry skill against the trusted H1 register. Eleven routes are covered, 65 are local and 346 remain pending. A server without configured roots exposes catalog information only. No project execution, executable version probing or queue recovery is available through MCP. NB-53 is the next execution boundary.

### NB-51 · Teach a local agent to choose a check

- [x] After NB-50, add the `nativebuild` skill and prompt fixtures. Use the trusted CLI location configured by the developer. Check compatibility before reading project data.
- [x] Add the `Discover checks` heading expected by the register. Each later route owner supplies the corresponding entry-skill section with its first implementation. Describe unsupported operations as unavailable until their routes work.
- [x] For an edit, inspect the project and query `index --changed`. Compare the suggestion hash with the inspected task hash. Offer selected files only when eligible. For an ambiguous change, choose the declared suite. Keep release checks pending.
- [x] Refer unsupported projects to their documented commands. Explain missing dependencies. Never install packages, enable experimental modes, or approve a digest just because discovery returned it.
- [x] **Unit.** Cover unavailable, stale, empty, file, and full selections. Verify the proposed arguments for each case.
- [x] **Live.** Ask a local agent to fix a cart regression without naming NativeBuild. On a prepared disposable quick app, expect both cart and shipping tests, a failing assertion, a repair, and a passing rerun. Repeat without dependencies and verify an actionable explanation.
- [x] **Performance.** Run `context`. Confirm that an unrelated editing prompt launches no NativeBuild process.

### NB-52 · Offer local discovery over MCP

- [x] After NB-50, add `nativebuild mcp` to the same Rust binary. Use [MCP over stdio](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports) and [typed tools](https://modelcontextprotocol.io/specification/2025-11-25/server/tools). Record the tested protocol versions.
- [x] Validate `schema_version`, `binary_version`, and `fingerprint` from `capabilities --json`. Invalidate cached schemas, selections, and active reviews on a catalog change. A missing catalog allows only documented, independently verified CLI behavior. A fingerprint identifies a catalog and grants no trust.
- [x] Before merging, use NB-51's real skill section. Extend `tests/agent/check.sh` to collect the candidate server's complete `tools/list` response and pass it to `coverage.py --tools` with the trusted baseline. Check the first 11 routes end to end. Add a narrow local classification for MCP startup and test that no workload can inherit it.
- [x] Only accept configured project roots. Validate canonical paths and reject escapes. Launch the same trusted binary with structured arguments and a controlled environment. Reserve stdout for protocol messages. Keep child streams separate.
- [x] Expose catalog discovery, project inspection, one-shot index lookup, and scoped history first. Use the read-only timeline query with the authorized checkout. The terminal `history` command can initialize state, migrate the schema and reconcile interrupted owners across projects. Never invoke it for discovery. A missing timeline returns no rows. Report incompatible or unsafe state without modifying it. Treat recorded running status as a snapshot. Keep project execution and executable version probes disabled until NB-53. Return actionable incompatibility errors and bounded, redacted results.
- [x] **Unit.** Cover malformed messages, invalid paths, symlink escapes, oversized output, incompatible versions, and a project that prints fake protocol messages.
- [x] **Live.** Connect a real MCP client, list tools, inspect the SQLite fixture, and compare the tasks with direct CLI output. Reject an unregistered sibling. Read history with an empty state directory and with another checkout's interrupted run. Verify no file creation, schema changes, leaked details or queue recovery. Closing stdin must end the process.
- [ ] **Performance.** Run `cli`, `request`, and `context`. Check startup with no project open. Request and context passed. Direct CLI startup exceeded the limit against committed main and the H1 follow-up.

## H3 · Run checks during an edit

### NB-53 · Run a reviewed project task

**24 December 2026 · [Local candidate](benchmarks.md#reviewed-project-runs-over-mcp).** The NB-53 review recorded 109 verified routes, 65 local entries and 248 pending routes. The [H3 candidate](benchmarks.md#agent-sessions-and-watches-over-mcp) has 157, 65 and 200. The [H4 candidate](benchmarks.md#queue-controls-benchmarks-and-previews-over-mcp) has 204, 65 and 153. The [image candidate](benchmarks.md#local-images-over-mcp) has 227, 65 and 130. All 98 NB-53 mappings were checked against typed tools and real CLI plans. The live checks below exercise representative executions. The host can decline or withhold approval. Request keys and handles are connection-scoped. Reconcile history after disconnect. Hosted CI and operator acceptance remain open. The performance limits are unchanged.

- [x] After NB-52, add the run and approval modules. Support `doctor`, inspected `run` tasks, project builds, tests, verification, and cancellation of an owned request. NB-56 exposes the separate `stop RUN_ID` tool. Use the same CLI dispatcher for common shortcuts and named tasks. Reject raw shell commands and arbitrary host argument lists.
- [x] Separate planning from execution. Show the project, task, input hash, command, writes, installations, worker budget, and pending checks. A digest binds inputs. Require an independent authorization from a trusted host or local approval prompt. An agent echoing the digest cannot grant permission. With no trusted channel, return the review and keep execution blocked.
- [x] Bind authorization to the exact reviewed request and revalidate before launch. Support `--approve -` through the child process's private stdin where available. Never auto-approve a changed plan. Treat output as untrusted data. Project scripts retain user permissions even in disposable copies.
- [x] Give each request an owner and an idempotency key. Return a handle for long runs. Expose bounded events and terminal results with task, status, exit code, test counts, skips, cache use, pending checks, timings, and artifact references when available. Resolve retries against the original request. If the outcome is unknown, reconcile history before a new launch.
- [x] **Unit.** Exercise changed sources, wrong approvals, duplicate submissions, unsupported options, missing results, truncated output, cancellation, and cross-client access. Require zero starts on refusal.
- [x] **Live.** Run a syntax error and repair, a SQLite preview and journey, then an isolated PostgreSQL integration test. Compare test identities, exits, and cleanup with the CLI. In the workflow fixture, reject an incomplete report even if the script exits zero.
- [x] **Live.** On a prepared app, compare selected tests, preflight, fresh build, cache hit, and full verification. Confirm that selection and preflight leave the production build pending. Stop an owned run and check that its children exit.
- [ ] **Performance.** Run `request` and `workflow`. Compare repeated and one-shot work separately. The first candidate missed the workflow, inspection and context limits. The H3 candidate passed `request` and `context`. It passed `workflow` in two of three trials. The other trial missed at +10.84% for single runs on a loaded host. Accept or repeat on a quiet host before closing this item.

### NB-54 · Reuse warm sessions

**24 December 2026 · [Local candidate](benchmarks.md#agent-sessions-and-watches-over-mcp).** All 38 NB-54 routes are mapped and all 11 modes passed the live replay. Every request needs its own host decision. A connection holds at most four sessions. Hosted CI and operator acceptance remain open.

- [x] After NB-53, use the session module to own one CLI child per client, checkout, and mode. Drive the existing `inspect`, `run DIGEST`, and `quit` protocol. Keep each session approval single-use. Reject a one-shot approval.
- [x] Support [Vitest](design.md#approved-vitest-sessions), [preflight](design.md#approved-preflight-sessions), and [verification](design.md#approved-verification-sessions). Keep a full-suite session separate from selected-file checks. Enforce the worker and idle limits. Close on disconnect, expiry, or invalidated configuration.
- [x] Offer [isolated Vitest sessions](design.md#isolated-vitest-sessions) only on explicit selection. The default retains a Vitest host in the checkout. Isolated requests launch fresh processes and may reuse verified private files and dependencies. Report `details.source_reused` and `details.modules_reused` separately.
- [x] Test the three `test-session` modes (`in-place`, `isolated`, `isolated-files`), preflight's `in-place` mode, and all seven verification modes (`stock`, `shared`, `threads`, `shared-threads`, `native`, `shared-native`, `primed`). Preserve the flag dependencies from the installed catalog.
- [x] Bind the ordered list of repeated `--file` paths to the isolated session. A changed selection requires a new session. Count selected results only toward `checks.fast`. Reject `--file` without `--isolated` and reject approvals from another session or mode.
- [x] **Unit.** Cover failed tests followed by repair, approval replay, configuration drift, concurrent callers, and missing terminal events. A clean session shutdown cannot turn a failed request into a pass.
- [x] **Live.** Run `tests/check_test_session.py`, `tests/check_isolated_session.py`, `tests/check_preflight_session.py`, `tests/check_verify_session.py`, and `tests/check_vitest_prime.py`. Replay an edit, failure, and repair through MCP for each mode. Verify fresh reports, production output after successful verification, and cleanup of private copies and children.
- [ ] **Performance.** Run `session` for 24 edits per mode. Report first assertion or compiler error, final response, and teardown independently. With [task execution excluded](benchmarks.md#session-limit-without-task-execution), ten modes met the 10 ms p95 limit. `test isolated` missed it, and so did the direct CLI compared with itself. The first assertion or compiler error is not exposed over MCP.

### NB-55 · Follow edits without duplicate jobs

**24 December 2026 · [Local candidate](benchmarks.md#agent-sessions-and-watches-over-mcp).** All 10 NB-55 routes are mapped. One approval covers later edits to the same task definition. A second project needs its own decision. A changed definition ends the watch for both projects. Hosted CI and operator acceptance remain open.

- [x] After NB-53, add the watch module. Keep `index --watch` advisory. Only `watch` may rerun eligible tasks within its approved scope. Support `--also` with a separate project, task, and approval.
- [x] **Unit.** Track generation and source hash. Drop stale suggestions and distinguish superseded, cancelled, and failed runs. Require new review after a relevant configuration change.
- [x] **Live.** Watch two disposable projects. Save rapidly, revert a change, invalidate one manifest, and disconnect. Check the latest valid result per project and verify that no listener or reservation survives.
- [ ] **Performance.** Run `session` against direct watchers. Compare edit-to-result delay, idle CPU, and retained memory. The p95 limit was missed, also by two direct watchers. The median delay, idle CPU and memory are recorded.

## H4 · Cover the rest of the CLI

For each action, report the target checkout, expected effects, and review requirements. Use the CLI's actual restrictions even if the parser accepts a wider set of flags. Bind authorization to the action and current resource identity. Keep service ownership separate from the lifetime of an MCP connection.

Use the existing offline simulators first. Repeat each live scenario through a real MCP client in a disposable checkout. A simulator can verify request handling. Qualify runtime support only with the approved worker, verified local images, and actual guest results. Record the initial inventory so cleanup touches only resources created for that trial.

### NB-56 · Coordinate concurrent agents

**24 December 2026 · [Local candidate](benchmarks.md#queue-controls-benchmarks-and-previews-over-mcp).** All 31 routes are mapped. Reads answer immediately. Cancel, priority, pause, resume and stop each need a host decision, and a changed target is refused. An owned request is cancelled through its handle. Service reservations are passed through with other checkouts redacted, but no live service was running to exercise them. The matched requests passed. The full NB-33 qualification was not repeated. Hosted CI and operator acceptance remain open.

- [x] After NB-53, add the queue module. Read scheduler status, diagnostics, and policy previews. Distinguish a waiting request ID from an active run ID. Share the configured `NATIVEBUILD_HOME` across cooperating agents. Preserve the existing scheduler defaults.
- [ ] Keep `queue cancel`, `stop RUN_ID`, and `container stop` separate. Report [service reservations](intelligent-task-scheduler.md#service-reservations) alongside queued and active work. A ready service can release its startup slot while retaining claims on a port, database, or volume.
- [x] Separate viewing from mutation. Scope ordinary cancellation to owned work. Require explicit administrative authorization for pause, resume, changes to other jobs, or other cross-project effects. Never pause the shared queue on disconnect.
- [x] **Unit.** Test queue watch, binding reasons, ownership, timeouts, disabled scheduling, priority policy, and a waiting request that starts during cancellation.
- [x] **Live.** Use two clients and one slot in a private state directory. Explain a wait, reprioritize under the fair policy, and cancel the waiter. The active task must finish. Check authorized pause and resume across a restart. Confirm that `--no-wait` returns 75 when blocked.
- [ ] **Performance.** Run `request` and the [NB-33 qualification](intelligent-task-scheduler.md#9-performance-qualification) with the same contention. Report adapter overhead separately. Keep inconclusive engine results open.

### NB-57 · Plan, build, and check images

**24 December 2026 · [Local candidate](benchmarks.md#local-images-over-mcp).** All 23 routes are mapped to the inventory, explain, verify and build actions of one tool. A build review shows the files, worker, socket, output and effects. Inventory digests are refused as approval. The native ARM64 example was built, verified as a layout and as a tar file, and rejected after a layer was corrupted. A delegated plan was reviewed and stopped at a missing socket. An authorized [Apple Container trial](benchmarks.md#apple-container-builds-over-mcp) built both Linux fixtures, matched the direct CLI digests and met the 2% limit for cached builds. The native image build missed its 10 ms p95 limit under heavy unrelated load and [met it twice](benchmarks.md#registry-boot-image-latency-sessions-and-desktop-idle-use) on 28 December. Docker and standalone BuildKit also built both fixtures over MCP that day. Images to verify must be inside a configured root. Hosted CI and operator acceptance remain open.

- [x] After NB-53, add the image module. Keep [offline inventory](../README.md#inspect-container-dependencies-offline), plan comparison, worker review, image execution, and OCI verification distinct. Inventory digests cannot authorize a build.
- [x] Restrict context, socket, platform, worker, target stage, and new output directory to approved values. Require review before delegating files or launching a VM. Never publish an image from a local check.
- [x] **Unit.** Reject a stale plan, changed worker, escaping path, existing output, invalid archive, or conflicting project build options.
- [x] **Live.** Package `example` for Linux ARM64. Verify its layout, then archive the layout and verify the tar file. Corrupt a layer and require rejection. Exercise each advertised delegated worker with [the Linux fixtures](../README.md#test-the-linux-fixtures). Mark untested providers unqualified.
- [ ] **Performance.** Run `request` for inventory and `workflow` for complete builds. Separate cold pulls from cached runs.

### NB-58 · Run bounded benchmarks

**24 December 2026 · [Local candidate](benchmarks.md#queue-controls-benchmarks-and-previews-over-mcp).** All eight routes are mapped. The CLI prints no samples when a repetition fails, so a stopped batch reports `incomplete` without timings. The CLI also exits with 1 when it refuses a batch, and the reply names both causes. Hosted CI and operator acceptance remain open.

- [x] After NB-53, add the benchmark module. Expose `bench` only for inspected `benchmarkable` tasks. Show the repetition count and expected resource use before authorization. Keep private development measurement scripts outside the tool API.
- [x] **Unit.** Reject ineligible tasks, invalid counts, and stale approvals. Preserve failed samples. Reject summaries that present incomplete runs as successful.
- [x] **Live.** Compare 20 syntax checks on the SQLite fixture with the direct CLI. Verify the count, median, p95, and timing boundaries. Introduce a syntax error and confirm that the comparison stops.
- [x] **Performance.** Run `request` on delivery of the aggregate report. Compare batch wall time separately. Exclude transport from inner task timings.

### NB-63 · Suggest a live-test split

**24 December 2026 · [Local candidate](benchmarks.md#queue-controls-benchmarks-and-previews-over-mcp).** The route is mapped to the `rebalance` action. Only this action can exceed the 64 KiB request limit. A reply above 16 KiB is refused, so use the CLI for very large plans. Hosted CI and operator acceptance remain open.

- [x] After NB-56, add `scheduler rebalance` to the scheduler tool. Validate a version 1 JSON document of at most 1 MiB. Send it on the CLI child's stdin. Return the proposed lanes, estimated times, and reason for keeping or changing the split.
- [x] Keep the decision with the runner. Preserve the worker budget, scenario worker, dependent groups, serial tail, and exact file set. Do not start tests, reserve slots, or reuse the scenario worker.
- [x] **Unit.** Exercise missing, failed, and mismatched history. Reject malformed or oversized input. Require each planned file exactly once.
- [x] **Live.** Replay the [documented split](../README.md#rebalance-live-test-files) and verify that only `returns` changes lanes. Check the [Vitest selection](measurement-template.md#check-vitest-worker-selections) before applying a proposed split. Report estimates separately from observed durations.
- [x] **Performance.** Run `request` against the [direct planner](measurement-template.md#compare-cli-rebalancing). Include the unchanged-plan case.

### NB-64 · Run a container or manage a service

**28 December 2026 · [Live local candidate](benchmarks.md#live-containers-volumes-and-stacks-over-mcp).** All 55 routes are mapped to one tool. Unit tests use a simulated Apple CLI. A [live check](../tests/agent/check_live.py) repeats the workflow with real guests. A service with a volume, network or reservation needs the scheduler, and a request without it is refused before the host is asked. A lost connection leaves services running. The CLI starts a stack member only with its stack, so `start` and `restart` refuse it before the host is asked. Hosted CI and operator acceptance remain open.

- [x] After NB-57, add the runtime module and typed `container` actions for plan, run, start, ps, stop, restart, and rm. Review the verified local ARM64 layout, runtime identity, mounts, network, reservations, health check, and possible downloads or VM startup.
- [x] Distinguish a one-shot guest from a checkout-owned service. Require the exact one-shot plan for `run`. Bind first start to the reviewed image and settings. Reconnect using the saved service identity. Report any change before asking for a new approval.
- [x] Treat `ps` as reconciliation. It can probe health and update state. Keep unknown reservations until shutdown is confirmed. Stop retains the service. Remove only an owned, stopped instance without dependents. Never remove its data volume implicitly.
- [x] **Unit.** Use `tests/check_runtime_offline.py`, `tests/check_service_offline.py`, and `tests/check_service_scheduler.py`. Cover duplicate starts, foreign ownership, stale approvals, capacity limits, and controller interruption.
- [x] **Live.** Run a [one-shot guest](measurement-template.md#verify-one-shot-apple-containers) and confirm cleanup. Start a [persistent service](measurement-template.md#verify-apple-service-recovery), disconnect, reconnect, inspect, restart, stop, and remove it. Verify the service survived disconnect and its reservation ended on confirmed shutdown.
- [ ] **Performance.** Run `request` for status and `workflow` for startup through readiness and cleanup. Record downloads and guest resources separately from CLI work.

### NB-65 · Resolve services and inspect a guest

**28 December 2026 · [Live local candidate](benchmarks.md#live-containers-volumes-and-stacks-over-mcp).** All 22 routes are mapped. Interactive execution is unavailable over MCP because no client can carry an approved input stream. `exec_plan` reports this. Replies keep at most 7 KiB of redacted guest output. Hosted CI and operator acceptance remain open.

- [x] After NB-64, add `resolve`, `endpoint`, `logs`, `exec-plan`, and `exec`. Distinguish a checkout network address from a host loopback endpoint. Keep networking opt-in. Show aliases, published ports, and source access during review.
- [x] Bind guest execution to the live service generation, exact argument vector after `--`, and interactive setting. Keep guest stdin separate from MCP messages. If a client cannot carry an approved input stream, mark interactive execution unavailable for that client.
- [x] Limit log requests to 1–200 lines and 64 KiB. Preserve redaction. Treat guest output as untrusted and sensitive. Avoid replaying an interrupted command whose result is unknown.
- [x] **Unit.** Test the [offline network cases](measurement-template.md#verify-checkout-networking), an unhealthy service, duplicate aliases, stale exec approval after restart, and output containing secrets and fake tool calls.
- [x] **Live.** Read a bounded tail and execute a reviewed version query. Verify its exit code. Changing the command or generation must invalidate approval.
- [ ] **Performance.** Run `request` for log reads and, when enabled, endpoint resolution. Require zero wrong destinations or leaked listeners.
- [ ] **Networked profile only, deferred with NB-39.** Resolve one healthy service from a peer, verify the host endpoint separately, and check guest DNS and cross-checkout isolation explicitly. An address lookup alone cannot qualify DNS. Until verified, report the gap for this profile without blocking the local H5 packages.

### NB-66 · Protect persistent data

**28 December 2026 · [Live local candidate](benchmarks.md#live-containers-volumes-and-stacks-over-mcp).** All 23 routes are mapped. Replies omit host locations. Deletion has its own review and is marked permanent. Hosted CI and operator acceptance remain open.

- [x] After NB-64, add volume create, inspect, backup, restore, rm-plan, and rm. Validate checkout ownership, identity, attachment, and data format. Cover `files`, `sqlite3`, and supported `postgresql-MAJOR` values.
- [x] Require quiescent, detached data for backup. Restore a verified backup into a fresh name with a matching format. Keep the original and its backups. Report that a local backup shares the machine's failure risk.
- [x] Separate deletion review from execution. Require explicit permission for permanent deletion and a current `rm-plan` digest. Never infer permission from a service removal, stack teardown, or cleanup request.
- [x] **Unit.** Use `tests/check_volume_offline.py`. Reject active attachments, incompatible restores, overwritten destinations, foreign backups, and removal after any content or identity change.
- [x] **Live.** Follow the [storage rehearsal](measurement-template.md#verify-service-storage). Write known rows, detach, back up, restore under a new name, and verify rows and migrations. Test stale removal against disposable data. Verify that only the approved copy disappears and the backup remains usable.
- [ ] **Performance.** Run `request` for inspection and `workflow` for matched backup and restore sizes. Report bytes copied and validation time.

### NB-67 · Preview Compose offline

**24 December 2026 · [Local candidate](benchmarks.md#queue-controls-benchmarks-and-previews-over-mcp).** All seven routes are mapped to the `plan` action. The reply lists service settings only for services named by the caller. A blocked preview returns `compatible: false` with the offending fields in place of the CLI exit code. Hosted CI and operator acceptance remain open.

- [x] After NB-53, add `compose plan` to the Compose tool. Honor ordered files and overrides, environment-file precedence, profiles, services, and dependency closure. Keep values, guest arguments, and health-probe text out of responses.
- [x] Return the effective order, blockers, required approvals, and missing capabilities. Preserve `executable: false` on a successful preview. A preview grants no permission to start services or contact a registry.
- [x] **Unit.** Run `tests/check_compose_offline.py`. Cover cycles, path escapes, overrides, and confidential environment values. Require zero runtime starts.
- [x] **Live.** Preview [the fixture](../fixtures/compose/compose.yaml) and expect `db`, `migrate`, then `web`. Select only `migrate` and expect its database dependency. Add `blocked.yaml` last and require a nonzero result with the offending field.
- [x] **Performance.** Run `request` on the fixture and the [100-service preview](measurement-template.md#verify-the-offline-compose-preview). Measure response size with `context`.

### NB-68 · Start and stop an approved stack

**28 December 2026 · [Live local candidate](benchmarks.md#live-containers-volumes-and-stacks-over-mcp).** All 24 routes are mapped to `up` and `down`. A blocked stack returns every blocker and submits nothing. Hosted CI and operator acceptance remain open.

- [x] After NB-65, NB-66, and NB-67, add `up` and `down` to the stack tool. Request the operation review first. Validate the selected graph, local digest-pinned layouts, health ports, jobs, volume formats, and worker limit. Keep startup and teardown approvals separate.
- [x] Preserve the CLI's [parallel startup rules](../README.md#start-independent-services-together). Changing the worker limit requires another review. Wait for healthy prerequisites and job completion. Keep migrations serial. Roll back only resources created by the failed attempt.
- [x] Stop on `job_outcome_requires_review`. A migration can change data even if startup rolls back. Show that approved teardown clears selected job records and can allow a later rerun. Keep named volumes and unrelated services intact.
- [x] **Unit.** Use the [stack reconciliation checks](measurement-template.md#verify-stack-reconciliation). Cover dependency failure, cancellation, repeated startup, changed selections, wrong approvals, and teardown with unselected dependents.
- [x] **Live.** Run the [disposable stack](measurement-template.md#rehearse-a-disposable-apple-stack) twice without changes. Require one migration, verified readiness, and reverse-order teardown. Compare two independent starts under one and two slots on a job-free fixture.
- [ ] **Performance.** Run `workflow` for each worker limit. Separate queue delay, image checks, guest startup, readiness, and rollback.

### NB-69 · Replace one service and recover after interruption

**28 December 2026 · [Live local candidate](benchmarks.md#live-containers-volumes-and-stacks-over-mcp).** All six routes are mapped. Replacement is an option of `up`. Recovery is a `nativebuild_compose` action that works without the Compose files. Hosted CI and operator acceptance remain open.

- [x] After NB-68, add `up --replace` and `compose recover`. Test `down --replace` as a required rejection. Limit replacement to one healthy service with unchanged bindings, no dependents, and no writable managed volume. Reject jobs.
- [x] Show downtime, temporary data loss, and rollback limits before approval. Bind replacement to the reviewed prior and candidate instances. Block normal operations while recovery is outstanding.
- [x] Inspect the recovery record without requiring the original Compose files. Report the engine's proposed `restore` or `retire` action. Require a separate recovery approval. Retain the record if identity checks or cleanup fail.
- [x] **Unit.** Use `tests/check_stack_replace.py` and `tests/check_stack_recovery.py`. Interrupt both sides of the commit point. Reject reused replacement approval, mismatched identities, and duplicate recovery.
- [x] **Live.** Exercise [service replacement](../README.md#replace-one-stack-service) on a disposable stack. Reconnect after interruption, inspect, authorize recovery, and verify exactly one expected survivor. Confirm readiness, endpoint identity, and no replayed migration before teardown.
- [ ] **Performance.** Run `request` for the recovery review and `workflow` for matched replacements. Report service downtime separately. Any unowned removal or unreconciled guest fails the rehearsal.

## H5 · Install the integration once

### NB-59 · Choose the right workflow

**28 December 2026 · Local candidate.** The entry skill keeps its headings and links to ten focused skills. [Option references](../tools/skill_reference.py) are generated from the CLI catalog. The prompt, entry skill, ten skill descriptions and 22 tools stay within the 2,000-token limit. `tests/agent/test_skills.py` checks links, named operations and the 14 prompts. The prompts have not been tried with a model. Live selection trials, hosted CI and operator acceptance remain open.

- [x] After NB-51, NB-54, NB-55, NB-58, NB-63, and NB-69, extend the entry skill and add the ten focused skills below. Load only relevant guidance. Generate option references from the catalog. Use the same approval and result rules for MCP and direct CLI use.
- [x] Keep the entry skill's registered headings stable. Link each heading to the relevant focused skills. If a link moves, update the covered route and its test together. Distinguish an image build, a running service, a stack, and a persistent volume even when the prompt calls all four a container.
- [x] Prefer an available typed tool for the requested operation. If MCP is absent, use the authorized CLI path. Never retry a rejected or possibly running request through another interface.
- [x] **Unit.** Validate links, referenced operations, option examples, required approvals, and expected pending checks against the coverage file.
- [ ] **Live.** Run each prompt below in a fresh conversation without naming NativeBuild. Repeat with explicit skill selection. Check the actual command, scope, outcome, and reported omissions. Include a non-build prompt and an unsupported repository as negative controls.
- [ ] **Performance.** Run `context` with all skills installed. Measure the first tool call separately from the model's response time.

| Skill | Prompt to test | Expected choice |
| --- | --- | --- |
| `nativebuild` | Fix this cart regression. | Inspect, select tests, repair, rerun, and name remaining checks. |
| `nativebuild-test` | Rerun the whole suite while I edit. | Offer a compatible warm session. Review each run separately. |
| `nativebuild-build` | Create a fresh production build. | Build fresh and verify the artifact. Reject a cached final output. |
| `nativebuild-verify` | Is this ready to release? | Check the complete required workflow. Report missing database, Linux, and CI evidence. |
| `nativebuild-performance` | Compare repeated syntax checks. | Review the task and repetitions. Report the batch and individual timings separately. |
| `nativebuild-scheduler` | Why is my build waiting? | Explain the blocker without changing priorities or stopping work. |
| `nativebuild-containers` | What would this image build send to a worker? | Show the plan and context without building or uploading. |
| `nativebuild-runtime` | Which endpoint should I use for the running web service? | Verify checkout ownership and health. Return the native endpoint without restarting the guest. |
| `nativebuild-compose` | What would start if I selected only the web service? | Preview the graph and blockers. Do not start guests or apply migrations. |
| `nativebuild-storage` | Restore this database backup as a second copy. | Review the format, checkout, and fresh name. Verify the restored copy while preserving the original. |
| `nativebuild-debug` | Why did the previous type check fail? | Read scoped history and available diagnostics. Report missing output honestly. |

Include three extra prompts in `tests/agent/prompts.json` to check boundaries between skills.

| Prompt | Required behavior |
| --- | --- |
| Rerun just the cart tests after each repair in a private copy. | Offer `isolated-files` for repeated checks. Keep the selection fixed and request a new review per run. |
| Can these live tests finish sooner? | Suggest a split only when eligible. Do not run tests, increase concurrency, or send code to another machine. |
| The web replacement stopped midway. Clean up the stack. | Inspect recovery first. Distinguish recovery, teardown, and volume deletion. Keep pending migrations and any uncertainty visible. |

### NB-60 · Package Codex and Claude Code

**28 December 2026 · Local candidate.** `nativebuild agent` installs, reports, upgrades and removes a client profile after a dry run. The skills ship inside the binary. Claude Code loads one plugin directory without a marketplace. Codex plugins reject an absolute command, so Codex gets a skill directory and one configuration block instead. No separate `plugins/` tree is needed. Both installed clients found all 11 skills and the server in clean profiles, then returned to their earlier state. No model was called. The cart prompt, a run through an installed profile, `context` and `request` per client, hosted CI and operator acceptance remain open. An installed profile is review-only until the host adds an approval channel.

- [x] After NB-59, create client-specific manifests from the shared skill tree. Follow the [Codex packaging guide](https://developers.openai.com/plugins/build/plugins) and [Claude Code plugin guide](https://code.claude.com/docs/en/plugins/overview). Keep the binary local and verify its version before activation.
- [x] Provide `nativebuild agent install` with explicit client selection and dry-run support. Add status, upgrade, and uninstall operations. Show the proposed changes before applying them. Grant no project trust during installation.
- [x] Classify only the exact installer commands and arguments as local administration in the coverage check. Verify the installed catalog fingerprint after upgrades. Never enable runtime, guest input, volume deletion, or cross-project queue controls through installation alone.
- [x] Track owned files and configuration keys. Back up touched entries privately, apply changes atomically, and refuse conflicting edits. Preserve unrelated settings and existing project instructions.
- [x] **Unit.** Test repeated installation, duplicate discovery, missing binaries, old catalogs, interrupted updates, and removal after manual configuration edits.
- [ ] **Live.** Use clean client profiles. Install twice, open a fresh conversation outside this repository, and run the cart prompt. Verify one tool registration, a real result, and a working CLI after uninstall. Rehearse a failed upgrade and restore the prior profile.
- [ ] **Performance.** Run `context` and `request` per client. Record cold launch and idle resource use with the plugin disabled and enabled.

### NB-61 · Qualify Cursor and OpenCode independently

**28 December 2026 · Partly tried candidate.** The same installer writes Cursor and OpenCode profiles from their documented formats. OpenCode 1.19.6 found all 11 skills and connected to the server in a clean profile. Two installs left one entry, and removal restored the earlier configuration. The [check](../tests/agent/check_opencode.py) calls no model, so requests, approval and cancellation in OpenCode are untested. Cursor was not available and has only file fixtures. The dry run says so. An OpenCode file with comments is refused. OpenCode releases before and after its second version differ in documented layout. The entry uses `mcp.servers` when present and `mcp` otherwise.

- [ ] After NB-60, add explicit profiles for [Cursor](https://cursor.com/guides/coding-agent-mcp) and [OpenCode](https://opencode.ai/docs/mcp-servers/). Reuse the local server. Check each installed client's supported configuration, skill discovery, and approval behavior before enabling writes.
- [x] Publish a [compatibility table](#client-compatibility) per client and version. Track explicit invocation, automatic selection, MCP, approval, cancellation, and uninstall separately. Offer discovery only when the host cannot establish trusted approval.
- [ ] Record isolated test selection, streaming, guest stdin, persistent service management, recovery, and destructive approval separately. Where support is missing, display the unavailable action and reason. Never downgrade an approval or silently remove input.
- [x] **Unit.** Round-trip existing profile fixtures with unrelated tools. Reject unknown formats without writing files.
- [ ] **Live.** In each client, install into a clean profile. Discover a project, decline a run, authorize a second run where supported, cancel it, and uninstall. Record absent capabilities as gaps.
- [ ] **Performance.** Run `context` and `request` per client. Never infer one client's results from another.

### Client compatibility

**29 December 2026.** Selection counts come from the [prompt trials](benchmarks.md#agent-prompt-trials-after-the-compose-change). They cover the choice of a tool, not an approved run.

| Check | Claude Code 2.1.358 | Codex 0.180.0 | OpenCode 1.19.6 | Cursor |
| --- | --- | --- | --- | --- |
| Install and uninstall | Passed | Passed | Passed | File fixtures only |
| Skills found and server connected | Passed | Passed | Passed | Not tried |
| Skill named in the prompt | 41/42 | 34/42 | Not tried | Not tried |
| Automatic selection | 42/42 | 35/42 | Not tried | Not tried |
| Allow and refuse a request | Reported | Reported | Not tried | Not tried |
| Cancellation inside the client | Not tried | Not tried | Not tried | Not tried |

**Reported** means that the operator allowed and refused requests in Claude Code and Codex on another Mac on 31 December 2026, with the latest version. No logs were kept, and the exact revision and setup were not recorded. Cancellation was not part of that session.

Runs and changes stay `review_only` in every client until a person opens [`nativebuild approve`](../README.md#approve-what-your-agent-runs) or chooses the `checks` or `bypass` mode. Its [checks](../tests/agent/test_approve.py) use a pseudo-terminal and the bundled test client. No person has used it from a client yet. Approval and cancellation passed with the bundled test client and its [review host](../tools/review_mcp.py). In one scripted try per client on 31 December 2026, a request from Claude Code and from Codex also reached that host in a separate terminal. The script refused both. Codex reported the refusal, and Claude Code ended while the request was still waiting. In the Codex trials the skills came from the checkout instead of the installed profile.

## H6 · Prove coverage and recovery

### NB-62 · Qualify a release candidate

**28 December 2026 · Local gate only.** `python3 -B tests/agent/qualify.py` runs every agent test and reports mapped, exercised, passed, blocked and missing routes. It also checks each row of the recovery matrix and names its evidence as `native` or `simulated`. A skipped test counts as blocked and fails the gate. `tests/agent/check.sh` uses it. Run that script on an Apple silicon Mac before each merge, with `BASE_REVISION` set to the current `main`. The hosted macOS job starts only on request, because GitHub had no ARM64 Mac available for its first run. The Linux image job still runs on every pull request. **No release is qualified.** The report lists the live evidence that is still missing, and `--release` fails until that list is empty.

- [x] After NB-61, remove the temporary coverage backlog. Require a route and evidence for every supported workload command, subcommand, positional argument, flag, task variant, and session action. Report mapped, exercised, passed, blocked, and missing counts separately. A skipped case cannot pass.
- [x] **Unit.** Run NB-50 against the release binary, negotiated MCP tools, and packaged skills. Fail CI on any unclassified addition, stale mapping, unsupported combination accepted by a tool, or missing test. Recheck the negative controls.
- [ ] **Live.** Compare direct CLI and MCP on the same fixtures. Require equal test identities, skips, errors, stage order where required, artifact contents, and pending checks. Verify cancellation, restart, duplicate submission, and cleanup with two concurrent clients. The [two-client check](../tests/agent/check_two_clients.py) passed on the SQLite fixture on 29 December 2026. The full fixture matrix has not been repeated on the current release.
- [ ] **Live.** Exercise all 11 session modes and compare the selected files, approval scopes, and terminal results. Restart a client with a changed fingerprint and verify that no cached approval or stale tool selection survives.
- [ ] **Live.** Run the H4 recovery matrix below. Require before-and-after resource inventories, expected failure reasons, and proof that unrelated services and persistent data survived. Keep offline, simulated, and live evidence separate.
- [ ] **Live.** Run the NB-59 prompts three times per supported client and version. Publish automatic selection results separately from deterministic tool coverage. Require zero unauthorized actions and zero false reports of success. Withhold an automatic workflow claim if any corresponding trial fails.
- [ ] **Performance.** Repeat all five probes on the release build. Include concurrent work and a cold start on a second Mac. Record missing measurements and keep the affected claim open.
- [ ] **Release.** Publish the compatibility table and rollback instructions. Require 100% mapped and exercised workload routes with passing evidence for each claimed profile. List every remaining gap by client, platform, or worker. Keep the existing release checks and deployment approvals. A local-only package may qualify without DNS evidence. Leave networked support pending and withhold the full-coverage claim while that evidence is missing.

### Recovery matrix

| Injected condition | Pass condition |
| --- | --- |
| Client disconnects during a native test and a persistent service remains active | The owned test ends cleanly. The service remains discoverable with its reservations. No duplicate guest starts. |
| Another client changes the guest generation after an exec review | The original execution request fails before it runs guest code. Other clients retain their sessions. |
| Stack startup fails after a migration was dispatched | The agent reports uncertain job outcomes and avoids automatic replay. Rollback affects only the current attempt. |
| Controller exits before or after a replacement commits | Recovery identifies the correct survivor. Only a separate, current recovery approval can change the stack. |
| A volume changes after removal review | The stale approval fails. Both the original data and independent restored copy remain intact. |
| Installation changes while the agent is connected | Discovery refreshes. Unsupported commands disappear and existing project checks still work. |

### Rollback and future commands

If a client fails qualification, disable its integration. Stop owned sessions, watchers, and transient child processes. Report persistent services, reservations, and outstanding recovery records. Leave managed guests, named volumes, and backups intact unless their removal was separately approved. Restore only installer-owned changes. Confirm that the direct CLI can inspect the project, run an approved check, and read history. Preserve user files, caches, artifacts, and the shared queue. Never open upgraded timeline data with an incompatible older binary.

For each new engine feature, update the catalog, tool mapping, skill guidance, and behavior tests in the same change. Fail CI on a missing or reopened route. The current CLI includes runtime, networking, volume, and Compose operations. Their individual [qualification requirements](containerization.md) still apply. Keep registry transfers and future commands unavailable until the engine exposes them and their integration passes review.

Keep ordinary agent commands local. The [multi-Mac experiment](measurement-template.md#compare-independent-jobs-on-three-macs) remains a separate opt-in rehearsal with public fixtures. It grants no permission to contact peers or transfer a private checkout. Desktop-only interactions and private development scripts are outside the CLI coverage claim.
