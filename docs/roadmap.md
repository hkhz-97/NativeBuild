# NativeBuild roadmap

**The first milestone is a reliable local check after an edit.** Start with a CLI that reports the first useful error and shows which checks are still pending. The current priority is production builds and complete test suites for existing applications. Before the desktop UI, [qualify a complete workflow without Docker](containerization.md) that combines native checks with Linux containers.

The [CLI](../README.md) packages static files and supports the first local checks. Checked items have local evidence. Open items still need work or external evidence. The identifiers describe reviewable changes, not existing GitHub issues. The two example workloads are synthetic. See the [design](design.md) for boundaries and [upstream research](upstream.md) for source references and regression cases.

## Delivery plan

| Phase | Demo | Proposed merge order | Effort | Cumulative |
| --- | --- | --- | ---: | ---: |
| A · Baseline | Inspect a project, run a trusted check, stop it and read the timeline | NB-01 → NB-02 → NB-03, plus NB-06 | 2–3 days | 2–3 days |
| B · SQLite web app | Get fast feedback and verify the full HTTP journey on disposable data | NB-04 → NB-07 → NB-08 | 3–5 days | 5–8 days |
| C · PostgreSQL test suite | See direct tests first, then the full suite and database results | NB-05 → NB-09 → NB-10 → NB-11 | 5–8 days | 10–16 days |
| D · Linux images | Explain the selected worker and boot both images on the target platform | NB-12 → NB-13 → NB-14 | 5–8 days | 15–24 days |
| D2 · Application builds and test suites | Compare real production output and test coverage against the project commands | NB-19 → NB-20 → NB-21 | TBD | TBD |
| D3 · [Task scheduling](intelligent-task-scheduler.md) | Run competing checks across projects and recover interrupted work | NB-22 through NB-33 | TBD | TBD |
| D4 · [Image builds without Docker](containerization.md#d4--build-images-without-docker) | Inspect dependencies and export verified OCI images | NB-34 → NB-35 | TBD | TBD |
| D5 · [Container runtime](containerization.md#d5--run-and-schedule-containers) | Run by digest and schedule services alongside native jobs | NB-36 → NB-37 → NB-38 | TBD | TBD |
| D6 · [Networks and volumes](containerization.md#d6--connect-and-persist-services) | Connect services and restore persistent data | NB-39 and NB-40 | TBD | TBD |
| D7 · [Compose compatibility](containerization.md#d7--run-existing-compose-projects) | Start, update, and stop an existing stack | NB-41 → NB-42 | TBD | TBD |
| D8 · [Registry, CI, and migration](containerization.md#d8--publish-verify-and-migrate) | Verify the full workflow on a clean Mac without Docker | NB-43 → NB-44 → NB-45 | TBD | TBD |
| E · Desktop | Control both projects from the macOS menu bar and main window | NB-15 → NB-16 | 5–8 days | TBD |
| F · Pilot | Install, recover and roll back on a second Mac | NB-17 → NB-18 | 3–5 days | TBD |

The original estimates assumed one experienced developer, existing application checks, a working database service and access to approved Linux workers. Revisit the remaining schedule after measuring application builds and test suites. External worker access, signing and staging can affect delivery.

### Dependencies

First record the 0.1.0 baseline and prepare two disposable fixtures based on the [synthetic workloads](design.md#two-synthetic-workloads). Give each fixture a known passing check and a reproducible failure. Keep the fixtures independent of private repositories.

Start each change from the main branch in its own worktree after its prerequisites land. Arrows below show prerequisites, including work that can proceed in parallel. The phase table gives the suggested order for one developer.

```mermaid
flowchart LR
  Base[0.1.0] --> A1[NB-01] --> A2[NB-02] --> A3[NB-03]
  Base --> A6[NB-06]
  A3 --> B4[NB-04] --> B7[NB-07] --> B8[NB-08]
  A3 --> C5[NB-05] --> C9[NB-09] --> C10[NB-10]
  B8 --> C11[NB-11]
  C10 --> C11
  A3 --> D12[NB-12] --> D13[NB-13]
  A6 --> D13
  D13 --> D14[NB-14]
  B8 --> D14
  C10 --> D14
  C11 --> G19[NB-19] --> G20[NB-20] --> G21[NB-21]
  B8 --> G19
  CLI[Current CLI] --> S22[NB-22] --> S23[NB-23] --> S24[NB-24] --> S25[NB-25]
  S25 --> S26[NB-26] --> S29[NB-29]
  S25 --> S27[NB-27] --> S29
  S22 --> S28[NB-28] --> S29
  S27 --> S30[NB-30] --> S32[NB-32]
  S29 --> S31[NB-31] --> S32 --> S33[NB-33]
  D12 --> C34[NB-34] --> C35[NB-35] --> C36[NB-36] --> C37[NB-37]
  D13 -->|worker adapters| C35
  D14 -->|fixture checks| C36
  S30 --> C37
  C37 --> C38[NB-38]
  S31 --> C38
  C37 --> C39[NB-39]
  C37 --> C40[NB-40]
  C34 --> C41[NB-41] --> C42[NB-42]
  C38 --> C42
  C39 --> C42
  C40 --> C42
  C35 --> C43[NB-43] --> C44[NB-44]
  S32 --> C44
  C42 --> C44 --> C45[NB-45]
  S33 --> C45
  C45 --> E15[NB-15]
  S33 --> E15
  G21 --> E15 --> E16[NB-16]
  D14 --> E16
  E16 --> F17[NB-17] --> F18[NB-18]
```

NB-06 can start immediately. After NB-03 the two workloads and image planner can proceed independently. If worker access is delayed, continue with D2 locally. Start NB-22 on the current CLI while NB-21 remains open. NB-34 can use the existing offline planner. The NB-13 and NB-14 arrows into D4 and D5 require only the named capabilities. Complete NB-21, NB-33, and NB-45 before starting NB-15.

### Evidence for each change

- Start from the [README check](../README.md#try-it). Keep the existing CLI syntax and its four verified builds and ten rejected inputs passing. Add a failing case for each new behavior before implementing it.
- Run the unit checks and the live scenario below. Save the source hash including local edits, run ID, profile, toolchain, outcome and measurements locally. Keep credentials, raw logs, application code and real profiles outside this repository.
- Measure the same operation on the previous main branch first. For a new operation use the direct project command or the absolute budget below. Follow the [benchmark protocol](design.md#measuring-an-improvement). Overhead means the difference in median wall time including startup. Timing budgets are proposed targets. Missing evidence stays pending.
- Block promotion on a missed known regression, false success, cross-project data access or unexplained mismatch. Disable an optimization that misses its budget and repeat the reference run. Keep the existing full check available.
- Get user review of changed interactions before merging NB-01, NB-02, NB-07, NB-09, NB-10, NB-11, NB-12, NB-13, NB-19, NB-20, NB-21, NB-15, NB-16 and NB-18. Each change includes its corresponding tests and any required manifest or lockfile updates.

## A · Baseline

[Local measurements](measurement-template.md) cover the two synthetic fixtures. The CLI supports isolated checks, previews and production builds. Real CI targets remain unverified. The local timing sample measures repeated processes with fresh workspaces.

### NB-01 · Inspect without executing project code

- [x] Start after the 0.1.0 baseline. Work in `src/main.rs`, `src/detect.rs`, `src/image/oci.rs`.
- [x] Keep the OCI writer separate. Add read-only `doctor` and `inspect` commands and an explicit `run` for one approved task. Report missing tools and version mismatches.
- [x] **Test.** Use an unknown project whose script would create a marker. Inspection and a denied run must leave it absent.
- [x] **Demo.** Inspect both profiles. Authorize one task and confirm that only its intentional error appears.
- [x] **Measure.** Compare both input sizes in `check.py` with 0.1.0. Investigate a median slowdown above 10%.

### NB-02 · Tie results to one source snapshot

- [x] Start after NB-01. Work in `src/task.rs` and `src/timeline.rs`.
- [x] Store the timeline in SQLite. Emit versioned JSON events with task, run ID, source hash, timestamps, state, exit code and skip reason. Keep fast, full, database, Linux and CI states separate.
- [x] **Test.** Simulate delayed success, duplicate events, cancellation and restart. Filter a synthetic secret before storage.
- [x] **Demo.** Start two edits in succession. Cancel the older one. Its late output must leave the new error visible. Check that the owned child releases its port.
- [x] **Measure.** Time the stop request to the first visible acknowledgement. Fail above 2 s. Track process exit separately.

### NB-03 · Make the reference runs repeatable

- [x] Start after NB-02. Work in `src/bench.rs`, `src/workspace.rs`.
- [x] Separate preview, test and build directories. Allow only approved tasks and variables. Block deploys in benchmark mode. Export aggregate timing only.
- [x] **Test.** Vary the lockfile and toolchain. Try two projects with the same name, a prohibited deploy task and a fake credential.
- [x] **Demo.** Run cold and warm type checks for both profiles. Confirm unchanged source files, original databases and development servers.
- [x] **Measure.** Compare warm CLI and direct type checks. Investigate overhead above 250 ms.

### NB-06 · Identify the target platform and existing worker

- [x] Start after the 0.1.0 baseline. Work in `docs/measurement-template.md`.
- [ ] Create a blank timing sheet. Read existing CI records without triggering a job. Record the source, platform, stage, worker authorization and time spent waiting, uploading, building and starting.
- [x] **Test.** Include overlapping jobs, a missing timestamp and a cancelled run. Do not double-count concurrent jobs.
- [ ] **Demo.** Trace a completed run to its source and target per profile. Mark any unverified target unavailable and continue locally.
- [ ] **Measure.** Reconcile measured elapsed time with the pipeline clock to within 1 s. Mark incomplete comparisons unknown.

## B · SQLite web app

**Complete for the synthetic SQLite web app.** The [fixture](../fixtures/sqlite-web/web.mjs) and [embedded Node adapter](../src/node/sqlite.mjs) share the same database handle. The Rust CLI owns the snapshot, process group, cancellation and status. Read checks run serially. The preview serves a hashed source script. The [production build](../fixtures/sqlite-web/build.mjs) uses esbuild and verifies the exported assets over HTTP. See the [local measurements](measurement-template.md#sqlite-web-profile) and [reproduction steps](../README.md#build-the-web-fixture).

### NB-04 · Isolate each journey

- [x] Start after NB-03. Work in `src/task.rs`, `src/node/sqlite.mjs`.
- [x] Use a pinned Node version, synthetic data, a unique temporary directory and a dedicated SQLite file. Check server identity, loopback port and database ownership before the first write.
- [x] **Test.** Reject an occupied port, foreign server or mismatched directory before any POST. Test cancellation.
- [x] **Demo.** Run a journey and cancel the next one. Hash a separate sentinel database before and after. Only the run’s temporary files may change.
- [x] **Measure.** Compare against the same isolated journey run directly. Include setup and cleanup. Investigate overhead above 500 ms.

### NB-07 · Verify every role against an owned preview

- [x] Start after NB-04. Work in `src/node/sqlite.mjs`, `tests/sqlite.rs`.
- [x] Show the preview URL, logs and stop action. Let the full script invoke its own journeys exactly once. Preserve mutation order and disable automatic redirects.
- [x] **Test.** Fail on an empty route list, wrong role, unexpected redirect, missing content or failed transaction.
- [x] **Demo.** Compare direct and CLI runs on fresh databases. Match every generated route, permission, HTTP response and logical database result. A blocked listener must fail the run before any HTTP checks can pass.
- [x] **Measure.** Record serial time per route and total overhead. Keep overhead below 5%. Only then try connection reuse and 2 or 4 concurrent read-only requests.

### NB-08 · Return the first useful web app result

- [x] Start after NB-07. Work in `src/incremental.rs` and `src/task.rs`.
- [x] Run incremental type checks and standalone journeys with separate writable files. Invalidate compiler state on installation input changes.
- [x] Support opt-in dependency installation with npm lockfile v3. Reinstall only when installation inputs change.
- [x] **Test.** Seed a type error, a permission failure and a lockfile change. Check invalidation without concurrent writes to shared build output.
- [x] **Demo.** Fix an error with a preview running, repeat full verification and fetch a hashed bundle and a public asset.
- [x] Compare cold and warm production builds using an application with a production bundler.
- [x] **Measure.** Target a median of 5 s or less from a scripted edit to the first relevant result.
- [x] Repeat with automatic save detection for one project. The [acceptance run](../tests/measure_phase_b.py) checks errors, fixes, full verification, preview continuity and build cache invalidation. NB-11 extends this to two projects.

## C · PostgreSQL test suite

**Complete for the synthetic profiles.** The [Vitest suite](../fixtures/postgres-suite/package.json) runs direct and related tests, a full project command and a separate PostgreSQL 18 migration check. The [live tests](../tests/phase_c.py) and [measurements](measurement-template.md#vitest-and-postgresql) cover both success and failure. Multi-project watching is opt-in. The local sample met the latency and overhead budgets. It does not establish a 20% full-suite improvement.

### NB-05 · Show direct tests before related tests

- [x] Start after NB-03. Work in `src/node/vitest.rs`, `fixtures/postgres-suite/`.
- [x] Use the project’s pinned Vitest. Show direct tests immediately, then run `vitest related --run`. Explain the selection. Widen it for uncertain dependencies even when results are nonempty.
- [x] **Test.** Use the [Vitest cases](upstream.md#vitest) for indirect imports and computed paths. Escalate empty sets, shared infrastructure, deletions, migrations, setup, lockfile or configuration edits to a broad run.
- [x] **Demo.** Edit a leaf module and then a shared one. Show the larger selection. Keep the fast run offline without database credentials.
- [x] **Measure.** Target a median of 10 s or less to the first useful result. Time the related phase separately.

### NB-09 · Preserve the full project check

- [x] Start after NB-05. Work in `src/node/gate.rs`, `fixtures/postgres-suite/full.mjs`.
- [x] Keep the project’s full command authoritative. Refresh generated types for route or config changes. Read the required test count from the current checkout.
- [x] **Test.** Reject stale reports, failed processes, cancellation and zero tests even with exit code zero. Require a fresh report and enough passing tests.
- [x] **Demo.** Match the reference type check, lint, dependency checks and test counts. Seed a failure outside the direct selection. The full command must catch it.
- [x] **Measure.** Compare standalone runs with 1, 2 and 4 workers. Record p95 and swap. Keep the original full command unchanged and overhead below 5%.

### NB-10 · Run migrations against disposable PostgreSQL

- [x] Start after NB-09. Work in `src/services/postgres.rs`, `src/node/integration.rs`.
- [x] Start an isolated PostgreSQL 18 instance on request. Accept only the connection issued for this run. A missing database leaves integration skipped and overall verification incomplete.
- [x] **Test.** Exercise a foreign URL, unreachable service, failed migration and interrupted cleanup.
- [x] **Demo.** Apply migrations and run integration tests on an empty database. Break a migration and repeat. Remove only the owned instance and test data.
- [x] **Measure.** Measure startup, migration, tests and shutdown. Compare equivalent direct runs and investigate overhead above 5%.

### NB-11 · Watch both projects on one Mac

The [two-project watcher](../README.md#watch-both-projects) shares a single heavy job slot across CLI processes. Short checks stay available while a build or database transaction runs.

- [x] Start after NB-08 and NB-10. Work in `src/watch.rs`, `src/core/scheduler.rs`.
- [x] Debounce file events, ignore generated output and rescan after gaps or branch changes. Prioritize short checks. Start with one heavy job at a time on 16 GB.
- [x] **Test.** Use the [macOS deletion case](upstream.md#notify). Supersede stale fast checks without interrupting an active mutation.
- [x] **Demo.** Save in one project during a build in the other. Check the latest error, selection and independent statuses. Replay all known failures through the full checks.
- [x] **Measure.** Time from save against the 5 s and 10 s targets. Require at least 20% lower median time on identical full workloads to claim the full route is faster. Check p95 and swap.

## D · Linux images

The [Linux CLI](../README.md#build-a-linux-image) and both fixture targets have run on a local Docker Desktop ARM64 worker. Apple Container and standalone buildctl have adapter tests only. No native AMD64 worker or application CI reference was available. These results do not authorize a release or a change to any existing build pipeline.

### NB-12 · Explain the route before sending any files

- [x] Start after NB-03. Work in `src/image/plan.rs`, `src/image/context.rs`.
- [x] Show the target, reachable stages, context size, worker and reasoning in `explain`. Mark unresolved details unknown. Keep `build` local by default. In `auto`, require an approved worker for the whole complex build.
- [x] **Test.** Cover ignore overrides, symlinks, conflicting destinations, stage references, inherited triggers and unknown frontends. In `native-only` reject unsupported input with a location when possible.
- [x] **Demo.** Inspect both workloads offline. Compare their file lists with the official frontend on synthetic inputs. Exclude secrets, test data and generated output before transfer.
- [x] **Measure.** Use 10,000 small files. Investigate planning above 2 s median. Require zero network bytes during offline inspection.

### NB-13 · Export an image with an approved worker

- [x] Use the synthetic NB-06 profiles and NB-12 planner. Work in `src/image/apple.rs` and `src/image/buildkit.rs`.
- [x] Normalize OCI archives and layout directories behind one verified result. Bind approval to the selected CLI, platform and worker and isolate client configuration.
- [ ] Run Apple Container locally and an approved native AMD64 worker. Verify cache isolation across separate worker trust domains.
- [x] **Test.** Reject an unavailable worker, interrupted connection, invalid archive members, wrong platform and incomplete output. Never reroute to an unapproved host.
- [x] **Demo.** Build a synthetic multi-stage image. Inspect it with an independent tool, compare the scratch example with BuildKit and boot the runnable fixture on its target platform.
- [x] **Measure.** Compare against the same worker directly, including context and export. Investigate overhead above 5% and report transfers and apparent cache misses in the [image sample](measurement-template.md#linux-images).
- [ ] Measure peak guest memory attributable to each build. The engine capacity alone cannot establish usage.

### NB-14 · Verify both application images

- [x] Start after NB-08, NB-10 and the local NB-13 adapter. Work in `src/image/verify.rs`, `tests/phase_d.py` and the two fixture roots.
- [x] Build both synthetic Dockerfiles at their `runtime` targets. Bind smoke results to the tested digest and test the fresh-pull and no-cache options.
- [ ] Reproduce the original application Dockerfiles, targets and cache policies when approved reference workflows become available.
- [x] **Test.** Remove an asset or font, set an incorrect version and try the wrong architecture. Each case must fail the relevant check.
- [x] **Demo.** For SQLite verify static assets, role journeys and a writable temporary volume. For PostgreSQL verify native modules, text rendering, fonts, migrations, writable cache, non-root execution and the versioned health endpoint.
- [x] **Measure.** Compare the same targets and pinned base after source edits, record cache effects and check paired manifest digests.
- [ ] Establish semantic parity and at least 20% lower median end-to-end time in equivalent cache states before expanding native build logic. The shared-worker comparison did not meet this threshold.

## D2 · Application builds and test suites

**Active priority.** Use disposable copies of existing applications. Keep private measurements, source code and project names outside the public files. See [application commands](../README.md#build-and-test-a-nextjs-app) and the [comparison protocol](measurement-template.md#application-builds-and-tests).

### NB-19 · Produce a standalone build

- [x] Recognize approved Next.js builds, copy the installed dependencies and restore only the matching build cache.
- [x] Validate and export the standalone server, static files and public assets. Check that a publication conflict preserves earlier output.
- [x] Compare the application route manifests and public file hashes with direct production builds on two disposable copies.
- [x] Boot both exported servers. Compare root redirects and representative static and public assets with the npm builds.
- [x] Edit a synthetic page and public file, reject the old approval, then check the new rendered content with the build and compiler caches restored.
- [x] Keep the build path consistent for compiler caches. Always create a fresh directory, fall back on collisions and check the exported assets after edits.
- [x] Compare edits to an imported TypeScript module and check the actual response in each standalone export.
- [x] Use independent copy-on-write clones on supported volumes. Check that surviving writers cannot alter exported files or the compiler cache.
- [x] Offer opt-in local build reuse with dependency and artifact fingerprints. Measure reuse separately from recompilation.
- [x] Add a page and public asset to both disposable applications. Verify rejection of the old approval, a real rebuild, matching route maps, compiled page content and public file hashes.
- [ ] Verify rendered content behind the application login. The unauthenticated smoke test matched the reference redirect.

### NB-20 · Run the project’s tests

- [x] Run Vitest using the declared project scope. Check file and assertion counts, including skipped and todo tests, against a fresh report.
- [x] Offer an advisory affected run with a broader fallback. Keep a passing subset separate from complete verification.
- [x] Compare isolated worker threads and a per-run Node compile cache with the declared test selection. Keep the project defaults for verification.
- [x] Offer separately approved threaded verification and database runs. Preserve stage order, migration checks and incomplete coverage reporting.
- [x] Diagnose generated UUIDs in test titles while retaining the exact comparison of test paths, titles and outcomes.
- [x] Start a disposable PostgreSQL cluster and verify the SQL migration filenames on the owned server before running database tests.
- [ ] Match the complete project workflows, including any restart checks and required external services. Record omitted checks explicitly.

### NB-21 · Verify coverage and speed before desktop work

- [x] Combine lint, project type generation and compilation, tests and a production build on one approved snapshot. Stop on failure.
- [x] Measure direct and CLI builds and tests. Include inspection time and sampled low, median and peak process-tree CPU and resident memory.
- [x] Read shared inspection inputs once, validate cloned packages in parallel, and measure synchronous cleanup on a real application tree.
- [x] Pass successful project compiler state to the Next.js stage in verification. Test failed checks, interrupted workflows and test teardown that removes the compiler cache.
- [x] Remove duplicate validation before staging a standalone build. Record completion only after a successful export.
- [ ] Reduce preparation, publication and cleanup time on cache misses. Compare with npm using identical worker and compile-cache settings, and investigate peak memory during edited builds.
- [ ] Compare failures, skips and test identities with each complete reference workflow. Run repeated cold, warm and edited pairs. Keep the release checks in place.
- [ ] Demonstrate a substantial, repeatable reduction in time to feedback and full workflow time without dropping checks. Investigate setup overhead and resource regressions before enabling the desktop phase.

## D3 · Task scheduling

The [scheduler plan](intelligent-task-scheduler.md#delivery-order) lists the ticket dependencies, tests and performance budgets. Use disposable fixtures. Keep existing project workflows in place.

- [x] [NB-22](measurement-template.md#scheduler-baseline) measures the original single-slot CLI, including preparation before admission.
- [x] [NB-23](measurement-template.md#scheduler-policy-preview) previews validated machine, project and CLI settings. Review the policy contract before enabling it.
- [x] [NB-24](intelligent-task-scheduler.md#static-scheduling) adds opt-in atomic slot and resource reservations. Heavy work still uses the original exclusive lock by default.
- [x] NB-25 adds a persistent queue, cancellation and recovery when an owner exits.
- [x] [NB-26](measurement-template.md#static-scheduler-benchmarks) queues before snapshot creation and checks approvals after waiting.
- [x] [NB-27](measurement-template.md#fair-scheduling) adds rotation across projects, bounded priority and aging. Fair and strict FIFO modes share the same capacity and resource checks.
- [x] [NB-28](measurement-template.md#native-resource-measurements) samples process and host resources on macOS when requested.
- [x] [NB-29](measurement-template.md#adaptive-scheduling) adds CPU and RAM budgets with pressure recovery. Adaptive scheduling remains opt-in after the mixed-workload comparison.
- [x] [NB-30](measurement-template.md#queue-controls) adds queue controls, wait explanations, scheduler diagnostics and no-wait reservations.
- [x] [NB-31](measurement-template.md#workflow-scheduling) coordinates verification under one reservation, keeps manual tests independent and replaces stale watch generations. Explicit build reuse waits for a verified artifact.
- [x] [NB-32](workflow-pilot.md) verifies the disposable two-group reference workflow and rehearses rollback. The [comparison](measurement-template.md#reference-workflow-comparison) covers direct Node, the original queue and three NativeBuild modes. Existing projects keep their current route.
- [x] [Repeated workflow checks](workflow-pilot.md#repeat-a-trusted-workflow) share one Node launch across approved attempts. [Measure single runs separately](measurement-template.md#direct-node-and-repeated-workflows) on the same Node executable.
- [ ] NB-33 qualifies the default policy under sustained load and tests rollback. Keep the [NB-21 requirements](#nb-21--verify-coverage-and-speed-before-desktop-work) for coverage and single-workflow speed.

## D4 · Image builds without Docker

- [x] [NB-34](measurement-template.md#offline-container-inventory) inventories container dependencies offline, proposes routes and identifies unknowns. Live compatibility remains open.
- [ ] NB-35 has [offline adapter and comparison checks](measurement-template.md#apple-container-and-standalone-buildkit). Verify both fixture images with a live Apple Container builder and an independent BuildKit worker. [Check cold, warm, edited, and cancelled builds](containerization.md#d4--build-images-without-docker).

## D5 · Container runtime

- [ ] NB-36 runs a verified image by digest. Repeat the NB-14 smoke checks without a Docker daemon.
- [ ] NB-37 adds service lifecycle controls, logs, command execution, and recovery after a CLI restart.
- [ ] NB-38 extends the [existing scheduler](intelligent-task-scheduler.md) to track long-lived services and VM resources alongside native jobs. [Verify mixed workloads and cancellation](containerization.md#d5--run-and-schedule-containers).

## D6 · Networks and volumes

- [ ] NB-39 isolates project networks and service names. Test loopback access from native tasks and collisions between checkouts.
- [ ] NB-40 separates persistent volumes from disposable databases and caches. [Rehearse backup and restore](containerization.md#d6--connect-and-persist-services) before moving any project data.

## D7 · Compose compatibility

- [ ] NB-41 reads existing Compose files offline and reports every unsupported field. Maintain a [versioned compatibility table](containerization.md#d7--run-existing-compose-projects).
- [ ] NB-42 implements project-scoped `up` and `down`. Verify dependency order, health checks, migrations, partial startup failures, and repeat operations.

## D8 · Registry, CI, and Docker retirement

- [ ] NB-43 pulls and pushes verified OCI images with explicit destinations and scoped credentials.
- [ ] NB-44 compares the complete Linux workflow with the existing CI reference on each required architecture. Retain the release checks and approvals.
- [ ] NB-45 runs the [clean-machine rehearsal](containerization.md#clean-machine-rehearsal). Prove each required profile works without Docker, including rollback, before proposing removal.

Use the [containerization plan](containerization.md#delivery-order) for dependencies, file ownership, test scenarios, performance budgets, and operator review of new commands. Record CPU and RAM low, median, and peak for native processes, services, and VMs separately. Keep the estimates open until the live runtime and compatibility probes establish the workload.

## E · Desktop

### NB-15 · Control projects and runs from SwiftUI

- [ ] Start after NB-21, NB-33, and NB-45. Work in `desktop/Projects/`, `desktop/Runs/`, `desktop/MenuBar/`.
- [ ] Display the branch, tool versions, latest full check, first failure, logs and queue time. Connect to the CLI through local IPC and versioned events.
- [ ] **Test.** Replay events, an unknown schema version, late output and reconnection.
- [ ] **Demo.** Use **Check change**, **Check all**, **Open preview** and **Stop** on both profiles. Close and reopen the window while a task runs. Confirm the same run ID and state.
- [ ] **Measure.** Sample five idle minutes with Activity Monitor. Target less than 1% of one core on average, under 100 MB resident for UI and controller together, no active VMs and stop acknowledgement within 2 s.

### NB-16 · Manage services, images and storage

- [ ] Start after NB-14 and NB-15. Work in `desktop/Services/`, `desktop/Images/`, `desktop/Storage/`.
- [ ] Use the CLI's approved operations and shared scheduler to control stacks and inspect service health, logs, networks, volumes, and VM usage. Preserve the same ownership checks and confirmation rules.
- [ ] Display owned processes, ports, resource use, selected worker, target, digest and cache usage. Offer local export and cleanup of selected reproducible caches only.
- [ ] **Test.** Include a foreign service, pinned worker, active preview and data volume adjacent to the cache.
- [ ] **Demo.** Export one image and clear one cache during a preview. Confirm that the preview, database and other project survive. Show child and VM consumption separately and in total.
- [ ] **Measure.** Stop unused owned workers after 10 idle minutes. Check the process list by minute 11. Repeat the NB-15 idle probe.

## F · Pilot

### NB-17 · Recover from interruptions

- [ ] Start after NB-16. Work in `src/core/recovery.rs`, `src/services/`, `src/image/oci.rs`.
- [ ] Publish validated output atomically from a temporary location. Recheck ownership before cleaning up after a restart.
- [ ] **Test.** Simulate full storage, interrupted export, a reused process ID and a crash during database tests. No partial image may appear at the final path.
- [ ] **Demo.** Reopen two projects, recover the timeline and flag unfinished runs. Confirm unrelated processes and persistent data survive. Repeat the full check manually.
- [ ] **Measure.** Start with 1,000 synthetic runs on disk. Compare normal startup with NB-16 and investigate a median recovery time above 2 s.

### NB-18 · Rehearse installation and rollback

- [ ] Start after NB-17. Work in `packaging/`, `tests/install/`, `docs/installation.md`.
- [ ] Prepare a signed pilot package and instructions for setup, profiles, updates, rollback and removal. Include only synthetic examples.
- [ ] **Test.** Check the signature and inspect the package for private paths, profiles, logs, data or credentials. Verify the previous version can read a compatible backup.
- [ ] **Demo.** Install on a second Apple Silicon Mac. Run a check without Docker, restart, update and roll back. Disable selection and image routing per profile, then run the original commands.
- [ ] **Measure.** Compare startup before and after the update on that Mac. Block rollout for a median regression above 10% or a missed NB-15 idle budget.

## Rollout decisions

| Checkpoint | Proceed when | If evidence is missing |
| --- | --- | --- |
| A · Trust the baseline | Both profiles have comparable local reports and isolation checks. | Repeat the direct command in a supported environment. Record failures separately from timings. |
| B · Verify the SQLite app | Saved errors and fixes produce the expected results, the full journey matches and cold and warm builds agree. | Reproduce the failing edit, request or artifact with the bundled fixture. |
| C · Enable local use | Both full commands match their references and detect seeded failures. | Disable selective checks for the affected profile. Keep the original command and timeline. |
| D · Enable a worker | The target image passes independent inspection and runtime checks. | Keep Linux pending and leave the existing pipeline in charge. |
| D2 and D3 · Qualify native work | NB-21 verifies complete workflows and repeatable speed gains. NB-33 qualifies the scheduler and rollback. | Keep measuring the CLI. Keep adaptive scheduling opt-in. |
| D4 through D7 · Enable a stack | The exact images boot, services discover each other, and the supported Compose profile passes restart, isolation, and restore checks. | Report unsupported behavior and retain the prior route for that profile. |
| D8 · Start desktop work | NB-21, NB-33, and NB-45 pass. Each required profile runs on a Docker-free installation and has a tested rollback. | Keep Docker available for unresolved profiles. Defer removal and desktop work. |
| F · Complete the pilot | Installation, restart, isolation and rollback pass on the second Mac. | Keep the prior version and restore its compatible timeline. |

Changing a release path is a separate decision. Require two consecutive successful staging releases per workload, preserve scanning, software bills of materials, approvals, migrations and smoke tests, and rehearse rollback without data loss. No save action deploys or pushes an image.

The original estimates exclude D4 through D8. The new phases cover registry transfers, Compose compatibility, and integration with existing Linux runtimes. A custom hypervisor, a general-purpose Dockerfile frontend, and commercial distribution remain outside scope. Keep static packaging restricted to trusted, immutable inputs until memory limits, path races and case collisions are covered.
